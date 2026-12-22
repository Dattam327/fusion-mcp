"""FusionMCP add-in.

Runs a small HTTP server on 127.0.0.1 inside Fusion. The MCP server (a
separate process the MCP client talks to) sends JSON requests here. Fusion's API
is only safe on Fusion's main thread, so every request is handed to the main
thread through a CustomEvent and the HTTP thread waits for the answer.

Connection details (port + random token) are written to
~/.fusion-mcp/connection.json, which the MCP server reads.

Request checks, in order (every one runs on this side, never trusted to the client):
  1. Host header must be 127.0.0.1:<port> or localhost:<port>   (blocks DNS rebinding)  -> 403
  2. No Origin header                                            (blocks browsers)       -> 403
  3. Bearer token matches, constant-time compare                                         -> 401
  4. POST /call only; Content-Type application/json                                      -> 404 / 415
  5. Content-Length present and <= MAX_BODY_BYTES                                        -> 411 / 413
  6. Body is a JSON object; op is a string; params is an object; timeout is finite       -> 400
Error bodies never echo the token, request headers, or the request body, and never
carry Python tracebacks (those go to ~/.fusion-mcp/addin.log).
"""

import adsk.core
import adsk.fusion

import json
import logging
import math
import os
import secrets
import threading
import traceback
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import ops

EVENT_ID = "FusionMCP_MainThreadCall"
CONFIG_DIR = Path.home() / ".fusion-mcp"
CONN_FILE = CONFIG_DIR / "connection.json"
LOG_FILE = CONFIG_DIR / "addin.log"
MAX_BODY_BYTES = 5 * 1024 * 1024
DEFAULT_TIMEOUT = 120.0
MIN_TIMEOUT = 1.0
MAX_TIMEOUT = 300.0
MAX_ERROR_DETAIL = 300

_app = None
_event = None
_handlers = []
_server = None
_thread = None
_token = None
_port = None
_jobs = {}
_jobs_lock = threading.Lock()
_call_lock = threading.Lock()

log = logging.getLogger("FusionMCP")


class _Job:
    def __init__(self, op, params):
        self.op = op
        self.params = params
        self.done = threading.Event()
        self.result = None
        self.error = None


class _MainThreadHandler(adsk.core.CustomEventHandler):
    """Runs queued jobs on Fusion's main thread."""

    def notify(self, args):
        with _jobs_lock:
            job = _jobs.get(args.additionalInfo)
        if job is None:
            return  # job already timed out and was dropped
        try:
            job.result = ops.dispatch(job.op, job.params)
        except ops.OpError as e:
            # Deliberate, user-facing messages written in ops.py.
            job.error = {"message": str(e)}
        except Exception as e:  # noqa: BLE001
            # Unexpected: full traceback to the local log only. The client gets the
            # exception type and a short message, which is usually Fusion's own
            # reason (e.g. "No target body found") and is what the client needs to retry.
            log.error("op %s failed:\n%s", job.op, traceback.format_exc())
            detail = str(e)[:MAX_ERROR_DETAIL]
            job.error = {
                "message": "{} in '{}': {} (details in ~/.fusion-mcp/addin.log)".format(
                    type(e).__name__, job.op, detail)
            }
        finally:
            job.done.set()


def _run_on_main_thread(op, params, timeout):
    job = _Job(op, params)
    job_id = uuid.uuid4().hex
    with _jobs_lock:
        _jobs[job_id] = job
    try:
        _app.fireCustomEvent(EVENT_ID, job_id)
        if not job.done.wait(timeout):
            return {
                "ok": False,
                "error": {
                    "message": "Timed out after {:g}s waiting for Fusion. Fusion's main thread may be "
                    "busy or blocked by an open dialog; close any dialogs and try again.".format(timeout)
                },
            }
        if job.error:
            return {"ok": False, "error": job.error}
        return {"ok": True, "result": job.result}
    finally:
        with _jobs_lock:
            _jobs.pop(job_id, None)


# ------------------------------------------------------------ validation

def _parse_timeout(value):
    """None -> default. Finite numbers are clamped to [MIN_TIMEOUT, MAX_TIMEOUT].
    Anything else (strings, bools, NaN, infinity) raises ValueError."""
    if value is None:
        return DEFAULT_TIMEOUT
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("timeout must be a number of seconds")
    v = float(value)
    if not math.isfinite(v):
        raise ValueError("timeout must be a finite number")
    return min(max(v, MIN_TIMEOUT), MAX_TIMEOUT)


def _host_allowed(host):
    if not host or _port is None:
        return False
    return host.strip().lower() in ("127.0.0.1:{}".format(_port), "localhost:{}".format(_port))


def _parse_request(raw):
    """Returns (op, params, timeout) or raises ValueError with a safe message."""
    try:
        req = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ValueError("body is not valid UTF-8 JSON")
    if not isinstance(req, dict):
        raise ValueError("body must be a JSON object")
    op = req.get("op")
    if not isinstance(op, str) or not op:
        raise ValueError("'op' must be a non-empty string")
    params = req.get("params")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise ValueError("'params' must be a JSON object")
    return op, params, _parse_timeout(req.get("timeout"))


# ------------------------------------------------------------ HTTP layer

class _RequestHandler(BaseHTTPRequestHandler):
    server_version = "FusionMCP/0.2"
    sys_version = ""

    def log_message(self, fmt, *args):
        # Request line and status only. Headers (incl. Authorization) are never logged.
        log.debug("http: " + fmt, *args)

    def _send(self, code, obj):
        data = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _error(self, code, message):
        self._send(code, {"ok": False, "error": {"message": message}})

    def _gate(self):
        """Host, Origin and token checks shared by every method. Returns True if allowed."""
        if not _host_allowed(self.headers.get("Host")):
            self._error(403, "forbidden")
            return False
        if self.headers.get("Origin") is not None:
            self._error(403, "forbidden")
            return False
        supplied = self.headers.get("Authorization", "")
        expected = "Bearer {}".format(_token)
        if not secrets.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8")):
            self._error(401, "unauthorized")
            return False
        return True

    def do_GET(self):
        if not self._gate():
            return
        if self.path == "/health":
            return self._send(200, {"ok": True, "result": {"ops": sorted(ops.DISPATCH)}})
        self._error(404, "not found")

    def do_POST(self):
        if not self._gate():
            return
        if self.path != "/call":
            return self._error(404, "not found")
        if self.headers.get_content_type() != "application/json":
            return self._error(415, "Content-Type must be application/json")

        length_header = self.headers.get("Content-Length")
        if length_header is None:
            return self._error(411, "Content-Length required")
        try:
            length = int(length_header)
        except ValueError:
            return self._error(400, "invalid Content-Length")
        if length <= 0:
            return self._error(400, "empty body")
        if length > MAX_BODY_BYTES:
            return self._error(413, "body too large (max {} bytes)".format(MAX_BODY_BYTES))

        try:
            op, params, timeout = _parse_request(self.rfile.read(length))
        except ValueError as e:
            return self._error(400, "bad request: {}".format(e))

        if op not in ops.DISPATCH:
            return self._error(404, "unknown op")

        log.info("call %s", op)
        with _call_lock:
            resp = _run_on_main_thread(op, params, timeout)
        self._send(200, resp)


# ------------------------------------------------------------ lifecycle

def _setup_logging():
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    if not log.handlers:
        h = logging.FileHandler(str(LOG_FILE), encoding="utf-8")
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(h)
        log.setLevel(logging.INFO)


def _write_conn_file(port):
    """Write the connection file with owner-only permissions, replacing any old one.

    A brand-new temp file is created with O_EXCL and mode 0600, then swapped into
    place with os.replace. The file is new on every start, so loose permissions on
    an older file can never carry over, and a symlink planted at the path is
    replaced rather than followed. On Windows the mode bits are ignored; the file
    sits in the user's profile, which only that user and administrators can read
    by default."""
    CONFIG_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(str(CONFIG_DIR), 0o700)
    data = json.dumps({"port": port, "token": _token, "pid": os.getpid()})
    tmp = CONFIG_DIR / ".connection.{}.{}.tmp".format(os.getpid(), secrets.token_hex(4))
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(data)
        os.replace(str(tmp), str(CONN_FILE))
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def run(context):
    global _app, _event, _server, _thread, _token, _port
    try:
        _app = adsk.core.Application.get()
        _setup_logging()

        try:
            _app.unregisterCustomEvent(EVENT_ID)
        except Exception:  # noqa: BLE001
            pass
        _event = _app.registerCustomEvent(EVENT_ID)
        handler = _MainThreadHandler()
        _event.add(handler)
        _handlers.append(handler)

        _token = secrets.token_urlsafe(32)
        port = int(os.environ.get("FUSION_MCP_PORT", "0"))
        _server = ThreadingHTTPServer(("127.0.0.1", port), _RequestHandler)
        _server.daemon_threads = True
        _port = _server.server_address[1]
        _thread = threading.Thread(target=_server.serve_forever, name="FusionMCP-http", daemon=True)
        _thread.start()

        _write_conn_file(_port)
        log.info("FusionMCP listening on 127.0.0.1:%s", _port)
    except Exception:  # noqa: BLE001
        log.error("FusionMCP failed to start:\n%s", traceback.format_exc())
        if _app:
            _app.userInterface.messageBox(
                "FusionMCP failed to start. Details are in {}".format(LOG_FILE))


def stop(context):
    global _server, _thread, _event, _token, _port
    try:
        if _server:
            _server.shutdown()
            _server.server_close()
            _server = None
        _thread = None
        _token = None
        _port = None
        if _event:
            for h in _handlers:
                _event.remove(h)
            _handlers.clear()
            _app.unregisterCustomEvent(EVENT_ID)
            _event = None
        if CONN_FILE.exists():
            CONN_FILE.unlink()
        log.info("FusionMCP stopped")
    except Exception:  # noqa: BLE001
        log.error("FusionMCP stop error:\n%s", traceback.format_exc())
