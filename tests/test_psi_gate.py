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
