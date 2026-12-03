"""Slice 4 tests: the whole chain, plus the connection-file permission fix.

    MCP client --stdio--> real fusion-mcp server (subprocess)
                --HTTP 127.0.0.1 + token--> real add-in (this process)
                --CustomEvent--> fake Fusion main thread (tests/stubs/adsk) --> ops.py

Only Fusion itself is fake. Everything this test writes goes to a temp folder;
it never touches your real ~/.fusion-mcp or ~/Documents.

Needs the `mcp` package for the end-to-end part (skipped without it). Run with:
    python -m unittest discover -s tests -v
"""

import asyncio
import base64
import contextlib
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
for p in (str(REPO / "tests" / "stubs"), str(REPO / "addin")):
    if p not in sys.path:
        sys.path.insert(0, p)

import adsk.core  # noqa: E402  (the stub)
from FusionMCP import FusionMCP as addin  # noqa: E402
from FusionMCP import ops  # noqa: E402

try:
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, get_default_environment, stdio_client
    HAVE_MCP = True
except ImportError:
    HAVE_MCP = False

# 1x1 transparent PNG, standing in for a viewport capture.
TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")
EXPECTED_TOOLS = 24

_tmp = None
_patches = []


def _redirect_addin_paths():
    """Point every path the add-in and ops write to at a fresh temp folder."""
    global _tmp
    _tmp = Path(tempfile.mkdtemp(prefix="fusion-mcp-e2e-"))
    cfg = _tmp / ".fusion-mcp"
    for target, attr, value in [
        (addin, "CONFIG_DIR", cfg),
        (addin, "CONN_FILE", cfg / "connection.json"),
        (addin, "LOG_FILE", cfg / "addin.log"),
        (ops, "EXPORT_DIR", _tmp / "exports"),
    ]:
        p = mock.patch.object(target, attr, value)
        p.start()
        _patches.append(p)


def setUpModule():
    _redirect_addin_paths()


def tearDownModule():
    for p in reversed(_patches):
        p.stop()
    _patches.clear()
    shutil.rmtree(_tmp, ignore_errors=True)


# ------------------------------------------------------------------ permission fix

@unittest.skipUnless(os.name == "posix", "file mode bits only apply on Mac/Linux")
class ConnectionFilePermissionTests(unittest.TestCase):
    def setUp(self):
        self._old_token = addin._token
        addin._token = "test-token-" + os.urandom(8).hex()
        addin.CONFIG_DIR.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        addin._token = self._old_token
        if addin.CONN_FILE.is_symlink() or addin.CONN_FILE.exists():
            addin.CONN_FILE.unlink()

    def mode(self, path):
        return stat.S_IMODE(os.lstat(path).st_mode)

    def test_loose_existing_file_is_replaced_with_0600(self):
        addin.CONN_FILE.write_text("stale")
        os.chmod(addin.CONN_FILE, 0o644)
        addin._write_conn_file(4321)
        self.assertEqual(self.mode(addin.CONN_FILE), 0o600)
        self.assertEqual(json.loads(addin.CONN_FILE.read_text())["port"], 4321)

    def test_world_writable_existing_file_is_replaced(self):
        addin.CONN_FILE.write_text("stale")
        os.chmod(addin.CONN_FILE, 0o666)
        addin._write_conn_file(4321)
        self.assertEqual(self.mode(addin.CONN_FILE), 0o600)

    def test_planted_symlink_is_replaced_not_followed(self):
        victim = _tmp / "victim.txt"
        victim.write_text("do not touch")
        addin.CONN_FILE.symlink_to(victim)
        addin._write_conn_file(4321)
        self.assertFalse(addin.CONN_FILE.is_symlink())
        self.assertEqual(victim.read_text(), "do not touch")
        self.assertEqual(self.mode(addin.CONN_FILE), 0o600)

    def test_config_dir_tightened_to_0700(self):
        os.chmod(addin.CONFIG_DIR, 0o755)
        addin._write_conn_file(4321)
        self.assertEqual(self.mode(addin.CONFIG_DIR), 0o700)

    def test_no_temp_files_left_behind(self):
        addin._write_conn_file(4321)
        leftovers = [p.name for p in addin.CONFIG_DIR.iterdir() if p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_failed_write_cleans_up_and_keeps_old_file(self):
        addin._write_conn_file(1111)
        with mock.patch.object(addin.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                addin._write_conn_file(2222)
        self.assertEqual(json.loads(addin.CONN_FILE.read_text())["port"], 1111)
        self.assertEqual([p for p in addin.CONFIG_DIR.iterdir() if p.name.endswith(".tmp")], [])


# ------------------------------------------------------------------ end to end

def _fake_screenshot(view="iso", width=1280, height=800):
    return {"png_base64": base64.b64encode(TINY_PNG).decode(), "view": view}


@unittest.skipUnless(HAVE_MCP, "mcp package not installed")
class EndToEndTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        adsk.core.Application.get().paused = False
        cls._dispatch = mock.patch.dict(ops.DISPATCH, {"screenshot": _fake_screenshot})
        cls._dispatch.start()
        addin.run(None)
        if addin._server is None:
            raise RuntimeError("add-in failed to start; see {}".format(addin.LOG_FILE))
        cls.token = json.loads(addin.CONN_FILE.read_text())["token"]

    @classmethod
    def tearDownClass(cls):
        addin.stop(None)
        cls._dispatch.stop()
        adsk.core.Application.get().paused = False

    def setUp(self):
        adsk.core.Application.get().paused = False

    # -- helpers

    @contextlib.asynccontextmanager
    async def session(self):
        env = dict(get_default_environment())
        env.update({
            "PYTHONPATH": str(REPO / "mcp_server" / "src"),
            "FUSION_MCP_CONN": str(addin.CONN_FILE),
        })
        params = StdioServerParameters(command=sys.executable, args=["-m", "fusion_mcp"], env=env)
        with open(os.devnull, "w") as errlog:
            async with stdio_client(params, errlog=errlog) as streams:
                async with ClientSession(streams[0], streams[1]) as s:
                    await s.initialize()
                    yield s

    def run_calls(self, *calls):
        """Run (tool, args) pairs in one MCP session. Returns the results in order."""
        async def go():
            out = []
            async with self.session() as s:
                for name, args in calls:
                    out.append(await s.call_tool(name, args))
            return out
        return asyncio.run(go())

    def text(self, result):
        return "\n".join(getattr(c, "text", "") for c in result.content)

    def is_error(self, result):
        return getattr(result, "is_error", None) or getattr(result, "isError", False)

    def assertToolOk(self, result):
        self.assertFalse(self.is_error(result), self.text(result))
        self.assertNotIn(self.token, self.text(result))

    def assertToolError(self, result, expect):
        self.assertTrue(self.is_error(result), "expected an error, got: " + self.text(result))
        self.assertIn(expect, self.text(result))
        self.assertNotIn(self.token, self.text(result))
        self.assertNotIn("Traceback", self.text(result))

    # -- happy paths

    def test_lists_all_tools(self):
        async def go():
            async with self.session() as s:
                return (await s.list_tools()).tools
        tools = asyncio.run(go())
        self.assertEqual(len(tools), EXPECTED_TOOLS, sorted(t.name for t in tools))

    def test_status_reaches_fake_fusion(self):
        (r,) = self.run_calls(("fusion_status", {}))
        self.assertToolOk(r)
        self.assertIn("0.0.0-stub", self.text(r))
        self.assertIn("scripts_enabled", self.text(r))

    def test_screenshot_comes_back_as_image(self):
        (r,) = self.run_calls(("screenshot", {"view": "top"}))
        self.assertFalse(self.is_error(r))
        self.assertEqual(r.content[0].type, "image")
        self.assertEqual(base64.b64decode(r.content[0].data), TINY_PNG)

    def test_run_script_when_enabled(self):
        with mock.patch.dict(os.environ, {ops.ALLOW_SCRIPTS_ENV: "1"}):
            (r,) = self.run_calls(("run_script", {"code": "print('hi')\nresult = {'sum': 2 + 3}"}))
        self.assertToolOk(r)
        self.assertIn("hi", self.text(r))
        self.assertIn("5", self.text(r))

    # -- failures crossing the whole chain

    def test_no_design_error_is_readable(self):
        (r,) = self.run_calls(("get_design_info", {}))
        self.assertToolError(r, "No active Fusion design")

    def test_run_script_off_by_default(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(ops.ALLOW_SCRIPTS_ENV, None)
            (r,) = self.run_calls(("run_script", {"code": "result = 1"}))
        self.assertToolError(r, "turned off")

    def test_add_in_validation_reaches_claude(self):
        r1, r2, r3 = self.run_calls(
            ("sketch_circle", {"sketch": "S", "cx_mm": 0, "cy_mm": 0, "diameter_mm": 0}),
            ("undo_last_feature", {"count": 6}),
            ("export", {"path": "../escape"}),
        )
        self.assertToolError(r1, "greater than 0")
        self.assertToolError(r2, "between 1 and 5")
        self.assertToolError(r3, "may not contain")
        self.assertFalse((_tmp / "escape.step").exists())

    def test_mcp_schema_rejects_bad_enum_before_add_in(self):
        (r,) = self.run_calls(("extrude", {"sketch": "S", "distance_mm": 5, "operation": "explode"}))
        self.assertTrue(self.is_error(r))

    def test_blocked_fusion_times_out_cleanly(self):
        adsk.core.Application.get().paused = True
        with mock.patch.dict(os.environ, {ops.ALLOW_SCRIPTS_ENV: "1"}):
            (r,) = self.run_calls(("run_script", {"code": "result = 1", "timeout_s": 1}))
        self.assertToolError(r, "Timed out")
        self.assertEqual(addin._jobs, {})

    def test_zz_add_in_stopped_gives_friendly_error(self):
        # Named zz so it runs last in this class; tearDownClass's stop() is safe to repeat.
        addin.stop(None)
        (r,) = self.run_calls(("fusion_status", {}))
        self.assertToolError(r, "not running")


if __name__ == "__main__":
    unittest.main(verbosity=2)
