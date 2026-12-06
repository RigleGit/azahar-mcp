"""Azahar MCP Server.

Provides tools for AI coding assistants to launch, script, observe,
and debug Nintendo 3DS applications in the Azahar emulator.
"""

from __future__ import annotations

import base64
import contextlib
import inspect
import json
import math
import operator
import os
import re
import shutil
import struct
import tempfile
import threading
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

from mcp.types import CallToolResult

try:
    from mcp.server import MCPServer as FastMCP
except ImportError:
    from mcp.server.fastmcp import FastMCP

from .capture.screen_capture import capture_window, split_screens
from .config_sandbox import SDMC_MODES, Sandbox
from .debug.elf_inspector import ElfInspector, resolve_address
from .debug.gdb_client import DEFAULT_PORT as GDB_DEFAULT_PORT
from .debug.gdb_client import GdbClient, GdbError
from .debug.rpc_client import DEFAULT_PORT as RPC_DEFAULT_PORT
from .debug.rpc_client import AzaharRpc, RpcError
from .input.buttons import live_mask, native_mask
from .input.cemuhook_dsu import DsuServer
from .input.ctm_format import HOLD_OPEN_MS, compile_steps, decompile_movie
from .input.live_buttons import FRAME_MS, SYMBOL, Mailbox
from .input.scenario import (
    DEFAULTS,
    check_duration,
    step_option,
    validate_coordinates,
    validate_scenario,
    validate_step,
)
from .logs.log_tailer import LogSet
from .logs.perf_adapter import run_external, summarize
from .session import (
    PreparedSession,
    archive_session_logs,
    calibrate_timing,
    cleanup_sandbox,
    load_profile,
    movie_report,
    prepare_session,
    purge_stale_sessions,
    read_scenario,
)
from .session_manager import AzaharProcess, LaunchOptions, find_azahar

mcp = FastMCP("azahar-mcp")


class State:
    def __init__(self) -> None:
        self.process: AzaharProcess | None = None
        self.attached = False
        self.attached_output: Path | None = None
        self.session: PreparedSession | None = None
        self.rpc: AzaharRpc | None = None
        # Serializes every live input path (mailbox, RPC v2, DSU) and save
        # states. Reentrant so a tool may call another tool that also locks.
        self.native_input_lock = threading.RLock()
        self.dsu: DsuServer | None = None
        self.mailbox: Mailbox | None = None
        self.gdb: GdbClient | None = None
        self.logs = LogSet()
        self.elf: ElfInspector | None = None

    @property
    def sandbox(self) -> Sandbox | None:
        return self.session.sandbox if self.session else None


state = State()


def _ensure_running() -> AzaharProcess | None:
    if state.attached:
        return None
    if not state.process or not state.process.running():
        raise RuntimeError("Azahar is not running. Call azahar_launch first.")
    return state.process


def _alive() -> bool:
    """True while the attached or launched emulator is still running."""
    return state.attached or bool(state.process and state.process.running())


# ===========================================================================
# 1. Session and Sandbox Tools
# ===========================================================================


@mcp.tool()
def azahar_launch(
    rom_path: str,
    is_new_3ds: bool = True,
    upright_screen: bool = False,
    sdmc_mode: str = "copy",
    source_sdmc: str | None = None,
    profile_path: str | None = None,
    app_logs: list[str] | dict[str, str] | None = None,
    log_archive_dir: str | None = None,
    enable_gdb: bool = False,
    gdb_port: int = GDB_DEFAULT_PORT,
    movie_play: str | None = None,
    movie_record: str | None = None,
    movie_author: str | None = None,
) -> dict[str, Any]:
    """Launch a 3DS ROM (.3dsx, .elf, .cia) in a fresh sandbox.

    The sandbox is deleted by azahar_stop (unless keep_sandbox=True), and
    orphaned sandboxes older than 24 hours are purged on every launch.

    Args:
        rom_path: Path to the .3dsx, .elf, or .cia file.
        is_new_3ds: True for New 3DS (800px Wide mode, more RAM), False for Old 3DS.
        upright_screen: True to rotate screen layout for vertical reading/gaming.
        sdmc_mode: 'copy' (isolated copy of source SDMC), 'direct' (in-place), or 'isolated' (empty).
        source_sdmc: Path to source SDMC folder. If None, profile or Azahar's configured SDMC is used.
        profile_path: Optional path to a profile YAML (e.g. examples/3dslibris/profile.yaml).
        app_logs: Optional SDMC log paths or globs to tail and save (e.g. ['3ds/my_app/*.log', 'trace.txt']).
        log_archive_dir: Optional directory where mcp_logs are saved (defaults to <azahar_dir>/mcp_logs).
        enable_gdb: Enable GDB stub for low-level debugging.
        gdb_port: GDB port if enabled.
        movie_play: Optional path to a .ctm movie to replay.
        movie_record: Optional path to record a .ctm movie to.
        movie_author: Optional author name stored in the recorded movie.
    """
    rom = Path(rom_path).expanduser().resolve()
    if not rom.exists():
        raise FileNotFoundError(f"ROM not found: {rom}")
    if sdmc_mode not in SDMC_MODES:
        raise ValueError(f"sdmc_mode must be one of {sorted(SDMC_MODES)}, got {sdmc_mode!r}")

    if state.attached:
        raise RuntimeError("Disconnect the attached instance before launching an emulator")

    exe = find_azahar()
    profile = load_profile(profile_path)

    if state.process or state.dsu or state.session:
        azahar_stop()
    purge_stale_sessions()

    session = prepare_session(
        rom,
        profile,
        is_new_3ds=is_new_3ds,
        upright_screen=upright_screen,
        sdmc_mode=sdmc_mode,
        source_sdmc=source_sdmc,
        app_logs=app_logs,
        log_archive_dir=log_archive_dir,
        gdb_port=gdb_port if enable_gdb else None,
        exe=exe,
    )
    state.session = session
    state.logs = session.logs
    state.elf = session.elf

    try:
        # Start DSU Touch server
        state.dsu = DsuServer()
        state.dsu.start()

        # Launch process (always via .app bundle on macOS)
        launch_opts = LaunchOptions(
            rom=rom,
            movie_play=Path(movie_play).expanduser().resolve() if movie_play else None,
            movie_record=Path(movie_record).expanduser().resolve() if movie_record else None,
            movie_author=movie_author,
            gdb_port=gdb_port if enable_gdb else None,
        )
        proc = AzaharProcess(exe, session.sandbox, launch_opts)
        state.process = proc
        proc.start()
    except BaseException:
        azahar_stop()
        raise

    # Setup RPC client
    state.rpc = AzaharRpc(timeout=0.5)

    # Check for mailbox
    state.mailbox = None
    if state.elf:
        mb_sym = state.elf.lookup(SYMBOL)
        if mb_sym:
            state.mailbox = Mailbox(state.rpc, mb_sym.address)

    # With its GDB stub enabled, Azahar holds the app at its entry point until
    # a debugger attaches and continues, so attach now and let it run.
    gdb_status = None
    state.gdb = None
    if enable_gdb:
        state.gdb = GdbClient(port=gdb_port)
        gdb_status = _gdb_attach_and_run(state.gdb, proc)

    result = {
        "status": "launched",
        "pid": proc.pid,
        "app_name": session.app_name,
        "session_root": str(session.sandbox.root),
        "sdmc_dir": str(session.sandbox.sdmc_dir),
        "mcp_logs_dir": str(session.log_dir),
        "watched_logs": [n for n, _ in session.named_logs],
        "is_new_3ds": is_new_3ds,
        "has_elf": state.elf is not None,
        "has_mailbox": state.mailbox is not None,
        "archived_pre_logs": session.archived_pre_logs,
    }
    if gdb_status is not None:
        result["gdb"] = gdb_status
    return result


def _gdb_attach_and_run(gdb: GdbClient, proc: AzaharProcess, timeout: float = 20.0) -> str:
    """Attach to Azahar's GDB stub as soon as it listens, then resume the app."""
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline and proc.running():
        try:
            gdb.connect()
            gdb.continue_execution()
            return "attached"
        except (OSError, GdbError) as exc:
            gdb.disconnect()
            last_error = exc
            time.sleep(0.25)
    return (f"not attached ({last_error}); the app stays at its entry point until "
            "azahar_debug_inspect('continue') succeeds")


@mcp.tool()
def azahar_attach(elf_path: str | None = None, log_path: str | None = None,
                  rpc_port: int = RPC_DEFAULT_PORT) -> dict[str, Any]:
    """Connect to a local Azahar with RPC enabled and a game already running."""
    if state.attached or state.process is not None:
        raise RuntimeError("Stop or disconnect the current session before attaching")
    if not 1 <= rpc_port <= 65535:
        raise ValueError("Invalid RPC port")
    elf = ElfInspector(Path(elf_path).expanduser().resolve()) if elf_path else None
    logs = LogSet()
    if log_path:
        path = Path(log_path).expanduser().resolve(strict=True)
        if not path.is_file():
            raise ValueError("log_path must be the Azahar log file")
        logs.add("azahar", path, from_end=True)
    rpc = AzaharRpc(port=rpc_port, timeout=0.5)
    try:
        processes = rpc.process_list()
        if not processes:
            raise RuntimeError("Start a game in Azahar before attaching")
        output = Path(tempfile.mkdtemp(prefix="azahar-attach-"))
    except BaseException:
        rpc.close()
        raise
    state.attached = True
    state.attached_output = output
    state.session = None
    state.rpc = rpc
    state.elf = elf
    state.logs = logs
    symbol = elf.lookup(SYMBOL) if elf else None
    state.mailbox = Mailbox(rpc, symbol.address) if symbol else None
    return {"status": "attached", "session_root": str(output),
            "processes": [process.to_dict() for process in processes]}


@mcp.tool()
def azahar_stop(label: str = "", keep_sandbox: bool = False) -> dict[str, Any]:
    """Stop Azahar, save logs into mcp_logs, and delete the session sandbox.

    Args:
        label: Optional label: this snapshot's logs go into <session folder>/<label>/
            instead of the session folder's root.
        keep_sandbox: Keep the sandbox (SD copy, config) on disk for inspection.
            Kept sandboxes are purged by a later launch once they are 24 hours old.
    """
    if state.attached:
        if state.rpc:
            state.rpc.close()
        output = state.attached_output
        if output is not None:
            with contextlib.suppress(OSError):
                output.rmdir()  # only succeeds when nothing was captured
        state.attached = False
        state.attached_output = None
        state.rpc = None
        state.elf = None
        state.mailbox = None
        state.logs = LogSet()
        return {"status": "detached"}
    proc = state.process
    session = state.session
    try:
        if proc is None:
            if session is not None and not keep_sandbox:
                cleanup_sandbox(session.sandbox)
            return {"status": "not_running"}
        movie_mode = proc.opts.movie_play or proc.opts.movie_record
        log = session.sandbox.azahar_log if session is not None else None

        def safe_to_kill() -> bool:
            # The movie is over or saved; only a modal Azahar dialog is left.
            report = movie_report(log)
            return report["finished"] or report["saved"]

        rc = (proc.stop(safe_to_kill=safe_to_kill if movie_mode and log else None)
              if proc.running() else proc.returncode())
        if proc.running():
            raise RuntimeError("Azahar is still running after stop")
        result: dict[str, Any] = {"status": "stopped", "returncode": rc, "archived_logs": {}}
        if session is not None:
            result["archived_logs"] = archive_session_logs(session, proc, label=label)
            report = movie_report(log)
            if proc.opts.movie_play:
                result["movie_playback"] = {"finished": report["finished"],
                                            "out_of_sync": report["out_of_sync"]}
                if report["out_of_sync"]:
                    result["warning"] = (f"{report['out_of_sync']} movie records were out of sync "
                                         "with what the app polled; calibrate the app's timing "
                                         "with azahar_calibrate_timing.")
                elif report["finished"] and rc != 0:
                    result["warning"] = ("The movie had played to its end, so Azahar's modal "
                                         "'Playback Completed' dialog blocked a graceful close "
                                         "and it was force-stopped. Logs are unaffected.")
            if proc.opts.movie_record:
                path = Path(proc.opts.movie_record)
                saved = report["saved"] and path.is_file() and path.stat().st_size > 0
                result["movie_record"] = {"path": str(path), "saved": saved}
                if not saved:
                    result["warning"] = "Azahar did not save the recording."
                elif rc != 0:
                    result["note"] = ("The recording was saved; Azahar's modal 'Movie Saved' "
                                      "dialog then blocked a graceful exit, so it was force-stopped.")
            if keep_sandbox:
                result["sandbox"] = str(session.sandbox.root)
            else:
                result["sandbox_removed"] = cleanup_sandbox(session.sandbox)
        return result
    finally:
        if proc is None or not proc.running():
            state.process = None
            state.session = None
        state.mailbox = None
        if state.dsu:
            state.dsu.stop()
            state.dsu = None
        if state.rpc:
            state.rpc.close()
            state.rpc = None
        if state.gdb:
            state.gdb.disconnect()
            state.gdb = None


@mcp.tool()
def azahar_archive_logs(
    label: str = "",
    extra_sdmc_globs: list[str] | None = None,
) -> dict[str, Any]:
    """Snapshot Azahar logs and homebrew SDMC logs into the session's mcp_logs folder.

    Without a label the snapshot is written at the session folder's root
    (<mcp_logs>/<app>_<timestamp>/); a label writes it to <label>/ inside it.
    """
    if not state.session:
        raise RuntimeError("No active session. Launch Azahar first.")
    return archive_session_logs(state.session, state.process, label=label, extra_globs=extra_sdmc_globs)


@mcp.tool()
def azahar_status() -> dict[str, Any]:
    """Check Azahar status, active process info, and memory mailbox heartbeat."""
    if state.attached:
        try:
            processes = state.rpc.process_list() if state.rpc else []
        except RpcError:
            processes = []
        return {"attached": True, "running": bool(processes),
                "processes": [process.to_dict() for process in processes]}
    if not state.process:
        return {"running": False}

    is_running = state.process.running()
    info: dict[str, Any] = {
        "running": is_running,
        "pid": state.process.pid,
        "returncode": state.process.returncode(),
    }

    if is_running and state.rpc:
        try:
            procs = state.rpc.process_list()
            info["processes"] = [p.to_dict() for p in procs]
        except Exception:
            info["processes"] = []

        if info["processes"] and state.mailbox and state.mailbox.available():
            try:
                info["mailbox"] = state.mailbox.read_state()
            except Exception:
                pass

    if state.dsu:
        info["dsu_connected"] = state.dsu.connected

    return info


def _sdmc_target(sdmc: Path, path: str, *, allow_root: bool = False) -> Path:
    """Map an SDMC-relative path to a lexical path inside ``sdmc``.

    Symlinks are never followed here (``sdmc_link`` entries point at the
    user's real library), so callers can act on the link itself.
    """
    raw = str(path or "").replace("\\", "/")
    if Path(raw).is_absolute() or raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        raise ValueError(f"SDMC path must be relative: {path!r}")
    base = Path(os.path.normpath(sdmc))
    target = Path(os.path.normpath(base / raw))
    if not target.is_relative_to(base):
        raise ValueError(f"SDMC path escapes the SD root: {path!r}")
    if target == base and not allow_root:
        raise ValueError("This action needs a path below the SD root")
    return target


def _sdmc_link_root(sdmc: Path, target: Path) -> Path | None:
    """Return the first symlinked component between ``sdmc`` and ``target``, if any."""
    base = Path(os.path.normpath(sdmc))
    current = base
    for part in target.relative_to(base).parts:
        current = current / part
        if current.is_symlink():
            return current
    return None


def _sdmc_check_resolved(sdmc: Path, target: Path) -> None:
    """Ensure ``target`` resolves inside the SD or inside a linked entry."""
    resolved = target.resolve()
    if resolved.is_relative_to(sdmc.resolve()):
        return
    link = _sdmc_link_root(sdmc, target)
    if link is not None and resolved.is_relative_to(link.resolve()):
        return
    raise ValueError(f"SDMC path resolves outside the SD root: {target}")


@mcp.tool()
def azahar_manage_sdmc(action: str, path: str = "", content: str = "") -> dict[str, Any]:
    """Manage files inside the active sandbox's virtual SDMC.

    Args:
        action: 'list', 'read', 'write', 'delete', or 'clean_cache'.
        path: Path relative to SDMC root (e.g. '3ds/my_app/settings.xml').
        content: Text content when action is 'write'.
    """
    if not state.session:
        raise RuntimeError("No active sandbox. Launch Azahar first.")

    sdmc = Path(os.path.normpath(state.session.sandbox.sdmc_dir))

    if action == "list":
        target = _sdmc_target(sdmc, path, allow_root=True)
        dir_to_list = target if target.is_dir() else sdmc
        if dir_to_list != sdmc:
            _sdmc_check_resolved(sdmc, dir_to_list)
        items = []
        for entry in sorted(dir_to_list.iterdir()):
            items.append({"name": entry.name, "is_dir": entry.is_dir(), "size": entry.stat().st_size})
        return {"items": items, "base": dir_to_list.relative_to(sdmc).as_posix()}

    elif action == "read":
        target = _sdmc_target(sdmc, path)
        if not target.exists():
            raise FileNotFoundError(f"File not found on SDMC: {path}")
        _sdmc_check_resolved(sdmc, target)
        return {"content": target.read_text(encoding="utf-8", errors="replace")}

    elif action == "write":
        target = _sdmc_target(sdmc, path)
        if _sdmc_link_root(sdmc, target) is not None:
            raise ValueError(f"Linked content is read-only: {path}")
        _sdmc_check_resolved(sdmc, target)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return {"status": "written", "bytes": len(content.encode("utf-8"))}

    elif action == "delete":
        target = _sdmc_target(sdmc, path)
        if target.is_symlink():
            target.unlink()
            return {"status": "deleted"}
        if _sdmc_link_root(sdmc, target) is not None:
            raise ValueError(f"Linked content is read-only: {path}")
        if target.exists():
            if target.is_dir():
                shutil.rmtree(target)
            else:
                target.unlink()
            return {"status": "deleted"}
        return {"status": "not_found"}

    elif action == "clean_cache":
        caches_cleared = []
        session = state.session
        cache_paths = session.profile.get("sdmc", {}).get("exclude", []) or [
            f"3ds/{session.app_name}/cache"
        ]
        for c in cache_paths:
            c_dir = _sdmc_target(sdmc, c)
            if _sdmc_link_root(sdmc, c_dir) is not None:
                continue
            if c_dir.is_dir():
                shutil.rmtree(c_dir)
                c_dir.mkdir(parents=True, exist_ok=True)
                caches_cleared.append(c)
        return {"status": "cleaned", "cleared": caches_cleared}

    raise ValueError(f"Unknown action: {action}")


# ===========================================================================
# 2. Input and Scenario Tools
# ===========================================================================


def _input_backend(*, touch: bool = False) -> str:
    """Pick the live input path: debug mailbox, then Azahar RPC v2, then DSU (touch only)."""
    if state.mailbox and state.mailbox.available():
        return "mailbox"
    reason = "no in-app mailbox" if state.mailbox is None else "the in-app mailbox is not answering"
    if state.rpc is None:
        reason += " and RPC is not connected"
    else:
        try:
            state.rpc.require_native()
            return "rpc"
        except RpcError as exc:
            reason += f" and RPC v2 is unavailable ({exc})"
    if touch and state.dsu:
        return "dsu"
    raise RuntimeError(f"No input backend available: {reason}.")


def _settle(after_ms: float) -> None:
    """Idle after an input; at least two frames so the next press is a new edge."""
    time.sleep(max(after_ms, FRAME_MS * 2) / 1000)


def _rpc_hold(buttons: int = 0, touch: tuple[int, int] | None = None, ms: float = 0) -> None:
    rpc = state.rpc
    try:
        rpc.set_input(buttons, touch)
        time.sleep(ms / 1000)
    finally:
        rpc.set_input()


def _rpc_drag(x1: int, y1: int, x2: int, y2: int, ms: float) -> None:
    rpc = state.rpc
    n = max(2, round(ms / FRAME_MS))
    try:
        for i in range(n + 1):
            t = i / n
            rpc.set_input(0, (round(x1 + (x2 - x1) * t), round(y1 + (y2 - y1) * t)))
            time.sleep(ms / n / 1000)
    finally:
        rpc.set_input()
    time.sleep(FRAME_MS * 3 / 1000)


@mcp.tool()
def azahar_press_buttons(
    buttons: list[str] | str,
    hold_ms: float = DEFAULTS["hold_ms"],
    after_ms: float = DEFAULTS["after_ms"],
    times: int = 1,
) -> dict[str, Any]:
    """Press digital 3DS button(s) through the debug mailbox, or Azahar RPC v2 without one.

    Buttons: 'A', 'B', 'X', 'Y', 'L', 'R', 'ZL', 'ZR', 'START', 'SELECT', 'UP', 'DOWN',
    'LEFT', 'RIGHT' (aliases 'DUP', 'DDOWN', 'DLEFT', 'DRIGHT'). The result's
    ``backend`` is 'mailbox' or 'rpc'.
    """
    live_mask(buttons)
    check_duration(hold_ms, "hold_ms")
    check_duration(after_ms, "after_ms")
    count = max(1, int(times))
    with state.native_input_lock:
        _ensure_running()
        backend = _input_backend()
        result: dict[str, Any] = {"status": "pressed", "backend": backend, "times": count}
        if backend == "mailbox":
            for _ in range(count):
                result["state"] = state.mailbox.press(buttons, hold_ms=hold_ms, after_ms=after_ms)
        else:
            mask = native_mask(buttons)
            for _ in range(count):
                _rpc_hold(mask, ms=hold_ms)
                _settle(after_ms)
    return result


@mcp.tool()
def azahar_touch_tap(
    x: int,
    y: int,
    hold_ms: float = DEFAULTS["tap.hold_ms"],
    after_ms: float = DEFAULTS["after_ms"],
) -> dict[str, Any]:
    """Tap the bottom touchscreen at (x, y) coordinates [0..319, 0..239].

    Uses the debug mailbox, then Azahar RPC v2, then the DSU touch server;
    the result's ``backend`` says which.
    """
    validate_coordinates([x, y], "tap")
    check_duration(hold_ms, "hold_ms")
    check_duration(after_ms, "after_ms")
    with state.native_input_lock:
        _ensure_running()
        backend = _input_backend(touch=True)
        result: dict[str, Any] = {"status": "tapped", "backend": backend}
        if backend == "mailbox":
            result["state"] = state.mailbox.tap(x, y, hold_ms=hold_ms, after_ms=after_ms)
        elif backend == "rpc":
            _rpc_hold(touch=(x, y), ms=hold_ms)
            _settle(after_ms)
        else:
            state.dsu.tap(x, y, hold_ms=int(hold_ms))
            time.sleep(after_ms / 1000)
    return result


@mcp.tool()
def azahar_touch_drag(
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    duration_ms: float = DEFAULTS["drag.ms"],
) -> dict[str, Any]:
    """Drag on the bottom touchscreen from (x1, y1) to (x2, y2).

    Uses the debug mailbox, then Azahar RPC v2, then the DSU touch server;
    the result's ``backend`` says which.
    """
    validate_coordinates([x1, y1], "drag")
    validate_coordinates([x2, y2], "drag")
    check_duration(duration_ms, "duration_ms")
    with state.native_input_lock:
        _ensure_running()
        backend = _input_backend(touch=True)
        if backend == "mailbox":
            state.mailbox.drag(x1, y1, x2, y2, ms=duration_ms)
        elif backend == "rpc":
            _rpc_drag(x1, y1, x2, y2, duration_ms)
        else:
            state.dsu.drag(x1, y1, x2, y2, ms=int(duration_ms))
    return {"status": "dragged", "backend": backend}


def _native_input_mask(buttons, touch, circle_pad, hold_ms) -> int:
    if touch is not None:
        validate_coordinates(touch, "touch")
    if circle_pad is not None:
        validate_coordinates(circle_pad, "circle_pad")  # ±CIRCLE_MAX
    if not math.isfinite(hold_ms) or not 0 < hold_ms <= 60_000:
        raise ValueError("hold_ms must be positive and at most 60000")
    if buttons is not None and not (isinstance(buttons, str) or
            isinstance(buttons, list) and all(isinstance(key, str) for key in buttons)):
        raise ValueError("buttons must be a name or a list of names")
    if not buttons and touch is None and circle_pad is None:
        raise ValueError("Provide buttons, touch or circle_pad")

    return native_mask(buttons) if buttons else 0


@mcp.tool()
def azahar_native_input(
    buttons: list[str] | str | None = None,
    touch: tuple[int, int] | None = None,
    circle_pad: tuple[int, int] | None = None,
    hold_ms: float = DEFAULTS["hold_ms"],
) -> dict[str, Any]:
    """Hold button, touch and/or Circle Pad input through Azahar RPC v2, then release it."""
    mask = _native_input_mask(buttons, touch, circle_pad, hold_ms)
    with state.native_input_lock:
        _ensure_running()
        rpc = state.rpc
        if rpc is None:
            raise RuntimeError("RPC server is not connected.")
        rpc.require_native()
        try:
            rpc.set_input(mask, touch, circle_pad)
            time.sleep(hold_ms / 1000)
        finally:
            rpc.set_input()
        _ensure_running()
    return {"status": "released", "backend": "rpc"}


_FORMATS = {"u8": "<B", "u16": "<H", "u32": "<I", "u64": "<Q"}
_MEMORY_SIZES = {name: struct.calcsize(fmt) for name, fmt in _FORMATS.items()}
_MEMORY_OPERATORS = {
    "eq": operator.eq, "ne": operator.ne, "lt": operator.lt,
    "le": operator.le, "gt": operator.gt, "ge": operator.ge,
}


def _memory_size(format, size) -> int:
    """Validate a read format and return the size (defaulting to the format's width)."""
    if format not in _FORMATS and format not in {"cstring", "bytes"}:
        raise ValueError(f"Unsupported memory format: {format!r}")
    if size is None:
        size = _MEMORY_SIZES.get(format)
    minimum = _MEMORY_SIZES.get(format, 1)
    if type(size) is not int or not minimum <= size <= 4096:
        raise ValueError(f"Specify a valid memory size for {format} ({minimum}..4096)")
    return size


def _memory_options(value, op, format, size, timeout, poll_ms) -> int:
    size = _memory_size(format, size)
    if op not in _MEMORY_OPERATORS and op != "changed":
        raise ValueError(f"Unsupported comparison: {op!r}")
    expected_type = int if format in _MEMORY_SIZES else str
    if op == "changed":
        if value is not None:
            raise ValueError("changed compares against the first observed value")
    elif type(value) is not expected_type:
        raise ValueError(f"{format} requires an expected {expected_type.__name__}")
    if not math.isfinite(timeout) or not 0 <= timeout <= 300 or not 1 <= poll_ms <= 5000:
        raise ValueError("Specify timeout in 0..300 seconds and poll_ms in 1..5000")
    return size


@mcp.tool()
def azahar_wait_memory(target: str, value: int | str | None = None, op: str = "eq",
                       format: str = "u32", size: int | None = None,
                       timeout: float = 5, poll_ms: float = 50) -> dict[str, Any]:
    """Wait for a memory comparison or a change from the first observed value."""
    size = _memory_options(value, op, format, size, timeout, poll_ms)
    deadline = time.monotonic() + timeout
    result = azahar_read_memory(target, size, format)
    compare = operator.ne if op == "changed" else _MEMORY_OPERATORS[op]
    expected = result["value"] if op == "changed" else value
    while not compare(result["value"], expected):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if op == "eq":
                message = f"expected {expected!r}, got {result['value']!r}"
            else:
                message = f"condition {op} {expected!r} failed, last value {result['value']!r}"
            exc = TimeoutError(f"{target}: {message}")
            exc.observed = result
            raise exc
        time.sleep(min(poll_ms / 1000, remaining))
        result = azahar_read_memory(target, size, format)
    return result


def _check_slot(slot, timeout) -> None:
    if (type(slot) is not int or not 0 <= slot <= 10 or isinstance(timeout, bool)
            or not isinstance(timeout, (int, float)) or not 0 < timeout <= 120):
        raise ValueError("Specify slot 0..10 and timeout in (0, 120] seconds")


def _check_state_options(options: dict) -> None:
    if options.keys() - {"slot", "timeout"}:
        raise ValueError("Specify slot 0..10 and timeout in (0, 120] seconds")
    _check_slot(options.get("slot"), options.get("timeout", 20))


def _savestate(slot: int, *, load: bool, timeout: float) -> dict[str, Any]:
    _ensure_running()
    _check_slot(slot, timeout)
    if not state.rpc or "azahar" not in state.logs.streams:
        raise RuntimeError("Save states require RPC v2 and an Azahar log (attach with log_path)")
    rpc = state.rpc
    logs = LogSet()
    logs.add("azahar", state.logs.streams["azahar"].path, from_end=True)
    action = "load" if load else "save"
    error = "Error loading:" if load else "Error saving:"
    deadline = time.monotonic() + timeout
    rpc.request_state(slot, load=load)
    event = logs.wait_for(
        f"{action.title()} completed|{error}",
        timeout=max(0, deadline - time.monotonic()),
        alive=_alive,
    )
    if not event:
        raise TimeoutError(f"Azahar did not confirm {action} of slot {slot}; inspect its Core logs")
    if f"{action.title()} completed" not in event["line"]:
        raise RuntimeError(event["line"])
    if load:
        rpc.reset_process()
        while time.monotonic() < deadline:
            try:
                if rpc.process_list():
                    return {"status": "loaded", "slot": slot}
            except RpcError:
                pass
            time.sleep(0.05)
        raise TimeoutError(f"Azahar RPC did not return after loading slot {slot}")
    return {"status": "saved", "slot": slot}


@mcp.tool()
def azahar_save_state(slot: int, timeout: float = 20) -> dict[str, Any]:
    """Save an Azahar state and wait for completion in the emulator log."""
    with state.native_input_lock:
        return _savestate(slot, load=False, timeout=timeout)


@mcp.tool()
def azahar_load_state(slot: int, timeout: float = 20) -> dict[str, Any]:
    """Load an Azahar state and wait for the emulator and RPC to be ready."""
    with state.native_input_lock:
        return _savestate(slot, load=True, timeout=timeout)


def _memory_arguments(action, spec):
    if action == "assert_memory":
        if set(spec) - {"target", "equals", "format", "size"} or "equals" not in spec:
            raise ValueError("assert_memory requires target and equals, with optional format and size")
        spec = {**spec, "value": spec["equals"], "timeout": 0}
        del spec["equals"]
    bound = inspect.signature(azahar_wait_memory).bind(**spec)
    bound.apply_defaults()
    args = dict(bound.arguments)
    if not isinstance(args["target"], str) or not args["target"].strip():
        raise ValueError("Memory target must be a nonempty string")
    _memory_options(**{key: value for key, value in args.items() if key != "target"})
    return args


def _memory_address(target, elf):
    return resolve_address(target, elf)


def _bound_arguments(func, options: dict) -> dict:
    bound = inspect.signature(func).bind(**options)
    bound.apply_defaults()
    return dict(bound.arguments)


def _live_checks(elf: ElfInspector | None) -> dict:
    """Live-only step checks that need this server's tools or the session ELF."""
    def memory(action):
        return lambda value: _memory_address(_memory_arguments(action, value)["target"], elf)

    return {
        "native_input": lambda value: _native_input_mask(**_bound_arguments(azahar_native_input, value)),
        "assert_memory": memory("assert_memory"),
        "wait_memory": memory("wait_memory"),
        "save_state": _check_state_options,
        "load_state": _check_state_options,
    }


def validate_live_scenario(steps, elf: ElfInspector | None = None) -> None:
    """Check all live steps before executing any input or assertions."""
    validate_scenario(steps, live=True, checks=_live_checks(elf))


def _run_live_step(action, step):
    value = step[action]
    if action == "native_input":
        return azahar_native_input(**value)
    if action in {"assert_memory", "wait_memory"}:
        try:
            return azahar_wait_memory(**_memory_arguments(action, value))
        except TimeoutError as exc:
            if action == "wait_memory":
                raise
            error = RuntimeError(str(exc))
            error.observed = getattr(exc, "observed", None)
            raise error from exc
    if action == "save_state":
        return azahar_save_state(**value)
    if action == "load_state":
        return azahar_load_state(**value)
    if action == "wait":
        time.sleep(float(value) / 1000)
    elif action == "wait_log":
        match = state.logs.wait_for(value, timeout=step_option(step, action, "timeout"), alive=_alive)
        if match is None:
            raise TimeoutError(f"No log line matched {value!r} before timeout or emulator exit")
        return match
    elif action in {"press", "hold"}:
        hold = step_option(step, action, "hold_ms" if action == "press" else "ms")
        return azahar_press_buttons(value, hold_ms=hold, after_ms=step_option(step, action, "after_ms"),
                                    times=step.get("times", 1))
    elif action == "tap":
        return azahar_touch_tap(*value, hold_ms=step_option(step, action, "hold_ms"),
                                after_ms=step_option(step, action, "after_ms"))
    elif action == "drag":
        result = azahar_touch_drag(*value[0], *value[1], duration_ms=step_option(step, action, "ms"))
        time.sleep(step_option(step, action, "after_ms") / 1000)
        return result
    elif action == "screenshot":
        return azahar_screenshot(**(value if isinstance(value, dict) else {}))
    return {}


def _run_live_scenario(steps):
    report = {"status": "failed", "mode": "live", "steps_executed": 0, "steps": []}

    def run(items, prefix=""):
        for index, step in enumerate(items, 1):
            path = f"{prefix}{index}"
            action = validate_step(step, live=True)
            if action == "repeat":
                for iteration in range(1, step["repeat"] + 1):
                    run(step["steps"], f"{path}[{iteration}].")
            elif action is not None:
                entry = {"step": path, "action": action}
                if "label" in step:
                    entry["label"] = step["label"]
                report["steps"].append(entry)
                started = time.monotonic()
                try:
                    _ensure_running()
                    entry["result"] = _run_live_step(action, step)
                    _ensure_running()
                except Exception as exc:
                    entry.update(status="failed", error=str(exc))
                    if getattr(exc, "observed", None) is not None:
                        entry["result"] = exc.observed
                    error = type(exc)(f"Step {path}: {exc}") if isinstance(
                        exc, (RuntimeError, TimeoutError, ValueError, TypeError, KeyError)
                    ) else RuntimeError(f"Step {path}: {exc}")
                    report["error"] = str(error)
                    error.scenario_report = report
                    raise error from exc
                else:
                    entry["status"] = "completed"
                    report["steps_executed"] += 1
                finally:
                    entry["duration_ms"] = round((time.monotonic() - started) * 1000, 2)

    run(steps)
    report["status"] = "completed"
    return report


def azahar_run_scenario(
    scenario_path: str | None = None,
    steps: list[dict] | None = None,
    mode: str = "auto",
) -> dict[str, Any]:
    """Execute a test scenario (from a YAML file or steps list).

    In 'live' mode, steps are executed on the running Azahar instance.
    In 'movie' mode, steps are compiled to a .ctm TAS movie for later playback.
    """
    if mode not in {"auto", "live", "movie"}:
        raise ValueError(f"Unsupported scenario mode: {mode!r}")
    if scenario_path:
        scenario_steps = read_scenario(scenario_path)
    elif steps:
        scenario_steps = steps
    else:
        raise ValueError("Must provide either scenario_path or steps.")

    if not isinstance(scenario_steps, list) or not scenario_steps:
        raise ValueError("Provide a nonempty list of scenario steps.")

    use_live = (mode == "live") or (mode == "auto" and (state.attached or (state.process and state.process.running())))

    if use_live:
        validate_live_scenario(scenario_steps, state.elf)
        _ensure_running()
        return _run_live_scenario(scenario_steps)
    else:
        # Compile to .ctm movie
        movie, dur = compile_steps(scenario_steps, timing=state.session.timing if state.session else None,
                                   tail_ms=HOLD_OPEN_MS)
        # Not in the sandbox: launching with movie_play stops the current
        # session first, which deletes its sandbox.
        if state.session is not None:
            movie_dir = state.session.log_dir / "movies"
            movie_dir.mkdir(parents=True, exist_ok=True)
        else:
            movie_dir = Path(tempfile.mkdtemp(prefix="azahar-movie-"))
        movie_path = movie_dir / f"scenario_{uuid4().hex[:8]}.ctm"
        movie.save(movie_path)

        return {
            "status": "compiled_movie",
            "mode": "movie",
            "movie_path": str(movie_path),
            "duration_ms": dur,
            "hold_open_ms": HOLD_OPEN_MS,
            "records": len(movie.states),
            "hint": "Launch with movie_play and call azahar_stop within hold_open_ms after the "
                    "scenario's input ends: a movie that plays to its end opens Azahar's modal "
                    "'Playback Completed' dialog, which forces a kill on stop.",
        }


@mcp.tool(name="azahar_run_scenario")
def _mcp_run_scenario(scenario_path: str | None = None, steps: list[dict] | None = None,
                      mode: str = "auto") -> CallToolResult:
    """Run a YAML scenario and return step timings, results and artifact paths."""
    try:
        report = azahar_run_scenario(scenario_path, steps, mode)
    except Exception as exc:
        report = getattr(exc, "scenario_report", None) or {
            "status": "failed", "error": str(exc), "steps_executed": 0, "steps": [],
        }
    return _tool_result(report)


@mcp.tool()
def azahar_record_movie(output_path: str, author: str = "azahar-mcp") -> dict[str, Any]:
    """Launch Azahar in TAS movie recording mode to create a reusable .ctm."""
    out = Path(output_path).expanduser().resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    return {
        "status": "ready_to_record",
        "command_hint": f"Launch using azahar_launch with movie_record='{out}' and movie_author='{author}'",
    }


@mcp.tool()
def azahar_calibrate_timing(movie_path: str, profile_path: str | None = None,
                            write: bool = False) -> dict[str, Any]:
    """Fit the record timing of a movie recorded from the target app.

    Movie mode needs the app's exact record interleaving (pad, touch and any
    sensor streams such as IR:RST or the accelerometer). Record a short
    movie of the app with azahar_launch(movie_record=...) or
    ``azahar-mcp-run record``, then pass it here. The fit is verified
    against the movie and fails if it does not reproduce it exactly.

    Args:
        movie_path: Path to a .ctm movie recorded by Azahar from the target app.
        profile_path: Optional profile YAML to store the result in.
        write: True to write the result as ``timing:`` into profile_path
            (other profile keys are kept; the file is created if missing).
    """
    return calibrate_timing(movie_path, profile_path, write)


@mcp.tool()
def azahar_decompile_movie(movie_path: str) -> dict[str, Any]:
    """Turn a .ctm movie into movie-mode scenario steps (hold/circle/tap/drag/wait).

    The steps are valid for azahar_run_scenario(mode='movie'); Circle Pad
    values are clamped to ±154.
    """
    steps = decompile_movie(movie_path)
    return {"movie_path": str(Path(movie_path).expanduser().resolve()), "steps": steps,
            "step_count": len(steps)}


# ===========================================================================
# 3. Logs and Telemetry Tools
# ===========================================================================


@mcp.tool()
def azahar_read_logs(
    streams: list[str] | str | None = None,
    pattern: str | None = None,
    max_lines: int = 100,
    from_start: bool = False,
) -> dict[str, list[str]]:
    """Read new or all lines from application and emulator log streams."""
    if from_start:
        return state.logs.read_session(names=streams, pattern=pattern, max_lines=max_lines)
    return state.logs.read_new(names=streams, pattern=pattern, max_lines=max_lines)


@mcp.tool()
def azahar_wait_for_log(
    pattern: str,
    streams: list[str] | str | None = None,
    timeout_s: float = DEFAULTS["wait_log.timeout"],
) -> dict[str, Any]:
    """Block until a log line matching pattern (regex) appears."""
    res = state.logs.wait_for(pattern, names=streams, timeout=timeout_s, alive=_alive)
    if res is None:
        return {"matched": False, "timeout": True}
    return {"matched": True, "stream": res["stream"], "line": res["line"]}


@mcp.tool()
def azahar_analyze_perf(
    stream: str = "app_log",
    stage_filter: str | None = None,
) -> dict[str, Any]:
    """Analyze PERF telemetry lines and calculate latency & memory stats."""
    lines_dict = state.logs.read_session(names=[stream], max_lines=2000)
    lines = lines_dict.get(stream, [])
    summary = summarize(lines, stage_filter=stage_filter)

    # Check for external script hook in profile
    script_hook = (state.session.profile if state.session else {}).get("perf", {}).get("script")
    if script_hook:
        log_file = state.logs.streams[stream].path if stream in state.logs.streams else None
        if log_file and log_file.exists():
            ext = run_external(script_hook, log_file)
            summary["external_report"] = ext

    return summary


# ===========================================================================
# 4. Memory, ELF and GDB Tools
# ===========================================================================


@mcp.tool()
def azahar_find_symbols(pattern: str, limit: int = 30) -> list[dict[str, Any]]:
    """Search C++ symbols in the application's ELF file."""
    if not state.elf:
        raise RuntimeError("No ELF symbols loaded.")
    syms = state.elf.find(pattern, limit=limit)
    return [s.to_dict() for s in syms]


@mcp.tool()
def azahar_read_memory(
    target: str,
    size: int | None = None,
    format: str = "u32",
) -> dict[str, Any]:
    """Read live 3DS memory by symbol, 0x address or decimal address over UDP RPC.

    Formats: 'u8', 'u16', 'u32', 'u64', 'cstring', 'bytes'. ``size`` defaults
    to the width of the integer formats and must be given for cstring/bytes.
    """
    size = _memory_size(format, size)
    addr = _memory_address(target, state.elf)
    _ensure_running()
    if not state.rpc:
        raise RuntimeError("RPC server is not connected.")

    raw = state.rpc.read(addr, size)
    res: Any
    if format in _FORMATS:
        if len(raw) < _MEMORY_SIZES[format]:
            raise RuntimeError(f"Short read at 0x{addr:08X}: got {len(raw)} bytes")
        res = struct.unpack_from(_FORMATS[format], raw)[0]
    elif format == "cstring":
        res = raw.split(b"\0")[0].decode("utf-8", "replace")
    else:
        res = raw.hex()

    return {"address": f"0x{addr:08X}", "format": format, "value": res}


def _memory_bytes(data: str | int, format: str) -> bytes:
    """Encode ``data`` for azahar_write_memory; integers must fit the format."""
    if format in _FORMATS:
        if isinstance(data, bool):
            raise ValueError(f"{format} requires an integer value")
        value = data if isinstance(data, int) else int(str(data).strip(), 0)
        limit = 1 << (8 * _MEMORY_SIZES[format])
        if not 0 <= value < limit:
            raise ValueError(f"{value} does not fit in {format} (0..{limit - 1:#x})")
        return struct.pack(_FORMATS[format], value)
    if format == "cstring":
        return str(data).encode("utf-8") + b"\0"
    if format == "bytes":
        return bytes.fromhex(str(data))
    raise ValueError(f"Unsupported memory format: {format!r}")


@mcp.tool()
def azahar_write_memory(
    target: str,
    data: str,
    format: str = "u32",
) -> dict[str, Any]:
    """Write live 3DS memory by symbol, 0x address or decimal address over UDP RPC.

    Formats: 'u8', 'u16', 'u32', 'u64' (integer text such as '42' or '0x2A'),
    'cstring' (NUL appended) and 'bytes' (hex string).
    """
    raw_bytes = _memory_bytes(data, format)
    addr = _memory_address(target, state.elf)
    _ensure_running()
    if not state.rpc:
        raise RuntimeError("RPC server is not connected.")

    state.rpc.write(addr, raw_bytes)
    return {"status": "written", "address": f"0x{addr:08X}", "bytes": len(raw_bytes)}


@mcp.tool()
def azahar_debug_inspect(action: str = "backtrace") -> dict[str, Any]:
    """Pause/resume the app or read its registers and backtrace via Azahar's GDB stub.

    Launch with enable_gdb=True (the app is attached and running afterwards).
    Call 'pause' before 'registers' or 'backtrace': while the app runs they
    show the last saved context of its main thread, not live CPU state.
    """
    if not state.gdb:
        raise RuntimeError("GDB client not enabled. Launch with enable_gdb=True.")

    state.gdb.connect()
    if action == "pause":
        state.gdb.pause()
        return {"status": "paused"}
    elif action == "continue":
        state.gdb.continue_execution()
        return {"status": "resumed"}
    elif action == "registers":
        regs = state.gdb.read_registers()
        return {"registers": {k: f"0x{v:08X}" for k, v in regs.items()}}
    elif action == "backtrace":
        bt = state.gdb.backtrace(elf=state.elf)
        return {"backtrace": bt}
    raise ValueError(f"Unknown action: {action}")


# ===========================================================================
# 5. Visual Capture Tools
# ===========================================================================


def _screenshot_dir() -> Path:
    """Where screenshots go: the session's mcp_logs folder (it outlives the sandbox)."""
    if state.attached and state.attached_output is not None:
        root = state.attached_output
    elif state.session is not None:
        root = state.session.log_dir
    else:
        raise RuntimeError("No active session.")
    out = root / "screenshots"
    out.mkdir(parents=True, exist_ok=True)
    return out


def azahar_screenshot(
    split: bool = True,
    upright: bool | None = None,
    backend: str = "window",
) -> dict[str, Any]:
    """Capture the Azahar window or the emulated frame (RPC v2).

    ``upright`` (how to split the screens) defaults to the session's
    ``upright_screen`` launch setting.
    """
    _ensure_running()
    if upright is None:
        upright = bool(state.session and state.session.upright_screen)
    out_file = _screenshot_dir() / f"shot_{uuid4().hex}.png"
    if backend == "window":
        if state.process is None:
            raise RuntimeError("Use backend=rpc to capture an attached emulator")
        capture_window(state.process.pid, out_file)
    elif backend == "rpc":
        if state.rpc is None:
            raise RuntimeError("RPC server is not connected.")
        png = state.rpc.screenshot()
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_bytes(png)
    else:
        raise ValueError(f"Unsupported screenshot backend: {backend!r}")

    res: dict[str, Any] = {"full": str(out_file)}
    if split and out_file.exists() and out_file.stat().st_size > 0:
        top, bottom = split_screens(out_file, upright=upright, window_chrome=backend == "window")
        res["top"] = str(top)
        res["bottom"] = str(bottom)

    return res



def _tool_result(result, image_path=None) -> CallToolResult:
    content = [{"type": "text", "text": json.dumps(result)}]
    if image_path:
        with Path(image_path).open("rb") as image:
            content.append({"type": "image", "mimeType": "image/png",
                            "data": base64.b64encode(image.read()).decode("ascii")})
    return CallToolResult.model_validate({
        "content": content, "structuredContent": result, "isError": result.get("status") == "failed",
    })


@mcp.tool(name="azahar_screenshot")
def _mcp_screenshot(split: bool = True, upright: bool | None = None, backend: str = "window",
                     inline: bool = True) -> CallToolResult:
    """Capture Azahar. Return PNG paths and, by default, the full image in the response.

    ``upright`` defaults to the session's ``upright_screen`` launch setting.
    """
    result = azahar_screenshot(split, upright, backend)
    return _tool_result(result, result["full"] if inline else None)


def main() -> None:
    mcp.run("stdio")


if __name__ == "__main__":
    main()
