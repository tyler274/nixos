/*
 * Curie M7.6c Differential Performance Benchmark Guest (`curie-perf-bench-guest`).
 *
 * 100% static musl x86_64 binary running identically in Firecracker Linux and
 * Firecracker Moss, measuring:
 *   - boot_to_pid1_ms
 *   - getpid_ns
 *   - pipe_ctx_switch_us
 *   - fork_exec_us
 *   - mmap_pagefault_us
 *   - tmpfs_io_mb_s & fsync_us
 *   - cyclictest (p50_us, p99_us, p999_us)
 *   - segv_checkpoint_ns (Moss SafeResumeCheckpoint / Linux SIGSEGV fallback)
 *
 * Fails closed (`CURIE_FC_EXIT=1`) on any syscall error or short I/O so
 * failing operations cannot report artificially fast latencies.
 */

#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/mount.h>
#include <sys/prctl.h>
#include <sys/stat.h>
#include <sys/utsname.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#define PR_MOSS_SET_FAULT_POLICY 0x4d4f5353UL
#define PR_MOSS_GET_FAULT_POLICY 0x4d4f5354UL

static int fail_out(const char *msg) {
    fprintf(stderr, "PERF_BENCH_FAIL: %s (errno=%d)\n", msg, errno);
    printf("CURIE_FC_EXIT=1\n");
    fflush(stdout);
    return 1;
}

static uint64_t now_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ULL + (uint64_t)ts.tv_nsec;
}

static int cmp_u64(const void *a, const void *b) {
    uint64_t va = *(const uint64_t *)a;
    uint64_t vb = *(const uint64_t *)b;
    return (va > vb) - (va < vb);
}

static void * volatile g_segv_page = NULL;
static volatile sig_atomic_t g_segv_hits = 0;

static void segv_mprotect_handler(int sig, siginfo_t *si, void *uctx) {
    (void)sig;
    (void)uctx;
    if (g_segv_page != NULL && si != NULL &&
        (uintptr_t)si->si_addr >= (uintptr_t)g_segv_page &&
        (uintptr_t)si->si_addr < (uintptr_t)g_segv_page + 4096) {
        g_segv_hits++;
        mprotect((void *)g_segv_page, 4096, PROT_READ | PROT_WRITE);
        return;
    }
    _exit(99);
}

int main(int argc, char **argv) {
    if (argc >= 2 && strcmp(argv[1], "--exec-noop") == 0) {
        return 0;
    }

    uint64_t entry_ns = now_ns();
    double boot_to_pid1_ms = (double)entry_ns / 1000000.0;

    mkdir("/proc", 0555);
    mount("proc", "/proc", "proc", 0, NULL);
    mkdir("/tmp", 01777);
    mount("tmpfs", "/tmp", "tmpfs", 0, "size=32m");

    /* 1. getpid_ns */
    const int getpid_iters = 20000;
    uint64_t t0 = now_ns();
    for (int i = 0; i < getpid_iters; i++) {
        volatile pid_t p = getpid();
        (void)p;
    }
    uint64_t t1 = now_ns();
    double getpid_ns = (double)(t1 - t0) / (double)getpid_iters;

    /* 2. pipe_ctx_switch_us (round-trip / 2) */
    int p2c[2] = {-1, -1}, c2p[2] = {-1, -1};
    if (pipe(p2c) != 0 || pipe(c2p) != 0) {
        return fail_out("pipe failed");
    }
    const int rounds = 300;
    pid_t cpid = fork();
    if (cpid < 0) {
        return fail_out("pipe fork failed");
    }
    if (cpid == 0) {
        close(p2c[1]);
        close(c2p[0]);
        uint8_t b = 0;
        for (int i = 0; i < rounds; i++) {
            if (read(p2c[0], &b, 1) != 1) _exit(2);
            if (write(c2p[1], &b, 1) != 1) _exit(3);
        }
        _exit(0);
    }
    close(p2c[0]);
    close(c2p[1]);
    uint8_t b = 0x5A;
    t0 = now_ns();
    for (int i = 0; i < rounds; i++) {
        if (write(p2c[1], &b, 1) != 1 || read(c2p[0], &b, 1) != 1) {
            return fail_out("pipe ping-pong I/O failed");
        }
    }
    t1 = now_ns();
    close(p2c[1]);
    close(c2p[0]);
    int cst = 0;
    if (waitpid(cpid, &cst, 0) < 0 || !WIFEXITED(cst) || WEXITSTATUS(cst) != 0) {
        return fail_out("pipe child failed");
    }
    double pipe_ctx_us = (double)(t1 - t0) / ((double)rounds * 2.0 * 1000.0);

    /* 3. fork_exec_us */
    const char *self_bin = (access("/bin/curie-perf-bench-guest", X_OK) == 0)
                               ? "/bin/curie-perf-bench-guest"
                               : "/sbin/init";
    const int exec_iters = 16;
    char *const child_argv[] = {(char *)self_bin, (char *)"--exec-noop", NULL};
    char *const child_envp[] = {NULL};
    t0 = now_ns();
    for (int i = 0; i < exec_iters; i++) {
        pid_t pid = fork();
        if (pid < 0) {
            return fail_out("fork_exec fork failed");
        }
        if (pid == 0) {
            execve(self_bin, child_argv, child_envp);
            _exit(127);
        }
        int st = 0;
        if (waitpid(pid, &st, 0) < 0 || !WIFEXITED(st) || WEXITSTATUS(st) != 0) {
            return fail_out("fork_exec child failed");
        }
    }
    t1 = now_ns();
    double fork_exec_us = (double)(t1 - t0) / ((double)exec_iters * 1000.0);

    /* 4. mmap_pagefault_us */
    const int mmap_iters = 400;
    t0 = now_ns();
    for (int i = 0; i < mmap_iters; i++) {
        void *p = mmap(NULL, 4096, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
        if (p == MAP_FAILED) {
            return fail_out("mmap failed");
        }
        volatile uint8_t *vp = (volatile uint8_t *)p;
        *vp = (uint8_t)i;
        if (munmap(p, 4096) != 0) {
            return fail_out("munmap failed");
        }
    }
    t1 = now_ns();
    double mmap_pf_us = (double)(t1 - t0) / ((double)mmap_iters * 1000.0);

    /* 5. tmpfs_io_mb_s + fsync_us */
    uint8_t *iobuf = malloc(65536);
    if (!iobuf) {
        return fail_out("malloc iobuf failed");
    }
    memset(iobuf, 0xA5, 65536);
    int fd = open("/tmp/perf_io.bin", O_CREAT | O_RDWR | O_TRUNC, 0644);
    if (fd < 0) {
        free(iobuf);
        return fail_out("open /tmp/perf_io.bin failed");
    }
    const int chunks = 32; /* 2 MiB */
    t0 = now_ns();
    for (int i = 0; i < chunks; i++) {
        if (write(fd, iobuf, 65536) != 65536) {
            close(fd);
            free(iobuf);
            return fail_out("short write to /tmp/perf_io.bin");
        }
    }
    t1 = now_ns();
    double sec = (double)(t1 - t0) / 1e9;
    double tmpfs_mb_s = (sec > 0.0) ? (((double)(chunks * 65536) / (1024.0 * 1024.0)) / sec) : 0.0;
    uint64_t ft0 = now_ns();
    if (fsync(fd) != 0) {
        close(fd);
        free(iobuf);
        return fail_out("fsync failed");
    }
    uint64_t ft1 = now_ns();
    double fsync_us = (double)(ft1 - ft0) / 1000.0;
    close(fd);
    unlink("/tmp/perf_io.bin");
    free(iobuf);

    /* 6. cyclictest (200 x 1ms) */
    const int cyc_iters = 200;
    uint64_t jitter_us[200];
    struct timespec req = {.tv_sec = 0, .tv_nsec = 1000000L};
    for (int i = 0; i < cyc_iters; i++) {
        uint64_t ct0 = now_ns();
        if (clock_nanosleep(CLOCK_MONOTONIC, 0, &req, NULL) != 0) {
            return fail_out("clock_nanosleep failed");
        }
        uint64_t ct1 = now_ns();
        uint64_t dt = (ct1 > ct0) ? (ct1 - ct0) : 0;
        uint64_t j_ns = (dt > (uint64_t)req.tv_nsec) ? (dt - (uint64_t)req.tv_nsec) : 0;
        jitter_us[i] = j_ns / 1000ULL;
    }
    qsort(jitter_us, cyc_iters, sizeof(uint64_t), cmp_u64);
    uint64_t cyc_p50 = jitter_us[cyc_iters / 2];
    uint64_t cyc_p99 = jitter_us[(cyc_iters * 99) / 100 - 1];
    uint64_t cyc_p999 = jitter_us[cyc_iters - 1];

    /* 7. segv_checkpoint_ns */
    errno = 0;
    int moss_fp = (prctl((int)PR_MOSS_GET_FAULT_POLICY, 0UL, 0UL, 0UL, 0UL) >= 0);
    double segv_ns = 0.0;
    const int segv_iters = 50;
    if (moss_fp) {
        void *p = mmap(NULL, 4096, PROT_NONE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
        if (p == MAP_FAILED) {
            return fail_out("segv mmap failed");
        }
        int recoveries = 0;
        t0 = now_ns();
        for (int i = 0; i < segv_iters; i++) {
            long rc = -1;
#if defined(__x86_64__)
            register unsigned long r10 __asm__("r10") = 0;
            register unsigned long r8 __asm__("r8") = 0;
            __asm__ volatile(
                "syscall"
                : "=a"(rc)
                : "a"(157L), "D"(PR_MOSS_SET_FAULT_POLICY), "S"(3UL), "d"(0UL), "r"(r10), "r"(r8)
                : "rcx", "r11", "memory"
            );
#endif
            if (rc < 0) {
                munmap(p, 4096);
                return fail_out("PR_MOSS_SET_FAULT_POLICY failed");
            }
            if (rc == 0) {
                volatile uint8_t *vp = (volatile uint8_t *)p;
                *vp = 1;
                munmap(p, 4096);
                return fail_out("PROT_NONE write did not fault under SafeResumeCheckpoint");
            }
            if (rc == 1) {
                recoveries++;
            } else {
                munmap(p, 4096);
                return fail_out("unexpected SafeResumeCheckpoint return value");
            }
        }
        t1 = now_ns();
        munmap(p, 4096);
        if (recoveries != segv_iters) {
            return fail_out("segv checkpoint recovery count mismatch");
        }
        segv_ns = (double)(t1 - t0) / (double)segv_iters;
    } else {
        static uint8_t altstack[65536];
        stack_t ss = {.ss_sp = altstack, .ss_size = sizeof(altstack), .ss_flags = 0};
        if (sigaltstack(&ss, NULL) != 0) {
            return fail_out("sigaltstack failed");
        }
        struct sigaction sa;
        memset(&sa, 0, sizeof(sa));
        sa.sa_sigaction = segv_mprotect_handler;
        sa.sa_flags = SA_SIGINFO | SA_ONSTACK;
        sigemptyset(&sa.sa_mask);
        if (sigaction(SIGSEGV, &sa, NULL) != 0) {
            return fail_out("sigaction(SIGSEGV) failed");
        }

        void *p = mmap(NULL, 4096, PROT_NONE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
        if (p == MAP_FAILED) {
            return fail_out("segv mmap failed");
        }
        g_segv_page = p;
        g_segv_hits = 0;
        t0 = now_ns();
        for (int i = 0; i < segv_iters; i++) {
            if (mprotect(p, 4096, PROT_NONE) != 0) {
                munmap(p, 4096);
                return fail_out("mprotect(PROT_NONE) failed");
            }
            volatile uint8_t *vp = (volatile uint8_t *)p;
            *vp = (uint8_t)i;
        }
        t1 = now_ns();
        munmap(p, 4096);
        if (g_segv_hits != segv_iters) {
            return fail_out("SIGSEGV handler hit count mismatch");
        }
        segv_ns = (double)(t1 - t0) / (double)segv_iters;
    }

    struct utsname uts;
    memset(&uts, 0, sizeof(uts));
    uname(&uts);

    /* 8. Lightweight telemetry surface probe (/proc/moss_trace MOSSTRC1, /proc/moss_wire, perf_event_open) */
    const char *moss_trace_magic = "null";
    int mt_fd = open("/proc/moss_trace", O_RDONLY | O_CLOEXEC);
    if (mt_fd >= 0) {
        char hdr[8] = {0};
        ssize_t rn = read(mt_fd, hdr, sizeof(hdr));
        close(mt_fd);
        moss_trace_magic = (rn == 8 && memcmp(hdr, "MOSSTRC1", 8) == 0) ? "true" : "false";
    }
    const char *moss_wire_present = "null";
    int mw_fd = open("/proc/moss_wire", O_RDONLY | O_CLOEXEC);
    if (mw_fd >= 0) {
        char wbuf[16] = {0};
        ssize_t wn = read(mw_fd, wbuf, sizeof(wbuf));
        close(mw_fd);
        moss_wire_present = (wn > 0) ? "true" : "false";
    }
    uint8_t pe_attr[136];
    memset(pe_attr, 0, sizeof(pe_attr));
    uint32_t pe_type = 1U; /* PERF_TYPE_SOFTWARE */
    uint32_t pe_size = (uint32_t)sizeof(pe_attr);
    memcpy(pe_attr + 0, &pe_type, 4);
    memcpy(pe_attr + 4, &pe_size, 4);
#ifndef SYS_perf_event_open
#define SYS_perf_event_open 298
#endif
    long pe_fd = syscall(SYS_perf_event_open, pe_attr, 0, -1, -1, 0);
    int pe_ok = (pe_fd >= 0);
    if (pe_fd >= 0) {
        close((int)pe_fd);
    }

    printf(
        "CURIE_PERF_BENCH_JSON={\"sysname\":\"%s\",\"release\":\"%s\","
        "\"boot_to_pid1_ms\":%.3f,\"getpid_ns\":%.2f,\"pipe_ctx_switch_us\":%.2f,"
        "\"fork_exec_us\":%.2f,\"mmap_pagefault_us\":%.2f,"
        "\"tmpfs_io_mb_s\":%.2f,\"fsync_us\":%.2f,"
        "\"cyclictest\":{\"p50_us\":%llu,\"p99_us\":%llu,\"p999_us\":%llu},"
        "\"segv_checkpoint\":{\"moss_supported\":%s,\"latency_ns\":%.2f},"
        "\"telemetry\":{\"moss_trace_magic\":%s,\"moss_wire_present\":%s,\"perf_event_open_ok\":%s}}\n",
        uts.sysname,
        uts.release,
        boot_to_pid1_ms,
        getpid_ns,
        pipe_ctx_us,
        fork_exec_us,
        mmap_pf_us,
        tmpfs_mb_s,
        fsync_us,
        (unsigned long long)cyc_p50,
        (unsigned long long)cyc_p99,
        (unsigned long long)cyc_p999,
        moss_fp ? "true" : "false",
        segv_ns,
        moss_trace_magic,
        moss_wire_present,
        pe_ok ? "true" : "false"
    );
    printf("CURIE_FC_EXIT=0\n");
    fflush(stdout);
    return 0;
}
