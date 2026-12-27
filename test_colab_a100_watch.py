"""Unit tests for standalone colab_a100_watch.py (isolated, zero real Colab calls)."""
from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import colab_a100_watch as watch


class ColabA100WatchTests(unittest.TestCase):
    def test_compute_wait_until_same_day_and_next_day(self):
        now_morning = datetime(2026, 12, 27, 6, 30, 0)
        self.assertEqual(
            watch.compute_wait_until("07:00", now=now_morning),
            datetime(2026, 12, 27, 7, 0, 0),
        )
        now_night = datetime(2026, 12, 26, 23, 42, 0)
        self.assertEqual(
            watch.compute_wait_until("07:00", now=now_night),
            datetime(2026, 12, 27, 7, 0, 0),
        )

    def test_abuse_signal_detection(self):
        self.assertTrue(watch.looks_like_abuse_signal('{"outcome":5, "reason":"DENYLISTED"}'))
        self.assertTrue(watch.looks_like_abuse_signal("HTTP 403 Forbidden: suspected abusive activity"))
        self.assertFalse(watch.looks_like_abuse_signal("Backend returned HTTP 503 while allocating A100"))

    def test_parse_usage(self):
        raw = (
            "Current balance: 981.69 compute units\n"
            "Usage rate: 9.59/hr\n"
            "Active assignments: 1\n"
        )
        info = watch.parse_usage(raw)
        self.assertAlmostEqual(info["balance"], 981.69)
        self.assertEqual(info["usage_rate"], "9.59/hr")
        self.assertEqual(info["active_assignments"], 1)

    def test_probe_forces_zero_retries_and_aborts_on_denylist(self):
        captured = {}

        def fake_run_colab(args, *, colab_bin, timeout=60, extra_env=None):
            captured["args"] = args
            captured["extra_env"] = extra_env
            return subprocess.CompletedProcess(args, 1, stdout="", stderr="outcome: 5 DENYLISTED")

        with mock.patch.object(watch, "run_colab", side_effect=fake_run_colab):
            st, detail = watch.probe_a100_once("a100-keepalive", high_mem=True, colab_bin="colab")

        self.assertEqual(st, "ABORT_RISK")
        self.assertEqual(captured["extra_env"]["COLAB_CLI_ASSIGN_RETRIES"], "0")
        self.assertIn("--high-mem", captured["args"])

    def test_keepalive_handles_busy_kernel_timeout_without_crashing(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            call_count = {"exec": 0}

            def fake_run_colab(args, *, colab_bin, timeout=60, extra_env=None):
                cmd = args[0]
                if cmd == "url":
                    return subprocess.CompletedProcess(args, 0, stdout="https://colab.example/a100\n", stderr="")
                if cmd == "usage":
                    return subprocess.CompletedProcess(
                        args,
                        0,
                        stdout="Current balance: 984.00 compute units\nUsage rate: 9.59/hr\nActive assignments: 1\n",
                        stderr="",
                    )
                if cmd == "exec":
                    call_count["exec"] += 1
                    # Simulate busy kernel causing outer subprocess timeout, then stop cleanly
                    (state_dir / "STOP").write_text("stop", encoding="utf-8")
                    raise subprocess.TimeoutExpired(cmd=["colab", "exec"], timeout=60)
                if cmd == "ls":
                    return subprocess.CompletedProcess(args, 0, stdout="sample_data\n", stderr="")
                if cmd == "sessions":
                    return subprocess.CompletedProcess(args, 0, stdout="[a100-keepalive] A100\n", stderr="")
                raise AssertionError(f"Unexpected command: {args}")

            with mock.patch.object(watch, "run_colab", side_effect=fake_run_colab), mock.patch.object(
                watch, "notify_desktop"
            ):
                rc = watch.keepalive_loop(
                    session_name="a100-keepalive",
                    heartbeat_sec=1,
                    max_hold_hours=0.0,
                    release_on_ceiling=False,
                    state_dir=state_dir,
                    colab_bin="colab",
                )

            self.assertEqual(rc, 0)
            self.assertEqual(call_count["exec"], 1)
            st = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(st["kernel_state"], "BUSY_ALIVE")
            self.assertEqual(st["status"], "DETACHED_ALIVE")


if __name__ == "__main__":
    unittest.main()
