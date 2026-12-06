import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from azahar_mcp import cli, server
from azahar_mcp.config_sandbox import Sandbox, SandboxOptions, create_sandbox
from azahar_mcp.logs.log_tailer import LogSet
from azahar_mcp.session import (
    PreparedSession,
    archive_pre_existing_logs,
    archive_session_logs,
    cleanup_sandbox,
    expand_log_specs,
    prepare_session,
    purge_stale_sessions,
    sessions_root,
    snapshot_baseline_files,
)


@pytest.fixture
def cache(tmp_path, monkeypatch):
    monkeypatch.setenv("AZAHAR_MCP_HOME", str(tmp_path / "cache"))
    sessions_root().mkdir(parents=True)
    return sessions_root()


@pytest.fixture
def real_sd(tmp_path):
    sd = tmp_path / "real_sd"
    (sd / "3ds" / "app").mkdir(parents=True)
    (sd / "3ds" / "app" / "save.dat").write_text("precious")
    return sd


def _options(tmp_path, **kwargs):
    return SandboxOptions(base_config=tmp_path / "missing.ini", **kwargs)


def test_cleanup_keeps_symlink_targets(cache, tmp_path, real_sd):
    library = tmp_path / "library"
    (library / "books").mkdir(parents=True)
    (library / "books" / "a.epub").write_text("book")
    root = cache / "session_x"
    sb = create_sandbox(root, _options(tmp_path, sdmc_mode="copy", source_sdmc=real_sd))
    (sb.sdmc_dir / "books").symlink_to(library / "books", target_is_directory=True)

    assert cleanup_sandbox(sb) is True
    assert not root.exists()
    assert (library / "books" / "a.epub").read_text() == "book"
    assert (real_sd / "3ds" / "app" / "save.dat").read_text() == "precious"


def test_cleanup_never_touches_direct_sdmc(cache, tmp_path, real_sd):
    root = cache / "session_direct"
    sb = create_sandbox(root, _options(tmp_path, sdmc_mode="direct", source_sdmc=real_sd))
    assert sb.sdmc_dir == real_sd.resolve()

    assert cleanup_sandbox(sb) is True
    assert not root.exists()
    assert (real_sd / "3ds" / "app" / "save.dat").read_text() == "precious"


def test_cleanup_refuses_root_inside_direct_sdmc(tmp_path, monkeypatch, real_sd):
    monkeypatch.setenv("AZAHAR_MCP_HOME", str(real_sd / "cache"))
    root = sessions_root() / "session_bad"
    root.mkdir(parents=True)
    sb = Sandbox(root=root, home=root, user_dir=root, config_path=root / "c.ini",
                 sdmc_dir=real_sd, nand_dir=root, azahar_log=root / "log.txt")
    assert cleanup_sandbox(sb) is False
    assert root.exists()
    assert (real_sd / "3ds" / "app" / "save.dat").exists()


def test_cleanup_refuses_outside_sessions(cache, tmp_path):
    root = tmp_path / "elsewhere"
    sb = create_sandbox(root, _options(tmp_path, sdmc_mode="isolated"))
    assert cleanup_sandbox(sb) is False
    assert root.exists()

    # A symlink inside sessions/ pointing elsewhere is not followed either
    link = cache / "session_link"
    link.symlink_to(root, target_is_directory=True)
    sb_link = Sandbox(root=link, home=link, user_dir=link, config_path=link / "c.ini",
                      sdmc_dir=link / "sdmc", nand_dir=link, azahar_log=link / "log.txt")
    assert cleanup_sandbox(sb_link) is False
    assert root.exists()


def test_purge_only_removes_stale_dirs_inside_sessions(cache, tmp_path):
    old = cache / "session_old"
    fresh = cache / "session_fresh"
    outside = tmp_path / "outside_old"
    for d in (old, fresh, outside):
        (d / "sdmc").mkdir(parents=True)
    target = tmp_path / "library"
    target.mkdir()
    (target / "keep.txt").write_text("keep")
    (old / "sdmc" / "lib").symlink_to(target, target_is_directory=True)
    (cache / "session_symlink").symlink_to(outside, target_is_directory=True)
    (cache / "stray.txt").write_text("x")

    stale = time.time() - 48 * 3600
    for path in (old, outside, cache / "stray.txt"):
        os.utime(path, (stale, stale))

    removed = purge_stale_sessions(max_age_h=24)

    assert removed == [str(old)]
    assert not old.exists()
    assert fresh.exists()
    assert outside.exists()
    assert (cache / "session_symlink").is_symlink()
    assert (cache / "stray.txt").exists()
    assert (target / "keep.txt").read_text() == "keep"


def test_purge_respects_keep(cache):
    old = cache / "session_old"
    old.mkdir()
    stale = time.time() - 48 * 3600
    os.utime(old, (stale, stale))
    assert purge_stale_sessions(keep=[old]) == []
    assert old.exists()


def test_invalid_sdmc_mode_rejected(cache, tmp_path):
    with pytest.raises(ValueError, match="sdmc_mode"):
        create_sandbox(tmp_path / "x", _options(tmp_path, sdmc_mode="bogus"))
    rom = tmp_path / "app.3dsx"
    rom.touch()
    with pytest.raises(ValueError, match="sdmc_mode"):
        server.azahar_launch(str(rom), sdmc_mode="bogus")
    with pytest.raises(ValueError, match="sdmc_mode"):
        prepare_session(rom, {}, sdmc_mode="bogus")
    assert list(cache.iterdir()) == []


def test_prepare_session_reads_profile_sdmc(cache, tmp_path, real_sd):
    rom = tmp_path / "my_app-debug.3dsx"
    rom.touch()
    profile = {"sdmc": {"source": str(real_sd), "exclude": ["3ds/app/save.dat"]}}
    session = prepare_session(rom, profile, sdmc_mode="copy", log_archive_dir=tmp_path / "logs")
    assert session.app_name == "my_app"
    assert session.sandbox.root.parent == cache.resolve()
    assert (session.sandbox.sdmc_dir / "3ds" / "app").is_dir()
    assert not (session.sandbox.sdmc_dir / "3ds" / "app" / "save.dat").exists()
    assert "azahar" in session.logs.streams
    assert cleanup_sandbox(session.sandbox) is True


def test_stop_keep_sandbox_and_cleanup(cache, tmp_path, monkeypatch):
    def fake_session(name):
        sb = create_sandbox(cache / name, _options(tmp_path, sdmc_mode="isolated"))
        return PreparedSession(sandbox=sb, app_name="app", session_tag="t", mcp_logs_dir=tmp_path / "logs")

    proc = SimpleNamespace(running=lambda: False, returncode=lambda: 0, stdout_path=tmp_path / "none",
                           opts=SimpleNamespace(movie_play=None, movie_record=None))
    monkeypatch.setattr(server, "state", server.State())

    kept = fake_session("session_keep")
    server.state.session, server.state.process = kept, proc
    result = server.azahar_stop(keep_sandbox=True)
    assert result["sandbox"] == str(kept.sandbox.root)
    assert kept.sandbox.root.exists()
    assert server.state.session is None

    gone = fake_session("session_gone")
    (gone.log_dir / "screenshots").mkdir(parents=True)
    (gone.log_dir / "screenshots" / "shot.png").write_bytes(b"png")
    server.state.session, server.state.process = gone, proc
    result = server.azahar_stop(label="done")
    assert result["sandbox_removed"] is True
    assert not gone.sandbox.root.exists()
    archived = result["archived_logs"]
    # One folder per session: a labeled snapshot is a subfolder of it.
    assert Path(archived["mcp_logs_dir"]) == gone.log_dir / "done"
    assert Path(archived["session_dir"]) == gone.log_dir
    assert Path(archived["meta"]) == gone.log_dir / "done" / "session_meta.json"
    assert open(archived["files"]["screenshot:shot.png"], "rb").read() == b"png"


def test_screenshot_paths_survive_stop(cache, tmp_path, monkeypatch):
    sb = create_sandbox(cache / "session_shot", _options(tmp_path, sdmc_mode="isolated"))
    session = PreparedSession(sandbox=sb, app_name="app", session_tag="t", mcp_logs_dir=tmp_path / "logs")
    alive = {"running": True}

    def stop(safe_to_kill=None):
        alive["running"] = False
        return 0

    proc = SimpleNamespace(pid=1, running=lambda: alive["running"], stop=stop,
                           returncode=lambda: 0, stdout_path=tmp_path / "none",
                           opts=SimpleNamespace(movie_play=None, movie_record=None))
    rpc = SimpleNamespace(screenshot=lambda: b"\x89PNG fake", close=lambda: None)
    monkeypatch.setattr(server, "state", server.State())
    server.state.session, server.state.process, server.state.rpc = session, proc, rpc

    shot = server.azahar_screenshot(split=False, backend="rpc")
    path = Path(shot["full"])
    assert path.parent == session.log_dir / "screenshots"
    assert not path.is_relative_to(sb.root)

    result = server.azahar_stop()
    assert result["sandbox_removed"] is True
    assert path.read_bytes() == b"\x89PNG fake"
    assert result["archived_logs"]["files"][f"screenshot:{path.name}"] == str(path)


def test_archive_keeps_sd_subfolders_apart(cache, tmp_path):
    sb = create_sandbox(cache / "session_names", _options(tmp_path, sdmc_mode="isolated"))
    nested = sb.sdmc_dir / "3ds" / "app" / "app.log"
    nested.parent.mkdir(parents=True)
    nested.write_text("nested old\n")
    root_log = sb.sdmc_dir / "app.log"
    root_log.write_text("root old\n")

    named, globs = expand_log_specs(sb.sdmc_dir, "app", {})
    assert {p.name for _, p in named} >= {"app.log"} and len({p for _, p in named}) == len(named)
    baseline = snapshot_baseline_files(sb.sdmc_dir, globs, named)
    log_dir = tmp_path / "logs" / "app_t"
    pre = archive_pre_existing_logs(log_dir, named, sb.sdmc_dir)
    assert open(pre["app_log"]).read() == "nested old\n"
    assert open(pre["root_log"]).read() == "root old\n"
    assert pre["app_log"] != pre["root_log"]

    logs = LogSet()
    for name, path in named:
        logs.add(name, path, from_end=True)
    nested.write_text("nested old\nnested new\n")
    root_log.write_text("root old\nroot new\n")
    session = PreparedSession(sandbox=sb, app_name="app", session_tag="t", mcp_logs_dir=tmp_path / "logs",
                              named_logs=named, log_globs=globs, baseline=baseline, logs=logs)
    archived = archive_session_logs(session)
    out = Path(archived["mcp_logs_dir"])
    assert (out / "3ds" / "app" / "app.log").read_text() == "nested new\n"
    assert (out / "app.log").read_text() == "root new\n"
    assert archived["files"]["app_log"] == str(out / "3ds" / "app" / "app.log")
    assert archived["files"]["root_log"] == str(out / "app.log")
    # Glob matches for already tracked files are not archived twice
    assert not any(key.startswith("sdmc:") for key in archived["files"])


def test_stop_removes_empty_attach_output(monkeypatch, tmp_path):
    output = tmp_path / "attach"
    output.mkdir()
    monkeypatch.setattr(server, "state", server.State())
    server.state.attached = True
    server.state.attached_output = output
    assert server.azahar_stop() == {"status": "detached"}
    assert not output.exists()


@pytest.mark.parametrize(
    ("arg", "profile", "expected"),
    [
        ("/sd", {}, ("copy", "/sd")),
        (None, {"sdmc": {"source": "/profile_sd"}}, ("copy", "/profile_sd")),
        ("/sd", {"sdmc": {"source": "/profile_sd"}}, ("copy", "/sd")),
        (None, {}, ("isolated", None)),
        (None, {"sdmc": None}, ("isolated", None)),
    ],
)
def test_cli_sdmc_mode_selection(arg, profile, expected):
    assert cli.sdmc_settings(arg, profile) == expected


def test_cli_rejects_removed_new3ds_flag(tmp_path):
    result = subprocess.run(
        [sys.executable, "-m", "azahar_mcp.cli", "run", "rom.3dsx", "s.yaml", "--new3ds"],
        capture_output=True, text=True, timeout=20, cwd=tmp_path,
    )
    assert result.returncode == 2
    assert "--new3ds" in result.stderr


def test_movie_report(tmp_path):
    from azahar_mcp.session import movie_report

    log = tmp_path / "azahar_log.txt"
    assert movie_report(log) == {"finished": False, "out_of_sync": 0, "saved": False}
    log.write_text(
        "[ 5.2] Movie <Error> core/movie.cpp:Play:246: Expected to read type 0, but found 1. "
        "Your playback will be out of sync\n"
        "[ 5.2] Movie <Error> core/movie.cpp:Play:277: Expected to read type 1, but found 0. "
        "Your playback will be out of sync\n"
        "[ 5.3] Movie <Info> core/movie.cpp:CheckInputEnd:231: Playback finished\n",
        encoding="utf-8",
    )
    assert movie_report(log) == {"finished": True, "out_of_sync": 2, "saved": False}
    with log.open("a", encoding="utf-8") as f:
        f.write("[ 6.1] Movie <Info> core/movie.cpp:SaveMovie:486: Saving recorded movie to 'x.ctm'\n")
    assert movie_report(log)["saved"] is True


def test_stop_returns_early_once_safe_to_kill(tmp_path, monkeypatch):
    from azahar_mcp import session_manager
    from azahar_mcp.session_manager import AzaharProcess

    proc = AzaharProcess.__new__(AzaharProcess)
    proc.proc, proc._pid, proc._exit_code = None, 4242, None
    alive = {"running": True}
    kills = []
    monkeypatch.setattr(proc, "running", lambda: alive["running"])
    monkeypatch.setattr(proc, "wait", lambda timeout: not alive["running"])
    monkeypatch.setattr(session_manager, "macos_terminate_pid", lambda pid: True)
    monkeypatch.setattr(session_manager, "linux_close_window", lambda pid: True)
    monkeypatch.setattr(session_manager.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(session_manager.signal, "SIGKILL", 9, raising=False)

    def fake_kill(pid, sig):
        kills.append(sig)
        if sig == session_manager.signal.SIGKILL:
            alive["running"] = False

    monkeypatch.setattr(session_manager.os, "kill", fake_kill)
    started = time.monotonic()
    rc = proc.stop(timeout=30, safe_to_kill=lambda: True)
    assert time.monotonic() - started < 5
    assert kills == [session_manager.signal.SIGKILL]  # no SIGINT/SIGTERM rounds
    assert rc == -9


def test_compiled_movie_has_hold_open_tail_and_outlives_sandbox(tmp_path, monkeypatch):
    from azahar_mcp.input.ctm_format import HID_RATE_HZ, HOLD_OPEN_MS, Movie, compile_steps

    _, duration = compile_steps([{"wait": 1000}])
    movie, same = compile_steps([{"wait": 1000}], tail_ms=HOLD_OPEN_MS)
    assert same == duration  # duration excludes the idle tail
    pads = sum(1 for s in movie.states if s.type == 0)
    assert pads / HID_RATE_HZ * 1000 >= duration + HOLD_OPEN_MS - 10

    monkeypatch.setattr(server, "state", server.State())
    sb = SimpleNamespace(root=tmp_path / "sandbox")
    server.state.session = SimpleNamespace(sandbox=sb, timing=None, log_dir=tmp_path / "logs" / "s")
    report = server.azahar_run_scenario(steps=[{"wait": 100}], mode="movie")
    path = Path(report["movie_path"])
    assert path.is_file() and path.parent == tmp_path / "logs" / "s" / "movies"
    assert report["hold_open_ms"] == HOLD_OPEN_MS
    assert Movie.load(path).states
