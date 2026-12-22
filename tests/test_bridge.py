"""Slice 3 tests: the MCP server's bridge to the add-in, and the server's tool contract.

Needs the `mcp` package (the MCP server's only dependency). Without it these tests
are skipped and the add-in tests still run.

    python -m unittest discover -s tests -v
"""

import asyncio
import json
import secrets
import shutil
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "mcp_server" / "src"))

try:
    import mcp  # noqa: F401
    HAVE_MCP = True
except ImportError:
    HAVE_MCP = False

if HAVE_MCP:
    from fusion_mcp import bridge, server

GOOD_TOKEN = secrets.token_urlsafe(32)  # made fresh each run, same shape as the add-in's


class _FakeAddin:
    """Tiny HTTP server standing in for the add-in. Each test sets .status and .body."""

    def __init__(self):
        outer = self
        self.status, self.body, self.last_headers, self.last_json = 200, b"{}", None, None

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                outer.last_headers = dict(self.headers)
                outer.last_json = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                self.send_response(outer.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(outer.body)))
                self.end_headers()
                self.wfile.write(outer.body)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@unittest.skipUnless(HAVE_MCP, "mcp package not installed")
class _ConnBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="fusion-mcp-bridge-test-"))
        self.conn_file = self.tmp / "connection.json"
        self._patch = mock.patch.object(bridge, "CONN_FILE", self.conn_file)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, obj=None, raw=None):
        if raw is not None:
            self.conn_file.write_bytes(raw)
        else:
            self.conn_file.write_text(json.dumps(obj))

    def fails(self, expect, secret=None):
        with self.assertRaises(bridge.FusionError) as ctx:
            bridge._conn()
        msg = str(ctx.exception)
        self.assertIn(expect, msg)
        if secret:
            self.assertNotIn(secret, msg)
        return msg


class ConnectionFileTests(_ConnBase):
    def test_valid_file(self):
        self.write({"port": 50123, "token": GOOD_TOKEN, "pid": 1})
        self.assertEqual(bridge._conn(), (50123, GOOD_TOKEN))

    def test_missing_file_says_add_in_not_running(self):
        self.fails("not running")

    def test_invalid_json_does_not_echo_contents(self):
        self.write(raw=b'{"port": 1, "token": "SECRETMARKER", oops')
        self.fails("as JSON", secret="SECRETMARKER")

    def test_invalid_utf8(self):
        self.write(raw=b"\xff\xfe\xfd")
        self.fails("as JSON")

    def test_not_an_object(self):
        self.write([50123, GOOD_TOKEN])
        self.fails("JSON object", secret=GOOD_TOKEN)

    def test_too_large(self):
        self.write(raw=b" " * (bridge.MAX_CONN_FILE_BYTES + 1))
        self.fails("too large")

    def test_bad_ports(self):
        for bad in [0, -1, 65536, "8080", True, None, 1.5]:
            with self.subTest(port=bad):
                self.write({"port": bad, "token": GOOD_TOKEN})
                self.fails("invalid port", secret=GOOD_TOKEN)

    def test_bad_tokens_never_echoed(self):
        for bad in [None, "", "short", 123, "has space" + "a" * 20,
                    "a" * 20 + "\r\nX-Evil: 1", "a" * 257, "ünïcode" + "a" * 20]:
            with self.subTest(token=repr(bad)[:30]):
                self.write({"port": 50123, "token": bad})
                msg = self.fails("invalid token")
                if isinstance(bad, str) and bad:
                    self.assertNotIn(bad, msg)


class CallTests(_ConnBase):
    def setUp(self):
        super().setUp()
        self.fake = _FakeAddin()
        self.write({"port": self.fake.port, "token": GOOD_TOKEN})

    def tearDown(self):
        self.fake.close()
        super().tearDown()

    def respond(self, status, obj=None, raw=None):
        self.fake.status = status
        self.fake.body = raw if raw is not None else json.dumps(obj).encode()

    def call_fails(self, expect):
        with self.assertRaises(bridge.FusionError) as ctx:
            bridge.call("ping", timeout=5)
        msg = str(ctx.exception)
        self.assertIn(expect, msg)
        self.assertNotIn(GOOD_TOKEN, msg)
        return msg

    def test_success_and_request_shape(self):
        self.respond(200, {"ok": True, "result": {"pong": 1}})
        self.assertEqual(bridge.call("export", {"format": "stl", "path": None, "overwrite": True}, timeout=5),
                         {"pong": 1})
        h = {k.lower(): v for k, v in self.fake.last_headers.items()}
        self.assertEqual(h["authorization"], "Bearer " + GOOD_TOKEN)
        self.assertEqual(h["content-type"], "application/json")
        self.assertEqual(h["host"], "127.0.0.1:{}".format(self.fake.port))
        self.assertNotIn("origin", h)
        self.assertEqual(self.fake.last_json["params"], {"format": "stl", "overwrite": True},
                         "None params are dropped; False/True are kept")

    def test_error_message_passes_through(self):
        self.respond(200, {"ok": False, "error": {"message": "No target body found"}})
        self.call_fails("No target body found")

    def test_error_without_message(self):
        self.respond(200, {"ok": False})
        self.call_fails("unknown error")

    def test_non_json_response(self):
        self.respond(200, raw=b"<html>proxy page</html>")
        self.call_fails("not JSON")

    def test_wrong_shapes(self):
        for body in ([1, 2], {"result": 1}, {"ok": "yes", "result": 1}, {"ok": True}):
            with self.subTest(body=body):
                self.respond(200, body)
                self.call_fails("unexpected response shape")

    def test_http_error_with_json_body(self):
        self.respond(401, {"ok": False, "error": {"message": "unauthorized"}})
        self.call_fails("unauthorized")

    def test_http_error_with_garbage_body(self):
        self.respond(500, raw=b"Internal Server Error")
        self.call_fails("HTTP 500")

    def test_oversized_response(self):
        self.respond(200, {"ok": True, "result": "x" * 2000})
        with mock.patch.object(bridge, "MAX_RESPONSE_BYTES", 1000):
            self.call_fails("larger than")

    def test_unreachable_add_in(self):
        self.fake.close()
        self.call_fails("Could not reach")
        self.fake = _FakeAddin()  # so tearDown has something to close

    def test_fusion_error_is_tool_error(self):
        # The SDK only shows a tool's own message to the client for ToolError subclasses.
        self.assertTrue(issubclass(bridge.FusionError, bridge.ToolError))


@unittest.skipUnless(HAVE_MCP, "mcp package not installed")
class ServerContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}

    def schema(self, name):
        t = self.tools[name]
        return getattr(t, "inputSchema", None) or getattr(t, "input_schema", None)

    def test_export_exposes_overwrite_defaulting_false(self):
        props = self.schema("export")["properties"]
        self.assertIn("overwrite", props)
        self.assertIs(props["overwrite"].get("default"), False)
        self.assertIn("exports", self.tools["export"].description)

    def test_export_forwards_overwrite(self):
        with mock.patch.object(server, "call", return_value={"path": "x"}) as fake_call:
            server.export(format="stl", path="part", overwrite=True)
        op, params = fake_call.call_args[0]
        self.assertEqual(op, "export")
        self.assertIs(params["overwrite"], True)

    def test_run_script_description_says_off_by_default(self):
        self.assertIn("FUSION_MCP_ALLOW_SCRIPTS", self.tools["run_script"].description)

    def test_instructions_mention_limits(self):
        for phrase in ("FUSION_MCP_ALLOW_SCRIPTS", "overwrite", "at most 5"):
            self.assertIn(phrase, server.INSTRUCTIONS)


if __name__ == "__main__":
    unittest.main(verbosity=2)
