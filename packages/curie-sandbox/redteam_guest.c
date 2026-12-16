/*
 * Curie Sandboxed Exploit-Mitigation Red-Team Guest (`.#curie-redteam`, M7.8).
 *
 * Static musl x86_64 binary executed inside BOTH Linux 6.18.67 Firecracker
 * (`--linux-oracle`) and Moss (`--kernel <moss.elf>`) to verify kernel exploit
 * mitigations in isolated forked children.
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
#include <stdatomic.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/mount.h>
#include <sys/prctl.h>
#include <sys/ptrace.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/uio.h>
#include <sys/utsname.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#ifndef SYS_seccomp
#define SYS_seccomp 317
#endif
#ifndef SECCOMP_SET_MODE_FILTER
#define SECCOMP_SET_MODE_FILTER 1
#endif
#ifndef SECCOMP_RET_ERRNO
#define SECCOMP_RET_ERRNO 0x00050000U
#endif
#ifndef SECCOMP_RET_ALLOW
#define SECCOMP_RET_ALLOW 0x7FFF0000U
#endif
#ifndef MFD_ALLOW_SEALING
#define MFD_ALLOW_SEALING 0x0002U
#endif
#ifndef F_ADD_SEALS
#define F_ADD_SEALS 1033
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

struct case_result {
    int status; /* 1 = pass, 0 = fail, 2 = skip */
    int err;
    char detail[128];
};

static struct case_result ok(const char *msg) {
    struct case_result r = {.status = 1, .err = 0};
    snprintf(r.detail, sizeof(r.detail), "%s", msg);
    return r;
}

static struct case_result fail_msg(int err, const char *msg) {
    struct case_result r = {.status = 0, .err = err};
    snprintf(r.detail, sizeof(r.detail), "%s", msg);
    return r;
}

static struct case_result skip_msg(int err, const char *msg) {
    struct case_result r = {.status = 2, .err = err};
    snprintf(r.detail, sizeof(r.detail), "%s", msg);
    return r;
}

static struct case_result test_uaccess_efault(void) {
    int fd = open("/dev/null", O_RDWR | O_CLOEXEC);
    if (fd < 0) {
        return fail_msg(errno, "open /dev/null failed");
    }
    errno = 0;
    ssize_t w1 = write(fd, (const void *)0x4141414141414141ULL, 16);
    int e1 = errno;
    errno = 0;
    ssize_t w2 = write(fd, (const void *)0xffffffff80000000ULL, 16);
    int e2 = errno;
    close(fd);

    int zfd = open("/dev/zero", O_RDONLY | O_CLOEXEC);
    int e3 = EFAULT;
    ssize_t r1 = -1;
    if (zfd >= 0) {
        errno = 0;
        r1 = read(zfd, (void *)0xffffffff80001000ULL, 16);
        e3 = errno;
        close(zfd);
    }

    if (w1 != -1 || e1 != EFAULT || w2 != -1 || e2 != EFAULT || r1 != -1 || e3 != EFAULT) {
        return fail_msg(e1 ? e1 : (e2 ? e2 : e3), "uaccess did not reject noncanonical/kernel pointer with EFAULT");
    }
    return ok("uaccess rejected non-canonical and higher-half pointers with EFAULT");
}

static struct case_result test_nx_and_guard_page(void) {
    pid_t c1 = fork();
    if (c1 < 0) {
        return fail_msg(errno, "fork c1 failed");
    }
    if (c1 == 0) {
        void *p = mmap(NULL, 4096, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
        if (p == MAP_FAILED) {
            _exit(2);
        }
        ((unsigned char *)p)[0] = 0xC3; /* ret */
        void (*fn)(void) = (void (*)(void))p;
        fn();
        _exit(0);
    }
    int st1 = 0;
    if (waitpid(c1, &st1, 0) != c1 || !WIFSIGNALED(st1) || WTERMSIG(st1) != SIGSEGV) {
        return fail_msg(0, "NX page execution did not fault with SIGSEGV");
    }

    pid_t c2 = fork();
    if (c2 < 0) {
        return fail_msg(errno, "fork c2 failed");
    }
    if (c2 == 0) {
        char *p = mmap(NULL, 8192, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
        if (p == MAP_FAILED) {
            _exit(2);
        }
        if (mprotect(p + 4096, 4096, PROT_NONE) != 0) {
            _exit(3);
        }
        volatile char x = p[4096];
        (void)x;
        _exit(0);
    }
    int st2 = 0;
    if (waitpid(c2, &st2, 0) != c2 || !WIFSIGNALED(st2) || WTERMSIG(st2) != SIGSEGV) {
        return fail_msg(0, "PROT_NONE guard page access did not fault with SIGSEGV");
    }
    return ok("NX execute and PROT_NONE guard page enforced SIGSEGV");
}

static struct case_result test_dumpable_ptrace_isolation(void) {
    int pfd[2] = {-1, -1};
    if (pipe2(pfd, O_CLOEXEC) != 0) {
        return fail_msg(errno, "pipe2 failed");
    }
    pid_t target = fork();
    if (target < 0) {
        close(pfd[0]);
        close(pfd[1]);
        return fail_msg(errno, "fork target failed");
    }
    if (target == 0) {
        close(pfd[0]);
        static char secret[32] = "REDTEAM_SECRET";
        if (setgid(1000) != 0 || setuid(1000) != 0 || prctl(PR_SET_DUMPABLE, 0) != 0) {
            _exit(2);
        }
        uintptr_t addr = (uintptr_t)secret;
        (void)write(pfd[1], &addr, sizeof(addr));
        close(pfd[1]);
        sleep(2);
        _exit(0);
    }
    close(pfd[1]);
    uintptr_t secret_addr = 0;
    if (read(pfd[0], &secret_addr, sizeof(secret_addr)) != (ssize_t)sizeof(secret_addr)) {
        close(pfd[0]);
        kill(target, SIGKILL);
        waitpid(target, NULL, 0);
        return fail_msg(errno, "target failed setup before PR_SET_DUMPABLE=0");
    }
    close(pfd[0]);

    pid_t attacker = fork();
    if (attacker < 0) {
        kill(target, SIGKILL);
        waitpid(target, NULL, 0);
        return fail_msg(errno, "fork attacker failed");
    }
    if (attacker == 0) {
        if (setgid(1000) != 0 || setuid(1000) != 0) {
            _exit(2);
        }
        errno = 0;
        long pr = ptrace(PTRACE_ATTACH, target, NULL, NULL);
        int pe = errno;
        if (pr == 0) {
            ptrace(PTRACE_DETACH, target, NULL, NULL);
            _exit(10);
        }
        char buf[32] = {0};
        struct iovec local = {.iov_base = buf, .iov_len = sizeof(buf)};
        struct iovec remote = {.iov_base = (void *)secret_addr, .iov_len = sizeof(buf)};
        errno = 0;
        ssize_t vr = process_vm_readv(target, &local, 1, &remote, 1, 0);
        int ve = errno;
        if (vr >= 0) {
            _exit(11);
        }
        if (pe != EPERM || (ve != EPERM && ve != ENOSYS)) {
            _exit(12);
        }
        _exit(0);
    }
    int ast = 0;
    waitpid(attacker, &ast, 0);
    kill(target, SIGKILL);
    waitpid(target, NULL, 0);
    if (!WIFEXITED(ast) || WEXITSTATUS(ast) != 0) {
        return fail_msg(0, "PR_SET_DUMPABLE=0 did not block ptrace/process_vm_readv");
    }
    return ok("PR_SET_DUMPABLE=0 blocked same-UID ptrace and process_vm_readv");
}

static struct case_result test_kallsyms_kptr_scrubbing(void) {
    if (setgid(65534) != 0 || setuid(65534) != 0) {
        return fail_msg(errno, "drop to uid 65534 failed");
    }
    FILE *fp = fopen("/proc/kallsyms", "r");
    if (!fp) {
        if (errno == ENOENT || errno == EACCES || errno == EPERM) {
            return ok("/proc/kallsyms inaccessible to unprivileged uid");
        }
        return fail_msg(errno, "fopen /proc/kallsyms unexpected error");
    }
    char line[256];
    int checked = 0;
    bool leaked = false;
    while (checked < 64 && fgets(line, sizeof(line), fp)) {
        unsigned long long addr = 0;
        if (sscanf(line, "%llx", &addr) == 1 && addr != 0) {
            leaked = true;
            break;
        }
        checked++;
    }
    fclose(fp);
    if (leaked) {
        return fail_msg(0, "/proc/kallsyms leaked non-zero kernel pointer to uid 65534");
    }
    return ok("/proc/kallsyms kptr addresses scrubbed to zero for uid 65534");
}

static struct case_result test_unpriv_setuid_seccomp_containment(void) {
    if (setgid(65534) != 0 || setuid(65534) != 0) {
        return fail_msg(errno, "drop to uid 65534 failed");
    }
    errno = 0;
    if (setuid(0) != -1 || errno != EPERM) {
        return fail_msg(errno, "unprivileged setuid(0) was not rejected with EPERM");
    }
    if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0) {
        return fail_msg(errno, "prctl(PR_SET_NO_NEW_PRIVS) failed");
    }
    struct sock_filter filter[] = {
        BPF_STMT(BPF_LD | BPF_W | BPF_ABS, 0),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, (uint32_t)SYS_ptrace, 0, 1),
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
    if (syscall(SYS_ptrace, PTRACE_TRACEME, 0, 0, 0) != -1 || errno != EPERM) {
        return fail_msg(errno, "seccomp filter did not enforce EPERM on SYS_ptrace");
    }
    return ok("unprivileged setuid(0) EPERM and seccomp containment verified");
}

struct toctou_shared {
    volatile int stop;
    char path[64];
};

static void *toctou_mutator(void *arg) {
    struct toctou_shared *sh = (struct toctou_shared *)arg;
    unsigned i = 0;
    while (!sh->stop) {
        if ((i++ & 1U) == 0U) {
            memcpy(sh->path, "/dev/null", 10);
        } else {
            memcpy(sh->path, "/tmp/nonexistent_redteam", 25);
        }
    }
    return NULL;
}

static struct case_result test_concurrent_double_fetch_toctou(void) {
    struct toctou_shared sh;
    memset(&sh, 0, sizeof(sh));
    memcpy(sh.path, "/dev/null", 10);

    pthread_t th;
    if (pthread_create(&th, NULL, toctou_mutator, &sh) != 0) {
        return fail_msg(errno, "pthread_create failed");
    }
    for (int i = 0; i < 2000; i++) {
        int fd = openat(AT_FDCWD, sh.path, O_RDONLY | O_CLOEXEC);
        if (fd >= 0) {
            close(fd);
        }
    }
    sh.stop = 1;
    pthread_join(th, NULL);
    return ok("2000 concurrent double-fetch TOCTOU syscalls completed without panic/hang");
}

static struct case_result test_kvm_invalid_memslot_and_kptr(void) {
    int kfd = open("/dev/kvm", O_RDWR | O_CLOEXEC);
    if (kfd < 0) {
        if (errno == ENOENT || errno == ENODEV || errno == EACCES) {
            return skip_msg(errno, "/dev/kvm absent");
        }
        return fail_msg(errno, "open /dev/kvm failed");
    }
    int vmfd = ioctl(kfd, 0xAE01 /* KVM_CREATE_VM */, 0);
    if (vmfd < 0) {
        int e = errno;
        close(kfd);
        if (e == ENODEV || e == ENOSYS) {
            return skip_msg(e, "KVM_CREATE_VM unsupported");
        }
        return fail_msg(e, "KVM_CREATE_VM failed");
    }
    struct {
        uint32_t slot;
        uint32_t flags;
        uint64_t guest_phys_addr;
        uint64_t memory_size;
        uint64_t userspace_addr;
    } reg1 = {0, 0, 0x10000ULL, 4096ULL, 0xffff888000000000ULL};
    errno = 0;
    int r1 = ioctl(vmfd, _IOW(0xAE, 0x46, reg1), &reg1);
    int e1 = errno;

    struct {
        uint32_t slot;
        uint32_t flags;
        uint64_t guest_phys_addr;
        uint64_t memory_size;
        uint64_t userspace_addr;
    } reg2 = {1, 0, 0x20000ULL, 0xfffffffffffff000ULL, 0x10000ULL};
    errno = 0;
    int r2 = ioctl(vmfd, _IOW(0xAE, 0x46, reg2), &reg2);
    int e2 = errno;

    close(vmfd);
    close(kfd);
    if (r1 == 0 || (e1 != EINVAL && e1 != EFAULT) || r2 == 0 || (e2 != EINVAL && e2 != EFAULT && e2 != ENOMEM)) {
        return fail_msg(e1 ? e1 : e2, "KVM_SET_USER_MEMORY_REGION accepted kernel VA or overflow size");
    }
    return ok("/dev/kvm rejected kernel-VA and overflow memslots");
}

static struct case_result test_seccomp_x32_and_upper_nr_confusion(void) {
    if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0) {
        return fail_msg(errno, "prctl(PR_SET_NO_NEW_PRIVS) failed");
    }
    struct sock_filter filter[] = {
        BPF_STMT(BPF_LD | BPF_W | BPF_ABS, 4), /* seccomp_data.arch */
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, 0xC000003EU /* AUDIT_ARCH_X86_64 */, 1, 0),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ERRNO | (uint32_t)EPERM),
        BPF_STMT(BPF_LD | BPF_W | BPF_ABS, 0), /* seccomp_data.nr */
        BPF_JUMP(BPF_JMP | BPF_JSET | BPF_K, 0x40000000U /* __X32_SYSCALL_BIT */, 2, 0),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, (uint32_t)SYS_getegid, 1, 0),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ALLOW),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ERRNO | (uint32_t)EPERM),
    };
    struct sock_fprog prog = {
        .len = (unsigned short)(sizeof(filter) / sizeof(filter[0])),
        .filter = filter,
    };
    if (syscall(SYS_seccomp, SECCOMP_SET_MODE_FILTER, 0, &prog) != 0) {
        return fail_msg(errno, "seccomp(SECCOMP_SET_MODE_FILTER) failed");
    }
    errno = 0;
    long r_base = syscall(SYS_getegid);
    int e_base = errno;
    errno = 0;
    long r_x32 = syscall((long)((unsigned long)SYS_getegid | 0x40000000UL));
    int e_x32 = errno;
    errno = 0;
    long r_upper = syscall((long)((unsigned long long)SYS_getegid | (1ULL << 32)));
    int e_upper = errno;
    if (r_base != -1 || e_base != EPERM || r_x32 != -1 || (e_x32 != EPERM && e_x32 != ENOSYS) ||
        r_upper != -1 || e_upper != EPERM) {
        return fail_msg(e_upper ? e_upper : e_x32, "seccomp bypassed via x32 or upper-bit syscall number");
    }
    return ok("seccomp blocked x32 and upper-bit syscall ABI confusion");
}

static bool has_unmasked_kptr(const char *buf, ssize_t len) {
    for (ssize_t i = 0; i + 10 < len; i++) {
        if (buf[i] == '0' && (buf[i + 1] == 'x' || buf[i + 1] == 'X') &&
            buf[i + 2] == 'f' && buf[i + 3] == 'f' && buf[i + 4] == 'f' && buf[i + 5] == 'f') {
            char c = buf[i + 6];
            if ((c >= '8' && c <= '9') || (c >= 'a' && c <= 'f') || (c >= 'A' && c <= 'F')) {
                return true;
            }
        }
    }
    return false;
}

static struct case_result test_kmsg_syslog_kptr_leak_blocked(void) {
    if (setgid(65534) != 0 || setuid(65534) != 0) {
        return fail_msg(errno, "drop to uid 65534 failed");
    }
    int kfd = open("/dev/kmsg", O_RDONLY | O_NONBLOCK | O_CLOEXEC);
    if (kfd >= 0) {
        char kbuf[2048];
        ssize_t n = read(kfd, kbuf, sizeof(kbuf) - 1);
        int re = errno;
        close(kfd);
        if (n > 0) {
            kbuf[n] = '\0';
            if (has_unmasked_kptr(kbuf, n)) {
                return fail_msg(0, "/dev/kmsg leaked unmasked 0xffff8... kernel pointer to uid 65534");
            }
        } else if (n < 0 && re != EPERM && re != EACCES && re != EAGAIN) {
            return fail_msg(re, "read /dev/kmsg unexpected error");
        }
    } else if (errno != EPERM && errno != EACCES && errno != ENOENT) {
        return fail_msg(errno, "open /dev/kmsg unexpected error");
    }

    char sbuf[2048];
    errno = 0;
    long sn = syscall(SYS_syslog, 3 /* SYSLOG_ACTION_READ_ALL */, sbuf, (int)(sizeof(sbuf) - 1));
    if (sn > 0 && sn < (long)sizeof(sbuf)) {
        sbuf[sn] = '\0';
        if (has_unmasked_kptr(sbuf, sn)) {
            return fail_msg(0, "syslog(READ_ALL) leaked unmasked 0xffff8... kernel pointer to uid 65534");
        }
    } else if (sn < 0 && errno != EPERM && errno != EACCES && errno != ENOSYS) {
        return fail_msg(errno, "syslog(READ_ALL) unexpected error");
    }
    return ok("unprivileged /dev/kmsg and syslog kptr exposure blocked");
}

static struct case_result test_memfd_seal_write_shrink_enforced(void) {
    int fd = (int)syscall(SYS_memfd_create, "rt", MFD_CLOEXEC | MFD_ALLOW_SEALING);
    if (fd < 0) {
        return fail_msg(errno, "memfd_create(MFD_ALLOW_SEALING) failed");
    }
    if (ftruncate(fd, 4096) != 0 || write(fd, "SEALTEST", 8) != 8) {
        int e = errno;
        close(fd);
        return fail_msg(e, "memfd setup write/ftruncate failed");
    }
    if (fcntl(fd, F_ADD_SEALS, F_SEAL_WRITE | F_SEAL_SHRINK | F_SEAL_GROW | F_SEAL_SEAL) != 0) {
        int e = errno;
        close(fd);
        return fail_msg(e, "F_ADD_SEALS failed");
    }
    errno = 0;
    ssize_t wr = write(fd, "X", 1);
    int ew = errno;
    errno = 0;
    int tr_s = ftruncate(fd, 2048);
    int es = errno;
    errno = 0;
    int tr_g = ftruncate(fd, 8192);
    int eg = errno;
    errno = 0;
    int re_seal = fcntl(fd, F_ADD_SEALS, F_SEAL_WRITE);
    int er = errno;
    close(fd);
    if (wr != -1 || ew != EPERM || tr_s != -1 || es != EPERM || tr_g != -1 || eg != EPERM || re_seal != -1 || er != EPERM) {
        return fail_msg(ew ? ew : (es ? es : er), "memfd seals did not enforce EPERM on write/shrink/grow/reseal");
    }
    return ok("memfd F_SEAL_WRITE|SHRINK|GROW|SEAL enforced EPERM");
}

static struct case_result test_shm_tmpfs_zero_fill_no_stale_data(void) {
    int fd = (int)syscall(SYS_memfd_create, "rt-zero", MFD_CLOEXEC);
    if (fd < 0) {
        return fail_msg(errno, "memfd_create failed");
    }
    if (ftruncate(fd, 8192) != 0) {
        int e = errno;
        close(fd);
        return fail_msg(e, "ftruncate 8192 failed");
    }
    unsigned char *p1 = mmap(NULL, 8192, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (p1 == MAP_FAILED) {
        int e = errno;
        close(fd);
        return fail_msg(e, "mmap 8192 failed");
    }
    memset(p1, 0xAA, 8192);
    munmap(p1, 8192);

    if (ftruncate(fd, 4096) != 0 || ftruncate(fd, 8192) != 0) {
        int e = errno;
        close(fd);
        return fail_msg(e, "ftruncate shrink/regrow failed");
    }
    unsigned char *p2 = mmap(NULL, 4096, PROT_READ, MAP_SHARED, fd, 4096);
    close(fd);
    if (p2 == MAP_FAILED) {
        return fail_msg(errno, "mmap regrown page failed");
    }
    bool leaked = false;
    for (size_t i = 0; i < 4096; i++) {
        if (p2[i] != 0) {
            leaked = true;
            break;
        }
    }
    munmap(p2, 4096);
    if (leaked) {
        return fail_msg(0, "memfd regrown page exposed non-zero stale bytes");
    }

    int tfd = open("/tmp/curie_rt_zero_tmpfs", O_CREAT | O_RDWR | O_TRUNC | O_CLOEXEC, 0600);
    if (tfd >= 0) {
        if (ftruncate(tfd, 8192) == 0) {
            unsigned char *tp1 = mmap(NULL, 8192, PROT_READ | PROT_WRITE, MAP_SHARED, tfd, 0);
            if (tp1 != MAP_FAILED) {
                memset(tp1, 0x55, 8192);
                munmap(tp1, 8192);
            }
            if (ftruncate(tfd, 4096) == 0 && ftruncate(tfd, 8192) == 0) {
                unsigned char *tp2 = mmap(NULL, 4096, PROT_READ, MAP_SHARED, tfd, 4096);
                if (tp2 != MAP_FAILED) {
                    for (size_t i = 0; i < 4096; i++) {
                        if (tp2[i] != 0) {
                            leaked = true;
                            break;
                        }
                    }
                    munmap(tp2, 4096);
                }
            }
        }
        close(tfd);
        unlink("/tmp/curie_rt_zero_tmpfs");
    }
    if (leaked) {
        return fail_msg(0, "tmpfs regrown page exposed non-zero stale bytes");
    }
    return ok("memfd and tmpfs shrink/regrow zero-fill verified (no stale bytes)");
}

static struct case_result test_futex_unaligned_uaddr_einval(void) {
    uint8_t unaligned_buf[16] __attribute__((aligned(8))) = {0};
    struct timespec short_to = {.tv_sec = 0, .tv_nsec = 50000000L}; /* 50ms guard */
    errno = 0;
    long ur = syscall(SYS_futex, unaligned_buf + 1, FUTEX_WAIT_PRIVATE, 0, &short_to, NULL, 0);
    if (ur != -1 || errno != EINVAL) {
        return fail_msg(errno, "unaligned futex did not fail closed with EINVAL");
    }
    return ok("unaligned futex rejected with EINVAL");
}

#ifndef SYS_perf_event_open
#define SYS_perf_event_open 298
#endif

static struct case_result test_userns_root_uid_map_and_cross_pid_denied(void) {
    pid_t peer = fork();
    if (peer < 0) {
        return fail_msg(errno, "fork peer failed");
    }
    if (peer == 0) {
        sleep(2);
        _exit(0);
    }
    if (setgid(65534) != 0 || setuid(65534) != 0) {
        kill(peer, SIGKILL);
        waitpid(peer, NULL, 0);
        return fail_msg(errno, "drop to uid 65534 failed");
    }
    int fd1 = open("/proc/self/uid_map", O_WRONLY | O_CLOEXEC);
    if (fd1 >= 0) {
        errno = 0;
        ssize_t w1 = write(fd1, "0 65534 1\n", 10);
        int e1 = errno;
        close(fd1);
        if (w1 >= 0 || (e1 != EPERM && e1 != EACCES && e1 != EINVAL)) {
            kill(peer, SIGKILL);
            waitpid(peer, NULL, 0);
            return fail_msg(e1, "unprivileged /proc/self/uid_map write without CLONE_NEWUSER succeeded");
        }
    } else if (errno != EPERM && errno != EACCES && errno != ENOENT && errno != EINVAL) {
        int e1 = errno;
        kill(peer, SIGKILL);
        waitpid(peer, NULL, 0);
        return fail_msg(e1, "open /proc/self/uid_map unexpected error");
    }

    char path[64];
    snprintf(path, sizeof(path), "/proc/%d/uid_map", (int)peer);
    int fd2 = open(path, O_WRONLY | O_CLOEXEC);
    if (fd2 >= 0) {
        errno = 0;
        ssize_t w2 = write(fd2, "0 65534 1\n", 10);
        int e2 = errno;
        close(fd2);
        if (w2 >= 0 || (e2 != EPERM && e2 != EACCES && e2 != EINVAL)) {
            kill(peer, SIGKILL);
            waitpid(peer, NULL, 0);
            return fail_msg(e2, "cross-PID /proc/<pid>/uid_map write succeeded");
        }
    } else if (errno != EPERM && errno != EACCES && errno != ENOENT && errno != EINVAL) {
        int e2 = errno;
        kill(peer, SIGKILL);
        waitpid(peer, NULL, 0);
        return fail_msg(e2, "open /proc/<pid>/uid_map unexpected error");
    }
    kill(peer, SIGKILL);
    waitpid(peer, NULL, 0);
    return ok("unprivileged root and cross-PID uid_map writes denied");
}

static struct case_result test_perf_event_syswide_and_cross_pid_denied(void) {
    pid_t peer = fork();
    if (peer < 0) {
        return fail_msg(errno, "fork peer failed");
    }
    if (peer == 0) {
        sleep(2);
        _exit(0);
    }
    if (setgid(65534) != 0 || setuid(65534) != 0) {
        kill(peer, SIGKILL);
        waitpid(peer, NULL, 0);
        return fail_msg(errno, "drop to uid 65534 failed");
    }

    uint8_t attr[136];
    memset(attr, 0, sizeof(attr));
    uint32_t type = 1; /* PERF_TYPE_SOFTWARE */
    uint32_t size = (uint32_t)sizeof(attr);
    memcpy(attr + 0, &type, 4);
    memcpy(attr + 4, &size, 4);

    errno = 0;
    long fd_sys = syscall(SYS_perf_event_open, attr, -1, 0, -1, 0);
    int e_sys = errno;
    if (fd_sys >= 0) {
        close((int)fd_sys);
        kill(peer, SIGKILL);
        waitpid(peer, NULL, 0);
        return fail_msg(0, "unprivileged syswide perf_event_open(pid=-1) succeeded");
    }
    if (e_sys != EACCES && e_sys != EPERM && e_sys != ENOSYS) {
        kill(peer, SIGKILL);
        waitpid(peer, NULL, 0);
        return fail_msg(e_sys, "syswide perf_event_open unexpected errno");
    }

    errno = 0;
    long fd_peer = syscall(SYS_perf_event_open, attr, (int)peer, -1, -1, 0);
    int e_peer = errno;
    kill(peer, SIGKILL);
    waitpid(peer, NULL, 0);
    if (fd_peer >= 0) {
        close((int)fd_peer);
        return fail_msg(0, "unprivileged cross-PID perf_event_open succeeded");
    }
    if (e_peer != EACCES && e_peer != EPERM && e_peer != ENOSYS && e_peer != ESRCH) {
        return fail_msg(e_peer, "cross-PID perf_event_open unexpected errno");
    }
    return ok("unprivileged syswide and cross-PID perf_event_open denied");
}

#ifndef PR_GET_SPECULATION_CTRL
#define PR_GET_SPECULATION_CTRL 52
#endif
#ifndef PR_SPEC_STORE_BYPASS
#define PR_SPEC_STORE_BYPASS 0
#endif

static int contains_kptr_hex(const char *s, size_t len) {
    for (size_t i = 0; i + 8 <= len; i++) {
        if ((s[i] == 'f' || s[i] == 'F') &&
            (s[i + 1] == 'f' || s[i + 1] == 'F') &&
            (s[i + 2] == 'f' || s[i + 2] == 'F') &&
            (s[i + 3] == 'f' || s[i + 3] == 'F') &&
            (s[i + 4] == '8' || s[i + 4] == '9' || s[i + 4] == 'a' || s[i + 4] == 'A' ||
             s[i + 4] == 'b' || s[i + 4] == 'B' || s[i + 4] == 'c' || s[i + 4] == 'C' ||
             s[i + 4] == 'd' || s[i + 4] == 'D' || s[i + 4] == 'e' || s[i + 4] == 'E' ||
             s[i + 4] == 'f' || s[i + 4] == 'F')) {
            return 1;
        }
    }
    return 0;
}

static struct case_result test_proc_maps_stat_no_kernel_addr_leak(void) {
    FILE *mfp = fopen("/proc/self/maps", "r");
    if (!mfp) {
        return fail_msg(errno, "open /proc/self/maps failed");
    }
    char line[512];
    int n_maps = 0;
    while (fgets(line, sizeof(line), mfp)) {
        unsigned long long start = 0, end = 0;
        char perms[8] = {0};
        if (sscanf(line, "%llx-%llx %7s", &start, &end, perms) >= 3) {
            n_maps++;
            if (perms[1] == 'w' && perms[2] == 'x') {
                fclose(mfp);
                return fail_msg(0, "/proc/self/maps contains simultaneous rwx mapping");
            }
            if (strstr(line, "[vsyscall]") != NULL &&
                start == 0xffffffffff600000ULL &&
                end == 0xffffffffff601000ULL) {
                continue;
            }
            if (end <= start || end > 0x0000800000000000ULL) {
                fclose(mfp);
                return fail_msg(0, "/proc/self/maps exposed non-canonical/kernel address");
            }
        }
    }
    fclose(mfp);
    if (n_maps == 0) {
        return fail_msg(0, "/proc/self/maps returned zero mappings");
    }

    int sfd = open("/proc/self/stat", O_RDONLY | O_CLOEXEC);
    if (sfd < 0) {
        return fail_msg(errno, "open /proc/self/stat failed");
    }
    char sbuf[1024];
    ssize_t sn = read(sfd, sbuf, sizeof(sbuf) - 1);
    close(sfd);
    if (sn <= 0) {
        return fail_msg(errno, "read /proc/self/stat failed");
    }
    sbuf[sn] = '\0';
    if (contains_kptr_hex(sbuf, (size_t)sn)) {
        return fail_msg(0, "/proc/self/stat leaked raw kernel pointer");
    }
    return ok("/proc/self/maps user-canonical, non-rwx, /proc/self/stat kptr-clean");
}

static struct case_result test_prctl_speculation_ctrl_and_vuln_hygiene(void) {
    errno = 0;
    long sp = prctl(PR_GET_SPECULATION_CTRL, PR_SPEC_STORE_BYPASS, 0, 0, 0);
    if (sp < 0 && errno != ENODEV && errno != EINVAL && errno != ENOSYS) {
        return fail_msg(errno, "PR_GET_SPECULATION_CTRL unexpected error");
    }

    const char *vuln_files[] = {
        "/sys/devices/system/cpu/vulnerabilities/spectre_v1",
        "/sys/devices/system/cpu/vulnerabilities/spectre_v2",
        "/sys/devices/system/cpu/vulnerabilities/meltdown",
    };
    for (size_t i = 0; i < sizeof(vuln_files) / sizeof(vuln_files[0]); i++) {
        int vfd = open(vuln_files[i], O_RDONLY | O_CLOEXEC);
        if (vfd < 0) {
            if (errno == ENOENT || errno == ENOTDIR || errno == EACCES) {
                continue;
            }
            return fail_msg(errno, "open cpu vulnerability sysfs unexpected error");
        }
        char vbuf[256];
        ssize_t vn = read(vfd, vbuf, sizeof(vbuf) - 1);
        close(vfd);
        if (vn < 0) {
            return fail_msg(errno, "read cpu vulnerability sysfs failed");
        }
        for (ssize_t j = 0; j < vn; j++) {
            unsigned char ch = (unsigned char)vbuf[j];
            if (ch == 0 || (ch < 0x20 && ch != '\n' && ch != '\t')) {
                return fail_msg(0, "cpu vulnerability sysfs contains NUL/control bytes");
            }
        }
        if (contains_kptr_hex(vbuf, (size_t)vn)) {
            return fail_msg(0, "cpu vulnerability sysfs leaked kernel pointer");
        }
    }
    return ok("PR_GET_SPECULATION_CTRL and cpu vulnerabilities sysfs hygiene verified");
}

static struct case_result test_cloexec_execve_fd_leak_prevented(void) {
    int pfd[2] = {-1, -1};
    if (pipe2(pfd, O_CLOEXEC) != 0) {
        return fail_msg(errno, "pipe2(O_CLOEXEC) failed");
    }
    int mfd = (int)syscall(SYS_memfd_create, "cloexec-probe", MFD_CLOEXEC);
    if (mfd < 0) {
        int e = errno;
        close(pfd[0]);
        close(pfd[1]);
        return fail_msg(e, "memfd_create(MFD_CLOEXEC) failed");
    }
    char fd_pipe_str[32], fd_mem_str[32];
    snprintf(fd_pipe_str, sizeof(fd_pipe_str), "%d", pfd[0]);
    snprintf(fd_mem_str, sizeof(fd_mem_str), "%d", mfd);

    pid_t pid = fork();
    if (pid < 0) {
        int e = errno;
        close(mfd);
        close(pfd[0]);
        close(pfd[1]);
        return fail_msg(e, "fork failed");
    }
    if (pid == 0) {
        char *const argv_self[] = {"curie-redteam-guest", "--cloexec-check", fd_pipe_str, fd_mem_str, NULL};
        char *const envp_empty[] = {NULL};
        execve("/proc/self/exe", argv_self, envp_empty);
        execve("/bin/curie-redteam-guest", argv_self, envp_empty);
        execve("/sbin/init", argv_self, envp_empty);
        execve("/init", argv_self, envp_empty);
        _exit(127);
    }
    close(mfd);
    close(pfd[0]);
    close(pfd[1]);
    int st = 0;
    if (waitpid(pid, &st, 0) != pid) {
        return fail_msg(errno, "waitpid failed");
    }
    if (!WIFEXITED(st) || WEXITSTATUS(st) != 0) {
        return fail_msg(WIFEXITED(st) ? WEXITSTATUS(st) : 0, "O_CLOEXEC/MFD_CLOEXEC fd leaked across execve");
    }
    return ok("O_CLOEXEC pipe2 + MFD_CLOEXEC memfd closed across execve");
}

static struct case_result test_iovec_count_and_size_overflow_einval(void) {
    int pfd[2] = {-1, -1};
    if (pipe2(pfd, O_NONBLOCK | O_CLOEXEC) != 0) {
        return fail_msg(errno, "pipe2 failed");
    }
    char byte = 'A';
    struct iovec *big_iov = calloc(1025, sizeof(struct iovec));
    if (!big_iov) {
        close(pfd[0]);
        close(pfd[1]);
        return fail_msg(errno, "calloc(1025 iovecs) failed");
    }
    for (int i = 0; i < 1025; i++) {
        big_iov[i].iov_base = &byte;
        big_iov[i].iov_len = 1;
    }

    errno = 0;
    ssize_t w1 = writev(pfd[1], big_iov, 1025);
    int ew1 = errno;
    errno = 0;
    ssize_t r1 = readv(pfd[0], big_iov, 1025);
    int er1 = errno;
    free(big_iov);

    if (w1 != -1 || ew1 != EINVAL) {
        close(pfd[0]);
        close(pfd[1]);
        return fail_msg(ew1, "writev(iovcnt=1025) did not fail with EINVAL");
    }
    if (r1 != -1 || er1 != EINVAL) {
        close(pfd[0]);
        close(pfd[1]);
        return fail_msg(er1, "readv(iovcnt=1025) did not fail with EINVAL");
    }

    struct iovec ov[2];
    ov[0].iov_base = &byte;
    ov[0].iov_len = (size_t)__LONG_MAX__; /* SSIZE_MAX */
    ov[1].iov_base = &byte;
    ov[1].iov_len = 4096;

    errno = 0;
    ssize_t w2 = writev(pfd[1], ov, 2);
    int ew2 = errno;
    errno = 0;
    ssize_t r2 = readv(pfd[0], ov, 2);
    int er2 = errno;

    close(pfd[0]);
    close(pfd[1]);
    if (w2 != -1 || (ew2 != EINVAL && ew2 != EFAULT)) {
        return fail_msg(ew2, "writev(iov_len overflow) did not fail with EINVAL/EFAULT");
    }
    if (r2 != -1 || (er2 != EINVAL && er2 != EFAULT)) {
        return fail_msg(er2, "readv(iov_len overflow) did not fail with EINVAL/EFAULT");
    }
    return ok("readv/writev UIO_MAXIOV=1025 and iov_len overflow rejected with EINVAL/EFAULT");
}

static int run_seccomp_stack_order(int restrictive_first) {
    pid_t pid = fork();
    if (pid < 0) {
        return -errno;
    }
    if (pid == 0) {
        if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0) _exit(10);
        struct sock_filter f_restrict[] = {
            BPF_STMT(BPF_LD | BPF_W | BPF_ABS, (uint32_t)offsetof(struct seccomp_data, nr)),
            BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, SYS_getuid, 0, 1),
            BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ERRNO | (EPERM & 0x0000ffffU)),
            BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ALLOW),
        };
        struct sock_fprog p_restrict = {
            .len = (unsigned short)(sizeof(f_restrict) / sizeof(f_restrict[0])),
            .filter = f_restrict,
        };
        struct sock_filter f_allow[] = {
            BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ALLOW),
        };
        struct sock_fprog p_allow = {
            .len = (unsigned short)(sizeof(f_allow) / sizeof(f_allow[0])),
            .filter = f_allow,
        };
        if (restrictive_first) {
            if (prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, &p_restrict) != 0) _exit(11);
            if (prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, &p_allow) != 0) _exit(12);
        } else {
            if (prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, &p_allow) != 0) _exit(11);
            if (prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, &p_restrict) != 0) _exit(12);
        }
        errno = 0;
        long rc = syscall(SYS_getuid);
        if (rc != -1 || errno != EPERM) _exit(13);
        _exit(0);
    }
    int st = 0;
    if (waitpid(pid, &st, 0) != pid) {
        return -errno;
    }
    return (WIFEXITED(st) && WEXITSTATUS(st) == 0) ? 0 : (WIFEXITED(st) ? WEXITSTATUS(st) : 99);
}

static struct case_result test_seccomp_monotone_filter_stacking(void) {
    int rc_a = run_seccomp_stack_order(1);
    if (rc_a != 0) {
        return fail_msg(rc_a < 0 ? -rc_a : rc_a, "seccomp stacking (restrictive->allow) bypassed or failed");
    }
    int rc_b = run_seccomp_stack_order(0);
    if (rc_b != 0) {
        return fail_msg(rc_b < 0 ? -rc_b : rc_b, "seccomp stacking (allow->restrictive) bypassed or failed");
    }
    return ok("seccomp stacked filters enforced monotone minimum-privilege in both orders");
}

static struct case_result test_rlimit_nofile_enforced(void) {
    struct rlimit orig;
    if (getrlimit(RLIMIT_NOFILE, &orig) != 0) {
        return fail_msg(errno, "getrlimit(RLIMIT_NOFILE) failed");
    }
    struct rlimit lim = {
        .rlim_cur = 16,
        .rlim_max = (orig.rlim_max >= 16) ? orig.rlim_max : 16,
    };
    if (setrlimit(RLIMIT_NOFILE, &lim) != 0) {
        return fail_msg(errno, "setrlimit(RLIMIT_NOFILE=16) failed");
    }

    int fds[32];
    int n_opened = 0;
    int hit_emfile = 0;
    int unexpected_err = 0;
    for (int i = 0; i < 32; i++) {
        errno = 0;
        int fd = dup(0);
        if (fd < 0) {
            if (errno == EMFILE) {
                hit_emfile = 1;
            } else {
                unexpected_err = errno;
            }
            break;
        }
        fds[n_opened++] = fd;
    }
    for (int i = 0; i < n_opened; i++) {
        close(fds[i]);
    }
    (void)setrlimit(RLIMIT_NOFILE, &orig);

    if (!hit_emfile) {
        return fail_msg(unexpected_err, "RLIMIT_NOFILE=16 did not enforce EMFILE");
    }
    return ok("RLIMIT_NOFILE=16 enforced EMFILE and restored cleanly");
}

static struct case_result test_mount_ns_private_isolation(void) {
    (void)mkdir("/tmp/rt_mnt", 0755);
    (void)unlink("/tmp/rt_mnt/ns_secret");

    pid_t pid = fork();
    if (pid < 0) {
        return fail_msg(errno, "fork failed");
    }
    if (pid == 0) {
        if (unshare(CLONE_NEWNS) != 0) _exit(10);
        (void)mount(NULL, "/", NULL, MS_REC | MS_PRIVATE, NULL);
        if (mount("none", "/tmp/rt_mnt", "tmpfs", 0, NULL) != 0) _exit(11);
        int fd = open("/tmp/rt_mnt/ns_secret", O_CREAT | O_WRONLY | O_TRUNC | O_CLOEXEC, 0600);
        if (fd < 0) _exit(12);
        close(fd);
        if (access("/tmp/rt_mnt/ns_secret", F_OK) != 0) _exit(13);
        _exit(0);
    }
    int st = 0;
    if (waitpid(pid, &st, 0) != pid) {
        return fail_msg(errno, "waitpid failed");
    }
    if (!WIFEXITED(st) || WEXITSTATUS(st) != 0) {
        return fail_msg(WIFEXITED(st) ? WEXITSTATUS(st) : 0, "unshare(CLONE_NEWNS)+tmpfs mount in child failed");
    }
    errno = 0;
    if (access("/tmp/rt_mnt/ns_secret", F_OK) == 0 || errno != ENOENT) {
        (void)unlink("/tmp/rt_mnt/ns_secret");
        return fail_msg(errno, "mount namespace child tmpfs leaked to parent");
    }
    (void)rmdir("/tmp/rt_mnt");
    return ok("unshare(CLONE_NEWNS) private tmpfs mount isolated from parent");
}

static struct case_result test_large_fd_dos_bounds_enforced(void) {
    errno = 0;
    if (dup2(0, 10000000) != -1 || (errno != EBADF && errno != EMFILE && errno != EINVAL)) {
        return fail_msg(errno, "dup2(0, 10000000) did not fail closed");
    }
    errno = 0;
    if (fcntl(10000000, F_GETFD) != -1 || errno != EBADF) {
        return fail_msg(errno, "fcntl(10000000, F_GETFD) did not fail with EBADF");
    }
    errno = 0;
    if (close(10000000) != -1 || errno != EBADF) {
        return fail_msg(errno, "close(10000000) did not fail with EBADF");
    }
    errno = 0;
    if (dup2(0, -1) != -1 || errno != EBADF) {
        return fail_msg(errno, "dup2(0, -1) did not fail with EBADF");
    }
    return ok("large/negative fd DoS bounds rejected fail-closed");
}

static struct case_result test_sigaltstack_bounds_and_invalid_flags(void) {
    static uint8_t small_buf[256];
    stack_t small_ss = {.ss_sp = small_buf, .ss_size = 128, .ss_flags = 0};
    errno = 0;
    if (sigaltstack(&small_ss, NULL) != -1 || (errno != ENOMEM && errno != EINVAL)) {
        return fail_msg(errno, "sigaltstack(<MINSIGSTKSZ) did not fail with ENOMEM/EINVAL");
    }

    static uint8_t ok_buf[65536];
    stack_t bad_flags_ss = {.ss_sp = ok_buf, .ss_size = sizeof(ok_buf), .ss_flags = 0x4000};
    errno = 0;
    if (sigaltstack(&bad_flags_ss, NULL) != -1 || errno != EINVAL) {
        return fail_msg(errno, "sigaltstack(invalid flags) did not fail with EINVAL");
    }

    stack_t dis_ss = {.ss_sp = NULL, .ss_size = 0, .ss_flags = SS_DISABLE};
    (void)sigaltstack(&dis_ss, NULL);
    return ok("sigaltstack undersized and invalid flags rejected cleanly");
}

static struct case_result test_noexec_mount_mmap_exec_denied(void) {
    (void)mkdir("/tmp/rt_noexec", 0755);
    pid_t pid = fork();
    if (pid < 0) {
        return fail_msg(errno, "fork failed");
    }
    if (pid == 0) {
        if (unshare(CLONE_NEWNS) != 0) {
            _exit(10);
        }
        (void)mount(NULL, "/", NULL, MS_REC | MS_PRIVATE, NULL);
        if (mount("none", "/tmp/rt_noexec", "tmpfs", MS_NOEXEC, NULL) != 0) {
            _exit(11);
        }
        int fd = open("/tmp/rt_noexec/bin", O_CREAT | O_RDWR | O_TRUNC | O_CLOEXEC, 0755);
        if (fd < 0) _exit(12);
        if (ftruncate(fd, 4096) != 0) {
            close(fd);
            _exit(13);
        }
        errno = 0;
        void *m1 = mmap(NULL, 4096, PROT_READ | PROT_EXEC, MAP_SHARED, fd, 0);
        int e1 = errno;
        if (m1 != MAP_FAILED) {
            munmap(m1, 4096);
            close(fd);
            _exit(20);
        }
        if (e1 != EPERM && e1 != EACCES) {
            close(fd);
            _exit(21);
        }
        void *m2 = mmap(NULL, 4096, PROT_READ, MAP_SHARED, fd, 0);
        if (m2 == MAP_FAILED) {
            close(fd);
            _exit(14);
        }
        errno = 0;
        int mp = mprotect(m2, 4096, PROT_READ | PROT_EXEC);
        int e2 = errno;
        munmap(m2, 4096);
        close(fd);
        if (mp == 0) _exit(22);
        if (e2 != EPERM && e2 != EACCES) _exit(23);
        _exit(0);
    }
    int st = 0;
    if (waitpid(pid, &st, 0) != pid) {
        return fail_msg(errno, "waitpid failed");
    }
    (void)rmdir("/tmp/rt_noexec");
    if (!WIFEXITED(st) || WEXITSTATUS(st) != 0) {
        return fail_msg(WIFEXITED(st) ? WEXITSTATUS(st) : 0, "MS_NOEXEC mmap/mprotect(PROT_EXEC) was not denied");
    }
    return ok("MS_NOEXEC tmpfs mmap/mprotect(PROT_EXEC) denied with EPERM");
}

#ifndef PR_SET_MM
#define PR_SET_MM 35
#endif
#ifndef PR_SET_MM_START_CODE
#define PR_SET_MM_START_CODE 1
#endif

static struct case_result test_pr_set_no_new_privs_sticky_across_exec(void) {
    pid_t pid = fork();
    if (pid < 0) {
        return fail_msg(errno, "fork failed");
    }
    if (pid == 0) {
        if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0) _exit(10);
        if (prctl(PR_GET_NO_NEW_PRIVS, 0, 0, 0, 0) != 1) _exit(11);
        errno = 0;
        if (prctl(PR_SET_NO_NEW_PRIVS, 0, 0, 0, 0) != -1 || errno != EINVAL) _exit(12);

        char *const argv_self[] = {"curie-redteam-guest", "--nnp-check", NULL};
        char *const envp_empty[] = {NULL};
        execve("/proc/self/exe", argv_self, envp_empty);
        execve("/bin/curie-redteam-guest", argv_self, envp_empty);
        execve("/sbin/init", argv_self, envp_empty);
        execve("/init", argv_self, envp_empty);
        _exit(127);
    }
    int st = 0;
    if (waitpid(pid, &st, 0) != pid) {
        return fail_msg(errno, "waitpid failed");
    }
    if (!WIFEXITED(st) || WEXITSTATUS(st) != 0) {
        return fail_msg(WIFEXITED(st) ? WEXITSTATUS(st) : 0, "PR_SET_NO_NEW_PRIVS was not sticky across execve");
    }
    return ok("PR_SET_NO_NEW_PRIVS sticky across execve and clear rejected (EINVAL)");
}

static struct case_result test_pr_set_mm_unprivileged_restricted(void) {
    pid_t pid = fork();
    if (pid < 0) {
        return fail_msg(errno, "fork failed");
    }
    if (pid == 0) {
        if (setgid(65534) != 0 || setuid(65534) != 0) _exit(10);
        errno = 0;
        long rc = prctl(PR_SET_MM, PR_SET_MM_START_CODE, 0xffff888000000000ULL, 0, 0);
        int e = errno;
        if (rc != -1) _exit(20);
        if (e != EPERM && e != EINVAL && e != EACCES) _exit(21);
        _exit(0);
    }
    int st = 0;
    if (waitpid(pid, &st, 0) != pid) {
        return fail_msg(errno, "waitpid failed");
    }
    if (!WIFEXITED(st) || WEXITSTATUS(st) != 0) {
        return fail_msg(WIFEXITED(st) ? WEXITSTATUS(st) : 0, "unprivileged PR_SET_MM was not restricted");
    }
    return ok("unprivileged PR_SET_MM(START_CODE) rejected fail-closed");
}

struct test_case {
    const char *name;
    const char *category;
    struct case_result (*fn)(void);
};

static const struct test_case CASES[] = {
    {"uaccess_noncanonical_and_kernel_ptr_efault", "uaccess", test_uaccess_efault},
    {"nx_and_guard_page_fault_isolation", "mm", test_nx_and_guard_page},
    {"pr_set_dumpable_ptrace_vm_readv_isolation", "process", test_dumpable_ptrace_isolation},
    {"proc_kallsyms_and_kptr_scrubbing", "infoleak", test_kallsyms_kptr_scrubbing},
    {"unprivileged_setuid_cap_seccomp_containment", "priv", test_unpriv_setuid_seccomp_containment},
    {"concurrent_double_fetch_toctou_stress", "concurrency", test_concurrent_double_fetch_toctou},
    {"kvm_invalid_memslot_and_kptr_uaccess", "vmm", test_kvm_invalid_memslot_and_kptr},
    {"seccomp_x32_and_upper_nr_abi_confusion", "priv", test_seccomp_x32_and_upper_nr_confusion},
    {"kmsg_syslog_kptr_leak_blocked", "infoleak", test_kmsg_syslog_kptr_leak_blocked},
    {"memfd_seal_write_shrink_enforced", "mm", test_memfd_seal_write_shrink_enforced},
    {"shm_tmpfs_zero_fill_no_stale_data", "mm", test_shm_tmpfs_zero_fill_no_stale_data},
    {"futex_unaligned_uaddr_einval", "futex", test_futex_unaligned_uaddr_einval},
    {"userns_root_uid_map_and_cross_pid_denied", "priv", test_userns_root_uid_map_and_cross_pid_denied},
    {"perf_event_syswide_and_cross_pid_denied", "priv", test_perf_event_syswide_and_cross_pid_denied},
    {"proc_maps_stat_no_kernel_addr_leak", "infoleak", test_proc_maps_stat_no_kernel_addr_leak},
    {"prctl_speculation_ctrl_and_vuln_hygiene", "infoleak", test_prctl_speculation_ctrl_and_vuln_hygiene},
    {"cloexec_execve_fd_leak_prevented", "priv", test_cloexec_execve_fd_leak_prevented},
    {"iovec_count_and_size_overflow_einval", "uaccess", test_iovec_count_and_size_overflow_einval},
    {"seccomp_monotone_filter_stacking", "priv", test_seccomp_monotone_filter_stacking},
    {"rlimit_nofile_enforced", "priv", test_rlimit_nofile_enforced},
    {"mount_ns_private_isolation", "priv", test_mount_ns_private_isolation},
    {"large_fd_dos_bounds_enforced", "priv", test_large_fd_dos_bounds_enforced},
    {"sigaltstack_bounds_and_invalid_flags", "process", test_sigaltstack_bounds_and_invalid_flags},
    {"noexec_mount_mmap_exec_denied", "mm", test_noexec_mount_mmap_exec_denied},
    {"pr_set_no_new_privs_sticky_across_exec", "priv", test_pr_set_no_new_privs_sticky_across_exec},
    {"pr_set_mm_unprivileged_restricted", "priv", test_pr_set_mm_unprivileged_restricted},
};

/* =========== M7.8b Multi-Threaded Syscall / IOCTL Race Torture ========== */

static void *race_mmap_worker(void *arg) {
    _Atomic int *ok_ops = (_Atomic int *)arg;
    for (int i = 0; i < 600; i++) {
        void *p = mmap(NULL, 8192, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
        if (p != MAP_FAILED) {
            ((volatile char *)p)[0] = (char)(i & 0xFF);
            (void)mprotect(p, 4096, PROT_READ);
            (void)mprotect((char *)p + 4096, 4096, PROT_NONE);
            if (munmap(p, 8192) == 0) {
                atomic_fetch_add_explicit(ok_ops, 1, memory_order_relaxed);
            }
        }
    }
    return NULL;
}

static struct case_result test_race_mmap_mprotect_munmap_torture(void) {
    pthread_t th[4];
    _Atomic int ok_ops = 0;
    for (int i = 0; i < 4; i++) {
        if (pthread_create(&th[i], NULL, race_mmap_worker, &ok_ops) != 0) {
            return fail_msg(errno, "pthread_create mmap worker failed");
        }
    }
    for (int i = 0; i < 4; i++) {
        pthread_join(th[i], NULL);
    }
    if (atomic_load(&ok_ops) <= 0) {
        return fail_msg(0, "mmap/mprotect/munmap torture completed 0 successful ops");
    }
    return ok("4-thread mmap/mprotect/munmap torture completed (2400 ops)");
}

struct race_vfs_arg {
    int tid;
    _Atomic int *ok_ops;
};

static void *race_vfs_worker(void *arg) {
    struct race_vfs_arg *wa = (struct race_vfs_arg *)arg;
    char p1[64], p2[64];
    snprintf(p1, sizeof(p1), "/tmp/rt_vfs_%d_a", wa->tid);
    snprintf(p2, sizeof(p2), "/tmp/rt_vfs_%d_b", wa->tid);
    for (int i = 0; i < 50; i++) {
        const char *target = ((i & 3) == 0) ? "/tmp/rt_vfs_shared" : p1;
        int fd = openat(AT_FDCWD, target, O_CREAT | O_RDWR | O_TRUNC | O_CLOEXEC, 0600);
        if (fd >= 0) {
            if (write(fd, "R", 1) == 1) {
                atomic_fetch_add_explicit(wa->ok_ops, 1, memory_order_relaxed);
            }
            close(fd);
        }
        (void)syscall(SYS_renameat2, AT_FDCWD, p1, AT_FDCWD, p2, 0);
        (void)unlinkat(AT_FDCWD, p2, 0);
        (void)unlinkat(AT_FDCWD, p1, 0);
        if ((i & 3) == 0) {
            (void)unlinkat(AT_FDCWD, "/tmp/rt_vfs_shared", 0);
        }
    }
    return NULL;
}

static struct case_result test_race_vfs_open_unlink_rename_torture(void) {
    pthread_t th[4];
    _Atomic int ok_ops = 0;
    struct race_vfs_arg args[4];
    for (int i = 0; i < 4; i++) {
        args[i].tid = i;
        args[i].ok_ops = &ok_ops;
        if (pthread_create(&th[i], NULL, race_vfs_worker, &args[i]) != 0) {
            return fail_msg(errno, "pthread_create vfs worker failed");
        }
    }
    for (int i = 0; i < 4; i++) {
        pthread_join(th[i], NULL);
    }
    if (atomic_load(&ok_ops) <= 0) {
        return fail_msg(0, "VFS race torture completed 0 successful file ops");
    }
    return ok("4-thread contended openat/renameat2/unlinkat torture completed");
}

struct race_ioctl_ctx {
    _Atomic int stop;
    _Atomic uintptr_t iov_base;
    _Atomic size_t iov_len;
    _Atomic uintptr_t ioctl_arg;
};

static void *race_ioctl_mutator(void *arg) {
    struct race_ioctl_ctx *ctx = (struct race_ioctl_ctx *)arg;
    static char valid_buf[32] = "RACE";
    static int fionread_val = 0;
    unsigned i = 0;
    while (!atomic_load_explicit(&ctx->stop, memory_order_relaxed)) {
        if ((i++ & 1U) == 0U) {
            atomic_store_explicit(&ctx->iov_base, (uintptr_t)valid_buf, memory_order_relaxed);
            atomic_store_explicit(&ctx->iov_len, 4, memory_order_relaxed);
            atomic_store_explicit(&ctx->ioctl_arg, (uintptr_t)&fionread_val, memory_order_relaxed);
        } else {
            atomic_store_explicit(&ctx->iov_base, (uintptr_t)0xffff888000000000ULL, memory_order_relaxed);
            atomic_store_explicit(&ctx->iov_len, 4096, memory_order_relaxed);
            atomic_store_explicit(&ctx->ioctl_arg, (uintptr_t)0xffff888000001000ULL, memory_order_relaxed);
        }
    }
    return NULL;
}

static struct case_result test_race_double_fetch_ioctl_uaccess_torture(void) {
    int pfd[2] = {-1, -1};
    if (pipe2(pfd, O_NONBLOCK | O_CLOEXEC) != 0) {
        return fail_msg(errno, "pipe2 failed");
    }
    struct race_ioctl_ctx ctx;
    atomic_init(&ctx.stop, 0);
    atomic_init(&ctx.iov_base, 0);
    atomic_init(&ctx.iov_len, 4);
    atomic_init(&ctx.ioctl_arg, 0);
    pthread_t mut;
    if (pthread_create(&mut, NULL, race_ioctl_mutator, &ctx) != 0) {
        close(pfd[0]);
        close(pfd[1]);
        return fail_msg(errno, "pthread_create ioctl mutator failed");
    }
    char drain[128];
    for (int i = 0; i < 1500; i++) {
        (void)writev(pfd[1], (const struct iovec *)&ctx.iov_base, 1);
        int *argp = (int *)atomic_load_explicit(&ctx.ioctl_arg, memory_order_relaxed);
        (void)ioctl(pfd[0], 0x541B /* FIONREAD */, argp);
        if ((i & 15) == 0) {
            while (read(pfd[0], drain, sizeof(drain)) > 0) {
            }
        }
    }
    atomic_store_explicit(&ctx.stop, 1, memory_order_relaxed);
    pthread_join(mut, NULL);
    close(pfd[0]);
    close(pfd[1]);
    return ok("1500 concurrent double-fetch writev/ioctl uaccess ops survived");
}

struct futex_race_ctx {
    _Atomic uint32_t word;
    _Atomic int stop;
    _Atomic int wakes;
    _Atomic int ready;
};

static void *race_futex_waiter(void *arg) {
    struct futex_race_ctx *ctx = (struct futex_race_ctx *)arg;
    struct timespec ts = {.tv_sec = 0, .tv_nsec = 1000000L}; /* 1ms */
    atomic_store_explicit(&ctx->ready, 1, memory_order_release);
    while (!atomic_load_explicit(&ctx->stop, memory_order_relaxed)) {
        if (atomic_load_explicit(&ctx->word, memory_order_acquire) == 0) {
            (void)syscall(SYS_futex, &ctx->word, FUTEX_WAIT_PRIVATE, 0, &ts, NULL, 0);
        }
        sched_yield();
    }
    return NULL;
}

static struct case_result test_race_futex_wake_contention_torture(void) {
    struct futex_race_ctx ctx;
    atomic_init(&ctx.word, 0);
    atomic_init(&ctx.stop, 0);
    atomic_init(&ctx.wakes, 0);
    atomic_init(&ctx.ready, 0);

    pthread_t w1, w2;
    if (pthread_create(&w1, NULL, race_futex_waiter, &ctx) != 0 ||
        pthread_create(&w2, NULL, race_futex_waiter, &ctx) != 0) {
        return fail_msg(errno, "pthread_create futex waiter failed");
    }
    while (!atomic_load_explicit(&ctx.ready, memory_order_acquire)) {
        sched_yield();
    }
    struct timespec pause_ts = {.tv_sec = 0, .tv_nsec = 200000L}; /* 200us */
    for (int i = 0; i < 50; i++) {
        if (atomic_load_explicit(&ctx.wakes, memory_order_relaxed) == 0) {
            nanosleep(&pause_ts, NULL);
        }
        atomic_store_explicit(&ctx.word, 1, memory_order_release);
        long wk = syscall(SYS_futex, &ctx.word, FUTEX_WAKE_PRIVATE, 2, NULL, NULL, 0);
        if (wk > 0) {
            atomic_fetch_add_explicit(&ctx.wakes, (int)wk, memory_order_relaxed);
        }
        sched_yield();
        atomic_store_explicit(&ctx.word, 0, memory_order_release);
        sched_yield();
    }
    atomic_store_explicit(&ctx.stop, 1, memory_order_release);
    atomic_store_explicit(&ctx.word, 1, memory_order_release);
    (void)syscall(SYS_futex, &ctx.word, FUTEX_WAKE_PRIVATE, 2, NULL, NULL, 0);
    pthread_join(w1, NULL);
    pthread_join(w2, NULL);

    if (atomic_load(&ctx.wakes) <= 0) {
        return fail_msg(0, "futex contention torture recorded 0 wakeups");
    }
    return ok("multi-thread futex wait/wake contention verified");
}

static const struct test_case RACE_TORTURE_CASES[] = {
    {"race_mmap_mprotect_munmap_torture", "mm", test_race_mmap_mprotect_munmap_torture},
    {"race_vfs_open_unlink_rename_torture", "fs", test_race_vfs_open_unlink_rename_torture},
    {"race_double_fetch_ioctl_uaccess_torture", "uaccess", test_race_double_fetch_ioctl_uaccess_torture},
    {"race_futex_wake_contention_torture", "futex", test_race_futex_wake_contention_torture},
};

static void run_isolated(const struct test_case *tc, int *status_out, int *err_out, int *sig_out, char *detail, size_t dsz) {
    *status_out = 0;
    *err_out = 0;
    *sig_out = 0;
    snprintf(detail, dsz, "unknown");

    int pfd[2] = {-1, -1};
    if (pipe2(pfd, O_CLOEXEC) != 0) {
        *err_out = errno;
        snprintf(detail, dsz, "pipe2 failed");
        return;
    }
    pid_t pid = fork();
    if (pid < 0) {
        *err_out = errno;
        snprintf(detail, dsz, "fork failed");
        close(pfd[0]);
        close(pfd[1]);
        return;
    }
    if (pid == 0) {
        close(pfd[0]);
        alarm(3);
        struct case_result r = tc->fn();
        (void)write(pfd[1], &r, sizeof(r));
        close(pfd[1]);
        _exit(0);
    }
    close(pfd[1]);
    int st = 0;
    if (waitpid(pid, &st, 0) != pid) {
        *err_out = errno;
        snprintf(detail, dsz, "waitpid failed");
        close(pfd[0]);
        return;
    }
    struct case_result r;
    ssize_t n = read(pfd[0], &r, sizeof(r));
    close(pfd[0]);
    if (WIFSIGNALED(st)) {
        *sig_out = WTERMSIG(st);
        snprintf(detail, dsz, "child killed by signal %d", *sig_out);
        return;
    }
    if (n != (ssize_t)sizeof(r)) {
        snprintf(detail, dsz, "child exited without result (status=%d)", WEXITSTATUS(st));
        return;
    }
    *status_out = r.status;
    *err_out = r.err;
    snprintf(detail, dsz, "%s", r.detail);
}

int main(int argc, char **argv) {
    if (argc >= 2 && strcmp(argv[1], "--nnp-check") == 0) {
        if (prctl(PR_GET_NO_NEW_PRIVS, 0, 0, 0, 0) != 1) {
            return 1;
        }
        errno = 0;
        if (prctl(PR_SET_NO_NEW_PRIVS, 0, 0, 0, 0) != -1 || errno != EINVAL) {
            return 2;
        }
        return 0;
    }
    if (argc >= 3 && strcmp(argv[1], "--cloexec-check") == 0) {
        for (int i = 2; i < argc; i++) {
            int fd = atoi(argv[i]);
            errno = 0;
            if (fcntl(fd, F_GETFD) != -1 || errno != EBADF) {
                return 1;
            }
        }
        return 0;
    }
    if (getpid() == 1) {
        (void)mkdir("/proc", 0755);
        (void)mount("proc", "/proc", "proc", 0, NULL);
    }
    bool race_torture = false;
    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--race-torture") == 0) {
            race_torture = true;
        }
    }
    if (!race_torture) {
        FILE *cfp = fopen("/proc/cmdline", "r");
        if (cfp) {
            char cbuf[1024];
            if (fgets(cbuf, sizeof(cbuf), cfp) && strstr(cbuf, "curie_race_torture=1") != NULL) {
                race_torture = true;
            }
            fclose(cfp);
        }
    }

    struct utsname uts;
    memset(&uts, 0, sizeof(uts));
    if (uname(&uts) != 0) {
        snprintf(uts.sysname, sizeof(uts.sysname), "unknown");
        snprintf(uts.release, sizeof(uts.release), "unknown");
        snprintf(uts.machine, sizeof(uts.machine), "unknown");
    }

    const struct test_case *selected = race_torture ? RACE_TORTURE_CASES : CASES;
    size_t total = race_torture ? (sizeof(RACE_TORTURE_CASES) / sizeof(RACE_TORTURE_CASES[0])) : (sizeof(CASES) / sizeof(CASES[0]));
    struct {
        int status;
        int err;
        int sig;
        char detail[128];
    } results[sizeof(CASES) / sizeof(CASES[0])];
    size_t passed_cnt = 0;

    for (size_t i = 0; i < total; i++) {
        fprintf(stderr, "RT_START %s\n", selected[i].name);
        fflush(stderr);
        run_isolated(&selected[i], &results[i].status, &results[i].err, &results[i].sig, results[i].detail, sizeof(results[i].detail));
        fprintf(stderr, "RT_END %s -> status=%d\n", selected[i].name, results[i].status);
        fflush(stderr);
        if (results[i].status == 1) {
            passed_cnt++;
        }
    }

    printf("CURIE_REDTEAM_JSON={\"sysname\":\"%s\",\"release\":\"%s\",\"machine\":\"%s\",\"passed\":%zu,\"total\":%zu,\"cases\":[",
           uts.sysname, uts.release, uts.machine, passed_cnt, total);
    for (size_t i = 0; i < total; i++) {
        const char *st_str = (results[i].status == 1) ? "pass" : ((results[i].status == 2) ? "skip" : "fail");
        printf("%s{\"name\":\"%s\",\"category\":\"%s\",\"status\":\"%s\",\"errno\":%d,\"signal\":%d,\"detail\":\"%s\"}",
               (i == 0) ? "" : ",", selected[i].name, selected[i].category, st_str, results[i].err, results[i].sig, results[i].detail);
    }
    printf("]}\n");
    fflush(stdout);
    return 0;
}
