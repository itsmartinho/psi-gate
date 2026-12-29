"""Unit tests for psi_gate using synthetic /proc fixtures."""
from __future__ import annotations

import json
import pathlib
import tempfile
import unittest
from unittest.mock import patch

import psi_gate


def _write_proc(
    root: pathlib.Path,
    *,
    cpu: str = "some avg10=1.20 avg60=2.50 avg300=1.00 total=100\n",
    memory: str = "some avg10=0.00 avg60=0.00 avg300=0.00 total=0\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=0\n",
    io: str = "some avg10=0.50 avg60=0.20 avg300=0.10 total=10\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=0\n",
    loadavg: str = "0.45 0.30 0.25 1/120 1234\n",
    mem_avail_kb: int = 4 * 1024 * 1024,
) -> None:
    (root / "pressure").mkdir(parents=True, exist_ok=True)
    (root / "pressure" / "cpu").write_text(cpu, encoding="utf-8")
    (root / "pressure" / "memory").write_text(memory, encoding="utf-8")
    (root / "pressure" / "io").write_text(io, encoding="utf-8")
    (root / "loadavg").write_text(loadavg, encoding="utf-8")
    (root / "meminfo").write_text(f"MemTotal:        8388608 kB\nMemAvailable:    {mem_avail_kb} kB\n", encoding="utf-8")


class PsiGateTests(unittest.TestCase):
    def test_bad_field_does_not_hide_pressure_or_low_memory(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _write_proc(root, cpu="some avg10=unavailable avg60=65 total=unknown\n",
                        memory="some avg10=54 avg60=NaN\n", mem_avail_kb=1024, loadavg="")
            snap = psi_gate.read_pressure_snapshot(root)
            self.assertEqual(snap["cpu_some_60"], 65.0)
            self.assertEqual(snap["mem_some_10"], 54.0)
            self.assertEqual(snap["mem_avail_mb"], 1.0)
            ok, reasons = psi_gate.evaluate_gate(snap)
            self.assertFalse(ok)
            self.assertEqual(len(reasons), 3)

    def test_empty_files_and_nonfinite_values_are_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _write_proc(root, cpu="some avg10=NaN avg60=inf\n", memory="", io="", loadavg="")
            (root / "meminfo").write_text("MemAvailable:\n", encoding="utf-8")
            snap = psi_gate.read_pressure_snapshot(root)
            self.assertFalse(snap["readable"])
            self.assertTrue(psi_gate.evaluate_gate(snap)[0])
            json.dumps(snap, allow_nan=False)

    def test_event_log_never_exceeds_byte_limit_or_cuts_json(self) -> None:
        with tempfile.TemporaryDirectory() as td, patch.object(psi_gate, "MAX_LOG_BYTES", 512):
            log = pathlib.Path(td) / "events.jsonl"
            log.write_bytes(b" " * 512)
            for n in range(12):
                psi_gate._log_event("waited_pass", n, ["\u2603" * 8], ["job", "hidden-argument"], log)
                self.assertLessEqual(log.stat().st_size, 512)
                records = [json.loads(line) for line in log.read_bytes().splitlines()]
                self.assertEqual(records[-1]["waited_sec"], n)
                self.assertNotIn("hidden-argument", log.read_text(encoding="utf-8"))
            self.assertGreater(len(records), 1)

    def test_partial_event_and_oversize_event(self) -> None:
        with tempfile.TemporaryDirectory() as td, patch.object(psi_gate, "MAX_LOG_BYTES", 512):
            log = pathlib.Path(td) / "events.jsonl"
            log.write_bytes(b'{"previous":true}\n{"broken":')
            psi_gate._log_event("timeout_fail", 1, [], ["job"], log)
            rows = [json.loads(row) for row in log.read_bytes().splitlines()]
            self.assertEqual(len(rows), 2)
            self.assertTrue(rows[0]["previous"])
            self.assertEqual(rows[1]["action"], "timeout_fail")
            saved = log.read_bytes()
            psi_gate._log_event("timeout_fail", 1, ["x" * 512], ["job"], log)
            self.assertEqual(saved, log.read_bytes())

    @unittest.skipIf(psi_gate.fcntl is None, "Requires Linux file locks")
    def test_permissions_symlinks_and_lock_contention(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            log = pathlib.Path(td) / "events.jsonl"
            psi_gate._log_event("timeout_skip", 1, [], ["job"], log)
            self.assertEqual(log.stat().st_mode & 0o777, 0o600)
            saved = log.read_bytes()
            link = log.with_name("link")
            link.symlink_to(log)
            psi_gate._log_event("timeout_skip", 2, [], ["job"], link)
            with log.open("rb") as owner:
                psi_gate.fcntl.flock(owner, psi_gate.fcntl.LOCK_EX)
                psi_gate._log_event("timeout_skip", 3, [], ["job"], log)
            self.assertEqual(saved, log.read_bytes())

    def test_invalid_budget_is_rejected_before_launch(self) -> None:
        with patch("sys.stderr"), patch.object(psi_gate.subprocess, "call") as launch:
            for arg in ("nan", "inf", "-1"):
                with self.subTest(arg=arg):
                    with self.assertRaises(SystemExit) as result:
                        psi_gate.main(["--max-wait", arg, "--", "test-job"])
                    self.assertEqual(result.exception.code, 2)
            launch.assert_not_called()

    def test_idle_system_passes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _write_proc(root)
            snap = psi_gate.read_pressure_snapshot(root)
            ok, reasons = psi_gate.evaluate_gate(snap)
            self.assertTrue(snap["readable"])
            self.assertTrue(ok)
            self.assertEqual(reasons, [])
            self.assertTrue(psi_gate.has_headroom(snap))

    def test_high_cpu_mem_io_load_triggers_busy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _write_proc(
                root,
                cpu="some avg10=55.00 avg60=42.00 avg300=15.00 total=999\n",
                memory="some avg10=20.00 avg60=10.00 avg300=5.00 total=50\nfull avg10=6.50 avg60=2.00 avg300=1.00 total=10\n",
                io="some avg10=35.00 avg60=12.00 avg300=4.00 total=20\nfull avg10=12.00 avg60=3.00 avg300=1.00 total=5\n",
                loadavg="4.10 3.20 2.00 5/200 4321\n",
                mem_avail_kb=512 * 1024,
            )
            snap = psi_gate.read_pressure_snapshot(root)
            ok, reasons = psi_gate.evaluate_gate(snap)
            self.assertFalse(ok)
            self.assertEqual(len(reasons), 5)
            self.assertFalse(psi_gate.has_headroom(snap))

    def test_missing_psi_fails_open(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            snap = psi_gate.read_pressure_snapshot(pathlib.Path(td))
            self.assertFalse(snap["readable"])
            ok, reasons = psi_gate.evaluate_gate(snap)
            self.assertTrue(ok)
            self.assertEqual(reasons, [])

    def test_cli_check_json_and_timeout_skip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            _write_proc(root, cpu="some avg10=80.00 avg60=50.00 avg300=20.00 total=999\n")
            with patch("sys.stdout") as fake_out:
                chunks: list[str] = []
                fake_out.write.side_effect = chunks.append
                code = psi_gate.main(["--check", "--json", "--proc-root", str(root)])
            self.assertEqual(code, 1)
            payload = json.loads("".join(chunks))
            self.assertEqual(payload["status"], "busy")

            with patch.object(psi_gate, "_log_event") as log_mock:
                code_skip = psi_gate.main(
                    ["--proc-root", str(root), "--max-wait", "0", "--on-timeout", "skip", "--", "true"]
                )
            self.assertEqual(code_skip, 0)
            log_mock.assert_called_once()

            with patch.object(psi_gate, "_log_event"):
                code_fail = psi_gate.main(
                    ["--proc-root", str(root), "--max-wait", "0", "--on-timeout", "fail", "--", "true"]
                )
            self.assertEqual(code_fail, 75)


if __name__ == "__main__":
    unittest.main()
