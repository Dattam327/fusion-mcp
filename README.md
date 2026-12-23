# Fusion MCP

![tests](https://github.com/Dattam327/fusion-mcp/actions/workflows/tests.yml/badge.svg)

A Model Context Protocol server and Autodesk Fusion add-in that expose 24 CAD operations (sketch, extrude, revolve, fillet, inspect, export) as MCP tools. Any MCP client can build and check parts in a live Fusion design through a token-authenticated localhost bridge.

## How it works

```mermaid
flowchart LR
    C[MCP client] -- stdio --> S["fusion-mcp server<br/>server.py: 24 tools"]
    S -- "HTTP 127.0.0.1<br/>+ token" --> A["FusionMCP add-in<br/>HTTP thread"]
    subgraph Fusion
        A -- CustomEvent --> M["Fusion main thread<br/>ops.py"]
        M --> D[(Active design)]
    end
    M -- "result (mm)" --> A
```

Fusion's API is only safe on Fusion's main thread. The add-in runs a small local HTTP server, hands each request to the main thread through a Fusion `CustomEvent`, waits for the result and returns it. The MCP server is a thin translator: one `@mcp.tool()` per operation in `server.py`, each forwarding to a validated function in `ops.py`.

| Group | Tools |
|---|---|
| Document | `fusion_status`, `new_design`, `get_design_info` |
| Sketch | `create_sketch` (XY/XZ/YZ, offset, or a body face), `sketch_rectangle`, `sketch_circle`, `sketch_polygon`, `sketch_line`, `sketch_arc`, `get_sketch` |
| Features | `extrude` (new/join/cut/intersect, symmetric, through all), `revolve`, `cut_hole`, `fillet`, `chamfer`, `undo_last_feature` |
| Inspect | `list_edges`, `list_faces`, `get_body_properties` (volume, mass, bounding box, COM), `list_parameters`, `set_parameter` |
| Output | `export` (STEP, STL, F3D, IGES into `~/Documents/FusionMCP/exports/`), `screenshot` (viewport image returned to the client) |
| Escape hatch | `run_script` runs arbitrary Fusion Python (patterns, shells, lofts, joints, materials). Off by default. |

All lengths are millimetres; the add-in converts to Fusion's internal centimetres.

### Limits

| Limit | Value |
|---|---|
| Sizes (widths, diameters, distances, radii) | Finite and greater than 0, checked before Fusion is touched |
| `undo_last_feature` | 1 to 5 items per call |
| `screenshot` | 64 to 4096 px per side |
| `list_edges` / `list_faces` | 1 to 500 results |
| Request timeout | Clamped to 1 to 300 seconds |
| `export` | Only inside the exports folder; never replaces a file unless `overwrite=true` |
| `run_script` | Refused unless `FUSION_MCP_ALLOW_SCRIPTS=1` (see below) |

### Security

- **Local only.** The add-in listens on 127.0.0.1 and accepts only `Host: 127.0.0.1:<port>` or `localhost:<port>`, which blocks DNS-rebinding tricks.
- **Browsers are refused.** Any request with an `Origin` header gets a 403, even with a valid token.
- **Token auth on every request.** A fresh random token is made each start, compared in constant time, and stored only in `connection.json` (owner-only on Mac/Linux; your user profile on Windows). The file is deleted when the add-in stops.
- **Strict requests.** JSON only, 5 MB body cap, and every field type-checked. Every Fusion command checks its own inputs before running.
- **No leaks in errors.** Responses never echo the token, headers, request body, or Python tracebacks. Tracebacks go to `~/.fusion-mcp/addin.log` only.
- **`run_script` is off by default** (install step 4).
- **Exports are boxed in.** `..`, `~`, absolute paths elsewhere and links that point outside are refused.
- **Known limit:** if Fusion times out, the command can still finish later. Check with a screenshot before retrying.

## Results

- 120 unit and end-to-end tests pass without Fusion installed, on every push (GitHub Actions, Python 3.10 and 3.12).
- **These tests use a simulated Fusion API**, not Fusion itself. A stub `adsk` module in `tests/stubs/` stands in for it, and every file write goes to a temp folder. They prove the request path, auth and input validation, not that Fusion builds the right geometry.
- `test_e2e.py` drives a real MCP client against the real server and the real add-in HTTP layer, with only Fusion itself faked.
- `scripts/smoke_real_fusion.py` covers the geometry gap on a real Fusion install: it builds eight reference parts and checks each volume and bounding box against hand calculations, plus STEP/STL export and a fillet Fusion must refuse (see "Check against real Fusion" below). It cannot run in CI. On Fusion 2707.1.23 (macOS, December 2026) every geometry and export check passed (output below). That run sent the script's sequence of tool calls through the MCP tools and checked the returned values with the script's own check code, rather than launching the script from the command line. It also found two bugs in the script itself, since fixed: the parameter part picked the wrong parameter, and the refused-fillet check could pass without calling fillet. Both were then checked by hand in Fusion. The fixed script has not been rerun end to end yet.
- Used to generate the full [Virion v2](https://github.com/Dattam327/virion) AUV assembly. That build goes through `run_script` (one parametric Python build script run inside Fusion), not through the individual sketch and feature tools.

## Install and run

### 1. Add-in (inside Fusion)

1. Put the `addin/FusionMCP` folder somewhere permanent, like `Documents/FusionMCP`.
2. In Fusion press **Shift + S** (Utilities > Add-Ins > Scripts and Add-Ins).
3. On the **Add-Ins** tab click **+** and pick the `FusionMCP` folder.
4. Select **FusionMCP**, click **Run**, and tick **Run on Startup**.

On start it writes `~/.fusion-mcp/connection.json` (port and a random token). Logs go to `~/.fusion-mcp/addin.log`.

### 2. MCP server

Needs [uv](https://docs.astral.sh/uv/):

```
# Windows (PowerShell)
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"

# macOS
curl -LsSf https://astral.sh/uv/install.sh | sh
```

With Fusion open and the add-in running, check the connection. It prints your Fusion version:

```
uv --directory /path/to/fusion-mcp/mcp_server run fusion-mcp --check
```

### 3. Register it with an MCP client

Add a stdio server entry to the client's MCP config. Most clients use this `mcpServers` format (on Windows, JSON needs doubled backslashes in paths):

```json
{
  "mcpServers": {
    "fusion360": {
      "command": "uv",
      "args": ["--directory", "/path/to/fusion-mcp/mcp_server", "run", "fusion-mcp"]
    }
  }
}
```

Restart the client. If it reports `uv` not found, use the full path to the binary, like `C:\\Users\\<you>\\.local\\bin\\uv.exe`.

### 4. Optional: enable `run_script`

`run_script` executes any Python inside Fusion, which can read and write files on your machine. It stays off unless Fusion starts with `FUSION_MCP_ALLOW_SCRIPTS` set to exactly `1`.

| | Turn on | Turn off |
|---|---|---|
| Windows | `setx FUSION_MCP_ALLOW_SCRIPTS 1` | `setx FUSION_MCP_ALLOW_SCRIPTS 0` |
| macOS | `launchctl setenv FUSION_MCP_ALLOW_SCRIPTS 1` (until reboot) | `launchctl unsetenv FUSION_MCP_ALLOW_SCRIPTS` |

Fully restart Fusion after either change. `fusion_status` reports `scripts_enabled`.

### 5. Run the tests

```
uv --directory mcp_server run python -m unittest discover -s ../tests -v
```

Without uv, `python -m unittest discover -s tests -v` still runs the add-in tests and skips the bridge and end-to-end ones. pytest runs the same files unchanged.

### 6. Check against real Fusion

With Fusion open and the add-in running:

```
uv --directory mcp_server run python ../scripts/smoke_real_fusion.py
```

| Part | Expected volume | Expected bounding box |
|---|---|---|
| 60 x 40 x 8 mm plate, four 5.5 mm through holes at (±24, ±14) | 19200 − 4·π·2.75²·8 ≈ 18439.7 mm³ | 60 x 40 x 8 mm |
| 20 mm diameter x 30 mm rod | π·10²·30 ≈ 9424.8 mm³ | 20 x 20 x 30 mm |
| Stepped shaft, `revolve` about X: 20 dia x 20 mm then 12 dia x 20 mm | π·(10²·20 + 6²·20) ≈ 8545.1 mm³ | 40 x 20 x 20 mm |
| 30 x 20 x 10 mm block, 4 vertical edges `fillet` 3 mm | 6000 − 4·(1 − π/4)·3²·10 ≈ 5922.7 mm³ | 30 x 20 x 10 mm |
| Same block, 4 vertical edges `chamfer` 2 mm | 6000 − 4·(2·2/2)·10 = 5920 mm³ | 30 x 20 x 10 mm |
| Same block, 10 x 10 x 4 mm pocket (`extrude` cut from the top face) | 6000 − 400 = 5600 mm³ | 30 x 20 x 10 mm |
| Same block, `extrude` intersect with a 16 mm circle | π·8²·10 ≈ 2010.6 mm³ | 16 x 16 x 10 mm |
| Same block, extrude parameter changed 10 → 15 mm (`set_parameter`) | 30·20·15 = 9000 mm³ | 30 x 20 x 15 mm |

It also exports the plate as STEP (must be non-empty) and binary STL (size must be 84 + 50·n bytes), and asks for a 50 mm fillet on a fresh 30 x 20 x 10 mm block: Fusion must refuse it and the body's volume must not change. One part failing is reported and the rest still run.

Volumes must match within 0.1 % and box sizes within 0.01 mm. The script prints one line per check and exits non-zero if any fails. Each part is built in a new design.

Last result (Fusion 2707.1.23, macOS):

```
Fusion 2707.1.23
ERROR reparameterised: expected 1 model parameter, found 2
PASS  plate       volume_mm3             expected   18439.7346 got   18439.7346
PASS  plate       bbox_mm                expected       8.0000 got       8.0000
PASS  plate       bbox_mm                expected      40.0000 got      40.0000
PASS  plate       bbox_mm                expected      60.0000 got      60.0000
PASS  plate       step_bytes             expected       1.0000 got   14573.0000
PASS  plate       stl_triangles          expected       1.0000 got     588.0000
PASS  rod         volume_mm3             expected    9424.7780 got    9424.7780
PASS  rod         bbox_mm                expected      20.0000 got      20.0000
PASS  rod         bbox_mm                expected      20.0000 got      20.0000
PASS  rod         bbox_mm                expected      30.0000 got      30.0000
PASS  shaft       volume_mm3             expected    8545.1320 got    8545.1320
PASS  shaft       bbox_mm                expected      20.0000 got      20.0000
PASS  shaft       bbox_mm                expected      20.0000 got      20.0000
PASS  shaft       bbox_mm                expected      40.0000 got      40.0000
PASS  filleted    volume_mm3             expected    5922.7433 got    5922.7433
PASS  filleted    bbox_mm                expected      10.0000 got      10.0000
PASS  filleted    bbox_mm                expected      20.0000 got      20.0000
PASS  filleted    bbox_mm                expected      30.0000 got      30.0000
PASS  chamfered   volume_mm3             expected    5920.0000 got    5920.0000
PASS  chamfered   bbox_mm                expected      10.0000 got      10.0000
PASS  chamfered   bbox_mm                expected      20.0000 got      20.0000
PASS  chamfered   bbox_mm                expected      30.0000 got      30.0000
PASS  chamfered   bad_fillet_kept_volume expected    5920.0000 got    5920.0000
PASS  pocketed    volume_mm3             expected    5600.0000 got    5600.0000
PASS  pocketed    bbox_mm                expected      10.0000 got      10.0000
PASS  pocketed    bbox_mm                expected      20.0000 got      20.0000
PASS  pocketed    bbox_mm                expected      30.0000 got      30.0000
PASS  disc        volume_mm3             expected    2010.6193 got    2010.6193
PASS  disc        bbox_mm                expected      10.0000 got      10.0000
PASS  disc        bbox_mm                expected      16.0000 got      16.0000
PASS  disc        bbox_mm                expected      16.0000 got      16.0000
FAIL  reparameterised built_without_error    expected       1.0000 got       0.0000
31 of 32 checks passed
```

Both script bugs that run found are now fixed. By hand in the same session: setting the extrude distance parameter `d1` to 15 mm rebuilt the block to 9000.0 mm³ and 30 x 20 x 15 mm, as expected. A 50 mm fillet on a plain block was refused by Fusion (`ASM_BL_BLEND_TOO_BIG`) and the volume did not change. The refused-fillet check now runs on its own plain block.

A good first request once connected: a 60 x 40 x 8 mm plate with four M5 clearance holes 6 mm in from each corner, vertical edges filleted at 4 mm, exported as STEP, with the mass in 6061 aluminum.

### Environment variables

None of these are secrets. `.env.example` lists them with placeholders. Nothing loads a `.env` file automatically; set them in the environment of the process that reads them.

| Variable | Read by | Default | Purpose |
|---|---|---|---|
| `FUSION_MCP_ALLOW_SCRIPTS` | Add-in (Fusion) | off | `1` allows `run_script` |
| `FUSION_MCP_PORT` | Add-in (Fusion) | `0` (any free port) | Fixed local port, if you need one |
| `FUSION_MCP_CONN` | MCP server | `~/.fusion-mcp/connection.json` | Where to find the connection file |

The token itself is never an environment variable. The add-in makes a fresh one each start and keeps it only in `connection.json`.

## Troubleshooting

| Symptom | Fix |
|---|---|
| "Fusion add-in is not running" | Shift + S > Add-Ins > FusionMCP > Run |
| "Timed out waiting for Fusion" | A dialog is open in Fusion. Close it, then retry. |
| "No active Fusion design" | Switch to the DESIGN workspace or call `new_design`. |
| Cut does nothing | Sketch is on the far side. `extrude` and `cut_hole` retry a cut in the other direction on their own; for other operations pass `flip=true`. |
| Wrong edges filleted | Edge indices change after every feature. Call `list_edges` again first. |
| Changed add-in code | Stop and Run the add-in again in Shift + S. |
| "run_script is turned off" | Expected by default. See install step 4. |
| "... already exists. Pass overwrite=true" | Pick a new file name, or pass `overwrite=true`. |
| "connection.json ... invalid" or "as JSON" | Stop and Run the add-in again; it rewrites the file. |
| Unexpected error from Fusion | Full details are in `~/.fusion-mcp/addin.log`. |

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
scripts/
  smoke_real_fusion.py  geometry check against a real Fusion install
tests/
  stubs/adsk/           fake Fusion used only by tests
  test_smoke_script.py  expected values and pass/fail logic of the smoke script
  test_addin_http.py    add-in HTTP layer
  test_ops_validation.py  input validation, export folder, run_script switch
  test_bridge.py        connection file, bridge responses, MCP tool contract
  test_e2e.py           real MCP client -> server -> add-in -> fake Fusion
.env.example            environment variables (no secrets)
.gitignore
```

**Adding a tool:** write a function in `ops.py` that validates its inputs first, add it to `DISPATCH`, add a matching `@mcp.tool()` in `server.py` that calls `call("<function name>", {...})`, and add tests for the normal case plus at least two bad inputs.

Works with the MCP Python SDK 1.x and 2.x.

## License and trademarks

MIT, see `LICENSE`. Not affiliated with or endorsed by Autodesk. Autodesk and Fusion are trademarks of Autodesk, Inc.
