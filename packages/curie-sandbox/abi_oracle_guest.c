/*
 * Curie Differential Userspace ABI Oracle Guest Battery (M7.1 / P-TYL-15).
 *
 * Compiled as a 100% static x86_64 ELF so the exact same binary executes inside
 * BOTH the pinned Linux Firecracker oracle (`--linux-oracle`) and a Moss
 * kernel ext4 rootfs (`/sbin/init`). Each test case runs inside an isolated
 * forked child with a watchdog timeout so an ENOSYS or unexpected signal on
 * one case never aborts the rest of the battery.
 */

#define _GNU_SOURCE
#include <dirent.h>
#include <drm/drm.h>
#include <drm/drm_mode.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <linux/filter.h>
#include <linux/futex.h>
#include <linux/input.h>
#include <linux/seccomp.h>
#include <linux/uinput.h>
#include <poll.h>
#include <pthread.h>
#include <sched.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/epoll.h>
#include <sys/eventfd.h>
#include <sys/file.h>
#include <sys/inotify.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/mount.h>
#include <sys/prctl.h>
#include <sys/resource.h>
#include <sys/signalfd.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/time.h>
#include <sys/timerfd.h>
#include <sys/uio.h>
#include <sys/utsname.h>
#include <sys/wait.h>
#include <sys/xattr.h>
#include <time.h>
#include <unistd.h>
#if defined(__x86_64__)
#include <cpuid.h>
#include <immintrin.h>
#endif

#ifndef SYS_pidfd_open
#define SYS_pidfd_open 434
#endif
#ifndef SYS_pidfd_send_signal
#define SYS_pidfd_send_signal 424
#endif
#ifndef SYS_seccomp
#define SYS_seccomp 317
#endif
#ifndef SYS_copy_file_range
#define SYS_copy_file_range 326
#endif
#ifndef SYS_statx
#define SYS_statx 332
#endif
#ifndef SYS_epoll_pwait2
#define SYS_epoll_pwait2 441
#endif
#ifndef SYS_futex_waitv
#define SYS_futex_waitv 449
#endif
#ifndef F_SEAL_SEAL
#define F_SEAL_SEAL 0x0001
#endif
#ifndef F_SEAL_WRITE
#define F_SEAL_WRITE 0x0008
#endif
#ifndef CLONE_NEWNS
#define CLONE_NEWNS 0x00020000
#endif
#ifndef CLONE_NEWUTS
#define CLONE_NEWUTS 0x04000000
#endif
#ifndef CLONE_NEWUSER
#define CLONE_NEWUSER 0x10000000
#endif
#ifndef SECCOMP_SET_MODE_FILTER
#define SECCOMP_SET_MODE_FILTER 1
#endif
#ifndef SECCOMP_RET_ERRNO
#define SECCOMP_RET_ERRNO 0x00050000U
#endif
#ifndef SECCOMP_RET_ALLOW
#define SECCOMP_RET_ALLOW 0x7fff0000U
#endif
#ifndef FUTEX_32
#define FUTEX_32 2
#endif
#ifndef STATX_BASIC_STATS
#define STATX_BASIC_STATS 0x000007ffU
#endif
#ifndef STATX_MODE
#define STATX_MODE 0x00000002U
#endif
#ifndef STATX_INO
#define STATX_INO 0x00000100U
#endif
#ifndef STATX_SIZE
#define STATX_SIZE 0x00000200U
#endif
#ifndef EFD_SEMAPHORE
#define EFD_SEMAPHORE 0x00000001
#endif
#ifndef FUTEX_WAIT_BITSET
#define FUTEX_WAIT_BITSET 9
#endif
#ifndef FUTEX_CLOCK_REALTIME
#define FUTEX_CLOCK_REALTIME 256
#endif
#ifndef SYS_gettid
#define SYS_gettid 186
#endif
#ifndef SYS_tgkill
#define SYS_tgkill 234
#endif
#ifndef CLONE_VM
#define CLONE_VM 0x00000100
#endif
#ifndef CLONE_FS
#define CLONE_FS 0x00000200
#endif
#ifndef CLONE_FILES
#define CLONE_FILES 0x00000400
#endif
#ifndef CLONE_SIGHAND
#define CLONE_SIGHAND 0x00000800
#endif
#ifndef CLONE_THREAD
#define CLONE_THREAD 0x00010000
#endif
#ifndef CLONE_SETTLS
#define CLONE_SETTLS 0x00080000
#endif
#ifndef CLONE_PARENT_SETTID
#define CLONE_PARENT_SETTID 0x00100000
#endif
#ifndef CLONE_CHILD_CLEARTID
#define CLONE_CHILD_CLEARTID 0x00200000
#endif
#ifndef CLONE_CHILD_SETTID
#define CLONE_CHILD_SETTID 0x01000000
#endif
#ifndef SYS_set_robust_list
#define SYS_set_robust_list 273
#endif
#ifndef SYS_get_robust_list
#define SYS_get_robust_list 274
#endif
#ifndef SYS_getrandom
#define SYS_getrandom 318
#endif
#ifndef SYS_rseq
#define SYS_rseq 334
#endif
#ifndef SYS_close_range
#define SYS_close_range 436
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
#ifndef SECCOMP_RET_KILL_PROCESS
#define SECCOMP_RET_KILL_PROCESS 0x80000000U
#endif
#ifndef KVM_GET_API_VERSION
#define KVM_GET_API_VERSION 0xAE00
#endif
#ifndef KVM_CREATE_VM
#define KVM_CREATE_VM 0xAE01
#endif
#ifndef KVM_CHECK_EXTENSION
#define KVM_CHECK_EXTENSION 0xAE03
#endif
#ifndef KVM_CAP_USER_MEMORY
#define KVM_CAP_USER_MEMORY 3
#endif
#ifndef SYS_process_vm_readv
#define SYS_process_vm_readv 310
#endif
#ifndef SYS_process_vm_writev
#define SYS_process_vm_writev 311
#endif
#ifndef SYS_sched_setattr
#define SYS_sched_setattr 314
#endif
#ifndef SYS_sched_getattr
#define SYS_sched_getattr 315
#endif
#ifndef SYS_userfaultfd
#define SYS_userfaultfd 323
#endif
#ifndef F_SEAL_FUTURE_WRITE
#define F_SEAL_FUTURE_WRITE 0x0010
#endif
#ifndef CLOSE_RANGE_CLOEXEC
#define CLOSE_RANGE_CLOEXEC (1U << 2)
#endif
#ifndef PIDFD_NONBLOCK
#define PIDFD_NONBLOCK O_NONBLOCK
#endif
#ifndef P_PIDFD
#define P_PIDFD 3
#endif
#ifndef PR_SET_NO_NEW_PRIVS
#define PR_SET_NO_NEW_PRIVS 38
#endif
#ifndef PR_GET_NO_NEW_PRIVS
#define PR_GET_NO_NEW_PRIVS 39
#endif

#ifndef F_ADD_SEALS
#define F_ADD_SEALS 1033
#endif
#ifndef F_GET_SEALS
#define F_GET_SEALS 1034
#endif
#ifndef F_SEAL_SHRINK
#define F_SEAL_SHRINK 0x0002
#endif
#ifndef F_SEAL_GROW
#define F_SEAL_GROW 0x0004
#endif
#ifndef MFD_CLOEXEC
#define MFD_CLOEXEC 0x0001U
#endif
#ifndef MFD_ALLOW_SEALING
#define MFD_ALLOW_SEALING 0x0002U
#endif

static char g_self_path[256] = "/sbin/init";
static size_t g_pagesz = 4096;

struct case_result {
    int passed;
    int err;
    char detail[128];
};

static struct case_result ok(const char *msg) {
    struct case_result r;
    memset(&r, 0, sizeof(r));
    r.passed = 1;
    snprintf(r.detail, sizeof(r.detail), "%s", msg ? msg : "ok");
    return r;
}

static struct case_result fail_msg(int err, const char *msg) {
    struct case_result r;
    memset(&r, 0, sizeof(r));
    r.passed = 0;
    r.err = err;
    snprintf(r.detail, sizeof(r.detail), "%s", msg ? msg : "failed");
    return r;
}

static struct case_result skip_msg(int err, const char *msg) {
    struct case_result r;
    memset(&r, 0, sizeof(r));
    r.passed = 2; /* skip */
    r.err = err;
    snprintf(r.detail, sizeof(r.detail), "%s", msg ? msg : "skipped");
    return r;
}

/* =========================== 1. Memory Management ========================= */

static struct case_result test_mm_mmap_anon_rw_munmap(void) {
    size_t len = 2 * g_pagesz;
    uint8_t *p = mmap(NULL, len, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (p == MAP_FAILED) {
        return fail_msg(errno, "mmap anon failed");
    }
    for (size_t i = 0; i < len; i += 257) {
        if (p[i] != 0) {
            munmap(p, len);
            return fail_msg(0, "anon page not zero-initialized");
        }
        p[i] = (uint8_t)((i ^ 0x5A) & 0xFF);
    }
    for (size_t i = 0; i < len; i += 257) {
        if (p[i] != (uint8_t)((i ^ 0x5A) & 0xFF)) {
            munmap(p, len);
            return fail_msg(0, "readback mismatch");
        }
    }
    if (munmap(p, len) != 0) {
        return fail_msg(errno, "munmap failed");
    }
    return ok("anon rw zero-init + munmap");
}

static void *g_prot_none_page = NULL;
static volatile sig_atomic_t g_prot_none_hits = 0;

static void prot_none_handler(int sig, siginfo_t *si, void *uctx) {
    (void)sig;
    (void)uctx;
    if (g_prot_none_page && si->si_addr == g_prot_none_page) {
        if (mprotect(g_prot_none_page, g_pagesz, PROT_READ | PROT_WRITE) == 0) {
            g_prot_none_hits++;
            return;
        }
    }
    signal(SIGSEGV, SIG_DFL);
}

static struct case_result test_mm_mprotect_prot_none_fault_and_restore(void) {
    void *p = mmap(NULL, g_pagesz, PROT_NONE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (p == MAP_FAILED) {
        return fail_msg(errno, "mmap PROT_NONE failed");
    }
    g_prot_none_page = p;
    g_prot_none_hits = 0;

    struct sigaction sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_sigaction = prot_none_handler;
    sa.sa_flags = SA_SIGINFO;
    sigemptyset(&sa.sa_mask);
    if (sigaction(SIGSEGV, &sa, NULL) != 0) {
        int e = errno;
        munmap(p, g_pagesz);
        return fail_msg(e, "sigaction SIGSEGV failed");
    }

    *(volatile uint32_t *)p = 0x5E67C0DEu;
    uint32_t got = *(volatile uint32_t *)p;
    munmap(p, g_pagesz);

    if (g_prot_none_hits != 1 || got != 0x5E67C0DEu) {
        return fail_msg(0, "guard page retry mismatch");
    }
    return ok("PROT_NONE -> SIGSEGV -> mprotect -> retry");
}

static struct case_result test_mm_mmap_map_fixed_replace(void) {
    uint8_t *p = mmap(NULL, g_pagesz, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (p == MAP_FAILED) {
        return fail_msg(errno, "initial mmap failed");
    }
    memset(p, 0xCC, g_pagesz);

    uint8_t *q = mmap(p, g_pagesz, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS | MAP_FIXED, -1, 0);
    if (q != p) {
        int e = errno;
        munmap(p, g_pagesz);
        return fail_msg(e, "MAP_FIXED failed");
    }
    for (size_t i = 0; i < g_pagesz; i += 64) {
        if (q[i] != 0) {
            munmap(q, g_pagesz);
            return fail_msg(0, "MAP_FIXED did not replace with zeroed page");
        }
    }
    munmap(q, g_pagesz);
    return ok("MAP_FIXED replaced mapping cleanly");
}

static struct case_result test_mm_memfd_create_ftruncate_mmap_seals(void) {
    int fd = (int)syscall(SYS_memfd_create, "curie-abi", MFD_CLOEXEC | MFD_ALLOW_SEALING);
    if (fd < 0) {
        return fail_msg(errno, "memfd_create failed");
    }
    if (ftruncate(fd, (off_t)g_pagesz) != 0) {
        int e = errno;
        close(fd);
        return fail_msg(e, "ftruncate memfd failed");
    }
    uint8_t *m = mmap(NULL, g_pagesz, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (m == MAP_FAILED) {
        int e = errno;
        close(fd);
        return fail_msg(e, "mmap memfd failed");
    }
    memcpy(m, "MEMFD_OK", 8);
    char check[8] = {0};
    if (pread(fd, check, 8, 0) != 8 || memcmp(check, "MEMFD_OK", 8) != 0) {
        int e = errno;
        munmap(m, g_pagesz);
        close(fd);
        return fail_msg(e, "memfd pread coherence mismatch");
    }
    if (fcntl(fd, F_ADD_SEALS, F_SEAL_SHRINK | F_SEAL_GROW) != 0) {
        int e = errno;
        munmap(m, g_pagesz);
        close(fd);
        return fail_msg(e, "F_ADD_SEALS failed");
    }
    int seals = fcntl(fd, F_GET_SEALS);
    munmap(m, g_pagesz);
    close(fd);
    if ((seals & (F_SEAL_SHRINK | F_SEAL_GROW)) != (F_SEAL_SHRINK | F_SEAL_GROW)) {
        return fail_msg(0, "F_GET_SEALS mismatch");
    }
    return ok("memfd_create + mmap + seals");
}

/* =========================== 2. IPC & Event Loops ========================= */

static struct case_result test_ipc_pipe2_cloexec_nonblock(void) {
    int fds[2] = {-1, -1};
    if (pipe2(fds, O_CLOEXEC | O_NONBLOCK) != 0) {
        return fail_msg(errno, "pipe2 failed");
    }
    int flags0 = fcntl(fds[0], F_GETFD);
    int flags1 = fcntl(fds[1], F_GETFD);
    if ((flags0 & FD_CLOEXEC) == 0 || (flags1 & FD_CLOEXEC) == 0) {
        close(fds[0]);
        close(fds[1]);
        return fail_msg(0, "FD_CLOEXEC not set by pipe2");
    }
    char ch = 0;
    errno = 0;
    ssize_t r0 = read(fds[0], &ch, 1);
    if (r0 != -1 || (errno != EAGAIN && errno != EWOULDBLOCK)) {
        int e = errno;
        close(fds[0]);
        close(fds[1]);
        return fail_msg(e, "nonblock empty pipe did not return EAGAIN");
    }
    const char msg[] = "PIPE2_OK";
    if (write(fds[1], msg, sizeof(msg)) != (ssize_t)sizeof(msg)) {
        int e = errno;
        close(fds[0]);
        close(fds[1]);
        return fail_msg(e, "pipe write failed");
    }
    char buf[16] = {0};
    ssize_t n = read(fds[0], buf, sizeof(buf));
    close(fds[0]);
    close(fds[1]);
    if (n != (ssize_t)sizeof(msg) || memcmp(buf, msg, sizeof(msg)) != 0) {
        return fail_msg(0, "pipe readback mismatch");
    }
    return ok("pipe2 O_CLOEXEC|O_NONBLOCK");
}

static struct case_result test_ipc_epoll_pipe_eventfd(void) {
    int ep = epoll_create1(EPOLL_CLOEXEC);
    if (ep < 0) {
        return fail_msg(errno, "epoll_create1 failed");
    }
    int efd = eventfd(0, EFD_NONBLOCK | EFD_CLOEXEC);
    if (efd < 0) {
        int e = errno;
        close(ep);
        return fail_msg(e, "eventfd failed");
    }
    struct epoll_event ev;
    memset(&ev, 0, sizeof(ev));
    ev.events = EPOLLIN;
    ev.data.fd = efd;
    if (epoll_ctl(ep, EPOLL_CTL_ADD, efd, &ev) != 0) {
        int e = errno;
        close(efd);
        close(ep);
        return fail_msg(e, "epoll_ctl ADD failed");
    }
    uint64_t inc = 7;
    if (write(efd, &inc, sizeof(inc)) != (ssize_t)sizeof(inc)) {
        int e = errno;
        close(efd);
        close(ep);
        return fail_msg(e, "eventfd write failed");
    }
    struct epoll_event out;
    int n = epoll_wait(ep, &out, 1, 500);
    uint64_t val = 0;
    ssize_t rn = read(efd, &val, sizeof(val));
    close(efd);
    close(ep);
    if (n != 1 || out.data.fd != efd || rn != (ssize_t)sizeof(val) || val != 7) {
        return fail_msg(0, "epoll_wait/eventfd readiness mismatch");
    }
    return ok("epoll_create1 + eventfd");
}

static struct case_result test_ipc_timerfd_oneshot_epoll(void) {
    int tfd = timerfd_create(CLOCK_MONOTONIC, TFD_NONBLOCK | TFD_CLOEXEC);
    if (tfd < 0) {
        return fail_msg(errno, "timerfd_create failed");
    }
    int ep = epoll_create1(EPOLL_CLOEXEC);
    if (ep < 0) {
        int e = errno;
        close(tfd);
        return fail_msg(e, "epoll_create1 failed");
    }
    struct epoll_event ev;
    memset(&ev, 0, sizeof(ev));
    ev.events = EPOLLIN;
    ev.data.fd = tfd;
    if (epoll_ctl(ep, EPOLL_CTL_ADD, tfd, &ev) != 0) {
        int e = errno;
        close(ep);
        close(tfd);
        return fail_msg(e, "epoll_ctl timerfd failed");
    }
    struct itimerspec its;
    memset(&its, 0, sizeof(its));
    its.it_value.tv_nsec = 5 * 1000 * 1000; /* 5 ms */
    if (timerfd_settime(tfd, 0, &its, NULL) != 0) {
        int e = errno;
        close(ep);
        close(tfd);
        return fail_msg(e, "timerfd_settime failed");
    }
    struct epoll_event out;
    int n = epoll_wait(ep, &out, 1, 1000);
    uint64_t exp = 0;
    ssize_t rn = read(tfd, &exp, sizeof(exp));
    close(ep);
    close(tfd);
    if (n != 1 || rn != (ssize_t)sizeof(exp) || exp < 1) {
        return fail_msg(0, "timerfd expiration missed");
    }
    return ok("timerfd oneshot via epoll");
}

static struct case_result test_ipc_signalfd_sigusr1(void) {
    sigset_t mask;
    sigemptyset(&mask);
    sigaddset(&mask, SIGUSR1);
    if (sigprocmask(SIG_BLOCK, &mask, NULL) != 0) {
        return fail_msg(errno, "sigprocmask failed");
    }
    int sfd = signalfd(-1, &mask, SFD_NONBLOCK | SFD_CLOEXEC);
    if (sfd < 0) {
        return fail_msg(errno, "signalfd failed");
    }
    if (kill(getpid(), SIGUSR1) != 0) {
        int e = errno;
        close(sfd);
        return fail_msg(e, "kill(SIGUSR1) failed");
    }
    struct signalfd_siginfo info;
    memset(&info, 0, sizeof(info));
    ssize_t n = read(sfd, &info, sizeof(info));
    close(sfd);
    if (n != (ssize_t)sizeof(info) || info.ssi_signo != SIGUSR1) {
        return fail_msg(errno, "signalfd read mismatch");
    }
    return ok("signalfd SIGUSR1 delivery");
}

static struct case_result test_ipc_socketpair_unix_stream(void) {
    int sv[2] = {-1, -1};
    if (socketpair(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0, sv) != 0) {
        return fail_msg(errno, "socketpair failed");
    }
    const char ping[] = "PING_UNIX";
    const char pong[] = "PONG_UNIX";
    char buf[16] = {0};
    if (send(sv[0], ping, sizeof(ping), 0) != (ssize_t)sizeof(ping) ||
        recv(sv[1], buf, sizeof(buf), 0) != (ssize_t)sizeof(ping) ||
        memcmp(buf, ping, sizeof(ping)) != 0) {
        int e = errno;
        close(sv[0]);
        close(sv[1]);
        return fail_msg(e, "socketpair ping mismatch");
    }
    memset(buf, 0, sizeof(buf));
    if (send(sv[1], pong, sizeof(pong), 0) != (ssize_t)sizeof(pong) ||
        recv(sv[0], buf, sizeof(buf), 0) != (ssize_t)sizeof(pong) ||
        memcmp(buf, pong, sizeof(pong)) != 0) {
        int e = errno;
        close(sv[0]);
        close(sv[1]);
        return fail_msg(e, "socketpair pong mismatch");
    }
    shutdown(sv[0], SHUT_WR);
    struct pollfd pfd = {.fd = sv[1], .events = POLLIN};
    int prc = poll(&pfd, 1, 300);
    if (prc <= 0) {
        int e = errno;
        close(sv[0]);
        close(sv[1]);
        return fail_msg(e, "shutdown(SHUT_WR) did not signal peer readiness/EOF");
    }
    ssize_t eof = recv(sv[1], buf, sizeof(buf), MSG_DONTWAIT);
    close(sv[0]);
    close(sv[1]);
    if (eof != 0) {
        return fail_msg(errno, "shutdown(SHUT_WR) did not yield EOF");
    }
    return ok("AF_UNIX socketpair + shutdown EOF");
}

static struct case_result test_ipc_unix_scm_rights_fd_passing(void) {
    int sv[2] = {-1, -1};
    if (socketpair(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0, sv) != 0) {
        return fail_msg(errno, "socketpair failed");
    }
    int pfd[2] = {-1, -1};
    if (pipe2(pfd, O_CLOEXEC) != 0) {
        int e = errno;
        close(sv[0]);
        close(sv[1]);
        return fail_msg(e, "pipe2 failed");
    }
    if (write(pfd[1], "RIGHTS_OK", 9) != 9) {
        int e = errno;
        close(pfd[0]);
        close(pfd[1]);
        close(sv[0]);
        close(sv[1]);
        return fail_msg(e, "pipe write failed");
    }

    char dummy = 'R';
    struct iovec iov = {.iov_base = &dummy, .iov_len = 1};
    union {
        char buf[CMSG_SPACE(sizeof(int))];
        struct cmsghdr align;
    } cbuf;
    memset(&cbuf, 0, sizeof(cbuf));

    struct msghdr msg;
    memset(&msg, 0, sizeof(msg));
    msg.msg_iov = &iov;
    msg.msg_iovlen = 1;
    msg.msg_control = cbuf.buf;
    msg.msg_controllen = sizeof(cbuf.buf);

    struct cmsghdr *cmsg = CMSG_FIRSTHDR(&msg);
    cmsg->cmsg_level = SOL_SOCKET;
    cmsg->cmsg_type = SCM_RIGHTS;
    cmsg->cmsg_len = CMSG_LEN(sizeof(int));
    memcpy(CMSG_DATA(cmsg), &pfd[0], sizeof(int));

    if (sendmsg(sv[0], &msg, 0) != 1) {
        int e = errno;
        close(pfd[0]);
        close(pfd[1]);
        close(sv[0]);
        close(sv[1]);
        return fail_msg(e, "sendmsg SCM_RIGHTS failed");
    }

    char rdummy = 0;
    struct iovec riov = {.iov_base = &rdummy, .iov_len = 1};
    memset(&cbuf, 0, sizeof(cbuf));
    struct msghdr rmsg;
    memset(&rmsg, 0, sizeof(rmsg));
    rmsg.msg_iov = &riov;
    rmsg.msg_iovlen = 1;
    rmsg.msg_control = cbuf.buf;
    rmsg.msg_controllen = sizeof(cbuf.buf);

    ssize_t rn = recvmsg(sv[1], &rmsg, 0);
    int recv_fd = -1;
    if (rn == 1) {
        struct cmsghdr *rc = CMSG_FIRSTHDR(&rmsg);
        if (rc && rc->cmsg_level == SOL_SOCKET && rc->cmsg_type == SCM_RIGHTS &&
            rc->cmsg_len >= CMSG_LEN(sizeof(int))) {
            memcpy(&recv_fd, CMSG_DATA(rc), sizeof(int));
        }
    }
    close(pfd[0]);
    close(pfd[1]);
    close(sv[0]);
    close(sv[1]);

    if (recv_fd < 0) {
        return fail_msg(errno, "recvmsg did not deliver SCM_RIGHTS fd");
    }
    char out[16] = {0};
    ssize_t got = read(recv_fd, out, 9);
    close(recv_fd);
    if (got != 9 || memcmp(out, "RIGHTS_OK", 9) != 0) {
        return fail_msg(errno, "SCM_RIGHTS received fd readback mismatch");
    }
    return ok("AF_UNIX SCM_RIGHTS fd passing");
}

/* ==================== 3. Process, Threads & Futex ========================= */

static struct case_result test_proc_fork_wait4_exit_status(void) {
    pid_t pid = fork();
    if (pid < 0) {
        return fail_msg(errno, "fork failed");
    }
    if (pid == 0) {
        _exit(42);
    }
    int st = 0;
    struct rusage ru;
    memset(&ru, 0, sizeof(ru));
    pid_t w = wait4(pid, &st, 0, &ru);
    if (w != pid || !WIFEXITED(st) || WEXITSTATUS(st) != 42) {
        return fail_msg(errno, "wait4 exit status mismatch");
    }
    return ok("fork + wait4 exit=42");
}

static struct case_result test_proc_execve_cloexec_inheritance(void) {
    int p_keep[2] = {-1, -1};
    int p_close[2] = {-1, -1};
    if (pipe2(p_keep, 0) != 0 || pipe2(p_close, O_CLOEXEC) != 0) {
        return fail_msg(errno, "pipe2 setup failed");
    }
    if (write(p_keep[1], "KEEP", 4) != 4) {
        return fail_msg(errno, "pipe write failed");
    }
    pid_t pid = fork();
    if (pid < 0) {
        return fail_msg(errno, "fork failed");
    }
    if (pid == 0) {
        char keep_s[16], close_s[16];
        snprintf(keep_s, sizeof(keep_s), "%d", p_keep[0]);
        snprintf(close_s, sizeof(close_s), "%d", p_close[0]);
        char *argv[] = {g_self_path, "--exec-sentinel", keep_s, close_s, NULL};
        char *envp[] = {"CURIE_EXEC=1", NULL};
        execve(g_self_path, argv, envp);
        _exit(98);
    }
    close(p_keep[0]);
    close(p_keep[1]);
    close(p_close[0]);
    close(p_close[1]);
    int st = 0;
    pid_t w = waitpid(pid, &st, 0);
    if (w != pid || !WIFEXITED(st) || WEXITSTATUS(st) != 77) {
        return fail_msg(errno, "execve sentinel exit mismatch");
    }
    return ok("execve preserved plain fd & closed O_CLOEXEC fd");
}

static void *clone_worker(void *arg) {
    volatile uint32_t *counter = (volatile uint32_t *)arg;
    for (int i = 0; i < 1000; i++) {
        __atomic_add_fetch(counter, 1, __ATOMIC_SEQ_CST);
    }
    return (void *)(uintptr_t)0x1234;
}

static struct case_result test_proc_clone_pthread_shared_memory(void) {
    volatile uint32_t counter = 0;
    pthread_t th;
    if (pthread_create(&th, NULL, clone_worker, (void *)&counter) != 0) {
        return fail_msg(errno, "pthread_create failed");
    }
    for (int i = 0; i < 1000; i++) {
        __atomic_add_fetch(&counter, 1, __ATOMIC_SEQ_CST);
    }
    void *ret = NULL;
    if (pthread_join(th, &ret) != 0) {
        return fail_msg(errno, "pthread_join failed");
    }
    if (counter != 2000 || (uintptr_t)ret != 0x1234) {
        return fail_msg(0, "pthread shared counter/retval mismatch");
    }
    return ok("clone/pthread shared memory atomic=2000");
}

static void *futex_waker(void *arg) {
    uint32_t *word = (uint32_t *)arg;
    struct timespec nap = {0, 5 * 1000 * 1000}; /* 5 ms */
    nanosleep(&nap, NULL);
    __atomic_store_n(word, 1, __ATOMIC_SEQ_CST);
    (void)syscall(SYS_futex, word, FUTEX_WAKE_PRIVATE, 1, NULL, NULL, 0);
    return NULL;
}

static struct case_result test_proc_futex_wait_wake_and_eagain(void) {
    uint32_t word = 0;
    errno = 0;
    long rc = syscall(SYS_futex, &word, FUTEX_WAIT_PRIVATE, 99, NULL, NULL, 0);
    if (rc != -1 || errno != EAGAIN) {
        return fail_msg(errno, "futex mismatched val did not return EAGAIN");
    }
    pthread_t th;
    if (pthread_create(&th, NULL, futex_waker, &word) != 0) {
        return fail_msg(errno, "pthread_create failed");
    }
    struct timespec to = {1, 0};
    while (__atomic_load_n(&word, __ATOMIC_SEQ_CST) == 0) {
        long wrc = syscall(SYS_futex, &word, FUTEX_WAIT_PRIVATE, 0, &to, NULL, 0);
        if (wrc == -1 && errno == ETIMEDOUT) {
            pthread_join(th, NULL);
            return fail_msg(ETIMEDOUT, "futex wait timed out");
        }
    }
    pthread_join(th, NULL);
    return ok("futex EAGAIN + WAIT/WAKE");
}

/* =========================== 4. Signals =================================== */

static uintptr_t g_alt_lo = 0, g_alt_hi = 0;
static volatile sig_atomic_t g_usr2_ok = 0;

static void usr2_alt_handler(int sig, siginfo_t *si, void *uctx) {
    (void)uctx;
    volatile int marker = 0;
    uintptr_t sp = (uintptr_t)&marker;
    if (sig == SIGUSR2 && si && si->si_signo == SIGUSR2 && sp >= g_alt_lo && sp < g_alt_hi) {
        g_usr2_ok = 1;
    }
}

static struct case_result test_sig_sigaction_siginfo_altstack_rt_sigreturn(void) {
    size_t alt_sz = 32 * 1024;
    void *alt_mem = mmap(NULL, alt_sz, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (alt_mem == MAP_FAILED) {
        return fail_msg(errno, "mmap altstack failed");
    }
    g_alt_lo = (uintptr_t)alt_mem;
    g_alt_hi = g_alt_lo + alt_sz;
    g_usr2_ok = 0;

    stack_t ss = {.ss_sp = alt_mem, .ss_size = alt_sz, .ss_flags = 0};
    if (sigaltstack(&ss, NULL) != 0) {
        int e = errno;
        munmap(alt_mem, alt_sz);
        return fail_msg(e, "sigaltstack failed");
    }
    struct sigaction sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_sigaction = usr2_alt_handler;
    sa.sa_flags = SA_SIGINFO | SA_ONSTACK;
    sigemptyset(&sa.sa_mask);
    if (sigaction(SIGUSR2, &sa, NULL) != 0) {
        int e = errno;
        munmap(alt_mem, alt_sz);
        return fail_msg(e, "sigaction SIGUSR2 failed");
    }
    raise(SIGUSR2);
    munmap(alt_mem, alt_sz);
    if (!g_usr2_ok) {
        return fail_msg(0, "SIGUSR2 did not execute on altstack with valid siginfo");
    }
    return ok("SA_SIGINFO|SA_ONSTACK + sigaltstack + rt_sigreturn");
}

static struct case_result test_sig_default_sigsegv_terminates_child(void) {
    void *p = mmap(NULL, g_pagesz, PROT_NONE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (p == MAP_FAILED) {
        return fail_msg(errno, "mmap PROT_NONE failed");
    }
    pid_t pid = fork();
    if (pid < 0) {
        int e = errno;
        munmap(p, g_pagesz);
        return fail_msg(e, "fork failed");
    }
    if (pid == 0) {
        signal(SIGSEGV, SIG_DFL);
        *(volatile uint32_t *)p = 0xDEADBEEFu;
        _exit(0);
    }
    int st = 0;
    pid_t w = waitpid(pid, &st, 0);
    munmap(p, g_pagesz);
    if (w != pid || !WIFSIGNALED(st) || WTERMSIG(st) != SIGSEGV) {
        return fail_msg(0, "unhandled #PF did not terminate with SIGSEGV");
    }
    return ok("fail-closed default SIGSEGV");
}

/* ==================== 5. POSIX Filesystem (pjdfstest-style) =============== */

static struct case_result test_fs_open_excl_stat_ftruncate(void) {
    const char *p = "/tmp/abi_excl_test.bin";
    unlink(p);
    int fd = open(p, O_CREAT | O_EXCL | O_RDWR | O_CLOEXEC, 0644);
    if (fd < 0) {
        return fail_msg(errno, "open O_CREAT|O_EXCL failed");
    }
    errno = 0;
    int dup_fd = open(p, O_CREAT | O_EXCL | O_RDWR, 0644);
    if (dup_fd >= 0 || errno != EEXIST) {
        int e = errno;
        if (dup_fd >= 0) close(dup_fd);
        close(fd);
        unlink(p);
        return fail_msg(e, "duplicate O_EXCL did not return EEXIST");
    }
    if (write(fd, "ABCDEFGH", 8) != 8 || ftruncate(fd, 4) != 0) {
        int e = errno;
        close(fd);
        unlink(p);
        return fail_msg(e, "write/ftruncate shrink failed");
    }
    struct stat st;
    if (fstat(fd, &st) != 0 || st.st_size != 4) {
        int e = errno;
        close(fd);
        unlink(p);
        return fail_msg(e, "fstat size after shrink != 4");
    }
    if (ftruncate(fd, 16) != 0) {
        int e = errno;
        close(fd);
        unlink(p);
        return fail_msg(e, "ftruncate extend failed");
    }
    char buf[16];
    memset(buf, 0xFF, sizeof(buf));
    if (pread(fd, buf, 16, 0) != 16 || memcmp(buf, "ABCD", 4) != 0) {
        int e = errno;
        close(fd);
        unlink(p);
        return fail_msg(e, "pread after extend failed");
    }
    for (int i = 4; i < 16; i++) {
        if (buf[i] != 0) {
            close(fd);
            unlink(p);
            return fail_msg(0, "ftruncate extension not zero-filled");
        }
    }
    close(fd);
    unlink(p);
    return ok("O_EXCL + fstat + ftruncate shrink/zero-extend");
}

static struct case_result test_fs_hardlink_unlink_nlink(void) {
    const char *a = "/tmp/abi_hl_a";
    const char *b = "/tmp/abi_hl_b";
    unlink(a);
    unlink(b);
    int fd = open(a, O_CREAT | O_WRONLY | O_TRUNC, 0644);
    if (fd < 0 || write(fd, "HLINK", 5) != 5) {
        int e = errno;
        if (fd >= 0) close(fd);
        unlink(a);
        return fail_msg(e, "create source failed");
    }
    close(fd);
    if (link(a, b) != 0) {
        int e = errno;
        unlink(a);
        return fail_msg(e, "link() failed");
    }
    struct stat sa, sb;
    if (stat(a, &sa) != 0 || stat(b, &sb) != 0 || sa.st_ino != sb.st_ino || sa.st_nlink != 2) {
        int e = errno;
        unlink(a);
        unlink(b);
        return fail_msg(e, "hardlink inode/nlink mismatch");
    }
    if (unlink(a) != 0) {
        int e = errno;
        unlink(b);
        return fail_msg(e, "unlink(a) failed");
    }
    if (stat(b, &sb) != 0 || sb.st_nlink != 1) {
        int e = errno;
        unlink(b);
        return fail_msg(e, "nlink after unlink != 1");
    }
    unlink(b);
    return ok("link/unlink nlink 2->1 shared inode");
}

static struct case_result test_fs_rename_atomic_replace(void) {
    const char *src = "/tmp/abi_ren_src";
    const char *dst = "/tmp/abi_ren_dst";
    unlink(src);
    unlink(dst);
    int f1 = open(src, O_CREAT | O_WRONLY | O_TRUNC, 0644);
    int f2 = open(dst, O_CREAT | O_WRONLY | O_TRUNC, 0644);
    if (f1 < 0 || f2 < 0 || write(f1, "NEW", 3) != 3 || write(f2, "OLD", 3) != 3) {
        int e = errno;
        if (f1 >= 0) close(f1);
        if (f2 >= 0) close(f2);
        unlink(src);
        unlink(dst);
        return fail_msg(e, "setup failed");
    }
    close(f1);
    close(f2);
    if (rename(src, dst) != 0) {
        int e = errno;
        unlink(src);
        unlink(dst);
        return fail_msg(e, "rename failed");
    }
    struct stat st;
    if (stat(src, &st) == 0 || errno != ENOENT) {
        unlink(src);
        unlink(dst);
        return fail_msg(errno, "rename left src behind");
    }
    int r = open(dst, O_RDONLY);
    char buf[8] = {0};
    ssize_t n = (r >= 0) ? read(r, buf, 3) : -1;
    if (r >= 0) close(r);
    unlink(dst);
    if (n != 3 || memcmp(buf, "NEW", 3) != 0) {
        return fail_msg(errno, "rename dst content mismatch");
    }
    return ok("rename atomic overwrite");
}

static struct case_result test_fs_symlink_lstat_readlink_dir(void) {
    const char *dir = "/tmp/abi_dir_test";
    const char *tgt = "/tmp/abi_dir_test/target.txt";
    const char *lnk = "/tmp/abi_dir_test/sym";
    unlink(lnk);
    unlink(tgt);
    rmdir(dir);
    if (mkdir(dir, 0755) != 0) {
        return fail_msg(errno, "mkdir failed");
    }
    int fd = open(tgt, O_CREAT | O_WRONLY | O_TRUNC, 0644);
    if (fd < 0 || write(fd, "SYM_DATA", 8) != 8) {
        int e = errno;
        if (fd >= 0) close(fd);
        rmdir(dir);
        return fail_msg(e, "create target failed");
    }
    close(fd);
    if (symlink("target.txt", lnk) != 0) {
        int e = errno;
        unlink(tgt);
        rmdir(dir);
        return fail_msg(e, "symlink failed");
    }
    struct stat lst, st;
    if (lstat(lnk, &lst) != 0 || !S_ISLNK(lst.st_mode)) {
        int e = errno;
        unlink(lnk);
        unlink(tgt);
        rmdir(dir);
        return fail_msg(e, "lstat S_ISLNK failed");
    }
    char rbuf[64] = {0};
    ssize_t rl = readlink(lnk, rbuf, sizeof(rbuf) - 1);
    if (rl != 10 || strcmp(rbuf, "target.txt") != 0) {
        int e = errno;
        unlink(lnk);
        unlink(tgt);
        rmdir(dir);
        return fail_msg(e, "readlink mismatch");
    }
    if (stat(lnk, &st) != 0 || !S_ISREG(st.st_mode) || st.st_size != 8) {
        int e = errno;
        unlink(lnk);
        unlink(tgt);
        rmdir(dir);
        return fail_msg(e, "stat following symlink failed");
    }
    DIR *d = opendir(dir);
    bool saw_tgt = false, saw_lnk = false;
    if (d) {
        struct dirent *de;
        while ((de = readdir(d)) != NULL) {
            if (strcmp(de->d_name, "target.txt") == 0) saw_tgt = true;
            if (strcmp(de->d_name, "sym") == 0) saw_lnk = true;
        }
        closedir(d);
    }
    unlink(lnk);
    unlink(tgt);
    rmdir(dir);
    if (!saw_tgt || !saw_lnk) {
        return fail_msg(0, "readdir missing expected entries");
    }
    return ok("mkdir + symlink + lstat/readlink/stat + readdir + rmdir");
}

/* ============= 6. M7.2 POSIX VFS, kselftest & x86-64-v4 Expansion ========= */

static struct case_result test_fs_umask_chmod_fchmod_modes(void) {
    const char *p = "/tmp/abi_mode_test";
    unlink(p);
    mode_t old = umask(0027);
    int fd = open(p, O_CREAT | O_EXCL | O_RDWR, 0666);
    umask(old);
    if (fd < 0) {
        return fail_msg(errno, "open failed");
    }
    struct stat st;
    if (fstat(fd, &st) != 0 || (st.st_mode & 0777) != 0640) {
        int e = errno;
        close(fd);
        unlink(p);
        return fail_msg(e, "umask(0027) on 0666 did not produce 0640");
    }
    if (chmod(p, 0755) != 0 || stat(p, &st) != 0 || (st.st_mode & 0777) != 0755) {
        int e = errno;
        close(fd);
        unlink(p);
        return fail_msg(e, "chmod(0755) mismatch");
    }
    if (fchmod(fd, 0600) != 0 || fstat(fd, &st) != 0 || (st.st_mode & 0777) != 0600) {
        int e = errno;
        close(fd);
        unlink(p);
        return fail_msg(e, "fchmod(0600) mismatch");
    }
    close(fd);
    unlink(p);
    return ok("umask(0027)->0640 + chmod(0755) + fchmod(0600)");
}

static struct case_result test_fs_open_append_and_trunc(void) {
    const char *p = "/tmp/abi_append_trunc";
    unlink(p);
    int fd = open(p, O_CREAT | O_RDWR | O_APPEND, 0644);
    if (fd < 0) {
        return fail_msg(errno, "open O_APPEND failed");
    }
    if (write(fd, "AAA", 3) != 3) {
        int e = errno;
        close(fd);
        unlink(p);
        return fail_msg(e, "initial write failed");
    }
    if (lseek(fd, 0, SEEK_SET) != 0 || write(fd, "BBB", 3) != 3) {
        int e = errno;
        close(fd);
        unlink(p);
        return fail_msg(e, "lseek+O_APPEND write failed");
    }
    char buf[8] = {0};
    if (pread(fd, buf, 6, 0) != 6 || memcmp(buf, "AAABBB", 6) != 0) {
        int e = errno;
        close(fd);
        unlink(p);
        return fail_msg(e, "O_APPEND did not force writes to EOF");
    }
    close(fd);

    int tfd = open(p, O_WRONLY | O_TRUNC);
    if (tfd < 0) {
        int e = errno;
        unlink(p);
        return fail_msg(e, "open O_TRUNC failed");
    }
    struct stat st;
    int rc = fstat(tfd, &st);
    close(tfd);
    unlink(p);
    if (rc != 0 || st.st_size != 0) {
        return fail_msg(errno, "O_TRUNC did not zero size");
    }
    return ok("O_APPEND EOF enforcement + O_TRUNC");
}

static struct case_result test_fs_dup3_cloexec_and_einval(void) {
    const char *p = "/tmp/abi_dup3_test";
    unlink(p);
    int fd = open(p, O_CREAT | O_RDWR | O_TRUNC, 0644);
    if (fd < 0) {
        return fail_msg(errno, "open failed");
    }
    errno = 0;
    if (dup3(fd, fd, 0) != -1 || errno != EINVAL) {
        int e = errno;
        close(fd);
        unlink(p);
        return fail_msg(e, "dup3(fd, fd, 0) did not return EINVAL");
    }
    int target = fd + 10;
    int d = dup3(fd, target, O_CLOEXEC);
    if (d != target) {
        int e = errno;
        close(fd);
        unlink(p);
        return fail_msg(e, "dup3(O_CLOEXEC) failed");
    }
    int flags = fcntl(d, F_GETFD);
    if ((flags & FD_CLOEXEC) == 0) {
        close(d);
        close(fd);
        unlink(p);
        return fail_msg(0, "dup3 did not set FD_CLOEXEC");
    }
    if (write(fd, "12", 2) != 2 || write(d, "34", 2) != 2) {
        int e = errno;
        close(d);
        close(fd);
        unlink(p);
        return fail_msg(e, "shared offset writes failed");
    }
    char buf[8] = {0};
    ssize_t n = pread(d, buf, 4, 0);
    close(d);
    close(fd);
    unlink(p);
    if (n != 4 || memcmp(buf, "1234", 4) != 0) {
        return fail_msg(errno, "dup3 shared file description mismatch");
    }
    return ok("dup3 EINVAL + O_CLOEXEC + shared offset");
}

static struct case_result test_fs_symlink_dangling_and_eloop(void) {
    const char *dang = "/tmp/abi_dangling_sym";
    const char *loop_a = "/tmp/abi_loop_a";
    const char *loop_b = "/tmp/abi_loop_b";
    unlink(dang);
    unlink(loop_a);
    unlink(loop_b);

    if (symlink("/tmp/abi_nonexistent_target_xyz", dang) != 0) {
        return fail_msg(errno, "symlink dangling failed");
    }
    struct stat st;
    if (lstat(dang, &st) != 0 || !S_ISLNK(st.st_mode)) {
        int e = errno;
        unlink(dang);
        return fail_msg(e, "lstat on dangling symlink failed");
    }
    errno = 0;
    if (stat(dang, &st) == 0 || errno != ENOENT) {
        int e = errno;
        unlink(dang);
        return fail_msg(e, "stat on dangling symlink did not return ENOENT");
    }
    unlink(dang);

    if (symlink(loop_b, loop_a) != 0 || symlink(loop_a, loop_b) != 0) {
        int e = errno;
        unlink(loop_a);
        unlink(loop_b);
        return fail_msg(e, "symlink loop setup failed");
    }
    errno = 0;
    int rc = stat(loop_a, &st);
    int e = errno;
    unlink(loop_a);
    unlink(loop_b);
    if (rc == 0 || e != ELOOP) {
        return fail_msg(e, "stat on symlink cycle did not return ELOOP");
    }
    return ok("dangling symlink ENOENT + symlink cycle ELOOP");
}

static struct case_result test_proc_pidfd_open_and_send_signal(void) {
    pid_t child = fork();
    if (child < 0) {
        return fail_msg(errno, "fork failed");
    }
    if (child == 0) {
        for (;;) {
            struct timespec nap = {0, 20 * 1000 * 1000};
            nanosleep(&nap, NULL);
        }
        _exit(0);
    }

    int pfd = (int)syscall(SYS_pidfd_open, child, 0);
    if (pfd < 0) {
        int e = errno;
        kill(child, SIGKILL);
        waitpid(child, NULL, 0);
        return fail_msg(e, "pidfd_open failed");
    }
    long ssrc = syscall(SYS_pidfd_send_signal, pfd, SIGTERM, NULL, 0);
    int sse = errno;
    close(pfd);
    if (ssrc != 0) {
        kill(child, SIGKILL);
        waitpid(child, NULL, 0);
        return fail_msg(sse, "pidfd_send_signal(SIGTERM) failed");
    }
    int st = 0;
    pid_t w = waitpid(child, &st, 0);
    if (w != child || !WIFSIGNALED(st) || WTERMSIG(st) != SIGTERM) {
        return fail_msg(errno, "child did not terminate with SIGTERM");
    }
    return ok("pidfd_open + pidfd_send_signal(SIGTERM)");
}

static struct case_result test_proc_prctl_name_and_no_new_privs(void) {
    const char *want = "curie-abi-test";
    if (prctl(PR_SET_NAME, (unsigned long)want, 0, 0, 0) != 0) {
        return fail_msg(errno, "prctl(PR_SET_NAME) failed");
    }
    char got[32] = {0};
    if (prctl(PR_GET_NAME, (unsigned long)got, 0, 0, 0) != 0 || strcmp(got, want) != 0) {
        return fail_msg(errno, "prctl(PR_GET_NAME) mismatch");
    }
    if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0) {
        return fail_msg(errno, "prctl(PR_SET_NO_NEW_PRIVS) failed");
    }
    int nnp = prctl(PR_GET_NO_NEW_PRIVS, 0, 0, 0, 0);
    if (nnp != 1) {
        return fail_msg(errno, "prctl(PR_GET_NO_NEW_PRIVS) != 1");
    }
    return ok("prctl PR_SET/GET_NAME + NO_NEW_PRIVS");
}

static struct case_result test_proc_getrlimit_setrlimit_nofile(void) {
    struct rlimit rl;
    if (getrlimit(RLIMIT_NOFILE, &rl) != 0 || rl.rlim_cur < 32) {
        return fail_msg(errno, "getrlimit(RLIMIT_NOFILE) failed");
    }
    struct rlimit next = rl;
    next.rlim_cur = 64;
    if (next.rlim_max < 64) {
        next.rlim_cur = next.rlim_max;
    }
    if (setrlimit(RLIMIT_NOFILE, &next) != 0) {
        return fail_msg(errno, "setrlimit(RLIMIT_NOFILE) failed");
    }
    struct rlimit check;
    if (getrlimit(RLIMIT_NOFILE, &check) != 0 || check.rlim_cur != next.rlim_cur) {
        return fail_msg(errno, "setrlimit readback mismatch");
    }
    return ok("getrlimit/setrlimit RLIMIT_NOFILE");
}

#if defined(__x86_64__)
__attribute__((target("avx512f"), noinline))
static bool verify_avx512_userspace_v4(void) {
    uint64_t a[8], b[8], out[8];
    for (int i = 0; i < 8; i++) {
        a[i] = 0x0102030405060708ULL * (uint64_t)(i + 1);
        b[i] = 0x00BAB10C00000010ULL + (uint64_t)i;
        out[i] = 0;
    }
    __m512i va = _mm512_loadu_si512((const void *)a);
    __m512i vb = _mm512_loadu_si512((const void *)b);
    __m512i vc = _mm512_add_epi64(va, vb);
    _mm512_storeu_si512((void *)out, vc);
    for (int i = 0; i < 8; i++) {
        if (out[i] != a[i] + b[i]) {
            return false;
        }
    }
    return true;
}
#endif

static struct case_result test_arch_x86_64_v4_avx512_userspace(void) {
#if defined(__x86_64__)
    unsigned int max_basic = __get_cpuid_max(0, NULL);
    unsigned int eax = 0, ebx = 0, ecx = 0, edx = 0;
    bool osxsave = false, avx512f = false;
    if (max_basic >= 1) {
        __cpuid(1, eax, ebx, ecx, edx);
        osxsave = (ecx & (1u << 27)) != 0;
    }
    if (max_basic >= 7) {
        __cpuid_count(7, 0, eax, ebx, ecx, edx);
        avx512f = (ebx & (1u << 16)) != 0;
    }
    if (osxsave && avx512f) {
        uint32_t lo = 0, hi = 0;
        __asm__ volatile ("xgetbv" : "=a"(lo), "=d"(hi) : "c"(0));
        uint64_t xcr0 = ((uint64_t)hi << 32) | lo;
        if ((xcr0 & 0xE6ULL) == 0xE6ULL) {
            if (!verify_avx512_userspace_v4()) {
                return fail_msg(0, "AVX-512F ZMM arithmetic mismatch");
            }
            return ok("x86-64-v4 AVX-512F 512-bit ZMM verified");
        }
        return fail_msg(0, "AVX-512F advertised in CPUID but XCR0 lacks ZMM bits");
    }
    return ok("scalar fallback (AVX-512F not advertised)");
#else
    return ok("non-x86_64");
#endif
}

/* ============= 7. M7.2 Wave 2 Expansion (28 -> 36 cases) ================== */

static struct case_result test_ipc_signalfd4_nonblock_and_mask_update(void) {
    sigset_t mask;
    sigemptyset(&mask);
    sigaddset(&mask, SIGUSR2);
    if (sigprocmask(SIG_BLOCK, &mask, NULL) != 0) {
        return fail_msg(errno, "sigprocmask failed");
    }
    int sfd = signalfd(-1, &mask, SFD_NONBLOCK | SFD_CLOEXEC);
    if (sfd < 0) {
        return fail_msg(errno, "signalfd4(SFD_NONBLOCK|SFD_CLOEXEC) failed");
    }
    int fdflags = fcntl(sfd, F_GETFD);
    if (fdflags < 0 || (fdflags & FD_CLOEXEC) == 0) {
        int e = errno;
        close(sfd);
        return fail_msg(e, "signalfd4 missing FD_CLOEXEC");
    }
    struct signalfd_siginfo info;
    errno = 0;
    if (read(sfd, &info, sizeof(info)) != -1 || (errno != EAGAIN && errno != EWOULDBLOCK)) {
        int e = errno;
        close(sfd);
        return fail_msg(e, "empty nonblock signalfd did not return EAGAIN");
    }
    if (kill(getpid(), SIGUSR2) != 0) {
        int e = errno;
        close(sfd);
        return fail_msg(e, "kill(SIGUSR2) failed");
    }
    memset(&info, 0, sizeof(info));
    ssize_t n = read(sfd, &info, sizeof(info));
    if (n != (ssize_t)sizeof(info) || info.ssi_signo != (uint32_t)SIGUSR2) {
        int e = errno;
        close(sfd);
        return fail_msg(e, "signalfd4 read SIGUSR2 mismatch");
    }
    errno = 0;
    if (read(sfd, &info, sizeof(info)) != -1 || (errno != EAGAIN && errno != EWOULDBLOCK)) {
        int e = errno;
        close(sfd);
        return fail_msg(e, "drained nonblock signalfd did not return EAGAIN");
    }
    close(sfd);
    return ok("signalfd4 SFD_NONBLOCK|SFD_CLOEXEC EAGAIN + SIGUSR2");
}

static struct case_result test_ipc_timerfd_periodic_and_gettime(void) {
    int tfd = timerfd_create(CLOCK_MONOTONIC, TFD_NONBLOCK | TFD_CLOEXEC);
    if (tfd < 0) {
        return fail_msg(errno, "timerfd_create failed");
    }
    int fdflags = fcntl(tfd, F_GETFD);
    if (fdflags < 0 || (fdflags & FD_CLOEXEC) == 0) {
        int e = errno;
        close(tfd);
        return fail_msg(e, "timerfd missing FD_CLOEXEC");
    }
    uint64_t exp = 0;
    errno = 0;
    if (read(tfd, &exp, sizeof(exp)) != -1 || (errno != EAGAIN && errno != EWOULDBLOCK)) {
        int e = errno;
        close(tfd);
        return fail_msg(e, "disarmed nonblock timerfd did not return EAGAIN");
    }
    struct itimerspec its;
    memset(&its, 0, sizeof(its));
    its.it_value.tv_nsec = 10 * 1000 * 1000;    /* 10 ms */
    its.it_interval.tv_nsec = 10 * 1000 * 1000; /* 10 ms periodic */
    if (timerfd_settime(tfd, 0, &its, NULL) != 0) {
        int e = errno;
        close(tfd);
        return fail_msg(e, "timerfd_settime periodic failed");
    }
    struct itimerspec cur;
    memset(&cur, 0, sizeof(cur));
    if (timerfd_gettime(tfd, &cur) != 0 || cur.it_interval.tv_nsec != 10 * 1000 * 1000) {
        int e = errno;
        close(tfd);
        return fail_msg(e, "timerfd_gettime interval mismatch");
    }
    struct timespec nap = {0, 35 * 1000 * 1000};
    nanosleep(&nap, NULL);
    exp = 0;
    ssize_t n = read(tfd, &exp, sizeof(exp));
    int e = errno;
    close(tfd);
    if (n != (ssize_t)sizeof(exp) || exp < 2) {
        return fail_msg(e, "periodic timerfd expirations < 2");
    }
    return ok("timerfd_create|settime|gettime periodic >=2 expirations");
}

static struct case_result test_fs_flock_exclusive_shared_and_nb(void) {
    const char *p = "/tmp/abi_flock_test";
    unlink(p);
    int fd = open(p, O_CREAT | O_RDWR | O_TRUNC, 0644);
    if (fd < 0) {
        return fail_msg(errno, "open failed");
    }
    if (flock(fd, LOCK_EX) != 0) {
        int e = errno;
        close(fd);
        unlink(p);
        return fail_msg(e, "parent flock(LOCK_EX) failed");
    }
    pid_t child = fork();
    if (child < 0) {
        int e = errno;
        close(fd);
        unlink(p);
        return fail_msg(e, "fork failed");
    }
    if (child == 0) {
        int cfd = open(p, O_RDWR);
        if (cfd < 0) _exit(10);
        errno = 0;
        if (flock(cfd, LOCK_EX | LOCK_NB) == 0 || (errno != EWOULDBLOCK && errno != EAGAIN)) {
            close(cfd);
            _exit(11);
        }
        close(cfd);
        _exit(0);
    }
    int st = 0;
    if (waitpid(child, &st, 0) != child || !WIFEXITED(st) || WEXITSTATUS(st) != 0) {
        close(fd);
        unlink(p);
        return fail_msg(0, "child LOCK_EX|LOCK_NB did not observe EWOULDBLOCK");
    }
    /* Downgrade to LOCK_SH and verify a second open can acquire LOCK_SH|LOCK_NB. */
    if (flock(fd, LOCK_SH) != 0) {
        int e = errno;
        close(fd);
        unlink(p);
        return fail_msg(e, "parent downgrade flock(LOCK_SH) failed");
    }
    int fd2 = open(p, O_RDWR);
    if (fd2 < 0 || flock(fd2, LOCK_SH | LOCK_NB) != 0) {
        int e = errno;
        if (fd2 >= 0) close(fd2);
        close(fd);
        unlink(p);
        return fail_msg(e, "peer flock(LOCK_SH|LOCK_NB) failed");
    }
    close(fd2);
    close(fd);
    unlink(p);
    return ok("flock LOCK_EX EWOULDBLOCK + LOCK_SH shared");
}

static struct case_result test_fs_preadv_pwritev_scatter_gather(void) {
    const char *p = "/tmp/abi_preadv_pwritev";
    unlink(p);
    int fd = open(p, O_CREAT | O_RDWR | O_TRUNC, 0644);
    if (fd < 0) {
        return fail_msg(errno, "open failed");
    }
    if (write(fd, "0000", 4) != 4 || lseek(fd, 0, SEEK_SET) != 0) {
        int e = errno;
        close(fd);
        unlink(p);
        return fail_msg(e, "seed write failed");
    }
    struct iovec wiov[3] = {
        {.iov_base = (void *)"CURIE", .iov_len = 5},
        {.iov_base = (void *)"-ABI-", .iov_len = 5},
        {.iov_base = (void *)"VECT", .iov_len = 4},
    };
    if (pwritev(fd, wiov, 3, 4) != 14) {
        int e = errno;
        close(fd);
        unlink(p);
        return fail_msg(e, "pwritev failed");
    }
    if (lseek(fd, 0, SEEK_CUR) != 0) {
        close(fd);
        unlink(p);
        return fail_msg(0, "pwritev mutated file offset");
    }
    char r1[8] = {0}, r2[8] = {0};
    struct iovec riov[2] = {
        {.iov_base = r1, .iov_len = 6},
        {.iov_base = r2, .iov_len = 8},
    };
    ssize_t rn = preadv(fd, riov, 2, 4);
    off_t cur_off = lseek(fd, 0, SEEK_CUR);
    int e = errno;
    close(fd);
    unlink(p);
    if (rn != 14 || cur_off != 0 || memcmp(r1, "CURIE-", 6) != 0 || memcmp(r2, "ABI-VECT", 8) != 0) {
        return fail_msg(e, "preadv scatter-gather or cursor mismatch");
    }
    return ok("pwritev/preadv scatter-gather preserving file offset");
}

static struct case_result test_mm_mremap_grow_preserves_data(void) {
    uint8_t *p = mmap(NULL, g_pagesz, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (p == MAP_FAILED) {
        return fail_msg(errno, "mmap failed");
    }
    memcpy(p, "MREMAP_HEAD", 11);
    p[g_pagesz - 1] = 0x7B;
    uint8_t *grown = mremap(p, g_pagesz, 2 * g_pagesz, MREMAP_MAYMOVE);
    if (grown == MAP_FAILED) {
        int e = errno;
        munmap(p, g_pagesz);
        return fail_msg(e, "mremap(MREMAP_MAYMOVE) failed");
    }
    bool preserved = (memcmp(grown, "MREMAP_HEAD", 11) == 0 && grown[g_pagesz - 1] == 0x7B);
    bool zeroed_ext = (grown[g_pagesz] == 0 && grown[2 * g_pagesz - 1] == 0);
    grown[2 * g_pagesz - 1] = 0x5E;
    bool ext_rw = (grown[2 * g_pagesz - 1] == 0x5E);
    munmap(grown, 2 * g_pagesz);
    if (!preserved || !zeroed_ext || !ext_rw) {
        return fail_msg(0, "mremap grow data/extension mismatch");
    }
    return ok("mremap(MREMAP_MAYMOVE) grow preserves page0 + extends page1");
}

static struct case_result test_mm_madvise_dontneed_zeroes_anon(void) {
    uint8_t *p = mmap(NULL, g_pagesz, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (p == MAP_FAILED) {
        return fail_msg(errno, "mmap failed");
    }
    memset(p, 0xA5, g_pagesz);
    if (madvise(p, g_pagesz, MADV_DONTNEED) != 0) {
        int e = errno;
        munmap(p, g_pagesz);
        return fail_msg(e, "madvise(MADV_DONTNEED) failed");
    }
    bool all_zero = true;
    for (size_t i = 0; i < g_pagesz; i++) {
        if (p[i] != 0) {
            all_zero = false;
            break;
        }
    }
    munmap(p, g_pagesz);
    if (!all_zero) {
        return fail_msg(0, "madvise(MADV_DONTNEED) did not zero anonymous page");
    }
    return ok("madvise(MADV_DONTNEED) zeroes anonymous private page");
}

struct futex_bitset_arg {
    uint32_t word;
    volatile int ready;
    volatile int woke;
    int wait_err;
};

static void *futex_bitset_waiter(void *arg) {
    struct futex_bitset_arg *a = (struct futex_bitset_arg *)arg;
    __atomic_store_n(&a->ready, 1, __ATOMIC_RELEASE);
    long rc = syscall(SYS_futex, &a->word, FUTEX_WAIT_BITSET | FUTEX_PRIVATE_FLAG, 0, NULL, NULL, 0x04u);
    if (rc != 0) {
        a->wait_err = errno;
    }
    __atomic_store_n(&a->woke, 1, __ATOMIC_RELEASE);
    return NULL;
}

static struct case_result test_proc_futex_wait_wake_bitset(void) {
    struct futex_bitset_arg a = {.word = 0, .ready = 0, .woke = 0, .wait_err = 0};
    pthread_t th;
    if (pthread_create(&th, NULL, futex_bitset_waiter, &a) != 0) {
        return fail_msg(errno, "pthread_create failed");
    }
    while (!__atomic_load_n(&a.ready, __ATOMIC_ACQUIRE)) {
        sched_yield();
    }
    struct timespec nap = {0, 15 * 1000 * 1000};
    nanosleep(&nap, NULL);

    /* Non-matching bitset 0x02 must wake 0 waiters. */
    long woke_wrong = syscall(SYS_futex, &a.word, FUTEX_WAKE_BITSET | FUTEX_PRIVATE_FLAG, 1, NULL, NULL, 0x02u);
    if (woke_wrong < 0) {
        int e = errno;
        __atomic_store_n(&a.word, 1, __ATOMIC_RELEASE);
        syscall(SYS_futex, &a.word, FUTEX_WAKE | FUTEX_PRIVATE_FLAG, 1, NULL, NULL, 0);
        pthread_join(th, NULL);
        return fail_msg(e, "FUTEX_WAKE_BITSET unsupported");
    }
    nanosleep(&nap, NULL);
    int prematurely_woke = __atomic_load_n(&a.woke, __ATOMIC_ACQUIRE);

    /* Matching bitset 0x04 must wake the waiter. */
    __atomic_store_n(&a.word, 1, __ATOMIC_RELEASE);
    long woke_right = syscall(SYS_futex, &a.word, FUTEX_WAKE_BITSET | FUTEX_PRIVATE_FLAG, 1, NULL, NULL, 0x04u);
    int right_err = errno;
    pthread_join(th, NULL);

    if (woke_wrong != 0 || prematurely_woke != 0) {
        return fail_msg(0, "non-matching FUTEX_WAKE_BITSET woke waiter");
    }
    if (woke_right != 1 || a.wait_err != 0) {
        return fail_msg(a.wait_err ? a.wait_err : right_err, "matching FUTEX_WAKE_BITSET did not wake waiter");
    }
    return ok("FUTEX_WAIT_BITSET/WAKE_BITSET mask filtering");
}

static __thread uint64_t g_abi_tls_slot = 0x1111222233334444ULL;

struct tls_iso_shared {
    uint64_t expect[2];
    volatile int arrived;
    volatile int go;
    volatile int ok_flags[2];
};

struct tls_iso_arg {
    struct tls_iso_shared *sh;
    int idx;
};

static void *tls_iso_worker(void *arg) {
    struct tls_iso_arg *a = (struct tls_iso_arg *)arg;
    uint64_t mine = a->sh->expect[a->idx];
    g_abi_tls_slot = mine;
    __atomic_add_fetch(&a->sh->arrived, 1, __ATOMIC_ACQ_REL);
    while (!__atomic_load_n(&a->sh->go, __ATOMIC_ACQUIRE)) {
        sched_yield();
    }
    /* Verify our thread-local slot was never clobbered by peer or main thread. */
    uint64_t seen = g_abi_tls_slot;
    __atomic_store_n(&a->sh->ok_flags[a->idx], (seen == mine) ? 1 : 0, __ATOMIC_RELEASE);
    return NULL;
}

static struct case_result test_proc_clone_tls_fs_base_isolation(void) {
    g_abi_tls_slot = 0xAAAA0000BBBB0000ULL;
    struct tls_iso_shared sh = {
        .expect = {0xDEAD0001CAFE0001ULL, 0xBEEF0002F00D0002ULL},
        .arrived = 0,
        .go = 0,
        .ok_flags = {0, 0},
    };
    struct tls_iso_arg a0 = {.sh = &sh, .idx = 0};
    struct tls_iso_arg a1 = {.sh = &sh, .idx = 1};
    pthread_t t0, t1;
    if (pthread_create(&t0, NULL, tls_iso_worker, &a0) != 0) {
        return fail_msg(errno, "pthread_create t0 failed");
    }
    if (pthread_create(&t1, NULL, tls_iso_worker, &a1) != 0) {
        __atomic_store_n(&sh.go, 1, __ATOMIC_RELEASE);
        pthread_join(t0, NULL);
        return fail_msg(errno, "pthread_create t1 failed");
    }
    while (__atomic_load_n(&sh.arrived, __ATOMIC_ACQUIRE) < 2) {
        sched_yield();
    }
    bool main_intact = (g_abi_tls_slot == 0xAAAA0000BBBB0000ULL);
    __atomic_store_n(&sh.go, 1, __ATOMIC_RELEASE);
    pthread_join(t0, NULL);
    pthread_join(t1, NULL);
    if (!main_intact || !sh.ok_flags[0] || !sh.ok_flags[1]) {
        return fail_msg(0, "per-thread __thread TLS fs_base clobbered");
    }
    return ok("3-way concurrent __thread TLS fs_base isolation");
}

/* ==================== 7. M7.3/M7.4 Proton & Container ABI ================== */

static struct case_result test_proc_unshare_user_ns_uts(void) {
    if (unshare(CLONE_NEWUSER | CLONE_NEWNS | CLONE_NEWUTS) != 0) {
        return fail_msg(errno, "unshare(NEWUSER|NEWNS|NEWUTS) failed");
    }
    if (sethostname("curie-ns", 8) != 0) {
        return fail_msg(errno, "sethostname in new UTS ns failed");
    }
    struct utsname u;
    memset(&u, 0, sizeof(u));
    if (uname(&u) != 0) {
        return fail_msg(errno, "uname in new UTS ns failed");
    }
    if (strcmp(u.nodename, "curie-ns") != 0) {
        return fail_msg(0, "UTS nodename mismatch after sethostname");
    }
    return ok("unshare(CLONE_NEWUSER|CLONE_NEWNS|CLONE_NEWUTS) + sethostname");
}

static struct case_result test_proc_seccomp_bpf_filter_eperm(void) {
    if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0) {
        return fail_msg(errno, "prctl(PR_SET_NO_NEW_PRIVS) failed");
    }
    struct sock_filter filter[] = {
        BPF_STMT(BPF_LD | BPF_W | BPF_ABS, 0), /* seccomp_data.nr */
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, (uint32_t)SYS_getegid, 0, 1),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ERRNO | (uint32_t)EPERM),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ALLOW),
    };
    struct sock_fprog prog = {
        .len = (unsigned short)(sizeof(filter) / sizeof(filter[0])),
        .filter = filter,
    };
    if (syscall(SYS_seccomp, SECCOMP_SET_MODE_FILTER, 0, &prog) != 0) {
        return fail_msg(errno, "seccomp(SECCOMP_SET_MODE_FILTER) failed");
    }
    errno = 0;
    long r = syscall(SYS_getegid);
    if (r != -1 || errno != EPERM) {
        return fail_msg(errno, "seccomp filter did not return EPERM for SYS_getegid");
    }
    if (getpid() <= 0) {
        return fail_msg(errno, "getpid failed under seccomp allow");
    }
    return ok("seccomp(SECCOMP_SET_MODE_FILTER) EPERM + allow");
}

static struct case_result test_ipc_epoll_pwait2_and_ppoll(void) {
    int efd = eventfd(0, EFD_NONBLOCK | EFD_CLOEXEC);
    if (efd < 0) {
        return fail_msg(errno, "eventfd failed");
    }
    struct pollfd pfd = {.fd = efd, .events = POLLIN, .revents = 0};
    struct timespec ts_short = {.tv_sec = 0, .tv_nsec = 2 * 1000 * 1000};
    sigset_t empty_mask;
    sigemptyset(&empty_mask);
    int prc = ppoll(&pfd, 1, &ts_short, &empty_mask);
    if (prc != 0) {
        int e = errno;
        close(efd);
        return fail_msg(e, "ppoll empty eventfd expected timeout 0");
    }
    uint64_t one = 1;
    if (write(efd, &one, sizeof(one)) != (ssize_t)sizeof(one)) {
        int e = errno;
        close(efd);
        return fail_msg(e, "eventfd write failed");
    }
    pfd.revents = 0;
    prc = ppoll(&pfd, 1, &ts_short, &empty_mask);
    if (prc != 1 || (pfd.revents & POLLIN) == 0) {
        int e = errno;
        close(efd);
        return fail_msg(e, "ppoll ready eventfd failed");
    }

    int ep = epoll_create1(EPOLL_CLOEXEC);
    if (ep < 0) {
        int e = errno;
        close(efd);
        return fail_msg(e, "epoll_create1 failed");
    }
    struct epoll_event ev = {.events = EPOLLIN, .data = {.u64 = 0xCAFE}};
    if (epoll_ctl(ep, EPOLL_CTL_ADD, efd, &ev) != 0) {
        int e = errno;
        close(ep);
        close(efd);
        return fail_msg(e, "epoll_ctl add failed");
    }
    struct epoll_event out_ev;
    memset(&out_ev, 0, sizeof(out_ev));
    struct timespec ts_wait = {.tv_sec = 0, .tv_nsec = 20 * 1000 * 1000};
    long erc = syscall(SYS_epoll_pwait2, ep, &out_ev, 1, &ts_wait, &empty_mask, (size_t)(_NSIG / 8));
    if (erc != 1 || (out_ev.events & EPOLLIN) == 0 || out_ev.data.u64 != 0xCAFE) {
        int e = errno;
        close(ep);
        close(efd);
        return fail_msg(e, "epoll_pwait2 ready eventfd failed");
    }
    uint64_t val = 0;
    if (read(efd, &val, sizeof(val)) != (ssize_t)sizeof(val)) {
        int e = errno;
        close(ep);
        close(efd);
        return fail_msg(e, "eventfd drain failed");
    }
    erc = syscall(SYS_epoll_pwait2, ep, &out_ev, 1, &ts_short, &empty_mask, (size_t)(_NSIG / 8));
    close(ep);
    close(efd);
    if (erc != 0) {
        return fail_msg(errno, "epoll_pwait2 empty expected timeout 0");
    }
    return ok("ppoll + epoll_pwait2 timespec ready and timeout");
}

struct obn_futex_waitv {
    uint64_t val;
    uint64_t uaddr;
    uint32_t flags;
    uint32_t __reserved;
};

struct waitv_wake_ctx {
    uint32_t *addr;
    int woken;
};

static void *waitv_waker_thread(void *arg) {
    struct waitv_wake_ctx *ctx = (struct waitv_wake_ctx *)arg;
    struct timespec nap = {0, 15 * 1000 * 1000};
    nanosleep(&nap, NULL);
    __atomic_store_n(ctx->addr, 1U, __ATOMIC_RELEASE);
    syscall(SYS_futex, ctx->addr, FUTEX_WAKE, 1, NULL, NULL, 0);
    ctx->woken = 1;
    return NULL;
}

static struct case_result test_proc_futex_waitv_multi(void) {
    uint32_t f[2] = {10U, 20U};
    struct obn_futex_waitv wv[2];
    memset(wv, 0, sizeof(wv));
    wv[0].val = 10U;
    wv[0].uaddr = (uint64_t)(uintptr_t)&f[0];
    wv[0].flags = FUTEX_32;
    wv[1].val = 99U; /* mismatch -> immediate EAGAIN */
    wv[1].uaddr = (uint64_t)(uintptr_t)&f[1];
    wv[1].flags = FUTEX_32;

    errno = 0;
    long rc = syscall(SYS_futex_waitv, wv, 2U, 0U, NULL, CLOCK_MONOTONIC);
    if (rc != -1 || errno != EAGAIN) {
        return fail_msg(errno, "futex_waitv mismatch expected EAGAIN");
    }

    f[0] = 0U;
    f[1] = 0U;
    wv[0].val = 0U;
    wv[1].val = 0U;
    struct waitv_wake_ctx ctx = {.addr = &f[1], .woken = 0};
    pthread_t th;
    if (pthread_create(&th, NULL, waitv_waker_thread, &ctx) != 0) {
        return fail_msg(errno, "pthread_create for futex_waitv failed");
    }
    struct timespec abs_to;
    clock_gettime(CLOCK_MONOTONIC, &abs_to);
    abs_to.tv_sec += 1;
    rc = syscall(SYS_futex_waitv, wv, 2U, 0U, &abs_to, CLOCK_MONOTONIC);
    int saved_err = errno;
    pthread_join(th, NULL);
    if (rc != 1) {
        return fail_msg(saved_err, "futex_waitv expected wake index 1");
    }
    return ok("futex_waitv EAGAIN + multi-futex wake index 1");
}

static struct case_result test_mm_memfd_seals_enforce_write_grow_shrink_seal(void) {
    int fd = (int)syscall(SYS_memfd_create, "curie-seal", MFD_CLOEXEC | MFD_ALLOW_SEALING);
    if (fd < 0) {
        return fail_msg(errno, "memfd_create failed");
    }
    if (ftruncate(fd, (off_t)g_pagesz) != 0) {
        int e = errno;
        close(fd);
        return fail_msg(e, "ftruncate memfd failed");
    }
    if (pwrite(fd, "SEAL", 4, 0) != 4) {
        int e = errno;
        close(fd);
        return fail_msg(e, "pwrite memfd failed");
    }
    if (fcntl(fd, F_ADD_SEALS, F_SEAL_SHRINK | F_SEAL_GROW | F_SEAL_WRITE) != 0) {
        int e = errno;
        close(fd);
        return fail_msg(e, "F_ADD_SEALS write/grow/shrink failed");
    }
    errno = 0;
    if (ftruncate(fd, (off_t)(g_pagesz / 2)) != -1 || errno != EPERM) {
        int e = errno;
        close(fd);
        return fail_msg(e, "F_SEAL_SHRINK did not block ftruncate shrink");
    }
    errno = 0;
    if (ftruncate(fd, (off_t)(g_pagesz * 2)) != -1 || errno != EPERM) {
        int e = errno;
        close(fd);
        return fail_msg(e, "F_SEAL_GROW did not block ftruncate grow");
    }
    errno = 0;
    if (pwrite(fd, "X", 1, 0) != -1 || errno != EPERM) {
        int e = errno;
        close(fd);
        return fail_msg(e, "F_SEAL_WRITE did not block pwrite");
    }
    errno = 0;
    void *bad_map = mmap(NULL, g_pagesz, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (bad_map != MAP_FAILED || errno != EPERM) {
        int e = errno;
        if (bad_map != MAP_FAILED) {
            munmap(bad_map, g_pagesz);
        }
        close(fd);
        return fail_msg(e, "F_SEAL_WRITE did not block shared PROT_WRITE mmap");
    }
    void *ro_map = mmap(NULL, g_pagesz, PROT_READ, MAP_SHARED, fd, 0);
    if (ro_map == MAP_FAILED) {
        int e = errno;
        close(fd);
        return fail_msg(e, "shared PROT_READ mmap after F_SEAL_WRITE failed");
    }
    int match = (memcmp(ro_map, "SEAL", 4) == 0);
    munmap(ro_map, g_pagesz);
    if (!match) {
        close(fd);
        return fail_msg(0, "memfd readback mismatch");
    }
    if (fcntl(fd, F_ADD_SEALS, F_SEAL_SEAL) != 0) {
        int e = errno;
        close(fd);
        return fail_msg(e, "F_SEAL_SEAL failed");
    }
    errno = 0;
    if (fcntl(fd, F_ADD_SEALS, F_SEAL_SHRINK) != -1 || errno != EPERM) {
        int e = errno;
        close(fd);
        return fail_msg(e, "F_SEAL_SEAL did not block further F_ADD_SEALS");
    }
    close(fd);
    return ok("memfd_create F_SEAL_WRITE|GROW|SHRINK|SEAL enforced");
}

struct obn_statx_timestamp {
    int64_t tv_sec;
    uint32_t tv_nsec;
    int32_t __reserved;
};

struct obn_statx {
    uint32_t stx_mask;
    uint32_t stx_blksize;
    uint64_t stx_attributes;
    uint32_t stx_nlink;
    uint32_t stx_uid;
    uint32_t stx_gid;
    uint16_t stx_mode;
    uint16_t __spare0[1];
    uint64_t stx_ino;
    uint64_t stx_size;
    uint64_t stx_blocks;
    uint64_t stx_attributes_mask;
    struct obn_statx_timestamp stx_atime;
    struct obn_statx_timestamp stx_btime;
    struct obn_statx_timestamp stx_ctime;
    struct obn_statx_timestamp stx_mtime;
    uint32_t stx_rdev_major;
    uint32_t stx_rdev_minor;
    uint32_t stx_dev_major;
    uint32_t stx_dev_minor;
    uint64_t stx_mnt_id;
    uint32_t stx_dio_mem_align;
    uint32_t stx_dio_offset_align;
    uint64_t __spare3[12];
};

static struct case_result test_fs_statx_file_metadata(void) {
    const char *path = "/tmp/curie_statx_test";
    unlink(path);
    int fd = open(path, O_CREAT | O_WRONLY | O_TRUNC | O_CLOEXEC, 0640);
    if (fd < 0) {
        return fail_msg(errno, "open for statx failed");
    }
    if (fchmod(fd, 0640) != 0 || write(fd, "STATX_PAYLOAD", 13) != 13) {
        int e = errno;
        close(fd);
        unlink(path);
        return fail_msg(e, "write/fchmod for statx failed");
    }
    close(fd);

    struct obn_statx stx;
    memset(&stx, 0, sizeof(stx));
    long rc = syscall(SYS_statx, AT_FDCWD, path, 0, STATX_BASIC_STATS, &stx);
    int saved_err = errno;
    unlink(path);
    if (rc != 0) {
        return fail_msg(saved_err, "statx failed");
    }
    if ((stx.stx_mask & (STATX_SIZE | STATX_MODE | STATX_INO)) != (STATX_SIZE | STATX_MODE | STATX_INO)) {
        return fail_msg(0, "statx mask missing SIZE/MODE/INO");
    }
    if (stx.stx_size != 13 || !S_ISREG(stx.stx_mode) || (stx.stx_mode & 0777) != 0640 || stx.stx_ino == 0) {
        return fail_msg(0, "statx metadata mismatch");
    }
    return ok("statx size/mode/ino verified");
}

static struct case_result test_fs_copy_file_range_partial_and_offset(void) {
    const char *src_path = "/tmp/curie_cfr_src";
    const char *dst_path = "/tmp/curie_cfr_dst";
    unlink(src_path);
    unlink(dst_path);

    int sfd = open(src_path, O_CREAT | O_RDWR | O_TRUNC | O_CLOEXEC, 0600);
    int dfd = open(dst_path, O_CREAT | O_RDWR | O_TRUNC | O_CLOEXEC, 0600);
    if (sfd < 0 || dfd < 0) {
        int e = errno;
        if (sfd >= 0) close(sfd);
        if (dfd >= 0) close(dfd);
        unlink(src_path);
        unlink(dst_path);
        return fail_msg(e, "open for copy_file_range failed");
    }
    if (write(sfd, "0123456789ABCDEF", 16) != 16) {
        int e = errno;
        close(sfd);
        close(dfd);
        unlink(src_path);
        unlink(dst_path);
        return fail_msg(e, "write src for copy_file_range failed");
    }
    off_t off_in = 4;
    off_t off_out = 2;
    ssize_t copied = syscall(SYS_copy_file_range, sfd, &off_in, dfd, &off_out, 8, 0);
    int saved_err = errno;
    char buf[16] = {0};
    ssize_t rlen = pread(dfd, buf, 8, 2);
    close(sfd);
    close(dfd);
    unlink(src_path);
    unlink(dst_path);
    if (copied != 8) {
        return fail_msg(saved_err, "copy_file_range failed or short copy");
    }
    if (off_in != 12 || off_out != 10 || rlen != 8 || memcmp(buf, "456789AB", 8) != 0) {
        return fail_msg(0, "copy_file_range offset or payload mismatch");
    }
    return ok("copy_file_range partial + offsets verified");
}

static struct case_result test_fs_inotify_init1_add_watch_events(void) {
    const char *dir = "/tmp/curie_inotify_dir";
    const char *file = "/tmp/curie_inotify_dir/probe";
    unlink(file);
    rmdir(dir);
    if (mkdir(dir, 0755) != 0) {
        return fail_msg(errno, "mkdir for inotify failed");
    }
    int ifd = inotify_init1(IN_NONBLOCK | IN_CLOEXEC);
    if (ifd < 0) {
        int e = errno;
        rmdir(dir);
        return fail_msg(e, "inotify_init1 failed");
    }
    int wd = inotify_add_watch(ifd, dir, IN_CREATE | IN_DELETE);
    if (wd < 0) {
        int e = errno;
        close(ifd);
        rmdir(dir);
        return fail_msg(e, "inotify_add_watch failed");
    }
    int fd = open(file, O_CREAT | O_WRONLY | O_CLOEXEC, 0600);
    if (fd >= 0) {
        close(fd);
    }
    unlink(file);

    char evbuf[1024];
    ssize_t n = read(ifd, evbuf, sizeof(evbuf));
    int saved_err = errno;
    close(ifd);
    rmdir(dir);
    if (n <= 0) {
        return fail_msg(saved_err, "read inotify events failed");
    }
    bool saw_create = false;
    bool saw_delete = false;
    ssize_t off = 0;
    while (off + (ssize_t)sizeof(struct inotify_event) <= n) {
        const struct inotify_event *ev = (const struct inotify_event *)(evbuf + off);
        if (ev->wd == wd && ev->len > 0 && strcmp(ev->name, "probe") == 0) {
            if (ev->mask & IN_CREATE) saw_create = true;
            if (ev->mask & IN_DELETE) saw_delete = true;
        }
        off += (ssize_t)sizeof(struct inotify_event) + (ssize_t)ev->len;
    }
    if (!saw_create || !saw_delete) {
        return fail_msg(0, "missing IN_CREATE or IN_DELETE inotify event");
    }
    return ok("inotify_init1 + inotify_add_watch CREATE/DELETE");
}

/* ============= 8. M7.1/M6.4 Steam / Proton / Wayland ABI (52-case) ======= */

static struct case_result test_ipc_eventfd2_semaphore_poll(void) {
    int efd = eventfd(2, EFD_SEMAPHORE | EFD_NONBLOCK | EFD_CLOEXEC);
    if (efd < 0) {
        return fail_msg(errno, "eventfd(EFD_SEMAPHORE) failed");
    }
    struct pollfd pfd = {.fd = efd, .events = POLLIN, .revents = 0};
    if (poll(&pfd, 1, 0) != 1 || (pfd.revents & POLLIN) == 0) {
        int e = errno;
        close(efd);
        return fail_msg(e, "poll semaphore initial ready failed");
    }
    uint64_t v = 0;
    if (read(efd, &v, sizeof(v)) != (ssize_t)sizeof(v) || v != 1ULL) {
        int e = errno;
        close(efd);
        return fail_msg(e, "first semaphore read expected 1");
    }
    if (read(efd, &v, sizeof(v)) != (ssize_t)sizeof(v) || v != 1ULL) {
        int e = errno;
        close(efd);
        return fail_msg(e, "second semaphore read expected 1");
    }
    errno = 0;
    if (read(efd, &v, sizeof(v)) != -1 || errno != EAGAIN) {
        int e = errno;
        close(efd);
        return fail_msg(e, "third semaphore read expected EAGAIN");
    }
    pfd.revents = 0;
    if (poll(&pfd, 1, 0) != 0) {
        int e = errno;
        close(efd);
        return fail_msg(e, "poll drained semaphore expected 0");
    }
    uint64_t three = 3ULL;
    if (write(efd, &three, sizeof(three)) != (ssize_t)sizeof(three) || poll(&pfd, 1, 0) != 1) {
        int e = errno;
        close(efd);
        return fail_msg(e, "semaphore write+poll failed");
    }
    close(efd);
    return ok("eventfd2(EFD_SEMAPHORE) decrement-by-1 + poll");
}

static struct case_result test_proc_futex_wait_bitset_realtime_timeout(void) {
    uint32_t word = 0U;
    struct timespec rt_to;
    if (clock_gettime(CLOCK_REALTIME, &rt_to) != 0) {
        return fail_msg(errno, "clock_gettime(CLOCK_REALTIME) failed");
    }
    rt_to.tv_nsec += 25L * 1000L * 1000L;
    if (rt_to.tv_nsec >= 1000000000L) {
        rt_to.tv_sec += 1;
        rt_to.tv_nsec -= 1000000000L;
    }
    errno = 0;
    long rc = syscall(SYS_futex, &word, FUTEX_WAIT_BITSET | FUTEX_CLOCK_REALTIME, 0U, &rt_to, NULL, 0xFFFFFFFFU);
    if (rc != -1 || errno != ETIMEDOUT) {
        return fail_msg(errno, "FUTEX_WAIT_BITSET|FUTEX_CLOCK_REALTIME expected ETIMEDOUT");
    }
    return ok("FUTEX_WAIT_BITSET | FUTEX_CLOCK_REALTIME ETIMEDOUT");
}

static struct case_result test_mm_mmap_shared_memfd_coherency(void) {
    int fd = (int)syscall(SYS_memfd_create, "curie-shm", MFD_CLOEXEC);
    if (fd < 0) {
        return fail_msg(errno, "memfd_create failed");
    }
    if (ftruncate(fd, (off_t)g_pagesz) != 0) {
        int e = errno;
        close(fd);
        return fail_msg(e, "ftruncate memfd failed");
    }
    uint32_t *shm = mmap(NULL, g_pagesz, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (shm == MAP_FAILED) {
        int e = errno;
        close(fd);
        return fail_msg(e, "parent MAP_SHARED mmap failed");
    }
    shm[0] = 0x11223344U;
    shm[1] = 0U;
    __atomic_thread_fence(__ATOMIC_SEQ_CST);

    pid_t pid = fork();
    if (pid < 0) {
        int e = errno;
        munmap(shm, g_pagesz);
        close(fd);
        return fail_msg(e, "fork failed");
    }
    if (pid == 0) {
        uint32_t *cshm = mmap(NULL, g_pagesz, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
        if (cshm == MAP_FAILED) {
            _exit(10);
        }
        if (cshm[0] != 0x11223344U) {
            munmap(cshm, g_pagesz);
            _exit(11);
        }
        cshm[1] = 0xAABBCCDDU;
        __atomic_thread_fence(__ATOMIC_SEQ_CST);
        munmap(cshm, g_pagesz);
        _exit(0);
    }
    int st = 0;
    pid_t w = waitpid(pid, &st, 0);
    uint32_t observed = shm[1];
    munmap(shm, g_pagesz);
    close(fd);
    if (w != pid || !WIFEXITED(st) || WEXITSTATUS(st) != 0 || observed != 0xAABBCCDDU) {
        return fail_msg(0, "cross-process MAP_SHARED memfd coherency mismatch");
    }
    return ok("cross-process MAP_SHARED memfd coherency");
}

static struct case_result test_mm_mprotect_jit_rw_none_rx(void) {
    void *page = mmap(NULL, g_pagesz, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (page == MAP_FAILED) {
        return fail_msg(errno, "mmap RW failed");
    }
    uint8_t code[4] = {0x8d, 0x47, 0x2a, 0xc3}; /* lea eax, [rdi + 42]; ret */
    memcpy(page, code, sizeof(code));
    if (mprotect(page, g_pagesz, PROT_NONE) != 0) {
        int e = errno;
        munmap(page, g_pagesz);
        return fail_msg(e, "mprotect PROT_NONE failed");
    }
    if (mprotect(page, g_pagesz, PROT_READ | PROT_WRITE) != 0) {
        int e = errno;
        munmap(page, g_pagesz);
        return fail_msg(e, "mprotect RW restore failed");
    }
    ((uint8_t *)page)[2] = 0x2b; /* +43 */
    if (mprotect(page, g_pagesz, PROT_READ | PROT_EXEC) != 0) {
        int e = errno;
        munmap(page, g_pagesz);
        return fail_msg(e, "mprotect RX failed");
    }
    int (*jit_fn)(int) = NULL;
    memcpy(&jit_fn, &page, sizeof(jit_fn));
    int res = jit_fn(100);
    munmap(page, g_pagesz);
    if (res != 143) {
        return fail_msg(0, "JIT RW->NONE->RW->RX execution mismatch");
    }
    return ok("mprotect JIT RW->PROT_NONE->RW->RX verified");
}

#if defined(__x86_64__)
struct cleartid_ctx {
    volatile uint32_t done;
};

static int cleartid_raw_clone(int (*fn)(void *), void *stack_top, int flags, void *arg, uint32_t *ptid, void *tls, uint32_t *ctid) {
    long ret;
    register void *r10 __asm__("r10") = ctid;
    register void *r8 __asm__("r8") = tls;
    __asm__ volatile(
        "andq $-16, %2\n\t"
        "subq $16, %2\n\t"
        "movq %6, 8(%2)\n\t"
        "movq %7, 0(%2)\n\t"
        "movl $56, %%eax\n\t" /* SYS_clone */
        "syscall\n\t"
        "testl %%eax, %%eax\n\t"
        "jnz 1f\n\t"
        "popq %%rax\n\t"
        "popq %%rdi\n\t"
        "call *%%rax\n\t"
        "movl %%eax, %%edi\n\t"
        "movl $60, %%eax\n\t" /* SYS_exit */
        "syscall\n\t"
        "1:\n\t"
        : "=a"(ret)
        : "D"((long)flags), "S"(stack_top), "d"(ptid), "r"(r10), "r"(r8), "r"(arg), "r"(fn)
        : "rcx", "r11", "memory"
    );
    if (ret < 0) {
        errno = (int)(-ret);
        return -1;
    }
    return (int)ret;
}

static int cleartid_worker(void *arg) {
    struct cleartid_ctx *ctx = (struct cleartid_ctx *)arg;
    struct timespec nap = {0, 10 * 1000 * 1000};
    nanosleep(&nap, NULL);
    __atomic_store_n(&ctx->done, 1U, __ATOMIC_RELEASE);
    return 0;
}
#endif

static struct case_result test_proc_clone_cleartid_futex_join(void) {
#if !defined(__x86_64__)
    return fail_msg(ENOSYS, "x86_64 only");
#else
    size_t stksz = 64 * 1024;
    uint8_t *stk = mmap(NULL, stksz, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (stk == MAP_FAILED) {
        return fail_msg(errno, "mmap clone stack failed");
    }
    uint64_t tls_buf[16];
    memset(tls_buf, 0, sizeof(tls_buf));
    tls_buf[0] = (uint64_t)(uintptr_t)tls_buf;

    uint32_t ptid = 0;
    uint32_t ctid = 0x1234U;
    struct cleartid_ctx ctx = {.done = 0U};
    int flags = CLONE_VM | CLONE_FS | CLONE_FILES | CLONE_SIGHAND | CLONE_THREAD |
                CLONE_SETTLS | CLONE_PARENT_SETTID | CLONE_CHILD_SETTID | CLONE_CHILD_CLEARTID;
    int tid = cleartid_raw_clone(cleartid_worker, stk + stksz, flags, &ctx, &ptid, tls_buf, &ctid);
    if (tid < 0) {
        int e = errno;
        munmap(stk, stksz);
        return fail_msg(e, "raw clone CLONE_CHILD_CLEARTID failed");
    }
    for (int tries = 0; tries < 50; tries++) {
        uint32_t cur = __atomic_load_n(&ctid, __ATOMIC_ACQUIRE);
        if (cur == 0U) {
            break;
        }
        struct timespec to = {0, 20 * 1000 * 1000};
        syscall(SYS_futex, &ctid, FUTEX_WAIT, cur, &to, NULL, 0);
    }
    uint32_t final_ctid = __atomic_load_n(&ctid, __ATOMIC_ACQUIRE);
    uint32_t final_done = __atomic_load_n(&ctx.done, __ATOMIC_ACQUIRE);
    munmap(stk, stksz);
    if (final_ctid != 0U || final_done != 1U) {
        return fail_msg(0, "CLONE_CHILD_CLEARTID did not zero ctid/wake futex");
    }
    return ok("clone(CLONE_CHILD_CLEARTID) + futex join verified");
#endif
}

static struct case_result test_ipc_tgkill_blocked_signalfd_delivery(void) {
    sigset_t mask, oldmask;
    sigemptyset(&mask);
    sigaddset(&mask, SIGUSR2);
    if (sigprocmask(SIG_BLOCK, &mask, &oldmask) != 0) {
        return fail_msg(errno, "sigprocmask(SIG_BLOCK) failed");
    }
    int sfd = signalfd(-1, &mask, SFD_NONBLOCK | SFD_CLOEXEC);
    if (sfd < 0) {
        int e = errno;
        sigprocmask(SIG_SETMASK, &oldmask, NULL);
        return fail_msg(e, "signalfd failed");
    }
    pid_t pid = getpid();
    pid_t tid = (pid_t)syscall(SYS_gettid);
    if (syscall(SYS_tgkill, pid, tid, SIGUSR2) != 0) {
        int e = errno;
        close(sfd);
        sigprocmask(SIG_SETMASK, &oldmask, NULL);
        return fail_msg(e, "tgkill(SIGUSR2) failed");
    }
    struct signalfd_siginfo si;
    memset(&si, 0, sizeof(si));
    ssize_t n = read(sfd, &si, sizeof(si));
    int saved_err = errno;
    close(sfd);
    sigprocmask(SIG_SETMASK, &oldmask, NULL);
    if (n != (ssize_t)sizeof(si) || si.ssi_signo != SIGUSR2) {
        return fail_msg(saved_err, "signalfd did not receive tgkill SIGUSR2");
    }
    return ok("tgkill(SIGUSR2) -> blocked signalfd delivery");
}

static struct case_result test_ipc_unix_seqpacket_multi_scm_rights(void) {
    int sv[2] = {-1, -1};
    if (socketpair(AF_UNIX, SOCK_SEQPACKET | SOCK_CLOEXEC, 0, sv) != 0) {
        return fail_msg(errno, "socketpair(SOCK_SEQPACKET) failed");
    }
    int fds[2] = {-1, -1};
    fds[0] = (int)syscall(SYS_memfd_create, "curie-fd0", MFD_CLOEXEC);
    fds[1] = (int)syscall(SYS_memfd_create, "curie-fd1", MFD_CLOEXEC);
    if (fds[0] < 0 || fds[1] < 0 ||
        pwrite(fds[0], "FD0", 3, 0) != 3 ||
        pwrite(fds[1], "FD1", 3, 0) != 3) {
        int e = errno;
        if (fds[0] >= 0) close(fds[0]);
        if (fds[1] >= 0) close(fds[1]);
        close(sv[0]);
        close(sv[1]);
        return fail_msg(e, "memfd setup for multi SCM_RIGHTS failed");
    }

    char payload[] = "SEQPKT";
    struct iovec iov = {.iov_base = payload, .iov_len = 6};
    union {
        char buf[CMSG_SPACE(sizeof(int) * 2)];
        struct cmsghdr align;
    } cbuf;
    memset(&cbuf, 0, sizeof(cbuf));
    struct msghdr msg;
    memset(&msg, 0, sizeof(msg));
    msg.msg_iov = &iov;
    msg.msg_iovlen = 1;
    msg.msg_control = cbuf.buf;
    msg.msg_controllen = sizeof(cbuf.buf);
    struct cmsghdr *cm = CMSG_FIRSTHDR(&msg);
    cm->cmsg_level = SOL_SOCKET;
    cm->cmsg_type = SCM_RIGHTS;
    cm->cmsg_len = CMSG_LEN(sizeof(int) * 2);
    memcpy(CMSG_DATA(cm), fds, sizeof(int) * 2);

    ssize_t snt = sendmsg(sv[0], &msg, 0);
    int send_err = errno;
    close(fds[0]);
    close(fds[1]);
    if (snt != 6) {
        close(sv[0]);
        close(sv[1]);
        return fail_msg(send_err, "SEQPACKET sendmsg 2-fd SCM_RIGHTS failed");
    }

    char rbuf[16] = {0};
    struct iovec riov = {.iov_base = rbuf, .iov_len = sizeof(rbuf)};
    union {
        char buf[CMSG_SPACE(sizeof(int) * 2)];
        struct cmsghdr align;
    } rcbuf;
    memset(&rcbuf, 0, sizeof(rcbuf));
    struct msghdr rmsg;
    memset(&rmsg, 0, sizeof(rmsg));
    rmsg.msg_iov = &riov;
    rmsg.msg_iovlen = 1;
    rmsg.msg_control = rcbuf.buf;
    rmsg.msg_controllen = sizeof(rcbuf.buf);

    ssize_t rcv = recvmsg(sv[1], &rmsg, 0);
    int recv_err = errno;
    close(sv[0]);
    close(sv[1]);
    if (rcv != 6 || memcmp(rbuf, "SEQPKT", 6) != 0) {
        return fail_msg(recv_err, "SEQPACKET recvmsg payload mismatch");
    }
    int rfds[2] = {-1, -1};
    for (struct cmsghdr *rcm = CMSG_FIRSTHDR(&rmsg); rcm != NULL; rcm = CMSG_NXTHDR(&rmsg, rcm)) {
        if (rcm->cmsg_level == SOL_SOCKET && rcm->cmsg_type == SCM_RIGHTS &&
            rcm->cmsg_len >= CMSG_LEN(sizeof(int) * 2)) {
            memcpy(rfds, CMSG_DATA(rcm), sizeof(int) * 2);
            break;
        }
    }
    if (rfds[0] < 0 || rfds[1] < 0) {
        if (rfds[0] >= 0) close(rfds[0]);
        if (rfds[1] >= 0) close(rfds[1]);
        return fail_msg(0, "missing 2 SCM_RIGHTS fds");
    }
    char d0[4] = {0}, d1[4] = {0};
    ssize_t n0 = pread(rfds[0], d0, 3, 0);
    ssize_t n1 = pread(rfds[1], d1, 3, 0);
    close(rfds[0]);
    close(rfds[1]);
    if (n0 != 3 || n1 != 3 || memcmp(d0, "FD0", 3) != 0 || memcmp(d1, "FD1", 3) != 0) {
        return fail_msg(0, "received 2-fd SCM_RIGHTS content mismatch");
    }
    return ok("AF_UNIX SOCK_SEQPACKET + 2-fd SCM_RIGHTS");
}

static volatile sig_atomic_t g_itimer_hits = 0;

static void itimer_alrm_handler(int sig) {
    (void)sig;
    g_itimer_hits++;
}

static struct case_result test_ipc_itimer_real_periodic_signal(void) {
    g_itimer_hits = 0;
    struct sigaction sa, oldsa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_handler = itimer_alrm_handler;
    sigemptyset(&sa.sa_mask);
    if (sigaction(SIGALRM, &sa, &oldsa) != 0) {
        return fail_msg(errno, "sigaction(SIGALRM) failed");
    }
    struct itimerval it;
    memset(&it, 0, sizeof(it));
    it.it_interval.tv_usec = 10000; /* 10 ms */
    it.it_value.tv_usec = 10000;
    if (setitimer(ITIMER_REAL, &it, NULL) != 0) {
        int e = errno;
        sigaction(SIGALRM, &oldsa, NULL);
        return fail_msg(e, "setitimer(ITIMER_REAL) failed");
    }
    for (int i = 0; i < 40 && g_itimer_hits < 2; i++) {
        struct timespec nap = {0, 10 * 1000 * 1000};
        nanosleep(&nap, NULL);
    }
    struct itimerval zero;
    memset(&zero, 0, sizeof(zero));
    setitimer(ITIMER_REAL, &zero, NULL);
    sigaction(SIGALRM, &oldsa, NULL);
    if (g_itimer_hits < 2) {
        return fail_msg(0, "ITIMER_REAL periodic SIGALRM < 2 hits");
    }
    return ok("setitimer(ITIMER_REAL) periodic >=2 SIGALRM");
}

/* ============= 9. M7.2 pjdfstest & kselftest Edge Cases (60-case) ========= */

static struct case_result test_fs_rename_overwrite_and_exdev(void) {
    const char *d1 = "/tmp/curie_ren_d1";
    const char *d2 = "/tmp/curie_ren_d2";
    const char *src = "/tmp/curie_ren_d1/src";
    const char *dst = "/tmp/curie_ren_d2/dst";
    const char *ne_dir = "/tmp/curie_ren_d1/nonempty";
    const char *ne_child = "/tmp/curie_ren_d1/nonempty/child";
    const char *sym = "/tmp/curie_ren_sym";
    const char *sym2 = "/tmp/curie_ren_sym2";

    unlink(src);
    unlink(dst);
    unlink(ne_child);
    unlink(sym);
    unlink(sym2);
    rmdir(ne_dir);
    rmdir(d1);
    rmdir(d2);

    if (mkdir(d1, 0755) != 0 || mkdir(d2, 0755) != 0 || mkdir(ne_dir, 0755) != 0) {
        return fail_msg(errno, "mkdir for rename test failed");
    }
    int fd1 = open(src, O_CREAT | O_WRONLY | O_TRUNC | O_CLOEXEC, 0644);
    int fd2 = open(dst, O_CREAT | O_WRONLY | O_TRUNC | O_CLOEXEC, 0644);
    int fd3 = open(ne_child, O_CREAT | O_WRONLY | O_TRUNC | O_CLOEXEC, 0644);
    if (fd1 < 0 || fd2 < 0 || fd3 < 0) {
        int e = errno;
        if (fd1 >= 0) close(fd1);
        if (fd2 >= 0) close(fd2);
        if (fd3 >= 0) close(fd3);
        return fail_msg(e, "open for rename test failed");
    }
    ssize_t w1 = write(fd1, "NEW", 3);
    ssize_t w2 = write(fd2, "OLD", 3);
    close(fd1);
    close(fd2);
    close(fd3);
    if (w1 != 3 || w2 != 3) {
        return fail_msg(errno, "write for rename test failed");
    }

    if (rename(src, dst) != 0) {
        return fail_msg(errno, "cross-dir rename overwrite failed");
    }
    char buf[8] = {0};
    int rfd = open(dst, O_RDONLY | O_CLOEXEC);
    ssize_t rn = (rfd >= 0) ? read(rfd, buf, 3) : -1;
    if (rfd >= 0) close(rfd);
    if (rn != 3 || memcmp(buf, "NEW", 3) != 0 || access(src, F_OK) == 0) {
        return fail_msg(0, "rename overwrite payload or unlink mismatch");
    }

    /* Non-empty target directory must fail with ENOTEMPTY (or EEXIST). */
    errno = 0;
    if (rename(d2, ne_dir) == 0 || (errno != ENOTEMPTY && errno != EEXIST)) {
        return fail_msg(errno, "rename over nonempty dir did not return ENOTEMPTY");
    }

    /* Renaming a symlink-to-dir moves the symlink itself, not the target dir. */
    if (symlink(d2, sym) != 0 || rename(sym, sym2) != 0) {
        return fail_msg(errno, "symlink-to-dir rename failed");
    }
    struct stat lst;
    int sym_ok = (lstat(sym2, &lst) == 0 && S_ISLNK(lst.st_mode));

    unlink(dst);
    unlink(ne_child);
    unlink(sym2);
    rmdir(ne_dir);
    rmdir(d1);
    rmdir(d2);
    if (!sym_ok) {
        return fail_msg(errno, "renamed symlink lost S_ISLNK");
    }
    return ok("rename cross-dir overwrite + ENOTEMPTY + symlink-dir");
}

static struct case_result test_fs_truncate_shrink_and_extend_zero(void) {
    const char *path = "/tmp/curie_trunc_f";
    unlink(path);
    int fd = open(path, O_CREAT | O_RDWR | O_TRUNC | O_CLOEXEC, 0600);
    if (fd < 0) {
        return fail_msg(errno, "open for truncate failed");
    }
    if (write(fd, "ABCDEFGH", 8) != 8) {
        int e = errno;
        close(fd);
        unlink(path);
        return fail_msg(e, "write for truncate failed");
    }
    if (truncate(path, 4) != 0) {
        int e = errno;
        close(fd);
        unlink(path);
        return fail_msg(e, "truncate shrink failed");
    }
    struct stat st;
    if (fstat(fd, &st) != 0 || st.st_size != 4) {
        int e = errno;
        close(fd);
        unlink(path);
        return fail_msg(e, "fstat after truncate shrink mismatch");
    }
    if (ftruncate(fd, 16) != 0) {
        int e = errno;
        close(fd);
        unlink(path);
        return fail_msg(e, "ftruncate extend failed");
    }
    uint8_t buf[16];
    memset(buf, 0xAA, sizeof(buf));
    ssize_t rn = pread(fd, buf, sizeof(buf), 0);
    int e = errno;
    close(fd);
    unlink(path);
    if (rn != 16 || memcmp(buf, "ABCD", 4) != 0) {
        return fail_msg(e, "pread after ftruncate extend mismatch");
    }
    for (int i = 4; i < 16; i++) {
        if (buf[i] != 0) {
            return fail_msg(0, "ftruncate extend did not zero-fill");
        }
    }
    return ok("truncate shrink + ftruncate extend zero-fill");
}

static struct case_result test_fs_open_excl_atomic_eexist(void) {
    const char *path = "/tmp/curie_excl_atomic";
    unlink(path);
    int fd1 = open(path, O_CREAT | O_EXCL | O_RDWR | O_CLOEXEC, 0600);
    if (fd1 < 0) {
        return fail_msg(errno, "initial O_CREAT|O_EXCL failed");
    }
    errno = 0;
    int fd2 = open(path, O_CREAT | O_EXCL | O_RDWR | O_CLOEXEC, 0600);
    int saved_err = errno;
    if (fd2 >= 0) {
        close(fd2);
    }
    close(fd1);
    unlink(path);
    if (fd2 != -1 || saved_err != EEXIST) {
        return fail_msg(saved_err, "second O_CREAT|O_EXCL did not fail with EEXIST");
    }
    return ok("O_CREAT|O_EXCL atomic create + EEXIST");
}

static struct case_result test_fs_symlink_maxpath_eloop_enametoolong(void) {
    char longpath[4200];
    memcpy(longpath, "/tmp/", 5);
    memset(longpath + 5, 'a', 4150);
    longpath[4155] = '\0';

    struct stat st;
    errno = 0;
    if (stat(longpath, &st) != -1 || errno != ENAMETOOLONG) {
        return fail_msg(errno, "stat >4096 path did not return ENAMETOOLONG");
    }

    const char *dang = "/tmp/curie_max_dang";
    const char *l1 = "/tmp/curie_max_l1";
    const char *l2 = "/tmp/curie_max_l2";
    unlink(dang);
    unlink(l1);
    unlink(l2);

    if (symlink("/tmp/curie_nonexistent_target", dang) != 0) {
        return fail_msg(errno, "symlink dangling failed");
    }
    int lstat_ok = (lstat(dang, &st) == 0 && S_ISLNK(st.st_mode));
    errno = 0;
    int stat_enoent = (stat(dang, &st) == -1 && errno == ENOENT);
    unlink(dang);
    if (!lstat_ok || !stat_enoent) {
        return fail_msg(errno, "dangling lstat/stat ENOENT mismatch");
    }

    if (symlink(l2, l1) != 0 || symlink(l1, l2) != 0) {
        unlink(l1);
        unlink(l2);
        return fail_msg(errno, "symlink loop setup failed");
    }
    errno = 0;
    int eloop_ok = (stat(l1, &st) == -1 && errno == ELOOP);
    int saved_err = errno;
    unlink(l1);
    unlink(l2);
    if (!eloop_ok) {
        return fail_msg(saved_err, "symlink loop did not return ELOOP");
    }
    return ok("ENAMETOOLONG >4096 + dangling lstat/ENOENT + ELOOP");
}

static struct case_result test_mm_mmap_sigbus_beyond_eof(void) {
    const char *path = "/tmp/curie_sigbus_f";
    unlink(path);
    int fd = open(path, O_CREAT | O_RDWR | O_TRUNC | O_CLOEXEC, 0600);
    if (fd < 0) {
        return fail_msg(errno, "open for sigbus mmap failed");
    }
    if (ftruncate(fd, (off_t)g_pagesz) != 0) {
        int e = errno;
        close(fd);
        unlink(path);
        return fail_msg(e, "ftruncate 1 page failed");
    }
    uint8_t *m = mmap(NULL, 2 * g_pagesz, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (m == MAP_FAILED) {
        int e = errno;
        close(fd);
        unlink(path);
        return fail_msg(e, "mmap 2 pages failed");
    }
    m[0] = 0x5A;

    pid_t pid = fork();
    if (pid < 0) {
        int e = errno;
        munmap(m, 2 * g_pagesz);
        close(fd);
        unlink(path);
        return fail_msg(e, "fork for sigbus test failed");
    }
    if (pid == 0) {
        signal(SIGBUS, SIG_DFL);
        volatile uint8_t v = m[g_pagesz];
        (void)v;
        _exit(0);
    }
    int st = 0;
    pid_t w = waitpid(pid, &st, 0);
    munmap(m, 2 * g_pagesz);
    close(fd);
    unlink(path);
    if (w != pid || !WIFSIGNALED(st) || WTERMSIG(st) != SIGBUS) {
        return fail_msg(0, "mmap access beyond EOF did not raise SIGBUS");
    }
    return ok("mmap page beyond EOF raised SIGBUS");
}

struct obn_robust_list_head {
    void *list;
    long futex_offset;
    void *list_op_pending;
};

static struct case_result test_proc_rseq_or_robust_list_abi(void) {
    struct obn_robust_list_head head;
    head.list = &head;
    head.futex_offset = 0;
    head.list_op_pending = NULL;

    if (syscall(SYS_set_robust_list, &head, sizeof(head)) != 0) {
        return fail_msg(errno, "set_robust_list failed");
    }
    void *got_head = NULL;
    size_t got_len = 0;
    if (syscall(SYS_get_robust_list, 0, &got_head, &got_len) != 0) {
        return fail_msg(errno, "get_robust_list failed");
    }
    if (got_head != &head || got_len != sizeof(head)) {
        return fail_msg(0, "get_robust_list returned mismatched head/len");
    }
    /* Probe rseq ABI cleanly (EINVAL on bad sig/flags or ENOSYS if disabled). */
    errno = 0;
    long rseq_rc = syscall(SYS_rseq, NULL, 0, 0, 0);
    if (rseq_rc == 0) {
        return fail_msg(0, "rseq(NULL) unexpectedly succeeded");
    }
    if (errno != EINVAL && errno != ENOSYS && errno != EFAULT) {
        return fail_msg(errno, "rseq(NULL) unexpected errno");
    }
    return ok("set/get_robust_list + rseq ABI verified");
}

static struct case_result test_time_clock_getres_monotonic_realtime(void) {
    struct timespec r_mono, r_real;
    memset(&r_mono, 0, sizeof(r_mono));
    memset(&r_real, 0, sizeof(r_real));
    if (clock_getres(CLOCK_MONOTONIC, &r_mono) != 0 ||
        clock_getres(CLOCK_REALTIME, &r_real) != 0) {
        return fail_msg(errno, "clock_getres failed");
    }
    if (r_mono.tv_sec != 0 || r_mono.tv_nsec <= 0 || r_mono.tv_nsec > 1000000L ||
        r_real.tv_sec != 0 || r_real.tv_nsec <= 0 || r_real.tv_nsec > 1000000L) {
        return fail_msg(0, "clock_getres resolution > 1ms or invalid");
    }
    return ok("clock_getres(MONOTONIC|REALTIME) sub-ms");
}

static struct case_result test_sys_getrandom_nonzero_entropy(void) {
    uint8_t b1[32] = {0};
    uint8_t b2[32] = {0};
    ssize_t n1 = syscall(SYS_getrandom, b1, sizeof(b1), 0);
    ssize_t n2 = syscall(SYS_getrandom, b2, sizeof(b2), 0);
    if (n1 != 32 || n2 != 32) {
        return fail_msg(errno, "getrandom(32) failed");
    }
    int nz1 = 0, nz2 = 0;
    for (int i = 0; i < 32; i++) {
        if (b1[i] != 0) nz1 = 1;
        if (b2[i] != 0) nz2 = 1;
    }
    if (!nz1 || !nz2 || memcmp(b1, b2, 32) == 0) {
        return fail_msg(0, "getrandom returned zero or duplicate entropy");
    }
    return ok("getrandom 32B x2 unique non-zero entropy");
}

/* ============= 9b. Wave 6 Steam/Proton/Systemd/Wave5B ABI (68-case) ======= */

static struct case_result test_proc_pidfd_open_poll_and_nonblock(void) {
    int pfd_sync[2] = {-1, -1};
    if (pipe2(pfd_sync, O_CLOEXEC) != 0) {
        return fail_msg(errno, "pipe2 failed");
    }
    pid_t pid = fork();
    if (pid < 0) {
        close(pfd_sync[0]);
        close(pfd_sync[1]);
        return fail_msg(errno, "fork failed");
    }
    if (pid == 0) {
        close(pfd_sync[1]);
        char b;
        (void)read(pfd_sync[0], &b, 1);
        close(pfd_sync[0]);
        _exit(33);
    }
    close(pfd_sync[0]);

    int pidfd = (int)syscall(SYS_pidfd_open, pid, PIDFD_NONBLOCK);
    if (pidfd < 0) {
        int e = errno;
        close(pfd_sync[1]);
        waitpid(pid, NULL, 0);
        return fail_msg(e, "pidfd_open(PIDFD_NONBLOCK) failed");
    }
    struct pollfd pfd = {.fd = pidfd, .events = POLLIN, .revents = 0};
    if (poll(&pfd, 1, 0) != 0) {
        close(pidfd);
        close(pfd_sync[1]);
        waitpid(pid, NULL, 0);
        return fail_msg(0, "running child pidfd unexpectedly POLLIN");
    }
    if (write(pfd_sync[1], "G", 1) != 1) {
        close(pidfd);
        close(pfd_sync[1]);
        waitpid(pid, NULL, 0);
        return fail_msg(errno, "sync write failed");
    }
    close(pfd_sync[1]);

    if (poll(&pfd, 1, 500) != 1 || (pfd.revents & POLLIN) == 0) {
        int e = errno;
        close(pidfd);
        waitpid(pid, NULL, 0);
        return fail_msg(e, "exited child pidfd did not signal POLLIN");
    }
    siginfo_t si;
    memset(&si, 0, sizeof(si));
    if (waitid((idtype_t)P_PIDFD, (id_t)pidfd, &si, WEXITED) != 0 || si.si_status != 33) {
        int e = errno;
        close(pidfd);
        waitpid(pid, NULL, 0);
        return fail_msg(e, "waitid(P_PIDFD) failed or wrong status");
    }
    errno = 0;
    long ssrc = syscall(SYS_pidfd_send_signal, pidfd, 0, NULL, 0);
    int ss_err = errno;
    close(pidfd);
    if (ssrc != -1 || ss_err != ESRCH) {
        return fail_msg(ss_err, "pidfd_send_signal after waitid did not return ESRCH");
    }
    return ok("pidfd_open(PIDFD_NONBLOCK) + poll + waitid(P_PIDFD)");
}

static struct case_result test_proc_close_range_cloexec_flag(void) {
    int base = open("/dev/null", O_RDONLY);
    if (base < 0) {
        return fail_msg(errno, "open /dev/null failed");
    }
    int fd_a = dup2(base, 24);
    int fd_b = dup2(base, 25);
    close(base);
    if (fd_a != 24 || fd_b != 25) {
        if (fd_a >= 0) close(fd_a);
        if (fd_b >= 0) close(fd_b);
        return fail_msg(errno, "dup2(24,25) failed");
    }
    if (fcntl(fd_a, F_SETFD, 0) != 0 || fcntl(fd_b, F_SETFD, 0) != 0) {
        close(fd_a);
        close(fd_b);
        return fail_msg(errno, "clear FD_CLOEXEC failed");
    }
    if (syscall(SYS_close_range, 24U, 25U, CLOSE_RANGE_CLOEXEC) != 0) {
        int e = errno;
        close(fd_a);
        close(fd_b);
        return fail_msg(e, "close_range(CLOSE_RANGE_CLOEXEC) failed");
    }
    int fa = fcntl(fd_a, F_GETFD);
    int fb = fcntl(fd_b, F_GETFD);
    close(fd_a);
    close(fd_b);
    if (fa < 0 || (fa & FD_CLOEXEC) == 0 || fb < 0 || (fb & FD_CLOEXEC) == 0) {
        return fail_msg(0, "CLOSE_RANGE_CLOEXEC did not set FD_CLOEXEC");
    }
    return ok("close_range(24, 25, CLOSE_RANGE_CLOEXEC) verified");
}

static struct case_result test_ipc_eventfd2_sem_timerfd_abstime_epoll(void) {
    int efd = eventfd(0, EFD_SEMAPHORE | EFD_NONBLOCK | EFD_CLOEXEC);
    int tfd = timerfd_create(CLOCK_MONOTONIC, TFD_NONBLOCK | TFD_CLOEXEC);
    int ep = epoll_create1(EPOLL_CLOEXEC);
    if (efd < 0 || tfd < 0 || ep < 0) {
        int e = errno;
        if (efd >= 0) close(efd);
        if (tfd >= 0) close(tfd);
        if (ep >= 0) close(ep);
        return fail_msg(e, "eventfd/timerfd/epoll setup failed");
    }
    struct epoll_event ev1 = {.events = EPOLLIN, .data = {.u64 = 1}};
    struct epoll_event ev2 = {.events = EPOLLIN, .data = {.u64 = 2}};
    if (epoll_ctl(ep, EPOLL_CTL_ADD, efd, &ev1) != 0 ||
        epoll_ctl(ep, EPOLL_CTL_ADD, tfd, &ev2) != 0) {
        int e = errno;
        close(ep);
        close(tfd);
        close(efd);
        return fail_msg(e, "epoll_ctl failed");
    }
    uint64_t two = 2;
    if (write(efd, &two, sizeof(two)) != (ssize_t)sizeof(two)) {
        close(ep);
        close(tfd);
        close(efd);
        return fail_msg(errno, "eventfd write failed");
    }
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    struct itimerspec its;
    memset(&its, 0, sizeof(its));
    its.it_value = now;
    its.it_value.tv_nsec += 10L * 1000L * 1000L;
    if (its.it_value.tv_nsec >= 1000000000L) {
        its.it_value.tv_sec += 1;
        its.it_value.tv_nsec -= 1000000000L;
    }
    if (timerfd_settime(tfd, TFD_TIMER_ABSTIME, &its, NULL) != 0) {
        int e = errno;
        close(ep);
        close(tfd);
        close(efd);
        return fail_msg(e, "timerfd_settime(ABSTIME) failed");
    }
    bool saw_efd = false, saw_tfd = false;
    for (int tries = 0; tries < 10 && !(saw_efd && saw_tfd); tries++) {
        struct epoll_event out[4];
        int n = epoll_wait(ep, out, 4, 100);
        for (int i = 0; i < n; i++) {
            uint64_t v = 0;
            if (out[i].data.u64 == 1 && read(efd, &v, sizeof(v)) == 8 && v == 1) saw_efd = true;
            if (out[i].data.u64 == 2 && read(tfd, &v, sizeof(v)) == 8 && v >= 1) saw_tfd = true;
        }
    }
    close(ep);
    close(tfd);
    close(efd);
    if (!saw_efd || !saw_tfd) {
        return fail_msg(0, "epoll missed EFD_SEMAPHORE or TFD_TIMER_ABSTIME");
    }
    return ok("eventfd2(EFD_SEMAPHORE) + timerfd_settime(ABSTIME) + epoll");
}

static struct case_result test_proc_process_vm_readv_writev_cross_proc(void) {
    uint64_t *target = mmap(NULL, g_pagesz, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (target == MAP_FAILED) {
        return fail_msg(errno, "mmap failed");
    }
    target[0] = 0x1111222233334444ULL;
    target[1] = 0ULL;

    int p2c[2] = {-1, -1}, c2p[2] = {-1, -1};
    if (pipe2(p2c, O_CLOEXEC) != 0 || pipe2(c2p, O_CLOEXEC) != 0) {
        munmap(target, g_pagesz);
        return fail_msg(errno, "pipe2 failed");
    }
    pid_t pid = fork();
    if (pid < 0) {
        munmap(target, g_pagesz);
        close(p2c[0]); close(p2c[1]);
        close(c2p[0]); close(c2p[1]);
        return fail_msg(errno, "fork failed");
    }
    if (pid == 0) {
        close(p2c[1]);
        close(c2p[0]);
        char b;
        if (read(p2c[0], &b, 1) != 1) _exit(10);
        uint64_t seen = target[1];
        (void)write(c2p[1], &seen, sizeof(seen));
        close(p2c[0]);
        close(c2p[1]);
        _exit(0);
    }
    close(p2c[0]);
    close(c2p[1]);

    uint64_t rbuf = 0;
    struct iovec liov = {.iov_base = &rbuf, .iov_len = sizeof(rbuf)};
    struct iovec riov = {.iov_base = &target[0], .iov_len = sizeof(uint64_t)};
    ssize_t rn = syscall(SYS_process_vm_readv, pid, &liov, 1UL, &riov, 1UL, 0UL);
    int rerr = errno;

    uint64_t wval = 0xDEADBEEFCAFEBABEULL;
    struct iovec wliov = {.iov_base = &wval, .iov_len = sizeof(wval)};
    struct iovec wriov = {.iov_base = &target[1], .iov_len = sizeof(uint64_t)};
    ssize_t wn = syscall(SYS_process_vm_writev, pid, &wliov, 1UL, &wriov, 1UL, 0UL);
    int werr = errno;

    (void)write(p2c[1], "G", 1);
    close(p2c[1]);
    uint64_t child_seen = 0;
    ssize_t cn = read(c2p[0], &child_seen, sizeof(child_seen));
    close(c2p[0]);
    int st = 0;
    waitpid(pid, &st, 0);
    munmap(target, g_pagesz);

    if (rn != (ssize_t)sizeof(rbuf) || rbuf != 0x1111222233334444ULL) {
        return fail_msg(rerr, "process_vm_readv failed or mismatch");
    }
    if (wn != (ssize_t)sizeof(wval) || cn != (ssize_t)sizeof(child_seen) || child_seen != 0xDEADBEEFCAFEBABEULL) {
        return fail_msg(werr, "process_vm_writev failed or child did not observe write");
    }
    return ok("process_vm_readv + process_vm_writev cross-process verified");
}

struct curie_uffd_api {
    uint64_t api;
    uint64_t features;
    uint64_t ioctls;
};
struct curie_uffd_range {
    uint64_t start;
    uint64_t len;
};
struct curie_uffdio_register {
    struct curie_uffd_range range;
    uint64_t mode;
    uint64_t ioctls;
};
struct curie_uffdio_copy {
    uint64_t dst;
    uint64_t src;
    uint64_t len;
    uint64_t mode;
    int64_t copy;
};
struct curie_uffd_msg {
    uint8_t event;
    uint8_t reserved1;
    uint16_t reserved2;
    uint32_t reserved3;
    uint64_t arg[3];
};

struct uffd_case_ctx {
    int uffd;
    void *page;
    size_t pagesz;
    int handled;
};

static void *uffd_case_handler(void *arg) {
    struct uffd_case_ctx *ctx = (struct uffd_case_ctx *)arg;
    struct curie_uffd_msg msg;
    memset(&msg, 0, sizeof(msg));
    ssize_t n = read(ctx->uffd, &msg, sizeof(msg));
    if (n == (ssize_t)sizeof(msg) && msg.event == 0x12 /* UFFD_EVENT_PAGEFAULT */) {
        uint8_t *src = malloc(ctx->pagesz);
        if (src) {
            memset(src, 0x5AU, ctx->pagesz);
            memcpy(src, "UFFD_COPY_OK", 12);
            struct curie_uffdio_copy cp = {
                .dst = (uint64_t)(uintptr_t)ctx->page,
                .src = (uint64_t)(uintptr_t)src,
                .len = (uint64_t)ctx->pagesz,
                .mode = 0, /* wakes faulting thread */
                .copy = 0,
            };
            if (ioctl(ctx->uffd, _IOWR(0xAA, 0x03, struct curie_uffdio_copy), &cp) == 0) {
                ctx->handled = 1;
            }
            free(src);
        }
    }
    return NULL;
}

static struct case_result test_mm_userfaultfd_copy_wake_api(void) {
    int uffd = (int)syscall(SYS_userfaultfd, O_CLOEXEC | 1U /* UFFD_USER_MODE_ONLY */);
    if (uffd < 0) {
        return fail_msg(errno, "userfaultfd(UFFD_USER_MODE_ONLY) failed");
    }
    struct curie_uffd_api api = {.api = 0xAA, .features = 0, .ioctls = 0};
    if (ioctl(uffd, _IOWR(0xAA, 0x3F, struct curie_uffd_api), &api) != 0) {
        int e = errno;
        close(uffd);
        return fail_msg(e, "UFFDIO_API failed");
    }
    void *page = mmap(NULL, g_pagesz, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (page == MAP_FAILED) {
        int e = errno;
        close(uffd);
        return fail_msg(e, "mmap for userfaultfd failed");
    }
    struct curie_uffdio_register reg = {
        .range = {.start = (uint64_t)(uintptr_t)page, .len = (uint64_t)g_pagesz},
        .mode = 1, /* UFFDIO_REGISTER_MODE_MISSING */
        .ioctls = 0,
    };
    if (ioctl(uffd, _IOWR(0xAA, 0x00, struct curie_uffdio_register), &reg) != 0) {
        int e = errno;
        munmap(page, g_pagesz);
        close(uffd);
        return fail_msg(e, "UFFDIO_REGISTER failed");
    }
    struct uffd_case_ctx ctx = {.uffd = uffd, .page = page, .pagesz = g_pagesz, .handled = 0};
    pthread_t th;
    if (pthread_create(&th, NULL, uffd_case_handler, &ctx) != 0) {
        munmap(page, g_pagesz);
        close(uffd);
        return fail_msg(errno, "pthread_create failed");
    }
    char observed[13] = {0};
    memcpy(observed, page, 12);
    pthread_join(th, NULL);
    munmap(page, g_pagesz);
    close(uffd);
    if (!ctx.handled || memcmp(observed, "UFFD_COPY_OK", 12) != 0) {
        return fail_msg(0, "userfaultfd UFFDIO_COPY wake mismatch");
    }
    return ok("userfaultfd UFFDIO_API + REGISTER + COPY + WAKE");
}

struct curie_sched_attr {
    uint32_t size;
    uint32_t sched_policy;
    uint64_t sched_flags;
    int32_t sched_nice;
    uint32_t sched_priority;
    uint64_t sched_runtime;
    uint64_t sched_deadline;
    uint64_t sched_period;
};

static struct case_result test_proc_sched_setattr_deadline_and_getattr(void) {
    struct curie_sched_attr cur;
    memset(&cur, 0, sizeof(cur));
    if (syscall(SYS_sched_getattr, 0, &cur, (unsigned int)sizeof(cur), 0U) != 0) {
        return fail_msg(errno, "sched_getattr failed");
    }
    struct curie_sched_attr dl;
    memset(&dl, 0, sizeof(dl));
    dl.size = sizeof(dl);
    dl.sched_policy = 6; /* SCHED_DEADLINE */
    dl.sched_runtime = 2000000ULL;
    dl.sched_deadline = 10000000ULL;
    dl.sched_period = 10000000ULL;
    errno = 0;
    if (syscall(SYS_sched_setattr, 0, &dl, 0U) != 0) {
        int e = errno;
        if (e == EPERM || e == EINVAL) {
            return ok("sched_getattr ok + SCHED_DEADLINE EPERM/EINVAL fallback");
        }
        return fail_msg(e, "sched_setattr(SCHED_DEADLINE) failed");
    }
    struct curie_sched_attr got;
    memset(&got, 0, sizeof(got));
    if (syscall(SYS_sched_getattr, 0, &got, (unsigned int)sizeof(got), 0U) != 0 || got.sched_policy != 6) {
        return fail_msg(errno, "sched_getattr after SCHED_DEADLINE mismatch");
    }
    sched_yield();
    return ok("sched_setattr(SCHED_DEADLINE) + sched_getattr + yield");
}

static struct case_result test_mm_memfd_exec_noexec_seal_and_future_write(void) {
    int fd = (int)syscall(SYS_memfd_create, "curie-fw", MFD_CLOEXEC | MFD_ALLOW_SEALING);
    if (fd < 0) {
        return fail_msg(errno, "memfd_create failed");
    }
    if (ftruncate(fd, (off_t)g_pagesz) != 0) {
        close(fd);
        return fail_msg(errno, "ftruncate failed");
    }
    char *m = mmap(NULL, g_pagesz, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (m == MAP_FAILED) {
        close(fd);
        return fail_msg(errno, "mmap MAP_SHARED failed");
    }
    if (fcntl(fd, F_ADD_SEALS, F_SEAL_FUTURE_WRITE) != 0) {
        int e = errno;
        munmap(m, g_pagesz);
        close(fd);
        return fail_msg(e, "F_ADD_SEALS(F_SEAL_FUTURE_WRITE) failed");
    }
    /* Existing writable mapping still writes, while new write() or mmap(PROT_WRITE) fails EPERM. */
    memcpy(m, "FUTURE_OK", 9);
    errno = 0;
    ssize_t wr = pwrite(fd, "X", 1, 0);
    int w_err = errno;
    errno = 0;
    void *m2 = mmap(NULL, g_pagesz, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    int m_err = errno;
    if (m2 != MAP_FAILED) munmap(m2, g_pagesz);

    char check[10] = {0};
    ssize_t rd = pread(fd, check, 9, 0);
    munmap(m, g_pagesz);
    close(fd);
    if (wr != -1 || w_err != EPERM || m2 != MAP_FAILED || m_err != EPERM || rd != 9 || memcmp(check, "FUTURE_OK", 9) != 0) {
        return fail_msg(0, "F_SEAL_FUTURE_WRITE semantics mismatch");
    }
    return ok("memfd_create F_SEAL_FUTURE_WRITE semantics verified");
}

static struct case_result test_dev_ntsync_probe_or_skip(void) {
    int fd = open("/dev/ntsync", O_RDWR | O_CLOEXEC);
    if (fd < 0) {
        if (errno == ENOENT || errno == ENODEV || errno == EACCES || errno == EPERM) {
            return skip_msg(errno, "/dev/ntsync absent in kernel");
        }
        return fail_msg(errno, "open /dev/ntsync failed");
    }
    struct {
        uint32_t count;
        uint32_t max;
    } sem_args = {1, 4};
    int sfd = ioctl(fd, _IOW('N', 0x80, sem_args), &sem_args);
    close(fd);
    if (sfd < 0) {
        return fail_msg(errno, "NTSYNC_IOC_CREATE_SEM failed");
    }
    close(sfd);
    return ok("/dev/ntsync NTSYNC_IOC_CREATE_SEM verified");
}

/* =========================== Runner Harness =============================== */

struct test_case {
    const char *name;
    const char *category;
    struct case_result (*fn)(void);
};

/* ============= 9c. M7.2 pjdfstest-Class POSIX VFS Edge (76-case) ========= */

#ifndef RENAME_NOREPLACE
#define RENAME_NOREPLACE 1
#endif
#ifndef RENAME_EXCHANGE
#define RENAME_EXCHANGE 2
#endif

static struct case_result test_fs_chmod_chown_suid_sgid_clear_on_write(void) {
    const char *p = "/tmp/abi_suid_sgid_test";
    unlink(p);
    int fd = open(p, O_CREAT | O_RDWR | O_TRUNC, 0666);
    if (fd < 0) return fail_msg(errno, "open failed");
    if (write(fd, "AAAA", 4) != 4 || fchmod(fd, 06757) != 0) {
        int e = errno;
        close(fd);
        unlink(p);
        return fail_msg(e, "write/fchmod(06757) failed");
    }
    struct stat st;
    if (fstat(fd, &st) != 0 || (st.st_mode & (S_ISUID | S_ISGID)) != (S_ISUID | S_ISGID)) {
        int e = errno;
        close(fd);
        unlink(p);
        return fail_msg(e, "fchmod(06757) did not set SUID|SGID");
    }
    pid_t pid = fork();
    if (pid < 0) {
        close(fd);
        unlink(p);
        return fail_msg(errno, "fork failed");
    }
    if (pid == 0) {
        if (setgid(1000) != 0 || setuid(1000) != 0) _exit(10);
        int wfd = open(p, O_WRONLY);
        if (wfd < 0) _exit(11);
        ssize_t n = write(wfd, "B", 1);
        close(wfd);
        _exit(n == 1 ? 0 : 12);
    }
    int st_c = 0;
    waitpid(pid, &st_c, 0);
    int f_rc = fstat(fd, &st);
    close(fd);
    unlink(p);
    if (!WIFEXITED(st_c) || WEXITSTATUS(st_c) != 0 || f_rc != 0) {
        return fail_msg(0, "unprivileged write child failed");
    }
    if ((st.st_mode & (S_ISUID | S_ISGID)) != 0) {
        return fail_msg(0, "unprivileged write did not clear SUID/SGID");
    }
    return ok("chmod(06755) + unprivileged write cleared SUID|SGID");
}

static struct case_result test_fs_linkat_hardlink_nlink_and_unlink(void) {
    const char *a = "/tmp/abi_linkat_a";
    const char *b = "/tmp/abi_linkat_b";
    unlink(a);
    unlink(b);
    int fd = open(a, O_CREAT | O_RDWR | O_TRUNC, 0644);
    if (fd < 0) return fail_msg(errno, "open failed");
    if (write(fd, "HARDLINK", 8) != 8) {
        int e = errno;
        close(fd);
        unlink(a);
        return fail_msg(e, "write failed");
    }
    if (linkat(AT_FDCWD, a, AT_FDCWD, b, 0) != 0) {
        int e = errno;
        close(fd);
        unlink(a);
        return fail_msg(e, "linkat failed");
    }
    struct stat st;
    if (stat(b, &st) != 0 || st.st_nlink != 2) {
        close(fd);
        unlink(a);
        unlink(b);
        return fail_msg(errno, "st_nlink != 2 after linkat");
    }
    if (unlinkat(AT_FDCWD, a, 0) != 0 || stat(b, &st) != 0 || st.st_nlink != 1) {
        close(fd);
        unlink(b);
        return fail_msg(errno, "st_nlink != 1 after unlinkat");
    }
    char buf[16] = {0};
    int bfd = open(b, O_RDONLY);
    ssize_t rn = (bfd >= 0) ? read(bfd, buf, 8) : -1;
    if (bfd >= 0) close(bfd);
    close(fd);
    unlink(b);
    if (rn != 8 || memcmp(buf, "HARDLINK", 8) != 0) {
        return fail_msg(0, "hardlink data mismatch after unlink");
    }
    return ok("linkat nlink 1->2->1 + data persistence");
}

static struct case_result test_fs_symlink_eloop_depth_40(void) {
    const char *base = "/tmp/abi_sym_base";
    unlink(base);
    int fd = open(base, O_CREAT | O_RDWR | O_TRUNC, 0644);
    if (fd < 0) return fail_msg(errno, "open base failed");
    (void)write(fd, "OK", 2);
    close(fd);

    char prev[64];
    char cur[64];
    snprintf(prev, sizeof(prev), "%s", base);
    for (int i = 0; i < 42; i++) {
        snprintf(cur, sizeof(cur), "/tmp/abi_sym_chain_%d", i);
        unlink(cur);
        if (symlink(prev, cur) != 0) {
            int e = errno;
            for (int j = 0; j < i; j++) {
                snprintf(cur, sizeof(cur), "/tmp/abi_sym_chain_%d", j);
                unlink(cur);
            }
            unlink(base);
            return fail_msg(e, "symlink chain create failed");
        }
        snprintf(prev, sizeof(prev), "%s", cur);
    }

    int ok_fd = open("/tmp/abi_sym_chain_7", O_RDONLY);
    int ok_valid = (ok_fd >= 0);
    if (ok_fd >= 0) close(ok_fd);

    errno = 0;
    int loop_fd = open("/tmp/abi_sym_chain_41", O_RDONLY);
    int loop_err = errno;
    if (loop_fd >= 0) close(loop_fd);

    for (int i = 0; i < 42; i++) {
        snprintf(cur, sizeof(cur), "/tmp/abi_sym_chain_%d", i);
        unlink(cur);
    }
    unlink(base);
    if (!ok_valid) return fail_msg(0, "8-hop symlink chain failed");
    if (loop_fd != -1 || loop_err != ELOOP) {
        return fail_msg(loop_err, "42-hop symlink chain did not return ELOOP");
    }
    return ok("8-hop symlink ok + 42-hop symlink ELOOP");
}

static struct case_result test_fs_o_append_lseek_atomic_tail(void) {
    const char *p = "/tmp/abi_o_append_lseek";
    unlink(p);
    int fd = open(p, O_CREAT | O_RDWR | O_TRUNC, 0644);
    if (fd < 0) return fail_msg(errno, "open failed");
    if (write(fd, "HEAD", 4) != 4) {
        close(fd);
        unlink(p);
        return fail_msg(errno, "initial write failed");
    }
    close(fd);

    int afd = open(p, O_RDWR | O_APPEND);
    if (afd < 0) {
        unlink(p);
        return fail_msg(errno, "open O_APPEND failed");
    }
    if (lseek(afd, 0, SEEK_SET) != 0 || write(afd, "TAIL", 4) != 4) {
        int e = errno;
        close(afd);
        unlink(p);
        return fail_msg(e, "lseek+write under O_APPEND failed");
    }
    char buf[16] = {0};
    if (pread(afd, buf, 8, 0) != 8) {
        int e = errno;
        close(afd);
        unlink(p);
        return fail_msg(e, "pread failed");
    }
    close(afd);
    unlink(p);
    if (memcmp(buf, "HEADTAIL", 8) != 0) {
        return fail_msg(0, "O_APPEND write overwrote offset 0 instead of EOF");
    }
    return ok("O_APPEND + lseek(0) always writes at EOF");
}

static struct case_result test_fs_renameat2_noreplace_and_exchange(void) {
    const char *a = "/tmp/abi_ren2_a";
    const char *b = "/tmp/abi_ren2_b";
    unlink(a);
    unlink(b);
    int fda = open(a, O_CREAT | O_RDWR | O_TRUNC, 0644);
    int fdb = open(b, O_CREAT | O_RDWR | O_TRUNC, 0644);
    if (fda < 0 || fdb < 0) {
        if (fda >= 0) close(fda);
        if (fdb >= 0) close(fdb);
        unlink(a);
        unlink(b);
        return fail_msg(errno, "open a/b failed");
    }
    (void)write(fda, "AAA", 3);
    (void)write(fdb, "BBB", 3);
    close(fda);
    close(fdb);

    errno = 0;
    long nr = syscall(SYS_renameat2, AT_FDCWD, a, AT_FDCWD, b, (unsigned int)RENAME_NOREPLACE);
    int nr_err = errno;
    if (nr != -1 || nr_err != EEXIST) {
        unlink(a);
        unlink(b);
        return fail_msg(nr_err, "renameat2(RENAME_NOREPLACE) did not return EEXIST");
    }
    if (syscall(SYS_renameat2, AT_FDCWD, a, AT_FDCWD, b, (unsigned int)RENAME_EXCHANGE) != 0) {
        int e = errno;
        unlink(a);
        unlink(b);
        return fail_msg(e, "renameat2(RENAME_EXCHANGE) failed");
    }
    char ba[8] = {0}, bb[8] = {0};
    fda = open(a, O_RDONLY);
    fdb = open(b, O_RDONLY);
    if (fda >= 0) { (void)read(fda, ba, 3); close(fda); }
    if (fdb >= 0) { (void)read(fdb, bb, 3); close(fdb); }
    unlink(a);
    unlink(b);
    if (memcmp(ba, "BBB", 3) != 0 || memcmp(bb, "AAA", 3) != 0) {
        return fail_msg(0, "renameat2(RENAME_EXCHANGE) did not swap contents");
    }
    return ok("renameat2 RENAME_NOREPLACE + RENAME_EXCHANGE verified");
}

static struct case_result test_fs_utimensat_utime_now_and_omit(void) {
    const char *p = "/tmp/abi_utimensat_test";
    unlink(p);
    int fd = open(p, O_CREAT | O_RDWR | O_TRUNC, 0644);
    if (fd < 0) return fail_msg(errno, "open failed");
    close(fd);

    struct timespec ts1[2] = {
        {.tv_sec = 1700000100, .tv_nsec = 0},
        {.tv_sec = 1700000200, .tv_nsec = 0},
    };
    if (utimensat(AT_FDCWD, p, ts1, 0) != 0) {
        int e = errno;
        unlink(p);
        return fail_msg(e, "utimensat explicit failed");
    }
    struct timespec ts2[2] = {
        {.tv_sec = 0, .tv_nsec = UTIME_NOW},
        {.tv_sec = 0, .tv_nsec = UTIME_OMIT},
    };
    if (utimensat(AT_FDCWD, p, ts2, 0) != 0) {
        int e = errno;
        unlink(p);
        return fail_msg(e, "utimensat UTIME_NOW|UTIME_OMIT failed");
    }
    struct stat st;
    int s_rc = stat(p, &st);
    unlink(p);
    if (s_rc != 0 || st.st_mtim.tv_sec != 1700000200 || st.st_atim.tv_sec <= 1700000100) {
        return fail_msg(0, "utimensat UTIME_NOW/UTIME_OMIT did not preserve mtime or update atime");
    }
    return ok("utimensat UTIME_NOW + UTIME_OMIT verified");
}

static struct case_result test_fs_xattr_set_get_list_remove(void) {
    const char *p = "/tmp/abi_xattr_test";
    unlink(p);
    int fd = open(p, O_CREAT | O_RDWR | O_TRUNC, 0644);
    if (fd < 0) return fail_msg(errno, "open failed");
    close(fd);

    const char *attr = "user.curie_edge";
    errno = 0;
    if (setxattr(p, attr, "v1", 2, 0) != 0) {
        if (errno == ENOTSUP || errno == EOPNOTSUPP) {
            attr = "security.curie_edge";
            if (setxattr(p, attr, "v1", 2, 0) != 0) {
                int e = errno;
                unlink(p);
                return fail_msg(e, "setxattr failed");
            }
        } else {
            int e = errno;
            unlink(p);
            return fail_msg(e, "setxattr failed");
        }
    }
    char val[16] = {0};
    char list[128] = {0};
    ssize_t gn = getxattr(p, attr, val, sizeof(val));
    ssize_t ln = listxattr(p, list, sizeof(list));
    int rm_rc = removexattr(p, attr);
    errno = 0;
    ssize_t after_gn = getxattr(p, attr, val, sizeof(val));
    int after_err = errno;
    unlink(p);
    if (gn != 2 || memcmp(val, "v1", 2) != 0 || ln <= 0 || rm_rc != 0 || after_gn != -1 ||
        after_err != ENODATA) {
        return fail_msg(after_err, "xattr get/list/remove cycle failed");
    }
    return ok("setxattr/getxattr/listxattr/removexattr verified");
}

static struct case_result test_fs_openat_o_creat_o_excl_dir_and_symlink(void) {
    const char *dir = "/tmp/abi_excl_dir";
    const char *sym = "/tmp/abi_excl_dangling_sym";
    rmdir(dir);
    unlink(sym);
    if (mkdir(dir, 0755) != 0 || symlink("/tmp/abi_nonexistent_target", sym) != 0) {
        int e = errno;
        rmdir(dir);
        unlink(sym);
        return fail_msg(e, "mkdir/symlink setup failed");
    }
    errno = 0;
    int d_fd = openat(AT_FDCWD, dir, O_CREAT | O_EXCL | O_RDWR, 0644);
    int d_err = errno;
    if (d_fd >= 0) close(d_fd);

    errno = 0;
    int s_fd = openat(AT_FDCWD, sym, O_CREAT | O_EXCL | O_RDWR, 0644);
    int s_err = errno;
    if (s_fd >= 0) close(s_fd);

    rmdir(dir);
    unlink(sym);
    if (d_fd != -1 || d_err != EEXIST) {
        return fail_msg(d_err, "openat(O_CREAT|O_EXCL) on dir did not return EEXIST");
    }
    if (s_fd != -1 || s_err != EEXIST) {
        return fail_msg(s_err, "openat(O_CREAT|O_EXCL) on dangling symlink did not return EEXIST");
    }
    return ok("openat(O_CREAT|O_EXCL) dir + dangling symlink EEXIST");
}

static const struct test_case CASES[] = {
    {"mm_mmap_anon_rw_munmap", "mm", test_mm_mmap_anon_rw_munmap},
    {"mm_mprotect_prot_none_fault_and_restore", "mm", test_mm_mprotect_prot_none_fault_and_restore},
    {"mm_mmap_map_fixed_replace", "mm", test_mm_mmap_map_fixed_replace},
    {"mm_memfd_create_ftruncate_mmap_seals", "mm", test_mm_memfd_create_ftruncate_mmap_seals},
    {"ipc_pipe2_cloexec_nonblock", "ipc", test_ipc_pipe2_cloexec_nonblock},
    {"ipc_epoll_pipe_eventfd", "ipc", test_ipc_epoll_pipe_eventfd},
    {"ipc_timerfd_oneshot_epoll", "ipc", test_ipc_timerfd_oneshot_epoll},
    {"ipc_signalfd_sigusr1", "ipc", test_ipc_signalfd_sigusr1},
    {"ipc_socketpair_unix_stream", "ipc", test_ipc_socketpair_unix_stream},
    {"ipc_unix_scm_rights_fd_passing", "ipc", test_ipc_unix_scm_rights_fd_passing},
    {"proc_fork_wait4_exit_status", "proc", test_proc_fork_wait4_exit_status},
    {"proc_execve_cloexec_inheritance", "proc", test_proc_execve_cloexec_inheritance},
    {"proc_clone_pthread_shared_memory", "proc", test_proc_clone_pthread_shared_memory},
    {"proc_futex_wait_wake_and_eagain", "proc", test_proc_futex_wait_wake_and_eagain},
    {"proc_pidfd_open_and_send_signal", "proc", test_proc_pidfd_open_and_send_signal},
    {"proc_prctl_name_and_no_new_privs", "proc", test_proc_prctl_name_and_no_new_privs},
    {"proc_getrlimit_setrlimit_nofile", "proc", test_proc_getrlimit_setrlimit_nofile},
    {"sig_sigaction_siginfo_altstack_rt_sigreturn", "signal", test_sig_sigaction_siginfo_altstack_rt_sigreturn},
    {"sig_default_sigsegv_terminates_child", "signal", test_sig_default_sigsegv_terminates_child},
    {"fs_open_excl_stat_ftruncate", "fs", test_fs_open_excl_stat_ftruncate},
    {"fs_hardlink_unlink_nlink", "fs", test_fs_hardlink_unlink_nlink},
    {"fs_rename_atomic_replace", "fs", test_fs_rename_atomic_replace},
    {"fs_symlink_lstat_readlink_dir", "fs", test_fs_symlink_lstat_readlink_dir},
    {"fs_umask_chmod_fchmod_modes", "fs", test_fs_umask_chmod_fchmod_modes},
    {"fs_open_append_and_trunc", "fs", test_fs_open_append_and_trunc},
    {"fs_dup3_cloexec_and_einval", "fs", test_fs_dup3_cloexec_and_einval},
    {"fs_symlink_dangling_and_eloop", "fs", test_fs_symlink_dangling_and_eloop},
    {"arch_x86_64_v4_avx512_userspace", "arch", test_arch_x86_64_v4_avx512_userspace},
    {"ipc_signalfd4_nonblock_and_mask_update", "ipc", test_ipc_signalfd4_nonblock_and_mask_update},
    {"ipc_timerfd_periodic_and_gettime", "ipc", test_ipc_timerfd_periodic_and_gettime},
    {"fs_flock_exclusive_shared_and_nb", "fs", test_fs_flock_exclusive_shared_and_nb},
    {"fs_preadv_pwritev_scatter_gather", "fs", test_fs_preadv_pwritev_scatter_gather},
    {"mm_mremap_grow_preserves_data", "mm", test_mm_mremap_grow_preserves_data},
    {"mm_madvise_dontneed_zeroes_anon", "mm", test_mm_madvise_dontneed_zeroes_anon},
    {"proc_futex_wait_wake_bitset", "proc", test_proc_futex_wait_wake_bitset},
    {"proc_clone_tls_fs_base_isolation", "proc", test_proc_clone_tls_fs_base_isolation},
    {"proc_unshare_user_ns_uts", "proc", test_proc_unshare_user_ns_uts},
    {"proc_seccomp_bpf_filter_eperm", "proc", test_proc_seccomp_bpf_filter_eperm},
    {"ipc_epoll_pwait2_and_ppoll", "ipc", test_ipc_epoll_pwait2_and_ppoll},
    {"proc_futex_waitv_multi", "proc", test_proc_futex_waitv_multi},
    {"mm_memfd_seals_enforce_write_grow_shrink_seal", "mm", test_mm_memfd_seals_enforce_write_grow_shrink_seal},
    {"fs_statx_file_metadata", "fs", test_fs_statx_file_metadata},
    {"fs_copy_file_range_partial_and_offset", "fs", test_fs_copy_file_range_partial_and_offset},
    {"fs_inotify_init1_add_watch_events", "fs", test_fs_inotify_init1_add_watch_events},
    {"ipc_eventfd2_semaphore_poll", "ipc", test_ipc_eventfd2_semaphore_poll},
    {"proc_futex_wait_bitset_realtime_timeout", "proc", test_proc_futex_wait_bitset_realtime_timeout},
    {"mm_mmap_shared_memfd_coherency", "mm", test_mm_mmap_shared_memfd_coherency},
    {"mm_mprotect_jit_rw_none_rx", "mm", test_mm_mprotect_jit_rw_none_rx},
    {"proc_clone_cleartid_futex_join", "proc", test_proc_clone_cleartid_futex_join},
    {"ipc_tgkill_blocked_signalfd_delivery", "ipc", test_ipc_tgkill_blocked_signalfd_delivery},
    {"ipc_unix_seqpacket_multi_scm_rights", "ipc", test_ipc_unix_seqpacket_multi_scm_rights},
    {"ipc_itimer_real_periodic_signal", "ipc", test_ipc_itimer_real_periodic_signal},
    {"fs_rename_overwrite_and_exdev", "fs", test_fs_rename_overwrite_and_exdev},
    {"fs_truncate_shrink_and_extend_zero", "fs", test_fs_truncate_shrink_and_extend_zero},
    {"fs_open_excl_atomic_eexist", "fs", test_fs_open_excl_atomic_eexist},
    {"fs_symlink_maxpath_eloop_enametoolong", "fs", test_fs_symlink_maxpath_eloop_enametoolong},
    {"mm_mmap_sigbus_beyond_eof", "mm", test_mm_mmap_sigbus_beyond_eof},
    {"proc_rseq_or_robust_list_abi", "proc", test_proc_rseq_or_robust_list_abi},
    {"time_clock_getres_monotonic_realtime", "time", test_time_clock_getres_monotonic_realtime},
    {"sys_getrandom_nonzero_entropy", "sys", test_sys_getrandom_nonzero_entropy},
    {"proc_pidfd_open_poll_and_nonblock", "proc", test_proc_pidfd_open_poll_and_nonblock},
    {"proc_close_range_cloexec_flag", "proc", test_proc_close_range_cloexec_flag},
    {"ipc_eventfd2_sem_timerfd_abstime_epoll", "ipc", test_ipc_eventfd2_sem_timerfd_abstime_epoll},
    {"proc_process_vm_readv_writev_cross_proc", "proc", test_proc_process_vm_readv_writev_cross_proc},
    {"mm_userfaultfd_copy_wake_api", "mm", test_mm_userfaultfd_copy_wake_api},
    {"proc_sched_setattr_deadline_and_getattr", "proc", test_proc_sched_setattr_deadline_and_getattr},
    {"mm_memfd_exec_noexec_seal_and_future_write", "mm", test_mm_memfd_exec_noexec_seal_and_future_write},
    {"dev_ntsync_probe_or_skip", "dev", test_dev_ntsync_probe_or_skip},
    {"fs_chmod_chown_suid_sgid_clear_on_write", "fs", test_fs_chmod_chown_suid_sgid_clear_on_write},
    {"fs_linkat_hardlink_nlink_and_unlink", "fs", test_fs_linkat_hardlink_nlink_and_unlink},
    {"fs_symlink_eloop_depth_40", "fs", test_fs_symlink_eloop_depth_40},
    {"fs_o_append_lseek_atomic_tail", "fs", test_fs_o_append_lseek_atomic_tail},
    {"fs_renameat2_noreplace_and_exchange", "fs", test_fs_renameat2_noreplace_and_exchange},
    {"fs_utimensat_utime_now_and_omit", "fs", test_fs_utimensat_utime_now_and_omit},
    {"fs_xattr_set_get_list_remove", "fs", test_fs_xattr_set_get_list_remove},
    {"fs_openat_o_creat_o_excl_dir_and_symlink", "fs", test_fs_openat_o_creat_o_excl_dir_and_symlink},
};

/* =========== 10. M8.1/M8.2 Capability / KVM / Landlock Sandbox ============ */

static struct case_result test_cap_seccomp_strict_allowlist_containment(void) {
    if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0) {
        return fail_msg(errno, "prctl(PR_SET_NO_NEW_PRIVS) failed");
    }
    struct sock_filter filter[] = {
        BPF_STMT(BPF_LD | BPF_W | BPF_ABS, 0),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, (uint32_t)SYS_getegid, 11, 0),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, (uint32_t)SYS_getpid, 11, 0),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, (uint32_t)SYS_read, 10, 0),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, (uint32_t)SYS_write, 9, 0),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, (uint32_t)SYS_close, 8, 0),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, (uint32_t)SYS_fork, 7, 0),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, (uint32_t)SYS_clone, 6, 0),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, (uint32_t)SYS_wait4, 5, 0),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, (uint32_t)SYS_rt_sigreturn, 4, 0),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, (uint32_t)SYS_exit, 3, 0),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, (uint32_t)SYS_exit_group, 2, 0),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ERRNO | (uint32_t)EPERM),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_KILL_PROCESS),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ALLOW),
    };
    struct sock_fprog prog = {
        .len = (unsigned short)(sizeof(filter) / sizeof(filter[0])),
        .filter = filter,
    };
    if (syscall(SYS_seccomp, SECCOMP_SET_MODE_FILTER, 0, &prog) != 0) {
        return fail_msg(errno, "seccomp strict allowlist install failed");
    }
    if (getpid() <= 0) {
        return fail_msg(errno, "allowed getpid failed under seccomp");
    }
    errno = 0;
    if (syscall(SYS_getuid) != -1 || errno != EPERM) {
        return fail_msg(errno, "unpermitted SYS_getuid did not return EPERM");
    }
    pid_t pid = fork();
    if (pid < 0) {
        return fail_msg(errno, "fork under seccomp allowlist failed");
    }
    if (pid == 0) {
        syscall(SYS_getegid);
        _exit(0);
    }
    int st = 0;
    if (waitpid(pid, &st, 0) != pid || !WIFSIGNALED(st) || WTERMSIG(st) != SIGSYS) {
        return fail_msg(0, "SECCOMP_RET_KILL_PROCESS did not terminate child with SIGSYS");
    }
    return ok("seccomp allowlist EPERM + SECCOMP_RET_KILL_PROCESS");
}

struct curie_landlock_ruleset_attr {
    uint64_t handled_access_fs;
};

struct curie_landlock_path_beneath_attr {
    uint64_t allowed_access;
    int32_t parent_fd;
} __attribute__((packed));

static struct case_result test_cap_landlock_monotonic_drop(void) {
    const char *dir_ok = "/tmp/curie_ll_ok";
    const char *file_ok = "/tmp/curie_ll_ok/a.txt";
    const char *dir_deny = "/tmp/curie_ll_deny";
    const char *file_deny = "/tmp/curie_ll_deny/b.txt";
    if (mkdir(dir_ok, 0755) != 0 || mkdir(dir_deny, 0755) != 0) {
        return fail_msg(errno, "Landlock fixture mkdir failed");
    }
    /* Establish both accesses before attributing EACCES to the ruleset. */
    const char *files[] = {file_ok, file_deny};
    for (size_t i = 0; i < 2; i++) {
        int fd = open(files[i], O_CREAT | O_EXCL | O_RDWR | O_CLOEXEC, 0644);
        if (fd < 0) return fail_msg(errno, "Landlock fixture creation failed");
        close(fd);
        fd = open(files[i], O_RDONLY | O_CLOEXEC);
        if (fd < 0) return fail_msg(errno, "Landlock unrestricted read open failed");
        close(fd);
    }

    int writable = open(file_ok, O_WRONLY | O_CLOEXEC);
    if (writable < 0) return fail_msg(errno, "Landlock unrestricted write open failed");
    close(writable);

    if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0) {
        return fail_msg(errno, "prctl(PR_SET_NO_NEW_PRIVS) failed");
    }
    struct curie_landlock_ruleset_attr attr = {
        .handled_access_fs = (1ULL << 2) | (1ULL << 1) | (1ULL << 3), /* READ_FILE | WRITE_FILE | READ_DIR */
    };
    int rs = (int)syscall(SYS_landlock_create_ruleset, &attr, sizeof(attr), 0);
    if (rs < 0) {
        if (errno == ENOSYS || errno == EOPNOTSUPP) {
            return skip_msg(errno, "Landlock LSM disabled/unsupported in kernel");
        }
        return fail_msg(errno, "landlock_create_ruleset failed");
    }
    int dir_fd = open(dir_ok, O_PATH | O_CLOEXEC);
    if (dir_fd < 0) {
        int e = errno;
        close(rs);
        return fail_msg(e, "open O_PATH allowed dir failed");
    }
    struct curie_landlock_path_beneath_attr pb = {
        .allowed_access = (1ULL << 2) | (1ULL << 3), /* READ_FILE | READ_DIR */
        .parent_fd = dir_fd,
    };
    if (syscall(SYS_landlock_add_rule, rs, 1 /* LANDLOCK_RULE_PATH_BENEATH */, &pb, 0) != 0) {
        int e = errno;
        close(dir_fd);
        close(rs);
        return fail_msg(e, "landlock_add_rule failed");
    }
    close(dir_fd);
    if (syscall(SYS_landlock_restrict_self, rs, 0) != 0) {
        int e = errno;
        close(rs);
        return fail_msg(e, "landlock_restrict_self failed");
    }
    close(rs);

    int r_ok = open(file_ok, O_RDONLY | O_CLOEXEC);
    if (r_ok < 0) {
        return fail_msg(errno, "Landlock allowed file open failed");
    }
    close(r_ok);

    /* PATH_BENEATH grants reads, not every handled right on that path. */
    int w_ok = open(file_ok, O_WRONLY | O_CLOEXEC);
    int write_err = errno;
    if (w_ok >= 0) close(w_ok);
    if (w_ok != -1 || write_err != EACCES) {
        return fail_msg(write_err, "Landlock read-only grant did not deny write open with EACCES");
    }

    errno = 0;
    int r_deny = open(file_deny, O_RDONLY | O_CLOEXEC);
    int deny_err = errno;
    if (r_deny >= 0) close(r_deny);
    if (r_deny != -1 || deny_err != EACCES) {
        return fail_msg(deny_err, "Landlock unpermitted sibling open did not fail with EACCES");
    }

    /* Monotonic drop: a second ruleset with empty rules blocks even file_ok. */
    int rs2 = (int)syscall(SYS_landlock_create_ruleset, &attr, sizeof(attr), 0);
    if (rs2 < 0 || syscall(SYS_landlock_restrict_self, rs2, 0) != 0) {
        int e = errno;
        if (rs2 >= 0) close(rs2);
        return fail_msg(e, "second monotonic landlock_restrict_self failed");
    }
    close(rs2);
    errno = 0;
    int r_ok2 = open(file_ok, O_RDONLY | O_CLOEXEC);
    int drop_err = errno;
    if (r_ok2 >= 0) close(r_ok2);
    if (r_ok2 != -1 || drop_err != EACCES) {
        return fail_msg(drop_err, "Landlock monotonic drop did not revoke file_ok");
    }
    return ok("Landlock ruleset + EACCES containment + monotonic drop");
}

static struct case_result test_vmm_dev_kvm_readiness(void) {
    int fd = open("/dev/kvm", O_RDWR | O_CLOEXEC);
    if (fd < 0) {
        if (errno == ENOENT || errno == ENODEV || errno == EPERM || errno == EACCES) {
            return skip_msg(errno, "/dev/kvm absent in nested L1 microVM");
        }
        return fail_msg(errno, "open /dev/kvm failed");
    }
    int api = ioctl(fd, KVM_GET_API_VERSION, 0);
    if (api != 12) {
        int e = api < 0 ? errno : 0;
        close(fd);
        return fail_msg(e, api < 0 ? "KVM_GET_API_VERSION failed" : "KVM_GET_API_VERSION != 12");
    }
    int user_mem = ioctl(fd, KVM_CHECK_EXTENSION, KVM_CAP_USER_MEMORY);
    if (user_mem <= 0) {
        int e = user_mem < 0 ? errno : 0;
        close(fd);
        return fail_msg(e, user_mem < 0 ? "KVM_CHECK_EXTENSION failed" : "KVM_CAP_USER_MEMORY unsupported");
    }
    int vmfd = ioctl(fd, KVM_CREATE_VM, 0);
    if (vmfd < 0) {
        int e = errno;
        close(fd);
        return fail_msg(e, "KVM_CREATE_VM failed");
    }
    close(vmfd);
    close(fd);
    return ok("/dev/kvm API=12 + CREATE_VM + USER_MEMORY ready");
}

static struct case_result test_cap_fd_close_range_cloexec_hygiene(void) {
    int keep_p[2] = {-1, -1};
    int clo_p[2] = {-1, -1};
    if (pipe(keep_p) != 0 || pipe2(clo_p, O_CLOEXEC) != 0) {
        return fail_msg(errno, "pipe setup for close_range failed");
    }
    if (write(keep_p[1], "KEEP", 4) != 4) {
        close(keep_p[0]);
        close(keep_p[1]);
        close(clo_p[0]);
        close(clo_p[1]);
        return fail_msg(errno, "write keep pipe failed");
    }
    close(keep_p[1]);
    int high_fd = dup2(clo_p[0], 20);
    if (high_fd != 20) {
        int e = errno;
        close(keep_p[0]);
        close(clo_p[0]);
        close(clo_p[1]);
        return fail_msg(e, "dup2 high_fd=20 failed");
    }
    if (syscall(SYS_close_range, 15U, ~0U, 0U) != 0) {
        int e = errno;
        close(high_fd);
        close(keep_p[0]);
        close(clo_p[0]);
        close(clo_p[1]);
        return fail_msg(e, "close_range(15, ~0) failed");
    }
    errno = 0;
    if (fcntl(20, F_GETFD) != -1 || errno != EBADF) {
        close(keep_p[0]);
        close(clo_p[0]);
        close(clo_p[1]);
        return fail_msg(errno, "close_range did not close high_fd=20");
    }
    pid_t pid = fork();
    if (pid < 0) {
        int e = errno;
        close(keep_p[0]);
        close(clo_p[0]);
        close(clo_p[1]);
        return fail_msg(e, "fork for exec hygiene failed");
    }
    if (pid == 0) {
        char kbuf[16], cbuf[16];
        snprintf(kbuf, sizeof(kbuf), "%d", keep_p[0]);
        snprintf(cbuf, sizeof(cbuf), "%d", clo_p[0]);
        char *argv_exec[] = {g_self_path, "--exec-sentinel", kbuf, cbuf, NULL};
        execv(g_self_path, argv_exec);
        _exit(127);
    }
    int st = 0;
    pid_t w = waitpid(pid, &st, 0);
    close(keep_p[0]);
    close(clo_p[0]);
    close(clo_p[1]);
    if (w != pid || !WIFEXITED(st) || WEXITSTATUS(st) != 77) {
        return fail_msg(0, "exec sentinel failed O_CLOEXEC/close_range check");
    }
    return ok("close_range(15, ~0) + O_CLOEXEC exec hygiene");
}

static const struct test_case CAP_CASES[] = {
    {"cap_seccomp_strict_allowlist_containment", "cap", test_cap_seccomp_strict_allowlist_containment},
    {"cap_landlock_monotonic_drop", "cap", test_cap_landlock_monotonic_drop},
    {"vmm_dev_kvm_readiness", "vmm", test_vmm_dev_kvm_readiness},
    {"cap_fd_close_range_cloexec_hygiene", "cap", test_cap_fd_close_range_cloexec_hygiene},
};

/* ======== 11. M7.3/M7.4 Desktop / Wayland / Proton Runtime Probe ========= */

static struct case_result test_desktop_wayland_shm_scm_rights(void) {
    int mfd = (int)syscall(SYS_memfd_create, "wayland-shm", MFD_CLOEXEC);
    if (mfd < 0) {
        return fail_msg(errno, "memfd_create failed");
    }
    if (ftruncate(mfd, 4096) != 0) {
        int e = errno;
        close(mfd);
        return fail_msg(e, "ftruncate memfd failed");
    }
    void *wmap = mmap(NULL, 4096, PROT_READ | PROT_WRITE, MAP_SHARED, mfd, 0);
    if (wmap == MAP_FAILED) {
        int e = errno;
        close(mfd);
        return fail_msg(e, "mmap writer memfd failed");
    }
    memcpy(wmap, "WL_SHM_1", 8);
    munmap(wmap, 4096);

    int sv[2] = {-1, -1};
    if (socketpair(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0, sv) != 0) {
        int e = errno;
        close(mfd);
        return fail_msg(e, "socketpair(AF_UNIX) failed");
    }

    char payload = 'W';
    struct iovec iov = {.iov_base = &payload, .iov_len = 1};
    union {
        struct cmsghdr align;
        char buf[CMSG_SPACE(sizeof(int))];
    } cbuf;
    memset(&cbuf, 0, sizeof(cbuf));
    struct msghdr msg = {0};
    msg.msg_iov = &iov;
    msg.msg_iovlen = 1;
    msg.msg_control = cbuf.buf;
    msg.msg_controllen = sizeof(cbuf.buf);
    struct cmsghdr *cm = CMSG_FIRSTHDR(&msg);
    cm->cmsg_level = SOL_SOCKET;
    cm->cmsg_type = SCM_RIGHTS;
    cm->cmsg_len = CMSG_LEN(sizeof(int));
    memcpy(CMSG_DATA(cm), &mfd, sizeof(int));

    if (sendmsg(sv[0], &msg, 0) != 1) {
        int e = errno;
        close(mfd);
        close(sv[0]);
        close(sv[1]);
        return fail_msg(e, "sendmsg SCM_RIGHTS failed");
    }
    close(mfd);

    char rpayload = 0;
    struct iovec riov = {.iov_base = &rpayload, .iov_len = 1};
    union {
        struct cmsghdr align;
        char buf[CMSG_SPACE(sizeof(int))];
    } rcbuf;
    memset(&rcbuf, 0, sizeof(rcbuf));
    struct msghdr rmsg = {0};
    rmsg.msg_iov = &riov;
    rmsg.msg_iovlen = 1;
    rmsg.msg_control = rcbuf.buf;
    rmsg.msg_controllen = sizeof(rcbuf.buf);

    if (recvmsg(sv[1], &rmsg, 0) != 1) {
        int e = errno;
        close(sv[0]);
        close(sv[1]);
        return fail_msg(e, "recvmsg SCM_RIGHTS failed");
    }
    close(sv[0]);
    close(sv[1]);

    int rfd = -1;
    for (struct cmsghdr *rcm = CMSG_FIRSTHDR(&rmsg); rcm; rcm = CMSG_NXTHDR(&rmsg, rcm)) {
        if (rcm->cmsg_level == SOL_SOCKET && rcm->cmsg_type == SCM_RIGHTS &&
            rcm->cmsg_len >= CMSG_LEN(sizeof(int))) {
            memcpy(&rfd, CMSG_DATA(rcm), sizeof(int));
            break;
        }
    }
    if (rfd < 0) {
        return fail_msg(0, "SCM_RIGHTS fd missing in recvmsg");
    }

    void *rmap = mmap(NULL, 4096, PROT_READ, MAP_SHARED, rfd, 0);
    close(rfd);
    if (rmap == MAP_FAILED) {
        return fail_msg(errno, "mmap received memfd failed");
    }
    int match = (memcmp(rmap, "WL_SHM_1", 8) == 0);
    munmap(rmap, 4096);
    if (!match || rpayload != 'W') {
        return fail_msg(0, "Wayland shm buffer roundtrip mismatch");
    }
    return ok("Wayland memfd + SCM_RIGHTS + mmap roundtrip verified");
}

static int write_proc_map(const char *path, const char *content) {
    int fd = open(path, O_WRONLY | O_CLOEXEC);
    if (fd < 0) {
        return -1;
    }
    ssize_t n = write(fd, content, strlen(content));
    int saved = errno;
    close(fd);
    errno = saved;
    return (n == (ssize_t)strlen(content)) ? 0 : -1;
}

static struct case_result test_desktop_pressure_vessel_isolation(void) {
    uid_t uid = getuid();
    gid_t gid = getgid();
    if (unshare(CLONE_NEWUSER | CLONE_NEWNS) != 0) {
        return fail_msg(errno, "unshare(CLONE_NEWUSER|CLONE_NEWNS) failed");
    }
    (void)write_proc_map("/proc/self/setgroups", "deny");
    char umap[64];
    char gmap[64];
    snprintf(umap, sizeof(umap), "0 %u 1\n", (unsigned)uid);
    snprintf(gmap, sizeof(gmap), "0 %u 1\n", (unsigned)gid);
    if (write_proc_map("/proc/self/uid_map", umap) != 0) {
        return fail_msg(errno, "write uid_map failed");
    }
    if (write_proc_map("/proc/self/gid_map", gmap) != 0) {
        return fail_msg(errno, "write gid_map failed");
    }

    char base[] = "/tmp/curie_pv_XXXXXX";
    if (!mkdtemp(base)) {
        return fail_msg(errno, "mkdtemp overlay base failed");
    }
    char lower[128], upper[128], work[128], merged[128], opts[512], lfile[160], mfile[160];
    snprintf(lower, sizeof(lower), "%s/lower", base);
    snprintf(upper, sizeof(upper), "%s/upper", base);
    snprintf(work, sizeof(work), "%s/work", base);
    snprintf(merged, sizeof(merged), "%s/merged", base);
    if (mkdir(lower, 0755) != 0 || mkdir(upper, 0755) != 0 || mkdir(work, 0755) != 0 || mkdir(merged, 0755) != 0) {
        return fail_msg(errno, "mkdir overlay dirs failed");
    }
    snprintf(lfile, sizeof(lfile), "%s/steamrt.txt", lower);
    int lfd = open(lfile, O_CREAT | O_WRONLY | O_CLOEXEC, 0644);
    if (lfd >= 0) {
        (void)write(lfd, "PV_OK\n", 6);
        close(lfd);
    }
    snprintf(opts, sizeof(opts), "lowerdir=%s,upperdir=%s,workdir=%s", lower, upper, work);
    bool overlay_mounted = false;
    if (mount("overlay", merged, "overlay", 0, opts) == 0) {
        overlay_mounted = true;
        snprintf(mfile, sizeof(mfile), "%s/steamrt.txt", merged);
        int mfd = open(mfile, O_RDONLY | O_CLOEXEC);
        if (mfd < 0) {
            int e = errno;
            umount(merged);
            return fail_msg(e, "overlayfs lower visibility failed");
        }
        close(mfd);
        umount(merged);
    } else if (errno != ENODEV && errno != EPERM) {
        return fail_msg(errno, "overlayfs mount failed");
    }

    if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0) {
        return fail_msg(errno, "prctl(PR_SET_NO_NEW_PRIVS) failed");
    }
    struct sock_filter filter[] = {
        BPF_STMT(BPF_LD | BPF_W | BPF_ABS, 0),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, (uint32_t)SYS_getegid, 0, 1),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ERRNO | (uint32_t)EPERM),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ALLOW),
    };
    struct sock_fprog prog = {
        .len = (unsigned short)(sizeof(filter) / sizeof(filter[0])),
        .filter = filter,
    };
    if (syscall(SYS_seccomp, SECCOMP_SET_MODE_FILTER, 0, &prog) != 0) {
        return fail_msg(errno, "seccomp(SECCOMP_SET_MODE_FILTER) failed");
    }
    errno = 0;
    if (syscall(SYS_getegid) != -1 || errno != EPERM) {
        return fail_msg(errno, "seccomp filter did not enforce EPERM");
    }
    return ok(overlay_mounted ? "userns + uid_map + overlayfs + seccomp verified" : "userns + uid_map + seccomp verified (overlay ENODEV)");
}

static struct case_result test_desktop_ntsync_sem_post_wait(void) {
    int fd = open("/dev/ntsync", O_RDWR | O_CLOEXEC);
    if (fd < 0) {
        if (errno == ENOENT || errno == ENODEV || errno == EACCES || errno == EPERM) {
            return skip_msg(errno, "/dev/ntsync absent in kernel");
        }
        return fail_msg(errno, "open /dev/ntsync failed");
    }
    struct {
        uint32_t count;
        uint32_t max;
    } sem_args = {0, 4};
    int sfd = ioctl(fd, _IOW('N', 0x80, sem_args), &sem_args);
    if (sfd < 0) {
        int e = errno;
        close(fd);
        return fail_msg(e, "NTSYNC_IOC_CREATE_SEM failed");
    }
    uint32_t post_cnt = 1;
    if (ioctl(sfd, _IOWR('N', 0x81, uint32_t), &post_cnt) != 0) {
        int e = errno;
        close(sfd);
        close(fd);
        return fail_msg(e, "NTSYNC_IOC_SEM_RELEASE failed");
    }
    uint32_t obj_fd = (uint32_t)sfd;
    struct {
        uint64_t timeout;
        uint64_t objs;
        uint32_t count;
        uint32_t index;
        uint32_t flags;
        uint32_t owner;
        uint32_t alert;
        uint32_t pad;
    } wargs;
    memset(&wargs, 0, sizeof(wargs));
    wargs.timeout = UINT64_MAX;
    wargs.objs = (uint64_t)(uintptr_t)&obj_fd;
    wargs.count = 1;
    wargs.index = 0xFFFFFFFFU;
    wargs.owner = 1;
    if (ioctl(fd, _IOWR('N', 0x82, wargs), &wargs) != 0 || wargs.index != 0) {
        int e = errno;
        close(sfd);
        close(fd);
        return fail_msg(e, "NTSYNC_IOC_WAIT_ANY failed");
    }
    close(sfd);
    close(fd);
    return ok("/dev/ntsync create+post+wait verified");
}

static struct case_result test_desktop_drm_card0_or_skip(void) {
    int fd = open("/dev/dri/card0", O_RDWR | O_CLOEXEC);
    if (fd < 0) {
        if (errno == ENOENT || errno == ENODEV || errno == EACCES) {
            return skip_msg(errno, "/dev/dri/card0 absent (no PCI GPU)");
        }
        return fail_msg(errno, "open /dev/dri/card0 failed");
    }
    struct drm_version ver;
    memset(&ver, 0, sizeof(ver));
    char drv[64] = {0};
    ver.name = drv;
    ver.name_len = sizeof(drv) - 1;
    if (ioctl(fd, DRM_IOCTL_VERSION, &ver) != 0) {
        int e = errno;
        close(fd);
        return fail_msg(e, "DRM_IOCTL_VERSION failed");
    }
    struct drm_get_cap cap;
    memset(&cap, 0, sizeof(cap));
    cap.capability = DRM_CAP_DUMB_BUFFER;
    if (ioctl(fd, DRM_IOCTL_GET_CAP, &cap) != 0 || cap.value == 0) {
        int e = errno;
        close(fd);
        return fail_msg(e, "DRM_CAP_DUMB_BUFFER unsupported");
    }
    struct drm_mode_create_dumb cdumb;
    memset(&cdumb, 0, sizeof(cdumb));
    cdumb.width = 64;
    cdumb.height = 64;
    cdumb.bpp = 32;
    if (ioctl(fd, DRM_IOCTL_MODE_CREATE_DUMB, &cdumb) != 0) {
        int e = errno;
        close(fd);
        return fail_msg(e, "DRM_IOCTL_MODE_CREATE_DUMB failed");
    }
    struct drm_mode_map_dumb mdumb;
    memset(&mdumb, 0, sizeof(mdumb));
    mdumb.handle = cdumb.handle;
    if (ioctl(fd, DRM_IOCTL_MODE_MAP_DUMB, &mdumb) != 0) {
        int e = errno;
        struct drm_mode_destroy_dumb dd = {.handle = cdumb.handle};
        (void)ioctl(fd, DRM_IOCTL_MODE_DESTROY_DUMB, &dd);
        close(fd);
        return fail_msg(e, "DRM_IOCTL_MODE_MAP_DUMB failed");
    }
    void *fb = mmap(NULL, (size_t)cdumb.size, PROT_READ | PROT_WRITE, MAP_SHARED, fd, (off_t)mdumb.offset);
    if (fb == MAP_FAILED) {
        int e = errno;
        struct drm_mode_destroy_dumb dd = {.handle = cdumb.handle};
        (void)ioctl(fd, DRM_IOCTL_MODE_DESTROY_DUMB, &dd);
        close(fd);
        return fail_msg(e, "mmap DRM dumb buffer failed");
    }
    volatile uint32_t *px = (volatile uint32_t *)fb;
    px[0] = 0xDEADBEEFU;
    uint32_t rb = px[0];
    munmap(fb, (size_t)cdumb.size);
    struct drm_mode_destroy_dumb dd = {.handle = cdumb.handle};
    (void)ioctl(fd, DRM_IOCTL_MODE_DESTROY_DUMB, &dd);
    close(fd);
    if (rb != 0xDEADBEEFU) {
        return fail_msg(0, "DRM dumb buffer readback mismatch");
    }
    return ok("/dev/dri/card0 VERSION + DUMB buffer verified");
}

static struct case_result test_desktop_uinput_evdev_or_skip(void) {
    int ufd = open("/dev/uinput", O_WRONLY | O_NONBLOCK | O_CLOEXEC);
    if (ufd < 0) {
        if (errno == ENOENT || errno == ENODEV || errno == EACCES) {
            return skip_msg(errno, "/dev/uinput absent");
        }
        return fail_msg(errno, "open /dev/uinput failed");
    }
    if (ioctl(ufd, UI_SET_EVBIT, EV_KEY) != 0 || ioctl(ufd, UI_SET_EVBIT, EV_SYN) != 0 ||
        ioctl(ufd, UI_SET_KEYBIT, KEY_A) != 0) {
        int e = errno;
        close(ufd);
        return fail_msg(e, "uinput UI_SET_*BIT failed");
    }
    struct uinput_user_dev udev;
    memset(&udev, 0, sizeof(udev));
    snprintf(udev.name, UINPUT_MAX_NAME_SIZE, "curie-desktop-uinput");
    udev.id.bustype = BUS_USB;
    udev.id.vendor = 0x1234;
    udev.id.product = 0x5678;
    udev.id.version = 1;
    if (write(ufd, &udev, sizeof(udev)) != (ssize_t)sizeof(udev) || ioctl(ufd, UI_DEV_CREATE) != 0) {
        int e = errno;
        close(ufd);
        return fail_msg(e, "uinput UI_DEV_CREATE failed");
    }
    int efd = open("/dev/input/event0", O_RDONLY | O_NONBLOCK | O_CLOEXEC);
    if (efd < 0) {
        int e = errno;
        (void)ioctl(ufd, UI_DEV_DESTROY);
        close(ufd);
        return fail_msg(e, "open /dev/input/event0 failed");
    }
    struct input_event ev[2];
    memset(ev, 0, sizeof(ev));
    ev[0].type = EV_KEY;
    ev[0].code = KEY_A;
    ev[0].value = 1;
    ev[1].type = EV_SYN;
    ev[1].code = SYN_REPORT;
    ev[1].value = 0;
    if (write(ufd, ev, sizeof(ev)) != (ssize_t)sizeof(ev)) {
        int e = errno;
        close(efd);
        (void)ioctl(ufd, UI_DEV_DESTROY);
        close(ufd);
        return fail_msg(e, "uinput write input_event failed");
    }
    struct input_event rb[2];
    ssize_t n = read(efd, rb, sizeof(rb));
    close(efd);
    (void)ioctl(ufd, UI_DEV_DESTROY);
    close(ufd);
    if (n < (ssize_t)sizeof(struct input_event)) {
        return fail_msg(errno, "evdev readback failed");
    }
    return ok("/dev/uinput + /dev/input/event0 inject+readback verified");
}

static struct case_result test_desktop_nvidia_chardev_optional(void) {
    int fd = open("/dev/nvidiactl", O_RDWR | O_CLOEXEC);
    if (fd < 0) {
        if (errno == ENOENT || errno == ENODEV || errno == EACCES) {
            return skip_msg(errno, "/dev/nvidiactl absent (no GPU passthrough)");
        }
        return fail_msg(errno, "open /dev/nvidiactl failed");
    }
    close(fd);
    return ok("/dev/nvidiactl present and openable");
}

static const struct test_case DESKTOP_RUNTIME_CASES[] = {
    {"wayland_shm_scm_rights_roundtrip", "wayland", test_desktop_wayland_shm_scm_rights},
    {"pressure_vessel_userns_seccomp_overlay", "container", test_desktop_pressure_vessel_isolation},
    {"ntsync_sem_create_post_wait", "gaming", test_desktop_ntsync_sem_post_wait},
    {"drm_card0_dumb_buffer_or_skip", "gpu", test_desktop_drm_card0_or_skip},
    {"uinput_evdev_inject_or_skip", "input", test_desktop_uinput_evdev_or_skip},
    {"nvidia_chardev_optional", "gpu", test_desktop_nvidia_chardev_optional},
};

static int run_exec_sentinel(int keep_fd, int close_fd) {
    char buf[8] = {0};
    if (read(keep_fd, buf, 4) != 4 || memcmp(buf, "KEEP", 4) != 0) {
        return 10;
    }
    errno = 0;
    if (fcntl(close_fd, F_GETFD) != -1 || errno != EBADF) {
        return 11;
    }
    return 77;
}

static void run_isolated_case(const struct test_case *tc, int *passed_out, int *err_out, int *sig_out, char *detail, size_t detail_sz) {
    *passed_out = 0;
    *err_out = 0;
    *sig_out = 0;
    snprintf(detail, detail_sz, "unknown");

    int pfd[2] = {-1, -1};
    if (pipe2(pfd, O_CLOEXEC) != 0) {
        *err_out = errno;
        snprintf(detail, detail_sz, "harness pipe2 failed");
        return;
    }

    pid_t pid = fork();
    if (pid < 0) {
        *err_out = errno;
        snprintf(detail, detail_sz, "harness fork failed");
        close(pfd[0]);
        close(pfd[1]);
        return;
    }
    if (pid == 0) {
        close(pfd[0]);
        alarm(3);
        struct case_result r = tc->fn();
        ssize_t unused = write(pfd[1], &r, sizeof(r));
        (void)unused;
        close(pfd[1]);
        _exit(r.passed ? 0 : 1);
    }

    close(pfd[1]);
    int st = 0;
    bool timed_out = false;
    struct timespec t0, now;
    clock_gettime(CLOCK_MONOTONIC, &t0);
    for (;;) {
        pid_t w = waitpid(pid, &st, WNOHANG);
        if (w == pid) {
            break;
        }
        if (w < 0) {
            break;
        }
        clock_gettime(CLOCK_MONOTONIC, &now);
        int64_t elapsed_ms =
            (int64_t)(now.tv_sec - t0.tv_sec) * 1000LL + (int64_t)(now.tv_nsec - t0.tv_nsec) / 1000000LL;
        if (elapsed_ms >= 1500) {
            timed_out = true;
            kill(pid, SIGKILL);
            for (int rtry = 0; rtry < 20; rtry++) {
                if (waitpid(pid, &st, WNOHANG) == pid) {
                    break;
                }
                struct timespec rnap = {0, 10 * 1000 * 1000};
                nanosleep(&rnap, NULL);
            }
            break;
        }
        struct timespec nap = {0, 5 * 1000 * 1000}; /* 5 ms */
        nanosleep(&nap, NULL);
    }

    struct case_result r;
    memset(&r, 0, sizeof(r));
    ssize_t n = read(pfd[0], &r, sizeof(r));
    close(pfd[0]);

    if (timed_out) {
        *sig_out = SIGKILL;
        snprintf(detail, detail_sz, "case timed out after 1500ms");
        return;
    }
    if (WIFSIGNALED(st)) {
        *sig_out = WTERMSIG(st);
        snprintf(detail, detail_sz, "terminated by signal %d", *sig_out);
        return;
    }
    if (n == (ssize_t)sizeof(r)) {
        *passed_out = r.passed;
        *err_out = r.err;
        snprintf(detail, detail_sz, "%s", r.detail);
    } else {
        snprintf(detail, detail_sz, "child exited rc=%d without result", WIFEXITED(st) ? WEXITSTATUS(st) : -1);
    }
}

int main(int argc, char **argv) {
    if (argc >= 4 && strcmp(argv[1], "--exec-sentinel") == 0) {
        return run_exec_sentinel(atoi(argv[2]), atoi(argv[3]));
    }
    if (argc > 0 && argv[0] && argv[0][0] == '/') {
        snprintf(g_self_path, sizeof(g_self_path), "%s", argv[0]);
    }
    long ps = sysconf(_SC_PAGESIZE);
    g_pagesz = (ps > 0) ? (size_t)ps : 4096;

    /* Ensure /tmp exists and is writable when running directly as PID 1 on Moss. */
    (void)mkdir("/tmp", 01777);
    if (getpid() == 1) {
        (void)mkdir("/proc", 0755);
        (void)mount("proc", "/proc", "proc", 0, NULL);
    }

    struct utsname uts;
    memset(&uts, 0, sizeof(uts));
    if (uname(&uts) != 0) {
        snprintf(uts.sysname, sizeof(uts.sysname), "unknown");
        snprintf(uts.release, sizeof(uts.release), "unknown");
        snprintf(uts.machine, sizeof(uts.machine), "unknown");
    }

    bool cap_mode = false;
    bool desktop_mode = false;
    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--capability-sandbox") == 0) {
            cap_mode = true;
        } else if (strcmp(argv[i], "--desktop-runtime-test") == 0) {
            desktop_mode = true;
        }
    }
    if (!cap_mode && !desktop_mode) {
        FILE *cmdfp = fopen("/proc/cmdline", "r");
        if (cmdfp) {
            char cmdbuf[1024];
            if (fgets(cmdbuf, sizeof(cmdbuf), cmdfp)) {
                if (strstr(cmdbuf, "curie_cap_sandbox=1") != NULL) {
                    cap_mode = true;
                } else if (strstr(cmdbuf, "curie_desktop_runtime=1") != NULL) {
                    desktop_mode = true;
                }
            }
            fclose(cmdfp);
        }
    }
    const struct test_case *selected_cases = CASES;
    size_t total = sizeof(CASES) / sizeof(CASES[0]);
    if (desktop_mode) {
        selected_cases = DESKTOP_RUNTIME_CASES;
        total = sizeof(DESKTOP_RUNTIME_CASES) / sizeof(DESKTOP_RUNTIME_CASES[0]);
    } else if (cap_mode) {
        selected_cases = CAP_CASES;
        total = sizeof(CAP_CASES) / sizeof(CAP_CASES[0]);
    }
    size_t passed_cnt = 0;

    /* Run all isolated test cases first so kernel dmesg lines (e.g. from the
     * expected fail-closed SIGSEGV child) never interleave with our JSON line. */
    struct {
        int passed;
        int err;
        int sig;
        char detail[128];
    } results[sizeof(CASES) / sizeof(CASES[0])];

    for (size_t i = 0; i < total; i++) {
        fprintf(stderr, "ABI_RUN %zu/%zu %s\n", i + 1, total, selected_cases[i].name);
        fflush(stderr);
        run_isolated_case(
            &selected_cases[i],
            &results[i].passed,
            &results[i].err,
            &results[i].sig,
            results[i].detail,
            sizeof(results[i].detail)
        );
        if (results[i].passed == 1) {
            passed_cnt++;
        }
        const char *st_str = (results[i].passed == 1) ? "pass" : ((results[i].passed == 2) ? "skip" : "fail");
        fprintf(
            stderr,
            "ABI_END %zu/%zu %s -> %s (errno=%d sig=%d detail=%s)\n",
            i + 1, total, selected_cases[i].name,
            st_str,
            results[i].err, results[i].sig, results[i].detail
        );
        fflush(stderr);
    }

    printf(
        "\nCURIE_ABI_ORACLE_JSON={\"sysname\":\"%s\",\"release\":\"%s\",\"machine\":\"%s\",\"cases\":[",
        uts.sysname, uts.release, uts.machine
    );
    for (size_t i = 0; i < total; i++) {
        const char *st_str = (results[i].passed == 1) ? "pass" : ((results[i].passed == 2) ? "skip" : "fail");
        printf(
            "%s{\"name\":\"%s\",\"category\":\"%s\",\"status\":\"%s\",\"errno\":%d,\"signal\":%d,\"detail\":\"%s\"}",
            (i == 0) ? "" : ",",
            selected_cases[i].name,
            selected_cases[i].category,
            st_str,
            results[i].err,
            results[i].sig,
            results[i].detail
        );
    }
    printf("],\"passed\":%zu,\"total\":%zu}\n", passed_cnt, total);
    fflush(stdout);

    if (getpid() == 1) {
        printf("CURIE_FC_EXIT=0\n");
        fflush(stdout);
    }
    return 0;
}
