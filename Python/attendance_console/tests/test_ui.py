"""Tests for the web UI backend (user_sync.service) and HTTP server. Fake devices, no DB."""
import http.client
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.test_user_sync import FakeDevice, fp, user          # noqa: E402
from user_sync.service import JobBusy, SyncService             # noqa: E402


def wait_for(service, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        job = service.job_status()
        if job and job["state"] != "running":
            return job
        time.sleep(0.05)
    raise AssertionError("job did not finish")


class ServiceTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.first = FakeDevice("first_floor", "10.0.0.36",
                                [user("1", "Admin", localUIRight=True), user("203", "Irfan", fp=2), user("62", "Amash", localUIRight=True)],
                                fingerprints={"203": fp("203", 2)})
        self.third = FakeDevice("third_floor", "10.0.0.35", [user("1", "Admin", localUIRight=True), user("70", "Junaid", fp=1)],
                                fingerprints={"70": fp("70", 1)})
        self.service = SyncService(
            make_clients=lambda: {"first_floor": self.first, "third_floor": self.third},
            cursor_factory=None, snapshot_dir=base / "snaps", report_dir=base / "reports",
            log_dir=base / "log", lock_file=base / "sync.lock")

    def tearDown(self):
        self.tmp.cleanup()


class ServiceTests(ServiceTestBase):
    def test_no_data_until_refresh(self):
        self.assertFalse(self.service.state()["has_data"])
        self.service.start_refresh()
        job = wait_for(self.service)
        self.assertEqual(job["state"], "done")
        state = self.service.state()
        self.assertTrue(state["has_data"])
        self.assertEqual(state["summary"]["only"], {"first_floor": 2, "third_floor": 1})
        self.assertEqual(state["summary"]["pending_employees"], 2)          # 62 is an admin -> skipped
        by_id = {e["id"]: e for e in state["employees"]}
        self.assertEqual(by_id["62"]["status"], "skipped")
        self.assertEqual(by_id["1"]["status"], "in_sync")
        self.assertEqual(by_id["203"]["status"], "needs_sync")

    def test_include_admins_changes_plan_without_device_requests(self):
        self.service.start_refresh()
        wait_for(self.service)
        before = self.first.request_count
        state = self.service.state(include_admins=True)
        self.assertEqual({e["id"]: e["status"] for e in state["employees"]}["62"], "needs_sync")
        self.assertEqual(self.first.request_count, before)

    def test_sync_selected_and_progress(self):
        self.service.start_refresh()
        wait_for(self.service)
        self.service.start_sync(["203"])
        job = wait_for(self.service)
        self.assertEqual(job["state"], "done", job["steps"])
        self.assertEqual(job["summary"], {"total": 3, "verified": 3, "failed": 0, "skipped": 0})
        self.assertTrue(all(o["verified"] for o in job["ops"]))
        self.assertIn("203", self.third.users)
        self.assertNotIn("70", self.first.users)                            # not selected -> untouched
        self.assertTrue((Path(self.tmp.name) / "reports" / job["report"]).exists())
        state = self.service.state()                                         # dashboard refreshed after sync
        self.assertEqual({e["id"]: e["status"] for e in state["employees"]}["203"], "in_sync")

    def test_sync_direction_filter(self):
        self.service.start_refresh()
        wait_for(self.service)
        self.service.start_sync(["203", "70"], source="third_floor")
        job = wait_for(self.service)
        self.assertIn("70", self.first.users)
        self.assertNotIn("203", self.third.users)
        self.assertEqual(job["summary"]["verified"], 3)

    def test_validation_and_busy(self):
        self.service.start_refresh()
        wait_for(self.service)
        with self.assertRaises(ValueError):
            self.service.start_sync([])
        with self.assertRaises(ValueError):
            self.service.start_sync(["203"], source="basement")
        self.service.job["state"] = "running"
        with self.assertRaises(JobBusy):
            self.service.start_sync(["203"])

    def test_device_error_reported_in_job(self):
        def broken():
            raise RuntimeError("device unreachable")
        self.service.make_clients = broken
        self.service.start_refresh()
        job = wait_for(self.service)
        self.assertEqual(job["state"], "failed")
        self.assertIn("device unreachable", job["error"])


class MultiProcessTests(ServiceTestBase):
    """Two SyncService instances sharing files = two web-server worker processes."""

    def make_peer(self, **extra):
        base = Path(self.tmp.name)
        return SyncService(
            make_clients=lambda: {"first_floor": self.first, "third_floor": self.third},
            cursor_factory=None, snapshot_dir=base / "snaps", report_dir=base / "reports",
            log_dir=base / "log", lock_file=base / "sync.lock", job_file=base / "job.json", **extra)

    def test_job_and_snapshot_visible_to_other_process(self):
        exits = []
        a = self.make_peer(on_thread_exit=lambda: exits.append(1))
        b = self.make_peer()
        a.start_refresh()
        wait_for(a)
        job_b = b.job_status()                                  # b never ran a job itself
        self.assertEqual(job_b["state"], "done")
        self.assertEqual(job_b["type"], "refresh")
        self.assertEqual(job_b["id"], a.job_status()["id"])
        self.assertNotIn("pid", job_b)
        self.assertTrue(b.state()["has_data"])                 # b picks up a's snapshot file
        self.assertEqual(exits, [1])

    def test_running_job_in_other_process_blocks(self):
        a = self.make_peer()
        b = self.make_peer()
        a._new_job("sync", "Synchronising 1 employee(s)")      # a is "busy" (job file says running)
        with self.assertRaises(JobBusy):
            b.start_refresh()
        self.assertEqual(b.state()["job"]["state"], "running")

    def test_stale_running_job_is_reported_as_failed(self):
        a = self.make_peer()
        a._new_job("sync", "x")
        data = json.loads((Path(self.tmp.name) / "job.json").read_text(encoding="utf-8"))
        data["updated_at"] -= 16 * 60
        (Path(self.tmp.name) / "job.json").write_text(json.dumps(data), encoding="utf-8")
        b = self.make_peer()
        self.assertEqual(b.job_status()["state"], "failed")
        b.start_refresh()                                      # not blocked by the dead job
        self.assertEqual(wait_for(b)["state"], "done")


class HttpTests(ServiceTestBase):
    def setUp(self):
        super().setUp()
        import device_sync_ui
        self.server = device_sync_ui.build_server(self.service, 0)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        super().tearDown()

    def request(self, method, path, body=None, host=None, token=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {"Host": host or f"127.0.0.1:{self.port}", "Content-Type": "application/json"}
        if token:
            headers["X-Sync-Token"] = token
        conn.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, data, resp

    def test_page_served_with_token_and_security_headers(self):
        status, data, resp = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(self.server.token.encode(), data)
        self.assertIn("default-src 'self'", resp.getheader("Content-Security-Policy"))
        self.assertEqual(resp.getheader("X-Frame-Options"), "DENY")

    def test_foreign_host_rejected(self):
        status, _, _ = self.request("GET", "/api/state", host="evil.example.com")
        self.assertEqual(status, 403)

    def test_actions_need_token(self):
        status, _, _ = self.request("POST", "/api/refresh", {})
        self.assertEqual(status, 403)
        status, _, _ = self.request("POST", "/api/refresh", {}, token="wrong")
        self.assertEqual(status, 403)
        status, data, _ = self.request("POST", "/api/refresh", {}, token=self.server.token)
        self.assertEqual(status, 202)
        wait_for(self.service)

    def test_full_flow_over_http(self):
        self.request("POST", "/api/refresh", {}, token=self.server.token)
        wait_for(self.service)
        status, data, _ = self.request("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["summary"]["pending_employees"], 2)
        status, _, _ = self.request("POST", "/api/sync", {"ids": "203"}, token=self.server.token)
        self.assertEqual(status, 400)
        status, _, _ = self.request("POST", "/api/sync", {"ids": ["203"]}, token=self.server.token)
        self.assertEqual(status, 202)
        wait_for(self.service)
        status, data, _ = self.request("GET", "/api/job")
        self.assertEqual(json.loads(data)["job"]["summary"]["verified"], 3)
        status, data, resp = self.request("GET", "/api/report")
        self.assertEqual(status, 200)
        self.assertIn(b"# Hikvision device synchronisation report", data)
        self.assertEqual(self.request("GET", "/nope")[0], 404)


if __name__ == "__main__":
    unittest.main()
