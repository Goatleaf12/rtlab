/*
 * rtlab_suite - on-target real-time latency benchmark suite for QNX 8.0.
 *
 * Part of RT Latency Lab (rtlab), a host+target tool that measures whether
 * QNX code meets its real-time deadlines, not just whether it boots.
 *
 * Benchmarks (all timed with ClockCycles against SYSPAGE qtime):
 *   timer_jitter   - periodic SIGEV_PULSE timer (period configurable,
 *                    default 2 ms); sample = |actual - expected| period.
 *                    The kernel tick is queried with ClockPeriod; a finer
 *                    tick is requested only when the period needs it and
 *                    failure is non-fatal (the guest may refuse). The
 *                    JSON line reports period_us and tick_us.
 *   ipc_roundtrip  - native message passing MsgSend -> MsgReceive ->
 *                    MsgReply round-trip latency between two threads.
 *   pulse_latency  - MsgSendPulse -> MsgReceivePulse delivery latency
 *                    between two threads.
 *
 * Load mode (--load): low-priority CPU hog threads (SCHED_RR prio 1)
 * spin for the whole run while the benchmark threads keep their
 * realtime priority, so the numbers show whether deadlines still
 * hold under CPU pressure. Every JSON line then carries "load":true.
 *
 * Output: exactly one JSON object per benchmark on stdout, e.g.
 *   {"benchmark":"timer_jitter","samples":1000,"min_us":0.42,
 *    "mean_us":3.17,"p99_us":12.80,"max_us":45.10,
 *    "cycles_per_sec":1494000000,"unit_note":"emulated-relative",
 *    "load":false,"period_us":2000,"tick_us":1000.00}
 * All diagnostics go to stderr so stdout stays machine-parseable.
 *
 * Numbers measured under QEMU/TCG emulation are relative regression
 * signals, not hardware latencies; the host tool labels them as such.
 *
 * Usage: rtlab_suite <timer_jitter|ipc_roundtrip|pulse_latency|all>
 *                    [samples] [period_ms] [--load]
 *        samples defaults to 1000 (warmup iterations are not counted);
 *        period_ms is the timer_jitter period, default 2 ms.
 */

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
#include <inttypes.h>
#include <pthread.h>
#include <sched.h>
#include <time.h>
#include <unistd.h>
#include <signal.h>
#include <sys/neutrino.h>
#include <sys/syspage.h>

#define DEFAULT_SAMPLES 1000
#define WARMUP_ITERS    10
#define DEFAULT_PERIOD_MS 2
#define PULSE_CODE      1
#define MSG_PING        0x100
#define MSG_STOP        0x101
#define RT_PRIO         20
#define HOG_MAX         4

static uint64_t g_cps; /* cycles per second, from SYSPAGE qtime */
static int g_load;     /* --load: run CPU hog threads during benchmarks */

/* ---------- statistics helpers ---------- */

static int cmp_u64(const void *a, const void *b)
{
    uint64_t x = *(const uint64_t *)a, y = *(const uint64_t *)b;
    return (x < y) ? -1 : (x > y) ? 1 : 0;
}

static double cyc_to_us(uint64_t cyc)
{
    return (double)cyc * 1e6 / (double)g_cps;
}

/* Print one JSON line for a benchmark from raw cycle samples.
 * extra, when non-NULL, is a preformatted fragment such as
 * ,"period_us":2000,"tick_us":1000.00 appended before the closing brace. */
static void emit_json_ex(const char *name, uint64_t *samples, size_t n,
                         const char *extra)
{
    qsort(samples, n, sizeof(uint64_t), cmp_u64);
    uint64_t sum = 0;
    for (size_t i = 0; i < n; i++)
        sum += samples[i];
    double mean = (double)sum / (double)n;
    size_t p99_idx = (size_t)((99.0 * (double)n) / 100.0 + 0.999999);
    if (p99_idx == 0)
        p99_idx = 1;
    if (p99_idx > n)
        p99_idx = n;

    printf("{\"benchmark\":\"%s\",\"samples\":%zu,"
           "\"min_us\":%.2f,\"mean_us\":%.2f,\"p99_us\":%.2f,\"max_us\":%.2f,"
           "\"cycles_per_sec\":%" PRIu64 ",\"unit_note\":\"emulated-relative\","
           "\"load\":%s%s}\n",
           name, n,
           cyc_to_us(samples[0]), mean * 1e6 / (double)g_cps,
           cyc_to_us(samples[p99_idx - 1]), cyc_to_us(samples[n - 1]),
           g_cps, g_load ? "true" : "false", extra ? extra : "");
    fflush(stdout);
}

static void emit_json(const char *name, uint64_t *samples, size_t n)
{
    emit_json_ex(name, samples, n, NULL);
}

/* Best-effort realtime priority; failure is noted on stderr only. */
static void try_rt_priority(void)
{
    struct sched_param sp;
    memset(&sp, 0, sizeof(sp));
    sp.sched_priority = RT_PRIO;
    if (sched_setscheduler(0, SCHED_FIFO, &sp) != 0)
        fprintf(stderr, "rtlab_suite: note: SCHED_FIFO prio %d not permitted, continuing\n",
                RT_PRIO);
}

/* ---------- load mode: low-priority CPU hogs ---------- */

static volatile int g_hog_stop;
static volatile uint64_t g_hog_iters;

/* Burn CPU until told to stop. The volatile sink keeps the compiler
 * from optimizing the work away; the xorshift state makes each block
 * depend on the previous one. sched_yield() after each block is a
 * safety valve: even if a hog somehow ends up at the same priority
 * as a benchmark thread, it cannot starve it. */
static void *cpu_hog(void *arg)
{
    volatile uint64_t sink = 0;
    uint64_t x = 88172645463325252ULL ^ (uint64_t)(uintptr_t)arg;
    while (!g_hog_stop) {
        for (int i = 0; i < 1000; i++) {
            x ^= x << 13;
            x ^= x >> 7;
            x ^= x << 17;
        }
        sink += x;
        g_hog_iters++;
        sched_yield();
    }
    return NULL;
}

/* Start one hog per online CPU (clamped to HOG_MAX) at SCHED_RR
 * priority 1, so realtime benchmark threads (FIFO 20) always preempt
 * them. Returns the number of hogs actually started.
 *
 * NOTE: SCHED_OTHER via pthread attrs is refused by this QNX guest
 * (pthread_create fails), and falling back to inherited attributes
 * would give the hogs the main thread's SCHED_FIFO 20 - spinning
 * equal-priority FIFO threads starve the benchmarks. So there is
 * deliberately NO default-attrs fallback: if low-priority hogs
 * cannot be created, the caller fails the run instead of emitting
 * "loaded" numbers that were never loaded. */
static int start_hogs(pthread_t *hogs)
{
    long ncpu = sysconf(_SC_NPROCESSORS_ONLN);
    int want = (ncpu >= 1 && ncpu <= HOG_MAX) ? (int)ncpu : 2;

    pthread_attr_t attr;
    pthread_attr_init(&attr);
    int e;
    if ((e = pthread_attr_setinheritsched(&attr, PTHREAD_EXPLICIT_SCHED)) != 0)
        fprintf(stderr, "rtlab_suite: pthread_attr_setinheritsched: %s\n",
                strerror(e));
    if ((e = pthread_attr_setschedpolicy(&attr, SCHED_RR)) != 0)
        fprintf(stderr, "rtlab_suite: pthread_attr_setschedpolicy: %s\n",
                strerror(e));
    struct sched_param sp;
    memset(&sp, 0, sizeof(sp));
    sp.sched_priority = 1;
    if ((e = pthread_attr_setschedparam(&attr, &sp)) != 0)
        fprintf(stderr, "rtlab_suite: pthread_attr_setschedparam: %s\n",
                strerror(e));

    int started = 0;
    for (int i = 0; i < want; i++) {
        int rc = pthread_create(&hogs[started], &attr, cpu_hog,
                                (void *)(uintptr_t)(i + 1));
        if (rc != 0) {
            fprintf(stderr, "rtlab_suite: pthread_create(hog): %s\n",
                    strerror(rc));
            break;
        }
        started++;
    }
    pthread_attr_destroy(&attr);
    fprintf(stderr, "rtlab_suite: load mode: %d CPU hog thread(s) "
                    "at SCHED_RR priority 1\n", started);
    return started;
}

static void stop_hogs(pthread_t *hogs, int n)
{
    g_hog_stop = 1;
    for (int i = 0; i < n; i++)
        pthread_join(hogs[i], NULL);
    fprintf(stderr, "rtlab_suite: load mode: hogs stopped "
                    "(%" PRIu64 " burn blocks)\n", g_hog_iters);
}

/* ---------- benchmark: timer_jitter ---------- */

/* Current kernel clock tick in nanoseconds (0 if the query fails). */
static uint64_t query_tick_ns(void)
{
    struct _clockperiod cur;
    if (ClockPeriod(CLOCK_REALTIME, NULL, &cur, 0) != 0)
        return 0;
    /* fract is the fractional part in units of 2^-32 ns. */
    return (uint64_t)cur.nsec +
           (uint64_t)(((double)cur.fract) / 4294967296.0 + 0.5);
}

static int bench_timer_jitter(int n_samples, int period_ms)
{
    const uint64_t period_ns = (uint64_t)period_ms * 1000000ULL;

    /* Detect the actual kernel tick. Only ask for a finer tick when the
     * requested period is below the current tick; if the guest refuses
     * (phase 1 saw "not permitted" for 100 us), note it on stderr and
     * continue with the default tick instead of forcing it. */
    uint64_t tick_ns = query_tick_ns();
    if (tick_ns == 0)
        fprintf(stderr, "rtlab_suite: note: ClockPeriod query failed, "
                        "tick unknown\n");
    if (tick_ns > period_ns) {
        struct _clockperiod want;
        want.nsec = (uint32_t)period_ns;
        want.fract = 0;
        if (ClockPeriod(CLOCK_REALTIME, &want, NULL, 0) != 0)
            fprintf(stderr, "rtlab_suite: note: ClockPeriod(%dms) not "
                            "permitted, continuing with default tick\n",
                    period_ms);
        tick_ns = query_tick_ns();
    }
    double tick_us = tick_ns ? (double)tick_ns / 1000.0 : 0.0;

    int chid = ChannelCreate(0);
    if (chid < 0) { perror("ChannelCreate"); return 1; }
    int coid = ConnectAttach(0, 0, chid, _NTO_SIDE_CHANNEL, 0);
    if (coid < 0) { perror("ConnectAttach"); return 1; }

    struct sigevent ev;
    SIGEV_PULSE_INIT(&ev, coid, SIGEV_PULSE_PRIO_INHERIT, PULSE_CODE, 0);
    timer_t tid;
    if (timer_create(CLOCK_REALTIME, &ev, &tid) != 0) { perror("timer_create"); return 1; }

    struct itimerspec its;
    its.it_value.tv_sec = (time_t)(period_ns / 1000000000ULL);
    its.it_value.tv_nsec = (long)(period_ns % 1000000000ULL);
    its.it_interval = its.it_value;
    if (timer_settime(tid, 0, &its, NULL) != 0) { perror("timer_settime"); return 1; }

    uint64_t *samples = malloc((size_t)n_samples * sizeof(uint64_t));
    if (!samples) { fprintf(stderr, "rtlab_suite: out of memory\n"); return 1; }

    const uint64_t expected = period_ns * g_cps / 1000000000ULL;
    uint64_t prev = 0;
    int got = 0;
    /* Receive n_samples+1 ticks; jitter of tick i is measured against tick i-1. */
    while (got < n_samples) {
        struct _pulse pulse;
        if (MsgReceivePulse(chid, &pulse, sizeof(pulse), NULL) < 0) {
            perror("MsgReceivePulse");
            free(samples);
            return 1;
        }
        uint64_t now = ClockCycles();
        if (prev != 0) {
            uint64_t period = now - prev;
            samples[got++] = (period > expected) ? (period - expected)
                                                 : (expected - period);
        }
        prev = now;
    }

    timer_delete(tid);
    ConnectDetach(coid);
    ChannelDestroy(chid);
    char extra[96];
    snprintf(extra, sizeof(extra),
             ",\"period_us\":%" PRIu64 ",\"tick_us\":%.2f",
             (uint64_t)(period_ns / 1000ULL), tick_us);
    emit_json_ex("timer_jitter", samples, (size_t)n_samples, extra);
    free(samples);
    return 0;
}

/* ---------- benchmark: ipc_roundtrip ---------- */

typedef struct { uint16_t type; uint32_t seq; } rtlab_msg_t;

static int g_ipc_chid;

static void *ipc_server(void *arg)
{
    (void)arg;
    for (;;) {
        rtlab_msg_t msg, rep;
        int rcvid = MsgReceive(g_ipc_chid, &msg, sizeof(msg), NULL);
        if (rcvid < 0) { perror("MsgReceive"); exit(1); }
        rep.type = msg.type;
        rep.seq = msg.seq;
        if (MsgReply(rcvid, 0, &rep, sizeof(rep)) < 0) { perror("MsgReply"); exit(1); }
        if (msg.type == MSG_STOP)
            break;
    }
    return NULL;
}

static int bench_ipc_roundtrip(int n_samples)
{
    g_ipc_chid = ChannelCreate(0);
    if (g_ipc_chid < 0) { perror("ChannelCreate"); return 1; }

    pthread_t th;
    if (pthread_create(&th, NULL, ipc_server, NULL) != 0) { perror("pthread_create"); return 1; }

    int coid = ConnectAttach(0, 0, g_ipc_chid, _NTO_SIDE_CHANNEL, 0);
    if (coid < 0) { perror("ConnectAttach"); return 1; }

    uint64_t *samples = malloc((size_t)n_samples * sizeof(uint64_t));
    if (!samples) { fprintf(stderr, "rtlab_suite: out of memory\n"); return 1; }

    int total = WARMUP_ITERS + n_samples;
    for (int i = 0; i < total; i++) {
        rtlab_msg_t p = { MSG_PING, (uint32_t)i }, r;
        uint64_t t0 = ClockCycles();
        if (MsgSend(coid, &p, sizeof(p), &r, sizeof(r)) < 0) {
            perror("MsgSend");
            free(samples);
            return 1;
        }
        uint64_t t1 = ClockCycles();
        if (r.seq != p.seq) {
            fprintf(stderr, "rtlab_suite: seq mismatch: sent %u got %u\n", p.seq, r.seq);
            free(samples);
            return 1;
        }
        if (i >= WARMUP_ITERS)
            samples[i - WARMUP_ITERS] = t1 - t0;
    }

    rtlab_msg_t stop = { MSG_STOP, 0 }, r;
    if (MsgSend(coid, &stop, sizeof(stop), &r, sizeof(r)) < 0) { perror("MsgSend(stop)"); free(samples); return 1; }
    pthread_join(th, NULL);
    ConnectDetach(coid);
    ChannelDestroy(g_ipc_chid);
    emit_json("ipc_roundtrip", samples, (size_t)n_samples);
    free(samples);
    return 0;
}

/* ---------- benchmark: pulse_latency ---------- */

static int g_pulse_chid;
static volatile uint64_t g_pulse_tsend;
static volatile int g_pulse_received;
static uint64_t *g_pulse_samples;
static int g_pulse_total;

static void *pulse_receiver(void *arg)
{
    (void)arg;
    for (int i = 0; i < g_pulse_total; i++) {
        struct _pulse pulse;
        if (MsgReceivePulse(g_pulse_chid, &pulse, sizeof(pulse), NULL) < 0) {
            perror("MsgReceivePulse");
            exit(1);
        }
        uint64_t t1 = ClockCycles();
        if (i >= WARMUP_ITERS)
            g_pulse_samples[i - WARMUP_ITERS] = t1 - g_pulse_tsend;
        g_pulse_received = i + 1;
    }
    return NULL;
}

static int bench_pulse_latency(int n_samples)
{
    g_pulse_chid = ChannelCreate(0);
    if (g_pulse_chid < 0) { perror("ChannelCreate"); return 1; }
    int coid = ConnectAttach(0, 0, g_pulse_chid, _NTO_SIDE_CHANNEL, 0);
    if (coid < 0) { perror("ConnectAttach"); return 1; }

    g_pulse_samples = malloc((size_t)n_samples * sizeof(uint64_t));
    if (!g_pulse_samples) { fprintf(stderr, "rtlab_suite: out of memory\n"); return 1; }
    g_pulse_total = WARMUP_ITERS + n_samples;
    g_pulse_received = 0;

    pthread_t th;
    if (pthread_create(&th, NULL, pulse_receiver, NULL) != 0) { perror("pthread_create"); return 1; }

    for (int i = 0; i < g_pulse_total; i++) {
        g_pulse_tsend = ClockCycles();
        if (MsgSendPulse(coid, SIGEV_PULSE_PRIO_INHERIT, PULSE_CODE, 0) < 0) {
            perror("MsgSendPulse");
            return 1;
        }
        /* Wait until the receiver has consumed this pulse before sending the
         * next one, so each sample pairs with its own send timestamp. */
        while (g_pulse_received <= i)
            sched_yield();
    }

    pthread_join(th, NULL);
    ConnectDetach(coid);
    ChannelDestroy(g_pulse_chid);
    emit_json("pulse_latency", g_pulse_samples, (size_t)n_samples);
    free(g_pulse_samples);
    g_pulse_samples = NULL;
    return 0;
}

/* ---------- main ---------- */

static void usage(const char *prog)
{
    fprintf(stderr,
            "usage: %s <timer_jitter|ipc_roundtrip|pulse_latency|all> "
            "[samples] [period_ms] [--load]\n"
            "  samples:   number of measured samples (default %d, warmup excluded)\n"
            "  period_ms: timer_jitter period in ms (default %d)\n"
            "  --load:    run low-priority CPU hog threads during the "
            "benchmarks\n"
            "             (adds \"load\":true to the JSON output)\n",
            prog, DEFAULT_SAMPLES, DEFAULT_PERIOD_MS);
}

int main(int argc, char **argv)
{
    if (argc < 2) {
        usage(argv[0]);
        return 2;
    }
    const char *cmd = argv[1];
    int n_samples = DEFAULT_SAMPLES;
    int period_ms = DEFAULT_PERIOD_MS;
    int positional = 0;
    for (int i = 2; i < argc; i++) {
        if (strcmp(argv[i], "--load") == 0) {
            g_load = 1;
        } else if (strncmp(argv[i], "--", 2) == 0) {
            fprintf(stderr, "rtlab_suite: unknown option: %s\n", argv[i]);
            usage(argv[0]);
            return 2;
        } else if (positional == 0) {
            n_samples = atoi(argv[i]);
            positional++;
        } else if (positional == 1) {
            period_ms = atoi(argv[i]);
            positional++;
        } else {
            usage(argv[0]);
            return 2;
        }
    }
    if (n_samples < 10) {
        fprintf(stderr, "rtlab_suite: samples must be >= 10\n");
        return 2;
    }
    if (period_ms < 1 || period_ms > 1000) {
        fprintf(stderr, "rtlab_suite: period_ms must be 1..1000\n");
        return 2;
    }

    g_cps = SYSPAGE_ENTRY(qtime)->cycles_per_sec;
    if (g_cps == 0) {
        fprintf(stderr, "rtlab_suite: cycles_per_sec is 0, cannot convert\n");
        return 1;
    }
    try_rt_priority();

    pthread_t hogs[HOG_MAX];
    int n_hogs = 0;
    if (g_load) {
        n_hogs = start_hogs(hogs);
        if (n_hogs == 0) {
            /* Never emit "loaded" numbers that were not loaded. */
            fprintf(stderr, "rtlab_suite: --load requested but no CPU "
                            "hog could be started; refusing to run\n");
            return 1;
        }
    }

    int rc = 0;
    if (strcmp(cmd, "timer_jitter") == 0) {
        rc = bench_timer_jitter(n_samples, period_ms);
    } else if (strcmp(cmd, "ipc_roundtrip") == 0) {
        rc = bench_ipc_roundtrip(n_samples);
    } else if (strcmp(cmd, "pulse_latency") == 0) {
        rc = bench_pulse_latency(n_samples);
    } else if (strcmp(cmd, "all") == 0) {
        rc = bench_timer_jitter(n_samples, period_ms);
        if (rc == 0) rc = bench_ipc_roundtrip(n_samples);
        if (rc == 0) rc = bench_pulse_latency(n_samples);
    } else {
        usage(argv[0]);
        rc = 2;
    }

    if (n_hogs > 0)
        stop_hogs(hogs, n_hogs);
    return rc;
}
