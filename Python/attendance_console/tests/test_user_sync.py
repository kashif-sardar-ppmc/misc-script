"""Unit tests for device user synchronisation. No network, no database.

Run from the project folder:
    .venv\\Scripts\\python.exe -m unittest discover -s tests -t . -v
"""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import requests                                                    # noqa: E402

from hikvision_client import HikvisionClient, HikvisionError        # noqa: E402
from user_sync.executor import SyncExecutor, build_user_payload, verified_state   # noqa: E402
from user_sync.lock import AlreadyRunning, single_instance          # noqa: E402
from user_sync.planner import build_plan                           # noqa: E402
from user_sync.report import markdown_report                       # noqa: E402
from user_sync.snapshot import DeviceSnapshot, load_snapshots, save_snapshots, take_snapshot   # noqa: E402
from user_sync.tracking import SyncTracker                         # noqa: E402

VALID = {"enable": True, "beginTime": "2025-01-01T00:00:00", "endTime": "2035-01-01T23:59:59", "timeType": "local"}


def user(eid, name, face=1, fp=1, **extra):
    u = {"employeeNo": eid, "name": name, "userType": "normal", "gender": "male", "Valid": dict(VALID),
         "doorRight": "1", "RightPlan": [{"doorNo": 1, "planTemplateNo": "1"}], "localUIRight": False,
         "numOfFace": face, "numOfFP": fp, "numOfCard": 0, "password": "", "belongGroup": "",
         "closeDelayEnabled": False, "maxOpenDoorTime": 0, "openDoorTime": 0,
         "faceURL": f"https://x/{eid}.jpg"}
    u.update(extra)
    return u


class FakeDevice:
    """In-memory stand-in for HikvisionClient."""

    def __init__(self, label, host, users=(), fingerprints=None, fail=None):
        self.label, self.host = label, host
        self.users = {u["employeeNo"]: dict(u) for u in users}
        self.faces = {u["employeeNo"]: "MODEL" for u in users if u.get("numOfFace")}
        self.fps = fingerprints or {}
        self.fail = fail or {}
        self.writes = []
        self.request_count = 0

    def _maybe_fail(self, method, eid):
        if eid in self.fail.get(method, ()):
            raise HikvisionError(f"{self.label}: simulated {method} failure for {eid}")

    # reads
    def get_device_info(self):
        return {"model": "DS-K1T671TMFW", "firmwareVersion": "V3.7.20", "firmwareReleasedDate": "build 241022"}

    def get_device_time(self):
        return time.strftime("%Y-%m-%dT%H:%M:%S+05:00")

    def search_users(self, employee_nos=None):
        ids = self.users if employee_nos is None else employee_nos
        return [dict(self.users[i]) for i in ids if i in self.users]

    def search_faces(self, fpid=None, **_):
        items = [{"FPID": k, "faceURL": f"https://{self.host}/LOCALS/pic/{k}.jpg", "modelData": v}
                 for k, v in self.faces.items()]
        return [f for f in items if fpid is None or f["FPID"] == str(fpid)]

    def download_face_image(self, url):
        return b"\xff\xd8\xff fake jpeg"

    def get_fingerprints(self, eid, expected=None):
        return [dict(fp) for fp in self.fps.get(eid, [])]

    # writes
    def create_user(self, payload):
        eid = payload["employeeNo"]
        self._maybe_fail("create_user", eid)
        if eid in self.users:
            raise HikvisionError("employeeNoAlreadyExist")
        self.users[eid] = {**payload, "numOfFace": 0, "numOfFP": 0, "numOfCard": 0}
        self.writes.append(("create_user", eid, payload))

    def add_face(self, eid, image):
        self._maybe_fail("add_face", eid)
        if eid in self.faces:
            raise HikvisionError("face already exists")
        self.faces[eid] = "MODEL"
        self.users[eid]["numOfFace"] = 1
        self.users[eid]["faceURL"] = f"https://{self.host}/LOCALS/pic/{eid}.jpg"
        self.writes.append(("add_face", eid, len(image)))

    def set_fingerprint(self, eid, fp):
        self._maybe_fail("set_fingerprint", eid)
        self.users[eid]["numOfFP"] = int(self.users[eid].get("numOfFP") or 0) + 1
        self.writes.append(("set_fingerprint", eid, fp["fingerPrintID"]))


def fp(eid, n):
    return [{"fingerPrintID": i, "cardReaderNo": 1, "fingerType": "normalFP", "fingerData": f"SECRET-TEMPLATE-{eid}-{i}"}
            for i in range(1, n + 1)]


# ======================================================================
class PlannerTests(unittest.TestCase):
    def setUp(self):
        self.first = FakeDevice("first_floor", "10.0.0.36", [
            user("1", "Admin", localUIRight=True),
            user("3", "Usman", face=0, fp=1),
            user("35", "Adnan", fp=1),
            user("40", "Haris", fp=2),
            user("62", "Amash", localUIRight=True),
            user("69", "Col Syed Saleem Ahmed"),
            user("64", "Farhan", localUIRight=True),
            user("202", "Saifullah", fp=0),
            user("203", "Irfan", fp=2),
        ])
        self.third = FakeDevice("third_floor", "10.0.0.35", [
            user("1", "Admin", localUIRight=True),
            user("3", "Usman  ", face=1, fp=1),
            user("35", "ADNAN", fp=3),
            user("40", "Haris", fp=0),
            user("69", "Syed Mujtaba HaiderZaidi"),
            user("64", "Farhan", localUIRight=False),
            user("70", "Junaid"),
            user("71", "Visitor", userType="visitor"),
        ])
        self.a, self.b = take_snapshot(self.first), take_snapshot(self.third)
        self.plan = build_plan(self.a, self.b, known_employee_ids={"1", "3", "35", "40", "62", "64", "69", "70", "202"})

    def ops(self, eid):
        return [(o.op, o.source, o.destination, o.fingerprint_count) for o in self.plan.operations if o.employee_no == eid]

    def kinds(self, eid):
        return {i.kind for i in self.plan.issues if i.employee_no == eid}

    def test_scenario_a_only_on_first(self):
        self.assertEqual(self.ops("203"), [("create_user", "first_floor", "third_floor", 0),
                                           ("add_face", "first_floor", "third_floor", 0),
                                           ("add_fingerprints", "first_floor", "third_floor", 2)])

    def test_face_only_user_gets_no_fingerprint_op(self):
        self.assertEqual([o[0] for o in self.ops("202")], ["create_user", "add_face"])

    def test_scenario_b_only_on_third(self):
        self.assertEqual([(o[0], o[1]) for o in self.ops("70")],
                         [("create_user", "third_floor"), ("add_face", "third_floor"), ("add_fingerprints", "third_floor")])

    def test_scenario_c_matching_and_name_whitespace_case_insensitive(self):
        self.assertIn("1", self.plan.matching)
        self.assertNotIn("identity_conflict", self.kinds("35"))   # "Adnan" vs "ADNAN"

    def test_identity_conflict_blocks_everything(self):
        self.assertIn("identity_conflict", self.kinds("69"))
        self.assertEqual(self.ops("69"), [])
        self.assertEqual(self.plan.status[("69", "first_floor")], "conflict")

    def test_attribute_difference_reported_not_changed(self):
        self.assertIn("attribute_difference", self.kinds("64"))
        self.assertEqual(self.ops("64"), [])

    def test_scenario_d_missing_face_copied_to_device_without_face(self):
        self.assertEqual(self.ops("3"), [("add_face", "third_floor", "first_floor", 0)])

    def test_scenario_d_missing_fingerprints_copied(self):
        self.assertEqual(self.ops("40"), [("add_fingerprints", "first_floor", "third_floor", 2)])

    def test_fingerprint_count_difference_is_manual(self):
        self.assertEqual(self.ops("35"), [])
        self.assertIn("fingerprint_count_difference", self.kinds("35"))

    def test_admin_skipped_by_default(self):
        self.assertEqual(self.ops("62"), [])
        self.assertIn("admin_skipped", self.kinds("62"))
        plan = build_plan(self.a, self.b, include_admins=True)
        self.assertIn("create_user", [o.op for o in plan.operations if o.employee_no == "62"])

    def test_visitor_skipped_by_default(self):
        self.assertEqual(self.ops("71"), [])
        self.assertIn("non_normal_user_skipped", self.kinds("71"))

    def test_not_in_employee_db_is_warning_only(self):
        self.assertIn("not_in_employee_db", self.kinds("203"))
        self.assertTrue(self.ops("203"))

    def test_selection_by_ids_and_direction(self):
        self.assertEqual({o.employee_no for o in self.plan.select(["202", "70"])}, {"202", "70"})
        self.assertTrue(all(o.source == "first_floor" for o in self.plan.select(source="first_floor")))

    def test_duplicate_ids_block(self):
        self.a.duplicates = ["203"]
        plan = build_plan(self.a, self.b)
        self.assertEqual([o for o in plan.operations if o.employee_no == "203"], [])
        self.assertIn("duplicate_id", {i.kind for i in plan.issues if i.employee_no == "203"})

    def test_report_renders(self):
        text = markdown_report(self.plan, [self.a, self.b])
        self.assertIn("Missing from third_floor", text)
        self.assertIn("Identity conflicts", text)


# ======================================================================
class ExecutorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.first = FakeDevice("first_floor", "10.0.0.36",
                                [user("202", "Saifullah", fp=0), user("203", "Irfan", fp=2), user("204", "Habib", fp=1),
                                 user("40", "Haris", fp=2)],
                                fingerprints={"203": fp("203", 2), "204": fp("204", 1), "40": fp("40", 2)})
        self.third = FakeDevice("third_floor", "10.0.0.35", [user("40", "Haris", fp=0), user("70", "Junaid", fp=1)],
                                fingerprints={"70": fp("70", 1)})

    def tearDown(self):
        self.tmp.cleanup()

    def run_sync(self, ids=None):
        clients = {"first_floor": self.first, "third_floor": self.third}
        snaps = [take_snapshot(self.first), take_snapshot(self.third)]
        plan = build_plan(*snaps)
        self.jsonl = Path(self.tmp.name) / "ops.jsonl"
        tracker = SyncTracker("test-run", self.jsonl)
        return plan, SyncExecutor(clients, snaps, tracker).execute(plan.select(ids))

    def test_full_transfer_both_directions_verified(self):
        _, results = self.run_sync()
        self.assertTrue(results)
        self.assertTrue(all(r.status == "success" and r.verified for r in results), [vars(r) for r in results])
        self.assertEqual(self.third.users["203"]["numOfFP"], 2)
        self.assertEqual(self.third.users["203"]["numOfFace"], 1)
        self.assertEqual(self.first.users["70"]["numOfFP"], 1)
        self.assertEqual(self.third.users["40"]["numOfFP"], 2)

    def test_idempotent_second_run_has_nothing_to_do(self):
        self.run_sync()
        plan, results = self.run_sync()
        self.assertEqual(plan.operations, [])
        self.assertEqual(results, [])

    def test_only_selected_ids_touched(self):
        self.run_sync(["202"])
        self.assertIn("202", self.third.users)
        self.assertNotIn("203", self.third.users)
        self.assertNotIn("70", self.first.users)

    def test_create_failure_skips_biometrics_and_continues(self):
        self.third.fail = {"create_user": {"203"}}
        _, results = self.run_sync()
        r203 = {r.operation.op: r.status for r in results if r.operation.employee_no == "203"}
        self.assertEqual(r203, {"create_user": "failed", "add_face": "skipped", "add_fingerprints": "skipped"})
        self.assertIn("204", self.third.users)                      # others still processed
        self.assertEqual(self.third.users["204"]["numOfFP"], 1)

    def test_face_failure_does_not_block_fingerprints(self):
        self.third.fail = {"add_face": {"204"}}
        _, results = self.run_sync(["204"])
        status = {r.operation.op: r.status for r in results}
        self.assertEqual(status, {"create_user": "success", "add_face": "failed", "add_fingerprints": "success"})

    def test_fingerprints_not_overwritten_if_destination_gained_some(self):
        clients = {"first_floor": self.first, "third_floor": self.third}
        snaps = [take_snapshot(self.first), take_snapshot(self.third)]
        plan = build_plan(*snaps)
        self.third.users["40"]["numOfFP"] = 1                       # enrolled on device after snapshot
        tracker = SyncTracker("t", Path(self.tmp.name) / "ops.jsonl")
        results = SyncExecutor(clients, snaps, tracker).execute(plan.select(["40"]))
        self.assertEqual(results[0].status, "failed")
        self.assertIn("not overwriting", results[0].error)
        self.assertFalse(any(w[0] == "set_fingerprint" for w in self.third.writes))

    def test_existing_user_is_never_recreated(self):
        _, results = self.run_sync()
        self.assertFalse(any(w[0] == "create_user" and w[1] == "40" for w in self.third.writes))

    def test_biometric_templates_never_logged(self):
        self.run_sync()
        text = self.jsonl.read_text(encoding="utf-8")
        self.assertNotIn("SECRET-TEMPLATE", text)
        self.assertNotIn("fake jpeg", text)

    def test_user_payload(self):
        payload = build_user_payload(user("5", "X", password="", belongGroup=""))
        for key in ("numOfFace", "numOfFP", "numOfCard", "faceURL", "password", "belongGroup"):
            self.assertNotIn(key, payload)
        self.assertEqual(payload["employeeNo"], "5")
        self.assertEqual(payload["Valid"], VALID)

    def test_verified_state(self):
        _, results = self.run_sync(["203"])
        self.assertEqual(verified_state(results)[("203", "third_floor")], {"face": True, "fingerprints": 2})


# ======================================================================
class FakeResponse:
    def __init__(self, status=200, body=None, text=None, content=b"", headers=None):
        self.status_code = status
        self._body = body
        self.text = text if text is not None else (json.dumps(body) if body is not None else "")
        self.content = content
        self.headers = headers or {"Content-Type": "application/json"}

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


class ClientTests(unittest.TestCase):
    def client(self, *responses):
        session = mock.Mock()
        session.request.side_effect = list(responses)
        return HikvisionClient("dev", "10.0.0.36", "u", "p", retry_backoff=0, session=session), session

    def test_read_retried_on_network_error(self):
        c, s = self.client(requests.ConnectionError("down"),
                           FakeResponse(body={"UserInfoSearch": {"responseStatusStrg": "OK", "UserInfo": []}}))
        self.assertEqual(c.search_users(), [])
        self.assertEqual(s.request.call_count, 2)
        self.assertEqual(c.request_count, 2)

    def test_write_never_retried(self):
        c, s = self.client(requests.Timeout("slow"), FakeResponse(body={"statusCode": 1}))
        with self.assertRaises(HikvisionError) as ctx:
            c.create_user({"employeeNo": "1"})
        self.assertEqual(s.request.call_count, 1)
        self.assertIn("write result unknown", str(ctx.exception))

    def test_device_error_parsed(self):
        c, _ = self.client(FakeResponse(400, body={"statusCode": 6, "subStatusCode": "employeeNoAlreadyExist",
                                                   "errorMsg": "employeeNo already exist"}))
        with self.assertRaises(HikvisionError) as ctx:
            c.create_user({"employeeNo": "1"})
        self.assertEqual(ctx.exception.sub_status, "employeeNoAlreadyExist")

    def test_auth_failure(self):
        c, _ = self.client(FakeResponse(401, text="<statusValue>401</statusValue>"))
        with self.assertRaises(HikvisionError) as ctx:
            c.get_device_time()
        self.assertEqual(ctx.exception.status_code, 401)

    def test_user_paging(self):
        page1 = {"UserInfoSearch": {"responseStatusStrg": "MORE", "UserInfo": [{"employeeNo": str(i)} for i in range(30)]}}
        page2 = {"UserInfoSearch": {"responseStatusStrg": "OK", "UserInfo": [{"employeeNo": "30"}]}}
        c, s = self.client(FakeResponse(body=page1), FakeResponse(body=page2))
        self.assertEqual(len(c.search_users()), 31)
        second = s.request.call_args_list[1].kwargs["json"]["UserInfoSearchCond"]
        self.assertEqual(second["searchResultPosition"], 30)

    def test_face_image_from_other_host_refused(self):
        c, s = self.client()
        with self.assertRaises(HikvisionError):
            c.download_face_image("https://evil.example/LOCALS/pic/1.jpg")
        s.request.assert_not_called()

    def test_face_image_rewritten_to_configured_scheme(self):
        c, s = self.client(FakeResponse(content=b"\xff\xd8\xffabc", headers={"Content-Type": "image/jpeg"}))
        self.assertTrue(c.download_face_image("http://10.0.0.36/LOCALS/pic/enrlFace/0/1.jpg@WEB0001").startswith(b"\xff\xd8"))
        self.assertEqual(s.request.call_args.args[1], "https://10.0.0.36/LOCALS/pic/enrlFace/0/1.jpg@WEB0001")

    def test_fingerprint_rejection_reported(self):
        body = {"FingerPrintStatus": {"StatusList": [{"id": 1, "cardReaderRecvStatus": 4, "errorMsg": ""}]}}
        c, _ = self.client(FakeResponse(body=body))
        with self.assertRaises(HikvisionError) as ctx:
            c.set_fingerprint("5", {"fingerPrintID": 1, "fingerData": "x"})
        self.assertIn("already exists", str(ctx.exception))

    def test_fingerprint_success(self):
        body = {"FingerPrintStatus": {"StatusList": [{"id": 1, "cardReaderRecvStatus": 1}]}}
        c, s = self.client(FakeResponse(body=body))
        c.set_fingerprint("5", {"fingerPrintID": 2, "cardReaderNo": 1, "fingerData": "x"})
        method, url = s.request.call_args.args
        self.assertEqual((method, url.endswith("/ISAPI/AccessControl/FingerPrint/SetUp?format=json")), ("POST", True))

    def test_fingerprint_status_from_progress_endpoint(self):
        c, s = self.client(FakeResponse(body={"statusCode": 1, "statusString": "OK"}),
                           FakeResponse(body={"FingerPrintStatus": {"StatusList": [{"id": 1, "cardReaderRecvStatus": 1}],
                                                                    "totalStatus": 1}}))
        c.set_fingerprint("5", {"fingerPrintID": 1, "fingerData": "x"})
        self.assertEqual(s.request.call_args_list[1].args[0], "GET")
        self.assertTrue(s.request.call_args_list[1].args[1].endswith("/FingerPrintProgress?format=json"))

    def test_fingerprint_rejected_via_progress_endpoint(self):
        c, _ = self.client(FakeResponse(body={"statusCode": 1}),
                           FakeResponse(body={"FingerPrintStatus": {"StatusList": [{"id": 1, "cardReaderRecvStatus": 2}],
                                                                    "totalStatus": 1}}))
        with self.assertRaises(HikvisionError) as ctx:
            c.set_fingerprint("5", {"fingerPrintID": 1, "fingerData": "x"})
        self.assertIn("poor fingerprint quality", str(ctx.exception))


# ======================================================================
class SnapshotAndLockTests(unittest.TestCase):
    def test_snapshot_roundtrip_and_duplicates(self):
        dev = FakeDevice("first_floor", "10.0.0.36", [user("1", "A"), user("2", "B")])
        dev.search_users = lambda employee_nos=None: [user("1", "A"), user("1", "A again"), user("2", "B")]
        snap = take_snapshot(dev)
        self.assertEqual(snap.duplicates, ["1"])
        with tempfile.TemporaryDirectory() as d:
            save_snapshots([snap], d)
            loaded, _ = load_snapshots("latest", d)
        self.assertEqual(loaded[0].users.keys(), snap.users.keys())
        self.assertTrue(loaded[0].has_face("2"))

    def test_lock_prevents_concurrent_runs(self):
        with tempfile.TemporaryDirectory() as d:
            lock = Path(d) / "x.lock"
            with single_instance(lock):
                with self.assertRaises(AlreadyRunning):
                    with single_instance(lock):
                        pass
            self.assertFalse(lock.exists())

    def test_stale_lock_replaced(self):
        with tempfile.TemporaryDirectory() as d:
            lock = Path(d) / "x.lock"
            lock.write_text("pid=1")
            old = time.time() - 3 * 3600
            os.utime(lock, (old, old))
            with single_instance(lock):
                self.assertTrue(lock.exists())


if __name__ == "__main__":
    unittest.main()
