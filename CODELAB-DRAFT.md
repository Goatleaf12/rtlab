# Measuring real-time latency on QNX 8.0 in QEMU with rtlab

> **Codelab draft** — written from the actual build/run experience of
> [rtlab](https://github.com/Goatleaf12/rtlab) on QNX SDP 8.0 + QEMU.
> Every command below was executed for real; the numbers shown are real
> output from those runs.

## What you'll learn

- How to cross-compile a QNX 8.0 program with `qcc` and inject it into
  a bootable QNX system image with `mkqnximage` snippets.
- How to boot QNX 8.0 headlessly in QEMU (no KVM, no hardware) and get
  machine-readable results out of the guest over the serial console.
- How to measure three real-time quantities inside QNX: periodic timer
  jitter, native message-passing round-trip latency, and pulse delivery
  latency — all timed with `ClockCycles`.
- How to turn those measurements into a CI gate (budgets + regression
  diffs), and how to read them honestly when they come from an emulator.

## What you'll build

[rtlab](https://github.com/Goatleaf12/rtlab) is a host + target tool:

- `suite/rtlab_suite.c` — a small C benchmark suite that runs **inside**
  the QNX guest and prints one JSON object per benchmark.
- `rtlab.py` — a Python (stdlib-only) host tool with four commands:
  `doctor` (environment check), `build` (cross-compile), `run`
  (image → QEMU → results), `report` (tables, budgets, diffs).

By the end you will have booted QNX in QEMU, measured latencies, and
gated them in "CI style" — without any QNX hardware.

## Prerequisites

- Linux host (this codelab was written on Ubuntu 24.04, x86_64).
- **QNX SDP 8.0** (build 141) with an activated license. Get it free
  via QNX Everywhere / myQNX and install with QNX Software Center. The
  default install location rtlab expects is `~/qnxinstall/qnx800`
  (override anywhere with `--sdp-dir`).
- **QEMU**: `sudo apt-get install -y qemu-system-x86`
  (about 50 MB; version 8.2.2 on Ubuntu 24.04).
- **Python 3** — standard library only, nothing to pip-install.
- ~2 GiB free RAM (the guest gets 1 GiB). **KVM is not required** —
  QEMU's TCG emulation is slower but works fine.

## Step 1 — Clone and check your environment

```sh
git clone https://github.com/Goatleaf12/rtlab.git
cd rtlab
python3 rtlab.py doctor
```

Expected output (paths will differ on your machine):

```
[PASS] sdp-env  /home/you/qnxinstall/qnx800/qnxsdp-env.sh
[PASS] qcc      qcc -V lists gcc_ntox86_64
[PASS] license  micro-compile with qcc succeeded
[PASS] qemu     QEMU emulator version 8.2.2 (Debian 1:8.2.2+ds-0ubuntu1.18)
[INFO] kvm      /dev/kvm absent (QEMU will use TCG emulation)
[INFO] ram      2.4 GiB available
doctor: OK
```

Notes:

- The `license` check is a real micro-compile with `qcc` — the only
  definitive proof that your SDP license is active. If it fails,
  activate the license in QNX Software Center (License Manager) first.
- Every `FAIL` line comes with a `fix:` hint. Fix and re-run until
  `doctor: OK`.
- SDP installed somewhere else? `python3 rtlab.py doctor --sdp-dir /path/to/qnx800`.

## Step 2 — Cross-compile the on-target suite

```sh
python3 rtlab.py build
# build: OK - .../suite/rtlab_suite_x86_64 (23624 bytes, target x86_64)

python3 rtlab.py build --target aarch64le   # optional second target
# build: OK - .../suite/rtlab_suite_aarch64 (23960 bytes, target aarch64le)
```

Under the hood this sources `qnxsdp-env.sh` and runs
`qcc -Vgcc_ntox86_64` on `suite/rtlab_suite.c`.

> **Gotcha — don't add `-lpthread`.** On QNX 8.0 the pthread functions
> live in libc. Adding `-lpthread` makes the link *fail*. If you write
> your own QNX programs, link plain and it works.

## Step 3 — Run: image → QEMU → results

```sh
python3 rtlab.py run
```

```
run: suite built: .../suite/rtlab_suite_x86_64
run: generating mkqnximage structure (first time)...
run: rebuilding image with suite (--clean)...
run: image ready
run: booting QEMU (timeout 180s)...
run: transcript: .../runs/20261128-115746/transcript.log
run: results:    .../runs/20261128-115746/results.json
run: boot+suite elapsed 9.6s, suite rc=0
run: OK - 3 benchmarks collected
```

What just happened:

1. `mkqnximage` generated a QEMU system image. Two snippets inject
   the suite: `ifs_files.custom` puts the binary into the IFS, and
   `post_start.custom` runs it at boot.
2. QEMU booted headless with `-cpu max`, user networking, and the
   serial console written to a file.
3. The suite ran at boot, printed JSON between `RTLAB-SUITE-BEGIN` /
   `RTLAB-SUITE-END` markers on the serial console, and the host tool
   extracted it into `runs/<timestamp>/results.json`.

> **Gotcha — `mkqnximage` needs `--clean`.** Without it, mkqnximage
> happily reuses a cached image and silently ignores your snippet
> changes. You will boot the *old* binary and wonder why nothing
> changed. rtlab always rebuilds with `--clean`; if you drive
> mkqnximage yourself, do the same.

> **Gotcha — the guest `sshd` may crash.** In our runs the transcript
> shows `Memory fault (core dumped)` right after `---> Starting sshd`.
> That's exactly why rtlab does **not** depend on SSH: results come
> out over the serial console, which works regardless. If you plan
> SSH-based test harnesses on the generic x86_64 image, test sshd
> first — or use the serial console like we do.

> **Gotcha — networking.** mkqnximage's default setup wants a host
> bridge (`brctl`), which many servers/CI runners don't have. rtlab
> uses QEMU user networking (`-netdev user,...`) instead — no bridge,
> no root, and the serial path doesn't need networking at all.

## Step 4 — Read the report

```sh
python3 rtlab.py report runs/20261128-115746
```

```
run 20261128-115746 @ 2026-11-28T11:57:55+00:00 (x86_64, samples=1000, period_ms=2, load=off)
benchmark        samples     min_us    mean_us     p99_us     max_us
--------------------------------------------------------------------
timer_jitter        1000       0.06     199.12    2066.97   10798.79
ipc_roundtrip       1000      20.18      24.72      43.59     203.16
pulse_latency       1000       8.63      17.26      34.21      88.95
timer_jitter: period_us=2000 tick_us=1000.0
note: numbers are emulated-relative (QEMU/TCG), not hardware latencies
report: OK
```

The three benchmarks:

- **`timer_jitter`** — a periodic `SIGEV_PULSE` timer (default period
  2 ms). Each sample is |actual − expected| period, so it measures how
  faithfully QNX delivers periodic wakeups.
- **`ipc_roundtrip`** — `MsgSend → MsgReceive → MsgReply` between two
  threads: the cost of QNX native message passing, the heartbeat of
  most QNX designs.
- **`pulse_latency`** — `MsgSendPulse → MsgReceivePulse` delivery
  latency between two threads.

All timing uses `ClockCycles` divided by the SYSPAGE `qtime`
frequency, and warmup iterations are excluded (first samples include
page-in and thread-start costs).

> **Gotcha — `ClockPeriod` can be refused.** The suite asks for a
> finer kernel tick when the period needs it, but the guest may say
> no: the transcript shows `rtlab_suite: note: ClockPeriod(100us) not
> permitted, continuing`. The suite treats this as non-fatal, keeps
> the default tick, and reports both `period_us` and `tick_us` in the
> JSON so you can see the granularity you actually measured with.
> Design your measurements to survive a refused tick change.

## Step 5 — Gate it in CI with budgets

```sh
python3 rtlab.py report runs/20261128-115746 --budget ipc_roundtrip.p99_us=200
# [PASS] ipc_roundtrip.p99_us = 43.59us (budget <= 200us)
# report: OK        <- exit code 0

python3 rtlab.py report runs/20261128-115746 --budget ipc_roundtrip.p99_us=10
# [FAIL] ...        <- exit code 1
```

Budgets are repeatable (`--budget BENCH.METRIC=US`). The report exits
non-zero if any budget fails **or a benchmark is missing** — a broken
run can never pass silently. That exit code is all a CI system needs.

## Step 6 — Measure under load, then diff

```sh
python3 rtlab.py run --load
python3 rtlab.py report --compare runs/<idle> runs/<loaded>
```

`--load` starts low-priority CPU hog threads (`SCHED_RR` priority 1,
one per online CPU) for the whole run while the benchmark threads keep
realtime priority. The diff flags regressions beyond `--threshold`
percent (default 20) and exits 1 if any are found. Real output from
our runs (idle vs loaded, fresh clone):

```
diff: A=runs/20261128-115746
      B=runs/20261128-115801
      load: A=off B=on
benchmark        metric            A          B    delta%  flag
------------------------------------------------------------------
ipc_roundtrip    mean_us        24.72      75.55    +205.6  REGRESSION
ipc_roundtrip    p99_us         43.59     157.60    +261.6  REGRESSION
ipc_roundtrip    max_us        203.16   24610.08  +12013.6  REGRESSION
pulse_latency    p99_us         34.21      71.80    +109.9  REGRESSION
...
```

Under TCG the hogs starve the emulated vCPUs, so tails explode — the
point is that the *methodology* catches it. On real hardware with
proper priorities, this same setup is how you prove your realtime
threads keep their deadlines while background work churns.

## What the numbers do and don't mean

Read this before quoting any number:

- **Emulated ≠ hardware.** Under QEMU/TCG, absolute microseconds are
  inflated and noisy. Every rtlab result is labeled
  `emulated-relative` for exactly this reason.
- **Deltas are the signal.** Compare runs on the same host/setup:
  before vs after a change, idle vs loaded, one config vs another.
  A p99 that doubles after your patch is a real regression signal even
  in emulation.
- **Absolutes need hardware.** For deadline proofs that go in a
  datasheet, run the same suite on a real target. The suite is plain
  QNX C — it builds for x86_64 and aarch64le today.

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `doctor` FAIL on `license` | SDP license not activated | Activate in QNX Software Center / myQNX, re-run `doctor` |
| `doctor` FAIL on `sdp-env` | SDP installed elsewhere | Pass `--sdp-dir /path/to/qnx800` |
| Link error mentioning pthread | `-lpthread` added out of habit | Remove it — pthread is in QNX 8.0 libc |
| Suite binary in guest never changes | mkqnximage cache | Always rebuild with `--clean` (rtlab does) |
| `Memory fault` after `Starting sshd` in transcript | guest sshd crash on generic image | Ignore it — results come via serial console |
| `ClockPeriod(...) not permitted` note | guest refuses finer tick | Non-fatal; check `tick_us` in the JSON |
| QEMU networking errors about bridges | mkqnximage default wants `brctl` | Use `-netdev user` (rtlab does) |
| Run times out | slow host / first image build | Check `runs/<ts>/transcript.log` first; raise `--timeout` |

## Next steps

- Add your own benchmark to `suite/rtlab_suite.c` (keep the one-JSON-
  object-per-benchmark contract and the `RTLAB-SUITE-*` markers).
- Wire `run` + `report --budget` into your CI so every commit gets a
  latency verdict.
- Run the suite on real hardware and compare against your emulated
  baselines.

---

*rtlab is MIT-licensed. Numbers in this codelab are real output from
QNX SDP 8.0 (build 141) + QEMU 8.2.2 (TCG) on Ubuntu 24.04.*

## Hosting note (for the Devpost bonus field)

Draft only — not yet hosted. Proposed: publish from this same repo via
**GitHub Pages** (serve a `docs/` folder or a `gh-pages` branch with
this file rendered as the codelab page), then paste the Pages URL into
the Devpost "Best Codelab/Tutorial" bonus field. Fallbacks: a dev.to
post or a GitHub Gist — Pages is preferred because the URL stays tied
to the repo and updates with it.
