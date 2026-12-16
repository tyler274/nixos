/*
 * Curie M7.5c RT-Faults Chaos Monkey Guest (`curie-chaos-monkey-guest`).
 *
 * 100% static musl x86_64 binary that drives seeded fault storms
 * (`FailClosed`, `SA_SIGINFO|SA_ONSTACK` recovery, `SafeResumeCheckpoint`,
 * `RestartPartition`) alongside a background `clock_nanosleep` latency probe,
 * and reads `/proc/kdebug` Health Monitor telemetry on Moss (graceful
 * Linux fallback when `PR_MOSS_SET_FAULT_POLICY` is absent).
 */

#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/mount.h>
#include <sys/prctl.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#define PR_MOSS_SET_FAULT_POLICY 0x4d4f5353UL
#define PR_MOSS_GET_FAULT_POLICY 0x4d4f5354UL
#define PR_MOSS_SET_CHECKPOINT 0x4d4f5355UL

static volatile int g_stop_latency = 0;
static uint64_t g_max_jitter_us = 0;
static void * volatile g_fault_page = NULL;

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

static void *latency_thread(void *arg) {
    (void)arg;
    struct timespec req = {.tv_sec = 0, .tv_nsec = 1000000L}; /* 1 ms */
    while (!g_stop_latency) {
        struct timespec t0, t1;
        clock_gettime(CLOCK_MONOTONIC, &t0);
        clock_nanosleep(CLOCK_MONOTONIC, 0, &req, NULL);
        clock_gettime(CLOCK_MONOTONIC, &t1);
        int64_t dt_ns = (int64_t)(t1.tv_sec - t0.tv_sec) * 1000000000LL + (t1.tv_nsec - t0.tv_nsec);
        int64_t jitter_ns = dt_ns > req.tv_nsec ? (dt_ns - req.tv_nsec) : 0;
        uint64_t jitter_us = (uint64_t)(jitter_ns / 1000);
        if (jitter_us > g_max_jitter_us) {
            g_max_jitter_us = jitter_us;
        }
    }
    return NULL;
}

static void segv_recover_handler(int sig, siginfo_t *si, void *uctx) {
    (void)sig;
    (void)uctx;
    if (g_fault_page != NULL && si != NULL &&
        (uintptr_t)si->si_addr >= (uintptr_t)g_fault_page &&
        (uintptr_t)si->si_addr < (uintptr_t)g_fault_page + 4096) {
        mprotect((void *)g_fault_page, 4096, PROT_READ | PROT_WRITE);
        return;
    }
    _exit(99);
}

static int run_segv_recover_child(void) {
    pid_t pid = fork();
    if (pid < 0) {
        return -1;
    }
    if (pid == 0) {
        static uint8_t altstack[65536];
        stack_t ss = {.ss_sp = altstack, .ss_size = sizeof(altstack), .ss_flags = 0};
        if (sigaltstack(&ss, NULL) != 0) {
            _exit(4);
        }

        struct sigaction sa;
        memset(&sa, 0, sizeof(sa));
        sa.sa_sigaction = segv_recover_handler;
        sa.sa_flags = SA_SIGINFO | SA_ONSTACK;
        sigemptyset(&sa.sa_mask);
        sigaction(SIGSEGV, &sa, NULL);

        void *p = mmap(NULL, 4096, PROT_NONE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
        if (p == MAP_FAILED) {
            _exit(2);
        }
        g_fault_page = p;
        volatile uint8_t *vp = (volatile uint8_t *)p;
        *vp = 0x5A;
        int ok = (*vp == 0x5A) ? 0 : 3;
        munmap(p, 4096);
        _exit(ok);
    }
    int status = 0;
    if (waitpid(pid, &status, 0) < 0) {
        return -1;
    }
    if (!(WIFEXITED(status) && WEXITSTATUS(status) == 0)) {
        fprintf(stderr, "segv_recover_child failed status=0x%x\n", status);
        return -1;
    }
    return 0;
}

static int run_fail_closed_child(int moss_supported) {
    pid_t pid = fork();
    if (pid < 0) {
        return -1;
    }
    if (pid == 0) {
        if (moss_supported) {
            prctl((int)PR_MOSS_SET_FAULT_POLICY, 0UL, 0UL, 0UL, 0UL);
        }
        void *p = mmap(NULL, 4096, PROT_NONE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
        if (p != MAP_FAILED) {
            volatile uint8_t *vp = (volatile uint8_t *)p;
            *vp = 1;
        }
        raise(SIGSEGV);
        _exit(0);
    }
    int status = 0;
    if (waitpid(pid, &status, 0) < 0) {
        return -1;
    }
    if (!(!WIFEXITED(status) || WEXITSTATUS(status) != 0)) {
        fprintf(stderr, "fail_closed_child unexpectedly exited 0\n");
        return -1;
    }
    return 0;
}

static int run_moss_checkpoint_child(void) {
    pid_t pid = fork();
    if (pid < 0) {
        return -1;
    }
    if (pid == 0) {
        void *p = mmap(NULL, 4096, PROT_NONE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
        if (p == MAP_FAILED) {
            _exit(10);
        }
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
#else
        rc = prctl((int)PR_MOSS_SET_FAULT_POLICY, 3UL, 0UL, 0UL, 0UL);
#endif
        if (rc == 0) {
            volatile uint8_t *vp = (volatile uint8_t *)p;
            *vp = 1;
            _exit(11);
        }
        if (rc == 1) {
            munmap(p, 4096);
            _exit(0);
        }
        _exit(12);
    }
    int status = 0;
    if (waitpid(pid, &status, 0) < 0) {
        return -1;
    }
    if (!(WIFEXITED(status) && WEXITSTATUS(status) == 0)) {
        fprintf(stderr, "moss_checkpoint_child failed status=0x%x\n", status);
        return -1;
    }
    return 0;
}

static void parse_cmdline(uint64_t *seed, int *rounds) {
    mkdir("/proc", 0555);
    mount("proc", "/proc", "proc", 0, NULL);
    FILE *fp = fopen("/proc/cmdline", "r");
    if (!fp) {
        return;
    }
    char buf[1024];
    if (fgets(buf, sizeof(buf), fp)) {
        char *p = strstr(buf, "curie_chaos_seed=");
        if (p) {
            *seed = strtoull(p + strlen("curie_chaos_seed="), NULL, 10);
        }
        p = strstr(buf, "curie_chaos_rounds=");
        if (p) {
            int r = atoi(p + strlen("curie_chaos_rounds="));
            if (r > 0 && r <= 64) {
                *rounds = r;
            }
        }
    }
    fclose(fp);
}

int main(int argc, char **argv) {
    uint64_t seed = 1;
    int rounds = 8;
    parse_cmdline(&seed, &rounds);

    for (int i = 1; i + 1 < argc; i++) {
        if (strcmp(argv[i], "--seed") == 0) {
            seed = strtoull(argv[i + 1], NULL, 10);
            i++;
        } else if (strcmp(argv[i], "--rounds") == 0) {
            int r = atoi(argv[i + 1]);
            if (r > 0 && r <= 64) {
                rounds = r;
            }
            i++;
        }
    }

    errno = 0;
    int moss_rc = prctl((int)PR_MOSS_GET_FAULT_POLICY, 0UL, 0UL, 0UL, 0UL);
    int moss_supported = (moss_rc >= 0);

    pthread_t th;
    int th_ok = (pthread_create(&th, NULL, latency_thread, NULL) == 0);

    int passed_rounds = 0;
    int failed_rounds = 0;
    uint64_t rng = seed ^ 0x9e3779b97f4a7c15ULL;

    for (int i = 0; i < rounds; i++) {
        uint64_t r = xorshift64(&rng);
        int rc = 0;
        if (moss_supported) {
            int mode = (int)(r % 3);
            if (mode == 0) {
                rc = run_segv_recover_child();
            } else if (mode == 1) {
                rc = run_fail_closed_child(1);
            } else {
                rc = run_moss_checkpoint_child();
            }
        } else {
            rc = ((r & 1) == 0) ? run_segv_recover_child() : run_fail_closed_child(0);
        }
        if (rc == 0) {
            passed_rounds++;
        } else {
            failed_rounds++;
        }
    }

    g_stop_latency = 1;
    if (th_ok) {
        pthread_join(th, NULL);
    }

    int kdebug_present = 0;
    FILE *kfp = fopen("/proc/kdebug", "r");
    if (kfp) {
        char kbuf[256];
        if (fgets(kbuf, sizeof(kbuf), kfp)) {
            kdebug_present = 1;
        }
        fclose(kfp);
    }

    int overall_ok = (failed_rounds == 0);
    printf(
        "CURIE_CHAOS_RT_JSON={\"mode\":\"rt-faults\",\"seed\":%llu,"
        "\"moss_fault_policy_supported\":%s,\"kdebug_present\":%s,"
        "\"rounds_completed\":%d,\"rounds_failed\":%d,\"max_jitter_us\":%llu,"
        "\"status\":\"%s\"}\n",
        (unsigned long long)seed,
        moss_supported ? "true" : "false",
        kdebug_present ? "true" : "false",
        passed_rounds,
        failed_rounds,
        (unsigned long long)g_max_jitter_us,
        overall_ok ? "pass" : "fail"
    );
    printf("CURIE_FC_EXIT=%d\n", overall_ok ? 0 : 1);
    fflush(stdout);
    return overall_ok ? 0 : 1;
}
