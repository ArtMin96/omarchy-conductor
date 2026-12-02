/*
 * load - CPU hog for the Conductor benchmark suite.
 *
 * Runs N threads (default: online CPUs), each executing fixed-size work units
 * until the duration elapses or SIGTERM/SIGINT arrives, then prints a JSON
 * summary with units/s, so background throughput cost can be compared between
 * Conductor OFF and ON. Per-thread counters are cache-line padded.
 */
#define _GNU_SOURCE
#include <pthread.h>
#include <signal.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#define MAX_THREADS 256
#define MAX_DURATION_S 3600.0
#define UNIT_ITERS 1000000ULL

struct counter {
    _Alignas(64) atomic_uint_fast64_t units;
    uint64_t sink;
};

static atomic_int g_stop = 0;
static struct counter g_counters[MAX_THREADS];

static void on_signal(int sig) { (void)sig; atomic_store(&g_stop, 1); }

static double now_s(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (double)t.tv_sec + (double)t.tv_nsec / 1e9;
}

static void *worker(void *arg) {
    struct counter *c = arg;
    uint64_t x = (uint64_t)(uintptr_t)arg | 1u;
    while (!atomic_load_explicit(&g_stop, memory_order_relaxed)) {
        for (uint64_t i = 0; i < UNIT_ITERS; i++) {
            x ^= x << 13; x ^= x >> 7; x ^= x << 17;
        }
        atomic_fetch_add_explicit(&c->units, 1, memory_order_relaxed);
    }
    c->sink = x;
    return NULL;
}

int main(int argc, char **argv) {
    long threads = sysconf(_SC_NPROCESSORS_ONLN);
    double duration = 10.0;
    for (int i = 1; i + 1 < argc; i += 2) {
        if (!strcmp(argv[i], "--threads")) threads = atol(argv[i + 1]);
        else if (!strcmp(argv[i], "--duration")) duration = atof(argv[i + 1]);
        else { fprintf(stderr, "usage: load [--threads N] [--duration S]\n"); return 2; }
    }
    if (argc % 2 == 0) { fprintf(stderr, "usage: load [--threads N] [--duration S]\n"); return 2; }
    if (threads < 1 || threads > MAX_THREADS || duration <= 0 || duration > MAX_DURATION_S) {
        fprintf(stderr, "load: argument out of range\n");
        return 2;
    }

    struct sigaction sa;
    memset(&sa, 0, sizeof sa);
    sa.sa_handler = on_signal;
    sigaction(SIGTERM, &sa, NULL);
    sigaction(SIGINT, &sa, NULL);

    pthread_t tids[MAX_THREADS];
    long started = 0;
    double t0 = now_s();
    for (long i = 0; i < threads; i++) {
        if (pthread_create(&tids[i], NULL, worker, &g_counters[i]) != 0) break;
        started++;
    }
    double deadline = t0 + duration;
    while (!atomic_load(&g_stop)) {
        double left = deadline - now_s();
        if (left <= 0) break;
        struct timespec ts = {0, left > 0.1 ? 100000000L : (long)(left * 1e9)};
        nanosleep(&ts, NULL);
    }
    int interrupted = atomic_load(&g_stop);
    atomic_store(&g_stop, 1);
    for (long i = 0; i < started; i++) pthread_join(tids[i], NULL);
    double elapsed = now_s() - t0;

    uint64_t total = 0, lo = UINT64_MAX, hi = 0;
    for (long i = 0; i < started; i++) {
        uint64_t u = atomic_load(&g_counters[i].units);
        total += u;
        if (u < lo) lo = u;
        if (u > hi) hi = u;
    }
    printf("{\"threads\": %ld, \"duration_s\": %.3f, \"units\": %llu, \"units_per_s\": %.2f, "
           "\"thread_units_min\": %llu, \"thread_units_max\": %llu, \"interrupted\": %s}\n",
           started, elapsed, (unsigned long long)total, elapsed > 0 ? (double)total / elapsed : 0.0,
           (unsigned long long)(started ? lo : 0), (unsigned long long)hi,
           interrupted ? "true" : "false");
    return started == threads ? 0 : 1;
}
