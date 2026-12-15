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
#include <inttypes.h>
#include <pthread.h>
#include <sched.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/syscall.h>
#include <time.h>
#include <unistd.h>

#ifndef SCHED_DEADLINE
#define SCHED_DEADLINE 6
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

static struct cyclic_result run_cyclictest(size_t loops, int64_t interval_ns) {
    struct cyclic_result res;
    memset(&res, 0, sizeof(res));
    res.loops = loops;
    res.interval_ns = interval_ns;

    pin_cpu0();
    res.sched_fifo = set_fifo_prio(80);

    int64_t *samples = calloc(loops, sizeof(int64_t));
    if (!samples) {
        return res;
    }

    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    int64_t next_ns = ts_to_ns(now) + interval_ns;

    for (size_t i = 0; i < loops; i++) {
        struct timespec target = ns_to_ts(next_ns);
        while (clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &target, NULL) == EINTR) {
        }
        clock_gettime(CLOCK_MONOTONIC, &now);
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

    res.stats = compute_stats(samples, loops);
    free(samples);
    return res;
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

int main(int argc, char **argv) {
    size_t loops = 300;
    int64_t interval_us = 1000;
    size_t pi_iters = 60;
    size_t dl_loops = 40;

    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--loops") == 0 && i + 1 < argc) {
            loops = (size_t)strtoull(argv[++i], NULL, 10);
        } else if (strcmp(argv[i], "--interval-us") == 0 && i + 1 < argc) {
            interval_us = strtoll(argv[++i], NULL, 10);
        } else if (strcmp(argv[i], "--pi-iters") == 0 && i + 1 < argc) {
            pi_iters = (size_t)strtoull(argv[++i], NULL, 10);
        } else if (strcmp(argv[i], "--dl-loops") == 0 && i + 1 < argc) {
            dl_loops = (size_t)strtoull(argv[++i], NULL, 10);
        }
    }
    if (loops < 10) loops = 10;
    if (interval_us < 100) interval_us = 100;
    if (pi_iters < 5) pi_iters = 5;
    if (dl_loops < 5) dl_loops = 5;

    struct cyclic_result cyc = run_cyclictest(loops, interval_us * 1000LL);
    struct pi_result pi = run_pi_mutex_test(pi_iters);
    struct dl_result dl = run_sched_deadline_test(dl_loops);

    printf(
        "CURIE_RT_BENCH_JSON={"
        "\"cyclictest\":{"
            "\"loops\":%zu,\"interval_ns\":%" PRId64 ",\"sched_fifo\":%s,\"overruns\":%zu,"
            "\"min_ns\":%" PRId64 ",\"avg_ns\":%" PRId64 ",\"p50_ns\":%" PRId64 ","
            "\"p99_ns\":%" PRId64 ",\"p999_ns\":%" PRId64 ",\"max_ns\":%" PRId64
        "},"
        "\"pi_mutex\":{"
            "\"status\":\"%s\",\"errno\":%d,\"sched_fifo\":%s,\"completed\":%zu,"
            "\"min_ns\":%" PRId64 ",\"p50_ns\":%" PRId64 ",\"p99_ns\":%" PRId64 ",\"max_ns\":%" PRId64
        "},"
        "\"sched_deadline\":{"
            "\"status\":\"%s\",\"errno\":%d,\"loops\":%zu,\"period_ns\":%" PRId64 ","
            "\"runtime_ns\":%" PRId64 ",\"overruns\":%zu,"
            "\"min_ns\":%" PRId64 ",\"p50_ns\":%" PRId64 ",\"p99_ns\":%" PRId64 ",\"max_ns\":%" PRId64
        "}}\n",
        cyc.loops, cyc.interval_ns, cyc.sched_fifo ? "true" : "false", cyc.overruns,
        cyc.stats.min_ns, cyc.stats.avg_ns, cyc.stats.p50_ns,
        cyc.stats.p99_ns, cyc.stats.p999_ns, cyc.stats.max_ns,
        pi.status, pi.err, pi.sched_fifo ? "true" : "false", pi.completed,
        pi.stats.min_ns, pi.stats.p50_ns, pi.stats.p99_ns, pi.stats.max_ns,
        dl.status, dl.err, dl.loops, dl.period_ns, dl.runtime_ns, dl.overruns,
        dl.stats.min_ns, dl.stats.p50_ns, dl.stats.p99_ns, dl.stats.max_ns
    );
    fflush(stdout);

    if (strcmp(pi.status, "fail") == 0 || strcmp(dl.status, "fail") == 0) {
        return 1;
    }
    return 0;
}
