/*
 * Curie Real-Time Benchmark Guest Workload (P-TYL-17: RT-M1 / RT-M2).
 *
 * Runs three deterministic microbenchmarks inside a Firecracker KVM guest
 * (Linux oracle baseline or Moss kernel) and emits a single structured JSON
 * summary line prefixed with `CURIE_RT_BENCH_JSON=`:
 *   1. cyclictest-style CLOCK_MONOTONIC TIMER_ABSTIME wakeup jitter.
 *   2. Priority-Inheritance (PTHREAD_PRIO_INHERIT) mutex bounded-inversion test.
 *   3. SCHED_DEADLINE (SYS_sched_setattr) periodic EDF admission/jitter test.
 */

#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <linux/userfaultfd.h>
#include <poll.h>
#include <pthread.h>
#include <sched.h>
#include <setjmp.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/mount.h>
#include <sys/prctl.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/wait.h>
#include <time.h>
#include <ucontext.h>
#include <unistd.h>
#if defined(__x86_64__)
#include <cpuid.h>
#include <immintrin.h>
#endif

#ifndef SCHED_DEADLINE
#define SCHED_DEADLINE 6
#endif

#ifndef UFFD_USER_MODE_ONLY
#define UFFD_USER_MODE_ONLY 1
#endif

struct sched_attr_local {
    uint32_t size;
    uint32_t sched_policy;
    uint64_t sched_flags;
    int32_t  sched_nice;
    uint32_t sched_priority;
    uint64_t sched_runtime;
    uint64_t sched_deadline;
    uint64_t sched_period;
};

static int64_t ts_to_ns(struct timespec ts) {
    return (int64_t)ts.tv_sec * 1000000000LL + (int64_t)ts.tv_nsec;
}

static struct timespec ns_to_ts(int64_t ns) {
    struct timespec ts;
    ts.tv_sec = (time_t)(ns / 1000000000LL);
    ts.tv_nsec = (long)(ns % 1000000000LL);
    return ts;
}

static int cmp_i64(const void *a, const void *b) {
    int64_t x = *(const int64_t *)a;
    int64_t y = *(const int64_t *)b;
    return (x > y) - (x < y);
}

static void pin_cpu0(void) {
    cpu_set_t set;
    CPU_ZERO(&set);
    CPU_SET(0, &set);
    (void)sched_setaffinity(0, sizeof(set), &set);
}

static bool set_fifo_prio(int prio) {
    struct sched_param sp;
    memset(&sp, 0, sizeof(sp));
    sp.sched_priority = prio;
    return pthread_setschedparam(pthread_self(), SCHED_FIFO, &sp) == 0;
}

static void busy_spin_ns(int64_t duration_ns) {
    struct timespec start, now;
    clock_gettime(CLOCK_MONOTONIC, &start);
    int64_t target = ts_to_ns(start) + duration_ns;
    do {
        clock_gettime(CLOCK_MONOTONIC, &now);
    } while (ts_to_ns(now) < target);
}

struct lat_stats {
    int64_t min_ns;
    int64_t avg_ns;
    int64_t p50_ns;
    int64_t p99_ns;
    int64_t p999_ns;
    int64_t max_ns;
};

static struct lat_stats compute_stats(int64_t *samples, size_t n) {
    struct lat_stats s = {0, 0, 0, 0, 0, 0};
    if (n == 0) {
        return s;
    }
    int64_t sum = 0;
    for (size_t i = 0; i < n; i++) {
        sum += samples[i];
    }
    qsort(samples, n, sizeof(int64_t), cmp_i64);
    s.min_ns = samples[0];
    s.avg_ns = sum / (int64_t)n;
    s.p50_ns = samples[(n - 1) * 50 / 100];
    s.p99_ns = samples[(n - 1) * 99 / 100];
    s.p999_ns = samples[(n - 1) * 999 / 1000];
    s.max_ns = samples[n - 1];
    return s;
}

/* -------------------- 1. Cyclictest-style timer jitter -------------------- */

struct cyclic_result {
    size_t loops;
    int64_t interval_ns;
    bool sched_fifo;
    size_t overruns;
    struct lat_stats stats;
};

struct cpu_peer {
    uint64_t batches;
    bool stop;
};

static void *cpu_load(void *arg) {
    struct cpu_peer *peer = arg;
    struct timespec now;
    /* Do not compete at the sampler's inherited FIFO priority. */
    struct sched_param normal = {0};
    if (pthread_setschedparam(pthread_self(), SCHED_OTHER, &normal) != 0 ||
        clock_gettime(CLOCK_MONOTONIC, &now) != 0)
        return peer;
    int64_t deadline = ts_to_ns(now) + 15000000000LL;
    volatile uint64_t x = 1;
    while (!__atomic_load_n(&peer->stop, __ATOMIC_ACQUIRE)) {
        for (int i = 0; i < 4096; i++)
            x = x * 1664525 + 1013904223;
        __atomic_add_fetch(&peer->batches, 1, __ATOMIC_RELAXED);
        if (clock_gettime(CLOCK_MONOTONIC, &now) != 0 || ts_to_ns(now) >= deadline)
            return peer;
    }
    return NULL;
}

static struct cyclic_result run_cyclictest(size_t loops, int64_t interval_ns,
                                           struct cpu_peer *peer, uint64_t *progress) {
    struct cyclic_result res;
    memset(&res, 0, sizeof(res));
    res.interval_ns = interval_ns;

    pin_cpu0();
    res.sched_fifo = set_fifo_prio(80);

    int64_t *samples = calloc(loops, sizeof(int64_t));
    if (!samples) {
        return res;
    }

    struct timespec now;
    if (clock_gettime(CLOCK_MONOTONIC, &now) != 0)
        goto done;
    int64_t next_ns = ts_to_ns(now) + interval_ns;
    uint64_t start = 0;

    for (size_t i = 0; i < loops; i++) {
        struct timespec target = ns_to_ts(next_ns);
        int err;
        do {
            err = clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &target, NULL);
        } while (err == EINTR);
        if (err || clock_gettime(CLOCK_MONOTONIC, &now) != 0)
            goto done;
        /* Exclude startup and teardown: count only between sampled wakeups. */
        if (peer && i == 0)
            start = __atomic_load_n(&peer->batches, __ATOMIC_RELAXED);
        else if (peer && i == loops - 2)
            *progress = __atomic_load_n(&peer->batches, __ATOMIC_RELAXED) - start;
        int64_t lat = ts_to_ns(now) - next_ns;
        if (lat < 0) {
            lat = 0;
        }
        if (lat > interval_ns) {
            res.overruns++;
        }
        samples[i] = lat;
        next_ns += interval_ns;
        /* Avoid runaway catch-up if hypervisor paused the vCPU briefly. */
        if (ts_to_ns(now) > next_ns) {
            next_ns = ts_to_ns(now) + interval_ns;
        }
    }

    res.loops = loops;
    res.stats = compute_stats(samples, loops);
done:
    free(samples);
    return res;
}

static void print_cyclic(const char *key, struct cyclic_result res) {
    printf("\"%s\":{\"loops\":%zu,\"interval_ns\":%" PRId64 ",\"sched_fifo\":%s,\"overruns\":%zu,"
           "\"min_ns\":%" PRId64 ",\"avg_ns\":%" PRId64 ",\"p50_ns\":%" PRId64 ","
           "\"p99_ns\":%" PRId64 ",\"p999_ns\":%" PRId64 ",\"max_ns\":%" PRId64 "}",
           key, res.loops, res.interval_ns, res.sched_fifo ? "true" : "false", res.overruns,
           res.stats.min_ns, res.stats.avg_ns, res.stats.p50_ns,
           res.stats.p99_ns, res.stats.p999_ns, res.stats.max_ns);
}

static int run_cpu_load(size_t loops, int64_t interval_us) {
    if (loops < 10 || loops > 100000 || interval_us < 100 || interval_us > 10000000 / (int64_t)loops)
        return 1;
    int64_t interval_ns = interval_us * 1000;
    struct cyclic_result idle = run_cyclictest(loops, interval_ns, NULL, NULL);
    struct cpu_peer peer = {0};
    pthread_t thread;
    if (!idle.loops || pthread_create(&thread, NULL, cpu_load, &peer) != 0)
        return 1;
    uint64_t progress = 0;
    struct cyclic_result loaded = run_cyclictest(loops, interval_ns, &peer, &progress);
    __atomic_store_n(&peer.stop, true, __ATOMIC_RELEASE);
    void *error;
    if (pthread_join(thread, &error) != 0 || error || !loaded.loops || !progress)
        return 1;
    printf("CURIE_RT_BENCH_JSON={\"peer_batches\":%" PRIu64 ",", progress);
    print_cyclic("idle", idle);
    printf(",");
    print_cyclic("loaded", loaded);
    printf("}\n");
    return 0;
}

/* ----------------- 2. Priority-Inheritance (PI) mutex test ---------------- */

struct pi_ctx {
    pthread_mutex_t pi_lock;
    pthread_mutex_t state_lock;
    pthread_cond_t  cond;
    int             phase; /* 0=idle, 1=low_holding, 2=done */
    size_t          iters;
    volatile int    stop_med;
    bool            med_fifo_ok;
    bool            low_fifo_ok;
    bool            high_fifo_ok;
    int64_t        *wait_samples;
    size_t          completed;
};

static void *pi_low_thread(void *arg) {
    struct pi_ctx *c = (struct pi_ctx *)arg;
    pin_cpu0();
    c->low_fifo_ok = set_fifo_prio(10);

    for (size_t i = 0; i < c->iters; i++) {
        pthread_mutex_lock(&c->pi_lock);
        pthread_mutex_lock(&c->state_lock);
        c->phase = 1;
        pthread_cond_broadcast(&c->cond);
        pthread_mutex_unlock(&c->state_lock);

        /* Hold PI lock briefly while medium thread competes on CPU 0.
         * Without priority inheritance, medium (prio 30) preempts low (prio 10)
         * and starves high (prio 50). With PI, low inherits prio 50 and finishes. */
        busy_spin_ns(120000); /* 120 us */
        pthread_mutex_unlock(&c->pi_lock);

        pthread_mutex_lock(&c->state_lock);
        while (c->phase == 1) {
            pthread_cond_wait(&c->cond, &c->state_lock);
        }
        pthread_mutex_unlock(&c->state_lock);
    }
    return NULL;
}

static void *pi_med_thread(void *arg) {
    struct pi_ctx *c = (struct pi_ctx *)arg;
    pin_cpu0();
    c->med_fifo_ok = set_fifo_prio(30);
    while (!__atomic_load_n(&c->stop_med, __ATOMIC_ACQUIRE)) {
        busy_spin_ns(200000); /* 200 us CPU pressure */
        struct timespec nap = {0, 100000}; /* 100 us yield between bursts */
        nanosleep(&nap, NULL);
    }
    return NULL;
}

struct pi_result {
    const char *status;
    int err;
    bool sched_fifo;
    size_t completed;
    struct lat_stats stats;
};

static struct pi_result run_pi_mutex_test(size_t iters) {
    struct pi_result res;
    memset(&res, 0, sizeof(res));
    res.status = "unsupported";

    pthread_mutexattr_t attr;
    pthread_mutexattr_init(&attr);
    int rc = pthread_mutexattr_setprotocol(&attr, PTHREAD_PRIO_INHERIT);
    if (rc != 0) {
        res.err = rc;
        pthread_mutexattr_destroy(&attr);
        return res;
    }

    struct pi_ctx ctx;
    memset(&ctx, 0, sizeof(ctx));
    ctx.iters = iters;
    ctx.wait_samples = calloc(iters, sizeof(int64_t));
    if (!ctx.wait_samples) {
        res.status = "fail";
        res.err = ENOMEM;
        pthread_mutexattr_destroy(&attr);
        return res;
    }

    rc = pthread_mutex_init(&ctx.pi_lock, &attr);
    pthread_mutexattr_destroy(&attr);
    if (rc != 0) {
        res.err = rc;
        free(ctx.wait_samples);
        return res;
    }
    pthread_mutex_init(&ctx.state_lock, NULL);
    pthread_cond_init(&ctx.cond, NULL);

    pin_cpu0();
    ctx.high_fifo_ok = set_fifo_prio(50);

    pthread_t t_low, t_med;
    pthread_create(&t_med, NULL, pi_med_thread, &ctx);
    pthread_create(&t_low, NULL, pi_low_thread, &ctx);

    for (size_t i = 0; i < iters; i++) {
        pthread_mutex_lock(&ctx.state_lock);
        while (ctx.phase != 1) {
            pthread_cond_wait(&ctx.cond, &ctx.state_lock);
        }
        pthread_mutex_unlock(&ctx.state_lock);

        struct timespec t0, t1;
        clock_gettime(CLOCK_MONOTONIC, &t0);
        pthread_mutex_lock(&ctx.pi_lock);
        clock_gettime(CLOCK_MONOTONIC, &t1);
        pthread_mutex_unlock(&ctx.pi_lock);

        int64_t wait_ns = ts_to_ns(t1) - ts_to_ns(t0);
        ctx.wait_samples[i] = wait_ns < 0 ? 0 : wait_ns;
        ctx.completed++;

        pthread_mutex_lock(&ctx.state_lock);
        ctx.phase = 0;
        pthread_cond_broadcast(&ctx.cond);
        pthread_mutex_unlock(&ctx.state_lock);
    }

    __atomic_store_n(&ctx.stop_med, 1, __ATOMIC_RELEASE);
    pthread_join(t_low, NULL);
    pthread_join(t_med, NULL);

    res.completed = ctx.completed;
    res.sched_fifo = ctx.low_fifo_ok && ctx.med_fifo_ok && ctx.high_fifo_ok;
    res.stats = compute_stats(ctx.wait_samples, ctx.completed);
    res.status = (ctx.completed == iters) ? "pass" : "fail";

    pthread_cond_destroy(&ctx.cond);
    pthread_mutex_destroy(&ctx.state_lock);
    pthread_mutex_destroy(&ctx.pi_lock);
    free(ctx.wait_samples);
    return res;
}

/* ------------------ 3. SCHED_DEADLINE periodic EDF test ------------------- */

struct dl_result {
    const char *status;
    int err;
    size_t loops;
    int64_t period_ns;
    int64_t runtime_ns;
    size_t overruns;
    struct lat_stats stats;
};

struct dl_thread_arg {
    size_t loops;
    struct dl_result res;
};

static void *dl_worker(void *arg) {
    struct dl_thread_arg *a = (struct dl_thread_arg *)arg;
    a->res.loops = a->loops;
    a->res.runtime_ns = 1000000LL; /* 1 ms */
    a->res.period_ns  = 4000000LL; /* 4 ms */
    a->res.status = "unsupported";

#ifdef SYS_sched_setattr
    struct sched_attr_local sa;
    memset(&sa, 0, sizeof(sa));
    sa.size = sizeof(sa);
    sa.sched_policy = SCHED_DEADLINE;
    sa.sched_runtime = (uint64_t)a->res.runtime_ns;
    sa.sched_deadline = (uint64_t)a->res.period_ns;
    sa.sched_period = (uint64_t)a->res.period_ns;

    if (syscall(SYS_sched_setattr, 0, &sa, 0) != 0) {
        a->res.err = errno;
        return NULL;
    }

    int64_t *deltas = calloc(a->loops, sizeof(int64_t));
    if (!deltas) {
        a->res.status = "fail";
        a->res.err = ENOMEM;
        return NULL;
    }

    struct timespec prev, cur;
    sched_yield();
    clock_gettime(CLOCK_MONOTONIC, &prev);

    for (size_t i = 0; i < a->loops; i++) {
        busy_spin_ns(150000); /* 150 us deterministic work within 1 ms budget */
        sched_yield();
        clock_gettime(CLOCK_MONOTONIC, &cur);
        int64_t dt = ts_to_ns(cur) - ts_to_ns(prev);
        int64_t err_ns = dt - a->res.period_ns;
        if (err_ns < 0) {
            err_ns = -err_ns;
        }
        if (dt > a->res.period_ns + a->res.runtime_ns) {
            a->res.overruns++;
        }
        deltas[i] = err_ns;
        prev = cur;
    }

    a->res.stats = compute_stats(deltas, a->loops);
    a->res.status = "pass";
    free(deltas);
#else
    a->res.err = ENOSYS;
#endif
    return NULL;
}

static struct dl_result run_sched_deadline_test(size_t loops) {
    struct dl_thread_arg arg;
    memset(&arg, 0, sizeof(arg));
    arg.loops = loops;
    pthread_t th;
    if (pthread_create(&th, NULL, dl_worker, &arg) == 0) {
        pthread_join(th, NULL);
    } else {
        arg.res.status = "fail";
        arg.res.err = errno;
    }
    return arg.res;
}

/* ----------- 4. Opt-In SIGSEGV & Memory-Fault Recovery (RT-M6) ------------ */

struct segv_recovery_report {
    bool fail_closed_pass;
    int fail_closed_sig;
    bool guard_mprotect_pass;
    bool ucontext_rip_pass;
    bool altstack_overflow_pass;
    bool altstack_sp_verified;
    const char *uffd_status;
    int uffd_errno;
    bool uffd_copy_ok;
    bool uffd_zeropage_ok;
    int uffd_faults_handled;
    bool anti_livelock_pass;
    uint32_t anti_livelock_faults;
    uint32_t anti_livelock_budget;
    int anti_livelock_sig;
};

static size_t g_pagesz = 4096;
static void *g_guard_page = NULL;
static volatile sig_atomic_t g_guard_hits = 0;

static void *g_rip_fault_page = NULL;
static volatile uintptr_t g_rip_resume_target = 0;
static volatile sig_atomic_t g_rip_hits = 0;

static void rt_m6_case2_handler(int sig, siginfo_t *si, void *uctx) {
    (void)sig;
    if (g_guard_page != NULL && si->si_addr == g_guard_page) {
        if (mprotect(g_guard_page, g_pagesz, PROT_READ | PROT_WRITE) == 0) {
            g_guard_hits++;
            return;
        }
    }
#if defined(__x86_64__)
    if (g_rip_fault_page != NULL && si->si_addr == g_rip_fault_page && g_rip_resume_target != 0) {
        ucontext_t *uc = (ucontext_t *)uctx;
        uc->uc_mcontext.gregs[REG_RIP] = (greg_t)g_rip_resume_target;
        uc->uc_mcontext.gregs[REG_RAX] = (greg_t)0xCAFEBABEULL;
        g_rip_hits++;
        return;
    }
#else
    (void)uctx;
#endif
    signal(SIGSEGV, SIG_DFL);
}

/* Case 2c (altstack stack overflow) globals isolated inside a forked child. */
static sigjmp_buf g_ovf_jmp;
static uintptr_t g_ovf_alt_lo = 0;
static uintptr_t g_ovf_alt_hi = 0;
static uintptr_t g_ovf_guard_lo = 0;
static uintptr_t g_ovf_guard_hi = 0;
static volatile sig_atomic_t g_ovf_alt_sp_ok = 0;
static volatile sig_atomic_t g_ovf_guard_hit = 0;

static void rt_m6_ovf_handler(int sig, siginfo_t *si, void *uctx) {
    (void)sig;
    (void)uctx;
    volatile int local_marker = 0;
    uintptr_t sp = (uintptr_t)&local_marker;
    if (sp >= g_ovf_alt_lo && sp < g_ovf_alt_hi) {
        g_ovf_alt_sp_ok = 1;
    }
    uintptr_t fa = (uintptr_t)si->si_addr;
    if (fa >= g_ovf_guard_lo && fa < g_ovf_guard_hi) {
        g_ovf_guard_hit = 1;
    }
    siglongjmp(g_ovf_jmp, 1);
}

__attribute__((noinline))
static uint64_t recurse_into_guard_page(volatile uint64_t depth) {
    volatile uint8_t frame[1024];
    frame[0] = (uint8_t)(depth & 0xFF);
    frame[sizeof(frame) - 1] = (uint8_t)((depth >> 3) & 0xFF);
    if (depth > 512) {
        return frame[0];
    }
    return frame[0] + frame[sizeof(frame) - 1] + recurse_into_guard_page(depth + 1);
}

struct ovf_shared {
    volatile int passed;
    volatile int alt_sp_ok;
};

struct ovf_thread_arg {
    struct ovf_shared *out;
};

static void *ovf_thread_fn(void *arg) {
    struct ovf_thread_arg *a = (struct ovf_thread_arg *)arg;
    size_t alt_sz = 64 * 1024;
    void *alt_mem = mmap(NULL, alt_sz, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (alt_mem == MAP_FAILED) {
        return NULL;
    }
    g_ovf_alt_lo = (uintptr_t)alt_mem;
    g_ovf_alt_hi = g_ovf_alt_lo + alt_sz;

    stack_t ss;
    ss.ss_sp = alt_mem;
    ss.ss_size = alt_sz;
    ss.ss_flags = 0;
    if (sigaltstack(&ss, NULL) != 0) {
        munmap(alt_mem, alt_sz);
        return NULL;
    }

    struct sigaction sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_sigaction = rt_m6_ovf_handler;
    sa.sa_flags = SA_SIGINFO | SA_ONSTACK;
    sigemptyset(&sa.sa_mask);
    sigaction(SIGSEGV, &sa, NULL);

    if (sigsetjmp(g_ovf_jmp, 1) == 0) {
        volatile uint64_t sink = recurse_into_guard_page(0);
        (void)sink;
    } else {
        a->out->alt_sp_ok = (int)g_ovf_alt_sp_ok;
        a->out->passed = (g_ovf_alt_sp_ok && g_ovf_guard_hit) ? 1 : 0;
    }
    return NULL;
}

static void run_case2c_altstack_overflow(bool *passed_out, bool *alt_sp_out) {
    *passed_out = false;
    *alt_sp_out = false;

    struct ovf_shared *sh = mmap(
        NULL, g_pagesz, PROT_READ | PROT_WRITE, MAP_SHARED | MAP_ANONYMOUS, -1, 0
    );
    if (sh == MAP_FAILED) {
        return;
    }
    sh->passed = 0;
    sh->alt_sp_ok = 0;

    pid_t pid = fork();
    if (pid == 0) {
        size_t stack_sz = 64 * 1024;
        size_t total_sz = g_pagesz + stack_sz;
        uint8_t *region = mmap(
            NULL, total_sz, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0
        );
        if (region == MAP_FAILED) {
            _exit(2);
        }
        if (mprotect(region, g_pagesz, PROT_NONE) != 0) {
            _exit(3);
        }
        g_ovf_guard_lo = (uintptr_t)region;
        g_ovf_guard_hi = g_ovf_guard_lo + g_pagesz;

        pthread_attr_t attr;
        pthread_attr_init(&attr);
        if (pthread_attr_setstack(&attr, region + g_pagesz, stack_sz) != 0) {
            _exit(4);
        }
        struct ovf_thread_arg targ = {.out = sh};
        pthread_t th;
        if (pthread_create(&th, &attr, ovf_thread_fn, &targ) == 0) {
            pthread_join(th, NULL);
        }
        pthread_attr_destroy(&attr);
        _exit(sh->passed ? 0 : 1);
    } else if (pid > 0) {
        int st = 0;
        if (waitpid(pid, &st, 0) == pid && WIFEXITED(st) && WEXITSTATUS(st) == 0) {
            *passed_out = sh->passed != 0;
            *alt_sp_out = sh->alt_sp_ok != 0;
        }
    }
    munmap(sh, g_pagesz);
}

/* Case 3: Signal-free userfaultfd (UFFD_USER_MODE_ONLY) handler thread. */
struct uffd_worker_arg {
    int uffd;
    uintptr_t region_base;
    size_t pagesz;
    int faults_handled;
    bool copy_ioctl_ok;
    bool zeropage_ioctl_ok;
};

static void *uffd_worker_thread(void *arg) {
    struct uffd_worker_arg *w = (struct uffd_worker_arg *)arg;
    uint8_t *src_page = calloc(1, w->pagesz);
    if (!src_page) {
        return NULL;
    }
    memset(src_page, 0x5A, w->pagesz);
    memcpy(src_page, "CURIE_UFFD_COPY_OK", 18);

    while (w->faults_handled < 2) {
        struct pollfd pfd = {.fd = w->uffd, .events = POLLIN};
        int prc = poll(&pfd, 1, 5000);
        if (prc <= 0) {
            break;
        }
        struct uffd_msg msg;
        ssize_t n = read(w->uffd, &msg, sizeof(msg));
        if (n != (ssize_t)sizeof(msg)) {
            break;
        }
        if (msg.event != UFFD_EVENT_PAGEFAULT) {
            continue;
        }
        uintptr_t fault_page = (uintptr_t)(msg.arg.pagefault.address & ~(uint64_t)(w->pagesz - 1));
        if (fault_page == w->region_base) {
            struct uffdio_copy uc;
            memset(&uc, 0, sizeof(uc));
            uc.dst = (uint64_t)fault_page;
            uc.src = (uint64_t)(uintptr_t)src_page;
            uc.len = (uint64_t)w->pagesz;
            if (ioctl(w->uffd, UFFDIO_COPY, &uc) == 0 && uc.copy == (int64_t)w->pagesz) {
                w->copy_ioctl_ok = true;
            }
            w->faults_handled++;
        } else if (fault_page == w->region_base + w->pagesz) {
            struct uffdio_zeropage uz;
            memset(&uz, 0, sizeof(uz));
            uz.range.start = (uint64_t)fault_page;
            uz.range.len = (uint64_t)w->pagesz;
            if (ioctl(w->uffd, UFFDIO_ZEROPAGE, &uz) == 0 && uz.zeropage == (int64_t)w->pagesz) {
                w->zeropage_ioctl_ok = true;
            }
            w->faults_handled++;
        }
    }
    free(src_page);
    return NULL;
}

static void run_case3_userfaultfd(struct segv_recovery_report *rep) {
    rep->uffd_status = "unsupported";
    rep->uffd_errno = 0;
    rep->uffd_copy_ok = false;
    rep->uffd_zeropage_ok = false;
    rep->uffd_faults_handled = 0;

#ifdef SYS_userfaultfd
    int uffd = (int)syscall(SYS_userfaultfd, O_CLOEXEC | O_NONBLOCK | UFFD_USER_MODE_ONLY);
    if (uffd < 0) {
        rep->uffd_errno = errno;
        return;
    }

    struct uffdio_api uapi;
    memset(&uapi, 0, sizeof(uapi));
    uapi.api = UFFD_API;
    if (ioctl(uffd, UFFDIO_API, &uapi) != 0) {
        rep->uffd_errno = errno;
        close(uffd);
        return;
    }

    size_t len = 2 * g_pagesz;
    uint8_t *region = mmap(NULL, len, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (region == MAP_FAILED) {
        rep->uffd_status = "fail";
        rep->uffd_errno = errno;
        close(uffd);
        return;
    }

    struct uffdio_register ureg;
    memset(&ureg, 0, sizeof(ureg));
    ureg.range.start = (uint64_t)(uintptr_t)region;
    ureg.range.len = (uint64_t)len;
    ureg.mode = UFFDIO_REGISTER_MODE_MISSING;
    if (ioctl(uffd, UFFDIO_REGISTER, &ureg) != 0) {
        rep->uffd_status = "fail";
        rep->uffd_errno = errno;
        munmap(region, len);
        close(uffd);
        return;
    }

    struct uffd_worker_arg warg = {
        .uffd = uffd,
        .region_base = (uintptr_t)region,
        .pagesz = g_pagesz,
        .faults_handled = 0,
        .copy_ioctl_ok = false,
        .zeropage_ioctl_ok = false,
    };
    pthread_t th;
    if (pthread_create(&th, NULL, uffd_worker_thread, &warg) != 0) {
        rep->uffd_status = "fail";
        rep->uffd_errno = errno;
        munmap(region, len);
        close(uffd);
        return;
    }

    /* Fault page 0 (resolved by UFFDIO_COPY) and page 1 (resolved by UFFDIO_ZEROPAGE). */
    bool copy_match = (memcmp(region, "CURIE_UFFD_COPY_OK", 18) == 0 && region[g_pagesz - 1] == 0x5A);
    bool zero_match = true;
    for (size_t i = 0; i < g_pagesz; i++) {
        if (region[g_pagesz + i] != 0) {
            zero_match = false;
            break;
        }
    }

    pthread_join(th, NULL);
    munmap(region, len);
    close(uffd);

    rep->uffd_copy_ok = warg.copy_ioctl_ok && copy_match;
    rep->uffd_zeropage_ok = warg.zeropage_ioctl_ok && zero_match;
    rep->uffd_faults_handled = warg.faults_handled;
    rep->uffd_status = (rep->uffd_copy_ok && rep->uffd_zeropage_ok && warg.faults_handled == 2)
        ? "pass"
        : "fail";
#else
    rep->uffd_errno = ENOSYS;
#endif
}

/* Case 4: Anti-livelock bounded fault budget inside a forked child. */
static volatile uint32_t *g_livelock_counter = NULL;
static uint32_t g_livelock_budget = 8;
static void *g_livelock_page = NULL;

static void rt_m6_livelock_handler(int sig, siginfo_t *si, void *uctx) {
    (void)sig;
    (void)uctx;
    if (g_livelock_counter != NULL && si->si_addr == g_livelock_page) {
        uint32_t seen = __atomic_add_fetch(g_livelock_counter, 1, __ATOMIC_SEQ_CST);
        if (seen <= g_livelock_budget) {
            /* Deliberately return without repairing page to simulate fault livelock. */
            return;
        }
    }
    /* Budget exceeded: deterministically escalate by restoring default SIGSEGV. */
    signal(SIGSEGV, SIG_DFL);
}

static struct segv_recovery_report run_segv_recovery_suite(void) {
    struct segv_recovery_report rep;
    memset(&rep, 0, sizeof(rep));
    rep.uffd_status = "unsupported";
    rep.anti_livelock_budget = 8;

    long ps = sysconf(_SC_PAGESIZE);
    g_pagesz = (ps > 0) ? (size_t)ps : 4096;

    /* ---- Case 1: Fail-closed default (unhandled #PF terminates with SIGSEGV) ---- */
    void *fc_page = mmap(NULL, g_pagesz, PROT_NONE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (fc_page != MAP_FAILED) {
        pid_t pid = fork();
        if (pid == 0) {
            signal(SIGSEGV, SIG_DFL);
            *(volatile uint32_t *)fc_page = 0xDEADBEEFu;
            _exit(0);
        } else if (pid > 0) {
            int st = 0;
            if (waitpid(pid, &st, 0) == pid && WIFSIGNALED(st)) {
                rep.fail_closed_sig = WTERMSIG(st);
                rep.fail_closed_pass = (WTERMSIG(st) == SIGSEGV);
            }
        }
        munmap(fc_page, g_pagesz);
    }

    /* ---- Case 2a & 2b: Opt-in SA_SIGINFO|SA_ONSTACK guard-page retry + ucontext RIP ---- */
    size_t alt_sz = 64 * 1024;
    void *alt_mem = mmap(NULL, alt_sz, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    stack_t ss = {.ss_sp = alt_mem, .ss_size = alt_sz, .ss_flags = 0};
    stack_t old_ss;
    bool alt_installed = (alt_mem != MAP_FAILED && sigaltstack(&ss, &old_ss) == 0);

    struct sigaction sa, old_sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_sigaction = rt_m6_case2_handler;
    sa.sa_flags = SA_SIGINFO | SA_ONSTACK;
    sigemptyset(&sa.sa_mask);
    sigaction(SIGSEGV, &sa, &old_sa);

    g_guard_hits = 0;
    g_guard_page = mmap(NULL, g_pagesz, PROT_NONE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (alt_installed && g_guard_page != MAP_FAILED) {
        *(volatile uint32_t *)g_guard_page = 0x5E67A123u;
        rep.guard_mprotect_pass = (
            g_guard_hits == 1 && *(volatile uint32_t *)g_guard_page == 0x5E67A123u
        );
        munmap(g_guard_page, g_pagesz);
        g_guard_page = NULL;
    }

#if defined(__x86_64__)
    g_rip_hits = 0;
    g_rip_resume_target = 0;
    g_rip_fault_page = mmap(NULL, g_pagesz, PROT_NONE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (alt_installed && g_rip_fault_page != MAP_FAILED) {
        uint64_t out_rax = 0;
        __asm__ volatile (
            "leaq 1f(%%rip), %%rdx\n\t"
            "movq %%rdx, %1\n\t"
            "movl $0x12345678, (%2)\n\t"
            "1:\n\t"
            : "=a"(out_rax), "=m"(g_rip_resume_target)
            : "r"(g_rip_fault_page)
            : "rdx", "memory", "cc"
        );
        rep.ucontext_rip_pass = (g_rip_hits == 1 && out_rax == 0xCAFEBABEULL);
        munmap(g_rip_fault_page, g_pagesz);
        g_rip_fault_page = NULL;
    }
#endif

    sigaction(SIGSEGV, &old_sa, NULL);
    if (alt_installed) {
        sigaltstack(&old_ss, NULL);
    }
    if (alt_mem != MAP_FAILED) {
        munmap(alt_mem, alt_sz);
    }

    /* ---- Case 2c: Deep stack overflow onto guard page caught on sigaltstack ---- */
    run_case2c_altstack_overflow(&rep.altstack_overflow_pass, &rep.altstack_sp_verified);

    /* ---- Case 3: Signal-free userfaultfd (UFFD_USER_MODE_ONLY) ---- */
    run_case3_userfaultfd(&rep);

    /* ---- Case 4: Anti-livelock bounded fault budget escalation ---- */
    uint32_t *shared_cnt = mmap(
        NULL, g_pagesz, PROT_READ | PROT_WRITE, MAP_SHARED | MAP_ANONYMOUS, -1, 0
    );
    void *ll_page = mmap(NULL, g_pagesz, PROT_NONE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (shared_cnt != MAP_FAILED && ll_page != MAP_FAILED) {
        *shared_cnt = 0;
        pid_t pid = fork();
        if (pid == 0) {
            size_t child_alt_sz = 32 * 1024;
            void *child_alt = mmap(
                NULL, child_alt_sz, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0
            );
            if (child_alt != MAP_FAILED) {
                stack_t css = {.ss_sp = child_alt, .ss_size = child_alt_sz, .ss_flags = 0};
                sigaltstack(&css, NULL);
            }
            g_livelock_counter = shared_cnt;
            g_livelock_budget = rep.anti_livelock_budget;
            g_livelock_page = ll_page;

            struct sigaction lsa;
            memset(&lsa, 0, sizeof(lsa));
            lsa.sa_sigaction = rt_m6_livelock_handler;
            lsa.sa_flags = SA_SIGINFO | SA_ONSTACK;
            sigemptyset(&lsa.sa_mask);
            sigaction(SIGSEGV, &lsa, NULL);

            *(volatile uint32_t *)ll_page = 0x11223344u;
            _exit(0);
        } else if (pid > 0) {
            int st = 0;
            if (waitpid(pid, &st, 0) == pid && WIFSIGNALED(st)) {
                rep.anti_livelock_sig = WTERMSIG(st);
                rep.anti_livelock_faults = *shared_cnt;
                rep.anti_livelock_pass = (
                    WTERMSIG(st) == SIGSEGV &&
                    rep.anti_livelock_faults == rep.anti_livelock_budget + 1
                );
            }
        }
    }
    if (ll_page != MAP_FAILED) {
        munmap(ll_page, g_pagesz);
    }
    if (shared_cnt != MAP_FAILED) {
        munmap(shared_cnt, g_pagesz);
    }

    return rep;
}

/* ------ 5. Zen 5 / x86_64 CPU Features & SIMD/XSAVE Parity (M6.5) --------- */

#if defined(__x86_64__)
static volatile sig_atomic_t g_usr1_seen = 0;

static void rt_m65_usr1_handler(int sig) {
    (void)sig;
    g_usr1_seen++;
}

static uint64_t read_xcr0(void) {
    uint32_t lo = 0, hi = 0;
    __asm__ volatile ("xgetbv" : "=a"(lo), "=d"(hi) : "c"(0));
    return ((uint64_t)hi << 32) | lo;
}

static uint64_t read_rdtsc(void) {
    uint32_t lo = 0, hi = 0;
    __asm__ volatile ("rdtsc" : "=a"(lo), "=d"(hi));
    return ((uint64_t)hi << 32) | lo;
}

static uint64_t read_rdtscp(uint32_t *aux_out) {
    uint32_t lo = 0, hi = 0, aux = 0;
    __asm__ volatile ("rdtscp" : "=a"(lo), "=d"(hi), "=c"(aux));
    if (aux_out) {
        *aux_out = aux;
    }
    return ((uint64_t)hi << 32) | lo;
}

__attribute__((target("avx2"), noinline))
static bool verify_avx2_parity_and_signal_preserve(bool *signal_preserve_ok) {
    uint64_t a[4] = {0x1122334455667788ULL, 0x99AABBCCDDEEFF00ULL, 0x0102030405060708ULL, 0xFEDCBA9876543210ULL};
    uint64_t b[4] = {0x0001000200030004ULL, 0x1020304050607080ULL, 0xCAFEBABE12345678ULL, 0x0011223344556677ULL};
    uint64_t out[4] = {0};

    __m256i va = _mm256_loadu_si256((const __m256i *)a);
    __m256i vb = _mm256_loadu_si256((const __m256i *)b);
    __m256i vsum = _mm256_add_epi64(va, vb);
    _mm256_storeu_si256((__m256i *)out, vsum);

    bool math_ok = true;
    for (int i = 0; i < 4; i++) {
        if (out[i] != a[i] + b[i]) {
            math_ok = false;
        }
    }

    /* Verify YMM state survives a live SIGUSR1 signal frame (XSAVE/XRSTOR). */
    g_usr1_seen = 0;
    struct sigaction sa, old_sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_handler = rt_m65_usr1_handler;
    sigemptyset(&sa.sa_mask);
    sigaction(SIGUSR1, &sa, &old_sa);

    uint64_t after[4] = {0};
    __m256i saved = _mm256_loadu_si256((const __m256i *)a);
    __asm__ volatile ("" : "+x"(saved));
    raise(SIGUSR1);
    __asm__ volatile ("" : "+x"(saved));
    _mm256_storeu_si256((__m256i *)after, saved);
    sigaction(SIGUSR1, &old_sa, NULL);

    bool pres_ok = (g_usr1_seen == 1 && memcmp(a, after, sizeof(a)) == 0);
    *signal_preserve_ok = pres_ok;
    return math_ok;
}

__attribute__((target("avx512f"), noinline))
static bool verify_avx512f_parity_and_signal_preserve(bool *signal_preserve_ok) {
    uint64_t a[8], b[8], out[8];
    for (int i = 0; i < 8; i++) {
        a[i] = 0x1020304050607080ULL ^ ((uint64_t)(i + 1) * 0x0101010101010101ULL);
        b[i] = 0x00BAB10C00000001ULL + ((uint64_t)i * 0x123456789ABCDEFULL);
        out[i] = 0;
    }

    __m512i va = _mm512_loadu_si512((const void *)a);
    __m512i vb = _mm512_loadu_si512((const void *)b);
    __m512i vsum = _mm512_add_epi64(va, vb);
    _mm512_storeu_si512((void *)out, vsum);

    bool math_ok = true;
    for (int i = 0; i < 8; i++) {
        if (out[i] != a[i] + b[i]) {
            math_ok = false;
        }
    }

    /* Verify full 512-bit ZMM register survives a live SIGUSR1 frame (XSAVE/XRSTOR). */
    g_usr1_seen = 0;
    struct sigaction sa, old_sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_handler = rt_m65_usr1_handler;
    sigemptyset(&sa.sa_mask);
    sigaction(SIGUSR1, &sa, &old_sa);

    uint64_t after[8] = {0};
    __m512i saved = _mm512_loadu_si512((const void *)a);
    __asm__ volatile ("" : "+v"(saved));
    raise(SIGUSR1);
    __asm__ volatile ("" : "+v"(saved));
    _mm512_storeu_si512((void *)after, saved);
    sigaction(SIGUSR1, &old_sa, NULL);

    bool pres_ok = (g_usr1_seen == 1 && memcmp(a, after, sizeof(a)) == 0);
    *signal_preserve_ok = pres_ok;
    return math_ok;
}

static bool verify_clzero_64b(void) {
    /* 192 bytes aligned to 64B: [guard 64B (0xA5) | target 64B (0x5A) | guard 64B (0xA5)]. */
    _Alignas(64) uint8_t buf[192];
    memset(buf, 0xA5, 64);
    memset(buf + 64, 0x5A, 64);
    memset(buf + 128, 0xA5, 64);

    void *target = buf + 64;
    /* Encode CLZERO (0F 01 FC, operand in RAX) directly so older binutils work too. */
    __asm__ volatile (".byte 0x0f, 0x01, 0xfc" : : "a"(target) : "memory");

    for (int i = 0; i < 64; i++) {
        if (buf[i] != 0xA5 || buf[64 + i] != 0x00 || buf[128 + i] != 0xA5) {
            return false;
        }
    }
    return true;
}

static bool verify_erms_rep_stosb(void) {
    uint8_t buf[192];
    memset(buf, 0xC3, 64);
    memset(buf + 64, 0x7E, 64);
    memset(buf + 128, 0xC3, 64);

    void *dst = buf + 64;
    size_t cnt = 64;
    __asm__ volatile ("rep stosb" : "+D"(dst), "+c"(cnt) : "a"(0) : "memory");

    for (int i = 0; i < 64; i++) {
        if (buf[i] != 0xC3 || buf[64 + i] != 0x00 || buf[128 + i] != 0xC3) {
            return false;
        }
    }
    return true;
}

static bool verify_rdrand(void) {
    for (int i = 0; i < 16; i++) {
        uint64_t val = 0;
        unsigned char ok = 0;
        __asm__ volatile ("rdrand %0; setc %1" : "=r"(val), "=qm"(ok));
        if (ok && val != 0) {
            return true;
        }
    }
    return false;
}

static bool verify_rdseed(void) {
    for (int i = 0; i < 16; i++) {
        uint64_t val = 0;
        unsigned char ok = 0;
        __asm__ volatile ("rdseed %0; setc %1" : "=r"(val), "=qm"(ok));
        if (ok && val != 0) {
            return true;
        }
    }
    return false;
}
#endif

static int run_cpu_features_mode(void) {
#if defined(__x86_64__)
    unsigned int eax = 0, ebx = 0, ecx = 0, edx = 0;
    unsigned int max_basic = __get_cpuid_max(0, NULL);
    unsigned int max_ext = __get_cpuid_max(0x80000000u, NULL);

    char vendor[13] = {0};
    if (max_basic > 0) {
        __cpuid(0, eax, ebx, ecx, edx);
        memcpy(vendor + 0, &ebx, 4);
        memcpy(vendor + 4, &edx, 4);
        memcpy(vendor + 8, &ecx, 4);
    }

    unsigned int family = 0, model = 0, stepping = 0;
    bool tsc = false, tsc_deadline = false, sse4_2 = false, avx = false;
    bool xsave = false, osxsave = false, fma = false, rdrand = false;
    if (max_basic >= 1) {
        __cpuid(1, eax, ebx, ecx, edx);
        stepping = eax & 0xFu;
        unsigned int base_model = (eax >> 4) & 0xFu;
        unsigned int base_family = (eax >> 8) & 0xFu;
        unsigned int ext_model = (eax >> 16) & 0xFu;
        unsigned int ext_family = (eax >> 20) & 0xFFu;
        family = (base_family == 0xFu) ? (base_family + ext_family) : base_family;
        model = (base_family == 6 || base_family == 0xFu) ? ((ext_model << 4) | base_model) : base_model;
        tsc = (edx & (1u << 4)) != 0;
        sse4_2 = (ecx & (1u << 20)) != 0;
        tsc_deadline = (ecx & (1u << 24)) != 0;
        xsave = (ecx & (1u << 26)) != 0;
        osxsave = (ecx & (1u << 27)) != 0;
        avx = (ecx & (1u << 28)) != 0;
        fma = (ecx & (1u << 12)) != 0;
        rdrand = (ecx & (1u << 30)) != 0;
    }

    bool arat = false;
    if (max_basic >= 6) {
        __cpuid(6, eax, ebx, ecx, edx);
        arat = (eax & (1u << 2)) != 0;
    }

    bool fsgsbase = false, bmi1 = false, avx2 = false, bmi2 = false, erms = false;
    bool invpcid = false, avx512f = false, avx512dq = false, rdseed = false, adx = false;
    bool clflushopt = false, clwb = false, sha_ni = false, avx512bw = false, avx512vl = false;
    bool avx512_vbmi = false, pku = false, ospke = false, avx512_vbmi2 = false;
    bool gfni = false, vaes = false, vpclmulqdq = false, avx512_vnni = false;
    bool avx512_vpopcntdq = false, rdpid = false, fsrm = false;
    if (max_basic >= 7) {
        __cpuid_count(7, 0, eax, ebx, ecx, edx);
        fsgsbase = (ebx & (1u << 0)) != 0;
        bmi1 = (ebx & (1u << 3)) != 0;
        avx2 = (ebx & (1u << 5)) != 0;
        bmi2 = (ebx & (1u << 8)) != 0;
        erms = (ebx & (1u << 9)) != 0;
        invpcid = (ebx & (1u << 10)) != 0;
        avx512f = (ebx & (1u << 16)) != 0;
        avx512dq = (ebx & (1u << 17)) != 0;
        rdseed = (ebx & (1u << 18)) != 0;
        adx = (ebx & (1u << 19)) != 0;
        clflushopt = (ebx & (1u << 23)) != 0;
        clwb = (ebx & (1u << 24)) != 0;
        sha_ni = (ebx & (1u << 29)) != 0;
        avx512bw = (ebx & (1u << 30)) != 0;
        avx512vl = (ebx & (1u << 31)) != 0;

        avx512_vbmi = (ecx & (1u << 1)) != 0;
        pku = (ecx & (1u << 3)) != 0;
        ospke = (ecx & (1u << 4)) != 0;
        avx512_vbmi2 = (ecx & (1u << 6)) != 0;
        gfni = (ecx & (1u << 8)) != 0;
        vaes = (ecx & (1u << 9)) != 0;
        vpclmulqdq = (ecx & (1u << 10)) != 0;
        avx512_vnni = (ecx & (1u << 11)) != 0;
        avx512_vpopcntdq = (ecx & (1u << 14)) != 0;
        rdpid = (ecx & (1u << 22)) != 0;

        fsrm = (edx & (1u << 4)) != 0;
    }

    bool xsaveopt = false, xsavec = false, xsaves = false;
    uint32_t xsave_size = 0;
    uint64_t xcr0 = 0;
    if (max_basic >= 0x0Du && xsave) {
        __cpuid_count(0x0Du, 0, eax, ebx, ecx, edx);
        xsave_size = ecx;
        __cpuid_count(0x0Du, 1, eax, ebx, ecx, edx);
        xsaveopt = (eax & (1u << 0)) != 0;
        xsavec = (eax & (1u << 1)) != 0;
        xsaves = (eax & (1u << 3)) != 0;
        if (osxsave) {
            xcr0 = read_xcr0();
        }
    }

    bool pdpe1gb = false, rdtscp = false, invariant_tsc = false, clzero = false;
    if (max_ext >= 0x80000001u) {
        __cpuid(0x80000001u, eax, ebx, ecx, edx);
        pdpe1gb = (edx & (1u << 26)) != 0;
        rdtscp = (edx & (1u << 27)) != 0;
    }
    if (max_ext >= 0x80000007u) {
        __cpuid(0x80000007u, eax, ebx, ecx, edx);
        invariant_tsc = (edx & (1u << 8)) != 0;
    }
    if (max_ext >= 0x80000008u) {
        __cpuid(0x80000008u, eax, ebx, ecx, edx);
        clzero = (ebx & (1u << 0)) != 0;
    }

    /* Live runtime parity checks (strictly gated by CPUID + XCR0). */
    bool tsc_monotonic_ok = true;
    if (tsc) {
        uint64_t prev = read_rdtsc();
        for (int i = 0; i < 1000; i++) {
            uint64_t cur = read_rdtsc();
            if (cur < prev) {
                tsc_monotonic_ok = false;
                break;
            }
            prev = cur;
        }
    } else {
        tsc_monotonic_ok = false;
    }

    bool rdtscp_ok = false;
    if (rdtscp) {
        uint32_t aux = 0;
        uint64_t t1 = read_rdtscp(&aux);
        uint64_t t2 = read_rdtscp(&aux);
        rdtscp_ok = (t2 >= t1);
    }

    bool os_avx = osxsave && ((xcr0 & 0x06ULL) == 0x06ULL);
    bool os_avx512 = osxsave && ((xcr0 & 0xE6ULL) == 0xE6ULL);

    const char *avx2_status = "unsupported";
    bool avx2_sig_preserve = false;
    if (avx2 && os_avx) {
        bool math_ok = verify_avx2_parity_and_signal_preserve(&avx2_sig_preserve);
        avx2_status = (math_ok && avx2_sig_preserve) ? "pass" : "fail";
    }

    const char *avx512_status = "unsupported";
    bool avx512_sig_preserve = false;
    if (avx512f && os_avx512) {
        bool math_ok = verify_avx512f_parity_and_signal_preserve(&avx512_sig_preserve);
        avx512_status = (math_ok && avx512_sig_preserve) ? "pass" : "fail";
    }

    const char *clzero_status = "unsupported";
    if (clzero) {
        clzero_status = verify_clzero_64b() ? "pass" : "fail";
    }

    const char *erms_status = verify_erms_rep_stosb() ? "pass" : "fail";
    const char *rdrand_status = rdrand ? (verify_rdrand() ? "pass" : "fail") : "unsupported";
    const char *rdseed_status = rdseed ? (verify_rdseed() ? "pass" : "fail") : "unsupported";

    bool overall_ok = tsc_monotonic_ok &&
                      (!rdtscp || rdtscp_ok) &&
                      strcmp(avx2_status, "fail") != 0 &&
                      strcmp(avx512_status, "fail") != 0 &&
                      strcmp(clzero_status, "fail") != 0 &&
                      strcmp(erms_status, "fail") != 0 &&
                      strcmp(rdrand_status, "fail") != 0 &&
                      strcmp(rdseed_status, "fail") != 0;

    printf(
        "CURIE_RT_BENCH_JSON={"
        "\"mode\":\"cpu-features\","
        "\"cpu_features\":{"
            "\"vendor\":\"%s\",\"family\":%u,\"model\":%u,\"stepping\":%u,"
            "\"timers\":{"
                "\"tsc\":%s,\"invariant_tsc\":%s,\"tsc_deadline\":%s,\"arat\":%s,"
                "\"rdtscp\":%s,\"rdpid\":%s,\"tsc_monotonic_ok\":%s,\"rdtscp_ok\":%s"
            "},"
            "\"xsave\":{"
                "\"xsave\":%s,\"osxsave\":%s,\"xsaveopt\":%s,\"xsavec\":%s,\"xsaves\":%s,"
                "\"xcr0\":\"0x%" PRIx64 "\",\"xsave_size_bytes\":%" PRIu32 ","
                "\"os_avx\":%s,\"os_avx512\":%s"
            "},"
            "\"simd_crypto\":{"
                "\"sse4_2\":%s,\"avx\":%s,\"avx2\":%s,\"fma\":%s,\"bmi1\":%s,\"bmi2\":%s,\"adx\":%s,"
                "\"avx512f\":%s,\"avx512dq\":%s,\"avx512bw\":%s,\"avx512vl\":%s,"
                "\"avx512_vnni\":%s,\"avx512_vbmi\":%s,\"avx512_vbmi2\":%s,\"avx512_vpopcntdq\":%s,"
                "\"vaes\":%s,\"vpclmulqdq\":%s,\"gfni\":%s,\"sha_ni\":%s"
            "},"
            "\"memory_security\":{"
                "\"erms\":%s,\"fsrm\":%s,\"clzero\":%s,\"clflushopt\":%s,\"clwb\":%s,"
                "\"fsgsbase\":%s,\"invpcid\":%s,\"pku\":%s,\"ospke\":%s,"
                "\"rdrand\":%s,\"rdseed\":%s,\"pdpe1gb\":%s"
            "},"
            "\"parity_checks\":{"
                "\"avx2_status\":\"%s\",\"avx2_signal_preserve\":%s,"
                "\"avx512f_status\":\"%s\",\"avx512f_signal_preserve\":%s,"
                "\"clzero_status\":\"%s\",\"erms_status\":\"%s\","
                "\"rdrand_status\":\"%s\",\"rdseed_status\":\"%s\""
            "}"
        "}}\n",
        vendor, family, model, stepping,
        tsc ? "true" : "false", invariant_tsc ? "true" : "false",
        tsc_deadline ? "true" : "false", arat ? "true" : "false",
        rdtscp ? "true" : "false", rdpid ? "true" : "false",
        tsc_monotonic_ok ? "true" : "false", rdtscp_ok ? "true" : "false",
        xsave ? "true" : "false", osxsave ? "true" : "false",
        xsaveopt ? "true" : "false", xsavec ? "true" : "false", xsaves ? "true" : "false",
        xcr0, xsave_size, os_avx ? "true" : "false", os_avx512 ? "true" : "false",
        sse4_2 ? "true" : "false", avx ? "true" : "false", avx2 ? "true" : "false",
        fma ? "true" : "false", bmi1 ? "true" : "false", bmi2 ? "true" : "false", adx ? "true" : "false",
        avx512f ? "true" : "false", avx512dq ? "true" : "false",
        avx512bw ? "true" : "false", avx512vl ? "true" : "false",
        avx512_vnni ? "true" : "false", avx512_vbmi ? "true" : "false",
        avx512_vbmi2 ? "true" : "false", avx512_vpopcntdq ? "true" : "false",
        vaes ? "true" : "false", vpclmulqdq ? "true" : "false",
        gfni ? "true" : "false", sha_ni ? "true" : "false",
        erms ? "true" : "false", fsrm ? "true" : "false", clzero ? "true" : "false",
        clflushopt ? "true" : "false", clwb ? "true" : "false",
        fsgsbase ? "true" : "false", invpcid ? "true" : "false",
        pku ? "true" : "false", ospke ? "true" : "false",
        rdrand ? "true" : "false", rdseed ? "true" : "false", pdpe1gb ? "true" : "false",
        avx2_status, avx2_sig_preserve ? "true" : "false",
        avx512_status, avx512_sig_preserve ? "true" : "false",
        clzero_status, erms_status, rdrand_status, rdseed_status
    );
    fflush(stdout);
    return overall_ok ? 0 : 1;
#else
    printf("CURIE_RT_BENCH_JSON={\"mode\":\"cpu-features\",\"cpu_features\":{\"vendor\":\"non-x86_64\"}}\n");
    fflush(stdout);
    return 0;
#endif
}

#ifndef PR_MOSS_SET_FAULT_POLICY
#define PR_MOSS_SET_FAULT_POLICY 0x4d4f5353UL
#endif
#ifndef SYS_pkey_alloc
#define SYS_pkey_alloc 330
#endif
#ifndef SYS_pkey_free
#define SYS_pkey_free 331
#endif

static int run_fault_policy_mode(void) {
    errno = 0;
    int rc = prctl((int)PR_MOSS_SET_FAULT_POLICY, 1UL, 0UL, 0UL, 0UL);
    int saved_err = errno;
    if (rc != 0) {
        bool unsupported = (saved_err == EINVAL || saved_err == ENOSYS || saved_err == EOPNOTSUPP);
        printf(
            "CURIE_RT_BENCH_JSON={\"mode\":\"fault-policy\",\"fault_policy\":{"
            "\"status\":\"%s\",\"supported\":false,\"errno\":%d,\"detail\":\"%s\"}}\n",
            unsupported ? "skip" : "fail",
            saved_err,
            unsupported ? "PR_MOSS_SET_FAULT_POLICY not supported on host kernel" : "prctl(PR_MOSS_SET_FAULT_POLICY) failed"
        );
        fflush(stdout);
        return unsupported ? 0 : 1;
    }
    printf(
        "CURIE_RT_BENCH_JSON={\"mode\":\"fault-policy\",\"fault_policy\":{"
        "\"status\":\"pass\",\"supported\":true,\"errno\":0,\"detail\":\"PR_MOSS_SET_FAULT_POLICY enabled\"}}\n"
    );
    fflush(stdout);
    return 0;
}

static int run_pku_probe_mode(void) {
#if defined(__x86_64__)
    unsigned int eax = 0, ebx = 0, ecx = 0, edx = 0;
    __cpuid(0, eax, ebx, ecx, edx);
    bool pku_cpuid = false;
    bool ospke = false;
    if (eax >= 7u) {
        __cpuid_count(7u, 0u, eax, ebx, ecx, edx);
        pku_cpuid = (ecx & (1u << 3)) != 0;
        ospke = (ecx & (1u << 4)) != 0;
    }
    if (!pku_cpuid || !ospke) {
        printf(
            "CURIE_RT_BENCH_JSON={\"mode\":\"pku-probe\",\"pku_probe\":{"
            "\"status\":\"skip\",\"supported\":false,\"pku_cpuid\":%s,\"ospke\":%s,\"pkey\":-1,\"detail\":\"PKU/OSPKE disabled in guest CPUID\"}}\n",
            pku_cpuid ? "true" : "false",
            ospke ? "true" : "false"
        );
        fflush(stdout);
        return 0;
    }
    int pkey = (int)syscall(SYS_pkey_alloc, 0U, 0U);
    if (pkey < 0) {
        int e = errno;
        bool unsup = (e == ENOSYS || e == EINVAL || e == ENOSPC);
        printf(
            "CURIE_RT_BENCH_JSON={\"mode\":\"pku-probe\",\"pku_probe\":{"
            "\"status\":\"%s\",\"supported\":false,\"pku_cpuid\":true,\"ospke\":true,\"pkey\":-1,\"errno\":%d,\"detail\":\"pkey_alloc unavailable\"}}\n",
            unsup ? "skip" : "fail",
            e
        );
        fflush(stdout);
        return unsup ? 0 : 1;
    }
    uint32_t pkru_before = 0;
    __asm__ volatile("xorl %%ecx, %%ecx; rdpkru" : "=a"(pkru_before) : : "edx", "ecx");
    uint32_t mask = 0x3u << (unsigned)(pkey * 2);
    uint32_t pkru_set = pkru_before | mask;
    __asm__ volatile("xorl %%ecx, %%ecx; xorl %%edx, %%edx; wrpkru" : : "a"(pkru_set) : "ecx", "edx");
    uint32_t pkru_after = 0;
    __asm__ volatile("xorl %%ecx, %%ecx; rdpkru" : "=a"(pkru_after) : : "edx", "ecx");
    __asm__ volatile("xorl %%ecx, %%ecx; xorl %%edx, %%edx; wrpkru" : : "a"(pkru_before) : "ecx", "edx");
    (void)syscall(SYS_pkey_free, pkey);
    bool ok_pku = ((pkru_after & mask) == mask);
    printf(
        "CURIE_RT_BENCH_JSON={\"mode\":\"pku-probe\",\"pku_probe\":{"
        "\"status\":\"%s\",\"supported\":true,\"pku_cpuid\":true,\"ospke\":true,\"pkey\":%d,\"detail\":\"%s\"}}\n",
        ok_pku ? "pass" : "fail",
        pkey,
        ok_pku ? "RDPKRU/WRPKRU + pkey_alloc verified" : "WRPKRU readback mismatch"
    );
    fflush(stdout);
    return ok_pku ? 0 : 1;
#else
    printf("CURIE_RT_BENCH_JSON={\"mode\":\"pku-probe\",\"pku_probe\":{\"status\":\"skip\",\"supported\":false,\"detail\":\"x86_64 only\"}}\n");
    fflush(stdout);
    return 0;
#endif
}

int main(int argc, char **argv) {
    size_t loops = 300;
    int64_t interval_us = 1000;
    size_t pi_iters = 60;
    size_t dl_loops = 40;
    bool segv_recovery_mode = false;
    bool cpu_features_mode = false;
    bool fault_policy_mode = false;
    bool pku_probe_mode = false;
    bool cpu_load_mode = false;

    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--cpu-load") == 0) {
            cpu_load_mode = true;
        } else if (strcmp(argv[i], "--segv-recovery") == 0) {
            segv_recovery_mode = true;
        } else if (strcmp(argv[i], "--cpu-features") == 0) {
            cpu_features_mode = true;
        } else if (strcmp(argv[i], "--fault-policy") == 0) {
            fault_policy_mode = true;
        } else if (strcmp(argv[i], "--pku-probe") == 0) {
            pku_probe_mode = true;
        } else if (strcmp(argv[i], "--loops") == 0 && i + 1 < argc) {
            loops = (size_t)strtoull(argv[++i], NULL, 10);
        } else if (strcmp(argv[i], "--interval-us") == 0 && i + 1 < argc) {
            interval_us = strtoll(argv[++i], NULL, 10);
        } else if (strcmp(argv[i], "--pi-iters") == 0 && i + 1 < argc) {
            pi_iters = (size_t)strtoull(argv[++i], NULL, 10);
        } else if (strcmp(argv[i], "--dl-loops") == 0 && i + 1 < argc) {
            dl_loops = (size_t)strtoull(argv[++i], NULL, 10);
        }
    }

    if (getpid() == 1) {
        (void)mkdir("/proc", 0755);
        (void)mount("proc", "/proc", "proc", 0, NULL);
        FILE *cmdfp = fopen("/proc/cmdline", "r");
        if (cmdfp) {
            char cmdbuf[1024];
            if (fgets(cmdbuf, sizeof(cmdbuf), cmdfp)) {
                if (strstr(cmdbuf, "curie_rt_mode=cpu-load") != NULL) {
                    cpu_load_mode = true;
                } else if (strstr(cmdbuf, "curie_rt_mode=segv-recovery") != NULL) {
                    segv_recovery_mode = true;
                } else if (strstr(cmdbuf, "curie_rt_mode=cpu-features") != NULL) {
                    cpu_features_mode = true;
                } else if (strstr(cmdbuf, "curie_rt_mode=fault-policy") != NULL) {
                    fault_policy_mode = true;
                } else if (strstr(cmdbuf, "curie_rt_mode=pku-probe") != NULL) {
                    pku_probe_mode = true;
                }
                const char *p;
                if ((p = strstr(cmdbuf, "curie_rt_loops=")) != NULL) {
                    loops = (size_t)strtoull(p + 15, NULL, 10);
                }
                if ((p = strstr(cmdbuf, "curie_rt_interval_us=")) != NULL) {
                    interval_us = strtoll(p + 21, NULL, 10);
                }
                if ((p = strstr(cmdbuf, "curie_rt_pi_iters=")) != NULL) {
                    pi_iters = (size_t)strtoull(p + 18, NULL, 10);
                }
                if ((p = strstr(cmdbuf, "curie_rt_dl_loops=")) != NULL) {
                    dl_loops = (size_t)strtoull(p + 18, NULL, 10);
                }
            }
            fclose(cmdfp);
        }
    }

    if (fault_policy_mode) {
        int rc = run_fault_policy_mode();
        if (getpid() == 1) {
            printf("CURIE_FC_EXIT=%d\n", rc);
            fflush(stdout);
        }
        return rc;
    }

    if (pku_probe_mode) {
        int rc = run_pku_probe_mode();
        if (getpid() == 1) {
            printf("CURIE_FC_EXIT=%d\n", rc);
            fflush(stdout);
        }
        return rc;
    }

    if (cpu_features_mode) {
        int rc = run_cpu_features_mode();
        if (getpid() == 1) {
            printf("CURIE_FC_EXIT=%d\n", rc);
            fflush(stdout);
        }
        return rc;
    }

    if (segv_recovery_mode) {
        struct segv_recovery_report r = run_segv_recovery_suite();
        bool case2_ok = r.guard_mprotect_pass && r.ucontext_rip_pass &&
                        r.altstack_overflow_pass && r.altstack_sp_verified;
        bool uffd_failed = (strcmp(r.uffd_status, "fail") == 0);
        printf(
            "CURIE_RT_BENCH_JSON={"
            "\"mode\":\"segv-recovery\","
            "\"segv_recovery\":{"
                "\"fail_closed_default\":{\"status\":\"%s\",\"signal\":%d},"
                "\"sigsegv_seh_guard_page\":{"
                    "\"status\":\"%s\","
                    "\"guard_page_mprotect_retry\":%s,"
                    "\"ucontext_rip_mutation\":%s,"
                    "\"altstack_stack_overflow\":%s,"
                    "\"altstack_sp_verified\":%s"
                "},"
                "\"userfaultfd_user_mode\":{"
                    "\"status\":\"%s\",\"errno\":%d,"
                    "\"copy_ok\":%s,\"zeropage_ok\":%s,\"faults_handled\":%d"
                "},"
                "\"anti_livelock_budget\":{"
                    "\"status\":\"%s\",\"budget\":%" PRIu32 ",\"faults_seen\":%" PRIu32 ",\"signal\":%d"
                "}"
            "}}\n",
            r.fail_closed_pass ? "pass" : "fail",
            r.fail_closed_sig,
            case2_ok ? "pass" : "fail",
            r.guard_mprotect_pass ? "true" : "false",
            r.ucontext_rip_pass ? "true" : "false",
            r.altstack_overflow_pass ? "true" : "false",
            r.altstack_sp_verified ? "true" : "false",
            r.uffd_status,
            r.uffd_errno,
            r.uffd_copy_ok ? "true" : "false",
            r.uffd_zeropage_ok ? "true" : "false",
            r.uffd_faults_handled,
            r.anti_livelock_pass ? "pass" : "fail",
            r.anti_livelock_budget,
            r.anti_livelock_faults,
            r.anti_livelock_sig
        );
        fflush(stdout);
        int rc = (r.fail_closed_pass && case2_ok && r.anti_livelock_pass && !uffd_failed) ? 0 : 1;
        if (getpid() == 1) {
            printf("CURIE_FC_EXIT=%d\n", rc);
            fflush(stdout);
        }
        return rc;
    }

    if (cpu_load_mode) {
        int rc = run_cpu_load(loops, interval_us);
        if (getpid() == 1)
            printf("CURIE_FC_EXIT=%d\n", rc);
        fflush(stdout);
        return rc;
    }
    if (loops < 10) loops = 10;
    if (interval_us < 100) interval_us = 100;
    if (pi_iters < 5) pi_iters = 5;
    if (dl_loops < 5) dl_loops = 5;

    struct cyclic_result cyc = run_cyclictest(loops, interval_us * 1000LL, NULL, NULL);
    if (!cyc.loops) {
        if (getpid() == 1) {
            printf("CURIE_FC_EXIT=1\n");
            fflush(stdout);
        }
        return 1;
    }
    struct pi_result pi = run_pi_mutex_test(pi_iters);
    struct dl_result dl = run_sched_deadline_test(dl_loops);

    printf("CURIE_RT_BENCH_JSON={");
    print_cyclic("cyclictest", cyc);
    printf(
        ",\"pi_mutex\":{"
            "\"status\":\"%s\",\"errno\":%d,\"sched_fifo\":%s,\"completed\":%zu,"
            "\"min_ns\":%" PRId64 ",\"p50_ns\":%" PRId64 ",\"p99_ns\":%" PRId64 ",\"max_ns\":%" PRId64
        "},"
        "\"sched_deadline\":{"
            "\"status\":\"%s\",\"errno\":%d,\"loops\":%zu,\"period_ns\":%" PRId64 ","
            "\"runtime_ns\":%" PRId64 ",\"overruns\":%zu,"
            "\"min_ns\":%" PRId64 ",\"p50_ns\":%" PRId64 ",\"p99_ns\":%" PRId64 ",\"max_ns\":%" PRId64
        "}}\n",
        pi.status, pi.err, pi.sched_fifo ? "true" : "false", pi.completed,
        pi.stats.min_ns, pi.stats.p50_ns, pi.stats.p99_ns, pi.stats.max_ns,
        dl.status, dl.err, dl.loops, dl.period_ns, dl.runtime_ns, dl.overruns,
        dl.stats.min_ns, dl.stats.p50_ns, dl.stats.p99_ns, dl.stats.max_ns
    );
    fflush(stdout);

    int rc = 0;
    if (strcmp(pi.status, "fail") == 0 || strcmp(dl.status, "fail") == 0) {
        rc = 1;
    }
    if (getpid() == 1) {
        printf("CURIE_FC_EXIT=%d\n", rc);
        fflush(stdout);
    }
    return rc;
}
