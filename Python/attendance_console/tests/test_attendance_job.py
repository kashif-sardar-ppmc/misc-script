"""Tests for attendance jobs run by the office agent (user_sync.attendance_job). No devices, no DB."""
import sys
import time
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.test_agent import FakeStore, run_until_idle             # noqa: E402
from user_sync.agent import Agent                                   # noqa: E402
from user_sync.attendance_job import AttendanceJob, validate        # noqa: E402


class Recorder:
    """Stands in for attendance_sync_service; prints like the real functions."""

    def __init__(self, rows=12, fail=None, warn=False):
        self.calls = []
        self.rows, self.fail, self.warn = rows, fail, warn

    def make(self, name):
        def fn(*args, attendance_id=None):
            self.calls.append((name, args, attendance_id))
            print(f"[INFO] {name} started")
            if self.warn:
                print("[WARN] Skipping unreachable device http://192.168.18.35/x. Error: timeout")
            if self.fail:
                raise RuntimeError(self.fail)
            print(f"[INFO] Sync completed. Rows upserted: {self.rows}")
            return self.rows
        return fn

    def functions(self):
        return {"yesterday": self.make("yesterday"), "today": self.make("today"),
                "last_n": self.make("last_n"), "range": self.make("range")}


def wait(job, timeout=5):
    end = time.time() + timeout
    while job.status()["state"] == "running":
        if time.time() > end:
            raise AssertionError("attendance job did not finish")
        time.sleep(0.02)
    return job.status()


class ValidateTests(unittest.TestCase):
    TODAY = date(2026, 12, 3)

    def test_modes(self):
        self.assertEqual(validate({"mode": "yesterday"}, self.TODAY)[:2], ("yesterday", ()))
        self.assertEqual(validate({"mode": "today"}, self.TODAY)[:2], ("today", (0,)))
        self.assertEqual(validate({"mode": "last_n", "days": "7"}, self.TODAY)[:2], ("last_n", (7,)))
        self.assertEqual(validate({"mode": "range", "start": "2026-11-01", "end": "2026-11-30"}, self.TODAY)[1],
                         ("2026-11-01", "2026-11-30"))
        self.assertEqual(validate({"mode": "yesterday", "ids": [" 70 ", 203, ""]}, self.TODAY)[2], ["70", "203"])

    def test_rejects(self):
        bad = [
            {"mode": "full_import"},                                   # the destructive TRUNCATE path is never reachable
            {"mode": "last_n", "days": 0}, {"mode": "last_n", "days": 94}, {"mode": "last_n", "days": "x"},
            {"mode": "range", "start": "2026-12-05", "end": "2026-12-01"},
            {"mode": "range", "start": "2026-12-01", "end": "2026-12-04"},          # future
            {"mode": "range", "start": "2026-01-01", "end": "2026-12-01"},          # too long
            {"mode": "range", "start": "01/12/2026", "end": "2026-12-01"},
            {"mode": "yesterday", "ids": "70"}, {"mode": "yesterday", "ids": ["70; DROP"]},
        ]
        for params in bad:
            with self.assertRaises(ValueError, msg=params):
                validate(params, self.TODAY)


class AttendanceJobTests(unittest.TestCase):
    def test_success_captures_output_and_rows(self):
        rec = Recorder(rows=42)
        job = AttendanceJob({"mode": "last_n", "days": 7, "ids": ["70"]}, functions=rec.functions())
        job.start()
        st = wait(job)
        self.assertEqual(st["state"], "done")
        self.assertEqual(st["summary"]["rows"], 42)
        self.assertEqual(rec.calls, [("last_n", (7,), ["70"])])
        self.assertTrue(any("Rows upserted: 42" in s["text"] for s in st["steps"]))
        self.assertIn("Last 7 days", st["title"])

    def test_all_employees_passes_none(self):
        rec = Recorder()
        job = AttendanceJob({"mode": "yesterday"}, functions=rec.functions())
        job.start()
        wait(job)
        self.assertEqual(rec.calls, [("yesterday", (), None)])

    def test_device_warning_counted(self):
        job = AttendanceJob({"mode": "today"}, functions=Recorder(warn=True).functions())
        job.start()
        st = wait(job)
        self.assertEqual(st["state"], "done")
        self.assertEqual(st["summary"]["warnings"], 1)
        self.assertTrue(any(s["level"] == "warn" for s in st["steps"]))

    def test_failure(self):
        job = AttendanceJob({"mode": "today"}, functions=Recorder(fail="All configured attendance devices failed").functions())
        job.start()
        st = wait(job)
        self.assertEqual(st["state"], "failed")
        self.assertIn("All configured attendance devices failed", st["error"])


class AgentAttendanceTests(unittest.TestCase):
    def setUp(self):
        self.rec = Recorder(rows=5)
        self.store = FakeStore()

        def factory(params, on_update=None):
            return AttendanceJob(params, functions=self.rec.functions(), on_update=on_update)

        class NoService:                      # attendance jobs must not need the device-sync service
            snapshots = None
            snapshot_path = None
        self.agent = Agent(self.store, NoService(), name="pc", hostname="pc", devices={}, attendance_factory=factory)
        self.agent.start()

    def test_attendance_job_through_agent(self):
        job = self.store.add("attendance", {"mode": "range", "start": "2026-11-01", "end": "2026-11-02"})
        run_until_idle(self.agent)
        final = self.store.last(job["id"])
        self.assertEqual(final["state"], "done")
        self.assertEqual(final["summary"]["rows"], 5)
        self.assertEqual(self.rec.calls[0][1], ("2026-11-01", "2026-11-02"))

    def test_invalid_attendance_job_rejected(self):
        job = self.store.add("attendance", {"mode": "full_import"})
        self.agent.tick()
        self.assertEqual(self.store.last(job["id"])["state"], "failed")
        self.assertEqual(self.rec.calls, [])


if __name__ == "__main__":
    unittest.main()
