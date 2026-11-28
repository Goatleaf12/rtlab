# RT Latency Lab (rtlab)

**Measure whether QNX 8.0 code meets its real-time deadlines — not just
whether it boots.**

rtlab is a host + target tool for QNX 8.0. A small on-target benchmark
suite runs inside a QNX guest (QEMU), and a Python host tool builds it,
boots the guest, collects the results, and reports PASS/FAIL against
latency budgets you define. It is designed for CI: no hardware needed,
one command from build to verdict.

> **Honesty note:** numbers measured under QEMU/TCG emulation are
> *relative regression signals*, not hardware latencies. rtlab labels
> every result `emulated-relative`. Use rtlab to catch regressions and
> compare configurations; use real hardware for absolute numbers.

## What it measures

The on-target suite (`suite/rtlab_suite.c`) runs three benchmarks, all
timed with `ClockCycles` against the SYSPAGE `qtime` frequency:

| Benchmark | What it measures | QNX APIs |
|---|---|---|
| `timer_jitter` | deviation of a periodic timer from its expected period | `timer_create` (SIGEV_PULSE), `ClockPeriod`, `MsgReceivePulse` |
| `ipc_roundtrip` | native message-passing round-trip latency between two threads | `MsgSend` / `MsgReceive` / `MsgReply` |
| `pulse_latency` | pulse delivery latency between two threads | `MsgSendPulse` / `MsgReceivePulse` |

Each benchmark emits one JSON object with `min_us`, `mean_us`, `p99_us`,
`max_us` (microseconds), the sample count, and `cycles_per_sec`.

### Load scenario

`rtlab run --load` starts low-priority CPU hog threads
(`SCHED_RR` priority 1, one per online CPU) inside the guest for the
whole run, while the benchmark threads keep their realtime priority.
The results then show whether deadlines still hold under CPU pressure.
Every JSON line carries `"load": true/false`, and `report --compare`
prints the load state of both runs.

## Requirements

- **QNX SDP 8.0** (build 141) with an activated license — install via
  QNX Software Center / myQNX. Default location expected:
  `~/qnxinstall/qnx800` (override with `--sdp-dir`).
- **QEMU** (`qemu-system-x86_64`): `sudo apt-get install -y qemu-system-x86`
- **Python 3** (standard library only — no third-party packages).
- KVM is *not* required; QEMU TCG emulation works (just slower).
- ~2 GiB free host RAM (the guest uses 1 GiB).

## Quickstart

```sh
cd rtlab

# 1. Check the environment (SDP, license, QEMU, KVM, RAM).
#    Every FAIL line comes with a "fix:" hint.
python3 rtlab.py doctor

# 2. Cross-compile the on-target suite (x86_64 by default).
python3 rtlab.py build
python3 rtlab.py build --target aarch64le   # optional second target

# 3. Full pipeline: build -> mkqnximage -> boot QEMU headless ->
#    run suite -> results in runs/<timestamp>/
python3 rtlab.py run
python3 rtlab.py run --load                  # under CPU load
python3 rtlab.py run --samples 2000 --period-ms 1

# 4. Report: statistics table, budget verdicts (CI exit code),
#    or a regression diff between two runs.
python3 rtlab.py report runs/<timestamp>
python3 rtlab.py report runs/<timestamp> --budget ipc_roundtrip.p99_us=200
python3 rtlab.py report --compare runs/<idle> runs/<loaded>
```

`rtlab <command> --help` shows full options and examples for every
command.

## Reading the results

Each run writes `runs/<timestamp>/`:

- `results.json` — run metadata (timestamp, arch, samples, period,
  load flag, boot time) + the benchmark objects.
- `transcript.log` — the full guest serial console output (first place
  to look when a run fails).
- `qemu.out`, `qemu.pid` — QEMU stdout/stderr and pidfile.

`report` prints a table like:

```
benchmark        samples     min_us    mean_us     p99_us     max_us
----------------------------------------------------------------------
timer_jitter        1000       0.01     401.22    3805.86   16434.38
ipc_roundtrip       1000      19.98      25.31      51.81     261.72
pulse_latency       1000       6.86      20.04     104.27     557.70
note: numbers are emulated-relative (QEMU/TCG), not hardware latencies
```

- **Budgets** (`--budget BENCH.METRIC=US`, repeatable) turn the report
  into a CI gate: exit code 1 if any budget fails or a benchmark is
  missing.
- **`--compare A B`** diffs two runs metric by metric and flags
  regressions beyond `--threshold` percent (default 20). Comparing an
  idle run against a `--load` run is the intended way to see the load
  effect.
- **Emulation warning, again:** under TCG the absolute values are
  inflated and noisy compared to hardware (first samples include
  page-in and thread-start costs; warmup iterations are excluded).
  Trust *deltas between runs on the same setup*, not the absolute
  microseconds. Results are labeled `emulated-relative` for exactly
  this reason.

## How it works

1. `build` cross-compiles `suite/rtlab_suite.c` with `qcc`
   (`gcc_ntox86_64` / `gcc_ntoaarch64le`).
2. `run` injects the suite binary into a QNX system image via
   `mkqnximage` snippets (`ifs_files.custom` puts the binary in the
   IFS; `post_start.custom` runs it at boot). Rebuilds always use
   `--clean` — mkqnximage otherwise ignores snippet changes.
3. QEMU boots headless (`-cpu max`, user networking, serial console to
   a file). The suite runs from `post_start`, prints JSON lines to the
   serial console, and the host extracts them between
   `RTLAB-SUITE-BEGIN` / `RTLAB-SUITE-END` markers. No SSH needed.
4. `report` validates every result object (fields, types, ordering)
   before printing anything — incomplete or malformed JSON fails
   loudly instead of producing a pretty table.

## Project structure

```
rtlab/
  rtlab.py              host tool (doctor/build/selftest/run/report)
  suite/
    rtlab_suite.c       on-target benchmark suite (QNX 8.0, C)
  examples/             real sample results (idle + loaded) + transcript
  verify/               phase-1 verification artifacts (boot script,
                        serial transcript, suite JSON lines)
  image/                mkqnximage work dir (generated, not committed)
  runs/<timestamp>/     results.json + transcript.log per run (generated)
```

Built suite binaries (`suite/rtlab_suite_x86_64`,
`suite/rtlab_suite_aarch64`) are build outputs and are not committed.

## Examples

`examples/` contains real output from runs on QNX SDP 8.0 + QEMU/TCG
(x86_64, 1000 samples, 2 ms period):

- `examples/results-idle.json` — idle guest
- `examples/results-loaded.json` — same run with `--load` (CPU hogs on)
- `examples/transcript-idle.log` — the guest serial console for the
  idle run, including the `RTLAB-SUITE-BEGIN/END` markers

Try the report tooling on them without booting anything:

```sh
python3 rtlab.py report examples/results-idle.json
python3 rtlab.py report --compare examples/results-idle.json examples/results-loaded.json
```

## Codelab / Tutorial

**[Measuring real-time latency on QNX 8.0 in QEMU with rtlab](https://goatleaf12.github.io/rtlab/)** —
a step-by-step codelab: cross-compile with `qcc`, inject the suite
into a QNX image with `mkqnximage`, boot headlessly in QEMU, measure
timer jitter / IPC round-trip / pulse latency, and gate the results
in CI with budgets and regression diffs. Written from real runs on
QNX SDP 8.0 + QEMU; every command and number in it is real output.

## Selftest

```sh
python3 rtlab.py selftest
```

Validates suite JSON output (fields, types, min ≤ mean ≤ max ordering,
load flag) and unit-checks the budget parser, budget verdicts and the
run-diff logic.

## License

MIT — see [LICENSE](LICENSE).

## AI disclosure

This project was developed with AI assistance (code generation and
documentation), with all results verified by actually building and
running the tool on QNX SDP 8.0 + QEMU.
