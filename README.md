# Fusion MCP

Lets Claude build, inspect, and export parts in a live Autodesk Fusion design.

```
Claude (Desktop or Code)  ──stdio──>  fusion-mcp server  ──HTTP 127.0.0.1 + token──>  FusionMCP add-in (inside Fusion)
```

Fusion's API only works on Fusion's main thread. The add-in runs a small local server, hands each request to the main thread through a Fusion CustomEvent, and sends the result back. The MCP server is a thin translator between Claude and that add-in.

---

## What Claude can do

| Group | Tools |
|---|---|
| **Document** | `fusion_status`, `new_design`, `get_design_info` |
| **Sketch** | `create_sketch` (XY/XZ/YZ, offset, or a body face), `sketch_rectangle`, `sketch_circle`, `sketch_polygon`, `sketch_line`, `sketch_arc`, `get_sketch` |
| **Features** | `extrude` (new/join/cut/intersect, symmetric, through all), `revolve`, `cut_hole`, `fillet`, `chamfer`, `undo_last_feature` |
| **Inspect** | `list_edges`, `list_faces`, `get_body_properties` (volume, mass, bounding box, COM), `list_parameters`, `set_parameter` |
| **Output** | `export` (STEP, STL, F3D, IGES into `~/Documents/FusionMCP/exports/`), `screenshot` (Claude sees the viewport) |
| **Escape hatch** | `run_script` runs any Fusion Python (patterns, shells, lofts, joints, materials). **Off by default.** |

All lengths are **millimetres**. The add-in converts to Fusion's internal centimetres.

### Built-in limits

| Limit | Value |
|---|---|
| Sizes (widths, diameters, distances, radii) | Finite and greater than 0, checked before Fusion is touched |
| `undo_last_feature` | 1 to 5 items per call |
| `screenshot` | 64 to 4096 px per side |
| `list_edges` / `list_faces` | 1 to 500 results |
| Request timeout | Clamped to 1 to 300 seconds |
| `export` | Only inside the exports folder; never replaces a file unless `overwrite=true` |
| `run_script` | Refused unless `FUSION_MCP_ALLOW_SCRIPTS=1` (see below) |

---

## Setup (about 10 minutes)

### 1. Install the add-in in Fusion

1. Put the `addin/FusionMCP` folder somewhere permanent, like `Documents\FusionMCP`.
2. In Fusion press **Shift + S** (Utilities → Add-Ins → Scripts and Add-Ins).
3. Open the **Add-Ins** tab, click the **+** icon, and pick the `FusionMCP` folder.
4. Select **FusionMCP**, click **Run**, and tick **Run on Startup**.

When it runs, it writes `~/.fusion-mcp/connection.json` (port and a random token). Logs go to `~/.fusion-mcp/addin.log`.

### 2. Install the MCP server

Install [uv](https://docs.astral.sh/uv/) if you don't have it:

- **Windows (PowerShell):** `powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"`
- **Mac:** `curl -LsSf https://astral.sh/uv/install.sh | sh`

Then check the connection (Fusion open, add-in running):

```
uv --directory C:\path\to\fusion-mcp\mcp_server run fusion-mcp --check
```

You should see your Fusion version printed.

### 3. Connect it to Claude

**Claude Desktop.** Open the config file:

- Windows: `%APPDATA%\Claude\claude_desktop_config.json`
- Mac: `~/Library/Application Support/Claude/claude_desktop_config.json`

Add this (JSON needs doubled backslashes on Windows):

```json
{
  "mcpServers": {
    "fusion360": {
      "command": "uv",
      "args": ["--directory", "C:\\path\\to\\fusion-mcp\\mcp_server", "run", "fusion-mcp"]
    }
  }
}
```

Fully quit and reopen Claude Desktop. If it says `uv` isn't found, use the full path, like `C:\\Users\\<you>\\.local\\bin\\uv.exe`.

**Claude Code:**

```
claude mcp add fusion360 -- uv --directory /path/to/fusion-mcp/mcp_server run fusion-mcp
```

### 4. Optional: turn on `run_script`

`run_script` lets Claude run any Python inside Fusion, which can read and write files on your computer. It stays off unless Fusion starts with `FUSION_MCP_ALLOW_SCRIPTS` set to exactly `1`.

| | Turn on | Turn off |
|---|---|---|
| **Windows** | `setx FUSION_MCP_ALLOW_SCRIPTS 1` | `setx FUSION_MCP_ALLOW_SCRIPTS 0` |
| **Mac** | `launchctl setenv FUSION_MCP_ALLOW_SCRIPTS 1` (lasts until reboot) | `launchctl unsetenv FUSION_MCP_ALLOW_SCRIPTS` |

Fully quit and reopen Fusion after either change. Ask Claude to run `fusion_status`; it reports `scripts_enabled`.

---

## Environment variables

None of these are secrets. `.env.example` lists them with placeholders. Nothing loads a `.env` file automatically; set them in the environment of the process that reads them.

| Variable | Read by | Default | Purpose |
|---|---|---|---|
| `FUSION_MCP_ALLOW_SCRIPTS` | Add-in (Fusion) | off | `1` allows `run_script` |
| `FUSION_MCP_PORT` | Add-in (Fusion) | `0` (any free port) | Fixed local port, if you need one |
| `FUSION_MCP_CONN` | MCP server | `~/.fusion-mcp/connection.json` | Where to find the connection file |

The token itself is never an environment variable. The add-in makes a fresh one each start and keeps it only in `connection.json`.

---

## Try it

> Make a 60 × 40 × 8 mm mounting plate with 4 M5 clearance holes 6 mm in from each corner, fillet the vertical edges at 4 mm, then show me a screenshot and the mass in 6061 aluminum.

Good habits to ask for:

- **"Screenshot after each step"** so Claude checks its own work.
- **"Use user parameters for the key dimensions"** so you can tweak the part by hand later.
- **"Export a STEP"** when you're done. It lands in `~/Documents/FusionMCP/exports/`.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| "Fusion add-in is not running" | Shift + S → Add-Ins → FusionMCP → Run |
| "Timed out waiting for Fusion" | A dialog is open in Fusion. Close it, then retry. |
| "No active Fusion design" | Switch to the DESIGN workspace or ask Claude to call `new_design`. |
| Cut does nothing | Sketch is on the far side. Claude retries cuts in the other direction on its own; for other operations ask it to use `flip`. |
| Wrong edges filleted | Edge indices change after every feature. Ask Claude to call `list_edges` again first. |
| Changed add-in code | Stop and Run the add-in again in Shift + S. |
| "run_script is turned off" | Expected by default. See setup step 4. |
| "... already exists. Pass overwrite=true" | Pick a new file name, or tell Claude it may overwrite. |
| "connection.json ... invalid" or "as JSON" | Stop and Run the add-in again; it rewrites the file. |
| Unexpected error from Fusion | Full details are in `~/.fusion-mcp/addin.log`. |

---

## Security notes

- **Local only.** The add-in listens on 127.0.0.1 and accepts only `Host: 127.0.0.1:<port>` or `localhost:<port>`, which blocks DNS-rebinding tricks.
- **Browsers are refused.** Any request with an `Origin` header gets a 403, even with a valid token.
- **Token auth on every request.** A fresh random token is made each start, compared in constant time, and stored only in `connection.json` (owner-only on Mac/Linux; your user profile on Windows). The file is deleted when the add-in stops.
- **Strict requests.** JSON only, 5 MB body cap, and every field type-checked. Every Fusion command checks its own inputs before running.
- **No leaks in errors.** Responses never echo the token, headers, request body, or Python tracebacks. Tracebacks go to `~/.fusion-mcp/addin.log` only.
- **`run_script` is off by default** (setup step 4).
- **Exports are boxed in.** `..`, `~`, absolute paths elsewhere and links that point outside are refused.
- **Known limit:** if Fusion times out, the command can still finish later. Check with a screenshot before asking Claude to retry.

---

## Verify locally

The tests never need Fusion. A fake `adsk` module in `tests/stubs/` stands in for it, and every file they write goes to a temp folder, never your real `~/.fusion-mcp` or `~/Documents`.

**Full suite (recommended).** Runs everything through the MCP server's own environment, so the `mcp` package is available:

```
uv --directory mcp_server run python -m unittest discover -s ../tests -v
```

**Without uv or `mcp`.** The add-in tests still run; bridge and end-to-end tests are skipped, not failed:

```
python -m unittest discover -s tests -v
```

| File | Covers |
|---|---|
| `test_addin_http.py` | Host, Origin and token checks, malformed requests, timeouts, no leaks |
| `test_ops_validation.py` | Input rules, export folder lock, `run_script` switch, undo cap |
| `test_bridge.py` | Connection-file checks, add-in replies, MCP tool contract |
| `test_e2e.py` | Real MCP client → real server → real add-in → fake Fusion, plus connection-file permissions |

Expect `OK` at the end. pytest also runs these unchanged (`python -m pytest tests -v`) if you prefer it.

**Real-Fusion smoke test.** With Fusion open and the add-in running:

```
uv --directory mcp_server run fusion-mcp --check
```

Then ask Claude for a simple part (the prompt under "Try it" works) and confirm the screenshot matches.

---

## Project layout

```
addin/FusionMCP/
  FusionMCP.py          add-in lifecycle, local HTTP server, request checks, main-thread hand-off
  ops.py                every Fusion operation with its input validation (mm in, mm out)
  FusionMCP.manifest
mcp_server/
  pyproject.toml
  src/fusion_mcp/
    server.py           MCP tool definitions
    bridge.py           HTTP client for the add-in, connection-file checks
tests/
  stubs/adsk/           fake Fusion used only by tests
  test_addin_http.py    add-in HTTP layer
  test_ops_validation.py  input validation, export folder, run_script switch
  test_bridge.py        connection file, bridge responses, MCP tool contract
.env.example            environment variables (no secrets)
.gitignore
```

**Adding a tool:** write a function in `ops.py` that validates its inputs first, add it to `DISPATCH`, add a matching `@mcp.tool()` in `server.py` that calls `call("<function name>", {...})`, and add tests for the normal case plus at least two bad inputs.

Works with the MCP Python SDK 1.x and 2.x.

---

## License and trademarks

MIT, see `LICENSE`. Not affiliated with or endorsed by Autodesk. Autodesk and Fusion are trademarks of Autodesk, Inc.
