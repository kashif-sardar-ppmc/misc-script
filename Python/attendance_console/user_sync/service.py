"""Backend for the web UIs (device_sync_ui.py and the Synergy "Device Config" page).

Holds the latest snapshot in memory and runs device jobs (refresh / sync) in a
background thread, one at a time. Viewing data never contacts the devices:
only "Refresh" and "Sync" do. Uses the same planner / executor / tracker as the
CLI, and the same lock file, so the UI and CLI can never write at the same time.

Multi-process web servers: when ``job_file`` is given, the current job is also
written to that JSON file so every server process can show its progress and
refuse a second job, and a snapshot saved by another process is picked up from
``snapshot_dir`` automatically.
"""
import json
import logging
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from user_sync.executor import SyncExecutor, verified_state
from user_sync.lock import single_instance
from user_sync.report import markdown_report
from user_sync.snapshot import load_snapshots, save_snapshots, take_snapshot
from user_sync.state import (BLOCKING_STATUS, ISSUE_HELP, build_state, display_name,  # noqa: F401 (re-exported)
                             friendly, plan_for)
from user_sync.tracking import SyncTracker, history_stats, recent_history, tables_exist

log = logging.getLogger("user_sync.service")


class JobBusy(RuntimeError):
    pass


# A "running" job whose file has not been updated for this long belongs to a
# server process that died (restart, app-pool recycle).
JOB_STALE_SECONDS = 15 * 60


def _now():
    return datetime.now(timezone.utc)


class SyncService:
    def __init__(self, *, make_clients, cursor_factory, snapshot_dir, report_dir, log_dir, lock_file,
                 job_file=None, on_thread_exit=None, on_job_update=None, on_snapshot=None):
        self.make_clients = make_clients
        self.cursor_factory = cursor_factory
        self.snapshot_dir = snapshot_dir
        self.report_dir = report_dir
        self.log_dir = log_dir
        self.lock_file = lock_file
        self.job_file = Path(job_file) if job_file else None
        self.on_thread_exit = on_thread_exit      # e.g. close Django DB connections of the worker thread
        self.on_job_update = on_job_update        # office agent: copy job progress to the database
        self.on_snapshot = on_snapshot            # office agent: copy each new snapshot to the database
        self._lock = threading.RLock()
        self.snapshots = None
        self.snapshot_path = None
        self.known_ids = None
        self.job = None
        self._load_latest_snapshot()
        self._load_known_ids()

    # ------------------------------------------------------------------
    # Data loading
    # ------------------------------------------------------------------
    def _load_latest_snapshot(self):
        try:
            self.snapshots, self.snapshot_path = load_snapshots("latest", self.snapshot_dir)
        except FileNotFoundError:
            self.snapshots, self.snapshot_path = None, None

    def _refresh_from_disk(self):
        """Pick up a snapshot saved by another process (or the CLI) since we last loaded one."""
        try:
            files = sorted(Path(self.snapshot_dir).glob("snapshot_*.json"))
        except OSError:
            return
        if not files:
            return
        with self._lock:
            current = self.snapshot_path
        if current is not None and files[-1].name <= current.name:
            return
        try:
            snaps, path = load_snapshots(files[-1], self.snapshot_dir)
        except (OSError, ValueError) as exc:
            log.warning("Could not load snapshot %s: %s", files[-1], exc)
            return
        with self._lock:
            self.snapshots, self.snapshot_path = snaps, path

    def _load_known_ids(self):
        if not self.cursor_factory:
            return
        try:
            with self.cursor_factory() as cur:
                cur.execute("SELECT attendance_id::text FROM employee WHERE attendance_id IS NOT NULL")
                self.known_ids = {r[0].strip() for r in cur.fetchall()}
        except Exception as exc:
            log.warning("Could not read employee IDs from database: %s", exc)

    def _tracking_ready(self):
        if not self.cursor_factory:
            return False
        try:
            return tables_exist(self.cursor_factory)
        except Exception as exc:
            log.warning("Database not reachable: %s", exc)
            return False

    def _plan(self, snapshots, include_admins):
        return plan_for(snapshots, include_admins, self.known_ids)

    # ------------------------------------------------------------------
    # Read-only views (no device requests)
    # ------------------------------------------------------------------
    def state(self, include_admins=False):
        self._refresh_from_disk()
        with self._lock:
            snapshots, path = self.snapshots, self.snapshot_path
            job = self._job_summary()
        return build_state(snapshots, include_admins=include_admins, known_ids=self.known_ids,
                           snapshot_name=path.name if path else None, job=job,
                           db=self.cursor_factory is not None)

    def history(self, limit=300):
        if not self._tracking_ready():
            return {"available": False, "note": "Sync history needs the database tracking tables.", "rows": []}
        try:
            return {"available": True, "rows": recent_history(self.cursor_factory, limit)}
        except Exception as exc:
            return {"available": False, "note": f"Could not read history: {exc}", "rows": []}

    def stats(self):
        if not self._tracking_ready():
            return {"available": False}
        try:
            return {"available": True, **history_stats(self.cursor_factory)}
        except Exception as exc:
            return {"available": False, "note": str(exc)}

    def report_markdown(self, include_admins=False):
        self._refresh_from_disk()
        with self._lock:
            snapshots, path = self.snapshots, self.snapshot_path
        if not snapshots:
            raise ValueError("No data yet - refresh from devices first.")
        plan = self._plan(snapshots, include_admins)
        hist = self.history(200)
        return markdown_report(plan, snapshots, history=hist["rows"] or None,
                               history_note=hist.get("note"), snapshot_path=path)

    # ------------------------------------------------------------------
    # Jobs
    # ------------------------------------------------------------------
    def _persist_job(self, job):
        """Publish the job to on_job_update and job_file (call with self._lock held). Never raises."""
        if job is not self.job:
            return
        if self.on_job_update:
            try:
                self.on_job_update(job)
            except Exception as exc:
                log.warning("on_job_update failed: %s", exc)
        if not self.job_file:
            return
        data = dict(job, updated_at=time.time(), pid=os.getpid())
        tmp = self.job_file.with_name(f"{self.job_file.name}.{os.getpid()}.tmp")
        try:
            self.job_file.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(data, default=str), encoding="utf-8")
            for attempt in range(5):
                try:
                    os.replace(tmp, self.job_file)
                    return
                except PermissionError:        # Windows: a reader has the file open right now
                    time.sleep(0.05 * (attempt + 1))
            log.warning("Could not update job file %s", self.job_file)
        except OSError as exc:
            log.warning("Could not write job file %s: %s", self.job_file, exc)

    def _job_from_file(self):
        if not self.job_file:
            return None
        try:
            data = json.loads(self.job_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if data.get("state") == "running" and time.time() - float(data.get("updated_at") or 0) > JOB_STALE_SECONDS:
            data["state"] = "failed"
            data["error"] = "The server stopped while this job was running. Refresh from devices to see the current state."
        return data

    def _current_job(self):
        """The job to show: ours while it runs here, otherwise the shared job file (if any)."""
        with self._lock:
            if self.job and self.job["state"] == "running":
                return self.job
        return self._job_from_file() or self.job

    def _job_summary(self):
        job = self._current_job()
        if not job:
            return None
        return {k: job.get(k) for k in ("id", "type", "state", "started_at", "finished_at", "title")}

    def job_status(self):
        with self._lock:
            job = self._current_job()
            if not job:
                return None
            job = dict(job)
            job["ops"] = [dict(o) for o in job.get("ops") or []]
            job["steps"] = list(job.get("steps") or [])
            job.pop("updated_at", None)
            job.pop("pid", None)
            return job

    def _new_job(self, kind, title):
        with self._lock:
            current = self._current_job()
            if current and current["state"] == "running":
                raise JobBusy("Another device job is already running. Please wait for it to finish.")
            self.job = {"id": uuid.uuid4().hex[:10], "type": kind, "title": title, "state": "running",
                        "started_at": _now().isoformat(timespec="seconds"), "finished_at": None,
                        "steps": [], "ops": [], "summary": None, "error": None, "report": None,
                        "run_id": None, "api_requests": 0}
            self._persist_job(self.job)
            return self.job

    def _step(self, job, text, level="info"):
        with self._lock:
            job["steps"].append({"at": _now().isoformat(timespec="seconds"), "text": text, "level": level})
            self._persist_job(job)
        getattr(log, "warning" if level == "warn" else "error" if level == "error" else "info")(text)

    def _finish(self, job, state, error=None, clients=None):
        with self._lock:
            if clients:
                job["api_requests"] = sum(c.request_count for c in clients.values())
            job["state"] = state
            job["error"] = error
            job["finished_at"] = _now().isoformat(timespec="seconds")
            self._persist_job(job)

    def _thread_done(self, job, clients):
        if clients:
            with self._lock:
                job["api_requests"] = sum(c.request_count for c in clients.values())
                self._persist_job(job)
        if self.on_thread_exit:
            try:
                self.on_thread_exit()
            except Exception:
                log.exception("on_thread_exit failed")

    def _take_snapshots(self, job, clients, purpose):
        snaps = []
        for client in clients.values():
            self._step(job, f"Reading {display_name(client.label)} ({client.host}) {purpose}...")
            snaps.append(take_snapshot(client))
        path = save_snapshots(snaps, self.snapshot_dir)
        if self.on_snapshot:
            try:
                self.on_snapshot(snaps, path)
            except Exception as exc:
                log.warning("on_snapshot failed: %s", exc)
                self._step(job, f"Could not publish the snapshot: {exc}", "warn")
        return snaps, path

    def start_refresh(self):
        job = self._new_job("refresh", "Refreshing from devices")
        threading.Thread(target=self._run_refresh, args=(job,), daemon=True, name="refresh").start()
        return self.job_status()

    def _run_refresh(self, job):
        clients = None
        try:
            clients = self.make_clients()
            snaps, path = self._take_snapshots(job, clients, "")
            self._load_known_ids()
            with self._lock:
                self.snapshots, self.snapshot_path = snaps, path
            self._step(job, "Done. Dashboard updated.")
            self._finish(job, "done", clients=clients)
        except Exception as exc:
            log.exception("Refresh failed")
            self._step(job, f"Refresh failed: {exc}", "error")
            self._finish(job, "failed", str(exc), clients=clients)
        finally:
            self._thread_done(job, clients)

    def start_sync(self, ids, source=None, include_admins=False, via="ui"):
        ids = [str(i).strip() for i in (ids or []) if str(i).strip()]
        if not ids:
            raise ValueError("Select at least one employee.")
        if len(ids) > 1000:
            raise ValueError("Too many IDs in one request.")
        self._refresh_from_disk()
        with self._lock:
            labels = [s.label for s in self.snapshots] if self.snapshots else []
        if source and source not in labels:
            raise ValueError(f"Unknown device '{source}'.")
        job = self._new_job("sync", f"Synchronising {len(ids)} employee(s)")
        threading.Thread(target=self._run_sync, args=(job, ids, source, include_admins, via),
                         daemon=True, name="sync").start()
        return self.job_status()

    def _run_sync(self, job, ids, source, include_admins, via="ui"):
        clients = None
        try:
            with single_instance(self.lock_file):
                clients = self.make_clients()
                snaps, snap_path = self._take_snapshots(job, clients, "(safety check before writing)")
                self._load_known_ids()
                plan = self._plan(snaps, include_admins)

                unknown = [i for i in ids if i not in plan.all_ids]
                if unknown:
                    self._step(job, f"Not found on either device: {', '.join(unknown)}", "warn")
                for eid in ids:
                    for issue in plan.blocking_issues(eid):
                        self._step(job, f"Skipped {eid}: {issue.detail}", "warn")

                ops = plan.select(ids, source)
                if not ops:
                    self._step(job, "Nothing to copy - the selected employees are already in sync.")
                    with self._lock:
                        self.snapshots, self.snapshot_path = snaps, snap_path
                        job["summary"] = {"total": 0, "verified": 0, "failed": 0, "skipped": 0}
                    self._finish(job, "done", clients=clients)
                    return

                with self._lock:
                    job["ops"] = [{"key": f"{o.employee_no}|{o.op}|{o.destination}", "employee_no": o.employee_no,
                                   "name": o.name, "op": o.op, "text": o.describe(), "source": o.source,
                                   "destination": o.destination, "status": "pending", "verified": None,
                                   "message": ""} for o in ops]
                    index = {o["key"]: o for o in job["ops"]}
                    self._persist_job(job)

                def on_event(event):
                    key = f"{event['employee_no']}|{event['op']}|{event['destination']}"
                    with self._lock:
                        row = index.get(key)
                        if not row:
                            return
                        if event["kind"] == "started":
                            row["status"] = "running"
                        elif event["kind"] == "finished":
                            row["status"] = event["status"]
                            row["message"] = event.get("message") or ""
                        elif event["kind"] == "verified":
                            row["verified"] = event["verified"]
                            row["message"] = event.get("message") or ""
                        self._persist_job(job)

                run_id = f"{datetime.now():%Y%m%d%H%M%S}-{uuid.uuid4().hex[:6]}"
                with self._lock:
                    job["run_id"] = run_id
                    self._persist_job(job)
                db = self.cursor_factory if self._tracking_ready() else None
                if self.cursor_factory and not db:
                    self._step(job, "Database tracking unavailable - logging to file only.", "warn")
                tracker = SyncTracker(run_id, self.log_dir / "device_sync_operations.jsonl", db)
                tracker.run_event("run_started", via=via, snapshot=str(snap_path), selected_ids=ids,
                                  source=source, operations=len(ops))
                employees = len({o.employee_no for o in ops})
                self._step(job, f"Copying {len(ops)} item(s) for {employees} employee(s)...")
                results = SyncExecutor(clients, snaps, tracker, on_event=on_event).execute(ops)
                tracker.record_states(plan, snaps, verified_state(results))

                verified = sum(1 for r in results if r.verified)
                failed = sum(1 for r in results if r.status == "failed" or (r.status == "success" and not r.verified))
                skipped = sum(1 for r in results if r.status == "skipped")
                tracker.run_event("run_finished", total=len(results), verified=verified, failed=failed,
                                  api_requests=sum(c.request_count for c in clients.values()))

                self.report_dir.mkdir(exist_ok=True)
                report_path = self.report_dir / f"sync_report_{datetime.now():%Y%m%d_%H%M%S}.md"
                report_path.write_text(markdown_report(plan, snaps, results=results, snapshot_path=snap_path,
                                                       api_requests=sum(c.request_count for c in clients.values())),
                                       encoding="utf-8")

                new_snaps, new_path = self._take_snapshots(job, clients, "to update the dashboard")
                with self._lock:
                    self.snapshots, self.snapshot_path = new_snaps, new_path
                    job["summary"] = {"total": len(results), "verified": verified, "failed": failed, "skipped": skipped}
                    job["report"] = report_path.name
                    self._persist_job(job)
                level = "info" if not failed and not skipped else "warn"
                self._step(job, f"Finished: {verified} of {len(results)} verified"
                                f"{f', {failed} failed' if failed else ''}{f', {skipped} skipped' if skipped else ''}.",
                           level)
                self._finish(job, "done", clients=clients)
        except Exception as exc:
            log.exception("Sync failed")
            self._step(job, f"Sync stopped: {exc}", "error")
            self._finish(job, "failed", str(exc), clients=clients)
        finally:
            self._thread_done(job, clients)
