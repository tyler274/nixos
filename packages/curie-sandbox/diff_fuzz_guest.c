/*
 * Curie M7.5b Differential Syscall Fuzzer Guest (`curie-diff-fuzz-guest`).
 *
 * 100% static musl x86_64 binary that executes a deterministic seeded sequence
 * of VFS, VM, IPC, and Signal operations inside `/tmp/fuzz_ws`, normalizes
 * pointer/fd return values, hashes the resulting workspace, and emits
 * `CURIE_DIFF_FUZZ_JSON={...}` on stdout.
 */

#define _GNU_SOURCE
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/epoll.h>
#include <sys/eventfd.h>
#include <sys/file.h>
#include <sys/mman.h>
#include <sys/mount.h>
#include <sys/stat.h>
#include <sys/utsname.h>
#include <unistd.h>

#define MAX_OPS 128
#define NUM_FD_SLOTS 4
#define NUM_MAP_SLOTS 4
#define NUM_FILES 6

enum fuzz_op_kind {
    OP_OPEN_CREATE = 0,
    OP_WRITE = 1,
    OP_READ = 2,
    OP_LSEEK = 3,
    OP_FTRUNCATE = 4,
    OP_RENAMEAT = 5,
    OP_UNLINKAT = 6,
    OP_COPY_FILE_RANGE = 7,
    OP_CLOSE_FD = 8,
    OP_MMAP = 9,
    OP_MPROTECT = 10,
    OP_MADVISE = 11,
    OP_MUNMAP = 12,
    OP_PIPE2 = 13,
    OP_EVENTFD = 14,
    OP_EPOLL = 15,
    OP_FLOCK = 16,
    OP_SIGNAL_RAISE = 17,
    OP_FSYNC = 18,
    OP_MKDIR_UNLINK = 19,
    OP_COUNT = 20,
};

struct op_record {
    int index;
    int kind;
    long ret;
    int err;
};

static volatile sig_atomic_t g_sigusr1_count = 0;

static void sigusr1_handler(int sig) {
    (void)sig;
    g_sigusr1_count++;
}

static uint64_t xorshift64(uint64_t *state) {
    uint64_t x = *state;
    if (x == 0) {
        x = 0x9e3779b97f4a7c15ULL;
    }
    x ^= x >> 12;
    x ^= x << 25;
    x ^= x >> 27;
    *state = x;
    return x * 0x2545F4914F6CDD1DULL;
}

static uint64_t fnv1a_update(uint64_t h, const void *data, size_t len) {
    const uint8_t *p = (const uint8_t *)data;
    for (size_t i = 0; i < len; i++) {
        h ^= p[i];
        h *= 0x100000001b3ULL;
    }
    return h;
}

static void parse_cmdline_params(uint64_t *seed, int *ops, uint8_t *only_mask, int *has_only, int *zfs_mode) {
    mkdir("/proc", 0555);
    mount("proc", "/proc", "proc", 0, NULL);
    FILE *fp = fopen("/proc/cmdline", "r");
    if (!fp) {
        return;
    }
    char buf[2048];
    if (fgets(buf, sizeof(buf), fp)) {
        if (strstr(buf, "curie_fuzz_zfs=1") != NULL) {
            *zfs_mode = 1;
        }
        char *p = strstr(buf, "curie_fuzz_seed=");
        if (p) {
            *seed = strtoull(p + strlen("curie_fuzz_seed="), NULL, 10);
        }
        p = strstr(buf, "curie_fuzz_ops=");
        if (p) {
            int n = atoi(p + strlen("curie_fuzz_ops="));
            if (n > 0 && n <= MAX_OPS) {
                *ops = n;
            }
        }
        p = strstr(buf, "curie_fuzz_only=");
        if (p) {
            *has_only = 1;
            memset(only_mask, 0, MAX_OPS);
            char *cur = p + strlen("curie_fuzz_only=");
            while (*cur && *cur != ' ' && *cur != '\n') {
                char *end = NULL;
                long idx = strtol(cur, &end, 10);
                if (end == cur) {
                    break;
                }
                if (idx >= 0 && idx < MAX_OPS) {
                    only_mask[idx] = 1;
                }
                if (*end == ',') {
                    cur = end + 1;
                } else {
                    break;
                }
            }
        }
    }
    fclose(fp);
}

static uint64_t hash_workspace(const char *ws_dir) {
    uint64_t h = 0xcbf29ce484222325ULL;
    char path[128];
    uint8_t rbuf[512];
    for (int i = 0; i < NUM_FILES; i++) {
        snprintf(path, sizeof(path), "%s/fuzz_f%d", ws_dir, i);
        struct stat st;
        if (stat(path, &st) == 0 && S_ISREG(st.st_mode)) {
            h = fnv1a_update(h, path, strlen(path));
            uint64_t sz = (uint64_t)st.st_size;
            h = fnv1a_update(h, &sz, sizeof(sz));
            int fd = open(path, O_RDONLY);
            if (fd >= 0) {
                ssize_t n;
                while ((n = read(fd, rbuf, sizeof(rbuf))) > 0) {
                    h = fnv1a_update(h, rbuf, (size_t)n);
                }
                close(fd);
            }
        }
    }
    return h;
}

int main(int argc, char **argv) {
    uint64_t seed = 1;
    int ops = 32;
    uint8_t only_mask[MAX_OPS];
    int has_only = 0;
    int zfs_mode = 0;
    memset(only_mask, 1, sizeof(only_mask));

    parse_cmdline_params(&seed, &ops, only_mask, &has_only, &zfs_mode);

    for (int i = 1; i + 1 < argc; i++) {
        if (strcmp(argv[i], "--seed") == 0) {
            seed = strtoull(argv[i + 1], NULL, 10);
            i++;
        } else if (strcmp(argv[i], "--ops") == 0) {
            int n = atoi(argv[i + 1]);
            if (n > 0 && n <= MAX_OPS) {
                ops = n;
            }
            i++;
        }
    }

    mkdir("/tmp", 01777);
    mount("tmpfs", "/tmp", "tmpfs", 0, "size=32m");
    const char *ws_dir = zfs_mode ? "/zfs" : "/tmp/fuzz_ws";
    if (!zfs_mode) {
        mkdir(ws_dir, 0755);
    }

    struct sigaction sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_handler = sigusr1_handler;
    sigemptyset(&sa.sa_mask);
    sigaction(SIGUSR1, &sa, NULL);

    int fd_slots[NUM_FD_SLOTS];
    for (int i = 0; i < NUM_FD_SLOTS; i++) {
        fd_slots[i] = -1;
    }
    void *map_slots[NUM_MAP_SLOTS];
    for (int i = 0; i < NUM_MAP_SLOTS; i++) {
        map_slots[i] = MAP_FAILED;
    }

    struct op_record recs[MAX_OPS];
    int rec_count = 0;
    uint64_t read_hash = 0xcbf29ce484222325ULL;
    uint64_t rng = seed ^ 0x517cc1b727220a95ULL;
    char path_a[128], path_b[128];

    static const int zfs_ops[] = {
        OP_OPEN_CREATE, OP_WRITE, OP_READ, OP_LSEEK, OP_FTRUNCATE,
        OP_RENAMEAT, OP_UNLINKAT, OP_CLOSE_FD, OP_FSYNC, OP_MKDIR_UNLINK,
    };

    for (int idx = 0; idx < ops; idx++) {
        uint64_t r0 = xorshift64(&rng);
        uint64_t r1 = xorshift64(&rng);
        uint64_t r2 = xorshift64(&rng);
        int kind = zfs_mode
                       ? zfs_ops[r0 % (sizeof(zfs_ops) / sizeof(zfs_ops[0]))]
                       : (int)(r0 % OP_COUNT);
        if (has_only && !only_mask[idx]) {
            continue;
        }

        int slot = (int)(r1 % NUM_FD_SLOTS);
        int f_a = (int)((r1 >> 8) % NUM_FILES);
        int f_b = (int)((r1 >> 16) % NUM_FILES);
        snprintf(path_a, sizeof(path_a), "%s/fuzz_f%d", ws_dir, f_a);
        snprintf(path_b, sizeof(path_b), "%s/fuzz_f%d", ws_dir, f_b);

        long ret = 0;
        int err = 0;
        errno = 0;

        switch (kind) {
        case OP_OPEN_CREATE: {
            if (fd_slots[slot] >= 0) {
                close(fd_slots[slot]);
                fd_slots[slot] = -1;
            }
            int flags = O_CREAT | O_RDWR | ((r2 & 1) ? O_TRUNC : 0);
            int fd = openat(AT_FDCWD, path_a, flags, 0644);
            if (fd < 0) {
                ret = -1;
                err = errno;
            } else {
                fd_slots[slot] = fd;
                ret = 0;
            }
            break;
        }
        case OP_WRITE: {
            uint8_t wbuf[64];
            size_t len = (size_t)(r2 % 64) + 1;
            for (size_t j = 0; j < len; j++) {
                wbuf[j] = (uint8_t)((r2 + j * 13) & 0xFF);
            }
            int fd = fd_slots[slot];
            ssize_t n = (fd >= 0) ? write(fd, wbuf, len) : (errno = EBADF, -1);
            ret = (long)n;
            err = (n < 0) ? errno : 0;
            break;
        }
        case OP_READ: {
            uint8_t rbuf[64];
            size_t len = (size_t)(r2 % 64) + 1;
            int fd = fd_slots[slot];
            ssize_t n = (fd >= 0) ? read(fd, rbuf, len) : (errno = EBADF, -1);
            if (n > 0) {
                read_hash = fnv1a_update(read_hash, rbuf, (size_t)n);
            }
            ret = (long)n;
            err = (n < 0) ? errno : 0;
            break;
        }
        case OP_LSEEK: {
            off_t off = (off_t)(r2 % 128);
            int whence = (r2 & 1) ? SEEK_SET : SEEK_END;
            if (whence == SEEK_END) {
                off = 0;
            }
            int fd = fd_slots[slot];
            off_t res = (fd >= 0) ? lseek(fd, off, whence) : (errno = EBADF, (off_t)-1);
            ret = (long)res;
            err = (res < 0) ? errno : 0;
            break;
        }
        case OP_FTRUNCATE: {
            off_t len = (off_t)(r2 % 128);
            int fd = fd_slots[slot];
            int res = (fd >= 0) ? ftruncate(fd, len) : (errno = EBADF, -1);
            ret = res;
            err = (res < 0) ? errno : 0;
            break;
        }
        case OP_RENAMEAT: {
            int res = renameat(AT_FDCWD, path_a, AT_FDCWD, path_b);
            ret = res;
            err = (res < 0) ? errno : 0;
            break;
        }
        case OP_UNLINKAT: {
            int res = unlinkat(AT_FDCWD, path_a, 0);
            ret = res;
            err = (res < 0) ? errno : 0;
            break;
        }
        case OP_COPY_FILE_RANGE: {
            int s2 = (slot + 1) % NUM_FD_SLOTS;
            int fd_in = fd_slots[slot];
            int fd_out = fd_slots[s2];
            off_t off_in = 0, off_out = 0;
            if (fd_in < 0 || fd_out < 0 || fd_in == fd_out) {
                ret = -1;
                err = EBADF;
            } else {
                ssize_t n = copy_file_range(fd_in, &off_in, fd_out, &off_out, (size_t)(r2 % 32) + 1, 0);
                ret = (long)n;
                err = (n < 0) ? errno : 0;
            }
            break;
        }
        case OP_CLOSE_FD: {
            if (fd_slots[slot] >= 0) {
                int res = close(fd_slots[slot]);
                fd_slots[slot] = -1;
                ret = res;
                err = (res < 0) ? errno : 0;
            } else {
                ret = -1;
                err = EBADF;
            }
            break;
        }
        case OP_MMAP: {
            int mslot = (int)(r1 % NUM_MAP_SLOTS);
            if (map_slots[mslot] != MAP_FAILED) {
                munmap(map_slots[mslot], 4096);
                map_slots[mslot] = MAP_FAILED;
            }
            void *p = mmap(NULL, 4096, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
            if (p == MAP_FAILED) {
                ret = -1;
                err = errno;
            } else {
                volatile uint8_t *vp = (volatile uint8_t *)p;
                vp[0] = (uint8_t)(r2 & 0xFF);
                map_slots[mslot] = p;
                ret = 0;
            }
            break;
        }
        case OP_MPROTECT: {
            int mslot = (int)(r1 % NUM_MAP_SLOTS);
            int prot = (r2 & 1) ? PROT_READ : (PROT_READ | PROT_WRITE);
            if (map_slots[mslot] != MAP_FAILED) {
                int res = mprotect(map_slots[mslot], 4096, prot);
                ret = res;
                err = (res < 0) ? errno : 0;
            } else {
                ret = -1;
                err = ENOMEM;
            }
            break;
        }
        case OP_MADVISE: {
            int mslot = (int)(r1 % NUM_MAP_SLOTS);
            if (map_slots[mslot] != MAP_FAILED) {
                int res = madvise(map_slots[mslot], 4096, MADV_DONTNEED);
                ret = res;
                err = (res < 0) ? errno : 0;
            } else {
                ret = -1;
                err = ENOMEM;
            }
            break;
        }
        case OP_MUNMAP: {
            int mslot = (int)(r1 % NUM_MAP_SLOTS);
            if (map_slots[mslot] != MAP_FAILED) {
                int res = munmap(map_slots[mslot], 4096);
                map_slots[mslot] = MAP_FAILED;
                ret = res;
                err = (res < 0) ? errno : 0;
            } else {
                ret = -1;
                err = ENOMEM;
            }
            break;
        }
        case OP_PIPE2: {
            int pfds[2] = {-1, -1};
            if (pipe2(pfds, O_NONBLOCK | O_CLOEXEC) < 0) {
                ret = -1;
                err = errno;
            } else {
                uint8_t b = (uint8_t)(r2 & 0xFF);
                uint8_t outb = 0;
                ssize_t wn = write(pfds[1], &b, 1);
                ssize_t rn = read(pfds[0], &outb, 1);
                close(pfds[0]);
                close(pfds[1]);
                ret = (wn == 1 && rn == 1 && outb == b) ? 0 : -1;
                err = (ret < 0) ? EIO : 0;
            }
            break;
        }
        case OP_EVENTFD: {
            int efd = eventfd(1, EFD_NONBLOCK | EFD_CLOEXEC);
            if (efd < 0) {
                ret = -1;
                err = errno;
            } else {
                uint64_t val = 0;
                ssize_t rn = read(efd, &val, sizeof(val));
                close(efd);
                ret = (rn == (ssize_t)sizeof(val) && val == 1) ? 0 : -1;
                err = (ret < 0) ? errno : 0;
            }
            break;
        }
        case OP_EPOLL: {
            int ep = epoll_create1(EPOLL_CLOEXEC);
            int efd = eventfd(1, EFD_NONBLOCK | EFD_CLOEXEC);
            if (ep < 0 || efd < 0) {
                ret = -1;
                err = errno;
            } else {
                struct epoll_event ev = {.events = EPOLLIN, .data = {.u64 = 42}};
                struct epoll_event out_ev;
                int c_rc = epoll_ctl(ep, EPOLL_CTL_ADD, efd, &ev);
                int w_rc = (c_rc == 0) ? epoll_wait(ep, &out_ev, 1, 0) : -1;
                ret = (w_rc == 1 && out_ev.data.u64 == 42) ? 0 : -1;
                err = (ret < 0) ? errno : 0;
            }
            if (efd >= 0) close(efd);
            if (ep >= 0) close(ep);
            break;
        }
        case OP_FLOCK: {
            int fd = fd_slots[slot];
            if (fd >= 0) {
                int lrc = flock(fd, LOCK_EX | LOCK_NB);
                if (lrc == 0) {
                    flock(fd, LOCK_UN);
                }
                ret = lrc;
                err = (lrc < 0) ? errno : 0;
            } else {
                ret = -1;
                err = EBADF;
            }
            break;
        }
        case OP_SIGNAL_RAISE: {
            sig_atomic_t before = g_sigusr1_count;
            int krc = kill(getpid(), SIGUSR1);
            ret = (krc == 0 && g_sigusr1_count == before + 1) ? 0 : -1;
            err = (ret < 0) ? errno : 0;
            break;
        }
        case OP_FSYNC: {
            int fd = fd_slots[slot];
            int res = (fd >= 0) ? fsync(fd) : (errno = EBADF, -1);
            ret = res;
            err = (res < 0) ? errno : 0;
            break;
        }
        case OP_MKDIR_UNLINK: {
            char dpath[128];
            snprintf(dpath, sizeof(dpath), "%s/fuzz_d%d", ws_dir, f_a % 3);
            int res = (r2 & 1) ? mkdir(dpath, 0755) : rmdir(dpath);
            ret = res;
            err = (res < 0) ? errno : 0;
            break;
        }
        default:
            break;
        }

        recs[rec_count].index = idx;
        recs[rec_count].kind = kind;
        recs[rec_count].ret = ret;
        recs[rec_count].err = err;
        rec_count++;
    }

    for (int i = 0; i < NUM_FD_SLOTS; i++) {
        if (fd_slots[i] >= 0) {
            fsync(fd_slots[i]);
            close(fd_slots[i]);
        }
    }
    for (int i = 0; i < NUM_MAP_SLOTS; i++) {
        if (map_slots[i] != MAP_FAILED) munmap(map_slots[i], 4096);
    }

    uint64_t ws_hash = hash_workspace(ws_dir);
    struct utsname uts;
    memset(&uts, 0, sizeof(uts));
    uname(&uts);

    printf("CURIE_DIFF_FUZZ_JSON={\"sysname\":\"%s\",\"release\":\"%s\",\"seed\":%llu,\"ops_requested\":%d,\"ops_executed\":%d,\"workspace_hash\":\"%016llx\",\"read_hash\":\"%016llx\",\"trace\":[",
           uts.sysname,
           uts.release,
           (unsigned long long)seed,
           ops,
           rec_count,
           (unsigned long long)ws_hash,
           (unsigned long long)read_hash);
    for (int i = 0; i < rec_count; i++) {
        printf("%s{\"i\":%d,\"op\":%d,\"ret\":%ld,\"err\":%d}",
               i == 0 ? "" : ",",
               recs[i].index,
               recs[i].kind,
               recs[i].ret,
               recs[i].err);
    }
    printf("]}\n");
    printf("CURIE_FC_EXIT=0\n");
    fflush(stdout);
    return 0;
}
