"""Tests for the office agent (user_sync.agent). Fake devices, fake queue store, no DB."""
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.test_user_sync import FakeDevice, fp, user          # noqa: E402
from user_sync.agent import Agent                              # noqa: E402
from user_sync.service import SyncService                      # noqa: E402


class FakeStore:
    def __init__(self):
        self.queue = []                 # dicts: id, type, params, requested_by, status, age
        self.jobs = {}                  # id -> list of job copies written
        self.snapshots = []
        self.heartbeats = 0
        self.fail_next_update = False
        self.next_id = 1

    def add(self, kind, params=None, age=0):
        job = {"id": self.next_id, "type": kind, "params": params or {}, "requested_by": "admin@ppmc",
               "status": "queued", "age": age}
        self.next_id += 1
        self.queue.append(job)
        return job

    def heartbeat(self, *args):
        self.heartbeats += 1

    def fail_orphans(self, name):
        return 0

    def has_snapshot(self):
        return bool(self.snapshots)

    def insert_snapshot(self, name, taken_at, file_name, data):
        self.snapshots.append(data)

    def cancel_expired(self, max_age):
        for j in self.queue:
            if j["status"] == "queued" and j["age"] > max_age:
                j["status"] = "cancelled"

    def claim(self, name):
        for j in self.queue:
            if j["status"] == "queued":
                j["status"] = "running"
                return {k: j[k] for k in ("id", "type", "params", "requested_by")}
        return None

    def update_job(self, job_id, job):
        if self.fail_next_update:
            self.fail_next_update = False
            raise ConnectionError("db down")
        self.jobs.setdefault(job_id, []).append(job)
        for j in self.queue:
            if j["id"] == job_id:
                j["status"] = job["state"]

    def last(self, job_id):
        return self.jobs[job_id][-1]


def run_until_idle(agent, timeout=10):
    end = time.time() + timeout
    agent.tick()
    while agent.current is not None:
        if time.time() > end:
            raise AssertionError("agent job did not finish")
        time.sleep(0.05)
        agent.tick()


class AgentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.first = FakeDevice("first_floor", "10.0.0.36", [user("203", "Irfan", fp=2)],
                                fingerprints={"203": fp("203", 2)})
        self.third = FakeDevice("third_floor", "10.0.0.35", [user("70", "Junaid", fp=1)],
                                fingerprints={"70": fp("70", 1)})
        self.service = SyncService(
            make_clients=lambda: {"first_floor": self.first, "third_floor": self.third},
            cursor_factory=None, snapshot_dir=base / "snaps", report_dir=base / "reports",
            log_dir=base / "log", lock_file=base / "sync.lock")
        self.store = FakeStore()
        self.agent = Agent(self.store, self.service, name="office-pc", hostname="office-pc",
                           devices={"first_floor": "10.0.0.36", "third_floor": "10.0.0.35"})
        self.agent.start()

    def tearDown(self):
        self.tmp.cleanup()

    def test_idle_tick_never_contacts_devices(self):
        for _ in range(5):
            self.assertEqual(self.agent.tick(), 3)
        self.assertEqual(self.first.users.keys(), {"203"})
        self.assertEqual(self.store.snapshots, [])
        self.assertGreaterEqual(self.store.heartbeats, 1)

    def test_refresh_job_publishes_snapshot_then_done(self):
        job = self.store.add("refresh")
        run_until_idle(self.agent)
        self.assertEqual(self.store.last(job["id"])["state"], "done")
        self.assertEqual(len(self.store.snapshots), 1)
        labels = [d["label"] for d in self.store.snapshots[0]["devices"]]
        self.assertEqual(labels, ["first_floor", "third_floor"])
        self.assertIn("version", self.store.snapshots[0])

    def test_sync_job_copies_only_selected(self):
        job = self.store.add("sync", {"ids": ["203"], "source": None, "include_admins": False})
        run_until_idle(self.agent)
        final = self.store.last(job["id"])
        self.assertEqual(final["state"], "done", final["steps"])
        self.assertEqual(final["summary"]["verified"], 3)
        self.assertIn("203", self.third.users)
        self.assertNotIn("70", self.first.users)
        self.assertEqual(len(self.store.snapshots), 2)                 # safety check + after-sync snapshot

    def test_expired_queued_job_is_cancelled_not_run(self):
        job = self.store.add("sync", {"ids": ["203"]}, age=600)
        self.agent.tick()
        self.assertEqual(job["status"], "cancelled")
        self.assertNotIn("203", self.third.users)

    def test_bad_job_rejected(self):
        job = self.store.add("sync", {"ids": "203"})
        self.agent.tick()
        self.assertEqual(self.store.last(job["id"])["state"], "failed")
        self.assertIsNone(self.agent.current)
        job2 = self.store.add("format_device")
        self.agent.tick()
        self.assertEqual(self.store.last(job2["id"])["state"], "failed")

    def test_db_failure_during_job_is_retried(self):
        job = self.store.add("refresh")
        self.agent.tick()                           # claim + start
        self.store.fail_next_update = True
        with self.assertRaises(ConnectionError):
            self.agent.tick()                       # first progress write fails
        run_until_idle(self.agent)                  # main loop retries; final state still arrives
        self.assertEqual(self.store.last(job["id"])["state"], "done")

    def test_one_job_at_a_time(self):
        a = self.store.add("refresh")
        b = self.store.add("refresh")
        self.agent.tick()
        self.assertEqual(a["status"], "running")
        self.assertEqual(b["status"], "queued")
        run_until_idle(self.agent)
        run_until_idle(self.agent)
        self.assertEqual(self.store.last(b["id"])["state"], "done")


if __name__ == "__main__":
    unittest.main()
