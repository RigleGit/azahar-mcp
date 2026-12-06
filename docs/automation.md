# Automation reference

Use the CLI to launch an isolated emulator, run a scenario and stop it in
one command. Use MCP for interactive work where the client owns the lifecycle.
The [MCP tool reference](mcp-tools.md) lists every tool. MCP
`tools/list` returns the current input schema for each tool.

## Live scenarios

The document has a `steps` list. Each step contains one action and may have an
informational `label`. Input durations and delays are milliseconds.
Log timeouts are seconds.

| Action | Value and options | Result on failure |
|---|---|---|
| `wait` | Delay in milliseconds | Invalid input fails the step. |
| `wait_log` | Regex, optional `timeout` (default 30) | Fails when the marker is absent or Azahar exits. |
| `press` | Button name or list, optional `times`, `hold_ms`, `after_ms` | Uses the mailbox (and waits for its acknowledgement), else RPC v2 input. |
| `hold` | Button name or list, optional `ms`, `after_ms` | Uses the mailbox, else RPC v2 input. |
| `tap` | `[x, y]`, optional `hold_ms`, `after_ms` | Uses the mailbox, else RPC v2 input, else DSU. |
| `drag` | `[[x1, y1], [x2, y2]]`, optional `ms`, `after_ms` | Uses the mailbox, else RPC v2 input, else DSU. |
| `native_input` | Mapping with `buttons`, `touch: [x, y]`, `circle_pad: [x, y]`, or a combination, and optional `hold_ms` | Requires RPC v2. Input is released when the step ends. Touch uses 320×240 coordinates. Circle Pad axes use −154 through 154. |
| `assert_memory` | `target` (symbol or address string), `format` (default `u32`), `equals`, optional `size` | Reports expected and actual values. |
| `screenshot` | `true` or mapping with `backend: window\|rpc`, `split`, `upright` | Fails if capture fails. Split crops assume the default screen arrangement. |
| `repeat` | Positive count and a nested `steps` list | Stops on the first failing child step. |

Omitted options take the same defaults in live and movie mode and in the
matching MCP tools:

| Option | Default |
|---|---|
| `press` `hold_ms` | 100 |
| `hold` `ms` | 1000 |
| `tap` `hold_ms` | 80 |
| `drag` `ms` | 400 |
| `circle` `ms` (movie only) | 300 |
| `after_ms` (all input steps, `drag` included) | 150 |
| `wait_log` `timeout` | 30 seconds |

Button names follow libctru: `A`, `B`, `X`, `Y`, `L`, `R`, `ZL`, `ZR`,
`START`, `SELECT` and the D-pad `UP`, `DOWN`, `LEFT`, `RIGHT` (aliases
`DUP`, `DDOWN`, `DLEFT`, `DRIGHT`). The mailbox also accepts `TOUCH`,
`CPAD_*` and `CSTICK_*` bits. RPC v2 input takes digital buttons only, and
movies have no `ZL`/`ZR` (they travel in IR records).

Each input result reports its `backend`: `mailbox`, `rpc` or `dsu`. The
mailbox is used when the app links it and answers; otherwise buttons,
taps and drags go through Azahar RPC v2 (`rpc.set_input`), and taps and
drags fall back to the DSU touch server when RPC v2 is unavailable. All
input paths and save states share one lock, so concurrent MCP calls never
interleave their input.

Memory comparisons support unsigned integers (`u8`, `u16`, `u32`, `u64`),
`cstring`, and lowercase hexadecimal `bytes`. Give an explicit length for
`cstring` and `bytes`. Quote hexadecimal address and bytes values in YAML.

The bundled [native scenario](../examples/smoke/native.yaml) sends native
input, then checks the app's log and a counter read through an ELF symbol to
confirm that the app reacted.

## Results and storage

- Run with `--mode live` for JSON on stdout. Exit 0 means the scenario
  completed and Azahar stopped. Exit 1 indicates a runtime, assertion or
  cleanup failure. Exit 2 indicates CLI argument validation failed.
- The JSON includes `session_root` after launch, `steps_executed` on scenario
  success and `stop.archived_logs` when the log archive was written.
  For an assertion failure, read `error` and the archived logs.
- Every CLI mode (`run --mode live`, `run --mode movie` and `record`) uses
  an empty SDMC by default. Pass `--source-sdmc`, or set `sdmc.source` in the
  profile, to copy fixtures. Inspect a supplied profile for linked entries.
  Use `--old3ds` for the Old 3DS model; New 3DS is the default.
- Sandboxes live under `~/.cache/azahar-mcp/sessions/` (or
  `$AZAHAR_MCP_HOME/sessions/`) and are deleted when the session stops, after
  the logs are archived. Files from the SD card keep their SD-relative path
  in the archive (`3ds/app/app.log` and `app.log` stay separate). Pass
  `--keep-sandbox` to `run`, or `keep_sandbox: true` to `azahar_stop`, to
  keep one. Kept or orphaned sandboxes are purged by the
  next launch once they are 24 hours old. Cleanup never follows linked SDMC
  entries and never touches the SD card used with `sdmc_mode: direct`.
- Each session has one archive folder, `<mcp_logs>/<app>_<timestamp>/`,
  holding `pre_session/` (logs that existed before launch), `screenshots/`
  and the logs archived on stop. A label (`--label`, which defaults to the
  scenario file name in the CLI, or `label` on `azahar_stop` /
  `azahar_archive_logs`) puts that snapshot's logs and `session_meta.json`
  in the subfolder `<label>/` instead of the folder's root. The archive
  result reports both `mcp_logs_dir` (this snapshot) and `session_dir`.
- MCP calls return paths on the host running the server. Use them in the
  same workspace or copy the evidence to your runner's output directory.
- The default CLI mode, `movie`, compiles and replays TAS input. Through
  MCP, `mode: movie` compiles a movie for a later `azahar_launch` with
  `movie_play`. Movie scenarios accept `circle: [x, y]` (axes −154 through
  154) with optional `ms` and `after_ms`, and reject live-only steps (log
  waits, screenshots, memory checks, native input and save states) instead
  of skipping them. Movie steps are validated with the same rules as live
  steps (options, button names, coordinates, durations) before anything is
  written.

## Wait for state and reuse checkpoints

Use `wait_memory` with `target`, `value`, and optional `op`, `format`,
`size`, `timeout` (seconds), and `poll_ms`. Comparisons are `eq`, `ne`,
`lt`, `le`, `gt`, `ge` and `changed`. Omit `value` for `changed`.
A timeout reports the last observed value.

Memory targets are read the same way everywhere (scenarios,
`azahar_read_memory`, `azahar_write_memory`, `azahar_wait_memory`):
`0x...` is a hexadecimal address and a string of decimal digits such as
`4096` is a decimal address, with or without an ELF. Anything else is an
ELF symbol, `symbol+offset` (`g_state+0x10`, `g_state-4`) or a member path.
A word such as `cafe` is never read as hex. An ambiguous symbol is an error
that lists the candidates, and addresses must fall in `0..0xFFFFFFFF`.
Without an ELF only numeric targets work. A matching ELF built with `-g`
can resolve inline struct members such as `smoke_state.presses`. Specify the
read format explicitly. Pointer dereferencing, bitfields and array indices
are outside this member-path syntax.

`save_state: {slot: 1}` and `load_state: {slot: 1}` require Azahar RPC v2
with the Core INFO log enabled. They check the emulator's completion
message. Loading also waits for RPC to come back. See the bundled
[state scenario](../examples/smoke/state.yaml), which confirms that restoring
a checkpoint rolls back the in-memory button counter.

## Attach to an open emulator

Enable RPC in Azahar, launch your homebrew manually, then call
`azahar_attach`. Use `elf_path` for symbols and optional `log_path` to
follow the existing Azahar log from the time of attachment and confirm
save-state operations. Connections use loopback. For screenshots of an
attached emulator specify `backend: rpc`. The attachment provides RPC,
memory and scenario operations. Launch a managed session when you need
its SDMC sandbox or log archives. `azahar_stop` on an attached session
disconnects the client and leaves the emulator open. Its screenshot folder
is removed when no screenshot was taken.

## Add the mailbox to a debug build

Use [`azahar_mcp_mailbox.h`](../include/azahar_mcp_mailbox.h) in a libctru debug build.

```c
// In one translation unit:
#define AZAHAR_MCP_MAILBOX_IMPLEMENTATION
#include "azahar_mcp_mailbox.h"

// In your main loop right after hidScanInput():
hidScanInput();
u32 down = hidKeysDown();
u32 held = hidKeysHeld();
touchPosition touch;
hidTouchRead(&touch);
azahar_mcp_mailbox_apply(&down, &held, &touch);
```

Keep the ELF from the same build next to the ROM, with the same name
(`3dslibris-debug.3dsx` and `3dslibris-debug.elf`, for example).
`azahar_launch` then finds `g_azahar_mcp_input` in it and sends buttons and
touch through the mailbox, which works without window focus.

## TAS recording and playback

```bash
# Run a YAML scenario compiled as a TAS movie:
uv run azahar-mcp-run run /path/to/app.3dsx examples/3dslibris/scenarios/01_boot_and_prefs.yaml --profile examples/3dslibris/profile.yaml

# Record a TAS movie interactively (accepts --author, --profile, --source-sdmc and --old3ds):
uv run azahar-mcp-run record /path/to/app.3dsx output.ctm

# Fit the app's record timing from that recording and store it in the profile:
uv run azahar-mcp-run calibrate output.ctm --profile examples/3dslibris/profile.yaml

# Turn a recording into editable movie steps:
uv run azahar-mcp-run decompile output.ctm -o recorded.yaml
```

A movie interleaves one pad and one touch record per HID update (234 Hz)
with records from any sensor service the app enables (IR:RST on New 3DS,
accelerometer, gyroscope). Azahar desyncs a movie whose interleaving does
not match the app, so movies compiled for an app with sensor streams need
its timing. `calibrate` fits that timing from a movie recorded from the
same app and console model, verifies that the fit regenerates the movie's
exact record sequence, and fails otherwise. Without `--profile` it prints
the `timing:` YAML; with `--profile` it writes the block into that profile
(created if missing; other keys are kept, comments are not). `run` and
`azahar_run_scenario` compile with the profile's `timing`, or pad + touch
only when it has none. The MCP tool is `azahar_calibrate_timing`
(`profile_path`, `write`). When a run's movie drifts, the CLI prints a
warning and `azahar_stop` returns one, counting the records Azahar reported
as out of sync. `examples/smoke/profile.yaml` and `movie.yaml` show the
whole flow on the smoke probe.

Azahar opens a modal dialog when a movie ends ("Playback Completed") and when
it saves a recording on close ("Movie Saved"), and either dialog blocks a
graceful exit. The runners work around both:

- Compiled movies end with 60 s of idle input (`hold_open_ms`), and the
  CLI stops Azahar while that padding plays. Through MCP, call
  `azahar_stop` within that window after the scenario's input
  (`duration_ms`).
- `azahar_stop` reads Azahar's log. Once the movie has finished or the
  recording has been saved, it force-stops Azahar right away instead of
  waiting out every close signal, and reports `movie_playback`
  (`finished`, `out_of_sync`) or `movie_record` (`path`, `saved`). A
  `returncode` of -9 there means only the dialog was closed by force.
- `azahar_run_scenario` with `mode: movie` writes the movie to
  `<session folder>/movies/`, which outlives the sandbox that the next
  `azahar_launch` deletes.

`decompile` (MCP: `azahar_decompile_movie`) prints a `steps:` document, or
writes it with `-o`. The steps are `hold`, `circle`, `tap`, `drag` and
`wait`, with `after_ms: 0`, and always compile again: Circle Pad values are
clamped to ±154 (Azahar records full deflection as ±156), touch points to
the 320×240 screen, and buttons and the Circle Pad held at once become a
`hold`.

## Validation and step reports

Before live execution, the runner checks the complete scenario, including
nested repeats, button names, options, coordinates, regular expressions and
memory targets. Movie compilation runs the same checks. The CLI resolves
symbols with the ROM's matching ELF before launching Azahar. MCP resolves them against the active session's ELF before
sending any input.

Both entry points return a `steps` list with each executed step's action,
status, duration in milliseconds and result. A memory result includes the
observed value, and a screenshot result includes its file paths. A failed
run retains the steps executed up to the failure. In a repeated block,
`2[1].3` identifies the third child of step 2 on its first iteration.
Validation failures have an empty `steps` list. MCP clients can read this
report in the structured tool result even when the scenario fails.

Calling `azahar_screenshot` directly over MCP includes the full PNG as
image content alongside the structured paths. Set `inline: false` to get
only paths. YAML screenshot steps keep their PNG paths in the step report.
In a launched session the PNGs are written straight into the session's
log archive folder (`<mcp_logs>/<app>_<timestamp>/screenshots/`), so the
returned paths stay valid after the sandbox is deleted on stop. The archive
manifest lists them as `screenshot:<name>`. A labeled archive is a
subfolder of the same session folder, so screenshots, `pre_session/` and
every labeled snapshot of a session stay together. Screenshots split the
screens using the session's `upright_screen` launch setting unless
`upright` is given.
