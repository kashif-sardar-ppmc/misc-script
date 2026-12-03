"""Local web UI + dashboard for device employee synchronisation.

    .venv\\Scripts\\python.exe device_sync_ui.py          (or double-click "Device Sync UI.bat")

Opens http://127.0.0.1:8765 in the browser. Standard library only (no new packages).

Security:
  * listens on 127.0.0.1 only - other PCs on the network cannot reach it;
  * the Host header must be 127.0.0.1/localhost (blocks DNS-rebinding);
  * every action (refresh / sync) needs a random token that only the served page knows
    (blocks other websites from triggering a sync through the browser).
"""
import argparse
import json
import logging
import secrets
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import device_sync as cli
from user_sync.service import JobBusy, SyncService

UI_FILE = cli.BASE_DIR / "ui" / "index.html"
MAX_BODY = 64 * 1024
log = logging.getLogger("device_sync_ui")

SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}
CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
       "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; form-action 'none'")


class Handler(BaseHTTPRequestHandler):
    server_version = "DeviceSyncUI/1.0"

    def log_message(self, fmt, *args):
        log.debug("%s - %s", self.address_string(), fmt % args)

    # ------------------------------------------------------------------
    def _send(self, status, body, content_type="application/json; charset=utf-8", headers=None):
        data = body if isinstance(body, bytes) else json.dumps(body, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        for k, v in {**SECURITY_HEADERS, **(headers or {})}.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _reject(self, status, message):
        # Read (and drop) a small request body first: replying without reading it makes
        # Windows reset the connection, so the client may never see the 403.
        length = int(self.headers.get("Content-Length") or 0)
        if 0 < length <= MAX_BODY:
            self.rfile.read(length)
        else:
            self.close_connection = True
        self._send(status, {"error": message})

    def _host_ok(self):
        if self.headers.get("Host", "") not in self.server.allowed_hosts:
            self._reject(403, "Forbidden host")
            return False
        return True

    def _token_ok(self):
        token = self.headers.get("X-Sync-Token", "")
        if not secrets.compare_digest(token, self.server.token):
            self._reject(403, "Invalid or missing token. Reload the page.")
            return False
        return True

    def _read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            raise ValueError("Request too large")
        raw = self.rfile.read(length) if length else b"{}"
        data = json.loads(raw.decode("utf-8") or "{}")
        if not isinstance(data, dict):
            raise ValueError("JSON object expected")
        return data

    # ------------------------------------------------------------------
    def do_GET(self):
        if not self._host_ok():
            return
        url = urlparse(self.path)
        qs = parse_qs(url.query)
        include_admins = qs.get("include_admins", ["0"])[0] == "1"
        service = self.server.service
        try:
            if url.path in ("/", "/index.html"):
                html = UI_FILE.read_text(encoding="utf-8").replace("__SYNC_TOKEN__", self.server.token)
                self._send(200, html.encode("utf-8"), "text/html; charset=utf-8",
                           {"Content-Security-Policy": CSP})
            elif url.path == "/api/state":
                self._send(200, service.state(include_admins=include_admins))
            elif url.path == "/api/job":
                self._send(200, {"job": service.job_status()})
            elif url.path == "/api/history":
                self._send(200, service.history())
            elif url.path == "/api/stats":
                self._send(200, service.stats())
            elif url.path == "/api/report":
                text = service.report_markdown(include_admins=include_admins)
                self._send(200, text.encode("utf-8"), "text/markdown; charset=utf-8",
                           {"Content-Disposition": 'attachment; filename="device_sync_report.md"'})
            else:
                self._send(404, {"error": "Not found"})
        except ValueError as exc:
            self._send(400, {"error": str(exc)})
        except Exception as exc:
            log.exception("GET %s failed", url.path)
            self._send(500, {"error": str(exc)})

    def do_POST(self):
        if not self._host_ok() or not self._token_ok():
            return
        url = urlparse(self.path)
        service = self.server.service
        try:
            body = self._read_json()
            if url.path == "/api/refresh":
                self._send(202, {"job": service.start_refresh()})
            elif url.path == "/api/sync":
                ids = body.get("ids")
                if not isinstance(ids, list):
                    raise ValueError("'ids' must be a list")
                source = body.get("source") or None
                self._send(202, {"job": service.start_sync(ids, source, bool(body.get("include_admins")))})
            else:
                self._send(404, {"error": "Not found"})
        except JobBusy as exc:
            self._send(409, {"error": str(exc)})
        except (ValueError, json.JSONDecodeError) as exc:
            self._send(400, {"error": str(exc)})
        except Exception as exc:
            log.exception("POST %s failed", url.path)
            self._send(500, {"error": str(exc)})


def build_server(service, port):
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    server.service = service
    server.token = secrets.token_urlsafe(32)
    actual_port = server.server_address[1]
    server.allowed_hosts = {f"127.0.0.1:{actual_port}", f"localhost:{actual_port}"}
    return server


def main(argv=None):
    parser = argparse.ArgumentParser(description="Device sync web UI (local only)")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true", help="do not open the browser automatically")
    parser.add_argument("--no-db", action="store_true", help="do not use PostgreSQL")
    args = parser.parse_args(argv)

    cli.setup_logging()
    cursor_factory = None
    if not args.no_db:
        from db import get_db_cursor
        cursor_factory = get_db_cursor

    service = SyncService(make_clients=cli.make_clients, cursor_factory=cursor_factory,
                          snapshot_dir=cli.SNAPSHOT_DIR, report_dir=cli.REPORT_DIR, log_dir=cli.LOG_DIR,
                          lock_file=cli.LOCK_FILE)
    try:
        server = build_server(service, args.port)
    except OSError as exc:
        print(f"[ERROR] Cannot listen on port {args.port}: {exc}. Is the UI already open? "
              f"Try --port {args.port + 1}")
        return 1

    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print("=" * 60)
    print(f" Device Sync UI running at {url}")
    print(" Keep this window open while you use it. Press Ctrl+C to stop.")
    print("=" * 60)
    if not args.no_browser:
        threading.Timer(0.8, webbrowser.open, args=(url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
