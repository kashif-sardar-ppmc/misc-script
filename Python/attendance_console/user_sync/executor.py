"""Applies approved operations to devices, then verifies the destination.

Safety rules enforced here:
  * add-only: users and faces are created with "add" endpoints that fail if the
    record already exists, so an existing profile/face is never replaced;
  * fingerprints are written only when the destination user has 0 fingerprints
    (re-checked on the device immediately before writing);
  * if creating a user fails, that user's biometrics are skipped;
  * one employee's failure never stops the others;
  * writes are never retried automatically - the next run re-plans from live data.
"""
import copy
import json
import logging
from dataclasses import dataclass

from user_sync.planner import OP_ORDER

log = logging.getLogger("user_sync.executor")

# Profile fields copied when creating a user on the other device.
USER_COPY_FIELDS = ("employeeNo", "name", "userType", "closeDelayEnabled", "Valid", "belongGroup", "password",
                    "doorRight", "RightPlan", "maxOpenDoorTime", "openDoorTime", "roomNumber", "floorNumber",
                    "localUIRight", "gender", "userVerifyMode", "PersonInfoExtends")

# Fields that must match after creation for the profile to count as verified.
VERIFY_FIELDS = ("name", "userType", "Valid", "doorRight", "RightPlan", "gender")


def build_user_payload(source_user):
    payload = {k: copy.deepcopy(source_user[k]) for k in USER_COPY_FIELDS if k in source_user}
    for key in ("password", "belongGroup", "PersonInfoExtends", "userVerifyMode"):
        if key in payload and payload[key] in ("", None, [], {}):
            payload.pop(key)
    payload["employeeNo"] = str(payload["employeeNo"])
    return payload


@dataclass
class OpResult:
    operation: object
    status: str                    # success | failed | skipped
    error: str | None = None
    detail: str | None = None
    verified: bool | None = None
    verify_detail: str | None = None
    log_ref: object = None
    transferred_fingerprints: int = 0


class SyncExecutor:
    def __init__(self, clients, snapshots, tracker, on_event=None):
        self.clients = clients                       # label -> HikvisionClient
        self.snapshots = {s.label: s for s in snapshots}
        self.tracker = tracker
        self.on_event = on_event                     # optional progress callback (used by the UI)

    def _emit(self, kind, op, **data):
        if self.on_event:
            try:
                self.on_event({"kind": kind, "employee_no": op.employee_no, "op": op.op, "source": op.source,
                               "destination": op.destination, "text": op.describe(), **data})
            except Exception:                         # progress display must never break a sync
                log.debug("progress callback failed", exc_info=True)

    # ------------------------------------------------------------------
    def execute(self, operations):
        results = []
        groups = {}
        for op in sorted(operations, key=lambda o: OP_ORDER[o.op]):
            groups.setdefault((op.employee_no, op.destination), []).append(op)

        for (employee_no, destination), ops in groups.items():
            created_here = False
            create_failed = False
            for op in ops:
                if create_failed:
                    reason = "skipped because creating the user profile failed"
                    self.tracker.op_skipped(op, reason)
                    results.append(OpResult(op, "skipped", error=reason))
                    self._emit("finished", op, status="skipped", message=reason)
                    log.warning("[%s -> %s] %s %s: %s", op.source, op.destination, op.employee_no, op.op, reason)
                    continue
                result = self._run_one(op, created_here)
                results.append(result)
                if op.op == "create_user":
                    created_here = result.status == "success"
                    create_failed = not created_here

        self._verify(results)
        return results

    def _run_one(self, op, created_here):
        log_ref = self.tracker.op_started(op)
        self._emit("started", op)
        result = OpResult(op, "failed", log_ref=log_ref)
        try:
            if op.op == "create_user":
                result.detail = self._create_user(op)
            elif op.op == "add_face":
                result.detail = self._add_face(op)
            elif op.op == "add_fingerprints":
                result.transferred_fingerprints, result.detail = self._add_fingerprints(op, created_here)
            else:
                raise ValueError(f"unknown operation {op.op}")
            result.status = "success"
            log.info("[%s -> %s] %s %s: OK %s", op.source, op.destination, op.employee_no, op.op, result.detail or "")
        except Exception as exc:
            result.error = str(exc)
            log.error("[%s -> %s] %s %s: FAILED %s", op.source, op.destination, op.employee_no, op.op, exc)
        self.tracker.op_finished(log_ref, result.status, result.error, result.detail)
        self._emit("finished", op, status=result.status, message=result.error or result.detail)
        return result

    # ------------------------------------------------------------------
    def _create_user(self, op):
        source_user = self.snapshots[op.source].user(op.employee_no)
        self.clients[op.destination].create_user(build_user_payload(source_user))
        return "profile created"

    def _add_face(self, op):
        face = self.snapshots[op.source].faces.get(op.employee_no)
        if not face or not face.get("faceURL"):
            raise RuntimeError(f"no face picture URL for {op.employee_no} on {op.source}")
        image = self.clients[op.source].download_face_image(face["faceURL"])
        self.clients[op.destination].add_face(op.employee_no, image)
        return f"face picture uploaded ({len(image)} bytes); device builds its own face model"

    def _add_fingerprints(self, op, created_here):
        dst = self.clients[op.destination]
        if not created_here:
            current = dst.search_users([op.employee_no])
            if not current:
                raise RuntimeError("user no longer exists on destination")
            existing = int(current[0].get("numOfFP") or 0)
            if existing:
                raise RuntimeError(f"destination now has {existing} fingerprint(s); not overwriting")
        fingerprints = self.clients[op.source].get_fingerprints(op.employee_no, expected=op.fingerprint_count)
        if not fingerprints:
            raise RuntimeError("source device returned no fingerprint templates")
        done, errors = 0, []
        for fp in fingerprints:
            try:
                dst.set_fingerprint(op.employee_no, fp)
                done += 1
            except Exception as exc:
                errors.append(str(exc))
        if errors:
            raise RuntimeError(f"{done}/{len(fingerprints)} fingerprint(s) transferred; " + " | ".join(errors))
        return done, f"{done} fingerprint template(s) transferred"

    # ------------------------------------------------------------------
    def _verify(self, results):
        """Re-read every touched user on the destination (batched) and every added face."""
        by_destination = {}
        for r in results:
            if r.status == "success":
                by_destination.setdefault(r.operation.destination, []).append(r)

        for destination, items in by_destination.items():
            client = self.clients[destination]
            ids = sorted({r.operation.employee_no for r in items})
            try:
                live = {str(u.get("employeeNo")): u for u in client.search_users(ids)}
            except Exception as exc:
                for r in items:
                    self._set_verified(r, False, f"verification read failed: {exc}")
                continue

            for r in items:
                op = r.operation
                user = live.get(op.employee_no)
                if not user:
                    self._set_verified(r, False, "user not found on destination")
                    continue
                if op.op == "create_user":
                    source_user = self.snapshots[op.source].user(op.employee_no)
                    mismatched = [f for f in VERIFY_FIELDS
                                  if f in source_user and _cmp(source_user.get(f)) != _cmp(user.get(f))]
                    self._set_verified(r, not mismatched,
                                       "profile matches source" if not mismatched else f"fields differ: {mismatched}")
                elif op.op == "add_face":
                    try:
                        faces = client.search_faces(fpid=op.employee_no)
                    except Exception as exc:
                        self._set_verified(r, False, f"face read failed: {exc}")
                        continue
                    model_ok = any(len(f.get("modelData") or "") > 0 for f in faces)
                    ok = int(user.get("numOfFace") or 0) >= 1 and model_ok
                    self._set_verified(r, ok, "face model present on destination" if ok else
                                       f"numOfFace={user.get('numOfFace')}, model present={model_ok}")
                elif op.op == "add_fingerprints":
                    have = int(user.get("numOfFP") or 0)
                    ok = have >= r.transferred_fingerprints > 0
                    self._set_verified(r, ok, f"destination reports {have} fingerprint(s)")

    def _set_verified(self, result, ok, detail):
        result.verified, result.verify_detail = ok, detail
        self.tracker.op_verified(result.log_ref, ok, detail)
        self._emit("verified", result.operation, verified=ok, message=detail)
        level = logging.INFO if ok else logging.ERROR
        op = result.operation
        log.log(level, "[verify %s] %s %s: %s", op.destination, op.employee_no, op.op, detail)


def _cmp(value):
    return json.dumps(value, sort_keys=True, default=str) if isinstance(value, (dict, list)) else value


def verified_state(results):
    """{(employee_no, destination): {"face": bool, "fingerprints": int}} for verified operations."""
    out = {}
    for r in results:
        if not r.verified:
            continue
        key = (r.operation.employee_no, r.operation.destination)
        state = out.setdefault(key, {"face": False, "fingerprints": 0})
        if r.operation.op == "add_face":
            state["face"] = True
        elif r.operation.op == "add_fingerprints":
            state["fingerprints"] = r.transferred_fingerprints
    return out
