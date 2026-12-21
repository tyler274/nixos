/*
 * Curie Browser/Electron Sandbox & Runtime Probe (`DAB-273`, `DAB-268`, `DAB-253`).
 *
 * Compiled as a 100% static musl x86_64 ELF so the exact same binary runs on
 * the Linux host (`--host-probe`), inside the pinned Linux Firecracker oracle
 * (`--linux-oracle`), and as `/sbin/init` inside a Moss kernel ext4 rootfs
 * (`--kernel <moss.elf>`).
 *
 * Stages:
 *   --stage 1   Bring-up checks (core IPC/memory/trap/persistence/NNP required;
 *               userns/landlock/mseal/zswap may report skip with explicit errno).
 *   --stage 2   Mandatory full sandbox (default; zero `--no-sandbox` exemptions;
 *               every check must pass and skip is disallowed for mandatory cases).
 */

#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <linux/audit.h>
#include <linux/filter.h>
#include <linux/seccomp.h>
#include <poll.h>
#include <pthread.h>
#include <sched.h>
#include <setjmp.h>
#include <signal.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/inotify.h>
#include <sys/mman.h>
#include <sys/mount.h>
#include <sys/prctl.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/types.h>
#include <sys/utsname.h>
#include <sys/wait.h>
#include <ucontext.h>
#include <unistd.h>

/* Portable fallbacks for static musl / older kernel headers (x86_64). */
#ifndef SYS_seccomp
#define SYS_seccomp 317
#endif
#ifndef SYS_memfd_create
#define SYS_memfd_create 319
#endif
#ifndef SYS_landlock_create_ruleset
#define SYS_landlock_create_ruleset 444
#endif
#ifndef SYS_landlock_add_rule
#define SYS_landlock_add_rule 445
#endif
#ifndef SYS_landlock_restrict_self
#define SYS_landlock_restrict_self 446
#endif
#ifndef SYS_mseal
#define SYS_mseal 462
#endif

#ifndef CLONE_NEWNS
#define CLONE_NEWNS 0x00020000
#endif
#ifndef CLONE_NEWUSER
#define CLONE_NEWUSER 0x10000000
#endif
#ifndef CLONE_NEWPID
#define CLONE_NEWPID 0x20000000
#endif
#ifndef CLONE_NEWNET
#define CLONE_NEWNET 0x40000000
#endif

#ifndef PR_SET_NO_NEW_PRIVS
#define PR_SET_NO_NEW_PRIVS 38
#endif
#ifndef PR_GET_NO_NEW_PRIVS
#define PR_GET_NO_NEW_PRIVS 39
#endif

#ifndef SECCOMP_SET_MODE_FILTER
#define SECCOMP_SET_MODE_FILTER 1
#endif
#ifndef SECCOMP_FILTER_FLAG_TSYNC
#define SECCOMP_FILTER_FLAG_TSYNC (1UL << 0)
#endif
#ifndef SECCOMP_RET_TRAP
#define SECCOMP_RET_TRAP 0x00030000U
#endif
#ifndef SECCOMP_RET_ALLOW
#define SECCOMP_RET_ALLOW 0x7fff0000U
#endif
#ifndef SYS_SECCOMP
#define SYS_SECCOMP 1
#endif

#ifndef MFD_CLOEXEC
#define MFD_CLOEXEC 0x0001U
#endif
#ifndef MFD_ALLOW_SEALING
#define MFD_ALLOW_SEALING 0x0002U
#endif
#ifndef F_ADD_SEALS
#define F_ADD_SEALS 1033
#endif
#ifndef F_GET_SEALS
#define F_GET_SEALS 1034
#endif
#ifndef F_SEAL_SEAL
#define F_SEAL_SEAL 0x0001
#endif
#ifndef F_SEAL_SHRINK
#define F_SEAL_SHRINK 0x0002
#endif
#ifndef F_SEAL_GROW
#define F_SEAL_GROW 0x0004
#endif
#ifndef F_SEAL_WRITE
#define F_SEAL_WRITE 0x0008
#endif

#ifndef O_PATH
#define O_PATH 010000000
#endif

#ifndef MADV_DONTNEED
#define MADV_DONTNEED 4
#endif

#define JSON_PREFIX "CURIE_BROWSER_PROBE_JSON="
#define CASE_TIMEOUT_SEC 10
#define BROKER_SENTINEL_GID 424242

/* Local ABI definitions matching linux/landlock.h. */
struct curie_landlock_ruleset_attr {
    uint64_t handled_access_fs;
};

struct curie_landlock_path_beneath_attr {
    uint64_t allowed_access;
    int32_t parent_fd;
} __attribute__((packed));

#define CURIE_LANDLOCK_CREATE_RULESET_VERSION (1U << 0)
#define CURIE_LANDLOCK_RULE_PATH_BENEATH 1
#define CURIE_LANDLOCK_ACCESS_FS_READ_FILE (1ULL << 2)

enum case_status {
    STATUS_PASS = 0,
    STATUS_FAIL = 1,
    STATUS_SKIP = 2,
};

struct case_result {
    enum case_status status;
    int err;
    int sig;
    char detail[256];
};

struct probe_case {
    const char *name;
    bool stage1_mandatory;
    bool stage2_mandatory;
    struct case_result (*fn)(void);
};

static struct case_result make_result(enum case_status status, int err, const char *msg) {
    struct case_result r;
    r.status = status;
    r.err = err;
    r.sig = 0;
    snprintf(r.detail, sizeof(r.detail), "%s", msg ? msg : "");
    return r;
}

static struct case_result ok(const char *msg) {
    return make_result(STATUS_PASS, 0, msg);
}

static struct case_result fail_msg(int err, const char *msg) {
    return make_result(STATUS_FAIL, err, msg);
}

static struct case_result skip_msg(int err, const char *msg) {
    return make_result(STATUS_SKIP, err, msg);
}

static const char *status_name(enum case_status s) {
    switch (s) {
    case STATUS_PASS:
        return "pass";
    case STATUS_SKIP:
        return "skip";
    default:
        return "fail";
    }
}

static const char *pick_tmp_base(void) {
    if (access("/tmp", W_OK | X_OK) == 0) {
        return "/tmp";
    }
    return "/";
}

static bool write_text_file(const char *path, const char *text) {
    int fd = open(path, O_WRONLY | O_CLOEXEC);
    if (fd < 0) {
        return false;
    }
    size_t len = strlen(text);
    ssize_t n = write(fd, text, len);
    int saved = errno;
    close(fd);
    errno = saved;
    return n == (ssize_t)len;
}

static bool read_all_small(const char *path, char *buf, size_t cap) {
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    if (fd < 0) {
        return false;
    }
    size_t used = 0;
    while (used + 1 < cap) {
        ssize_t n = read(fd, buf + used, cap - 1 - used);
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            int saved = errno;
            close(fd);
            errno = saved;
            return false;
        }
        if (n == 0) {
            break;
        }
        used += (size_t)n;
    }
    buf[used] = '\0';
    close(fd);
    return true;
}

static void json_print_escaped(const char *s) {
    putchar('"');
    for (; s && *s; s++) {
        unsigned char c = (unsigned char)*s;
        switch (c) {
        case '"':
            fputs("\\\"", stdout);
            break;
        case '\\':
            fputs("\\\\", stdout);
            break;
        case '\n':
            fputs("\\n", stdout);
            break;
        case '\r':
            fputs("\\r", stdout);
            break;
        case '\t':
            fputs("\\t", stdout);
            break;
        default:
            if (c < 0x20) {
                printf("\\u%04x", c);
            } else {
                putchar((int)c);
            }
            break;
        }
    }
    putchar('"');
}

/* ------------------------------------------------------------------------- */
/* 1. CLONE_NEWUSER / CLONE_NEWPID / CLONE_NEWNET / CLONE_NEWNS              */
/* ------------------------------------------------------------------------- */

static bool net_dev_loopback_only(void) {
    char buf[4096];
    if (!read_all_small("/proc/net/dev", buf, sizeof(buf))) {
        return false;
    }
    bool saw_lo = false;
    char *line = buf;
    while (line && *line) {
        char *next = strchr(line, '\n');
        if (next) {
            *next = '\0';
        }
        char *colon = strchr(line, ':');
        if (colon) {
            *colon = '\0';
            char *name = line;
            while (*name == ' ' || *name == '\t') {
                name++;
            }
            if (strcmp(name, "lo") == 0) {
                saw_lo = true;
            } else if (*name != '\0') {
                return false;
            }
        }
        line = next ? (next + 1) : NULL;
    }
    return saw_lo;
}

static struct case_result test_ns_user_pid_net_ns(void) {
    uid_t orig_uid = geteuid();
    gid_t orig_gid = getegid();

    if (unshare(CLONE_NEWUSER) != 0) {
        int e = errno;
        if (e == ENOSYS || e == EPERM || e == EINVAL) {
            return skip_msg(e, "unshare(CLONE_NEWUSER) unavailable");
        }
        return fail_msg(e, "unshare(CLONE_NEWUSER) failed");
    }

    /* Deny setgroups before writing gid_map (required for unprivileged userns). */
    if (!write_text_file("/proc/self/setgroups", "deny\n")) {
        if (errno != ENOENT && errno != EACCES) {
            return fail_msg(errno, "write /proc/self/setgroups failed");
        }
    }

    char map_buf[64];
    snprintf(map_buf, sizeof(map_buf), "0 %u 1\n", (unsigned)orig_uid);
    if (!write_text_file("/proc/self/uid_map", map_buf)) {
        return fail_msg(errno, "write /proc/self/uid_map failed");
    }
    snprintf(map_buf, sizeof(map_buf), "0 %u 1\n", (unsigned)orig_gid);
    if (!write_text_file("/proc/self/gid_map", map_buf)) {
        return fail_msg(errno, "write /proc/self/gid_map failed");
    }

    if (unshare(CLONE_NEWPID | CLONE_NEWNET | CLONE_NEWNS) != 0) {
        int e = errno;
        if (e == ENOSYS || e == EPERM || e == EINVAL) {
            return skip_msg(e, "unshare(NEWPID|NEWNET|NEWNS) unavailable");
        }
        return fail_msg(e, "unshare(NEWPID|NEWNET|NEWNS) failed");
    }

    if (mount("none", "/", NULL, MS_REC | MS_PRIVATE, NULL) != 0) {
        return fail_msg(errno, "mount MS_REC|MS_PRIVATE failed");
    }

    pid_t pid = fork();
    if (pid < 0) {
        return fail_msg(errno, "fork inside PID namespace failed");
    }
    if (pid == 0) {
        if (getpid() != 1) {
            _exit(10);
        }
        if (geteuid() != 0 || getegid() != 0) {
            _exit(11);
        }
        if (!net_dev_loopback_only()) {
            _exit(12);
        }
        char mnt_dir[128];
        snprintf(mnt_dir, sizeof(mnt_dir), "%s/curie-ns-XXXXXX", pick_tmp_base());
        if (!mkdtemp(mnt_dir)) {
            _exit(13);
        }
        if (mount("tmpfs", mnt_dir, "tmpfs", MS_NOSUID | MS_NODEV | MS_NOEXEC, "size=1m") != 0) {
            rmdir(mnt_dir);
            _exit(14);
        }
        if (umount2(mnt_dir, MNT_DETACH) != 0) {
            rmdir(mnt_dir);
            _exit(15);
        }
        rmdir(mnt_dir);
        _exit(0);
    }

    int status = 0;
    if (waitpid(pid, &status, 0) != pid) {
        return fail_msg(errno, "waitpid for namespace child failed");
    }
    if (!WIFEXITED(status) || WEXITSTATUS(status) != 0) {
        char msg[128];
        snprintf(msg, sizeof(msg), "namespace child exited with status=%d", status);
        return fail_msg(0, msg);
    }
    return ok("CLONE_NEWUSER|NEWPID|NEWNET|NEWNS isolated");
}

/* ------------------------------------------------------------------------- */
/* 2. seccomp-bpf + TSYNC + SIGSYS broker                                    */
/* ------------------------------------------------------------------------- */

static volatile sig_atomic_t g_broker_hits = 0;
static volatile sig_atomic_t g_broker_bad_code = 0;

static void sigsys_broker_handler(int signo, siginfo_t *info, void *uctx) {
    (void)signo;
    if (!info || info->si_code != SYS_SECCOMP || info->si_syscall != SYS_getgid) {
        g_broker_bad_code = 1;
        return;
    }
    g_broker_hits++;
#if defined(__x86_64__)
    if (uctx) {
        ucontext_t *uc = (ucontext_t *)uctx;
        uc->uc_mcontext.gregs[REG_RAX] = (greg_t)BROKER_SENTINEL_GID;
    }
#else
    (void)uctx;
#endif
}

struct tsync_ctx {
    int ready_pipe[2];
    int go_pipe[2];
    long observed_gid;
};

static void *tsync_worker(void *arg) {
    struct tsync_ctx *ctx = (struct tsync_ctx *)arg;
    char b = 'R';
    if (write(ctx->ready_pipe[1], &b, 1) != 1) {
        ctx->observed_gid = -1;
        return NULL;
    }
    if (read(ctx->go_pipe[0], &b, 1) != 1) {
        ctx->observed_gid = -2;
        return NULL;
    }
    ctx->observed_gid = syscall(SYS_getgid);
    return NULL;
}

static struct case_result test_seccomp_bpf_tsync_sigsys_broker(void) {
#if !defined(__x86_64__)
    return skip_msg(ENOSYS, "SIGSYS broker register patch requires x86_64");
#else
    stack_t ss;
    memset(&ss, 0, sizeof(ss));
    ss.ss_size = 64 * 1024;
    ss.ss_sp = mmap(NULL, ss.ss_size, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (ss.ss_sp == MAP_FAILED) {
        return fail_msg(errno, "mmap sigaltstack failed");
    }
    if (sigaltstack(&ss, NULL) != 0) {
        int e = errno;
        munmap(ss.ss_sp, ss.ss_size);
        return fail_msg(e, "sigaltstack failed");
    }

    struct sigaction sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_sigaction = sigsys_broker_handler;
    sa.sa_flags = SA_SIGINFO | SA_ONSTACK;
    sigemptyset(&sa.sa_mask);
    if (sigaction(SIGSYS, &sa, NULL) != 0) {
        int e = errno;
        munmap(ss.ss_sp, ss.ss_size);
        return fail_msg(e, "sigaction(SIGSYS) failed");
    }

    struct tsync_ctx ctx;
    memset(&ctx, 0, sizeof(ctx));
    if (pipe2(ctx.ready_pipe, O_CLOEXEC) != 0 || pipe2(ctx.go_pipe, O_CLOEXEC) != 0) {
        return fail_msg(errno, "pipe2 for TSYNC worker failed");
    }

    pthread_t th;
    if (pthread_create(&th, NULL, tsync_worker, &ctx) != 0) {
        return fail_msg(errno, "pthread_create failed");
    }

    char sync_byte = 0;
    if (read(ctx.ready_pipe[0], &sync_byte, 1) != 1) {
        return fail_msg(errno, "TSYNC worker failed to become ready");
    }

    if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0) {
        return fail_msg(errno, "PR_SET_NO_NEW_PRIVS before seccomp failed");
    }

    struct sock_filter filter[] = {
        BPF_STMT(BPF_LD | BPF_W | BPF_ABS, (uint32_t)offsetof(struct seccomp_data, arch)),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, AUDIT_ARCH_X86_64, 1, 0),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ALLOW),
        BPF_STMT(BPF_LD | BPF_W | BPF_ABS, (uint32_t)offsetof(struct seccomp_data, nr)),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, SYS_getgid, 0, 1),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_TRAP),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ALLOW),
    };
    struct sock_fprog prog = {
        .len = (unsigned short)(sizeof(filter) / sizeof(filter[0])),
        .filter = filter,
    };

    long rc = syscall(SYS_seccomp, SECCOMP_SET_MODE_FILTER, SECCOMP_FILTER_FLAG_TSYNC, &prog);
    if (rc != 0) {
        int e = errno;
        sync_byte = 'G';
        (void)write(ctx.go_pipe[1], &sync_byte, 1);
        pthread_join(th, NULL);
        if (e == ENOSYS) {
            return skip_msg(e, "seccomp TSYNC unavailable");
        }
        return fail_msg(e, "seccomp(TSYNC) failed");
    }

    long main_gid = syscall(SYS_getgid);
    sync_byte = 'G';
    if (write(ctx.go_pipe[1], &sync_byte, 1) != 1) {
        return fail_msg(errno, "write go_pipe failed");
    }
    pthread_join(th, NULL);

    close(ctx.ready_pipe[0]);
    close(ctx.ready_pipe[1]);
    close(ctx.go_pipe[0]);
    close(ctx.go_pipe[1]);

    if (g_broker_bad_code) {
        return fail_msg(0, "SIGSYS delivered unexpected si_code or si_syscall");
    }
    if (main_gid != BROKER_SENTINEL_GID) {
        return fail_msg(0, "main thread syscall was not brokered via SIGSYS");
    }
    if (ctx.observed_gid != BROKER_SENTINEL_GID) {
        return fail_msg(0, "TSYNC worker thread syscall was not brokered via SIGSYS");
    }
    if (g_broker_hits < 2) {
        return fail_msg(0, "expected >= 2 SIGSYS broker invocations");
    }
    return ok("seccomp-bpf + TSYNC + SIGSYS broker verified on main and worker thread");
#endif
}

/* ------------------------------------------------------------------------- */
/* 3. PR_SET_NO_NEW_PRIVS                                                    */
/* ------------------------------------------------------------------------- */

static struct case_result test_pr_set_no_new_privs(void) {
    if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0) {
        return fail_msg(errno, "prctl(PR_SET_NO_NEW_PRIVS, 1) failed");
    }
    int v = prctl(PR_GET_NO_NEW_PRIVS, 0, 0, 0, 0);
    if (v != 1) {
        return fail_msg(errno, "prctl(PR_GET_NO_NEW_PRIVS) did not return 1");
    }
    if (prctl(PR_SET_NO_NEW_PRIVS, 0, 0, 0, 0) != -1 || errno != EINVAL) {
        return fail_msg(errno, "PR_SET_NO_NEW_PRIVS was not irreversible");
    }
    return ok("PR_SET_NO_NEW_PRIVS set and irreversible");
}

/* ------------------------------------------------------------------------- */
/* 4. Landlock monotonic filesystem restriction                              */
/* ------------------------------------------------------------------------- */

static struct case_result test_landlock_monotonic_restrict(void) {
    long abi = syscall(SYS_landlock_create_ruleset, NULL, 0, CURIE_LANDLOCK_CREATE_RULESET_VERSION);
    if (abi < 0) {
        int e = errno;
        if (e == ENOSYS || e == EOPNOTSUPP) {
            return skip_msg(e, "landlock unavailable");
        }
        return fail_msg(e, "landlock ABI version query failed");
    }

    char root[128], allow_dir[160], deny_dir[160], allow_file[192], deny_file[192];
    snprintf(root, sizeof(root), "%s/curie-ll-XXXXXX", pick_tmp_base());
    if (!mkdtemp(root)) {
        return fail_msg(errno, "mkdtemp for landlock failed");
    }
    snprintf(allow_dir, sizeof(allow_dir), "%s/allow", root);
    snprintf(deny_dir, sizeof(deny_dir), "%s/deny", root);
    snprintf(allow_file, sizeof(allow_file), "%s/ok.txt", allow_dir);
    snprintf(deny_file, sizeof(deny_file), "%s/secret.txt", deny_dir);

    struct case_result res = ok("landlock monotonic read restriction enforced");
    int allow_fd = -1, ruleset_fd = -1;

    if (mkdir(allow_dir, 0700) != 0 || mkdir(deny_dir, 0700) != 0) {
        res = fail_msg(errno, "mkdir landlock subdirs failed");
        goto cleanup;
    }
    int tmp_fd = open(allow_file, O_WRONLY | O_CREAT | O_CLOEXEC, 0600);
    if (tmp_fd < 0 || write(tmp_fd, "ok", 2) != 2) {
        res = fail_msg(errno, "create allowed file failed");
        if (tmp_fd >= 0) {
            close(tmp_fd);
        }
        goto cleanup;
    }
    close(tmp_fd);

    tmp_fd = open(deny_file, O_WRONLY | O_CREAT | O_CLOEXEC, 0600);
    if (tmp_fd < 0 || write(tmp_fd, "secret", 6) != 6) {
        res = fail_msg(errno, "create denied file failed");
        if (tmp_fd >= 0) {
            close(tmp_fd);
        }
        goto cleanup;
    }
    close(tmp_fd);

    if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0) {
        res = fail_msg(errno, "PR_SET_NO_NEW_PRIVS before landlock failed");
        goto cleanup;
    }

    struct curie_landlock_ruleset_attr attr = {
        .handled_access_fs = CURIE_LANDLOCK_ACCESS_FS_READ_FILE,
    };
    ruleset_fd = (int)syscall(SYS_landlock_create_ruleset, &attr, sizeof(attr), 0);
    if (ruleset_fd < 0) {
        res = fail_msg(errno, "landlock_create_ruleset failed");
        goto cleanup;
    }

    allow_fd = open(allow_dir, O_PATH | O_CLOEXEC);
    if (allow_fd < 0) {
        res = fail_msg(errno, "open allowed dir O_PATH failed");
        goto cleanup;
    }

    struct curie_landlock_path_beneath_attr rule = {
        .allowed_access = CURIE_LANDLOCK_ACCESS_FS_READ_FILE,
        .parent_fd = allow_fd,
    };
    if (syscall(SYS_landlock_add_rule, ruleset_fd, CURIE_LANDLOCK_RULE_PATH_BENEATH, &rule, 0) != 0) {
        res = fail_msg(errno, "landlock_add_rule failed");
        goto cleanup;
    }

    if (syscall(SYS_landlock_restrict_self, ruleset_fd, 0) != 0) {
        res = fail_msg(errno, "landlock_restrict_self failed");
        goto cleanup;
    }

    int fd_ok = open(allow_file, O_RDONLY | O_CLOEXEC);
    if (fd_ok < 0) {
        res = fail_msg(errno, "landlock blocked permitted file");
        goto cleanup;
    }
    close(fd_ok);

    int fd_deny = open(deny_file, O_RDONLY | O_CLOEXEC);
    if (fd_deny >= 0) {
        close(fd_deny);
        res = fail_msg(0, "landlock failed to block unpermitted file");
        goto cleanup;
    }
    if (errno != EACCES) {
        res = fail_msg(errno, "landlock returned unexpected errno on denied file");
        goto cleanup;
    }

    snprintf(res.detail, sizeof(res.detail), "landlock ABI v%ld enforced read restriction", abi);

cleanup:
    if (allow_fd >= 0) {
        close(allow_fd);
    }
    if (ruleset_fd >= 0) {
        close(ruleset_fd);
    }
    unlink(allow_file);
    unlink(deny_file);
    rmdir(allow_dir);
    rmdir(deny_dir);
    rmdir(root);
    return res;
}

/* ------------------------------------------------------------------------- */
/* 5. memfd_create + F_ADD_SEALS                                             */
/* ------------------------------------------------------------------------- */

static struct case_result test_memfd_create_f_add_seals(void) {
    int fd = (int)syscall(SYS_memfd_create, "curie-browser-shm", MFD_CLOEXEC | MFD_ALLOW_SEALING);
    if (fd < 0) {
        return fail_msg(errno, "memfd_create failed");
    }
    if (ftruncate(fd, 4096) != 0) {
        int e = errno;
        close(fd);
        return fail_msg(e, "ftruncate memfd failed");
    }
    char *map = mmap(NULL, 4096, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (map == MAP_FAILED) {
        int e = errno;
        close(fd);
        return fail_msg(e, "mmap memfd failed");
    }
    const char magic[] = "CURIE_SHM_SEAL_OK";
    memcpy(map, magic, sizeof(magic));
    munmap(map, 4096);

    char readback[sizeof(magic)] = {0};
    if (pread(fd, readback, sizeof(readback), 0) != (ssize_t)sizeof(readback) ||
        memcmp(readback, magic, sizeof(magic)) != 0) {
        close(fd);
        return fail_msg(errno, "memfd pread coherence mismatch");
    }

    const int seals = F_SEAL_SEAL | F_SEAL_SHRINK | F_SEAL_GROW | F_SEAL_WRITE;
    if (fcntl(fd, F_ADD_SEALS, seals) != 0) {
        int e = errno;
        close(fd);
        return fail_msg(e, "fcntl(F_ADD_SEALS) failed");
    }
    int got = fcntl(fd, F_GET_SEALS);
    if (got < 0 || (got & seals) != seals) {
        int e = errno;
        close(fd);
        return fail_msg(e, "fcntl(F_GET_SEALS) missing expected seals");
    }
    if (write(fd, "x", 1) != -1 || errno != EPERM) {
        close(fd);
        return fail_msg(errno, "sealed memfd allowed write");
    }
    if (ftruncate(fd, 8192) != -1 || errno != EPERM) {
        close(fd);
        return fail_msg(errno, "sealed memfd allowed grow");
    }
    if (ftruncate(fd, 128) != -1 || errno != EPERM) {
        close(fd);
        return fail_msg(errno, "sealed memfd allowed shrink");
    }
    void *wmap = mmap(NULL, 4096, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (wmap != MAP_FAILED) {
        munmap(wmap, 4096);
        close(fd);
        return fail_msg(0, "sealed memfd allowed writable MAP_SHARED");
    }
    if (errno != EPERM) {
        close(fd);
        return fail_msg(errno, "sealed memfd returned unexpected errno on writable mmap");
    }
    if (fcntl(fd, F_ADD_SEALS, F_SEAL_WRITE) != -1 || errno != EPERM) {
        close(fd);
        return fail_msg(errno, "F_SEAL_SEAL did not lock further seals");
    }
    close(fd);
    return ok("memfd_create + F_ADD_SEALS (SEAL|SHRINK|GROW|WRITE) enforced");
}

/* ------------------------------------------------------------------------- */
/* 6. mseal(2)                                                               */
/* ------------------------------------------------------------------------- */

static struct case_result test_mseal_immutable_mapping(void) {
    long page = sysconf(_SC_PAGESIZE);
    if (page <= 0) {
        page = 4096;
    }
    void *addr = mmap(NULL, (size_t)page, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (addr == MAP_FAILED) {
        return fail_msg(errno, "mmap before mseal failed");
    }
    volatile uint32_t *cell = (volatile uint32_t *)addr;
    *cell = 0xC0DEC0DEu;

    long rc = syscall(SYS_mseal, addr, (size_t)page, 0UL);
    if (rc != 0) {
        int e = errno;
        munmap(addr, (size_t)page);
        if (e == ENOSYS) {
            return skip_msg(e, "mseal(2) unavailable");
        }
        return fail_msg(e, "mseal(2) failed");
    }

    if (mprotect(addr, (size_t)page, PROT_READ) != -1 || errno != EPERM) {
        return fail_msg(errno, "mseal failed to block mprotect");
    }
    if (munmap(addr, (size_t)page) != -1 || errno != EPERM) {
        return fail_msg(errno, "mseal failed to block munmap");
    }
    if (*cell != 0xC0DEC0DEu) {
        return fail_msg(0, "mseal mapping contents corrupted");
    }
    return ok("mseal(2) blocked mprotect and munmap with EPERM");
}

/* ------------------------------------------------------------------------- */
/* 7. SOCK_SEQPACKET + SCM_RIGHTS                                            */
/* ------------------------------------------------------------------------- */

static struct case_result test_unix_seqpacket_scm_rights(void) {
    int sv[2] = {-1, -1};
    if (socketpair(AF_UNIX, SOCK_SEQPACKET | SOCK_CLOEXEC, 0, sv) != 0) {
        return fail_msg(errno, "socketpair(SOCK_SEQPACKET) failed");
    }

    const char m1[] = "alpha";
    const char m2[] = "bravo-msg";
    if (send(sv[0], m1, sizeof(m1) - 1, 0) != (ssize_t)(sizeof(m1) - 1) ||
        send(sv[0], m2, sizeof(m2) - 1, 0) != (ssize_t)(sizeof(m2) - 1)) {
        int e = errno;
        close(sv[0]);
        close(sv[1]);
        return fail_msg(e, "SEQPACKET send failed");
    }

    char rbuf[64];
    ssize_t n1 = recv(sv[1], rbuf, sizeof(rbuf), 0);
    if (n1 != (ssize_t)(sizeof(m1) - 1) || memcmp(rbuf, m1, (size_t)n1) != 0) {
        close(sv[0]);
        close(sv[1]);
        return fail_msg(errno, "SEQPACKET failed to preserve first message boundary");
    }
    ssize_t n2 = recv(sv[1], rbuf, sizeof(rbuf), 0);
    if (n2 != (ssize_t)(sizeof(m2) - 1) || memcmp(rbuf, m2, (size_t)n2) != 0) {
        close(sv[0]);
        close(sv[1]);
        return fail_msg(errno, "SEQPACKET failed to preserve second message boundary");
    }

    int mfd = (int)syscall(SYS_memfd_create, "curie-ipc-fd", MFD_CLOEXEC);
    if (mfd < 0) {
        int e = errno;
        close(sv[0]);
        close(sv[1]);
        return fail_msg(e, "memfd_create for SCM_RIGHTS failed");
    }
    const char payload[] = "IPC_SCM_RIGHTS_OK";
    if (write(mfd, payload, sizeof(payload)) != (ssize_t)sizeof(payload)) {
        int e = errno;
        close(mfd);
        close(sv[0]);
        close(sv[1]);
        return fail_msg(e, "write payload to memfd failed");
    }

    char data_out = 'F';
    struct iovec iov_out = {.iov_base = &data_out, .iov_len = 1};
    union {
        char buf[CMSG_SPACE(sizeof(int))];
        struct cmsghdr align;
    } cmsg_out;
    memset(&cmsg_out, 0, sizeof(cmsg_out));

    struct msghdr msg_out;
    memset(&msg_out, 0, sizeof(msg_out));
    msg_out.msg_iov = &iov_out;
    msg_out.msg_iovlen = 1;
    msg_out.msg_control = cmsg_out.buf;
    msg_out.msg_controllen = sizeof(cmsg_out.buf);

    struct cmsghdr *cm = CMSG_FIRSTHDR(&msg_out);
    cm->cmsg_level = SOL_SOCKET;
    cm->cmsg_type = SCM_RIGHTS;
    cm->cmsg_len = CMSG_LEN(sizeof(int));
    memcpy(CMSG_DATA(cm), &mfd, sizeof(int));

    if (sendmsg(sv[0], &msg_out, 0) != 1) {
        int e = errno;
        close(mfd);
        close(sv[0]);
        close(sv[1]);
        return fail_msg(e, "sendmsg SCM_RIGHTS failed");
    }
    close(mfd);

    char data_in = 0;
    struct iovec iov_in = {.iov_base = &data_in, .iov_len = 1};
    union {
        char buf[CMSG_SPACE(sizeof(int))];
        struct cmsghdr align;
    } cmsg_in;
    memset(&cmsg_in, 0, sizeof(cmsg_in));

    struct msghdr msg_in;
    memset(&msg_in, 0, sizeof(msg_in));
    msg_in.msg_iov = &iov_in;
    msg_in.msg_iovlen = 1;
    msg_in.msg_control = cmsg_in.buf;
    msg_in.msg_controllen = sizeof(cmsg_in.buf);

    if (recvmsg(sv[1], &msg_in, MSG_CMSG_CLOEXEC) != 1) {
        int e = errno;
        close(sv[0]);
        close(sv[1]);
        return fail_msg(e, "recvmsg SCM_RIGHTS failed");
    }

    int got_fd = -1;
    for (struct cmsghdr *c = CMSG_FIRSTHDR(&msg_in); c; c = CMSG_NXTHDR(&msg_in, c)) {
        if (c->cmsg_level == SOL_SOCKET && c->cmsg_type == SCM_RIGHTS &&
            c->cmsg_len >= CMSG_LEN(sizeof(int))) {
            memcpy(&got_fd, CMSG_DATA(c), sizeof(int));
            break;
        }
    }
    close(sv[0]);
    close(sv[1]);
    if (got_fd < 0) {
        return fail_msg(0, "recvmsg did not deliver SCM_RIGHTS fd");
    }
    char verify[sizeof(payload)] = {0};
    ssize_t rn = pread(got_fd, verify, sizeof(verify), 0);
    close(got_fd);
    if (rn != (ssize_t)sizeof(payload) || memcmp(verify, payload, sizeof(payload)) != 0) {
        return fail_msg(errno, "SCM_RIGHTS memfd readback mismatch");
    }
    return ok("SOCK_SEQPACKET boundaries and SCM_RIGHTS fd passing verified");
}

/* ------------------------------------------------------------------------- */
/* 8. inotify                                                                */
/* ------------------------------------------------------------------------- */

static struct case_result test_inotify_watch_events(void) {
    char dir[128], path[160];
    snprintf(dir, sizeof(dir), "%s/curie-ino-XXXXXX", pick_tmp_base());
    if (!mkdtemp(dir)) {
        return fail_msg(errno, "mkdtemp for inotify failed");
    }
    snprintf(path, sizeof(path), "%s/watch.tmp", dir);

    int ifd = inotify_init1(IN_CLOEXEC | IN_NONBLOCK);
    if (ifd < 0) {
        int e = errno;
        rmdir(dir);
        return fail_msg(e, "inotify_init1 failed");
    }
    int wd = inotify_add_watch(ifd, dir, IN_CREATE | IN_CLOSE_WRITE | IN_DELETE);
    if (wd < 0) {
        int e = errno;
        close(ifd);
        rmdir(dir);
        return fail_msg(e, "inotify_add_watch failed");
    }

    int fd = open(path, O_WRONLY | O_CREAT | O_CLOEXEC, 0600);
    if (fd < 0 || write(fd, "ev", 2) != 2) {
        int e = errno;
        if (fd >= 0) {
            close(fd);
        }
        unlink(path);
        close(ifd);
        rmdir(dir);
        return fail_msg(e, "inotify trigger write failed");
    }
    close(fd);
    unlink(path);

    uint32_t seen_mask = 0;
    for (int attempt = 0; attempt < 5 && (seen_mask & (IN_CREATE | IN_CLOSE_WRITE | IN_DELETE)) !=
                                             (IN_CREATE | IN_CLOSE_WRITE | IN_DELETE);
         attempt++) {
        struct pollfd pfd = {.fd = ifd, .events = POLLIN, .revents = 0};
        if (poll(&pfd, 1, 200) <= 0) {
            break;
        }
        char evbuf[4096] __attribute__((aligned(__alignof__(struct inotify_event))));
        ssize_t n = read(ifd, evbuf, sizeof(evbuf));
        if (n <= 0) {
            break;
        }
        for (ssize_t off = 0; off < n;) {
            const struct inotify_event *ev = (const struct inotify_event *)(evbuf + off);
            if (ev->len > 0 && strcmp(ev->name, "watch.tmp") == 0) {
                seen_mask |= ev->mask;
            }
            off += (ssize_t)(sizeof(*ev) + ev->len);
        }
    }

    close(ifd);
    rmdir(dir);
    if ((seen_mask & IN_CREATE) == 0 || (seen_mask & IN_CLOSE_WRITE) == 0 ||
        (seen_mask & IN_DELETE) == 0) {
        char msg[128];
        snprintf(msg, sizeof(msg), "inotify missing events, seen_mask=0x%x", seen_mask);
        return fail_msg(0, msg);
    }
    return ok("inotify delivered IN_CREATE, IN_CLOSE_WRITE, and IN_DELETE");
}

/* ------------------------------------------------------------------------- */
/* 9. Wasm-style SIGSEGV guard-page recovery                                 */
/* ------------------------------------------------------------------------- */

static sigjmp_buf g_wasm_jmp;
static volatile sig_atomic_t g_wasm_faulted = 0;
static volatile uintptr_t g_wasm_fault_addr = 0;

static void wasm_sigsegv_handler(int signo, siginfo_t *info, void *uctx) {
    (void)signo;
    (void)uctx;
    g_wasm_faulted = 1;
    g_wasm_fault_addr = info ? (uintptr_t)info->si_addr : 0;
    siglongjmp(g_wasm_jmp, 1);
}

static struct case_result test_wasm_sigsegv_guard_recovery(void) {
    long page = sysconf(_SC_PAGESIZE);
    if (page <= 0) {
        page = 4096;
    }
    const size_t reserve = 64UL * 1024UL * 1024UL;
    uint8_t *base = mmap(NULL, reserve, PROT_NONE, MAP_PRIVATE | MAP_ANONYMOUS | MAP_NORESERVE, -1, 0);
    if (base == MAP_FAILED) {
        return fail_msg(errno, "mmap 64MiB Wasm guard region failed");
    }
    if (mprotect(base, (size_t)page, PROT_READ | PROT_WRITE) != 0) {
        int e = errno;
        munmap(base, reserve);
        return fail_msg(e, "mprotect first Wasm page RW failed");
    }
    *(volatile uint32_t *)base = 0x12345678u;

    stack_t ss;
    memset(&ss, 0, sizeof(ss));
    ss.ss_size = 64 * 1024;
    ss.ss_sp = mmap(NULL, ss.ss_size, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (ss.ss_sp == MAP_FAILED) {
        int e = errno;
        munmap(base, reserve);
        return fail_msg(e, "mmap sigaltstack for Wasm trap failed");
    }
    if (sigaltstack(&ss, NULL) != 0) {
        int e = errno;
        munmap(ss.ss_sp, ss.ss_size);
        munmap(base, reserve);
        return fail_msg(e, "sigaltstack for Wasm trap failed");
    }

    struct sigaction sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_sigaction = wasm_sigsegv_handler;
    sa.sa_flags = SA_SIGINFO | SA_ONSTACK;
    sigemptyset(&sa.sa_mask);
    if (sigaction(SIGSEGV, &sa, NULL) != 0) {
        int e = errno;
        munmap(ss.ss_sp, ss.ss_size);
        munmap(base, reserve);
        return fail_msg(e, "sigaction(SIGSEGV) failed");
    }

    volatile uint8_t *guard = base + (size_t)page;
    g_wasm_faulted = 0;
    g_wasm_fault_addr = 0;

    if (sigsetjmp(g_wasm_jmp, 1) == 0) {
        *guard = 0xAA;
        munmap(ss.ss_sp, ss.ss_size);
        munmap(base, reserve);
        return fail_msg(0, "write to PROT_NONE guard page did not fault");
    }

    uintptr_t faddr = g_wasm_fault_addr;
    if (!g_wasm_faulted || faddr < (uintptr_t)guard || faddr >= (uintptr_t)base + reserve) {
        munmap(ss.ss_sp, ss.ss_size);
        munmap(base, reserve);
        return fail_msg(0, "SIGSEGV si_addr outside Wasm guard region");
    }

    if (mprotect((void *)guard, (size_t)page, PROT_READ | PROT_WRITE) != 0) {
        int e = errno;
        munmap(ss.ss_sp, ss.ss_size);
        munmap(base, reserve);
        return fail_msg(e, "mprotect guard page RW during recovery failed");
    }
    *guard = 0x5A;
    bool recovered_ok = (*(volatile uint32_t *)base == 0x12345678u && *guard == 0x5A);

    munmap(ss.ss_sp, ss.ss_size);
    munmap(base, reserve);
    if (!recovered_ok) {
        return fail_msg(0, "Wasm memory contents mismatch after guard recovery");
    }
    return ok("Wasm-style 64MiB guard-page SIGSEGV caught and recovered");
}

/* ------------------------------------------------------------------------- */
/* 10. SQLite/file persistence (flock/fcntl lock + fsync + atomic rename)    */
/* ------------------------------------------------------------------------- */

static struct case_result test_sqlite_file_persistence(void) {
    char dir[128], db_path[160], tmp_path[160];
    snprintf(dir, sizeof(dir), "%s/curie-db-XXXXXX", pick_tmp_base());
    if (!mkdtemp(dir)) {
        return fail_msg(errno, "mkdtemp for persistence test failed");
    }
    snprintf(db_path, sizeof(db_path), "%s/profile.sqlite", dir);
    snprintf(tmp_path, sizeof(tmp_path), "%s/profile.sqlite.tmp", dir);

    struct case_result res = ok("SQLite-style fcntl lock, fsync, and atomic rename persisted");
    int fd = open(tmp_path, O_RDWR | O_CREAT | O_TRUNC | O_CLOEXEC, 0600);
    if (fd < 0) {
        res = fail_msg(errno, "open persistence temp file failed");
        goto cleanup;
    }

    struct flock fl;
    memset(&fl, 0, sizeof(fl));
    fl.l_type = F_WRLCK;
    fl.l_whence = SEEK_SET;
    fl.l_start = 0;
    fl.l_len = 512;
    if (fcntl(fd, F_SETLK, &fl) != 0) {
        res = fail_msg(errno, "fcntl(F_SETLK, F_WRLCK) failed");
        close(fd);
        goto cleanup;
    }

    const char header[] = "SQLite format 3\0CURIE_BROWSER_PERSIST_V1";
    if (write(fd, header, sizeof(header)) != (ssize_t)sizeof(header)) {
        res = fail_msg(errno, "write persistence header failed");
        close(fd);
        goto cleanup;
    }
    if (fsync(fd) != 0) {
        res = fail_msg(errno, "fsync temp file failed");
        close(fd);
        goto cleanup;
    }
    fl.l_type = F_UNLCK;
    if (fcntl(fd, F_SETLK, &fl) != 0) {
        res = fail_msg(errno, "fcntl(F_SETLK, F_UNLCK) failed");
        close(fd);
        goto cleanup;
    }
    close(fd);

    if (rename(tmp_path, db_path) != 0) {
        res = fail_msg(errno, "atomic rename failed");
        goto cleanup;
    }
    int dfd = open(dir, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    if (dfd >= 0) {
        int sr = fsync(dfd);
        int se = errno;
        close(dfd);
        if (sr != 0 && se != EINVAL) {
            res = fail_msg(se, "directory fsync failed");
            goto cleanup;
        }
    }

    int rfd = open(db_path, O_RDONLY | O_CLOEXEC);
    if (rfd < 0) {
        res = fail_msg(errno, "reopen persisted file failed");
        goto cleanup;
    }
    char verify[sizeof(header)] = {0};
    ssize_t n = read(rfd, verify, sizeof(verify));
    struct stat st;
    int st_rc = fstat(rfd, &st);
    close(rfd);
    if (n != (ssize_t)sizeof(header) || memcmp(verify, header, sizeof(header)) != 0 ||
        st_rc != 0 || st.st_size != (off_t)sizeof(header)) {
        res = fail_msg(errno, "persisted file verification mismatch");
    }

cleanup:
    unlink(tmp_path);
    unlink(db_path);
    rmdir(dir);
    return res;
}

/* ------------------------------------------------------------------------- */
/* 11. zswap / memory-pressure safety                                        */
/* ------------------------------------------------------------------------- */

static size_t g_pressure_mb = 8;

static struct case_result test_zswap_memory_pressure_safety(void) {
    char meminfo[4096];
    if (!read_all_small("/proc/meminfo", meminfo, sizeof(meminfo))) {
        return fail_msg(errno, "read /proc/meminfo failed");
    }
    if (!strstr(meminfo, "MemTotal:")) {
        return fail_msg(0, "/proc/meminfo missing MemTotal");
    }

    char zswap_param[32] = "absent";
    char zswap_raw[32] = {0};
    if (read_all_small("/sys/module/zswap/parameters/enabled", zswap_raw, sizeof(zswap_raw))) {
        size_t len = strlen(zswap_raw);
        while (len > 0 && (zswap_raw[len - 1] == '\n' || zswap_raw[len - 1] == '\r')) {
            zswap_raw[--len] = '\0';
        }
        snprintf(zswap_param, sizeof(zswap_param), "%s", zswap_raw[0] ? zswap_raw : "empty");
    }

    const size_t pressure_mb = (g_pressure_mb >= 1 && g_pressure_mb <= 256) ? g_pressure_mb : 8;
    const size_t size = pressure_mb * 1024UL * 1024UL;
    uint8_t *buf = mmap(NULL, size, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (buf == MAP_FAILED) {
        return fail_msg(errno, "mmap pressure buffer failed");
    }
    for (size_t off = 0; off < size; off += 4096) {
        buf[off] = (uint8_t)((off >> 12) & 0xFF);
    }
    if (madvise(buf, size, MADV_DONTNEED) != 0) {
        int e = errno;
        munmap(buf, size);
        return fail_msg(e, "madvise(MADV_DONTNEED) failed");
    }
    bool zero_ok = true;
    for (size_t off = 0; off < size; off += 4096) {
        if (buf[off] != 0) {
            zero_ok = false;
            break;
        }
    }
    munmap(buf, size);
    if (!zero_ok) {
        return fail_msg(0, "MADV_DONTNEED page was not zeroed on refault");
    }

    char msg[128];
    snprintf(msg, sizeof(msg), "%zuMiB reclaim cycle clean (zswap=%s pressure_mb=%zu)",
             pressure_mb, zswap_param, pressure_mb);
    return ok(msg);
}

static const struct probe_case kCases[] = {
    {"ns_user_pid_net_ns", false, true, test_ns_user_pid_net_ns},
    {"seccomp_bpf_tsync_sigsys_broker", true, true, test_seccomp_bpf_tsync_sigsys_broker},
    {"pr_set_no_new_privs", true, true, test_pr_set_no_new_privs},
    {"landlock_monotonic_restrict", false, true, test_landlock_monotonic_restrict},
    {"memfd_create_f_add_seals", true, true, test_memfd_create_f_add_seals},
    {"mseal_immutable_mapping", false, true, test_mseal_immutable_mapping},
    {"unix_seqpacket_scm_rights", true, true, test_unix_seqpacket_scm_rights},
    {"inotify_watch_events", true, true, test_inotify_watch_events},
    {"wasm_sigsegv_guard_recovery", true, true, test_wasm_sigsegv_guard_recovery},
    {"sqlite_file_persistence", true, true, test_sqlite_file_persistence},
    {"zswap_memory_pressure_safety", false, true, test_zswap_memory_pressure_safety},
};

static struct case_result run_case_isolated(const struct probe_case *tc) {
    int pfd[2];
    if (pipe2(pfd, O_CLOEXEC) != 0) {
        return fail_msg(errno, "pipe2 for case isolation failed");
    }
    pid_t pid = fork();
    if (pid < 0) {
        int e = errno;
        close(pfd[0]);
        close(pfd[1]);
        return fail_msg(e, "fork for case isolation failed");
    }
    if (pid == 0) {
        close(pfd[0]);
        alarm(CASE_TIMEOUT_SEC);
        struct case_result r = tc->fn();
        (void)write(pfd[1], &r, sizeof(r));
        close(pfd[1]);
        _exit(r.status == STATUS_FAIL ? 1 : 0);
    }

    close(pfd[1]);
    struct case_result out;
    memset(&out, 0, sizeof(out));
    ssize_t got = 0;
    while (got < (ssize_t)sizeof(out)) {
        ssize_t n = read(pfd[0], ((uint8_t *)&out) + got, sizeof(out) - (size_t)got);
        if (n < 0 && errno == EINTR) {
            continue;
        }
        if (n <= 0) {
            break;
        }
        got += n;
    }
    close(pfd[0]);

    int status = 0;
    while (waitpid(pid, &status, 0) < 0 && errno == EINTR) {
    }
    if (got != (ssize_t)sizeof(out)) {
        out = fail_msg(0, "case child did not emit result");
        if (WIFSIGNALED(status)) {
            out.sig = WTERMSIG(status);
            snprintf(out.detail, sizeof(out.detail), "case terminated by signal %d", out.sig);
        }
    }
    return out;
}

int main(int argc, char **argv) {
    int stage = 2;
    bool json_mode = false;
    bool no_sandbox = false;

    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--stage") == 0 && i + 1 < argc) {
            stage = atoi(argv[++i]);
        } else if (strcmp(argv[i], "--stage=1") == 0) {
            stage = 1;
        } else if (strcmp(argv[i], "--stage=2") == 0) {
            stage = 2;
        } else if (strcmp(argv[i], "--json") == 0) {
            json_mode = true;
        } else if (strcmp(argv[i], "--no-sandbox") == 0) {
            no_sandbox = true;
        } else if (strcmp(argv[i], "--pressure-mb") == 0 && i + 1 < argc) {
            long parsed_mb = strtol(argv[++i], NULL, 10);
            if (parsed_mb < 1 || parsed_mb > 256) {
                fprintf(stderr, "Invalid --pressure-mb %ld (expected 1..256)\n", parsed_mb);
                return 1;
            }
            g_pressure_mb = (size_t)parsed_mb;
        } else if (strcmp(argv[i], "--help") == 0 || strcmp(argv[i], "-h") == 0) {
            fprintf(stderr, "Usage: %s [--stage 1|2] [--json] [--no-sandbox] [--pressure-mb 1..256]\n", argv[0]);
            return 0;
        } else {
            fprintf(stderr, "Unknown argument: %s\n", argv[i]);
            return 1;
        }
    }

    if (stage != 1 && stage != 2) {
        fprintf(stderr, "Invalid --stage %d (expected 1 or 2)\n", stage);
        return 1;
    }

    /* Stage 2 strictly forbids --no-sandbox exemptions. */
    if (stage == 2 && no_sandbox) {
        if (json_mode) {
            printf("%s{\"schema\":\"curie-browser-probe/v1\",\"stage\":2,\"no_sandbox_requested\":true,\"stage2_exemptions\":1,\"verdict\":\"fail\",\"error\":\"--no-sandbox is forbidden in Stage 2\",\"cases\":[]}\n", JSON_PREFIX);
        } else {
            fprintf(stderr, "FAIL: --no-sandbox is forbidden in Stage 2\n");
        }
        return 1;
    }

    /* When booted directly as /sbin/init (PID 1), emit JSON by default. */
    if (getpid() == 1) {
        json_mode = true;
    }

    struct utsname uts;
    memset(&uts, 0, sizeof(uts));
    (void)uname(&uts);

    const size_t total = sizeof(kCases) / sizeof(kCases[0]);
    size_t passed = 0, skipped = 0, failed = 0, mandatory_failures = 0;

    if (json_mode) {
        printf("%s{\"schema\":\"curie-browser-probe/v1\",\"stage\":%d,\"no_sandbox_requested\":%s,\"stage2_exemptions\":0,\"target_kernel\":{\"sysname\":",
               JSON_PREFIX, stage, no_sandbox ? "true" : "false");
        json_print_escaped(uts.sysname);
        fputs(",\"release\":", stdout);
        json_print_escaped(uts.release);
        fputs(",\"machine\":", stdout);
        json_print_escaped(uts.machine);
        fputs("},\"cases\":[", stdout);
    }

    for (size_t i = 0; i < total; i++) {
        const struct probe_case *tc = &kCases[i];
        bool mandatory = (stage == 2) ? tc->stage2_mandatory : tc->stage1_mandatory;
        struct case_result r = run_case_isolated(tc);

        if (r.status == STATUS_PASS) {
            passed++;
        } else if (r.status == STATUS_SKIP) {
            skipped++;
            if (mandatory) {
                mandatory_failures++;
            }
        } else {
            failed++;
            if (mandatory) {
                mandatory_failures++;
            }
        }

        if (json_mode) {
            if (i > 0) {
                putchar(',');
            }
            printf("{\"name\":");
            json_print_escaped(tc->name);
            printf(",\"status\":\"%s\",\"mandatory\":%s,\"errno\":%d,\"signal\":%d,\"detail\":",
                   status_name(r.status), mandatory ? "true" : "false", r.err, r.sig);
            json_print_escaped(r.detail);
            putchar('}');
        } else {
            printf("%-5s %-34s (mandatory=%d errno=%d sig=%d) %s\n",
                   status_name(r.status), tc->name, mandatory ? 1 : 0, r.err, r.sig, r.detail);
        }
    }

    const char *verdict = (mandatory_failures == 0 && failed == 0) ? "pass" : "fail";
    if (json_mode) {
        printf("],\"passed\":%zu,\"skipped\":%zu,\"failed\":%zu,\"mandatory_failures\":%zu,\"total\":%zu,\"verdict\":\"%s\"}\n",
               passed, skipped, failed, mandatory_failures, total, verdict);
    } else {
        printf("stage=%d passed=%zu skipped=%zu failed=%zu mandatory_failures=%zu total=%zu verdict=%s\n",
               stage, passed, skipped, failed, mandatory_failures, total, verdict);
    }
    fflush(stdout);

    return (mandatory_failures == 0 && failed == 0) ? 0 : 1;
}
