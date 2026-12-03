"""Two-way employee / biometric synchronisation between the Hikvision terminals.

Usage (see DEVICE_SYNC.md for the full guide):

  python device_sync.py dry-run                       # compare, show plan, change nothing
  python device_sync.py dry-run --ids 202,70          # plan for selected IDs only
  python device_sync.py sync --ids 202                # apply for selected IDs (asks YES)
  python device_sync.py sync --all                    # apply everything in the plan (asks YES)
  python device_sync.py sync --all --from first_floor # only copy First Floor -> Third Floor
  python device_sync.py verify                        # report sync status, change nothing
  python device_sync.py report                        # write Markdown report (incl. DB history)
  python device_sync.py snapshot                      # save a read-only backup snapshot
  python device_sync.py init-db                       # create the two tracking tables

Read-only commands accept --snapshot latest (or a file) to work from a saved
snapshot without contacting the devices at all.
"""
import argparse
import logging
import sys
import uuid
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
SNAPSHOT_DIR = BASE_DIR / "sync_snapshots"
REPORT_DIR = BASE_DIR / "reports"
LOG_DIR = BASE_DIR / "log"
LOCK_FILE = BASE_DIR / "device_sync.lock"
MIGRATION = BASE_DIR / "migrations" / "001_device_sync_tables.sql"

log = logging.getLogger("device_sync")


def setup_logging():
    LOG_DIR.mkdir(exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")
    file_handler = logging.FileHandler(LOG_DIR / f"device_sync_{datetime.now():%Y-%m-%d}.log", encoding="utf-8")
    file_handler.setFormatter(fmt)
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(logging.Formatter("[%(levelname)s] %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(file_handler)
    root.addHandler(console)
    logging.getLogger("urllib3").setLevel(logging.WARNING)


# ----------------------------------------------------------------------
# Wiring
# ----------------------------------------------------------------------
def make_clients():
    from config import HIK_PASSWORD, HIK_USERNAME, SYNC_DEVICES, SYNC_SCHEME, SYNC_TIMEOUT, SYNC_VERIFY_TLS
    from hikvision_client import HikvisionClient
    if len(SYNC_DEVICES) != 2:
        raise SystemExit(f"[ERROR] SYNC_DEVICES must list exactly 2 devices, got {SYNC_DEVICES}")
    return {label: HikvisionClient(label, host, HIK_USERNAME, HIK_PASSWORD, scheme=SYNC_SCHEME,
                                   verify_tls=SYNC_VERIFY_TLS, timeout=SYNC_TIMEOUT)
            for label, host in SYNC_DEVICES.items()}


def cursor_factory(args):
    if args.no_db:
        return None
    from db import get_db_cursor
    return get_db_cursor


def load_or_take_snapshots(args, clients, allow_saved=True):
    from user_sync.snapshot import load_snapshots, save_snapshots, take_snapshot
    if allow_saved and getattr(args, "snapshot", None):
        snaps, path = load_snapshots(args.snapshot, SNAPSHOT_DIR)
        log.info("Using saved snapshot %s (no device requests)", path)
        return snaps, path
    snaps = []
    for label, client in clients.items():
        log.info("Reading %s (%s) ...", label, client.host)
        snaps.append(take_snapshot(client))
    path = save_snapshots(snaps, SNAPSHOT_DIR)
    log.info("Snapshot saved: %s", path)
    return snaps, path


def known_employee_ids(cf):
    if not cf:
        return None
    try:
        with cf() as cur:
            cur.execute("SELECT attendance_id::text FROM employee WHERE attendance_id IS NOT NULL")
            return {r[0].strip() for r in cur.fetchall()}
    except Exception as exc:
        log.warning("Could not read employee IDs from database (%s); skipping that check", exc)
        return None


def parse_ids(raw):
    from attendance_sync_service import normalize_attendance_ids   # reuse existing ID parsing
    return normalize_attendance_ids(raw)


def build(args, snaps, cf):
    from user_sync.planner import build_plan
    a, b = snaps
    return build_plan(a, b, include_admins=args.include_admins, include_non_normal=args.include_non_normal,
                      known_employee_ids=known_employee_ids(cf))


def selection(args, plan):
    ids = None
    if getattr(args, "ids", None):
        ids = parse_ids(args.ids)
        unknown = [i for i in ids if i not in plan.all_ids]
        if unknown:
            raise SystemExit(f"[ERROR] ID(s) not found on either device: {', '.join(unknown)}")
    source = getattr(args, "source", None)
    if source and source not in plan.devices:
        raise SystemExit(f"[ERROR] --from must be one of {plan.devices}")
    return ids, plan.select(ids, source)


def api_requests(clients):
    return sum(c.request_count for c in clients.values()) if clients else 0


def write_report(text):
    REPORT_DIR.mkdir(exist_ok=True)
    path = REPORT_DIR / f"sync_report_{datetime.now():%Y%m%d_%H%M%S}.md"
    path.write_text(text, encoding="utf-8")
    return path


# ----------------------------------------------------------------------
# Commands
# ----------------------------------------------------------------------
def cmd_snapshot(args):
    clients = make_clients()
    load_or_take_snapshots(args, clients, allow_saved=False)
    print(f"Device API requests: {api_requests(clients)}")
    return 0


def cmd_dry_run(args):
    from user_sync.report import print_plan
    clients = None if args.snapshot else make_clients()
    snaps, _ = load_or_take_snapshots(args, clients)
    plan = build(args, snaps, cursor_factory(args))
    ids, ops = selection(args, plan)
    print_plan(plan, snaps, ops, set(ids) if ids else None)
    print("DRY RUN - no device was modified.")
    if clients:
        print(f"Device API requests: {api_requests(clients)}")
    return 0


def cmd_verify(args):
    from user_sync.report import device_lines
    clients = None if args.snapshot else make_clients()
    snaps, _ = load_or_take_snapshots(args, clients)
    plan = build(args, snaps, cursor_factory(args))
    a, b = plan.devices
    print()
    for line in device_lines(snaps):
        print(" " + line)
    print()
    counts = {}
    for (eid, label), status in plan.status.items():
        counts.setdefault(label, {}).setdefault(status, 0)
        counts[label][status] += 1
    for label in plan.devices:
        print(f" {label}: " + ", ".join(f"{k}={v}" for k, v in sorted(counts.get(label, {}).items())))
    in_sync = not plan.operations and not any(i.blocking for i in plan.issues)
    print(f"\n Matching: {len(plan.matching)}/{len(plan.all_ids)} employees. "
          f"Pending operations: {len(plan.operations)}. Blocking issues: {sum(i.blocking for i in plan.issues)}.")
    print(" RESULT: " + ("IN SYNC" if in_sync else "NOT IN SYNC (run dry-run for details)"))
    if clients:
        print(f" Device API requests: {api_requests(clients)}")
    return 0 if in_sync else 2


def cmd_report(args):
    from user_sync.report import markdown_report
    from user_sync.tracking import recent_history, tables_exist
    clients = None if args.snapshot else make_clients()
    snaps, path = load_or_take_snapshots(args, clients)
    cf = cursor_factory(args)
    plan = build(args, snaps, cf)
    history, note = None, "Database tracking disabled (--no-db)."
    if cf:
        try:
            if tables_exist(cf):
                history = recent_history(cf, args.history)
                note = None if history else "No operations logged yet."
            else:
                note = "Tracking tables not created yet (run: python device_sync.py init-db)."
        except Exception as exc:
            note = f"Could not read history: {exc}"
    report_path = write_report(markdown_report(plan, snaps, history=history, history_note=note,
                                               api_requests=api_requests(clients) if clients else 0,
                                               snapshot_path=path))
    print(f"Report written: {report_path}")
    return 0


def cmd_sync(args):
    from user_sync.executor import SyncExecutor, verified_state
    from user_sync.lock import single_instance
    from user_sync.report import markdown_report, print_plan, print_results
    from user_sync.tracking import SyncTracker, tables_exist

    cf = cursor_factory(args)
    if cf:
        try:
            ok = tables_exist(cf)
        except Exception as exc:
            raise SystemExit(f"[ERROR] Database unreachable ({exc}). Fix it or re-run with --no-db.")
        if not ok:
            raise SystemExit("[ERROR] Tracking tables missing. Run 'python device_sync.py init-db' "
                             "(or re-run with --no-db to log to files only).")

    with single_instance(LOCK_FILE):
        clients = make_clients()
        # Always a fresh read before writing: this is also the pre-change backup snapshot.
        snaps, snap_path = load_or_take_snapshots(args, clients, allow_saved=False)
        plan = build(args, snaps, cf)
        ids, ops = selection(args, plan)
        print_plan(plan, snaps, ops, set(ids) if ids else None)

        if ids:
            for eid in ids:
                for issue in plan.blocking_issues(eid):
                    print(f"[SKIP] {eid}: {issue.detail}")
        if not ops:
            print("Nothing to apply.")
            return 0

        if not args.yes:
            if not sys.stdin.isatty():
                raise SystemExit("[ERROR] Confirmation required: run interactively or pass --yes.")
            employees = len({o.employee_no for o in ops})
            answer = input(f"\nApply {len(ops)} operation(s) for {employees} employee(s) to the devices? "
                           f"Type YES to continue: ").strip()
            if answer != "YES":
                print("Cancelled. No device was modified.")
                return 0

        run_id = f"{datetime.now():%Y%m%d%H%M%S}-{uuid.uuid4().hex[:6]}"
        tracker = SyncTracker(run_id, LOG_DIR / "device_sync_operations.jsonl", cf)
        tracker.run_event("run_started", snapshot=str(snap_path), selected_ids=ids, source=args.source,
                          operations=len(ops))
        log.info("Run %s: applying %d operation(s)", run_id, len(ops))

        results = SyncExecutor(clients, snaps, tracker).execute(ops)
        tracker.record_states(plan, snaps, verified_state(results))
        print_results(results)

        failed = [r for r in results if not r.verified]
        tracker.run_event("run_finished", total=len(results), not_verified=len(failed),
                          api_requests=api_requests(clients))
        report_path = write_report(markdown_report(plan, snaps, results=results, api_requests=api_requests(clients),
                                                   snapshot_path=snap_path))
        print(f"\nRun id: {run_id}")
        print(f"Report: {report_path}")
        print(f"Device API requests: {api_requests(clients)}")
        print("Next: test face / fingerprint authentication physically on the destination device.")
        return 2 if failed else 0


def cmd_init_db(args):
    from db import get_db_cursor
    sql = MIGRATION.read_text(encoding="utf-8")
    print(sql)
    if not args.yes:
        if input("Create these two NEW tables in the database? Type YES: ").strip() != "YES":
            print("Cancelled.")
            return 0
    with get_db_cursor() as cur:
        cur.execute(sql)
    print("Tracking tables are ready.")
    return 0


# ----------------------------------------------------------------------
def main(argv=None):
    parser = argparse.ArgumentParser(description="Hikvision two-way employee/biometric synchronisation")
    parser.add_argument("--no-db", action="store_true", help="do not use PostgreSQL (logs to files only)")
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p, ids=True, snapshot=True):
        if ids:
            p.add_argument("--ids", help="comma separated employee IDs, e.g. 202,203,70")
        p.add_argument("--from", dest="source", help="only copy FROM this device label")
        p.add_argument("--include-admins", action="store_true",
                       help="also copy device administrators (localUIRight=true)")
        p.add_argument("--include-non-normal", action="store_true", help="also copy visitor/blacklist users")
        if snapshot:
            p.add_argument("--snapshot", help="'latest' or a snapshot file: work offline, no device requests")

    p = sub.add_parser("dry-run", help="compare devices and show the plan; no changes")
    common(p)
    p.set_defaults(func=cmd_dry_run)

    p = sub.add_parser("sync", help="apply the plan for selected IDs or --all (asks for YES)")
    common(p, ids=False, snapshot=False)
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--ids", help="comma separated employee IDs to synchronise")
    group.add_argument("--all", action="store_true", help="synchronise every planned operation")
    p.add_argument("--yes", action="store_true", help="skip the YES prompt (for unattended runs)")
    p.set_defaults(func=cmd_sync)

    p = sub.add_parser("verify", help="report synchronisation status; exit code 2 if not in sync")
    common(p, ids=False)
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("report", help="write a Markdown report to reports/")
    common(p, ids=False)
    p.add_argument("--history", type=int, default=200, help="number of logged operations to include")
    p.set_defaults(func=cmd_report)

    p = sub.add_parser("snapshot", help="read both devices and save a snapshot (backup of profile metadata)")
    p.set_defaults(func=cmd_snapshot)

    p = sub.add_parser("init-db", help="create the tracking tables (additive)")
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=cmd_init_db)

    args = parser.parse_args(argv)
    setup_logging()
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print("\nInterrupted.")
        return 130
    except Exception as exc:
        log.exception("Failed: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
