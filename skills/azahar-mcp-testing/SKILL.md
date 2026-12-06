---
name: azahar-mcp-testing
description: Run or diagnose repeatable Nintendo 3DS homebrew tests in the Azahar emulator using azahar-mcp scenarios, mailbox input, logs, and screenshots.
---

# Azahar MCP testing

Use a named scenario and an explicit condition that proves the app did what the
test expected. Prefer an existing runner in the target project if it already
checks the relevant behavior.

1. Find the target ROM and rebuild it if its provenance is uncertain. For
   mailbox input, put the ELF from the same build next to the ROM with the
   same basename. The debug app must apply the mailbox each frame.
2. Use the CLI without `--source-sdmc` or a profile SDMC source for an empty,
   isolated virtual SD card.
   For fixtures, pass `--source-sdmc /absolute/path/to/fixtures` to copy a
   dedicated directory. Check any profile you supply for linked paths.
3. Run a live YAML scenario with the CLI. Use a literal SDMC log path for a
   log assertion. Match a marker emitted after the behavior under test.

   ```sh
   uv run --project /path/to/azahar-mcp azahar-mcp-run run \
     /absolute/path/to/app.3dsx /absolute/path/to/scenario.yaml \
     --mode live --log app.log --log-dir /absolute/path/to/evidence
   ```

   Use `wait_log` for readiness, send the input, then wait for a second
   marker, use `assert_memory` on a matching ELF symbol, or use the
   project's runner to assert application state. An input
   acknowledgement only shows that the application read the command.
   Without a debug mailbox, `press`, `tap` and `drag` use Azahar RPC v2
   input (each step result reports its `backend`); use `native_input` for
   Circle Pad or combined input.
4. Treat a nonzero exit, missing assertion or failed cleanup as a failed
   run. Read the JSON verdict and archived logs. Each session has one
   folder `<mcp_logs>/<app>_<timestamp>/`; the CLI archives the run's logs
   in its `<scenario name>/` subfolder (or `--label`). Stopping deletes the
   sandbox. Screenshots are written straight into the session folder's
   `screenshots/`, so their reported paths stay valid. Pass
   `--keep-sandbox` (CLI) or `keep_sandbox: true` (MCP) to keep the sandbox.
5. Report the ROM/build, the behavior verified and the evidence path. For
   a new regression check, change the condition or use a known failing
   build and verify that it fails at the intended assertion.

When using connected MCP tools, launch, run the scenario in `live` mode and
stop the process in a cleanup step even when the scenario raises. When tools
are unavailable, use the CLI or a persistent stdio client. TAS replay is
useful for repeatable input. Use live assertions for a pass/fail verdict.
For movie mode, record the app once (`azahar-mcp-run record`), store its
timing with `azahar-mcp-run calibrate rec.ctm --profile profile.yaml`
(MCP: `azahar_calibrate_timing`) and pass that profile; a failed calibration
means the movie cannot be reproduced. `azahar-mcp-run decompile rec.ctm`
(MCP: `azahar_decompile_movie`) turns a recording into editable steps.
An `out_of_sync` count in `azahar_stop`'s `movie_playback` means the profile
needs calibration. Call `azahar_stop` within `hold_open_ms` of the movie's
input; if a movie ended or a recording was saved, `returncode: -9` only means
Azahar's modal dialog was closed by force.
