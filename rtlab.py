#!/usr/bin/env python3
"""rtlab - RT Latency Lab host tool.

Measures whether QNX 8.0 code meets its real-time deadlines, not just
whether it boots. The on-target suite (suite/rtlab_suite.c) runs timer
jitter, IPC round-trip and pulse latency benchmarks inside a QNX guest
(QEMU) and emits one JSON object per benchmark; this host tool builds
the suite, checks the environment, runs the guest and reports PASS/FAIL
against latency budgets.

Commands:
  doctor    check SDP, license, QEMU, KVM and RAM on this host
  build     cross-compile the on-target suite with qcc
  selftest  validate suite JSON output + report/diff parser unit checks
  run       build suite, generate image (mkqnximage), boot QEMU headless,
            run the suite, collect results JSON into runs/<timestamp>/
            (--load adds low-priority CPU hog threads in the guest)
  report    statistics table + budget PASS/FAIL (CI exit code)
            + regression diff between two runs

Numbers measured under QEMU/TCG emulation are relative regression
signals, not hardware latencies.

Python standard library only. No third-party dependencies.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_SDP_DIR = Path.home() / "qnxinstall" / "qnx800"
SUITE_SRC = SCRIPT_DIR / "suite" / "rtlab_suite.c"
DEFAULT_RESULTS = SCRIPT_DIR / "verify" / "suite-results.jsonl"

TARGETS = {
    "x86_64": ("gcc_ntox86_64", "rtlab_suite_x86_64"),
    "aarch64le": ("gcc_ntoaarch64le", "rtlab_suite_aarch64"),
}

KNOWN_BENCHMARKS = {"timer_jitter", "ipc_roundtrip", "pulse_latency"}
REQUIRED_FIELDS = ("benchmark", "samples", "min_us", "mean_us", "p99_us",
                   "max_us", "cycles_per_sec", "unit_note")


def run_shell(cmd, timeout=60):
    """Run a bash command, return (returncode, stdout, stderr)."""
    try:
        p = subprocess.run(["bash", "-c", cmd], capture_output=True,
                           text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", f"timed out after {timeout}s"


def sdp_env_cmd(sdp_dir, inner):
    env = sdp_dir / "qnxsdp-env.sh"
    return f"source {env} >/dev/null 2>&1 && {inner}"


# ---------------------------------------------------------------- doctor

def cmd_doctor(args):
    sdp_dir = Path(args.sdp_dir)
    results = []  # (name, status, detail, fix) status: PASS/FAIL/INFO/WARN

    # 1. SDP env script
    env_file = sdp_dir / "qnxsdp-env.sh"
    if env_file.is_file():
        results.append(("sdp-env", "PASS", str(env_file), ""))
    else:
        results.append(("sdp-env", "FAIL", f"not found: {env_file}",
                        "install QNX SDP 8.0 (QNX Software Center / myQNX) "
                        f"or pass --sdp-dir <path-to-sdp> (looked in {sdp_dir})"))

    # 2. qcc runs and lists the x86_64 target variant
    if env_file.is_file():
        rc, out, err = run_shell(sdp_env_cmd(sdp_dir, "qcc -V 2>&1"))
        if rc == 0 and "gcc_ntox86_64" in out:
            ver = ""
            rc2, out2, _ = run_shell(sdp_env_cmd(sdp_dir, "qcc -Vgcc_ntox86_64 -dumpversion 2>/dev/null || true"))
            if rc2 == 0 and out2.strip():
                ver = f" (gcc {out2.strip()})"
            results.append(("qcc", "PASS", f"qcc -V lists gcc_ntox86_64{ver}", ""))
        else:
            results.append(("qcc", "FAIL",
                            (err or out).strip()[:200] or "qcc -V failed",
                            "reinstall/repair the SDP in QNX Software Center, "
                            "then re-run `rtlab doctor`"))
    else:
        results.append(("qcc", "FAIL", "skipped: no SDP env",
                        "fix the sdp-env check first (see above)"))

    # 3. License: a real micro-compile is the definitive proof.
    if env_file.is_file():
        probe = Path("/tmp/rtlab_doctor_probe.c")
        probe.write_text("int main(void){return 0;}\n")
        rc, out, err = run_shell(sdp_env_cmd(
            sdp_dir, f"qcc -Vgcc_ntox86_64 -o /tmp/rtlab_doctor_probe {probe}"))
        if rc == 0 and Path("/tmp/rtlab_doctor_probe").is_file():
            results.append(("license", "PASS", "micro-compile with qcc succeeded", ""))
        else:
            results.append(("license", "FAIL",
                            (err or out).strip()[:200] or "micro-compile failed",
                            "activate the SDP 8.0 license in QNX Software "
                            "Center (License Manager) / myQNX, then re-run "
                            "`rtlab doctor`"))
    else:
        results.append(("license", "FAIL", "skipped: no SDP env",
                        "fix the sdp-env check first (see above)"))

    # 4. QEMU
    rc, out, err = run_shell("qemu-system-x86_64 --version")
    if rc == 0 and out.strip():
        results.append(("qemu", "PASS", out.strip().splitlines()[0], ""))
    else:
        results.append(("qemu", "FAIL", "qemu-system-x86_64 not found",
                        "sudo apt-get install -y qemu-system-x86"))

    # 5. KVM (informational: TCG works, just slower)
    if Path("/dev/kvm").exists():
        results.append(("kvm", "INFO", "/dev/kvm present (hardware acceleration available)", ""))
    else:
        results.append(("kvm", "INFO", "/dev/kvm absent (QEMU will use TCG emulation)", ""))

    # 6. RAM available (informational; guest uses 1G)
    try:
        mem_kb = None
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                mem_kb = int(line.split()[1])
                break
        if mem_kb is not None:
            gib = mem_kb / 1048576
            status = "INFO" if gib >= 2 else "WARN"
            fix = "" if gib >= 2 else "free up host RAM (guest needs 1 GiB)"
            results.append(("ram", status, f"{gib:.1f} GiB available", fix))
        else:
            results.append(("ram", "WARN", "MemAvailable not found in /proc/meminfo", ""))
    except OSError as e:
        results.append(("ram", "WARN", f"cannot read /proc/meminfo: {e}", ""))

    width = max(len(n) for n, _, _, _ in results)
    failed = False
    for name, status, detail, fix in results:
        print(f"[{status:4}] {name:<{width}}  {detail}")
        if status in ("FAIL", "WARN") and fix:
            print(f"       fix: {fix}")
        if status == "FAIL":
            failed = True
    print("doctor: " + ("FAIL" if failed else "OK"))
    return 1 if failed else 0


# ----------------------------------------------------------------- build

def build_suite(sdp_dir, target):
    """Cross-compile the suite for one target. Returns (rc, out_path)."""
    env_file = sdp_dir / "qnxsdp-env.sh"
    if not env_file.is_file():
        print(f"build: FAIL - SDP env not found: {env_file}", file=sys.stderr)
        print("fix: install QNX SDP 8.0 (QNX Software Center / myQNX) or "
              "pass --sdp-dir <path-to-sdp>; run `rtlab doctor` to check",
              file=sys.stderr)
        return 1, None
    if not SUITE_SRC.is_file():
        print(f"build: FAIL - suite source not found: {SUITE_SRC}", file=sys.stderr)
        print("fix: run rtlab from the rtlab project directory "
              "(suite/rtlab_suite.c must exist next to rtlab.py)",
              file=sys.stderr)
        return 1, None

    variant, out_name = TARGETS[target]
    out_path = SCRIPT_DIR / "suite" / out_name
    cmd = sdp_env_cmd(
        sdp_dir,
        f"qcc -V{variant} -O2 -Wall -Wextra -o {out_path} {SUITE_SRC}")
    rc, out, err = run_shell(cmd, timeout=180)
    if out.strip():
        print(out.rstrip())
    if err.strip():
        print(err.rstrip(), file=sys.stderr)
    if rc != 0 or not out_path.is_file():
        print(f"build: FAIL - qcc exited {rc}", file=sys.stderr)
        print("fix: run `rtlab doctor` to check the SDP install and license",
              file=sys.stderr)
        return 1, None
    return 0, out_path


def cmd_build(args):
    rc, out_path = build_suite(Path(args.sdp_dir), args.target)
    if rc != 0:
        return 1
    size = out_path.stat().st_size
    print(f"build: OK - {out_path} ({size} bytes, target {args.target})")
    return 0


# -------------------------------------------------------------- selftest

def validate_result(obj):
    """Return a list of validation problems (empty = valid)."""
    problems = []
    if not isinstance(obj, dict):
        return ["not a JSON object"]
    for f in REQUIRED_FIELDS:
        if f not in obj:
            problems.append(f"missing field: {f}")
    if problems:
        return problems
    if obj["benchmark"] not in KNOWN_BENCHMARKS:
        problems.append(f"unknown benchmark: {obj['benchmark']!r}")
    if not isinstance(obj["samples"], int) or obj["samples"] <= 0:
        problems.append(f"samples must be a positive int, got {obj['samples']!r}")
    for f in ("min_us", "mean_us", "p99_us", "max_us"):
        if not isinstance(obj[f], (int, float)):
            problems.append(f"{f} must be numeric, got {obj[f]!r}")
    if not problems:
        if not (obj["min_us"] <= obj["mean_us"] <= obj["max_us"]):
            problems.append("ordering violated: min <= mean <= max")
        if not (obj["min_us"] <= obj["p99_us"] <= obj["max_us"]):
            problems.append("ordering violated: min <= p99 <= max")
        if obj["min_us"] < 0:
            problems.append("min_us is negative")
    if not isinstance(obj["cycles_per_sec"], int) or obj["cycles_per_sec"] <= 0:
        problems.append(f"cycles_per_sec must be a positive int, got {obj['cycles_per_sec']!r}")
    if not isinstance(obj["unit_note"], str) or not obj["unit_note"]:
        problems.append("unit_note must be a non-empty string")
    # timer_jitter (phase 2+) also reports the timer period and kernel tick.
    if "period_us" in obj:
        if not isinstance(obj["period_us"], (int, float)) or obj["period_us"] <= 0:
            problems.append(f"period_us must be a positive number, got {obj['period_us']!r}")
    if "tick_us" in obj:
        if not isinstance(obj["tick_us"], (int, float)) or obj["tick_us"] < 0:
            problems.append(f"tick_us must be a non-negative number, got {obj['tick_us']!r}")
    # load (phase 3+): whether CPU hog threads ran during the benchmark.
    if "load" in obj and not isinstance(obj["load"], bool):
        problems.append(f"load must be a boolean, got {obj['load']!r}")
    return problems


def cmd_selftest(args):
    if args.file == "-":
        lines = sys.stdin.read().splitlines()
        source = "<stdin>"
    else:
        path = Path(args.file)
        if not path.is_file():
            print(f"selftest: FAIL - file not found: {path}", file=sys.stderr)
            return 1
        lines = path.read_text().splitlines()
        source = str(path)

    json_lines = [ln for ln in lines if ln.lstrip().startswith("{")]
    if not json_lines:
        print(f"selftest: FAIL - no JSON lines found in {source}", file=sys.stderr)
        return 1

    seen = set()
    failed = False
    for i, ln in enumerate(json_lines, 1):
        try:
            obj = json.loads(ln)
        except json.JSONDecodeError as e:
            print(f"[FAIL] line {i}: invalid JSON: {e}")
            failed = True
            continue
        problems = validate_result(obj)
        if problems:
            print(f"[FAIL] line {i} ({obj.get('benchmark', '?')}): " + "; ".join(problems))
            failed = True
        else:
            seen.add(obj["benchmark"])
            print(f"[PASS] line {i}: {obj['benchmark']} samples={obj['samples']} "
                  f"min={obj['min_us']}us mean={obj['mean_us']}us "
                  f"p99={obj['p99_us']}us max={obj['max_us']}us")
    missing = KNOWN_BENCHMARKS - seen
    if missing and not args.allow_partial:
        print(f"[FAIL] missing benchmarks: {', '.join(sorted(missing))}")
        failed = True
    if not selftest_parsers():
        failed = True
    print("selftest: " + ("FAIL" if failed else "OK"))
    return 1 if failed else 0


def selftest_parsers():
    """Unit-check the report budget parser, budget verdicts and diff logic."""
    ok = True

    def check(name, cond):
        nonlocal ok
        print(f"[{'PASS' if cond else 'FAIL'}] parser: {name}")
        if not cond:
            ok = False

    # budget parsing: valid spec
    try:
        b = parse_budget("ipc_roundtrip.p99_us=200")
        check("parse_budget valid", b == ("ipc_roundtrip", "p99_us", 200.0))
    except ValueError:
        check("parse_budget valid", False)
    # budget parsing: invalid specs must raise
    for bad in ("ipc_roundtrip=200", "nope.p99_us=1", "ipc_roundtrip.nope=1",
                "ipc_roundtrip.p99_us=", "ipc_roundtrip.p99_us=-5", ""):
        try:
            parse_budget(bad)
            check(f"parse_budget rejects {bad!r}", False)
        except ValueError:
            check(f"parse_budget rejects {bad!r}", True)

    def fake(bench, mn, mean, p99, mx):
        return {"benchmark": bench, "samples": 100, "min_us": mn,
                "mean_us": mean, "p99_us": p99, "max_us": mx,
                "cycles_per_sec": 1000000000, "unit_note": "emulated-relative"}

    by = index_by_benchmark([fake("ipc_roundtrip", 10.0, 20.0, 50.0, 90.0)])
    v = evaluate_budgets(by, [("ipc_roundtrip", "p99_us", 200.0),
                              ("ipc_roundtrip", "p99_us", 40.0),
                              ("pulse_latency", "mean_us", 10.0)])
    check("budget PASS verdict", v[0][4] is True)
    check("budget FAIL verdict", v[1][4] is False)
    check("budget missing benchmark fails", v[2][3] is None and v[2][4] is False)

    a = index_by_benchmark([fake("ipc_roundtrip", 10.0, 20.0, 50.0, 90.0)])
    b = index_by_benchmark([fake("ipc_roundtrip", 10.0, 20.0, 75.0, 90.0)])
    rows, regs = diff_runs(a, b, 20.0)
    p99_row = [r for r in rows if r[1] == "p99_us"][0]
    check("diff delta +50%", p99_row[4] is not None and abs(p99_row[4] - 50.0) < 1e-9)
    check("diff flags regression", regs == 1 and p99_row[5] is True)
    rows2, regs2 = diff_runs(a, a, 20.0)
    check("diff identical runs: no regression", regs2 == 0)

    # load field (phase 3): optional, but must be a real boolean when present.
    base = fake("ipc_roundtrip", 10.0, 20.0, 50.0, 90.0)
    check("validate: no load field ok", validate_result(dict(base)) == [])
    check("validate: load=true ok",
          validate_result({**base, "load": True}) == [])
    check("validate: load=false ok",
          validate_result({**base, "load": False}) == [])
    check("validate: load='yes' rejected",
          validate_result({**base, "load": "yes"}) != [])
    check("validate: load=1 rejected",
          validate_result({**base, "load": 1}) != [])
    return ok


# ---------------------------------------------------------- results I/O

METRICS = ("min_us", "mean_us", "p99_us", "max_us")


def load_results(path):
    """Load benchmark results from a run dir, results.json or .jsonl file.

    Returns (benchmarks, meta) where benchmarks is a list of result dicts
    and meta is the run metadata dict (or None for bare JSON-lines files).
    Raises ValueError with a clear message on any problem.
    """
    p = Path(path)
    if p.is_dir():
        cand = p / "results.json"
        if not cand.is_file():
            raise ValueError(f"no results.json in run dir: {p} "
                             f"(is this a runs/<timestamp>/ dir from `rtlab run`?)")
        p = cand
    if not p.is_file():
        raise ValueError(f"results file not found: {p} "
                         f"(run `rtlab run` first, or check the path)")

    text = p.read_text()
    benchmarks, meta = None, None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        data = None
    if isinstance(data, dict) and "benchmarks" in data:
        benchmarks = data["benchmarks"]
        meta = {k: v for k, v in data.items() if k != "benchmarks"}
    elif isinstance(data, list):
        benchmarks = data
    elif isinstance(data, dict) and "benchmark" in data:
        benchmarks = [data]
    else:
        # JSON-lines (phase 1 format): one benchmark object per line.
        benchmarks = []
        for i, ln in enumerate(text.splitlines(), 1):
            ln = ln.strip()
            if not ln:
                continue
            try:
                benchmarks.append(json.loads(ln))
            except json.JSONDecodeError as e:
                raise ValueError(f"{p} line {i}: invalid JSON: {e}")
    if not benchmarks:
        raise ValueError(f"no benchmark results found in {p}")
    for obj in benchmarks:
        problems = validate_result(obj)
        if problems:
            raise ValueError(
                f"{p}: invalid result for {obj.get('benchmark', '?')!r}: "
                + "; ".join(problems))
    return benchmarks, meta


def index_by_benchmark(benchmarks):
    return {b["benchmark"]: b for b in benchmarks}


# ------------------------------------------------------------------- run

SNIP_BEGIN = "# RTLAB-SUITE-BEGIN"
SNIP_END = "# RTLAB-SUITE-END"
SUITE_BEGIN = "RTLAB-SUITE-BEGIN"
SUITE_END_RE = re.compile(r"RTLAB-SUITE-END rc=(-?\d+)")


def ensure_snippet_block(path, block_lines):
    """Insert/replace the rtlab-managed block in a mkqnximage snippet file."""
    lines = path.read_text().splitlines() if path.is_file() else []
    out, in_block = [], False
    for ln in lines:
        if ln.strip() == SNIP_BEGIN:
            in_block = True
            continue
        if ln.strip() == SNIP_END:
            in_block = False
            continue
        if not in_block:
            out.append(ln)
    while out and not out[-1].strip():
        out.pop()
    out.append(SNIP_BEGIN)
    out.extend(block_lines)
    out.append(SNIP_END)
    path.write_text("\n".join(out) + "\n")


def mkqnximage(sdp_dir, image_dir, clean, timeout=600):
    flags = "--type=qemu --arch=x86_64 --noprompt" + (" --clean" if clean else "")
    cmd = sdp_env_cmd(sdp_dir, f"cd {image_dir} && mkqnximage {flags}")
    return run_shell(cmd, timeout=timeout)


def prepare_image(sdp_dir, image_dir, suite_bin, samples, period_ms,
                  load=False):
    """Generate (if needed) + inject suite + --clean rebuild. Returns rc."""
    image_dir.mkdir(parents=True, exist_ok=True)
    ifs_snip = image_dir / "local" / "snippets" / "ifs_files.custom"
    post_snip = image_dir / "local" / "snippets" / "post_start.custom"
    if not ifs_snip.is_file():
        print("run: generating mkqnximage structure (first time)...")
        rc, out, err = mkqnximage(sdp_dir, image_dir, clean=False)
        if rc != 0 or not ifs_snip.is_file():
            print(f"run: FAIL - mkqnximage generate exited {rc}", file=sys.stderr)
            print((err or out).strip()[-2000:], file=sys.stderr)
            print("fix: run `rtlab doctor` to check the SDP install and "
                  "license, then retry", file=sys.stderr)
            return 1
    suite_cmd = f"/proc/boot/rtlab_suite all {samples} {period_ms}"
    if load:
        suite_cmd += " --load"
    ensure_snippet_block(ifs_snip, [f"[perms=755] rtlab_suite={suite_bin}"])
    ensure_snippet_block(post_snip, [
        f'echo "{SUITE_BEGIN}"',
        suite_cmd,
        'echo "RTLAB-SUITE-END rc=$?"',
    ])
    print("run: rebuilding image with suite (--clean)...")
    rc, out, err = mkqnximage(sdp_dir, image_dir, clean=True)
    if rc != 0:
        print(f"run: FAIL - mkqnximage --clean exited {rc}", file=sys.stderr)
        print((err or out).strip()[-2000:], file=sys.stderr)
        print("fix: run `rtlab doctor` to check the SDP install and "
              "license, then retry", file=sys.stderr)
        return 1
    for need in ("output/ifs.bin", "output/disk-qemu.vmdk"):
        if not (image_dir / need).is_file():
            print(f"run: FAIL - missing image artifact: {image_dir / need}",
                  file=sys.stderr)
            print("fix: delete the image dir and re-run to regenerate it "
                  f"from scratch: rm -rf {image_dir}", file=sys.stderr)
            return 1
    return 0


def boot_and_collect(image_dir, run_dir, timeout_s):
    """Boot QEMU headless (exact BOOT-GATE command), wait for suite end.

    Returns (transcript_text, suite_rc_or_None, elapsed_s).
    """
    transcript = run_dir / "transcript.log"
    pidfile = run_dir / "qemu.pid"
    qemu_cmd = [
        "qemu-system-x86_64",
        "-smp", "2",
        "-cpu", "max",
        "-m", "1G",
        "-drive", "file=output/disk-qemu.vmdk,if=ide,id=drv0",
        "-netdev", "user,id=net0,hostfwd=tcp::5500-:22",
        "-device", "virtio-net-pci,netdev=net0",
        "-kernel", "output/ifs.bin",
        "-object", "rng-random,filename=/dev/urandom,id=rng0",
        "-device", "virtio-rng-pci,rng=rng0",
        "-monitor", "none",
        "-display", "none",
        "-serial", f"file:{transcript}",
        "-pidfile", str(pidfile),
    ]
    with open(run_dir / "qemu.out", "w") as qout:
        proc = subprocess.Popen(qemu_cmd, cwd=image_dir,
                                stdout=qout, stderr=subprocess.STDOUT)
    start = time.monotonic()
    suite_rc = None
    text = ""
    try:
        while time.monotonic() - start < timeout_s:
            if transcript.is_file():
                text = transcript.read_text(errors="replace")
                m = SUITE_END_RE.search(text)
                if m:
                    suite_rc = int(m.group(1))
                    break
            if proc.poll() is not None:
                break
            time.sleep(0.5)
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
    if transcript.is_file():
        text = transcript.read_text(errors="replace")
        m = SUITE_END_RE.search(text)
        if m:
            suite_rc = int(m.group(1))
    return text, suite_rc, time.monotonic() - start


def extract_benchmarks(transcript_text):
    """Extract suite JSON objects between the BEGIN/END markers."""
    begin = transcript_text.find(SUITE_BEGIN)
    segment = transcript_text[begin:] if begin >= 0 else transcript_text
    found = []
    for ln in segment.splitlines():
        ln = ln.strip()
        if ln.startswith("{"):
            try:
                found.append(json.loads(ln))
            except json.JSONDecodeError:
                pass
    return found


def cmd_run(args):
    sdp_dir = Path(args.sdp_dir)
    image_dir = Path(args.image_dir)
    runs_dir = Path(args.runs_dir)

    if shutil.which("qemu-system-x86_64") is None:
        print("run: FAIL - qemu-system-x86_64 not found in PATH",
              file=sys.stderr)
        print("fix: sudo apt-get install -y qemu-system-x86 "
              "(then re-run `rtlab doctor`)", file=sys.stderr)
        return 1

    rc, suite_bin = build_suite(sdp_dir, "x86_64")
    if rc != 0:
        print("run: FAIL - suite build failed", file=sys.stderr)
        return 1
    print(f"run: suite built: {suite_bin}")
    if args.load:
        print("run: load mode ON (low-priority CPU hog threads in guest)")

    rc = prepare_image(sdp_dir, image_dir, suite_bin,
                       args.samples, args.period_ms, load=args.load)
    if rc != 0:
        return 1
    print("run: image ready")

    run_id = datetime.now().strftime("%Y%m%d-%H%M%S")
    run_dir = runs_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    print(f"run: booting QEMU (timeout {args.timeout}s)...")
    text, suite_rc, elapsed = boot_and_collect(image_dir, run_dir, args.timeout)
    benchmarks = extract_benchmarks(text)

    problems = []
    if SUITE_BEGIN not in text:
        problems.append("suite BEGIN marker not seen in transcript "
                        "(guest boot failed before post_start?) - "
                        f"check {run_dir / 'transcript.log'} and run "
                        "`rtlab doctor`")
    if suite_rc is None:
        problems.append(f"suite END marker not seen within {args.timeout}s "
                        f"(boot timeout) - raise --timeout or check "
                        f"{run_dir / 'transcript.log'}")
    elif suite_rc != 0:
        problems.append(f"suite exited rc={suite_rc} - check "
                        f"{run_dir / 'transcript.log'} for suite stderr")
    seen = set()
    for obj in benchmarks:
        probs = validate_result(obj)
        if probs:
            problems.append(f"{obj.get('benchmark', '?')}: " + "; ".join(probs))
        else:
            seen.add(obj["benchmark"])
    missing = KNOWN_BENCHMARKS - seen
    if missing:
        problems.append(f"missing benchmarks: {', '.join(sorted(missing))} "
                        f"(incomplete JSON in transcript - check "
                        f"{run_dir / 'transcript.log'})")

    results = {
        "tool": "rtlab",
        "run_id": run_id,
        "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
        "arch": "x86_64",
        "target": "QEMU (TCG, no KVM)",
        "samples": args.samples,
        "period_ms": args.period_ms,
        "load": bool(args.load),
        "suite_rc": suite_rc,
        "boot_elapsed_s": round(elapsed, 2),
        "benchmarks": benchmarks,
    }
    results_path = run_dir / "results.json"
    results_path.write_text(json.dumps(results, indent=2) + "\n")
    print(f"run: transcript: {run_dir / 'transcript.log'}")
    print(f"run: results:    {results_path}")
    print(f"run: boot+suite elapsed {elapsed:.1f}s, suite rc={suite_rc}")
    if problems:
        for p in problems:
            print(f"run: FAIL - {p}", file=sys.stderr)
        return 1
    print(f"run: OK - {len(benchmarks)} benchmarks collected")
    return 0


# ---------------------------------------------------------------- report

def parse_budget(spec):
    """Parse 'BENCH.METRIC=VALUE' -> (bench, metric, float). ValueError if bad."""
    m = re.fullmatch(r"([a-z_]+)\.([a-z0-9_]+)=([0-9]+(?:\.[0-9]+)?)", spec.strip())
    if not m:
        raise ValueError(f"bad budget {spec!r} (expected BENCH.METRIC=VALUE, "
                         f"e.g. ipc_roundtrip.p99_us=200)")
    bench, metric, value = m.group(1), m.group(2), float(m.group(3))
    if bench not in KNOWN_BENCHMARKS:
        raise ValueError(f"unknown benchmark in budget: {bench!r} "
                         f"(known: {', '.join(sorted(KNOWN_BENCHMARKS))})")
    if metric not in METRICS:
        raise ValueError(f"unknown metric in budget: {metric!r} "
                         f"(known: {', '.join(METRICS)})")
    return bench, metric, value


def evaluate_budgets(by_bench, budgets):
    """Return list of (bench, metric, limit, actual_or_None, passed)."""
    verdicts = []
    for bench, metric, limit in budgets:
        obj = by_bench.get(bench)
        actual = obj.get(metric) if obj else None
        passed = actual is not None and actual <= limit
        verdicts.append((bench, metric, limit, actual, passed))
    return verdicts


def diff_runs(by_a, by_b, threshold_pct):
    """Per-benchmark per-metric delta % of B vs A + regression flags.

    Returns (rows, regressions) where rows are
    (bench, metric, a, b, delta_pct_or_None, is_regression).
    """
    rows, regressions = [], 0
    for bench in sorted(set(by_a) | set(by_b)):
        a, b = by_a.get(bench), by_b.get(bench)
        if a is None or b is None:
            rows.append((bench, "-", None, None, None, False))
            continue
        for metric in METRICS:
            av, bv = a[metric], b[metric]
            delta = None if av == 0 else (bv - av) / av * 100.0
            is_reg = delta is not None and delta > threshold_pct
            if is_reg:
                regressions += 1
            rows.append((bench, metric, av, bv, delta, is_reg))
    return rows, regressions


def print_table(benchmarks):
    header = f"{'benchmark':<16} {'samples':>7} {'min_us':>10} {'mean_us':>10} {'p99_us':>10} {'max_us':>10}"
    print(header)
    print("-" * len(header))
    for b in benchmarks:
        print(f"{b['benchmark']:<16} {b['samples']:>7} {b['min_us']:>10.2f} "
              f"{b['mean_us']:>10.2f} {b['p99_us']:>10.2f} {b['max_us']:>10.2f}")
    tj = index_by_benchmark(benchmarks).get("timer_jitter")
    if tj and "period_us" in tj:
        print(f"timer_jitter: period_us={tj['period_us']} tick_us={tj.get('tick_us')}")
    if any(b.get("load") for b in benchmarks):
        print("load: CPU hog threads were running during this run")
    print("note: numbers are emulated-relative (QEMU/TCG), not hardware latencies")


def cmd_report(args):
    if args.compare:
        try:
            bench_a, _ = load_results(args.compare[0])
            bench_b, _ = load_results(args.compare[1])
        except ValueError as e:
            print(f"report: FAIL - {e}", file=sys.stderr)
            return 2
        by_a, by_b = index_by_benchmark(bench_a), index_by_benchmark(bench_b)
        rows, regressions = diff_runs(by_a, by_b, args.threshold)
        load_a = any(b.get("load") for b in bench_a)
        load_b = any(b.get("load") for b in bench_b)
        print(f"diff: A={args.compare[0]}")
        print(f"      B={args.compare[1]}")
        print(f"      load: A={'on' if load_a else 'off'} "
              f"B={'on' if load_b else 'off'}")
        print(f"{'benchmark':<16} {'metric':<8} {'A':>10} {'B':>10} {'delta%':>9}  flag")
        print("-" * 66)
        for bench, metric, av, bv, delta, is_reg in rows:
            if metric == "-":
                side = "A only" if bench in by_a else "B only"
                print(f"{bench:<16} {'-':<8} {'-':>10} {'-':>10} {'-':>9}  ({side})")
                continue
            d = "n/a" if delta is None else f"{delta:+.1f}"
            flag = "REGRESSION" if is_reg else ""
            print(f"{bench:<16} {metric:<8} {av:>10.2f} {bv:>10.2f} {d:>9}  {flag}")
        print(f"report: {'FAIL' if regressions else 'OK'} - "
              f"{regressions} regression(s) over {args.threshold:g}% threshold")
        return 1 if regressions else 0

    if not args.results:
        print("report: FAIL - give a results file/run dir or --compare A B",
              file=sys.stderr)
        return 2
    try:
        benchmarks, meta = load_results(args.results)
        budgets = [parse_budget(s) for s in (args.budget or [])]
    except ValueError as e:
        print(f"report: FAIL - {e}", file=sys.stderr)
        return 2

    if meta:
        print(f"run {meta.get('run_id', '?')} @ {meta.get('timestamp', '?')} "
              f"({meta.get('arch', '?')}, samples={meta.get('samples', '?')}, "
              f"period_ms={meta.get('period_ms', '?')}, "
              f"load={'on' if meta.get('load') else 'off'})")
    print_table(benchmarks)

    if budgets:
        by_bench = index_by_benchmark(benchmarks)
        verdicts = evaluate_budgets(by_bench, budgets)
        failed = 0
        for bench, metric, limit, actual, passed in verdicts:
            actual_s = "missing" if actual is None else f"{actual:.2f}"
            print(f"[{'PASS' if passed else 'FAIL'}] {bench}.{metric} "
                  f"= {actual_s}us (budget <= {limit:g}us)")
            if not passed:
                failed += 1
        print("report: " + ("FAIL" if failed else "OK"))
        return 1 if failed else 0
    print("report: OK")
    return 0


# ------------------------------------------------------------------ main

def main(argv=None):
    p = argparse.ArgumentParser(
        prog="rtlab",
        description="RT Latency Lab - measure QNX 8.0 real-time latency, "
                    "not just whether it boots.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="examples:\n"
               "  rtlab doctor\n"
               "  rtlab build --target aarch64le\n"
               "  rtlab run\n"
               "  rtlab run --samples 2000 --load\n"
               "  rtlab report runs/20261128-114811 "
               "--budget ipc_roundtrip.p99_us=200\n"
               "  rtlab report --compare runs/20261128-114811 "
               "runs/20261128-114856\n"
               "  rtlab selftest")
    sub = p.add_subparsers(dest="command", metavar="<command>")

    d = sub.add_parser(
        "doctor", help="check SDP, license, QEMU, KVM and RAM",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="example:\n  rtlab doctor\n"
               "  rtlab doctor --sdp-dir ~/qnxinstall/qnx800")
    d.add_argument("--sdp-dir", default=str(DEFAULT_SDP_DIR),
                   help=f"QNX SDP 8.0 install dir (default: {DEFAULT_SDP_DIR})")
    d.set_defaults(func=cmd_doctor)

    b = sub.add_parser(
        "build", help="cross-compile the on-target suite with qcc",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="examples:\n  rtlab build\n  rtlab build --target aarch64le")
    b.add_argument("--target", choices=sorted(TARGETS), default="x86_64",
                   help="target architecture (default: x86_64)")
    b.add_argument("--sdp-dir", default=str(DEFAULT_SDP_DIR),
                   help=f"QNX SDP 8.0 install dir (default: {DEFAULT_SDP_DIR})")
    b.set_defaults(func=cmd_build)

    s = sub.add_parser(
        "selftest", help="validate suite JSON output",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="examples:\n  rtlab selftest\n"
               "  grep '^{' runs/<id>/transcript.log | rtlab selftest -")
    s.add_argument("file", nargs="?", default=str(DEFAULT_RESULTS),
                   help=f"JSON-lines file to validate, or - for stdin "
                        f"(default: {DEFAULT_RESULTS})")
    s.add_argument("--allow-partial", action="store_true",
                   help="do not require all three benchmarks to be present")
    s.set_defaults(func=cmd_selftest)

    r = sub.add_parser(
        "run", help="build suite, generate image, boot QEMU, "
                    "collect results JSON (x86_64 guest)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="examples:\n  rtlab run\n"
               "  rtlab run --samples 2000 --period-ms 1\n"
               "  rtlab run --load\n"
               "  rtlab run --load --timeout 300")
    r.add_argument("--samples", type=int, default=1000,
                   help="benchmark samples per benchmark (default: 1000)")
    r.add_argument("--period-ms", type=int, default=2,
                   help="timer_jitter period in ms (default: 2)")
    r.add_argument("--load", action="store_true",
                   help="run low-priority CPU hog threads in the guest "
                        "during the benchmarks (suite --load)")
    r.add_argument("--timeout", type=int, default=180,
                   help="QEMU boot+suite timeout in seconds (default: 180)")
    r.add_argument("--image-dir", default=str(SCRIPT_DIR / "image"),
                   help=f"mkqnximage work dir (default: {SCRIPT_DIR / 'image'})")
    r.add_argument("--runs-dir", default=str(SCRIPT_DIR / "runs"),
                   help=f"where run results are stored (default: {SCRIPT_DIR / 'runs'})")
    r.add_argument("--sdp-dir", default=str(DEFAULT_SDP_DIR),
                   help=f"QNX SDP 8.0 install dir (default: {DEFAULT_SDP_DIR})")
    r.set_defaults(func=cmd_run)

    rep = sub.add_parser(
        "report", help="statistics table + budget PASS/FAIL "
                       "+ regression diff between two runs",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="examples:\n  rtlab report runs/20261128-114811\n"
               "  rtlab report runs/20261128-114811 "
               "--budget ipc_roundtrip.p99_us=200 "
               "--budget timer_jitter.max_us=5000\n"
               "  rtlab report --compare runs/20261128-114811 "
               "runs/20261128-114856\n"
               "  rtlab report --compare runs/A runs/B --threshold 10")
    rep.add_argument("results", nargs="?",
                     help="run dir, results.json or .jsonl file to report on")
    rep.add_argument("--budget", action="append", metavar="BENCH.METRIC=US",
                     help="latency budget, e.g. ipc_roundtrip.p99_us=200 "
                          "(repeatable; exit 1 if any budget fails)")
    rep.add_argument("--compare", nargs=2, metavar=("RUN_A", "RUN_B"),
                     help="diff two runs (files or run dirs); exit 1 if any "
                          "metric regresses beyond --threshold")
    rep.add_argument("--threshold", type=float, default=20.0,
                     help="regression threshold in percent for --compare "
                          "(default: 20)")
    rep.set_defaults(func=cmd_report)

    args = p.parse_args(argv)
    if not hasattr(args, "func"):
        p.print_help()
        return 2
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
