"""Generic MonkeyTester plugin API server (contract_version 1).

Implements the HTTP side of PLUGIN_API.md (in the MonkeyTester repo): health,
devices, actions, jobs (start / long-poll wait / cancel), uploads and the
docs page. The job engine lives in plugin_jobs.py, upload storage in
plugin_uploads.py and the action schema in plugin_actions.py; every name of
those modules is re-exported here. Adapted from MonkeyTester-Plugin-Server's plugin_server.py for a
plugin without hardware: no events, every action is `needs_device: false`,
uploads take a PNG or a baselines zip and are deleted once a job used them.
It knows nothing about images: a plugin hands it a `Plugin` object (see
diff_plugin.py) and gets the whole contract for free.

Standard library only.
"""

from __future__ import annotations

import hmac
import json
import os
import platform
import socket
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import security
from plugin_actions import (  # noqa: F401 - re-exported: plugin_server.<name> keeps working
    Action, ActionError, ActionFailed, HttpError, JobCancelled, JobTimeout, Param, _coerce,
    validate_params)
from plugin_jobs import (  # noqa: F401 - re-exported
    JOB_LOG_LINES, JOB_RETENTION_S, MAX_CONCURRENT_JOBS, MAX_RETAINED_JOBS, MAX_TIMEOUT_MS,
    MAX_WAIT_S, TERMINAL_STATES, Job, JobContext, JobManager, now_ms)
from plugin_uploads import (  # noqa: F401 - re-exported
    MAX_LIVE_UPLOADS, MAX_UNZIPPED_BYTES, MAX_UPLOAD_BYTES, MAX_ZIP_ENTRIES, MAX_ZIP_FILES,
    MAX_ZIP_MEMBER_BYTES, PNG_MAGIC, UPLOAD_PNG_NAME, UPLOAD_TTL_S, UPLOAD_ZIP_DIR, Uploads)
from docs_page import docs_html

CONTRACT = "monkeytester-plugin"
CONTRACT_VERSION = 1

HANDLER_SOCKET_TIMEOUT_S = 30
MAX_JSON_BYTES = 8 * 1024 * 1024          # every non-upload body (elements lists can be long)


# GET /docs renders this file at request time (resolved next to this module, not
# the CWD). /health advertises "docs" only while it is readable.
README_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "README.md")
DOCS_PATH = "/docs"
DOCS_CSP = ("default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; "
            "form-action 'none'; frame-ancestors 'none'")


def readme_available() -> bool:
    return os.path.isfile(README_PATH) and os.access(README_PATH, os.R_OK)


# ───────────────────────────── plugin interface ─────────────────────────────


class Plugin:
    """What a concrete plugin implements. See diff_plugin.DiffPlugin."""

    name = "PLUGIN"
    default_name = None
    version = "0.0.0"
    capabilities: list = []

    def __init__(self, upload_dir: str | None = None):
        self.uploads = Uploads(upload_dir)

    def actions(self) -> dict:  # name -> Action
        raise NotImplementedError

    def devices(self) -> list:  # list of device JSON dicts
        return []

    def device_error(self):
        return None

    def resolve_path(self, value: str) -> str:
        """A `path` param: only `upload:<id>` refs. The plugin is stateless and
        may run on another host, so it reads no host paths from requests."""
        if value.startswith("upload:"):
            return self.uploads.resolve(value)
        raise HttpError(400, "bad_request",
                        "path params take an upload reference (upload:<id> from POST /uploads); "
                        "host paths are not accepted")

    def release_uploads(self, paths) -> None:
        self.uploads.release(paths)


# ───────────────────────────── HTTP ─────────────────────────────


def token_matches(expected: str | None, given: str | None) -> bool:
    """Constant-time X-Plugin-Token check. No expected token: everything matches."""
    if not expected:
        return True
    return hmac.compare_digest((given or "").encode("utf-8"), expected.encode("utf-8"))


def make_handler(plugin: Plugin, jobs: JobManager, token: str | None):
    class Handler(BaseHTTPRequestHandler):
        server_version = f"mt-plugin-{plugin.name}/{plugin.version}"
        protocol_version = "HTTP/1.1"
        # Socket timeout per connection: a client that stops sending mid-request
        # frees its thread. Long-poll waits don't read the socket.
        timeout = HANDLER_SOCKET_TIMEOUT_S

        def log_message(self, fmt, *args):  # quieter default logging
            if os.environ.get("PLUGIN_ACCESS_LOG"):
                super().log_message(fmt, *args)

        # -- helpers --
        def _send(self, status: int, payload) -> None:
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _error(self, e: HttpError) -> None:
            if not self._body_done:
                # An unread request body would be parsed as the next request on
                # this keep-alive connection: answer, then close it.
                self.close_connection = True
            self._send(e.status, {"error": str(e), "code": e.code})

        def _authorized(self) -> bool:
            return token_matches(token, self.headers.get("X-Plugin-Token"))

        def _auth(self) -> None:
            if not self._authorized():
                raise HttpError(401, "unauthorized", "missing or wrong X-Plugin-Token")

        def _body(self, limit: int = MAX_JSON_BYTES) -> bytes:
            """The request body: Content-Length required for a body (no chunked
            encoding), capped at `limit` (413 above it), bad lengths are 400."""
            if self.headers.get("Transfer-Encoding"):
                raise HttpError(411, "length_required",
                                "send a Content-Length (chunked bodies are not accepted)")
            raw_len = self.headers.get("Content-Length")
            if raw_len is None or raw_len.strip() == "":
                self._body_done = True
                return b""
            try:
                n = int(raw_len.strip())
            except ValueError:
                raise HttpError(400, "bad_request", "bad Content-Length") from None
            if n < 0:
                raise HttpError(400, "bad_request", "bad Content-Length")
            if n > limit:
                raise HttpError(413, "too_large", f"body too large (max {limit} bytes)")
            data = self.rfile.read(n) if n else b""
            self._body_done = True
            if len(data) != n:
                raise HttpError(400, "bad_request", "body shorter than its Content-Length")
            return data

        def _discard_body(self) -> None:
            """Read and drop a body no route consumed; close the connection when it
            can't be skipped safely (bad length, chunked, over MAX_JSON_BYTES)."""
            try:
                n = int((self.headers.get("Content-Length") or "").strip())
            except ValueError:
                n = -1
            if 0 <= n <= MAX_JSON_BYTES and not self.headers.get("Transfer-Encoding"):
                self.rfile.read(n)
                self._body_done = True
            else:
                self.close_connection = True

        def _json_body(self):
            raw = self._body(MAX_JSON_BYTES)
            try:
                return json.loads(raw or b"{}")
            except (ValueError, RecursionError):  # JSONDecodeError, bad UTF-8, deep nesting
                raise HttpError(400, "bad_request", "body is not valid JSON") from None

        def _dispatch(self, method: str) -> None:
            raw_len = (self.headers.get("Content-Length") or "").strip()
            self._body_done = raw_len in ("", "0") and not self.headers.get("Transfer-Encoding")
            try:
                url = urlparse(self.path)
                parts = [p for p in url.path.split("/") if p]
                # /health is open (the viewer's liveness check); everything else
                # needs the token when one is configured.
                if not (method == "GET" and parts == ["health"]):
                    self._auth()
                query = {k: v[-1] for k, v in parse_qs(url.query).items()}
                self._route(method, parts, query)
                if not self._body_done:
                    # A route that ignores its body (GET, POST /jobs/<id>/cancel with the
                    # client's `{}`) left it unread: it would be parsed as the next request
                    # on this keep-alive connection.
                    self._discard_body()
            except HttpError as e:
                self._error(e)
            except (BrokenPipeError, ConnectionResetError, socket.timeout):
                self.close_connection = True
            except Exception:  # noqa: BLE001 - details to the log, not the client
                traceback.print_exc()
                try:
                    self._error(HttpError(500, "internal",
                                          "internal plugin error; see the plugin's log"))
                except OSError:
                    pass

        def do_GET(self):
            self._dispatch("GET")

        def do_POST(self):
            self._dispatch("POST")

        # -- routes --
        def _route(self, method, parts, query):
            if method == "GET" and parts == ["health"]:
                # Unauthenticated: contract, plugin name/version, capabilities.
                # Never the token, env or file paths; the host name only to
                # authenticated callers.
                info = {"name": plugin.name, "version": plugin.version}
                if plugin.default_name:
                    info["default_name"] = plugin.default_name
                body = {
                    "ok": plugin.device_error() is None,
                    "contract": CONTRACT,
                    "contract_version": CONTRACT_VERSION,
                    "plugin": info,
                    "devices": len(plugin.devices()),
                    "capabilities": list(plugin.capabilities),
                    "error": plugin.device_error(),
                }
                if readme_available():
                    body["docs"] = DOCS_PATH
                if self._authorized():
                    body["host"] = {"os": platform.system().lower(),
                                    "hostname": socket.gethostname()}
                return self._send(200, body)
            if method == "GET" and parts == ["docs"]:
                return self._docs()
            if method == "GET" and parts == ["devices"]:
                return self._send(200, {"devices": plugin.devices(),
                                        "error": plugin.device_error()})
            if method == "GET" and parts == ["actions"]:
                return self._send(200, {"actions": [a.to_json()
                                                    for a in plugin.actions().values()]})
            if method == "POST" and parts == ["jobs"]:
                body = self._json_body()
                job = jobs.start(body)
                return self._send(202, {"job": job.to_json()})
            if method == "GET" and len(parts) == 2 and parts[0] == "jobs":
                try:
                    wait = float(query.get("wait", "0"))
                except ValueError:
                    raise HttpError(400, "bad_request", "wait must be a number") from None
                if not 0 <= wait <= MAX_WAIT_S:
                    raise HttpError(400, "bad_request", f"wait must be 0-{MAX_WAIT_S}")
                job = jobs.get(parts[1], wait)
                return self._send(200, job.to_json())
            if method == "POST" and len(parts) == 3 and parts[0] == "jobs" and parts[2] == "cancel":
                return self._send(200, {"job": jobs.cancel(parts[1]).to_json()})
            if method == "POST" and parts == ["uploads"] and "uploads" in plugin.capabilities:
                if self.headers.get("Content-Length") is None:
                    raise HttpError(411, "length_required", "POST /uploads needs a Content-Length")
                data = self._body(MAX_UPLOAD_BYTES)
                if not data:
                    raise HttpError(400, "bad_request", "empty upload")
                ref, path = plugin.uploads.store(data)
                return self._send(201, {"upload": ref, "path": path})
            raise HttpError(404, "not_found", f"no route for {method} {self.path}")

        def _docs(self):
            # Authenticated like every route but /health (see _dispatch).
            try:
                with open(README_PATH, encoding="utf-8") as f:
                    text = f.read()
            except (OSError, UnicodeDecodeError):
                raise HttpError(404, "not_found", "no documentation (README.md missing)") from None
            body = docs_html(plugin.name, text, plugin.version)
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Security-Policy", DOCS_CSP)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return Handler


class PluginServer:
    """The HTTP server. Refuses (ValueError) a non-loopback `host` without a
    token, the same rule main() enforces at startup (security.bind_policy_error)."""

    def __init__(self, plugin: Plugin, host: str = security.DEFAULT_BIND, port: int = 0,
                 token: str | None = None):
        err = security.bind_policy_error(host, token)
        if err:
            raise ValueError(err)
        self.plugin = plugin
        self.jobs = JobManager(plugin)
        server_cls = ThreadingHTTPServer
        if ":" in host:  # an IPv6 literal such as ::1
            server_cls = type("ThreadingHTTPServer6", (ThreadingHTTPServer,),
                              {"address_family": socket.AF_INET6})
        self.httpd = server_cls((host.strip("[]"), port), make_handler(plugin, self.jobs, token))
        self.httpd.daemon_threads = True

    @property
    def port(self) -> int:
        return self.httpd.server_address[1]

    def serve_forever(self) -> None:
        self.httpd.serve_forever()

    def start_background(self) -> threading.Thread:
        t = threading.Thread(target=self.serve_forever, daemon=True)
        t.start()
        return t

    def shutdown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
