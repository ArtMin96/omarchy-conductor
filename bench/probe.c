/*
 * probe - interactive-app simulator for the Conductor benchmark suite.
 *
 * Every period (default 16667 us, 60 fps) the probe wakes on an absolute
 * CLOCK_MONOTONIC deadline, performs a fixed amount of CPU work (calibrated
 * once against thread CPU time, or given explicitly with --work-iters so that
 * OFF/ON runs do identical work), and records:
 *   wake latency  = actual wake time - scheduled wake time
 *   frame time    = work completion - scheduled wake time
 * A frame "misses" when it completes after its deadline (scheduled + period);
 * frames skipped because a previous frame overran also count as misses.
 *
 * Modes:  frame (default)  wake + work, as above
 *         wake             wake latency only (no work)
 *         calibrate        print {"work_iters": N} for --work-us and exit
 * Output: one JSON object on stdout. SIGTERM/SIGINT stop early and still print.
 * Memory: one preallocated sample buffer sized from the (capped) duration.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#define MAX_DURATION_S 3600.0
#define NSEC 1000000000LL

static volatile sig_atomic_t g_stop = 0;
static volatile uint64_t g_sink = 0;

static void on_signal(int sig) { (void)sig; g_stop = 1; }

static int64_t ts_ns(const struct timespec *t) { return (int64_t)t->tv_sec * NSEC + t->tv_nsec; }

static int64_t now_ns(clockid_t clk) {
    struct timespec t;
    clock_gettime(clk, &t);
    return ts_ns(&t);
}

static void ns_to_ts(int64_t ns, struct timespec *t) {
    t->tv_sec = (time_t)(ns / NSEC);
    t->tv_nsec = (long)(ns % NSEC);
}

/* Deterministic integer work that the compiler cannot elide. */
static void do_work(uint64_t iters) {
    uint64_t x = g_sink | 1u;
    for (uint64_t i = 0; i < iters; i++) {
        x ^= x << 13; x ^= x >> 7; x ^= x << 17;
    }
    g_sink = x;
}

/* Iterations that take work_us of *thread CPU time* (immune to preemption). */
static uint64_t calibrate(double work_us) {
    uint64_t iters = 10000;
    for (int round = 0; round < 20; round++) {
        int64_t t0 = now_ns(CLOCK_THREAD_CPUTIME_ID);
        do_work(iters);
        int64_t dt = now_ns(CLOCK_THREAD_CPUTIME_ID) - t0;
        if (dt >= 20 * 1000000LL) { /* >= 20 ms sample: good enough */
            double per_us = (double)iters / ((double)dt / 1000.0);
            return (uint64_t)(per_us * work_us) + 1;
        }
        iters *= 4;
    }
    return iters;
}

static int cmp_i64(const void *a, const void *b) {
    int64_t x = *(const int64_t *)a, y = *(const int64_t *)b;
    return (x > y) - (x < y);
}

static double pct(const int64_t *sorted, size_t n, double p) {
    if (n == 0) return 0.0;
    double rank = p / 100.0 * (double)(n - 1);
    size_t lo = (size_t)rank;
    size_t hi = lo + 1 < n ? lo + 1 : lo;
    double frac = rank - (double)lo;
    return (double)sorted[lo] + ((double)sorted[hi] - (double)sorted[lo]) * frac;
}

static void print_dist(const char *name, int64_t *v, size_t n) {
    qsort(v, n, sizeof *v, cmp_i64);
    printf("\"%s\": {\"p50\": %.1f, \"p95\": %.1f, \"p99\": %.1f, \"max\": %.1f}",
           name, pct(v, n, 50) / 1000.0, pct(v, n, 95) / 1000.0, pct(v, n, 99) / 1000.0,
           n ? (double)v[n - 1] / 1000.0 : 0.0);
}

static void usage(void) {
    fprintf(stderr,
            "usage: probe [--mode frame|wake|calibrate] [--duration S] [--warmup S]\n"
            "             [--period-us N] [--work-us N] [--work-iters N]\n");
}

int main(int argc, char **argv) {
    const char *mode = "frame";
    double duration = 10.0, warmup = 0.0, period_us = 16667.0, work_us = 2000.0;
    uint64_t work_iters = 0;

    for (int i = 1; i < argc; i++) {
        const char *a = argv[i];
        const char *v = i + 1 < argc ? argv[i + 1] : NULL;
        if (!v) { usage(); return 2; }
        if (!strcmp(a, "--mode")) mode = v;
        else if (!strcmp(a, "--duration")) duration = atof(v);
        else if (!strcmp(a, "--warmup")) warmup = atof(v);
        else if (!strcmp(a, "--period-us")) period_us = atof(v);
        else if (!strcmp(a, "--work-us")) work_us = atof(v);
        else if (!strcmp(a, "--work-iters")) work_iters = strtoull(v, NULL, 10);
        else { usage(); return 2; }
        i++;
    }
    if (duration <= 0 || duration > MAX_DURATION_S || period_us < 100 || period_us > 1e6 ||
        work_us < 0 || work_us >= period_us || warmup < 0 || warmup >= duration) {
        fprintf(stderr, "probe: argument out of range\n");
        return 2;
    }
    int do_frame = !strcmp(mode, "frame");
    if (!do_frame && strcmp(mode, "wake") && strcmp(mode, "calibrate")) { usage(); return 2; }

    if (!strcmp(mode, "calibrate")) {
        printf("{\"work_iters\": %llu, \"work_us\": %.1f}\n",
               (unsigned long long)calibrate(work_us), work_us);
        return 0;
    }
    if (do_frame && work_iters == 0) work_iters = calibrate(work_us);

    struct sigaction sa;
    memset(&sa, 0, sizeof sa);
    sa.sa_handler = on_signal;
    sigaction(SIGTERM, &sa, NULL);
    sigaction(SIGINT, &sa, NULL);

    const int64_t period = (int64_t)(period_us * 1000.0);
    const size_t cap = (size_t)(duration * 1e9 / (double)period) + 16;
    int64_t *wake = calloc(cap, sizeof *wake);
    int64_t *frame = do_frame ? calloc(cap, sizeof *frame) : NULL;
    if (!wake || (do_frame && !frame)) { fprintf(stderr, "probe: out of memory\n"); return 1; }

    size_t n = 0;
    uint64_t total = 0, missed = 0;
    const int64_t start = now_ns(CLOCK_MONOTONIC);
    const int64_t measure_from = start + (int64_t)(warmup * 1e9);
    const int64_t end = start + (int64_t)(duration * 1e9);
    int64_t sched = start + period;

    while (!g_stop && sched < end) {
        struct timespec ts;
        ns_to_ts(sched, &ts);
        int rc = clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &ts, NULL);
        if (rc == EINTR) continue; /* loop re-checks g_stop */
        int64_t woke = now_ns(CLOCK_MONOTONIC);
        int64_t done = woke;
        if (do_frame) {
            do_work(work_iters);
            done = now_ns(CLOCK_MONOTONIC);
        }
        int64_t deadline = sched + period;
        /* Next frame: first period boundary still in the future; skipped ones are misses. */
        int64_t next = deadline;
        uint64_t skipped = 0;
        while (next < done) { next += period; skipped++; }
        if (sched >= measure_from && n < cap) {
            wake[n] = woke - sched;
            if (do_frame) frame[n] = done - sched;
            n++;
            total += 1 + skipped;
            if (do_frame && done > deadline) missed += 1 + skipped;
        }
        sched = next;
    }

    double elapsed = (double)(now_ns(CLOCK_MONOTONIC) - start) / 1e9;
    printf("{\"mode\": \"%s\", \"duration_s\": %.3f, \"warmup_s\": %.3f, \"period_us\": %.1f, "
           "\"work_iters\": %llu, \"frames\": %llu, \"samples\": %zu, \"missed\": %llu, "
           "\"miss_pct\": %.3f, \"interrupted\": %s, ",
           mode, elapsed, warmup, period_us, (unsigned long long)work_iters,
           (unsigned long long)total, n, (unsigned long long)missed,
           total ? 100.0 * (double)missed / (double)total : 0.0, g_stop ? "true" : "false");
    print_dist("wake_us", wake, n);
    if (do_frame) {
        printf(", ");
        print_dist("frame_us", frame, n);
    }
    printf("}\n");
    fflush(stdout);
    free(wake);
    free(frame);
    return 0;
}
