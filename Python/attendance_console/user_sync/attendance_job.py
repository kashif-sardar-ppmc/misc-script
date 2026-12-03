"""Attendance sync job run by the office agent for the Synergy "Attendance sync" tab.

Calls the SAME functions as sync_attendance.py / the 2-hourly scheduled task
(attendance_sync_service.daily_sync_yesterday / sync_last_n_days / sync_date_range).
They only UPSERT employee_attendance (earliest check-in, latest check-out), so a
re-run is safe. The destructive full import (TRUNCATE) is deliberately not offered.
"""
import contextlib
import logging
import re
import threading
from datetime import date, datetime, timedelta, timezone

log = logging.getLogger("user_sync.attendance_job")

MAX_DAYS = 93            # longest range accepted from Synergy (about a quarter)
MAX_IDS = 200
MODES = ("yesterday", "today", "last_n", "range")


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def validate(params, today=None):
    """Return (mode, args, ids, label). Raises ValueError for anything unexpected."""
    today = today or date.today()
    params = params or {}
    mode = params.get("mode")
    if mode not in MODES:
        raise ValueError(f"Unknown attendance sync mode '{mode}'")

    ids = params.get("ids") or []
    if not isinstance(ids, list):
        raise ValueError("'ids' must be a list")
    ids = [str(i).strip() for i in ids if str(i).strip()]
    if len(ids) > MAX_IDS or any(not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", i) for i in ids):
        raise ValueError("Invalid employee ID list")

    if mode == "yesterday":
        args, label = (), "Yesterday"
    elif mode == "today":
        args, label = (0,), "Today"
    elif mode == "last_n":
        try:
            n = int(params.get("days"))
        except (TypeError, ValueError):
            raise ValueError("'days' must be a number")
        if not 1 <= n <= MAX_DAYS:
            raise ValueError(f"'days' must be between 1 and {MAX_DAYS}")
        args, label = (n,), f"Last {n} day{'s' if n > 1 else ''}"
    else:
        try:
            start = datetime.strptime(str(params.get("start")), "%Y-%m-%d").date()
            end = datetime.strptime(str(params.get("end")), "%Y-%m-%d").date()
        except ValueError:
            raise ValueError("Dates must be YYYY-MM-DD")
        if start > end:
            raise ValueError("Start date cannot be after end date")
        if end > today:
            raise ValueError("End date cannot be in the future")
        if (end - start).days + 1 > MAX_DAYS:
            raise ValueError(f"Date range cannot be longer than {MAX_DAYS} days")
        args, label = (start.isoformat(), end.isoformat()), f"{start:%d %b %Y} - {end:%d %b %Y}"
    return mode, args, ids, label


class _LineWriter:
    """File-like object that turns print() output into job steps."""

    def __init__(self, on_line):
        self.on_line = on_line
        self.buf = ""

    def write(self, text):
        self.buf += text
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1)
            if line.strip():
                self.on_line(line.strip())
        return len(text)

    def flush(self):
        if self.buf.strip():
            self.on_line(self.buf.strip())
        self.buf = ""


class AttendanceJob:
    """Runs one attendance sync in a background thread; status() returns a job dict like SyncService's."""

    def __init__(self, params, *, functions=None, on_update=None):
        self.mode, self.args, self.ids, self.label = validate(params)
        self._functions = functions
        self.on_update = on_update
        self._lock = threading.Lock()
        scope = f"IDs {', '.join(self.ids)}" if self.ids else "all employees"
        self.job = {"id": None, "type": "attendance", "title": f"Attendance sync: {self.label}, {scope}",
                    "state": "running", "started_at": _now(), "finished_at": None, "steps": [], "ops": [],
                    "summary": None, "error": None, "report": None, "run_id": None, "api_requests": 0}

    def _fns(self):
        if self._functions is None:
            import attendance_sync_service as svc            # loaded only on the office PC
            self._functions = {"yesterday": svc.daily_sync_yesterday, "today": svc.sync_last_n_days,
                               "last_n": svc.sync_last_n_days, "range": svc.sync_date_range}
        return self._functions

    def _publish(self):
        if self.on_update:
            self.on_update(self.job)

    def _step(self, text, level=None):
        if level is None:
            level = "error" if text.startswith("[ERROR]") else "warn" if text.startswith("[WARN]") else "info"
        log.log(logging.WARNING if level != "info" else logging.INFO, "attendance: %s", text)
        with self._lock:
            self.job["steps"].append({"at": _now(), "text": text, "level": level})
            self._publish()

    def status(self):
        with self._lock:
            return dict(self.job, steps=list(self.job["steps"]))

    def start(self):
        with self._lock:
            self._publish()
        threading.Thread(target=self._run, daemon=True, name="attendance-sync").start()

    def _run(self):
        writer = _LineWriter(self._step)
        try:
            fn = self._fns()[self.mode]
            ids = self.ids or None
            with contextlib.redirect_stdout(writer):
                rows = fn(*self.args, attendance_id=ids)
            writer.flush()
            warnings = sum(1 for s in self.job["steps"] if s["level"] == "warn")
            with self._lock:
                self.job["summary"] = {"rows": int(rows or 0), "warnings": warnings, "label": self.label,
                                       "ids": self.ids}
                self.job["state"] = "done"
                self.job["finished_at"] = _now()
                self._publish()
        except Exception as exc:
            writer.flush()
            log.exception("Attendance sync failed")
            with self._lock:
                self.job["steps"].append({"at": _now(), "text": f"Attendance sync failed: {exc}", "level": "error"})
                self.job["error"] = str(exc)
                self.job["state"] = "failed"
                self.job["finished_at"] = _now()
                self._publish()
