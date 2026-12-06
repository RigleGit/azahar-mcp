# azahar-mcp

[![Python versions](https://img.shields.io/badge/Python-3.11%2B-3776AB)](pyproject.toml)
[![MIT license](https://img.shields.io/badge/license-MIT-3DA639)](LICENSE)

Test your Nintendo 3DS homebrew in [Azahar](https://github.com/azahar-emu/azahar) from Codex, Claude Code or another MCP client. Launch your own `.3dsx` or attach to a running emulator, send input, and inspect the game through screenshots, logs and memory. Run the same checks from a YAML scenario when you need to repeat them in CI.

[Installation](docs/getting-started.md) · [Step-by-step guide](docs/guide.md) · [YAML scenarios](docs/automation.md) · [MCP tools](docs/mcp-tools.md) · [Agent skill](skills/azahar-mcp-testing/SKILL.md)

## Connect an MCP client

Run the command for your client, using the absolute path to your checkout.

```sh
codex mcp add azahar -- uv --directory /path/to/azahar-mcp run --locked azahar-mcp
claude mcp add azahar -- uv --directory /path/to/azahar-mcp run --locked azahar-mcp
```

Open a new session and call `azahar_status`. With no session started it should report `{"running": false}`. See the [setup guide](docs/getting-started.md#connect-a-local-mcp-client) for wheel installs and JSON configuration.

Try asking your agent to launch your `.3dsx` with an isolated SD card, press
a button and capture the result. On Azahar 2127, buttons and taps go
through Azahar's own RPC input. Add the
[debug mailbox](docs/automation.md#add-the-mailbox-to-a-debug-build) if
you need to confirm that your app consumed each command.

## Run the bundled test

You'll need Azahar 2127 and [uv](https://docs.astral.sh/uv/). Build the bundled test ROM with devkitARM and libctru, or use the Docker command below.

```sh
docker run --rm -v "$PWD:/repo" -w /repo/examples/smoke devkitpro/devkitarm make
uv run --locked azahar-mcp-run run examples/smoke/smoke.3dsx examples/smoke/native.yaml \
  --mode live --log smoke.log --log-dir .azahar-mcp/smoke-logs
```

The test sends <kbd>A</kbd>, checks the app's log and button counter, and saves a PNG in the log archive. It exits with code `0` when the checks pass and Azahar closes cleanly. If Azahar lives outside the usual install locations, set `AZAHAR_PATH` to the executable or app bundle.

## Pick a workflow

| If you want to… | Start here |
| --- | --- |
| Set up your own app from scratch | [Step-by-step guide](docs/guide.md) |
| Run the same checks after every build | [YAML scenarios](docs/automation.md#live-scenarios) |
| Inspect a game already open in Azahar | [Attach to an emulator](docs/automation.md#attach-to-an-open-emulator) |
| Record, replay, calibrate or decompile an input sequence | [TAS recording and playback](docs/automation.md#tas-recording-and-playback) |
| Inspect memory, logs or a GDB backtrace | [MCP tool reference](docs/mcp-tools.md) |

The bundled scenarios pass end to end on macOS arm64 with Azahar 2127.0.1 and on Ubuntu 24.04 amd64 with the Azahar 2127.1 AppImage, which CI runs on every push. On Windows only the Python test suite runs so far. See the [compatibility notes](docs/getting-started.md#compatibility).

## Development

```sh
uv sync --locked
uv run --locked pytest
```

[MIT](LICENSE) · This project is an unofficial integration for Azahar.
