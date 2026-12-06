# Testing your homebrew, step by step

This guide takes one of your own 3DS apps from a first manual session with
an agent to a scenario that runs on every build. It assumes you already
connected the MCP server as described in [Getting started](getting-started.md)
and that `azahar_status` answers. The examples use the bundled smoke probe
in [`examples/smoke`](../examples/smoke), so you can run every command before
adapting it. Replace `my_app` with your app's name.

## 1. Prepare a debug build

Build a debug `.3dsx` and keep the `.elf` from the same build next to it,
with the same name: `my_app-debug.3dsx` and `my_app-debug.elf`. The server
looks for that ELF at launch and uses it for symbol names in memory reads,
for member paths such as `g_state.mode` (build with `-g` for those), and for
backtraces.

Write a log to the SD card. Scenarios wait on log lines, so print a line at
each point you want to check, and flush after writing it. The smoke probe
writes `SMOKE_READY` once it reaches its main loop and `SMOKE_A_RECEIVED`
after each press of A:

```c
FILE *log = fopen("sdmc:/smoke.log", "w");
fputs("SMOKE_READY\n", log);
fflush(log);
```

If the log sits in one of the usual places, you don't have to configure
anything. For an app named `my_app` (taken from the profile's `name`, or
from the ROM file name without a `-debug` or `-release` suffix) the server
watches `3ds/my_app/my_app.log`, `my_app.log`, `my_app_boot_trace.txt` and
`my_app_apt_trace.txt`. At the end it also archives any other `.log` or
`*trace*.txt` file under `3ds/my_app/`, or starting with `my_app` at the
card's root, that changed during the session. Anywhere else, pass the
path with `--log` on the CLI or `app_logs` on `azahar_launch`, or list it
in a profile (step 3).

The input mailbox is optional. On Azahar 2127, buttons and taps already go
through Azahar's own RPC input. The mailbox is worth adding when you want
the app to confirm that it consumed each command, or when you test on an
older Azahar. It is one header and one call per frame:

```c
#define AZAHAR_MCP_MAILBOX_IMPLEMENTATION
#include "azahar_mcp_mailbox.h"

// in the main loop, after hidScanInput():
u32 down = hidKeysDown(), held = hidKeysHeld();
touchPosition touch;
hidTouchRead(&touch);
azahar_mcp_mailbox_apply(&down, &held, &touch);
```

Compile it into debug builds only. The struct it defines also has six
`user` words. Whatever the app writes there shows up in `azahar_status`,
which is a cheap way to export the current screen or mode.

## 2. Drive it from the agent

Start with plain requests and read what comes back. For example:

> Launch `/path/to/my_app-debug.3dsx` with an isolated SD card, wait for
> the line my app logs when it's ready, press A, take a screenshot and
> show me the new log lines.

The agent will call `azahar_launch`, `azahar_wait_for_log`,
`azahar_press_buttons`, `azahar_screenshot` and `azahar_read_logs`. A few
fields in the results are worth knowing:

- `azahar_launch` returns `watched_logs` (the log streams it found),
  `has_elf` and `has_mailbox`. If `watched_logs` is empty, step 1's log
  isn't where the server looks.
- Each input result names its `backend`: `mailbox`, `rpc` or `dsu`.
- `azahar_screenshot` returns the full image inline plus `top` and
  `bottom` crops on disk.
- `azahar_stop` archives everything and deletes the sandbox.

Each session keeps its evidence in one folder,
`mcp_logs/my_app_<timestamp>/`. By default `mcp_logs` sits next to your
Azahar install or your SD card; pass `log_archive_dir` (CLI: `--log-dir`)
to put it somewhere else. Inside you get the archived logs, the
screenshots, `pre_session/` with any log files that existed before launch,
and `session_meta.json` listing every file.

The sandbox holds a copy of the SD card and Azahar's config, so the
session never writes to your real SD card unless you ask for
`sdmc_mode: direct`. `isolated` starts from an empty card, and `copy`
(the default) copies your SD card or the folder given as `source_sdmc`.

## 3. Write a profile

Once you test the same app repeatedly, a profile saves you from repeating
arguments. [`examples/3dslibris/profile.yaml`](../examples/3dslibris/profile.yaml)
is a complete one. The parts you're most likely to need:

```yaml
name: "my_app"

sdmc:
  source: "~/3ds-sd"          # omit to use the SD card configured in Azahar
  include:
    - "3ds/my_app"            # copy only this part of the card
  link:
    - "3ds/my_app/library"    # large read-only data: symlink it instead of copying
  exclude:
    - "3ds/my_app/cache"      # start each run without the cache

logs:
  - name: "app_log"
    sdmc_path: "3ds/my_app/debug.log"
  - name: "traces"
    sdmc_glob: "3ds/my_app/*.txt"
```

Linked folders stay read-only for the session tools, so the agent can't
delete or overwrite your originals through `azahar_manage_sdmc`.

If your app prints lines such as `PERF stage=decode us=4471`,
`azahar_analyze_perf` groups them by `stage` and reports min, median, p90
and max. A `perf.script` entry in the profile runs your own analyzer on the
log as well.

## 4. Turn the session into a scenario

A scenario is a YAML list of steps. This is the bundled
[`native.yaml`](../examples/smoke/native.yaml):

```yaml
steps:
  - wait_log: '^SMOKE_READY$'
    timeout: 20
  - native_input:
      buttons: A
  - wait_log: '^SMOKE_A_RECEIVED$'
    timeout: 5
  - assert_memory:
      target: smoke_a_presses
      format: u32
      equals: 1
  - screenshot:
      backend: rpc
      split: false
```

Run it with the CLI:

```sh
uv run azahar-mcp-run run examples/smoke/smoke.3dsx examples/smoke/native.yaml --mode live
```

The runner checks the whole file before sending any input: button names,
coordinates, regexes and memory symbols. A typo fails as `Step 3: ...`
instead of halfway through a run. It then prints one JSON verdict with a
result and duration for every step, and exits 0 only when every step passed
and Azahar closed cleanly. When a step fails, its entry carries the error
(plus the last value read, for memory checks), and the logs are already in
the archive folder.

Some habits that keep scenarios stable:

- Wait on a log line or a memory value rather than a fixed `wait`. A
  machine under load boots slower, and `wait_log` and `wait_memory` absorb
  that.
- Check the effect of input, not only that it was sent. `assert_memory` on
  a counter or `wait_log` on a confirmation line tells you the app reacted.
- Give steps a `label`. It shows up in the report and makes failures easier
  to find.
- Use `repeat` with nested `steps` for loops instead of copying steps.

The agent can run the same file with `azahar_run_scenario` while a session
is open, which is handy for checking a scenario before you commit it.

## 5. Skip the boot with save states

If every check starts by navigating the same menus, do that once and save a
checkpoint. The bundled [`state.yaml`](../examples/smoke/state.yaml) saves
slot 1, changes the app's state, loads the slot and verifies that the
counter went back:

```yaml
steps:
  - wait_log: '^SMOKE_READY$'
  - save_state: {slot: 1}
  - native_input: {buttons: A}
  - wait_memory: {target: smoke_state.presses, value: 1, op: ge}
  - load_state: {slot: 1}
  - wait_memory: {target: smoke_state.presses, value: 0}
```

Save states need Azahar 2127 (RPC v2). The runner confirms each one from
Azahar's log before moving on.

## 6. Replay exact input with a movie

Live scenarios react to the app. Movies don't: the CLI compiles the steps
into an Azahar TAS movie (`.ctm`) and Azahar replays it frame by frame.
That is useful for timing-sensitive input and for reproducing a bug report
exactly. Movies can only contain input (`press`, `hold`, `tap`, `drag`,
`circle`, `wait` and `repeat`), so checks happen afterwards in the logs.

A movie has to match how often the app polls its input services. Apps that
use IR:RST (the C-Stick and ZL/ZR on New 3DS), the accelerometer or the
gyroscope interleave extra records, and Azahar desyncs a movie that doesn't
have them. Calibrate once per app and console model:

```sh
# 1. Record a few seconds of the app; close Azahar when done.
uv run azahar-mcp-run record my_app-debug.3dsx my_app.ctm

# 2. Fit the record timing and store it in the profile.
uv run azahar-mcp-run calibrate my_app.ctm --profile my_app.yaml

# 3. Replay a scenario with that timing.
uv run azahar-mcp-run run my_app-debug.3dsx steps.yaml --mode movie --profile my_app.yaml
```

The smoke probe ships with a calibrated
[`profile.yaml`](../examples/smoke/profile.yaml) and a
[`movie.yaml`](../examples/smoke/movie.yaml) to try this on. If a run
prints a warning that movie records were out of sync, the profile's timing
doesn't match the app. Note that `calibrate --profile` rewrites the YAML
file and drops its comments.

`azahar-mcp-run decompile my_app.ctm -o steps.yaml` goes the other way: it
turns a recording into editable steps, so you can play something by hand
once and keep it as a scenario.

Azahar shows a modal dialog when a movie finishes and another one when it
saves a recording, and both stop it from closing normally. The CLI stops
Azahar before the movie runs out (compiled movies end with a minute of idle
input), and `azahar_stop` reports `movie_playback` or `movie_record`. A
`returncode` of -9 next to `saved: true` or `finished: true` only means the
dialog was closed by force.

## 7. Find out where the app hangs

When the app freezes, launch it with `enable_gdb: true` and ask the agent
for a backtrace. Behind the scenes that is:

```text
azahar_launch(rom_path=..., enable_gdb=true)   # attaches the debugger and lets the app run
azahar_debug_inspect("pause")
azahar_debug_inspect("backtrace")              # e.g. svcArbitrateAddressNoTimeout+0x4 <- main+0x64
azahar_debug_inspect("registers")
azahar_debug_inspect("continue")
```

Pause before reading registers or the backtrace. While the app runs, they
show the last saved context of its main thread. Symbol names come from the
ELF, and the walk follows frame pointers, so it stops early in code built
with `-fomit-frame-pointer`.

For state rather than stack, `azahar_read_memory` and `azahar_wait_memory`
take the same targets as scenarios: a symbol, `symbol+0x10`, a member path
or a `0x` address.

## 8. Run it in CI

Azahar needs a display, even in CI. On Linux, Xvfb provides one, Openbox
manages the window and Mesa renders in software. The repository's own
[workflow](../.github/workflows/ci.yml) and
[`scripts/run_linux_smoke.sh`](../scripts/run_linux_smoke.sh) do exactly this
for the smoke probe on Ubuntu 24.04, including the list of packages to
install and a pinned, checksummed Azahar AppImage. Adapted from that
script, with your own scenario as the last command:

```sh
export AZAHAR_PATH=/path/to/squashfs-root/AppRun LIBGL_ALWAYS_SOFTWARE=1 QT_QPA_PLATFORM=xcb
xvfb-run --auto-servernum --server-args="-screen 0 1280x1024x24" bash -c '
  openbox &
  until wmctrl -m >/dev/null 2>&1; do sleep 0.1; done
  azahar-mcp-run run my_app-debug.3dsx tests/boot.yaml --mode live --log-dir evidence
'
```

Upload the `evidence` folder as a build artifact so a failed run leaves its
logs and screenshots behind. The command's exit code is the verdict.

One caveat from local testing: under Docker on an ARM Mac, Azahar 2127.0.1
crashed while closing its window even though every check had passed, and
the runner counts that as a failure. A clean run on native Ubuntu amd64
hasn't been verified yet.

## When something doesn't work

| What you see | What to check |
|---|---|
| `watched_logs` is empty or `wait_log` times out | The log path. Pass it with `--log` / `app_logs`, and make sure the app flushes after each line. |
| `has_mailbox: false` | The `.elf` must sit next to the ROM and come from the same build. Without the mailbox, input still works through RPC on Azahar 2127. |
| `No RPC reply` | Another Azahar with RPC enabled may be running and holding UDP port 45987. Close it. |
| A symbol is reported as ambiguous | Use the full name from the error's candidate list, or an address. |
| Movie out-of-sync warning | Calibrate the app (step 6) and pass the profile. |
| `returncode: -9` after a movie | See step 6. With `finished` or `saved` set, nothing was lost. |
| Window screenshot fails | macOS needs screen recording permission and Linux needs X11 tools. `backend: rpc` avoids both on Azahar 2127. |

The [automation reference](automation.md) and the
[tool reference](mcp-tools.md) cover every option in detail.
