# Getting started

Azahar MCP is an unofficial local tool for testing 3DS homebrew. Install Azahar
and Python 3.11 or newer. The demo uses a graphical session and Azahar 2127.0.1.
Set `AZAHAR_PATH` to your Azahar executable or macOS app bundle if the
automatic search cannot locate it.

## Install from a release

Download the wheel and smoke ZIP from [Releases](https://github.com/RigleGit/azahar-mcp/releases).
Compare their SHA-256 hashes to the accompanying `SHA256SUMS`. Install in its own
environment with uv, using the absolute path to the downloaded wheel:

```sh
uv tool install /absolute/path/azahar_mcp-1.0.0-py3-none-any.whl
azahar-mcp-run --help
```

Unzip the smoke bundle. The ROM and ELF must stay together.

```sh
cd /path/to/unpacked-smoke
azahar-mcp-run run smoke.3dsx native.yaml --mode live --log smoke.log --log-dir ./evidence
```

Expect exit 0 and a JSON verdict with five steps. The archive contains
`SMOKE_READY` and `SMOKE_A_RECEIVED`, plus the rendered PNG in the
session's `screenshots/` archive folder. The sandbox is deleted when the
run stops unless you pass `--keep-sandbox`. To exercise failure, copy `native.yaml`
and change `equals: 1` to `equals: 2`. The run should exit 1, report the actual
value of 1 at step 4 and still archive the app log.

## Connect a local MCP client

Use the executable installed from the same wheel. If your client launches it
with a different PATH, use its absolute path. To pass `AZAHAR_PATH` explicitly
to the server, configure the variable in the client's server environment.

Codex CLI:

```sh
codex mcp add azahar -- /absolute/path/to/azahar-mcp
codex mcp get azahar
```

Claude Code:

```sh
claude mcp add azahar -- /absolute/path/to/azahar-mcp
claude mcp get azahar
```

In a new client session, call `azahar_status`. It should report
`{"running": false}`. Then launch the bundled ROM with `sdmc_mode: isolated`
and `app_logs: ["smoke.log"]`, run the absolute path to `native.yaml`
with `mode: live`, and call `azahar_stop` even if the scenario fails.
`azahar_stop` archives the logs and deletes the sandbox; pass
`keep_sandbox: true` to keep it for inspection.
Use the CLI for a complete run with a machine-readable verdict and cleanup.

To install the agent skill, unpack the skill ZIP into your agent's skills
directory. The archive contains a single `azahar-mcp-testing/` directory.
Merge the instructions if you already have a customized skill with that name.

From a checkout, install the skill by copying it into your agent's skills
directory. For Codex, if you do not already have a customized copy:

```sh
mkdir -p ~/.agents/skills
cp -R skills/azahar-mcp-testing ~/.agents/skills/
```

### JSON configuration for a checkout

For a client that accepts a JSON configuration, this example runs the server from a source checkout.

```json
{
  "mcpServers": {
    "azahar": {
      "command": "uv",
      "args": [
        "--directory",
        "/path/to/azahar-mcp",
        "run",
        "azahar-mcp"
      ],
      "env": {
        "AZAHAR_PATH": "/path/to/Azahar.app_or_azahar_binary"
      }
    }
  }
}
```

Omit `AZAHAR_PATH` if Azahar is in a standard location. On macOS that is
`/Applications/Azahar.app`, `~/Applications/Azahar.app` or anywhere Spotlight
indexes. On Linux it is `azahar` or `azahar-qt` in `PATH`, the Flatpak
(`org.azahar_emu.Azahar`), or an `Azahar*.AppImage` in `~/Applications` or
`~/.local/bin`. On Windows it is `%LOCALAPPDATA%\Programs\Azahar\azahar.exe`,
`C:\Program Files\Azahar\azahar.exe` or a Scoop install.

## Compatibility

| Feature | Requirement | Verification |
|---|---|---|
| Run process, collect logs, run stdio MCP | Python 3.11+ and compatible Azahar install | End to end on macOS arm64 with Azahar 2127.0.1 and on Ubuntu 24.04 amd64 with Azahar 2127.1 in CI. On Windows only the Python tests run. |
| Native buttons, touch, Circle Pad | Azahar 2127 with RPC v2 | Native button dispatch verified with the bundled ROM on macOS and Linux. |
| RPC screen capture | RPC v2 and a renderer that supports screenshots | Real PNG verified on macOS with Azahar 2127.0.1 and on Linux with Azahar 2127.1 (Mesa software OpenGL). |
| Host window capture | macOS capture permission, Linux X11 plus `xdotool` and `maim` or ImageMagick, or Windows | macOS verified with both screen crops. |
| Mailbox and named memory reads | Debug ROM with its matching ELF. Mailbox input requires the header integration. | Mailbox and named memory verified with the bundled ROM on macOS and Linux. |
| Memory access with older Azahar | Compatible RPC v1 build | Wire protocol covered by a fixture. |
| GDB registers and backtrace | Launch with `enable_gdb: true` | Pause, registers and a symbolized backtrace verified on macOS with the bundled ROM. |

Run one RPC-enabled emulator at a time on the host. This release uses local
MCP stdio and expects an available GUI session for Azahar startup. Support for
a specific platform or backend depends on the installed Azahar build.

## Troubleshooting

| Symptom | Check |
|---|---|
| MCP tool is missing | Inspect the client entry and try the full path to the same installed executable. Confirm the client can call `azahar_status`. |
| Azahar executable missing | Set `AZAHAR_PATH` in the environment of the process launching MCP or the CLI. |
| No RPC reply | Confirm the intended emulator is running, wait for its boot marker and close any other RPC-enabled Azahar instance using UDP port 45987. |
| Mailbox missing or input does nothing | Keep the same-build ELF beside the ROM. Apply the header once per frame in the debug app. Use `native_input` on compatible Azahar builds to test without a mailbox. |
| Window capture fails | Check capture permission or X11 tools. On Azahar 2127, try `backend: rpc` with a supported renderer. |
| Assertion expected a log line | Pass the literal SDMC path with `--log` and inspect the archived application log. Existing copied log lines are excluded from live matching. |

See the [automation reference](automation.md) for YAML and evidence fields.

## Linux CI with a virtual display

The release workflow runs the installed wheel against Azahar 2127.1 on
Ubuntu 24.04. Xvfb supplies a display, Openbox manages the emulator window
and Mesa supplies software OpenGL. The runner checks the mailbox and native
RPC scenarios and state restoration, then checks that a deliberately wrong
memory assertion fails. GitHub Actions uploads the verdict, emulator and app logs,
and the verified RPC PNG as `azahar-linux-evidence`.

To reproduce locally on Ubuntu, install the display and runtime packages
listed in the [CI workflow](../.github/workflows/ci.yml). From the source
checkout, pass the Python executable in the environment containing the
installed wheel, the unpacked smoke ZIP and a fresh evidence directory:

```sh
bash scripts/run_linux_smoke.sh /path/to/venv/bin/python /path/to/smoke ./evidence
```

The script verifies a pinned official AppImage before extracting it.
Set `AZAHAR_PATH` to test a different local build.

On a machine without a USB bus, such as a CI virtual machine, `libusb_init`
fails and Azahar 2127.1 crashes in `libusb_exit()` when it closes, because the
GameCube adapter keeps an uninitialized libusb context. CI creates an empty
`/dev/bus/usb/001` before the smoke test so libusb starts as it does on a
desktop. Do the same if you run the smoke test in a container:

```bash
sudo mkdir -p /dev/bus/usb/001
```
