"""Office agent for the Synergy "Device Config" page.

Run this on a PC in the office that can reach both terminals (the same PC that
runs the attendance sync). Keep it running while people use the Device Config
page in Synergy. See DEVICE_SYNC.md -> "Synergy Device Config page".

  python device_sync_agent.py                 # run until Ctrl+C
  python device_sync_agent.py --check         # test DB + devices once and exit

The devices are only contacted when someone presses Refresh or Apply in Synergy.
"""
import argparse
import logging
import os
import socket
import sys
import time

import device_sync as cli

log = logging.getLogger("device_sync_agent")
AGENT_LOCK = cli.BASE_DIR / "device_sync_agent.lock"


class AgentAlreadyRunning(RuntimeError):
    pass


def hold_single_instance_lock(path):
    """Keep an OS lock on the file for the life of the process (released automatically if it dies)."""
    fh = open(path, "a+")
    try:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        raise AgentAlreadyRunning(f"Another Device Sync Agent is already running on this PC ({path}).")
    return fh


def build(args):
    import psycopg2
    from config import DB_CONFIG, SYNC_DEVICES
    from db import get_db_cursor
    from user_sync.agent import Agent, AgentStore
    from user_sync.service import SyncService

    service = SyncService(make_clients=cli.make_clients, cursor_factory=get_db_cursor,
                          snapshot_dir=cli.SNAPSHOT_DIR, report_dir=cli.REPORT_DIR, log_dir=cli.LOG_DIR,
                          lock_file=cli.LOCK_FILE)
    store = AgentStore(lambda: psycopg2.connect(connect_timeout=15, **DB_CONFIG))
    name = (args.name or os.getenv("DEVICE_SYNC_AGENT_NAME") or socket.gethostname())[:100]
    agent = Agent(store, service, name=name, hostname=socket.gethostname(), devices=dict(SYNC_DEVICES),
                  poll_seconds=args.poll)
    return agent, store


def check(agent, store):
    ok = True
    print("Database ...", end=" ", flush=True)
    try:
        if store.tables_ready():
            print("OK")
        else:
            print("tables missing - run 'python manage.py migrate' in Synergy first")
            ok = False
    except Exception as exc:
        print(f"FAILED: {exc}")
        ok = False
    for label, client in cli.make_clients().items():
        print(f"{label} ({client.host}) ...", end=" ", flush=True)
        try:
            info = client.get_device_info()
            print(f"OK  {info.get('model')}  {info.get('firmwareVersion')}")
        except Exception as exc:
            print(f"FAILED: {exc}")
            ok = False
    return 0 if ok else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description="Device Sync office agent for Synergy")
    parser.add_argument("--poll", type=int, default=3, help="seconds between checks for new jobs (default 3)")
    parser.add_argument("--name", help="agent name shown in Synergy (default: this PC's name)")
    parser.add_argument("--check", action="store_true", help="test database and devices once, then exit")
    args = parser.parse_args(argv)
    args.poll = max(1, min(args.poll, 60))

    cli.setup_logging()
    agent, store = build(args)
    if args.check:
        return check(agent, store)

    try:
        lock = hold_single_instance_lock(AGENT_LOCK)
    except AgentAlreadyRunning as exc:
        print(f"[ERROR] {exc}")
        return 1

    print("=" * 64)
    print(f" Device Sync Agent '{agent.name}' is running.")
    print(" Synergy -> Attendance -> Device Config now works from any browser.")
    print(" Keep this window open. Press Ctrl+C to stop.")
    print("=" * 64)

    failures = 0
    started = False
    try:
        while True:
            try:
                if not started:
                    if not store.tables_ready():
                        log.error("Queue tables not found. Run 'python manage.py migrate' in Synergy. Retrying in 60 s.")
                        time.sleep(60)
                        continue
                    agent.start()
                    started = True
                    log.info("Connected. Waiting for jobs from Synergy.")
                delay = agent.tick()
                if failures:
                    log.info("Database connection restored.")
                failures = 0
            except Exception as exc:
                failures += 1
                delay = min(5 * failures, 60)
                log.warning("Agent loop error (%s); retrying in %s s", exc, delay)
                store.close()
            time.sleep(delay)
    except KeyboardInterrupt:
        if agent.current is not None:
            print("\nStopped while a job was running. It will show as failed in Synergy; "
                  "refresh from devices to see the real state.")
        else:
            print("\nStopped.")
    finally:
        store.close()
        lock.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
