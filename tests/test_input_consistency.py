"""Live and movie modes share defaults, validation, the button table and input backends."""

import inspect
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from azahar_mcp import server
from azahar_mcp.debug.rpc_client import RpcError
from azahar_mcp.input import buttons
from azahar_mcp.input.ctm_format import (
    CIRCLE_MAX,
    HID_RATE_HZ,
    MovieBuilder,
    button_mask,
    compile_steps,
    mask_to_buttons,
    ms_to_ticks,
)
from azahar_mcp.input.live_buttons import key_mask
from azahar_mcp.input.scenario import DEFAULTS, validate_scenario
from azahar_mcp.session import PreparedSession, archive_session_logs

# --- defaults -----------------------------------------------------------------


def _ticks(ms):
    return ms_to_ticks(ms)


@pytest.mark.parametrize(("step", "expected"), [
    ({"press": "A"}, _ticks(DEFAULTS["hold_ms"]) + _ticks(DEFAULTS["after_ms"])),
    ({"hold": "A"}, _ticks(DEFAULTS["hold.ms"]) + _ticks(DEFAULTS["after_ms"])),
    ({"tap": [10, 10]}, _ticks(DEFAULTS["tap.hold_ms"]) + _ticks(DEFAULTS["after_ms"])),
    ({"drag": [[0, 0], [100, 100]]}, _ticks(DEFAULTS["drag.ms"]) + 1 + _ticks(DEFAULTS["drag.after_ms"])),
    ({"circle": [CIRCLE_MAX, -CIRCLE_MAX]}, _ticks(DEFAULTS["circle.ms"]) + _ticks(DEFAULTS["after_ms"])),
])
def test_movie_uses_shared_defaults(step, expected):
    builder = MovieBuilder()
    builder.step(step)
    assert len(builder.ticks) == expected
    _, duration = compile_steps([step])
    assert duration == pytest.approx(expected * 1000 / HID_RATE_HZ)


def test_live_defaults_and_movie_after_ms():
    assert DEFAULTS == {"hold_ms": 100, "after_ms": 150, "hold.ms": 1000, "tap.hold_ms": 80,
                        "drag.ms": 400, "drag.after_ms": 150, "circle.ms": 300, "wait_log.timeout": 30}
    assert not hasattr(MovieBuilder, "DEFAULT_AFTER_MS")
    params = inspect.signature(server.azahar_wait_for_log).parameters
    assert params["timeout_s"].default == DEFAULTS["wait_log.timeout"]
    assert inspect.signature(server.azahar_touch_drag).parameters["duration_ms"].default == DEFAULTS["drag.ms"]


class RecordingMailbox:
    def __init__(self):
        self.calls = []

    def available(self):
        return True

    def press(self, names, hold_ms, after_ms):
        self.calls.append(("press", hold_ms, after_ms))
        return {}

    def tap(self, x, y, hold_ms, after_ms):
        self.calls.append(("tap", hold_ms, after_ms))
        return {}

    def drag(self, x1, y1, x2, y2, ms):
        self.calls.append(("drag", ms))


def test_live_scenario_uses_shared_defaults(monkeypatch):
    mailbox = RecordingMailbox()
    sleeps, waits = [], []
    monkeypatch.setattr(server, "state", server.State())
    server.state.process = SimpleNamespace(running=lambda: True)
    server.state.mailbox = mailbox
    server.state.logs = SimpleNamespace(
        wait_for=lambda pattern, timeout, alive: waits.append(timeout) or {"line": pattern})
    monkeypatch.setattr(server.time, "sleep", sleeps.append)
    report = server.azahar_run_scenario(steps=[
        {"press": "A"}, {"hold": "B"}, {"tap": [1, 2]}, {"drag": [[0, 0], [5, 5]]}, {"wait_log": "X"},
    ], mode="live")
    assert report["status"] == "completed"
    assert mailbox.calls == [
        ("press", DEFAULTS["hold_ms"], DEFAULTS["after_ms"]),
        ("press", DEFAULTS["hold.ms"], DEFAULTS["after_ms"]),
        ("tap", DEFAULTS["tap.hold_ms"], DEFAULTS["after_ms"]),
        ("drag", DEFAULTS["drag.ms"]),
    ]
    assert sleeps == [DEFAULTS["drag.after_ms"] / 1000]
    assert waits == [DEFAULTS["wait_log.timeout"]]
    assert {step["result"]["backend"] for step in report["steps"][:4]} == {"mailbox"}


# --- buttons ------------------------------------------------------------------


def test_live_and_movie_masks_agree_on_shared_buttons():
    shared = buttons.LIVE_BUTTONS & buttons.MOVIE_BUTTONS
    assert {"A", "B", "X", "Y", "L", "R", "START", "SELECT", "UP", "DOWN", "LEFT", "RIGHT"} <= shared
    for name in [*shared, *buttons.ALIASES]:
        assert key_mask(name) == button_mask([name]) == button_mask(name.lower())
    assert key_mask("DRIGHT") == key_mask("RIGHT") == 1 << 4
    assert buttons.NATIVE_BUTTON_MASK == 0xCFFF
    assert buttons.MOVIE_BUTTON_MASK == 0x3FFF


def test_decompile_names_stay_canonical():
    assert mask_to_buttons(button_mask(["DRIGHT", "DUP", "A"])) == ["A", "RIGHT", "UP"]


@pytest.mark.parametrize(("call", "message"), [
    (lambda: key_mask("TYPO"), r"unknown button 'TYPO' \(valid for live input: A, B"),
    (lambda: button_mask(["ZL"]), r"button 'ZL' is not supported in movies"),
    (lambda: buttons.native_mask(["A", "CPAD_UP"]), r"CPAD_UP cannot be sent as native buttons"),
])
def test_button_errors_are_informative(call, message):
    with pytest.raises(ValueError, match=message):
        call()


# --- movie validation ---------------------------------------------------------


@pytest.mark.parametrize(("steps", "message"), [
    ([{"circle": [CIRCLE_MAX + 1, 0]}], r"Step 1: Invalid circle coordinates"),
    ([{"circle": [0, 0], "hold_ms": 10}], r"Step 1: Unsupported circle options: \['hold_ms'\]"),
    ([{"circle": [0, 0], "after_ms": -1}], r"after_ms must be a finite nonnegative"),
    ([{"press": "A", "speed": 2}], r"Unsupported press options"),
    ([{"repeat": 1, "steps": [{"tap": [320, 0]}]}], r"Step 1\.1: Invalid tap coordinates"),
    ([{"drag": [[0, 0]]}], r"drag requires a start and end point"),
    ([{"press": "ZL"}], r"not supported in movies"),
    ([{"press": "A", "times": 0}], r"times must be a positive integer"),
    ([{"label": 3, "wait": 1}], r"label must be a string"),
])
def test_movie_validates_options(steps, message):
    with pytest.raises(ValueError, match=message):
        compile_steps(steps)
    with pytest.raises(ValueError, match=message):
        validate_scenario(steps, live=False)


def test_movie_accepts_circle_options():
    builder = MovieBuilder()
    builder.step({"circle": [-CIRCLE_MAX, CIRCLE_MAX], "ms": 50, "after_ms": 0})
    assert len(builder.ticks) == _ticks(50)
    assert (builder.ticks[0].cx, builder.ticks[0].cy) == (-CIRCLE_MAX, CIRCLE_MAX)


def test_live_scenario_rejects_circle_and_bad_options(monkeypatch):
    with pytest.raises(ValueError, match="live action"):
        server.validate_live_scenario([{"circle": [0, 0]}])
    with pytest.raises(ValueError, match="Step 1: Invalid circle_pad coordinates"):
        server.validate_live_scenario([{"native_input": {"circle_pad": [155, 0]}}])
    with pytest.raises(ValueError, match="Step 1: Specify slot"):
        server.validate_live_scenario([{"save_state": {"slot": 11}}])


# --- backends and locking -----------------------------------------------------


class NativeRpc:
    def __init__(self, native=True):
        self.native = native
        self.inputs = []

    def require_native(self):
        if not self.native:
            raise RpcError("This operation requires Azahar RPC v2")

    def set_input(self, buttons=0, touch=None, circle_pad=None):
        self.inputs.append((buttons, touch))


@pytest.fixture
def live(monkeypatch):
    monkeypatch.setattr(server, "state", server.State())
    monkeypatch.setattr(server.time, "sleep", lambda _s: None)
    server.state.process = SimpleNamespace(running=lambda: True)
    server.state.rpc = NativeRpc()
    return server.state


def test_press_and_touch_fall_back_to_rpc(live):
    result = server.azahar_press_buttons(["A", "DRIGHT"], hold_ms=0, after_ms=0, times=2)
    assert result == {"status": "pressed", "backend": "rpc", "times": 2}
    assert live.rpc.inputs == [(0x11, None), (0, None)] * 2

    live.rpc.inputs.clear()
    assert server.azahar_touch_tap(10, 20, hold_ms=0, after_ms=0) == {"status": "tapped", "backend": "rpc"}
    assert live.rpc.inputs == [(0, (10, 20)), (0, None)]

    live.rpc.inputs.clear()
    assert server.azahar_touch_drag(0, 0, 100, 50, duration_ms=100) == {"status": "dragged", "backend": "rpc"}
    points = [touch for _, touch in live.rpc.inputs]
    assert points[0] == (0, 0) and points[-2] == (100, 50) and points[-1] is None


def test_unavailable_mailbox_falls_back_to_rpc(live):
    live.mailbox = SimpleNamespace(available=lambda: False)
    assert server.azahar_press_buttons("A", hold_ms=0, after_ms=0)["backend"] == "rpc"


def test_rpc_press_rejects_analog_names_before_input(live):
    with pytest.raises(ValueError, match="touch and circle_pad"):
        server.azahar_press_buttons("TOUCH", hold_ms=0, after_ms=0)
    assert live.rpc.inputs == []


def test_touch_uses_dsu_without_rpc_v2(live):
    live.rpc = NativeRpc(native=False)
    taps = []
    live.dsu = SimpleNamespace(tap=lambda x, y, hold_ms: taps.append((x, y, hold_ms)))
    assert server.azahar_touch_tap(5, 6, hold_ms=10, after_ms=0) == {"status": "tapped", "backend": "dsu"}
    assert taps == [(5, 6, 10)]
    with pytest.raises(RuntimeError, match="No input backend available: no in-app mailbox and RPC v2"):
        server.azahar_press_buttons("A")


@pytest.mark.parametrize("call", [
    lambda: server.azahar_touch_tap(320, 0),
    lambda: server.azahar_touch_tap(0, -1),
    lambda: server.azahar_touch_drag(0, 0, 0, 240),
])
def test_touch_tools_validate_coordinates(live, call):
    with pytest.raises(ValueError, match="coordinates"):
        call()
    assert live.rpc.inputs == []


def test_live_scenario_does_not_deadlock_on_input_lock(live):
    """Every input tool takes the lock; a caller already holding it must not hang."""
    steps = [
        {"press": "A", "hold_ms": 0, "after_ms": 0},
        {"tap": [1, 1], "hold_ms": 0, "after_ms": 0},
        {"drag": [[0, 0], [9, 9]], "ms": 20, "after_ms": 0},
        {"native_input": {"buttons": "B", "hold_ms": 1}},
    ]
    outcome = {}

    def run():
        with live.native_input_lock:  # nested acquisition in the same thread
            outcome["report"] = server.azahar_run_scenario(steps=steps, mode="live")

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(timeout=5)
    assert not worker.is_alive(), "scenario deadlocked on native_input_lock"
    assert outcome["report"]["steps_executed"] == 4
    assert [step["result"]["backend"] for step in outcome["report"]["steps"]] == ["rpc"] * 4


# --- screenshots and archive layout ---------------------------------------------


def test_screenshot_upright_defaults_to_session(live, monkeypatch, tmp_path):
    seen = []
    live.rpc.screenshot = lambda: b"\x89PNG fake"
    live.session = SimpleNamespace(upright_screen=True, log_dir=tmp_path)
    monkeypatch.setattr(server, "split_screens",
                        lambda path, upright, window_chrome: seen.append(upright) or (path, path))
    server.azahar_screenshot(backend="rpc")
    server.azahar_screenshot(backend="rpc", upright=False)
    assert seen == [True, False]


def test_archive_layout_keeps_one_folder_per_session(tmp_path):
    root = tmp_path / "sb"
    (root / "sdmc").mkdir(parents=True)
    log = root / "azahar_log.txt"
    log.write_text("boot\n")
    sandbox = SimpleNamespace(root=root, sdmc_dir=root / "sdmc", azahar_log=log)
    session = PreparedSession(sandbox=sandbox, app_name="app", session_tag="t",  # type: ignore[arg-type]
                              mcp_logs_dir=tmp_path / "logs")
    (session.log_dir / "screenshots").mkdir(parents=True)
    (session.log_dir / "screenshots" / "a.png").write_bytes(b"png")

    plain = archive_session_logs(session)
    labeled = archive_session_logs(session, label="scenario 1")
    reserved = archive_session_logs(session, label="screenshots")

    assert Path(plain["mcp_logs_dir"]) == session.log_dir
    assert Path(labeled["mcp_logs_dir"]) == session.log_dir / "scenario_1"
    assert Path(reserved["mcp_logs_dir"]) == session.log_dir / "label_screenshots"
    for archived in (plain, labeled, reserved):
        assert Path(archived["session_dir"]) == session.log_dir
        assert Path(archived["files"]["azahar_log"]).parent == Path(archived["mcp_logs_dir"])
        assert archived["files"]["screenshot:a.png"] == str(session.log_dir / "screenshots" / "a.png")
    assert (session.log_dir / "scenario_1" / "session_meta.json").exists()
    assert not (tmp_path / "logs" / "app_t_scenario_1").exists()
