# MCP tools

Use this list to find a tool by task. Your MCP client's `tools/list` call exposes the current parameter schemas.

| Category | Tool | Description |
|---|---|---|
| Session and sandbox | `azahar_launch` | Launch a `.3dsx`, `.elf`, or `.cia` in a fresh sandbox (via `Azahar.app` on macOS), with optional `app_logs` paths/globs and `log_archive_dir`. `movie_play`, `movie_record` and `movie_author` replay or record a `.ctm`. `sdmc_mode` is `copy`, `isolated` or `direct`. `enable_gdb` starts the GDB stub on `gdb_port` (default 24689); Azahar holds the app at its entry point until a debugger attaches, so the launch attaches and resumes it (`gdb: "attached"`). Each launch purges orphaned sandboxes older than 24 hours. |
| | `azahar_attach` | Connect to a running local Azahar without taking ownership of its process. `rpc_port` defaults to Azahar's RPC port, 45987. |
| | `azahar_stop` | Close Azahar, archive its log and the app's logs, shut down the helper servers and delete the session sandbox. Logs go to the session folder `<mcp_logs>/<app>_<timestamp>/`, or to its `<label>/` subfolder when `label` is set. Pass `keep_sandbox: true` to keep the sandbox for inspection. Sessions launched with a movie also report `movie_playback` or `movie_record` (see [movie dialogs](automation.md#tas-recording-and-playback)). |
| | `azahar_archive_logs` | Snapshot Azahar and homebrew logs at any point, with extra SDMC globs. Unlabeled snapshots go to the session folder's root; a `label` writes to its `<label>/` subfolder. |
| | `azahar_status` | Query process state, active 3DS processes via RPC, and live mailbox heartbeat/`user` values. |
| | `azahar_manage_sdmc` | `list`, `read`, `write`, `delete`, or `clean_cache` inside the active sandbox SDMC. |
| Input and scenarios | `azahar_native_input` | Send buttons, touch or Circle Pad through RPC v2, then release the input. |
| | `azahar_press_buttons` | Press 3DS button(s) (`A`, `B`, `X`, `Y`, `L`, `R`, `ZL`, `ZR`, `START`, `SELECT`, D-Pad `UP`/`DOWN`/`LEFT`/`RIGHT`) `times` times through the mailbox, or RPC v2 without one. Returns `backend`. |
| | `azahar_touch_tap` | Tap the bottom touchscreen at `(x, y)` in `[0..319, 0..239]` (mailbox, RPC v2 or DSU; returns `backend`). |
| | `azahar_touch_drag` | Drag across the bottom touchscreen from `(x1, y1)` to `(x2, y2)` (mailbox, RPC v2 or DSU; returns `backend`). |
| | `azahar_run_scenario` | Validate and run a live scenario with step results, or compile a `.ctm` movie for later playback. The movie goes to `<session folder>/movies/` and ends with `hold_open_ms` of idle input; stop Azahar within that window. |
| | `azahar_record_movie` | Prepare a TAS `.ctm` recording: returns the `azahar_launch` arguments (`movie_record`, `movie_author`). |
| | `azahar_calibrate_timing` | Fit the record timing (pad, touch and sensor streams) of a `.ctm` recorded from the target app and verify that it reproduces the movie exactly; fails otherwise. With `profile_path` and `write: true` it stores the result as `timing:` in that profile, keeping the other keys. |
| | `azahar_decompile_movie` | Turn a `.ctm` into movie-mode steps (`hold`, `circle`, `tap`, `drag`, `wait`) that pass validation and compile again. Circle Pad values are clamped to ±154 (Azahar records up to ±156). |
| Logs and telemetry | `azahar_read_logs` | Read incremental or full session lines from `azahar` and app SDMC log streams. |
| | `azahar_wait_for_log` | Block until a log line matches a regex, the timeout passes or Azahar exits. |
| | `azahar_analyze_perf` | Summarize `PERF key=value` latency and memory metrics (plus optional external script). |
| Memory, ELF and GDB | `azahar_find_symbols` | Search C/C++ symbols in the loaded `.elf` binary. |
| | `azahar_wait_memory` | Wait for a typed comparison on a memory address, ELF symbol or inline structure field. |
| | `azahar_save_state` / `azahar_load_state` | Save or load a state slot (0 to 10) and wait until Azahar's log confirms it. Loading also waits for RPC to answer again. |
| | `azahar_read_memory` | Read live 3DS memory by symbol, `symbol+off`, member path, `0x` hex or decimal address (`u8`, `u16`, `u32`, `u64`, `cstring`, `bytes`). `size` defaults to the integer width and is required for `cstring`/`bytes`. |
| | `azahar_write_memory` | Write live 3DS memory over UDP RPC (`u8`..`u64` from integer text, `cstring`, hex `bytes`). Values that do not fit the format are rejected, not truncated. |
| | `azahar_debug_inspect` | `pause`, `continue`, `registers`, or `backtrace` via Azahar's GDB stub. `pause` first: while the app runs, registers show its main thread's last saved context. |
| Visual capture | `azahar_screenshot` | Capture the Azahar window or an RPC v2 frame. Returns PNG paths and an inline image by default. Launched sessions save PNGs in the session's `mcp_logs` folder under `screenshots/`, so the paths outlive the sandbox. `upright` defaults to the session's `upright_screen`. |
