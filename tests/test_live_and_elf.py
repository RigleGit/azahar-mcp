import struct
from pathlib import Path

from azahar_mcp import server
from azahar_mcp.config_sandbox import QtIni
from azahar_mcp.input.live_buttons import MAGIC, MAILBOX_SIZE, OFF_ACK, OFF_SEQ, Mailbox, key_mask


class FakeRpc:
    def __init__(self) -> None:
        self.mem = bytearray(MAILBOX_SIZE)
        struct.pack_into("<II", self.mem, 0, MAGIC, 1)
        self.writes: list[tuple[int, bytes]] = []

    def read(self, address: int, size: int) -> bytes:
        off = address - 0x1000
        return bytes(self.mem[off : off + size])

    def read_u32(self, address: int) -> int:
        return struct.unpack("<I", self.read(address, 4))[0]

    def write(self, address: int, data: bytes) -> None:
        off = address - 0x1000
        self.mem[off : off + len(data)] = data
        self.writes.append((off, bytes(data)))

    def write_u32(self, address: int, value: int) -> None:
        self.write(address, struct.pack("<I", value & 0xFFFFFFFF))
        if address - 0x1000 == OFF_SEQ:
            # Simulate app consuming seq on next frame and incrementing frame counter
            struct.pack_into("<I", self.mem, OFF_ACK, value & 0xFFFFFFFF)
            frame = struct.unpack_from("<I", self.mem, 0x20)[0] + 1
            struct.pack_into("<II", self.mem, 0x20, frame, 0)


def test_key_mask_aliases_and_combos():
    assert key_mask("A") == 1
    assert key_mask(["LEFT", "RIGHT"]) == key_mask(["DLEFT", "DRIGHT"])
    assert key_mask(["L", "R"]) == ((1 << 9) | (1 << 8))


def test_mailbox_press_and_tap():
    rpc = FakeRpc()
    mb = Mailbox(rpc, 0x1000)  # type: ignore[arg-type]
    assert mb.available()

    st1 = mb.press("DOWN", hold_ms=16, after_ms=1)
    assert st1["magic_ok"] is True
    assert st1["frame"] == 1

    st2 = mb.tap(160, 120, hold_ms=16, after_ms=1)
    assert st2["frame"] == 2


def test_live_scenario_steps_times_and_repeat(monkeypatch):
    rpc = FakeRpc()
    mb = Mailbox(rpc, 0x1000)  # type: ignore[arg-type]

    class DummyProc:
        def running(self) -> bool:
            return True

    monkeypatch.setattr(server.state, "process", DummyProc())
    monkeypatch.setattr(server.state, "mailbox", mb)

    res = server.azahar_run_scenario(
        steps=[
            {"press": "DOWN", "times": 3, "hold_ms": 10, "after_ms": 1},
            {"repeat": 2, "steps": [{"press": "A", "hold_ms": 10, "after_ms": 1}]},
            {"tap": [100, 80], "hold_ms": 10, "after_ms": 1},
        ],
        mode="live",
    )
    assert res["status"] == "completed"
    assert res["steps_executed"] == 4
    # 3 DOWN presses + 2 A presses + 1 tap = 6 mailbox commands consumed
    assert mb.read_state()["frame"] == 6


def test_archive_existing_and_session_logs(tmp_path, monkeypatch):
    from azahar_mcp.config_sandbox import Sandbox, resolve_mcp_logs_dir
    from azahar_mcp.logs.log_tailer import LogSet
    from azahar_mcp.session import (
        PreparedSession,
        archive_pre_existing_logs,
        expand_log_specs,
        snapshot_baseline_files,
    )

    azahar_dir = tmp_path / "AzaharPortable"
    fake_exe = azahar_dir / "Azahar.app" / "Contents" / "MacOS" / "azahar"
    fake_exe.parent.mkdir(parents=True)
    fake_exe.write_text("", encoding="utf-8")

    mcp_logs = resolve_mcp_logs_dir(exe=fake_exe)
    assert mcp_logs == (azahar_dir / "mcp_logs").resolve()

    sb_root = tmp_path / "session_test"
    sdmc = sb_root / "sdmc"
    app_log = sdmc / "3ds" / "my_homebrew" / "my_homebrew.log"
    app_log.parent.mkdir(parents=True)
    app_log.write_text("pre line 1\n", encoding="utf-8")

    azahar_log = sb_root / "azahar_log.txt"
    azahar_log.write_text("[0.1] RPC_Server started\n", encoding="utf-8")

    named, globs = expand_log_specs(
        sdmc,
        "my_homebrew",
        {},
        app_logs=["3ds/my_homebrew/my_homebrew.log", "3ds/my_homebrew/*.txt"],
    )
    baseline = snapshot_baseline_files(sdmc, globs, named)
    session_dir = mcp_logs / "my_homebrew_2026-11-03_20-50-00"
    pre = archive_pre_existing_logs(session_dir, named, sdmc)
    assert "app_log" in pre
    assert Path(pre["app_log"]) == session_dir / "pre_session" / "3ds" / "my_homebrew" / "my_homebrew.log"
    assert Path(pre["app_log"]).exists()
    assert app_log.exists()  # original file is untouched

    logs = LogSet()
    logs.add("azahar", azahar_log, from_end=False)
    for lname, lpath in named:
        logs.add(lname, lpath, from_end=True)

    # Simulate homebrew writing new lines and an extra trace file during session
    with app_log.open("a", encoding="utf-8") as f:
        f.write("new session line 1\n")
    extra_trace = sdmc / "3ds" / "my_homebrew" / "extra_trace.txt"
    extra_trace.write_text("trace event=1\n", encoding="utf-8")

    session = PreparedSession(
        sandbox=Sandbox(
            root=sb_root,
            home=sb_root,
            user_dir=sb_root,
            config_path=sb_root / "qt-config.ini",
            sdmc_dir=sdmc,
            nand_dir=sb_root / "nand",
            azahar_log=azahar_log,
        ),
        app_name="my_homebrew",
        session_tag="2026-11-03_20-50-00",
        mcp_logs_dir=mcp_logs,
        named_logs=named,
        log_globs=globs,
        baseline=baseline,
        logs=logs,
    )
    monkeypatch.setattr(server.state, "session", session)
    monkeypatch.setattr(server.state, "process", None)

    archived = server.azahar_archive_logs(label="smoke")
    out_dir = Path(archived["mcp_logs_dir"])
    assert out_dir.exists()
    assert (out_dir / "azahar_log.txt").exists()
    app_dir = out_dir / "3ds" / "my_homebrew"
    assert (app_dir / "my_homebrew.log").read_text(encoding="utf-8") == "new session line 1\n"
    assert (app_dir / "extra_trace.txt").exists()
    assert (out_dir / "session_meta.json").exists()


def test_qt_ini_remove_prefix():
    ini = QtIni.parse("[UI]\nUILayout\\state=abc\nUILayout\\geometry=def\nshowStatusBar=true\n")
    ini.remove_prefix("UI", "UILayout\\")
    assert ini.get("UI", "UILayout\\state") is None
    assert ini.get("UI", "showStatusBar") == "true"
