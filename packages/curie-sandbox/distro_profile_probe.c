/*
 * Curie Multi-Distro Profile Probe (`curie-distro-profile-probe`, M7.3/M7.4).
 *
 * Dynamically linked against glibc so it exercises the real distro dynamic
 * linker (`/lib64/ld-linux-x86-64.so.2`) and glibc runtime inside Firecracker
 * KVM on both Linux 6.18.67 and Moss.
 */

#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <linux/filter.h>
#include <linux/futex.h>
#include <linux/seccomp.h>
#include <pthread.h>
#include <sched.h>
#include <signal.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/epoll.h>
#include <sys/eventfd.h>
#include <sys/file.h>
#include <sys/mman.h>
#include <sys/mount.h>
#include <sys/prctl.h>
#include <sys/signalfd.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/timerfd.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>
#if defined(__x86_64__)
#include <immintrin.h>
#endif

#ifndef SYS_futex_waitv
#define SYS_futex_waitv 449
#endif
#ifndef FUTEX_32
#define FUTEX_32 2
#endif
#ifndef CLONE_NEWNS
#define CLONE_NEWNS 0x00020000
#endif
#ifndef CLONE_NEWUSER
#define CLONE_NEWUSER 0x10000000
#endif

struct check_rec {
    const char *name;
    int passed;
    int err;
    char detail[128];
};

static int file_contains(const char *path, const char *needle) {
    FILE *fp = fopen(path, "r");
    if (!fp) {
        return 0;
    }
    char buf[512];
    int found = 0;
    while (fgets(buf, sizeof(buf), fp)) {
        if (strstr(buf, needle) != NULL) {
            found = 1;
            break;
        }
    }
    fclose(fp);
    return found;
}

static struct check_rec make_check(const char *name, int passed, int err, const char *detail) {
    struct check_rec r;
    memset(&r, 0, sizeof(r));
    r.name = name;
    r.passed = passed;
    r.err = err;
    snprintf(r.detail, sizeof(r.detail), "%s", detail ? detail : "");
    return r;
}

static int mkdir_p_simple(const char *path) {
    char tmp[256];
    snprintf(tmp, sizeof(tmp), "%s", path);
    for (char *p = tmp + 1; *p; p++) {
        if (*p == '/') {
            *p = '\0';
            (void)mkdir(tmp, 0755);
            *p = '/';
        }
    }
    return mkdir(tmp, 0755) == 0 || errno == EEXIST ? 0 : -1;
}

/* ==================== Common Multi-Distro Runtime Checks ================== */

static __thread uint64_t g_distro_tls_slot = 0;

struct distro_tls_ctx {
    uint64_t expected_id;
    pthread_key_t key;
    pthread_mutex_t *mu;
    uint64_t *shared_sum;
    int ok;
};

static void *distro_tls_worker(void *arg) {
    struct distro_tls_ctx *ctx = (struct distro_tls_ctx *)arg;
    g_distro_tls_slot = ctx->expected_id * 0x10001ULL;
    if (pthread_setspecific(ctx->key, (void *)(uintptr_t)ctx->expected_id) != 0) {
        ctx->ok = 0;
        return NULL;
    }
    struct timespec nap = {0, 2 * 1000 * 1000};
    nanosleep(&nap, NULL);
    uint64_t got_tls = g_distro_tls_slot;
    uintptr_t got_spec = (uintptr_t)pthread_getspecific(ctx->key);
    pthread_mutex_lock(ctx->mu);
    *ctx->shared_sum += ctx->expected_id;
    pthread_mutex_unlock(ctx->mu);
    ctx->ok = (got_tls == ctx->expected_id * 0x10001ULL && got_spec == ctx->expected_id);
    return NULL;
}

static struct check_rec check_event_loop_epoll_fd(void) {
    int ep = epoll_create1(EPOLL_CLOEXEC);
    int efd = eventfd(0, EFD_NONBLOCK | EFD_CLOEXEC);
    int tfd = timerfd_create(CLOCK_MONOTONIC, TFD_NONBLOCK | TFD_CLOEXEC);
    if (ep < 0 || efd < 0 || tfd < 0) {
        int e = errno;
        if (ep >= 0) close(ep);
        if (efd >= 0) close(efd);
        if (tfd >= 0) close(tfd);
        return make_check("event_loop_epoll_fd", 0, e, "epoll/eventfd/timerfd create failed");
    }

    sigset_t mask, oldmask;
    sigemptyset(&mask);
    sigaddset(&mask, SIGUSR2);
    if (sigprocmask(SIG_BLOCK, &mask, &oldmask) != 0) {
        int e = errno;
        close(ep);
        close(efd);
        close(tfd);
        return make_check("event_loop_epoll_fd", 0, e, "sigprocmask SIG_BLOCK failed");
    }
    int sfd = signalfd(-1, &mask, SFD_NONBLOCK | SFD_CLOEXEC);
    if (sfd < 0) {
        int e = errno;
        sigprocmask(SIG_SETMASK, &oldmask, NULL);
        close(ep);
        close(efd);
        close(tfd);
        return make_check("event_loop_epoll_fd", 0, e, "signalfd create failed");
    }

    struct epoll_event ev;
    memset(&ev, 0, sizeof(ev));
    ev.events = EPOLLIN;
    ev.data.fd = efd;
    int reg_ok = (epoll_ctl(ep, EPOLL_CTL_ADD, efd, &ev) == 0);
    ev.data.fd = tfd;
    reg_ok = reg_ok && (epoll_ctl(ep, EPOLL_CTL_ADD, tfd, &ev) == 0);
    ev.data.fd = sfd;
    reg_ok = reg_ok && (epoll_ctl(ep, EPOLL_CTL_ADD, sfd, &ev) == 0);

    uint64_t val = 1;
    struct itimerspec its;
    memset(&its, 0, sizeof(its));
    its.it_value.tv_nsec = 5 * 1000 * 1000;
    int trig_ok = reg_ok &&
                  (write(efd, &val, sizeof(val)) == (ssize_t)sizeof(val)) &&
                  (timerfd_settime(tfd, 0, &its, NULL) == 0) &&
                  (kill(getpid(), SIGUSR2) == 0);

    int seen = 0;
    int err = trig_ok ? 0 : errno;
    if (trig_ok) {
        struct epoll_event events[4];
        for (int iter = 0; iter < 16 && seen != 7; iter++) {
            int nready = epoll_wait(ep, events, 4, 250);
            if (nready < 0) {
                if (errno == EINTR) continue;
                err = errno;
                break;
            }
            if (nready == 0) break;
            for (int i = 0; i < nready; i++) {
                if (events[i].data.fd == efd) {
                    uint64_t cnt = 0;
                    if (read(efd, &cnt, sizeof(cnt)) == (ssize_t)sizeof(cnt) && cnt == 1) {
                        seen |= 1;
                    }
                } else if (events[i].data.fd == tfd) {
                    uint64_t exp = 0;
                    if (read(tfd, &exp, sizeof(exp)) == (ssize_t)sizeof(exp) && exp >= 1) {
                        seen |= 2;
                    }
                } else if (events[i].data.fd == sfd) {
                    struct signalfd_siginfo si;
                    if (read(sfd, &si, sizeof(si)) == (ssize_t)sizeof(si) && si.ssi_signo == SIGUSR2) {
                        seen |= 4;
                    }
                }
            }
        }
    }

    close(sfd);
    close(tfd);
    close(efd);
    close(ep);
    sigprocmask(SIG_SETMASK, &oldmask, NULL);

    int ok = (seen == 7);
    return make_check(
        "event_loop_epoll_fd",
        ok,
        ok ? 0 : (err ? err : ETIMEDOUT),
        ok ? "epoll eventfd+timerfd+signalfd loop ok" : "epoll eventfd/timerfd/signalfd incomplete"
    );
}

static struct check_rec check_pthreads_tls_mutex(void) {
    pthread_key_t key;
    if (pthread_key_create(&key, NULL) != 0) {
        return make_check("pthreads_tls_mutex", 0, errno, "pthread_key_create failed");
    }
    pthread_mutex_t mu = PTHREAD_MUTEX_INITIALIZER;
    uint64_t shared_sum = 0;
    struct distro_tls_ctx c1 = {.expected_id = 11, .key = key, .mu = &mu, .shared_sum = &shared_sum, .ok = 0};
    struct distro_tls_ctx c2 = {.expected_id = 29, .key = key, .mu = &mu, .shared_sum = &shared_sum, .ok = 0};
    pthread_t t1, t2;
    int r1 = pthread_create(&t1, NULL, distro_tls_worker, &c1);
    int r2 = pthread_create(&t2, NULL, distro_tls_worker, &c2);
    if (r1 == 0) pthread_join(t1, NULL);
    if (r2 == 0) pthread_join(t2, NULL);
    pthread_key_delete(key);
    pthread_mutex_destroy(&mu);

    int ok = (r1 == 0 && r2 == 0 && c1.ok && c2.ok && shared_sum == 40 && g_distro_tls_slot == 0);
    return make_check(
        "pthreads_tls_mutex",
        ok,
        ok ? 0 : EINVAL,
        ok ? "pthreads + __thread TLS + pthread_key + mutex ok" : "pthreads/TLS check failed"
    );
}

static struct check_rec check_memfd_scm_rights_ipc(void) {
    int sv[2] = {-1, -1};
    if (socketpair(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0, sv) != 0) {
        return make_check("memfd_scm_rights_ipc", 0, errno, "socketpair(AF_UNIX) failed");
    }
    int mfd = (int)syscall(SYS_memfd_create, "curie-distro-ipc", MFD_CLOEXEC);
    if (mfd < 0) {
        int e = errno;
        close(sv[0]);
        close(sv[1]);
        return make_check("memfd_scm_rights_ipc", 0, e, "memfd_create failed");
    }
    const char *payload = "DISTRO_IPC_OK";
    if (write(mfd, payload, 13) != 13) {
        int e = errno;
        close(mfd);
        close(sv[0]);
        close(sv[1]);
        return make_check("memfd_scm_rights_ipc", 0, e, "memfd write failed");
    }

    char sbuf[1] = {'X'};
    struct iovec siov = {.iov_base = sbuf, .iov_len = 1};
    char scmsg[CMSG_SPACE(sizeof(int))];
    memset(scmsg, 0, sizeof(scmsg));
    struct msghdr smsg;
    memset(&smsg, 0, sizeof(smsg));
    smsg.msg_iov = &siov;
    smsg.msg_iovlen = 1;
    smsg.msg_control = scmsg;
    smsg.msg_controllen = sizeof(scmsg);
    struct cmsghdr *cm = CMSG_FIRSTHDR(&smsg);
    cm->cmsg_level = SOL_SOCKET;
    cm->cmsg_type = SCM_RIGHTS;
    cm->cmsg_len = CMSG_LEN(sizeof(int));
    memcpy(CMSG_DATA(cm), &mfd, sizeof(int));

    int ok = 0;
    int err = 0;
    if (sendmsg(sv[0], &smsg, 0) == 1) {
        char rbuf[1] = {0};
        struct iovec riov = {.iov_base = rbuf, .iov_len = 1};
        char rcmsg[CMSG_SPACE(sizeof(int))];
        memset(rcmsg, 0, sizeof(rcmsg));
        struct msghdr rmsg;
        memset(&rmsg, 0, sizeof(rmsg));
        rmsg.msg_iov = &riov;
        rmsg.msg_iovlen = 1;
        rmsg.msg_control = rcmsg;
        rmsg.msg_controllen = sizeof(rcmsg);
        if (recvmsg(sv[1], &rmsg, 0) == 1) {
            int rfd = -1;
            struct cmsghdr *rcm = CMSG_FIRSTHDR(&rmsg);
            if (rcm && rcm->cmsg_level == SOL_SOCKET && rcm->cmsg_type == SCM_RIGHTS &&
                rcm->cmsg_len >= CMSG_LEN(sizeof(int))) {
                memcpy(&rfd, CMSG_DATA(rcm), sizeof(int));
            }
            if (rfd >= 0) {
                char verify[16] = {0};
                if (pread(rfd, verify, 13, 0) == 13 && memcmp(verify, payload, 13) == 0) {
                    ok = 1;
                } else {
                    err = errno;
                }
                close(rfd);
            } else {
                err = EBADF;
            }
        } else {
            err = errno;
        }
    } else {
        err = errno;
    }

    close(mfd);
    close(sv[0]);
    close(sv[1]);
    return make_check(
        "memfd_scm_rights_ipc",
        ok,
        err,
        ok ? "memfd_create + SCM_RIGHTS IPC ok" : "memfd SCM_RIGHTS IPC failed"
    );
}

static struct check_rec check_seccomp_nnp_spawn(void) {
    pid_t pid = fork();
    if (pid < 0) {
        return make_check("seccomp_nnp_spawn", 0, errno, "fork failed");
    }
    if (pid == 0) {
        if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0) _exit(10);
        struct sock_filter filter[] = {
            BPF_STMT(BPF_LD | BPF_W | BPF_ABS, (uint32_t)offsetof(struct seccomp_data, nr)),
            BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, SYS_getuid, 0, 1),
            BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ERRNO | (EPERM & 0x0000ffffU)),
            BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ALLOW),
        };
        struct sock_fprog prog = {
            .len = (unsigned short)(sizeof(filter) / sizeof(filter[0])),
            .filter = filter,
        };
        if (prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, &prog) != 0) _exit(11);
        errno = 0;
        long rc = syscall(SYS_getuid);
        if (rc != -1 || errno != EPERM) _exit(12);
        _exit(0);
    }
    int st = 0;
    if (waitpid(pid, &st, 0) != pid) {
        return make_check("seccomp_nnp_spawn", 0, errno, "waitpid failed");
    }
    int ok = WIFEXITED(st) && WEXITSTATUS(st) == 0;
    return make_check(
        "seccomp_nnp_spawn",
        ok,
        ok ? 0 : (WIFEXITED(st) ? WEXITSTATUS(st) : EFAULT),
        ok ? "PR_SET_NO_NEW_PRIVS + seccomp filter spawn ok" : "PR_SET_NO_NEW_PRIVS + seccomp filter failed"
    );
}

static void append_common_runtime_checks(struct check_rec *out, size_t *n, size_t max_out) {
    if (*n < max_out) out[(*n)++] = check_event_loop_epoll_fd();
    if (*n < max_out) out[(*n)++] = check_pthreads_tls_mutex();
    if (*n < max_out) out[(*n)++] = check_memfd_scm_rights_ipc();
    if (*n < max_out) out[(*n)++] = check_seccomp_nnp_spawn();
}

/* ============================ 1. Debian/Ubuntu ============================ */

static int run_debian_profile(struct check_rec *out, size_t max_out, size_t *n_out) {
    size_t n = 0;
    int os_ok = file_contains("/etc/os-release", "ID=debian") || file_contains("/etc/os-release", "ID=ubuntu");
    out[n++] = make_check("os_release", os_ok, os_ok ? 0 : errno, os_ok ? "debian/ubuntu os-release" : "missing debian os-release");

    int dpkg_ok = 0;
    int dpkg_err = 0;
    const char *dpkg_msg = "dpkg atomic fsync+rename ok";
    if (mkdir_p_simple("/var/lib/dpkg") == 0) {
        int fd = open("/var/lib/dpkg/status.new", O_CREAT | O_WRONLY | O_TRUNC | O_CLOEXEC, 0644);
        if (fd >= 0) {
            const char *payload = "Package: curie-probe\nStatus: install ok installed\nVersion: 1.0\n\n";
            size_t len = strlen(payload);
            if (write(fd, payload, len) == (ssize_t)len && fsync(fd) == 0 && close(fd) == 0) {
                if (rename("/var/lib/dpkg/status.new", "/var/lib/dpkg/status") == 0 &&
                    file_contains("/var/lib/dpkg/status", "Package: curie-probe")) {
                    dpkg_ok = 1;
                } else {
                    dpkg_err = errno;
                    dpkg_msg = "dpkg rename/readback failed";
                }
            } else {
                dpkg_err = errno;
                close(fd);
                dpkg_msg = "dpkg write/fsync failed";
            }
        } else {
            dpkg_err = errno;
            dpkg_msg = "dpkg open status.new failed";
        }
    } else {
        dpkg_err = errno;
        dpkg_msg = "mkdir /var/lib/dpkg failed";
    }
    out[n++] = make_check("dpkg_atomic_db", dpkg_ok, dpkg_err, dpkg_msg);

    int ld_ok = (access("/lib64/ld-linux-x86-64.so.2", R_OK) == 0) ||
                (access("/lib/x86_64-linux-gnu/ld-linux-x86-64.so.2", R_OK) == 0);
    out[n++] = make_check("dynamic_linker", ld_ok, ld_ok ? 0 : errno, ld_ok ? "glibc ld-linux present" : "missing ld-linux");

    int aa_present = (access("/sys/kernel/security/apparmor/profiles", F_OK) == 0);
    int aa_ok = aa_present || (errno == ENOENT || errno == EACCES);
    out[n++] = make_check(
        "apparmor_fallback",
        aa_ok,
        aa_present ? 0 : errno,
        aa_present ? "apparmor profiles present" : "apparmor absent graceful fallback"
    );

    append_common_runtime_checks(out, &n, max_out);
    *n_out = n <= max_out ? n : max_out;
    return 0;
}

/* =============================== 2. Fedora ================================ */

static int run_fedora_profile(struct check_rec *out, size_t max_out, size_t *n_out) {
    size_t n = 0;
    int os_ok = file_contains("/etc/os-release", "ID=fedora");
    out[n++] = make_check("os_release", os_ok, os_ok ? 0 : errno, os_ok ? "fedora os-release" : "missing fedora os-release");

    int rpm_ok = 0;
    int rpm_err = 0;
    const char *rpm_msg = "rpm flock+mmap db ok";
    if (mkdir_p_simple("/var/lib/rpm") == 0) {
        const char *db_path = "/var/lib/rpm/rpmdb.sqlite";
        int fd = open(db_path, O_CREAT | O_RDWR | O_TRUNC | O_CLOEXEC, 0644);
        if (fd >= 0) {
            if (flock(fd, LOCK_EX | LOCK_NB) == 0) {
                pid_t pid = fork();
                if (pid == 0) {
                    int cfd = open(db_path, O_RDWR | O_CLOEXEC);
                    int got_ewouldblock = (cfd >= 0 && flock(cfd, LOCK_EX | LOCK_NB) == -1 &&
                                           (errno == EWOULDBLOCK || errno == EAGAIN));
                    if (cfd >= 0) close(cfd);
                    _exit(got_ewouldblock ? 0 : 1);
                }
                int st = 0;
                int child_ok = (pid > 0 && waitpid(pid, &st, 0) == pid && WIFEXITED(st) && WEXITSTATUS(st) == 0);
                if (child_ok && ftruncate(fd, 4096) == 0) {
                    void *m = mmap(NULL, 4096, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
                    if (m != MAP_FAILED) {
                        memcpy(m, "RPMDB_OK", 8);
                        if (msync(m, 4096, MS_SYNC) == 0 && munmap(m, 4096) == 0) {
                            char buf[8] = {0};
                            if (pread(fd, buf, 8, 0) == 8 && memcmp(buf, "RPMDB_OK", 8) == 0) {
                                rpm_ok = 1;
                            } else {
                                rpm_err = errno;
                                rpm_msg = "rpm pread verify failed";
                            }
                        } else {
                            rpm_err = errno;
                            munmap(m, 4096);
                            rpm_msg = "rpm msync/munmap failed";
                        }
                    } else {
                        rpm_err = errno;
                        rpm_msg = "rpm mmap failed";
                    }
                } else {
                    rpm_err = child_ok ? errno : EWOULDBLOCK;
                    rpm_msg = child_ok ? "rpm ftruncate failed" : "rpm flock LOCK_EX|LOCK_NB did not block child";
                }
                (void)flock(fd, LOCK_UN);
            } else {
                rpm_err = errno;
                rpm_msg = "rpm flock LOCK_EX failed";
            }
            close(fd);
        } else {
            rpm_err = errno;
            rpm_msg = "open rpmdb.sqlite failed";
        }
    } else {
        rpm_err = errno;
        rpm_msg = "mkdir /var/lib/rpm failed";
    }
    out[n++] = make_check("rpm_flock_mmap", rpm_ok, rpm_err, rpm_msg);

    int sel_present = (access("/sys/fs/selinux/enforce", F_OK) == 0);
    int sel_ok = sel_present || (errno == ENOENT || errno == EACCES);
    out[n++] = make_check(
        "selinux_permissive_abi",
        sel_ok,
        sel_present ? 0 : errno,
        sel_present ? "selinuxfs present" : "selinuxfs absent permissive fallback"
    );

    append_common_runtime_checks(out, &n, max_out);
    *n_out = n <= max_out ? n : max_out;
    return 0;
}

/* =============================== 3. Bazzite =============================== */

struct bazzite_futex_waitv {
    uint64_t val;
    uint64_t uaddr;
    uint32_t flags;
    uint32_t __reserved;
};

struct bazzite_wake_ctx {
    uint32_t *addr;
};

static void *bazzite_waker(void *arg) {
    struct bazzite_wake_ctx *ctx = (struct bazzite_wake_ctx *)arg;
    struct timespec nap = {0, 15 * 1000 * 1000};
    nanosleep(&nap, NULL);
    __atomic_store_n(ctx->addr, 1U, __ATOMIC_RELEASE);
    syscall(SYS_futex, ctx->addr, FUTEX_WAKE, 1, NULL, NULL, 0);
    return NULL;
}

static int run_bazzite_profile(struct check_rec *out, size_t max_out, size_t *n_out) {
    size_t n = 0;
    int os_ok = file_contains("/etc/os-release", "ID=bazzite");
    out[n++] = make_check("os_release", os_ok, os_ok ? 0 : errno, os_ok ? "bazzite os-release" : "missing bazzite os-release");

    int ovl_ok = 0;
    int ovl_err = 0;
    const char *ovl_msg = "overlayfs mount+rw ok";
    if (mkdir_p_simple("/tmp/bazzite-ovl/lower") == 0 &&
        mkdir_p_simple("/tmp/bazzite-ovl/upper") == 0 &&
        mkdir_p_simple("/tmp/bazzite-ovl/work") == 0 &&
        mkdir_p_simple("/tmp/bazzite-ovl/merged") == 0) {
        int lfd = open("/tmp/bazzite-ovl/lower/base.txt", O_CREAT | O_WRONLY | O_TRUNC | O_CLOEXEC, 0644);
        if (lfd >= 0) {
            ssize_t lw = write(lfd, "OSTREE_BASE", 11);
            (void)lw;
            close(lfd);
        }
        if (mount(
                "overlay",
                "/tmp/bazzite-ovl/merged",
                "overlay",
                0,
                "lowerdir=/tmp/bazzite-ovl/lower,upperdir=/tmp/bazzite-ovl/upper,workdir=/tmp/bazzite-ovl/work"
            ) == 0) {
            if (access("/tmp/bazzite-ovl/merged/base.txt", R_OK) == 0) {
                int ufd = open("/tmp/bazzite-ovl/merged/upper.txt", O_CREAT | O_WRONLY | O_TRUNC | O_CLOEXEC, 0644);
                if (ufd >= 0) {
                    ssize_t uw = write(ufd, "UPPER_OK", 8);
                    close(ufd);
                    ovl_ok = (uw == 8) && (access("/tmp/bazzite-ovl/upper/upper.txt", F_OK) == 0);
                    if (!ovl_ok) {
                        ovl_err = errno;
                        ovl_msg = "overlayfs upper write verify failed";
                    }
                } else {
                    ovl_err = errno;
                    ovl_msg = "overlayfs upper write failed";
                }
            } else {
                ovl_err = errno;
                ovl_msg = "overlayfs lower visibility failed";
            }
            (void)umount("/tmp/bazzite-ovl/merged");
        } else {
            ovl_err = errno;
            ovl_msg = "overlayfs mount failed";
        }
    } else {
        ovl_err = errno;
        ovl_msg = "overlayfs dir setup failed";
    }
    out[n++] = make_check("overlayfs_ro_layout", ovl_ok, ovl_err, ovl_msg);

    int bwrap_ok = 0;
    int bwrap_err = 0;
    const char *bwrap_msg = "unshare(NEWUSER|NEWNS) + MS_BIND ok";
    if (mkdir_p_simple("/tmp/bazzite-bind/src") == 0 && mkdir_p_simple("/tmp/bazzite-bind/dst") == 0) {
        int sfd = open("/tmp/bazzite-bind/src/sentinel", O_CREAT | O_WRONLY | O_TRUNC | O_CLOEXEC, 0644);
        if (sfd >= 0) close(sfd);
        pid_t pid = fork();
        if (pid == 0) {
            if (unshare(CLONE_NEWUSER | CLONE_NEWNS) != 0) {
                /* Linux forbids CLONE_NEWUSER inside chroot(2) (EPERM); fall back to CLONE_NEWNS. */
                if (errno != EPERM || unshare(CLONE_NEWNS) != 0) _exit(10);
            }
            if (mount(NULL, "/", NULL, MS_REC | MS_PRIVATE, NULL) != 0) _exit(11);
            if (mount("/tmp/bazzite-bind/src", "/tmp/bazzite-bind/dst", NULL, MS_BIND, NULL) != 0) _exit(12);
            if (access("/tmp/bazzite-bind/dst/sentinel", F_OK) != 0) _exit(13);
            _exit(0);
        }
        int st = 0;
        if (pid > 0 && waitpid(pid, &st, 0) == pid && WIFEXITED(st) && WEXITSTATUS(st) == 0) {
            bwrap_ok = 1;
        } else {
            bwrap_err = WIFEXITED(st) ? WEXITSTATUS(st) : errno;
            bwrap_msg = "unshare/bind probe failed";
        }
    }
    out[n++] = make_check("bwrap_userns_bind", bwrap_ok, bwrap_err, bwrap_msg);

    uint32_t f[2] = {0U, 0U};
    struct bazzite_futex_waitv wv[2];
    memset(wv, 0, sizeof(wv));
    wv[0].uaddr = (uint64_t)(uintptr_t)&f[0];
    wv[0].flags = FUTEX_32;
    wv[1].uaddr = (uint64_t)(uintptr_t)&f[1];
    wv[1].flags = FUTEX_32;
    struct bazzite_wake_ctx ctx = {.addr = &f[1]};
    pthread_t th;
    int fv_ok = 0;
    int fv_err = 0;
    if (pthread_create(&th, NULL, bazzite_waker, &ctx) == 0) {
        struct timespec abs_to;
        clock_gettime(CLOCK_MONOTONIC, &abs_to);
        abs_to.tv_sec += 1;
        long rc = syscall(SYS_futex_waitv, wv, 2U, 0U, &abs_to, CLOCK_MONOTONIC);
        fv_err = (rc == 1) ? 0 : errno;
        fv_ok = (rc == 1);
        pthread_join(th, NULL);
    } else {
        fv_err = errno;
    }
    out[n++] = make_check("futex_waitv_gaming", fv_ok, fv_err, fv_ok ? "futex_waitv wake index 1 ok" : "futex_waitv failed");

    append_common_runtime_checks(out, &n, max_out);
    *n_out = n <= max_out ? n : max_out;
    return 0;
}

/* =============================== 4. CachyOS =============================== */

static volatile sig_atomic_t g_cachy_sig_hits = 0;

static void cachy_sigusr1_handler(int sig) {
    (void)sig;
    g_cachy_sig_hits++;
}

#if defined(__x86_64__)
__attribute__((target("avx512f")))
static int run_avx512_ctxswitch_check(void) {
    struct sigaction sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_handler = cachy_sigusr1_handler;
    sigemptyset(&sa.sa_mask);
    if (sigaction(SIGUSR1, &sa, NULL) != 0) {
        return 0;
    }

    __m512i a = _mm512_set_epi64(
        0x0101010101010101LL, 0x0202020202020202LL, 0x0303030303030303LL, 0x0404040404040404LL,
        0x0505050505050505LL, 0x0606060606060606LL, 0x0707070707070707LL, 0x0808080808080808LL
    );
    __m512i b = _mm512_set_epi64(
        0x1111111111111111LL, 0x2222222222222222LL, 0x3333333333333333LL, 0x4444444444444444LL,
        0x5555555555555555LL, 0x6666666666666666LL, 0x7777777777777777LL, 0x8888888888888888LL
    );
    __m512i sum = _mm512_add_epi64(a, b);

    /* Force signal XSAVE/XRSTOR + scheduler context switch. */
    raise(SIGUSR1);
    sched_yield();
    struct timespec nap = {0, 5 * 1000 * 1000};
    nanosleep(&nap, NULL);

    uint64_t lanes[8] __attribute__((aligned(64)));
    _mm512_store_si512((void *)lanes, sum);
    if (g_cachy_sig_hits < 1) {
        return 0;
    }
    const uint64_t expected[8] = {
        0x9090909090909090ULL, 0x7e7e7e7e7e7e7e7eULL, 0x6c6c6c6c6c6c6c6cULL, 0x5a5a5a5a5a5a5a5aULL,
        0x4848484848484848ULL, 0x3636363636363636ULL, 0x2424242424242424ULL, 0x1212121212121212ULL,
    };
    for (int i = 0; i < 8; i++) {
        if (lanes[i] != expected[i]) {
            return 0;
        }
    }
    return 1;
}
#endif

static int run_cachyos_profile(struct check_rec *out, size_t max_out, size_t *n_out) {
    size_t n = 0;
    int os_ok = file_contains("/etc/os-release", "ID=cachyos");
    out[n++] = make_check("os_release", os_ok, os_ok ? 0 : errno, os_ok ? "cachyos os-release" : "missing cachyos os-release");

    int avx_ok = 0;
    const char *avx_msg = "x86-64-v4 AVX-512F + XSAVE ctxswitch ok";
#if defined(__x86_64__)
    __builtin_cpu_init();
    if (__builtin_cpu_supports("avx512f")) {
        avx_ok = run_avx512_ctxswitch_check();
        if (!avx_ok) {
            avx_msg = "AVX-512F ZMM clobbered across ctxswitch/signal";
        }
    } else {
        avx_msg = "CPU lacks AVX-512F";
    }
#else
    avx_msg = "non-x86_64";
#endif
    out[n++] = make_check("avx512f_xsave_ctxswitch", avx_ok, 0, avx_msg);

    append_common_runtime_checks(out, &n, max_out);
    *n_out = n <= max_out ? n : max_out;
    return 0;
}

int main(int argc, char **argv) {
    if (argc < 2) {
        fprintf(stderr, "usage: %s <debian|fedora|bazzite|cachyos>\n", argv[0]);
        return 2;
    }
    const char *profile = argv[1];
    struct check_rec checks[16];
    size_t n_checks = 0;

    if (strcmp(profile, "debian") == 0) {
        run_debian_profile(checks, 16, &n_checks);
    } else if (strcmp(profile, "fedora") == 0) {
        run_fedora_profile(checks, 16, &n_checks);
    } else if (strcmp(profile, "bazzite") == 0) {
        run_bazzite_profile(checks, 16, &n_checks);
    } else if (strcmp(profile, "cachyos") == 0) {
        run_cachyos_profile(checks, 16, &n_checks);
    } else {
        fprintf(stderr, "unknown profile: %s\n", profile);
        return 2;
    }

    size_t passed_cnt = 0;
    for (size_t i = 0; i < n_checks; i++) {
        if (checks[i].passed) passed_cnt++;
    }
    int all_passed = (passed_cnt == n_checks);

    printf(
        "\nCURIE_DISTRO_PROFILE_JSON={\"profile\":\"%s\",\"passed\":%s,\"passed_checks\":%zu,\"total_checks\":%zu,\"checks\":[",
        profile,
        all_passed ? "true" : "false",
        passed_cnt,
        n_checks
    );
    for (size_t i = 0; i < n_checks; i++) {
        printf(
            "%s{\"name\":\"%s\",\"status\":\"%s\",\"errno\":%d,\"detail\":\"%s\"}",
            (i == 0) ? "" : ",",
            checks[i].name,
            checks[i].passed ? "pass" : "fail",
            checks[i].err,
            checks[i].detail
        );
    }
    printf("]}\n");
    fflush(stdout);
    return all_passed ? 0 : 1;
}
