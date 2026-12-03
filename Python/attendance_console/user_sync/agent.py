"""Office agent: runs Device Sync jobs queued from the Synergy "Device Config" page.

Synergy runs on the VPS and cannot reach the terminals on the office LAN. The
page only inserts a row in ``hik_device_sync_job``. This agent, on a PC in the
office, claims the row, runs it with the normal SyncService (same planner,
executor, safety rules, logs and lock file as the CLI and local UI), and writes
progress and snapshots back to the database.

The devices are contacted ONLY when a job is claimed. The idle loop is one
small database query every few seconds; it never talks to the devices.

Safety:
- A job queued while the agent was offline is cancelled, not run later by surprise
  (``queue_max_age`` seconds, default 2 minutes).
- A job that was running when the agent stopped is marked failed on restart.
- All database writes happen on the main thread; the sync thread only hands
  over copies, so a slow or broken database connection never slows or breaks a sync.
"""
import json
import logging
import threading
import time

log = logging.getLogger("user_sync.agent")

JOB_TABLE = "hik_device_sync_job"
SNAPSHOT_TABLE = "hik_device_snapshot"
AGENT_TABLE = "hik_device_sync_agent"
SNAPSHOTS_KEPT = 50
AGENT_VERSION = "2"          # 2 = also runs "attendance" jobs (user_sync.attendance_job)

FINAL_STATES = {"done", "failed"}


def _jsonable(obj):
    return json.loads(json.dumps(obj, default=str))


class AgentStore:
    """SQL for the three queue tables (created by the Synergy migration attendance.0006).

    Uses one persistent autocommit connection, reconnecting once on failure.
    """

    def __init__(self, connect):
        self._connect = connect
        self._conn = None

    def _cursor(self):
        if self._conn is None or self._conn.closed:
            self._conn = self._connect()
            self._conn.autocommit = True
        return self._conn.cursor()

    def _run(self, fn):
        for attempt in (1, 2):
            try:
                with self._cursor() as cur:
                    return fn(cur)
            except Exception as exc:
                if attempt == 2 or not _is_connection_error(exc):
                    raise
                log.warning("Database connection lost (%s); reconnecting", exc)
                self.close()

    def close(self):
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    # ------------------------------------------------------------------
    def tables_ready(self):
        def q(cur):
            cur.execute("SELECT to_regclass(%s), to_regclass(%s), to_regclass(%s)",
                        (f"public.{JOB_TABLE}", f"public.{SNAPSHOT_TABLE}", f"public.{AGENT_TABLE}"))
            return all(cur.fetchone())
        return self._run(q)

    def heartbeat(self, name, hostname, devices, started_at):
        def q(cur):
            cur.execute(f"""
                INSERT INTO {AGENT_TABLE} (name, hostname, started_at, last_seen, version, devices)
                VALUES (%s, %s, %s, now(), %s, %s::jsonb)
                ON CONFLICT (name) DO UPDATE SET hostname = EXCLUDED.hostname, started_at = EXCLUDED.started_at,
                    last_seen = now(), version = EXCLUDED.version, devices = EXCLUDED.devices""",
                        (name, hostname, started_at, AGENT_VERSION, json.dumps(devices)))
        self._run(q)

    def fail_orphans(self, name):
        def q(cur):
            cur.execute(f"""
                UPDATE {JOB_TABLE} SET status = 'failed', finished_at = now(), updated_at = now(),
                    error = 'The office agent stopped while this job was running. Refresh to see the current state.'
                WHERE status = 'running' AND agent_name = %s""", (name,))
            return cur.rowcount
        return self._run(q)

    def cancel_expired(self, max_age_seconds):
        def q(cur):
            cur.execute(f"""
                UPDATE {JOB_TABLE} SET status = 'cancelled', finished_at = now(), updated_at = now(),
                    error = 'Not started: the office agent was not running when this was requested. Please try again.'
                WHERE status = 'queued' AND requested_at < now() - make_interval(secs => %s)""",
                        (max_age_seconds,))
            return cur.rowcount
        return self._run(q)

    def claim(self, name):
        def q(cur):
            cur.execute(f"""
                UPDATE {JOB_TABLE} SET status = 'running', started_at = now(), updated_at = now(), agent_name = %s
                WHERE id = (SELECT id FROM {JOB_TABLE} WHERE status = 'queued'
                            ORDER BY requested_at, id LIMIT 1 FOR UPDATE SKIP LOCKED)
                RETURNING id, job_type, params, requested_by_name""", (name,))
            row = cur.fetchone()
            if not row:
                return None
            params = row[2] if isinstance(row[2], dict) else json.loads(row[2] or "{}")
            return {"id": row[0], "type": row[1], "params": params, "requested_by": row[3] or ""}
        return self._run(q)

    def update_job(self, job_id, job):
        state = job.get("state")
        status = state if state in ("running", "done", "failed") else "running"
        final = status in FINAL_STATES

        def q(cur):
            cur.execute(f"""
                UPDATE {JOB_TABLE} SET status = %s, progress = %s::jsonb, error = %s, updated_at = now(),
                    finished_at = CASE WHEN %s THEN coalesce(finished_at, now()) ELSE finished_at END
                WHERE id = %s""",
                        (status, json.dumps(job, default=str), job.get("error") or "", final, job_id))
        self._run(q)

    def has_snapshot(self):
        def q(cur):
            cur.execute(f"SELECT EXISTS (SELECT 1 FROM {SNAPSHOT_TABLE})")
            return cur.fetchone()[0]
        return self._run(q)

    def insert_snapshot(self, name, taken_at, file_name, data):
        def q(cur):
            cur.execute(f"""INSERT INTO {SNAPSHOT_TABLE} (taken_at, created_at, agent_name, file_name, data)
                            VALUES (%s, now(), %s, %s, %s::jsonb)""",
                        (taken_at, name, file_name, json.dumps(data, default=str)))
            cur.execute(f"""DELETE FROM {SNAPSHOT_TABLE} WHERE id NOT IN
                            (SELECT id FROM {SNAPSHOT_TABLE} ORDER BY taken_at DESC, id DESC LIMIT %s)""",
                        (SNAPSHOTS_KEPT,))
        self._run(q)


def _is_connection_error(exc):
    try:
        import psycopg2
        return isinstance(exc, (psycopg2.OperationalError, psycopg2.InterfaceError))
    except ImportError:                                  # pragma: no cover
        return False


def snapshot_payload(snapshots):
    """Same structure as the sync_snapshots/*.json files (version + devices)."""
    from user_sync.snapshot import SNAPSHOT_VERSION
    return {"version": SNAPSHOT_VERSION, "devices": [s.to_dict() for s in snapshots]}


class Agent:
    def __init__(self, store, service, *, name, hostname, devices, poll_seconds=3, heartbeat_seconds=15,
                 queue_max_age=120, clock=time.monotonic, attendance_factory=None):
        self.store = store
        self.service = service
        self.name = name
        self.hostname = hostname
        self.devices = devices
        self.poll_seconds = poll_seconds
        self.heartbeat_seconds = heartbeat_seconds
        self.queue_max_age = queue_max_age
        self.clock = clock
        self.started_at = None
        self.current = None                  # id of the database job being run
        self._status = None                  # callable returning the running job's dict
        self.attendance_factory = attendance_factory
        self._mx = threading.Lock()
        self._pending_job = None             # (db id, job copy) waiting to be written
        self._pending_snapshots = []
        self._last_heartbeat = None
        service.on_job_update = self._on_job_update
        service.on_snapshot = self._on_snapshot

    # --- called from the sync thread: only hand over copies -------------
    def _on_job_update(self, job):
        if self.current is None:
            return
        copy = _jsonable(job)
        with self._mx:
            self._pending_job = (self.current, copy)

    def _on_snapshot(self, snapshots, path):
        payload = snapshot_payload(snapshots)
        with self._mx:
            self._pending_snapshots.append((snapshots[0].taken_at, path.name if path else "", payload))

    # --- main thread ------------------------------------------------------
    def start(self):
        from datetime import datetime, timezone
        self.started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        orphans = self.store.fail_orphans(self.name)
        if orphans:
            log.warning("Marked %s job(s) left running by a previous agent run as failed", orphans)
        self._heartbeat()
        if not self.store.has_snapshot() and self.service.snapshots:
            s = self.service.snapshots
            self.store.insert_snapshot(self.name, s[0].taken_at,
                                       self.service.snapshot_path.name if self.service.snapshot_path else "",
                                       snapshot_payload(s))
            log.info("Published the latest local snapshot so the Synergy page has data")

    def _heartbeat(self):
        self.store.heartbeat(self.name, self.hostname, self.devices, self.started_at)
        self._last_heartbeat = self.clock()

    def flush(self):
        """Write pending snapshots, then the job (so the page sees new data before 'done')."""
        with self._mx:
            snaps, self._pending_snapshots = self._pending_snapshots, []
            pending, self._pending_job = self._pending_job, None
        try:
            while snaps:
                taken_at, file_name, payload = snaps[0]
                self.store.insert_snapshot(self.name, taken_at, file_name, payload)
                snaps.pop(0)
            if pending:
                self.store.update_job(*pending)
                pending = None
        except Exception:
            with self._mx:                                   # keep for the next tick
                self._pending_snapshots = snaps + self._pending_snapshots
                if pending and self._pending_job is None:
                    self._pending_job = pending
            raise

    def tick(self):
        """One loop iteration. Returns the number of seconds to sleep."""
        if self._last_heartbeat is None or self.clock() - self._last_heartbeat >= self.heartbeat_seconds:
            self._heartbeat()
        if self.current is not None:
            job = self._status() if self._status else None
            finished = not job or job["state"] != "running"
            self.flush()
            if finished:
                log.info("Job %s finished: %s", self.current, job and job["state"])
                self.current = None
                self._status = None
            else:
                return 1
        self.store.cancel_expired(self.queue_max_age)
        claimed = self.store.claim(self.name)
        if claimed:
            self._run(claimed)
            return 1
        return self.poll_seconds

    def _run(self, claimed):
        self.current = claimed["id"]
        params = claimed["params"] or {}
        who = claimed["requested_by"] or "unknown"
        log.info("Job %s: %s requested by %s %s", claimed["id"], claimed["type"], who, params)
        try:
            if claimed["type"] == "attendance":
                factory = self.attendance_factory
                if factory is None:
                    from user_sync.attendance_job import AttendanceJob as factory
                job = factory(params, on_update=self._on_job_update)
                self._status = job.status
                job.start()
                return
            self._status = self.service.job_status
            if claimed["type"] == "refresh":
                self.service.start_refresh()
            elif claimed["type"] == "sync":
                ids = params.get("ids")
                if not isinstance(ids, list):
                    raise ValueError("'ids' must be a list")
                self.service.start_sync(ids, params.get("source") or None, bool(params.get("include_admins")),
                                        via=f"synergy:{who}"[:100])
            else:
                raise ValueError(f"Unknown job type '{claimed['type']}'")
        except Exception as exc:
            log.warning("Job %s rejected: %s", claimed["id"], exc)
            with self._mx:
                self._pending_job = None
            self.store.update_job(claimed["id"], {
                "id": str(claimed["id"]), "type": claimed["type"], "title": "Rejected by the office agent",
                "state": "failed", "error": str(exc), "steps": [{"text": str(exc), "level": "error"}],
                "ops": [], "summary": None, "api_requests": 0})
            self.current = None
            self._status = None
