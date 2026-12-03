"""Synchronisation logging: always a local JSONL file, plus PostgreSQL when enabled.

Fingerprint templates and face images are never passed to this module.
"""
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger("user_sync.tracking")

LOG_TABLE = "hik_device_sync_log"
STATE_TABLE = "hik_device_employee_state"


def _now():
    return datetime.now(timezone.utc)


def tables_exist(cursor_factory):
    with cursor_factory() as cur:
        cur.execute("SELECT to_regclass(%s), to_regclass(%s)", (f"public.{LOG_TABLE}", f"public.{STATE_TABLE}"))
        a, b = cur.fetchone()
    return bool(a and b)


def recent_history(cursor_factory, limit=100):
    with cursor_factory() as cur:
        cur.execute(f"""
            SELECT run_id, employee_id, source_device, destination_device, operation,
                   synchronization_status, biometric_type, error_message, created_at, completed_at
            FROM {LOG_TABLE} ORDER BY created_at DESC, id DESC LIMIT %s""", (limit,))
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]


def history_stats(cursor_factory, days=30):
    """Aggregates for the dashboard: totals, last run, per-day verified/failed counts."""
    with cursor_factory() as cur:
        cur.execute(f"""
            SELECT count(*) FILTER (WHERE synchronization_status = 'verified'),
                   count(*) FILTER (WHERE synchronization_status IN ('failed', 'verify_failed')),
                   count(*) FILTER (WHERE synchronization_status = 'skipped'),
                   count(DISTINCT run_id),
                   count(DISTINCT employee_id) FILTER (WHERE synchronization_status = 'verified'),
                   max(created_at)
            FROM {LOG_TABLE}""")
        verified, failed, skipped, runs, employees, last_run = cur.fetchone()
        cur.execute(f"""
            SELECT (created_at AT TIME ZONE 'Asia/Karachi')::date AS day,
                   count(*) FILTER (WHERE synchronization_status = 'verified'),
                   count(*) FILTER (WHERE synchronization_status IN ('failed', 'verify_failed'))
            FROM {LOG_TABLE}
            WHERE created_at >= now() - make_interval(days => %s)
            GROUP BY 1 ORDER BY 1""", (days,))
        daily = [{"day": d.isoformat(), "verified": v, "failed": f} for d, v, f in cur.fetchall()]
        cur.execute(f"""
            SELECT run_id, min(created_at), count(*),
                   count(*) FILTER (WHERE synchronization_status = 'verified'),
                   count(*) FILTER (WHERE synchronization_status IN ('failed', 'verify_failed')),
                   count(DISTINCT employee_id)
            FROM {LOG_TABLE} GROUP BY run_id ORDER BY min(created_at) DESC LIMIT 8""")
        recent_runs = [{"run_id": r, "started_at": s, "operations": n, "verified": v, "failed": f, "employees": e}
                       for r, s, n, v, f, e in cur.fetchall()]
    return {"verified": verified, "failed": failed, "skipped": skipped, "runs": runs,
            "employees_synced": employees, "last_run_at": last_run, "daily": daily, "recent_runs": recent_runs}


class SyncTracker:
    def __init__(self, run_id, jsonl_path, cursor_factory=None):
        self.run_id = run_id
        self.jsonl_path = Path(jsonl_path)
        self.jsonl_path.parent.mkdir(parents=True, exist_ok=True)
        self.cursor_factory = cursor_factory
        self._local_seq = 0

    # ---------------------------------------------------------------
    def _write_jsonl(self, event, **data):
        record = {"ts": _now().isoformat(timespec="seconds"), "run_id": self.run_id, "event": event, **data}
        with self.jsonl_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")

    def _db(self, sql, params, fetch=False):
        if not self.cursor_factory:
            return None
        try:
            with self.cursor_factory() as cur:
                cur.execute(sql, params)
                return cur.fetchone() if fetch else None
        except Exception as exc:   # DB trouble must never stop or corrupt device work
            log.warning("DB tracking disabled for the rest of this run: %s", exc)
            self.cursor_factory = None
            return None

    # ---------------------------------------------------------------
    def run_event(self, event, **data):
        self._write_jsonl(event, **data)

    def op_started(self, op):
        self._local_seq += 1
        log_id = f"L{self._local_seq}"
        self._write_jsonl("op_started", log_id=log_id, employee_id=op.employee_no, operation=op.op,
                          source=op.source, destination=op.destination, biometric_type=op.biometric_type,
                          fingerprint_count=op.fingerprint_count)
        row = self._db(f"""
            INSERT INTO {LOG_TABLE} (run_id, employee_id, source_device, destination_device, operation,
                                     synchronization_status, biometric_type, details)
            VALUES (%s, %s, %s, %s, %s, 'started', %s, %s) RETURNING id""",
                       (self.run_id, op.employee_no, op.source, op.destination, op.op, op.biometric_type,
                        json.dumps({"name": op.name, "fingerprint_count": op.fingerprint_count})), fetch=True)
        return (log_id, row[0] if row else None)

    def op_finished(self, log_ref, status, error=None, detail=None):
        log_id, db_id = log_ref
        self._write_jsonl("op_finished", log_id=log_id, status=status, error=error, detail=detail)
        if db_id is not None:
            self._db(f"""UPDATE {LOG_TABLE} SET synchronization_status=%s, error_message=%s,
                         details = COALESCE(details, '{{}}'::jsonb) || %s::jsonb, completed_at=now()
                         WHERE id=%s""", (status, error, json.dumps({"result": detail}), db_id))

    def op_verified(self, log_ref, verified, detail):
        log_id, db_id = log_ref
        status = "verified" if verified else "verify_failed"
        self._write_jsonl("op_verified", log_id=log_id, status=status, detail=detail)
        if db_id is not None:
            self._db(f"""UPDATE {LOG_TABLE} SET synchronization_status=%s,
                         error_message = CASE WHEN %s THEN error_message ELSE %s END,
                         details = COALESCE(details, '{{}}'::jsonb) || %s::jsonb
                         WHERE id=%s""", (status, verified, detail, json.dumps({"verify": detail}), db_id))

    def op_skipped(self, op, reason):
        self._write_jsonl("op_skipped", employee_id=op.employee_no, operation=op.op,
                          source=op.source, destination=op.destination, reason=reason)
        self._db(f"""
            INSERT INTO {LOG_TABLE} (run_id, employee_id, source_device, destination_device, operation,
                                     synchronization_status, biometric_type, error_message, completed_at)
            VALUES (%s, %s, %s, %s, %s, 'skipped', %s, %s, now())""",
                 (self.run_id, op.employee_no, op.source, op.destination, op.op, op.biometric_type, reason))

    def record_states(self, plan, snapshots, synced_ok=None):
        """Upsert per-employee, per-device state from the pre-sync snapshot.

        ``synced_ok``: {(employee_no, device_label): {"face": bool, "fingerprints": int}} for
        operations verified in this run; those rows get last_synced_at and the new state.
        """
        if not self.cursor_factory:
            return
        synced_ok = synced_ok or {}
        rows = []
        checked = _now()
        for snap in snapshots:
            for eid in sorted(plan.all_ids):
                user = snap.user(eid)
                face = snap.has_face(eid)
                fps = snap.fingerprint_count(eid)
                status = plan.status.get((eid, snap.label), "unknown")
                synced_at = None
                if (eid, snap.label) in synced_ok:
                    s = synced_ok[(eid, snap.label)]
                    user = user or {"name": plan.names.get(eid)}
                    face = face or s.get("face", False)
                    fps = max(fps, s.get("fingerprints", 0))
                    status, synced_at = "synced", checked
                rows.append((eid, snap.label, snap.host, bool(user), (user or {}).get("name"), face, fps,
                             checked, synced_at, status))
        try:
            with self.cursor_factory() as cur:
                cur.executemany(f"""
                    INSERT INTO {STATE_TABLE} (employee_id, device_label, device_ip, user_exists, employee_name,
                        face_enrolled, fingerprint_count, last_checked_at, last_synced_at, sync_status)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (employee_id, device_ip) DO UPDATE SET
                        device_label = EXCLUDED.device_label,
                        user_exists = EXCLUDED.user_exists,
                        employee_name = EXCLUDED.employee_name,
                        face_enrolled = EXCLUDED.face_enrolled,
                        fingerprint_count = EXCLUDED.fingerprint_count,
                        last_checked_at = EXCLUDED.last_checked_at,
                        last_synced_at = COALESCE(EXCLUDED.last_synced_at, {STATE_TABLE}.last_synced_at),
                        sync_status = EXCLUDED.sync_status""", rows)
        except Exception as exc:
            log.warning("Could not record device employee state: %s", exc)
