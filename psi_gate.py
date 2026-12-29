#!/usr/bin/env python3
"""Linux PSI (Pressure Stall Information) anti-choke wrapper for systemd timers and cron jobs.

Zero external dependencies (Python 3.10+ stdlib only). Reads /proc/pressure/{cpu,memory,io},
/proc/loadavg, and /proc/meminfo before launching background batch workloads so timers do not
pile onto small VPSes during interactive bursts.

Usage:
  psi_gate.py --check [--json]
  psi_gate.py [--max-wait 180] [--on-timeout run-degraded|skip|fail] -- <cmd> [args...]
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
import time
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows testing fallback
    fcntl = None  # type: ignore[assignment]

DEFAULT_LOG_PATH = Path(
    os.environ.get("PSI_GATE_LOG", str(Path.home() / ".local" / "share" / "psi-gate" / "events.jsonl"))
)
MAX_LOG_BYTES = 1024 * 1024  # 1 MiB


def _read_lines(path: Path) -> list[str]:
    try:
        return path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return []


def _nonnegative(raw: str) -> float:
    value = float(raw)
    if not math.isfinite(value) or value < 0:
        raise ValueError("Expected a finite nonnegative number")
    return value


def read_pressure_snapshot(proc_root: Path = Path("/proc")) -> dict[str, Any]:
    """Read Linux PSI, load average, and MemAvailable from procfs."""
    snap: dict[str, Any] = {
        "readable": False,
        "cpu_some_10": 0.0,
        "cpu_some_60": 0.0,
        "mem_some_10": 0.0,
        "mem_full_10": 0.0,
        "io_some_10": 0.0,
        "io_full_10": 0.0,
        "load1": 0.0,
        "mem_avail_mb": 8192.0,
    }
    for key, fn in (("cpu", "cpu"), ("mem", "memory"), ("io", "io")):
        for line in _read_lines(proc_root / "pressure" / fn):
            fields = line.split()
            if not fields:
                continue
            for field in fields[1:]:
                avg, _, raw = field.partition("=")
                metric = f"{key}_{fields[0]}_{avg.removeprefix('avg')}"
                if avg not in ("avg10", "avg60") or metric not in snap:
                    continue
                try:
                    value = _nonnegative(raw)
                except ValueError:
                    continue
                if value <= 100:
                    snap[metric] = value
                    snap["readable"] = True

    load = _read_lines(proc_root / "loadavg")
    if load and load[0].split():
        try:
            snap["load1"] = _nonnegative(load[0].split()[0])
        except ValueError:
            pass
    for line in _read_lines(proc_root / "meminfo"):
        fields = line.split()
        if len(fields) >= 2 and fields[0] == "MemAvailable:":
            try:
                snap["mem_avail_mb"] = round(_nonnegative(fields[1]) / 1024.0, 1)
            except ValueError:
                continue
            break
    return snap


def evaluate_gate(
    snap: dict[str, Any],
    *,
    cpu_max: float = 40.0,
    cpu60_max: float = 35.0,
    mem_max: float = 15.0,
    mem_full_max: float = 5.0,
    io_max: float = 30.0,
    io_full_max: float = 10.0,
    min_avail_mb: float = 1536.0,
    load_max: float = 3.5,
) -> tuple[bool, list[str]]:
    """Return (pass, busy_reasons). Fails open when kernel PSI is unavailable."""
    if not snap.get("readable"):
        return True, []
    reasons: list[str] = []
    if snap["cpu_some_10"] >= cpu_max or snap["cpu_some_60"] >= cpu60_max:
        reasons.append(f"cpu_psi={snap['cpu_some_10']:.1f}/{snap['cpu_some_60']:.1f}%")
    if snap["mem_some_10"] >= mem_max or snap["mem_full_10"] >= mem_full_max:
        reasons.append(f"mem_psi={snap['mem_some_10']:.1f}/{snap['mem_full_10']:.1f}%")
    if snap["mem_avail_mb"] < min_avail_mb:
        reasons.append(f"avail_mb={snap['mem_avail_mb']:.0f}<{min_avail_mb:.0f}")
    if snap["io_some_10"] >= io_max or snap["io_full_10"] >= io_full_max:
        reasons.append(f"io_psi={snap['io_some_10']:.1f}/{snap['io_full_10']:.1f}%")
    if snap["load1"] >= load_max:
        reasons.append(f"load1={snap['load1']:.2f}>={load_max:.2f}")
    return len(reasons) == 0, reasons


def has_headroom(snapshot: dict[str, Any], *, cores: int = 2) -> bool:
    """Burst-aware admission check for small multi-core systems."""
    busy = snapshot["load1"] >= max(3.5, cores * 1.75) or (
        snapshot["load1"] >= float(cores) and snapshot["cpu_some_10"] >= 60.0
    )
    limit = 35.0 if busy else 60.0
    ok, _ = evaluate_gate(snapshot, cpu_max=float("inf"), cpu60_max=limit, load_max=float("inf"))
    return ok


def _log_event(
    action: str,
    waited_s: float,
    reasons: list[str],
    cmd: list[str],
    log_path: Path = DEFAULT_LOG_PATH,
) -> None:
    if not log_path:
        return
    try:
        log_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        rec = {
            "at": datetime.now(timezone.utc).isoformat(),
            "action": action,
            "waited_sec": round(waited_s, 1),
            "reasons": reasons,
            "cmd": Path(cmd[0]).name if cmd else "",
        }
        line = (json.dumps(rec, ensure_ascii=False) + "\n").encode("utf-8", errors="replace")
        if len(line) > MAX_LOG_BYTES:
            return
        flags = os.O_CREAT | os.O_RDWR | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(log_path, flags, 0o600)
        with os.fdopen(fd, "a+b") as fh:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            size = os.fstat(fd).st_size
            overflow = size + len(line) - MAX_LOG_BYTES
            if size:
                fh.seek(size - 1)
            if overflow > 0 or (size and fh.read(1) != b"\n"):
                # Read only a bounded tail, dropping a partial first or last record.
                fh.seek(max(0, overflow - 1))
                tail = fh.read(MAX_LOG_BYTES + 1)
                if overflow > 0:
                    tail = tail.partition(b"\n")[2]
                fh.seek(0)
                fh.truncate(0)
                fh.writelines(row for row in tail.splitlines(keepends=True)[-500:] if row.endswith(b"\n"))
            fh.write(line)
    except OSError:
        pass


def _exec_degraded(cmd: list[str]) -> int:
    if hasattr(os, "nice"):
        try:
            os.nice(19)
        except OSError:
            pass
    ionice = shutil.which("ionice")
    full_cmd = [ionice, "-c", "3", *cmd] if ionice else cmd
    return subprocess.call(full_cmd)


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    cmd: list[str] = []
    if "--" in raw:
        idx = raw.index("--")
        raw, cmd = raw[:idx], raw[idx + 1 :]

    ap = argparse.ArgumentParser(description="Linux PSI anti-choke pre-flight gate")
    ap.add_argument("--check", action="store_true", help="Check pressure once and exit 0 (pass) or 1 (busy)")
    ap.add_argument("--json", action="store_true", help="Emit JSON output in --check mode")
    ap.add_argument("--proc-root", type=Path, default=Path("/proc"), help="Override /proc path (useful for testing)")
    ap.add_argument("--max-wait", type=_nonnegative, default=180.0, help="Max seconds to wait before --on-timeout")
    ap.add_argument("--on-timeout", choices=("run-degraded", "skip", "fail"), default="run-degraded")
    ap.add_argument("--cpu-max", type=_nonnegative, default=40.0)
    ap.add_argument("--cpu60-max", type=_nonnegative, default=35.0)
    ap.add_argument("--mem-max", type=_nonnegative, default=15.0)
    ap.add_argument("--io-max", type=_nonnegative, default=30.0)
    ap.add_argument("--min-avail-mb", type=_nonnegative, default=1536.0)
    ap.add_argument("--load-max", type=_nonnegative, default=3.5)
    args = ap.parse_args(raw)

    def check_once() -> tuple[dict[str, Any], bool, list[str]]:
        snap = read_pressure_snapshot(args.proc_root)
        ok, reasons = evaluate_gate(
            snap,
            cpu_max=args.cpu_max,
            cpu60_max=args.cpu60_max,
            mem_max=args.mem_max,
            io_max=args.io_max,
            min_avail_mb=args.min_avail_mb,
            load_max=args.load_max,
        )
        return snap, ok, reasons

    snap, ok, reasons = check_once()
    if args.check or not cmd:
        if args.json:
            print(json.dumps({"pass": ok, "status": "pass" if ok else "busy", "reasons": reasons, "snapshot": snap}))
        else:
            print("PASS" if ok else f"BUSY ({', '.join(reasons)})")
        return 0 if ok else 1

    t0 = time.monotonic()
    steps = (15.0, 30.0, 45.0)
    attempt = 0
    while not ok:
        elapsed = time.monotonic() - t0
        if elapsed >= args.max_wait:
            if args.on_timeout == "skip":
                _log_event("timeout_skip", elapsed, reasons, cmd)
                return 0
            if args.on_timeout == "fail":
                _log_event("timeout_fail", elapsed, reasons, cmd)
                return 75
            _log_event("timeout_run_degraded", elapsed, reasons, cmd)
            return _exec_degraded(cmd)
        base = steps[min(attempt, len(steps) - 1)]
        sleep_s = min(args.max_wait - elapsed, base * random.uniform(0.8, 1.2))
        if sleep_s > 0:
            time.sleep(sleep_s)
        attempt += 1
        snap, ok, reasons = check_once()

    waited = time.monotonic() - t0
    if waited >= 1.0:
        _log_event("waited_pass", waited, [], cmd)
    return subprocess.call(cmd)


if __name__ == "__main__":
    raise SystemExit(main())
