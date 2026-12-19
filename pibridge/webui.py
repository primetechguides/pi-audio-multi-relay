"""Small standard-library HTTP dashboard for a local PAMR node."""

from __future__ import annotations

import argparse
import json
import math
import mimetypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import subprocess
import threading
import sys
import time
from typing import Any
from urllib.parse import urlsplit

from .webcontrol import HELPER_ACTIONS, WebControlError


MAX_BODY_BYTES = 32 * 1024
DEFAULT_HELPER = "/usr/local/libexec/pamr-web-control"
DEFAULT_STATIC_ROOT = Path(__file__).resolve().parent.parent / "webui"
LEVEL_PATH = Path("/run/pamr/level.json")
STATIC_FILES = {
    "/": "index.html",
    "/index.html": "index.html",
    "/app.js": "app.js",
    "/style.css": "style.css",
}
API_ACTIONS = {
    "/api/status": "status",
    "/api/config": "config",
    "/api/devices": "devices",
    "/api/receivers": "receivers",
    "/api/logs": "logs",
    "/api/bluetooth": "bluetooth",
}
POST_ACTIONS = {
    "/api/config": "config-update",
    "/api/service": "service",
    "/api/bluetooth": "bluetooth-update",
    "/api/wifi": "wifi",
    "/api/device-power": "device-power",
}


class HelperClient:
    """Call only the fixed root helper; never invoke a shell from HTTP input."""

    def __init__(self, helper: str = DEFAULT_HELPER, sudo: str = "/usr/bin/sudo"):
        self.helper = helper
        self.sudo = sudo

    def dispatch(self, action: str, payload: Any = None) -> dict[str, Any]:
        if action not in HELPER_ACTIONS:
            raise WebControlError("unsupported control operation")
        argv = [self.sudo, "-n", self.helper, action]
        body = None if payload is None else json.dumps(payload, separators=(",", ":"))
        try:
            result = subprocess.run(
                argv, input=body, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, timeout=60, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise WebControlError(f"dashboard controller unavailable: {exc}") from exc
        if result.returncode:
            message = result.stderr.strip() or result.stdout.strip() or "controller operation failed"
            raise WebControlError(message[:500])
        try:
            data = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise WebControlError("dashboard controller returned invalid data") from exc
        if not isinstance(data, dict):
            raise WebControlError("dashboard controller returned an invalid response")
        return data


def make_server(
    host: str,
    port: int,
    controller: Any,
    *,
    static_root: Path = DEFAULT_STATIC_ROOT,
    setup_complete: threading.Event | None = None,
) -> ThreadingHTTPServer:
    root = Path(static_root).resolve()
    # During image commissioning the regular dashboard and all its operations
    # stay unavailable, including configuration and service control.
    setup = setup_complete is not None
    get_actions = {"/api/setup": "setup-info"} if setup else API_ACTIONS
    post_actions = {"/api/setup": "setup"} if setup else POST_ACTIONS

    class Handler(BaseHTTPRequestHandler):
        server_version = "PAMR-Web/1"
        sys_version = ""
        timeout = 10

        def log_message(self, format: str, *args: Any) -> None:
            # Keep HTTP logs useful without ever logging authorization headers.
            sys.stderr.write(f"{self.client_address[0]} - {format % args}\n")

        def _headers(self, *, content_type: str, length: int, no_store: bool = False) -> None:
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(length))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "same-origin")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'self'; style-src 'self'; "
                "img-src 'self' data:; connect-src 'self'; object-src 'none'; "
                "base-uri 'none'; frame-ancestors 'none'",
            )
            if no_store:
                self.send_header("Cache-Control", "no-store")

        def _json(self, status: int, data: dict[str, Any]) -> None:
            body = json.dumps(data, separators=(",", ":")).encode("utf-8")
            self.send_response(status)
            self._headers(content_type="application/json; charset=utf-8", length=len(body), no_store=True)
            self.end_headers()
            self.wfile.write(body)

        def _error(self, status: int, message: str) -> None:
            self._json(status, {"error": message})

        def _same_origin(self) -> bool:
            host = self.headers.get("Host", "")
            return bool(host) and self.headers.get("Origin", "").lower() == f"http://{host.lower()}"

        def _call(self, action: str, payload: Any = None) -> None:
            try:
                result = controller.dispatch(action, payload)
            except WebControlError as exc:
                self._error(400, str(exc)[:500])
            except Exception:
                self._error(500, "dashboard operation failed")
            else:
                try:
                    self._json(200, result)
                finally:
                    if action == "setup" and setup_complete is not None:
                        setup_complete.set()

        def do_GET(self) -> None:
            path = urlsplit(self.path).path
            if path in STATIC_FILES:
                file_path = root / STATIC_FILES[path]
                try:
                    body = file_path.read_bytes()
                except OSError:
                    self._error(404, "dashboard asset not found")
                    return
                content_type = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
                if content_type.startswith("text/") or content_type in {"application/javascript"}:
                    content_type += "; charset=utf-8"
                self.send_response(200)
                self._headers(content_type=content_type, length=len(body), no_store=True)
                self.end_headers()
                self.wfile.write(body)
                return
            if not setup and path == "/api/level":
                try:
                    level = json.loads(LEVEL_PATH.read_text(encoding="utf-8"))
                    peaks = level["peaks"]
                    updated = level["updated"]
                    clipping = level["clipping"]
                    valid = (
                        isinstance(peaks, list) and len(peaks) == 2
                        and all(isinstance(peak, (int, float)) and not isinstance(peak, bool)
                                and math.isfinite(peak) and 0 <= peak <= 1 for peak in peaks)
                        and isinstance(updated, (int, float)) and math.isfinite(updated)
                        and -1 <= time.time() - updated <= 2
                        and isinstance(clipping, bool)
                    )
                except (OSError, UnicodeDecodeError, ValueError, KeyError, TypeError):
                    valid = False
                self._json(200, {"available": True, "peaks": peaks, "clipping": clipping}
                           if valid else {"available": False})
                return
            action = get_actions.get(path)
            if action is None:
                self._error(404, "not found")
                return
            self._call(action)

        def do_POST(self) -> None:
            path = urlsplit(self.path).path
            action = post_actions.get(path)
            if action is None:
                self._error(404, "not found")
                return
            if not self._same_origin():
                self._error(403, "same-origin request required")
                return
            if self.headers.get_content_type() != "application/json":
                self._error(415, "application/json is required")
                return
            try:
                length = int(self.headers.get("Content-Length", "-1"))
            except ValueError:
                self._error(400, "invalid content length")
                return
            if length < 0:
                self._error(411, "content length required")
                return
            if length > MAX_BODY_BYTES:
                self._error(413, "request body is too large")
                return
            try:
                raw = json.loads(self.rfile.read(length))
            except (json.JSONDecodeError, UnicodeDecodeError):
                self._error(400, "invalid JSON body")
                return
            if isinstance(raw, dict) or action in {"wifi", "config-update"}:
                self._call(action, raw)
            else:
                self._error(400, "request must be a JSON object")

    return ThreadingHTTPServer((host, port), Handler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Serve the Pi Audio Multi Relay local dashboard")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--helper", default=DEFAULT_HELPER)
    args = parser.parse_args(argv)
    try:
        server = make_server(args.host, args.port, HelperClient(args.helper))
    except OSError as exc:
        print(f"web dashboard cannot start: {exc}", file=sys.stderr)
        return 1
    try:
        print(f"PAMR dashboard listening on {args.host}:{args.port}", flush=True)
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
