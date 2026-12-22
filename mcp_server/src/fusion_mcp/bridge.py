"""Talks to the FusionMCP add-in running inside Fusion.

Error messages raised here never contain the token or the raw contents of the
connection file.
"""

import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path

CONN_FILE = Path(os.environ.get("FUSION_MCP_CONN", str(Path.home() / ".fusion-mcp" / "connection.json")))
MAX_CONN_FILE_BYTES = 4096
MAX_RESPONSE_BYTES = 64 * 1024 * 1024  # a 4096 x 4096 screenshot fits comfortably
# The add-in makes tokens with secrets.token_urlsafe(32): URL-safe base64, 43 chars.
_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{16,256}")

# Never route localhost traffic through a system proxy.
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


try:  # mcp SDK 2.x
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:  # mcp SDK 1.x
    from mcp.server.fastmcp.exceptions import ToolError


class FusionError(ToolError):
    """Raised for anything Fusion or the add-in reports. Subclassing ToolError makes the
    MCP SDK pass the message through to the client instead of hiding it."""


def _conn():
    if not CONN_FILE.exists():
        raise FusionError(
            "Fusion add-in is not running (no {}). Open Fusion, press Shift+S, "
            "go to the Add-Ins tab, select FusionMCP and click Run.".format(CONN_FILE)
        )
    restart = " Restart the FusionMCP add-in (Shift+S > Add-Ins) to rewrite it."
    try:
        if CONN_FILE.stat().st_size > MAX_CONN_FILE_BYTES:
            raise FusionError("{} is too large to be a connection file.{}".format(CONN_FILE, restart))
        data = json.loads(CONN_FILE.read_text(encoding="utf-8"))
    except FusionError:
        raise
    except (OSError, ValueError):  # unreadable, bad UTF-8, or bad JSON; details withheld on purpose
        raise FusionError("Could not read {} as JSON.{}".format(CONN_FILE, restart))
    if not isinstance(data, dict):
        raise FusionError("{} is malformed (expected a JSON object).{}".format(CONN_FILE, restart))
    port, token = data.get("port"), data.get("token")
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise FusionError("{} has an invalid port.{}".format(CONN_FILE, restart))
    if not isinstance(token, str) or not _TOKEN_RE.fullmatch(token):
        raise FusionError("{} has an invalid token.{}".format(CONN_FILE, restart))
    return port, token


def _read_capped(stream):
    data = stream.read(MAX_RESPONSE_BYTES + 1)
    if len(data) > MAX_RESPONSE_BYTES:
        raise FusionError("Add-in response was larger than {} bytes".format(MAX_RESPONSE_BYTES))
    return data


def _decode(data):
    try:
        payload = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise FusionError("Add-in returned a response that is not JSON")
    if not isinstance(payload, dict) or not isinstance(payload.get("ok"), bool):
        raise FusionError("Add-in returned an unexpected response shape")
    return payload


def call(op, params=None, timeout=120):
    port, token = _conn()
    params = {k: v for k, v in (params or {}).items() if v is not None}
    body = json.dumps({"op": op, "params": params, "timeout": timeout}).encode("utf-8")
    req = urllib.request.Request(
        "http://127.0.0.1:{}/call".format(port),
        data=body,
        method="POST",
        headers={"Content-Type": "application/json", "Authorization": "Bearer {}".format(token)},
    )
    try:
        with _opener.open(req, timeout=timeout + 10) as resp:
            payload = _decode(_read_capped(resp))
    except urllib.error.HTTPError as e:
        try:
            payload = _decode(_read_capped(e))
        except FusionError:
            raise FusionError("Add-in returned HTTP {}".format(e.code))
    except (urllib.error.URLError, ConnectionError, TimeoutError) as e:
        raise FusionError(
            "Could not reach the Fusion add-in on port {} ({}). Fusion may be closed, or the add-in "
            "stopped. Restart the FusionMCP add-in (Shift+S > Add-Ins).".format(port, e)
        )
    if not payload["ok"]:
        err = payload.get("error")
        msg = err.get("message") if isinstance(err, dict) else None
        raise FusionError(msg if isinstance(msg, str) and msg else "Fusion reported an unknown error")
    if "result" not in payload:
        raise FusionError("Add-in returned an unexpected response shape")
    return payload["result"]
