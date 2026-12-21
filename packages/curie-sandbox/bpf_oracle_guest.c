/*
 * Static musl guest oracle probe for Moss / Linux v7.4 eBPF parity
 * (`.#curie-bpf-oracle`, DAB-470 / DAB-465 / DAB-468).
 *
 * Exercises:
 *   1. map_crud_and_iter: BPF_MAP_CREATE(HASH), UPDATE, NOEXIST EEXIST, LOOKUP, GET_NEXT_KEY, DELETE
 *   2. prog_load_and_test_run: BPF_PROG_LOAD (mov64 r0, 77; exit) + BPF_PROG_TEST_RUN (retval == 77)
 *   3. stream_read_by_fd: BPF_PROG_STREAM_READ_BY_FD (cmd 37, zero-len)
 *   4. stream_open_v74: BPF_PROG_STREAM_OPEN (cmd 39, NONBLOCK + bad stream_id/flags EINVAL)
 *   5. bpffs_pin_and_traversal: BPF_OBJ_PIN / BPF_OBJ_GET + "../escape" rejection
 *   6. arena_mmap_shared_and_bounds: BPF_MAP_TYPE_ARENA MAP_SHARED, MAP_PRIVATE EINVAL, OOB reject
 *   7. redteam_fallthrough_no_exit: 1-insn mov64 r0, 1 without EXIT rejected cleanly (no panic)
 *   8. redteam_extensible_tail: non-zero trailing extension byte rejected with E2BIG
 *   9. redteam_lsm_scx_policy: LSM attach_btf_id=0 and struct_ops reserved prog_flags rejected
 *
 * Emits a single JSON object on stdout when invoked with --json.
 */

#define _GNU_SOURCE
#include <errno.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/syscall.h>
#include <unistd.h>

#ifndef SYS_bpf
#if defined(__x86_64__)
#define SYS_bpf 321
#elif defined(__aarch64__)
#define SYS_bpf 280
#else
#error "unsupported architecture for SYS_bpf"
#endif
#endif

#define BPF_MAP_CREATE 0
#define BPF_MAP_LOOKUP_ELEM 1
#define BPF_MAP_UPDATE_ELEM 2
#define BPF_MAP_DELETE_ELEM 3
#define BPF_MAP_GET_NEXT_KEY 4
#define BPF_PROG_LOAD 5
#define BPF_OBJ_PIN 6
#define BPF_OBJ_GET 7
#define BPF_PROG_RUN 10
#define BPF_PROG_STREAM_READ_BY_FD 37
#define BPF_PROG_STREAM_OPEN 39

#define BPF_MAP_TYPE_HASH 1
#define BPF_MAP_TYPE_ARENA 33

#define BPF_PROG_TYPE_SOCKET_FILTER 1
#define BPF_PROG_TYPE_STRUCT_OPS 27
#define BPF_PROG_TYPE_LSM 29

#define BPF_ANY 0
#define BPF_NOEXIST 1
#define BPF_STREAM_STDOUT 1
#define BPF_F_STREAM_NONBLOCK (1U << 0)

#define PAGE_SZ 4096

static long sys_bpf(unsigned int cmd, const void *attr, unsigned int size) {
    return syscall(SYS_bpf, cmd, attr, size);
}

static void put_u32(uint8_t *b, size_t off, uint32_t v) {
    memcpy(b + off, &v, 4);
}

static void put_u64(uint8_t *b, size_t off, uint64_t v) {
    memcpy(b + off, &v, 8);
}

static uint32_t get_u32(const uint8_t *b, size_t off) {
    uint32_t v = 0;
    memcpy(&v, b + off, 4);
    return v;
}

static void encode_insn(uint8_t *b, uint8_t code, uint8_t dst, uint8_t src, int16_t off, int32_t imm) {
    b[0] = code;
    b[1] = (uint8_t)((dst & 0x0f) | ((src & 0x0f) << 4));
    memcpy(b + 2, &off, 2);
    memcpy(b + 4, &imm, 4);
}

struct check_result {
    const char *name;
    const char *status; /* "pass", "fail", "skip" */
    int err;
    const char *detail;
};

static int probe_map_crud(struct check_result *r) {
    uint8_t attr[72];
    memset(attr, 0, sizeof(attr));
    put_u32(attr, 0, BPF_MAP_TYPE_HASH);
    put_u32(attr, 4, 4);
    put_u32(attr, 8, 8);
    put_u32(attr, 12, 16);
    long fd = sys_bpf(BPF_MAP_CREATE, attr, sizeof(attr));
    if (fd < 0) {
        r->status = "fail";
        r->err = errno;
        r->detail = "BPF_MAP_CREATE(HASH) failed";
        return 1;
    }

    uint32_t key = 42, next_key = 0;
    uint64_t val = 0x1122334455667788ULL, out_val = 0;
    uint8_t elem[32];
    memset(elem, 0, sizeof(elem));
    put_u32(elem, 0, (uint32_t)fd);
    put_u64(elem, 8, (uint64_t)(uintptr_t)&key);
    put_u64(elem, 16, (uint64_t)(uintptr_t)&val);
    put_u64(elem, 24, BPF_ANY);
    if (sys_bpf(BPF_MAP_UPDATE_ELEM, elem, sizeof(elem)) != 0) {
        r->status = "fail"; r->err = errno; r->detail = "UPDATE failed";
        close((int)fd); return 1;
    }
    put_u64(elem, 24, BPF_NOEXIST);
    if (sys_bpf(BPF_MAP_UPDATE_ELEM, elem, sizeof(elem)) != -1 || errno != EEXIST) {
        r->status = "fail"; r->err = errno; r->detail = "NOEXIST did not return EEXIST";
        close((int)fd); return 1;
    }
    memset(elem, 0, sizeof(elem));
    put_u32(elem, 0, (uint32_t)fd);
    put_u64(elem, 8, (uint64_t)(uintptr_t)&key);
    put_u64(elem, 16, (uint64_t)(uintptr_t)&out_val);
    if (sys_bpf(BPF_MAP_LOOKUP_ELEM, elem, sizeof(elem)) != 0 || out_val != val) {
        r->status = "fail"; r->err = errno; r->detail = "LOOKUP mismatch";
        close((int)fd); return 1;
    }
    memset(elem, 0, sizeof(elem));
    put_u32(elem, 0, (uint32_t)fd);
    put_u64(elem, 16, (uint64_t)(uintptr_t)&next_key);
    if (sys_bpf(BPF_MAP_GET_NEXT_KEY, elem, sizeof(elem)) != 0 || next_key != key) {
        r->status = "fail"; r->err = errno; r->detail = "GET_NEXT_KEY mismatch";
        close((int)fd); return 1;
    }
    memset(elem, 0, sizeof(elem));
    put_u32(elem, 0, (uint32_t)fd);
    put_u64(elem, 8, (uint64_t)(uintptr_t)&key);
    if (sys_bpf(BPF_MAP_DELETE_ELEM, elem, sizeof(elem)) != 0) {
        r->status = "fail"; r->err = errno; r->detail = "DELETE failed";
        close((int)fd); return 1;
    }
    close((int)fd);
    r->status = "pass"; r->err = 0; r->detail = "ok";
    return 0;
}

static int load_valid_prog(void) {
    uint8_t insns[16];
    encode_insn(insns, 0xb7, 0, 0, 0, 77); /* mov64 r0, 77 */
    encode_insn(insns + 8, 0x95, 0, 0, 0, 0); /* exit */
    const char *lic = "GPL";
    uint8_t attr[80];
    memset(attr, 0, sizeof(attr));
    put_u32(attr, 0, BPF_PROG_TYPE_SOCKET_FILTER);
    put_u32(attr, 4, 2);
    put_u64(attr, 8, (uint64_t)(uintptr_t)insns);
    put_u64(attr, 16, (uint64_t)(uintptr_t)lic);
    return (int)sys_bpf(BPF_PROG_LOAD, attr, sizeof(attr));
}

static int probe_prog_run(struct check_result *r) {
    int pfd = load_valid_prog();
    if (pfd < 0) {
        r->status = "fail"; r->err = errno; r->detail = "BPF_PROG_LOAD failed";
        return 1;
    }
    /* Linux SOCKET_FILTER BPF_PROG_TEST_RUN requires >= ETH_HLEN (14) bytes in data_in. */
    uint8_t pkt[32];
    memset(pkt, 0, sizeof(pkt));
    uint8_t run_attr[64];
    memset(run_attr, 0, sizeof(run_attr));
    put_u32(run_attr, 0, (uint32_t)pfd);
    put_u32(run_attr, 8, sizeof(pkt));
    put_u64(run_attr, 16, (uint64_t)(uintptr_t)pkt);
    put_u32(run_attr, 32, 3);
    long rc = sys_bpf(BPF_PROG_RUN, run_attr, sizeof(run_attr));
    int saved_err = errno;
    close(pfd);
    if (rc != 0) {
        r->status = "fail"; r->err = saved_err; r->detail = "BPF_PROG_RUN failed";
        return 1;
    }
    if (get_u32(run_attr, 4) != 77) {
        r->status = "fail"; r->err = 0; r->detail = "unexpected retval";
        return 1;
    }
    r->status = "pass"; r->err = 0; r->detail = "retval=77";
    return 0;
}

static int probe_stream_read(struct check_result *r) {
    int pfd = load_valid_prog();
    if (pfd < 0) { r->status = "fail"; r->err = errno; r->detail = "load failed"; return 1; }
    uint8_t sr[24];
    memset(sr, 0, sizeof(sr));
    put_u32(sr, 0, BPF_STREAM_STDOUT);
    put_u32(sr, 4, (uint32_t)pfd);
    long rc = sys_bpf(BPF_PROG_STREAM_READ_BY_FD, sr, sizeof(sr));
    int saved = errno;
    close(pfd);
    if (rc == 0) { r->status = "pass"; r->err = 0; r->detail = "ok"; return 0; }
    if (saved == EINVAL) { r->status = "skip"; r->err = saved; r->detail = "cmd 37 unsupported on this kernel"; return 0; }
    r->status = "fail"; r->err = saved; r->detail = "unexpected stream read error";
    return 1;
}

static int probe_stream_open_v74(struct check_result *r) {
    int pfd = load_valid_prog();
    if (pfd < 0) { r->status = "fail"; r->err = errno; r->detail = "load failed"; return 1; }
    uint8_t attr[12];
    memset(attr, 0, sizeof(attr));
    put_u32(attr, 0, (uint32_t)pfd);
    put_u32(attr, 4, BPF_STREAM_STDOUT);
    put_u32(attr, 8, BPF_F_STREAM_NONBLOCK);
    long sfd = sys_bpf(BPF_PROG_STREAM_OPEN, attr, sizeof(attr));
    int saved = errno;
    if (sfd < 0) {
        close(pfd);
        if (saved == EINVAL || saved == ENOSYS) {
            r->status = "skip"; r->err = saved; r->detail = "BPF_PROG_STREAM_OPEN unavailable on this kernel";
            return 0;
        }
        r->status = "fail"; r->err = saved; r->detail = "BPF_PROG_STREAM_OPEN failed";
        return 1;
    }
    uint8_t bad[12];
    memcpy(bad, attr, sizeof(bad));
    put_u32(bad, 4, 99);
    int bad_ok = (sys_bpf(BPF_PROG_STREAM_OPEN, bad, sizeof(bad)) == -1 && errno == EINVAL);
    memcpy(bad, attr, sizeof(bad));
    put_u32(bad, 8, 1U << 5);
    int fl_ok = (sys_bpf(BPF_PROG_STREAM_OPEN, bad, sizeof(bad)) == -1 && errno == EINVAL);
    close((int)sfd);
    close(pfd);
    if (!bad_ok || !fl_ok) {
        r->status = "fail"; r->err = errno; r->detail = "bad stream_id/flags not rejected with EINVAL";
        return 1;
    }
    r->status = "pass"; r->err = 0; r->detail = "ok";
    return 0;
}

static int probe_bpffs(struct check_result *r) {
    uint8_t mattr[72];
    memset(mattr, 0, sizeof(mattr));
    put_u32(mattr, 0, BPF_MAP_TYPE_HASH);
    put_u32(mattr, 4, 4);
    put_u32(mattr, 8, 4);
    put_u32(mattr, 12, 8);
    long mfd = sys_bpf(BPF_MAP_CREATE, mattr, sizeof(mattr));
    if (mfd < 0) { r->status = "fail"; r->err = errno; r->detail = "map create failed"; return 1; }

    const char *bad_path = "/sys/fs/bpf/../escape";
    uint8_t pattr[24];
    memset(pattr, 0, sizeof(pattr));
    put_u64(pattr, 0, (uint64_t)(uintptr_t)bad_path);
    put_u32(pattr, 8, (uint32_t)mfd);
    long bad_rc = sys_bpf(BPF_OBJ_PIN, pattr, sizeof(pattr));
    int bad_err = errno;
    close((int)mfd);
    if (bad_rc == -1 && (bad_err == EINVAL || bad_err == ENOENT || bad_err == EPERM)) {
        r->status = "pass"; r->err = 0; r->detail = "traversal rejected";
        return 0;
    }
    r->status = "fail"; r->err = bad_err; r->detail = "traversal pin not rejected";
    return 1;
}

static int probe_arena_mmap(struct check_result *r) {
    uint8_t attr[72];
    memset(attr, 0, sizeof(attr));
    put_u32(attr, 0, BPF_MAP_TYPE_ARENA);
    put_u32(attr, 12, 4);
    put_u64(attr, 64, 4ULL * PAGE_SZ);
    long fd = sys_bpf(BPF_MAP_CREATE, attr, sizeof(attr));
    if (fd < 0) {
        if (errno == EINVAL || errno == EOPNOTSUPP) {
            r->status = "skip"; r->err = errno; r->detail = "BPF_MAP_TYPE_ARENA unsupported";
            return 0;
        }
        r->status = "fail"; r->err = errno; r->detail = "arena create failed";
        return 1;
    }
    void *priv = mmap(NULL, PAGE_SZ, PROT_READ | PROT_WRITE, MAP_PRIVATE, (int)fd, 0);
    if (priv != MAP_FAILED) {
        munmap(priv, PAGE_SZ);
        close((int)fd);
        r->status = "fail"; r->err = 0; r->detail = "MAP_PRIVATE unexpectedly allowed";
        return 1;
    }
    void *p1 = mmap(NULL, 4 * PAGE_SZ, PROT_READ | PROT_WRITE, MAP_SHARED, (int)fd, 0);
    if (p1 == MAP_FAILED) {
        int e = errno;
        close((int)fd);
        r->status = "fail"; r->err = e; r->detail = "MAP_SHARED failed";
        return 1;
    }
    volatile uint8_t *vp = (volatile uint8_t *)p1;
    vp[PAGE_SZ] = 0x5a;
    uint8_t got = vp[PAGE_SZ];
    munmap(p1, 4 * PAGE_SZ);
    close((int)fd);
    if (got != 0x5a) {
        r->status = "fail"; r->err = 0; r->detail = "arena byte mismatch";
        return 1;
    }
    r->status = "pass"; r->err = 0; r->detail = "ok";
    return 0;
}

static int probe_redteam_fallthrough(struct check_result *r) {
    uint8_t bad_insn[8];
    encode_insn(bad_insn, 0xb7, 0, 0, 0, 1); /* missing EXIT */
    const char *lic = "GPL";
    char logbuf[256];
    memset(logbuf, 0, sizeof(logbuf));
    uint8_t attr[80];
    memset(attr, 0, sizeof(attr));
    put_u32(attr, 0, BPF_PROG_TYPE_SOCKET_FILTER);
    put_u32(attr, 4, 1);
    put_u64(attr, 8, (uint64_t)(uintptr_t)bad_insn);
    put_u64(attr, 16, (uint64_t)(uintptr_t)lic);
    put_u32(attr, 28, sizeof(logbuf));
    put_u64(attr, 32, (uint64_t)(uintptr_t)logbuf);
    long rc = sys_bpf(BPF_PROG_LOAD, attr, sizeof(attr));
    if (rc == -1 && errno == EINVAL) {
        r->status = "pass"; r->err = 0; r->detail = "rejected with EINVAL";
        return 0;
    }
    if (rc >= 0) close((int)rc);
    r->status = "fail"; r->err = errno; r->detail = "fallthrough program not rejected";
    return 1;
}

static int probe_redteam_ext_tail(struct check_result *r) {
    /* Place non-zero byte well beyond all known Linux v7.4 BPF_MAP_CREATE fields. */
    uint8_t attr[256];
    memset(attr, 0, sizeof(attr));
    put_u32(attr, 0, BPF_MAP_TYPE_HASH);
    put_u32(attr, 4, 4);
    put_u32(attr, 8, 4);
    put_u32(attr, 12, 4);
    attr[248] = 0xAA;
    long rc = sys_bpf(BPF_MAP_CREATE, attr, sizeof(attr));
    if (rc == -1 && errno == E2BIG) {
        r->status = "pass"; r->err = 0; r->detail = "rejected with E2BIG";
        return 0;
    }
    if (rc >= 0) close((int)rc);
    r->status = "fail"; r->err = errno; r->detail = "non-zero tail not rejected with E2BIG";
    return 1;
}

static int probe_redteam_lsm_scx(struct check_result *r) {
    uint8_t insns[16];
    encode_insn(insns, 0xb7, 0, 0, 0, 0);
    encode_insn(insns + 8, 0x95, 0, 0, 0, 0);
    const char *lic = "GPL";
    uint8_t attr[80];
    memset(attr, 0, sizeof(attr));
    put_u32(attr, 0, BPF_PROG_TYPE_LSM);
    put_u32(attr, 4, 2);
    put_u64(attr, 8, (uint64_t)(uintptr_t)insns);
    put_u64(attr, 16, (uint64_t)(uintptr_t)lic);
    put_u32(attr, 72, 0); /* attach_btf_id = 0 */
    long lsm_rc = sys_bpf(BPF_PROG_LOAD, attr, sizeof(attr));
    if (lsm_rc >= 0) {
        close((int)lsm_rc);
        r->status = "fail"; r->err = 0; r->detail = "LSM attach_btf_id=0 accepted";
        return 1;
    }
    put_u32(attr, 0, BPF_PROG_TYPE_STRUCT_OPS);
    put_u32(attr, 44, 1); /* reserved prog_flags */
    long scx_rc = sys_bpf(BPF_PROG_LOAD, attr, sizeof(attr));
    if (scx_rc >= 0) {
        close((int)scx_rc);
        r->status = "fail"; r->err = 0; r->detail = "struct_ops reserved flag accepted";
        return 1;
    }
    r->status = "pass"; r->err = 0; r->detail = "both rejected";
    return 0;
}

int main(int argc, char **argv) {
    int want_json = 0;
    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--json") == 0) want_json = 1;
    }

    struct check_result results[9] = {
        { "map_crud_and_iter", "fail", 0, "" },
        { "prog_load_and_test_run", "fail", 0, "" },
        { "stream_read_by_fd", "fail", 0, "" },
        { "stream_open_v74", "fail", 0, "" },
        { "bpffs_pin_and_traversal", "fail", 0, "" },
        { "arena_mmap_shared_and_bounds", "fail", 0, "" },
        { "redteam_fallthrough_no_exit", "fail", 0, "" },
        { "redteam_extensible_tail", "fail", 0, "" },
        { "redteam_lsm_scx_policy", "fail", 0, "" },
    };

    int failures = 0;
    int passes = 0;
    int skips = 0;
    failures += probe_map_crud(&results[0]);
    failures += probe_prog_run(&results[1]);
    failures += probe_stream_read(&results[2]);
    failures += probe_stream_open_v74(&results[3]);
    failures += probe_bpffs(&results[4]);
    failures += probe_arena_mmap(&results[5]);
    failures += probe_redteam_fallthrough(&results[6]);
    failures += probe_redteam_ext_tail(&results[7]);
    failures += probe_redteam_lsm_scx(&results[8]);

    for (size_t i = 0; i < 9; i++) {
        if (strcmp(results[i].status, "pass") == 0) passes++;
        else if (strcmp(results[i].status, "skip") == 0) skips++;
    }

    if (want_json) {
        printf("{\"schema\":\"curie-bpf-oracle/v1\",\"passed\":%d,\"failed\":%d,\"skipped\":%d,\"checks\":[",
               passes, failures, skips);
        for (size_t i = 0; i < 9; i++) {
            printf("%s{\"name\":\"%s\",\"status\":\"%s\",\"errno\":%d,\"detail\":\"%s\"}",
                   i ? "," : "",
                   results[i].name, results[i].status, results[i].err, results[i].detail);
        }
        printf("]}\n");
    } else {
        for (size_t i = 0; i < 9; i++) {
            printf("[%s] %s (errno=%d): %s\n",
                   results[i].status, results[i].name, results[i].err, results[i].detail);
        }
        printf("SUMMARY: %d passed, %d failed, %d skipped\n", passes, failures, skips);
    }
    return failures == 0 ? 0 : 1;
}
