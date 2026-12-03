"""Slice 1 tests: the add-in's HTTP layer, run against a fake Fusion (tests/stubs/adsk).

Written with stdlib unittest so they run with no extra install:
    python -m unittest discover -s tests -v
pytest also collects them unchanged:
    python -m pytest tests -v
"""

import http.client
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

# Isolate everything the add-in writes (connection file, log) in a temp home.
# Must happen before the add-in is imported, since it reads Path.home() at import.
_TMP_HOME = tempfile.mkdtemp(prefix="fusion-mcp-test-")
os.environ["HOME"] = _TMP_HOME
os.environ["USERPROFILE"] = _TMP_HOME
os.environ.pop("FUSION_MCP_PORT", None)
sys.path[:0] = [str(REPO / "tests" / "stubs"), str(REPO / "addin")]

import adsk.core  # noqa: E402  (the stub)
from FusionMCP import FusionMCP as addin  # noqa: E402
from FusionMCP import ops  # noqa: E402

TEST_OP = "_test_raise"
SECRET_PATH = "C:\\Users\\someone\\private\\file.py"


def _raise_internal():
    raise ValueError("boom")


def setUpModule():
    ops.DISPATCH[TEST_OP] = _raise_internal
    addin.run(None)
    if addin._server is None:
        raise RuntimeError("add-in failed to start: {}".format(
            adsk.core.Application.get().userInterface.messages))


def tearDownModule():
    addin.stop(None)
    ops.DISPATCH.pop(TEST_OP, None)
    shutil.rmtree(_TMP_HOME, ignore_errors=True)


class _Client:
    """Raw http.client so tests control every header, including Host."""

    def __init__(self):
        conn = json.loads(addin.CONN_FILE.read_text())
        self.port = conn["port"]
        self.token = conn["token"]

    def request(self, method, path, body=None, headers=None, raw_body=None, auto_length=True):
        headers = dict(headers or {})
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            data = raw_body if raw_body is not None else (
                json.dumps(body).encode() if body is not None else None)
            if auto_length:
                conn.request(method, path, body=data, headers=headers)
            else:
                # Send without Content-Length.
                conn.putrequest(method, path, skip_host="Host" in headers, skip_accept_encoding=True)
                for k, v in headers.items():
                    conn.putheader(k, v)
                conn.endheaders(data)
            resp = conn.getresponse()
            text = resp.read().decode()
            return resp.status, json.loads(text), text
        finally:
            conn.close()

    def auth(self, **extra):
        h = {"Authorization": "Bearer " + self.token, "Content-Type": "application/json"}
        h.update(extra)
        return h

    def call(self, op, params=None, timeout=None, headers=None):
        body = {"op": op, "params": params or {}}
        if timeout is not None:
            body["timeout"] = timeout
        return self.request("POST", "/call", body=body, headers=headers or self.auth())


class AddinHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = _Client()

    def setUp(self):
        adsk.core.Application.get().paused = False

    def assertNoLeak(self, text):
        """No response may contain the token or a Python traceback."""
        self.assertNotIn(self.c.token, text)
        self.assertNotIn("Traceback", text)
        self.assertNotIn('File "', text)

    # ---------------------------------------------------------- happy path

    def test_ping_round_trips_through_main_thread(self):
        status, body, text = self.c.call("ping")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["result"]["fusion_version"], "0.0.0-stub")
        self.assertNoLeak(text)

    def test_health_with_token(self):
        status, body, _ = self.c.request("GET", "/health", headers=self.c.auth())
        self.assertEqual(status, 200)
        self.assertIn("ping", body["result"]["ops"])

    def test_localhost_host_header_accepted(self):
        status, _, _ = self.c.call("ping", headers=self.c.auth(Host="localhost:{}".format(self.c.port)))
        self.assertEqual(status, 200)

    def test_charset_in_content_type_accepted(self):
        status, _, _ = self.c.call("ping", headers=self.c.auth(**{"Content-Type": "application/json; charset=utf-8"}))
        self.assertEqual(status, 200)

    # ---------------------------------------------------------- authentication

    def test_missing_token_401(self):
        status, body, text = self.c.call("ping", headers={"Content-Type": "application/json"})
        self.assertEqual(status, 401)
        self.assertEqual(body["error"]["message"], "unauthorized")
        self.assertNoLeak(text)

    def test_wrong_token_401_and_not_echoed(self):
        wrong = "Bearer not-the-token-xyz"
        status, _, text = self.c.call("ping", headers=self.c.auth(Authorization=wrong))
        self.assertEqual(status, 401)
        self.assertNotIn("not-the-token-xyz", text)
        self.assertNoLeak(text)

    def test_token_without_bearer_prefix_401(self):
        status, _, _ = self.c.call("ping", headers=self.c.auth(Authorization=self.c.token))
        self.assertEqual(status, 401)

    def test_health_without_token_401(self):
        status, _, _ = self.c.request("GET", "/health")
        self.assertEqual(status, 401)

    # ---------------------------------------------------------- browser / rebinding defenses

    def test_browser_origin_403_even_with_valid_token(self):
        status, _, text = self.c.call("ping", headers=self.c.auth(Origin="https://evil.example"))
        self.assertEqual(status, 403)
        self.assertNoLeak(text)

    def test_null_origin_403(self):
        status, _, _ = self.c.call("ping", headers=self.c.auth(Origin="null"))
        self.assertEqual(status, 403)

    def test_rebinding_host_403_even_with_valid_token(self):
        status, _, _ = self.c.call("ping", headers=self.c.auth(Host="evil.example:{}".format(self.c.port)))
        self.assertEqual(status, 403)

    def test_host_with_wrong_port_403(self):
        status, _, _ = self.c.call("ping", headers=self.c.auth(Host="127.0.0.1:1"))
        self.assertEqual(status, 403)

    def test_missing_host_403(self):
        body = json.dumps({"op": "ping"}).encode()
        conn = http.client.HTTPConnection("127.0.0.1", self.c.port, timeout=15)
        try:
            conn.putrequest("POST", "/call", skip_host=True, skip_accept_encoding=True)
            for k, v in self.c.auth().items():
                conn.putheader(k, v)
            conn.putheader("Content-Length", str(len(body)))
            conn.endheaders(body)
            self.assertEqual(conn.getresponse().status, 403)
        finally:
            conn.close()

    # ---------------------------------------------------------- malformed requests

    def test_wrong_path_404(self):
        status, _, _ = self.c.request("POST", "/admin", body={"op": "ping"}, headers=self.c.auth())
        self.assertEqual(status, 404)

    def test_wrong_content_type_415(self):
        status, _, _ = self.c.call("ping", headers=self.c.auth(**{"Content-Type": "text/plain"}))
        self.assertEqual(status, 415)

    def test_missing_content_length_411(self):
        status, _, _ = self.c.request("POST", "/call", raw_body=b"", headers=self.c.auth(), auto_length=False)
        self.assertEqual(status, 411)

    def test_non_numeric_content_length_400(self):
        status, _, _ = self.c.request("POST", "/call", raw_body=b"{}", auto_length=False,
                                      headers=self.c.auth(**{"Content-Length": "abc"}))
        self.assertEqual(status, 400)

    def test_oversized_body_413_without_reading_it(self):
        # Declares 6 MB but sends 2 bytes; the server must refuse on the header alone.
        status, _, _ = self.c.request("POST", "/call", raw_body=b"{}", auto_length=False,
                                      headers=self.c.auth(**{"Content-Length": str(6 * 1024 * 1024)}))
        self.assertEqual(status, 413)

    def test_malformed_json_400_without_echoing_body(self):
        marker = b'{"op": "ping", SECRETMARKER'
        status, body, text = self.c.request("POST", "/call", raw_body=marker, headers=self.c.auth())
        self.assertEqual(status, 400)
        self.assertNotIn("SECRETMARKER", text)
        self.assertNoLeak(text)

    def test_invalid_utf8_400(self):
        status, _, _ = self.c.request("POST", "/call", raw_body=b"\xff\xfe\x00", headers=self.c.auth())
        self.assertEqual(status, 400)

    def test_body_not_object_400(self):
        status, body, _ = self.c.request("POST", "/call", body=["ping"], headers=self.c.auth())
        self.assertEqual(status, 400)
        self.assertIn("JSON object", body["error"]["message"])

    def test_op_not_string_400(self):
        status, _, _ = self.c.request("POST", "/call", body={"op": 42}, headers=self.c.auth())
        self.assertEqual(status, 400)

    def test_params_not_object_400(self):
        status, body, _ = self.c.request("POST", "/call", body={"op": "ping", "params": [1, 2]}, headers=self.c.auth())
        self.assertEqual(status, 400)
        self.assertIn("params", body["error"]["message"])

    def test_unknown_op_404_without_echo(self):
        status, _, text = self.c.call("delete_everything_<script>")
        self.assertEqual(status, 404)
        self.assertNotIn("<script>", text)

    def test_unexpected_params_rejected_cleanly(self):
        status, body, text = self.c.call("ping", params={"bogus": 1})
        self.assertEqual(status, 200)
        self.assertFalse(body["ok"])
        self.assertIn("Bad parameters", body["error"]["message"])
        self.assertNoLeak(text)

    # ---------------------------------------------------------- timeout field

    def test_timeout_rejects_non_finite_and_non_numbers(self):
        # json.dumps writes NaN/Infinity tokens, which Python's json.loads accepts.
        for bad in [float("nan"), float("inf"), float("-inf"), "10", True, [5]]:
            with self.subTest(timeout=bad):
                status, body, _ = self.c.call("ping", timeout=bad)
                self.assertEqual(status, 400)
                self.assertIn("timeout", body["error"]["message"])

    def test_parse_timeout_clamps(self):
        self.assertEqual(addin._parse_timeout(None), addin.DEFAULT_TIMEOUT)
        self.assertEqual(addin._parse_timeout(-5), addin.MIN_TIMEOUT)
        self.assertEqual(addin._parse_timeout(0), addin.MIN_TIMEOUT)
        self.assertEqual(addin._parse_timeout(10 ** 9), addin.MAX_TIMEOUT)
        self.assertEqual(addin._parse_timeout(30), 30.0)

    def test_negative_timeout_is_clamped_not_instant(self):
        adsk.core.Application.get().paused = True
        start = time.monotonic()
        status, body, _ = self.c.call("ping", timeout=-100)
        elapsed = time.monotonic() - start
        self.assertEqual(status, 200)
        self.assertFalse(body["ok"])
        self.assertIn("Timed out", body["error"]["message"])
        self.assertGreaterEqual(elapsed, addin.MIN_TIMEOUT * 0.9)

    # ---------------------------------------------------------- main thread failures

    def test_blocked_main_thread_times_out_and_cleans_up(self):
        adsk.core.Application.get().paused = True
        status, body, _ = self.c.call("ping", timeout=1)
        self.assertEqual(status, 200)
        self.assertFalse(body["ok"])
        self.assertIn("Timed out", body["error"]["message"])
        self.assertEqual(addin._jobs, {}, "timed-out job must not linger")

    def test_server_recovers_after_timeout(self):
        adsk.core.Application.get().paused = True
        self.c.call("ping", timeout=1)
        adsk.core.Application.get().paused = False
        status, body, _ = self.c.call("ping")
        self.assertTrue(body["ok"])

    def test_internal_error_hides_traceback_but_logs_it(self):
        status, body, text = self.c.call(TEST_OP)
        self.assertEqual(status, 200)
        self.assertFalse(body["ok"])
        self.assertIn("ValueError", body["error"]["message"])
        self.assertNotIn("traceback", body["error"])
        self.assertNoLeak(text)
        for h in addin.log.handlers:
            h.flush()
        self.assertIn("Traceback", addin.LOG_FILE.read_text())

    def test_log_never_contains_token(self):
        self.c.call("ping")
        self.c.call("ping", headers=self.c.auth(Authorization="Bearer wrong"))
        for h in addin.log.handlers:
            h.flush()
        self.assertNotIn(self.c.token, addin.LOG_FILE.read_text())


class ConnectionFileTests(unittest.TestCase):
    def test_conn_file_matches_bound_port_and_is_private(self):
        conn = json.loads(addin.CONN_FILE.read_text())
        self.assertEqual(conn["port"], addin._port)
        self.assertGreaterEqual(len(conn["token"]), 40)
        if os.name == "posix":
            self.assertEqual(addin.CONN_FILE.stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main(verbosity=2)
