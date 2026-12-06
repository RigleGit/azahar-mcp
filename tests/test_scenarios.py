import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from azahar_mcp import server
from azahar_mcp.capture import screen_capture
from azahar_mcp.input.ctm_format import compile_steps
from azahar_mcp.logs.log_tailer import LogSet


@pytest.mark.parametrize(
    ("step", "error", "message"),
    [
        ({"wait_log": "READY", "timeout": 0}, TimeoutError, "READY"),
        ({"waait": 1}, ValueError, "waait"),
        ({"wait": 1, "wait_log": "READY"}, ValueError, "wait_log"),
        ({"repeat": 0, "steps": [{"wait_log": "READY"}]}, ValueError, "repeat"),
    ],
)
def test_live_scenario_reports_failed_step(monkeypatch, step, error, message):
    logs = LogSet()
    monkeypatch.setattr(server.state, "logs", logs)
    monkeypatch.setattr(server.state, "process", SimpleNamespace(running=lambda: True))
    with pytest.raises(error, match=message):
        server.azahar_run_scenario(steps=[step], mode="live")


@pytest.mark.parametrize("step", [{"wait_log": "READY"}, {"wait": 1, "wait_log": "READY"}])
def test_movie_rejects_live_assertions(step):
    with pytest.raises(ValueError, match="wait_log"):
        compile_steps([{"repeat": 1, "steps": [step]}])


def test_capture_requires_owned_window(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(screen_capture.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(screen_capture, "get_macos_window_id_for_pid", lambda pid: None)
    with pytest.raises(RuntimeError, match="window"):
        screen_capture.capture_window(123, tmp_path / "capture.png")


@pytest.mark.skipif(os.name == "nt", reason="The fixture is a POSIX executable")
@pytest.mark.parametrize(("pattern", "exit_code"), [("PROBE_READY", 0), ("MISSING", 1)])
def test_cli_live_verdict_and_archived_evidence(tmp_path, pattern, exit_code):
    emulator = tmp_path / "azahar-fixture"
    emulator.write_text(
        f"#!{sys.executable}\n"
        "import signal, sys, time\n"
        "from pathlib import Path\n"
        "signal.signal(signal.SIGINT, lambda *_: sys.exit(0))\n"
        "Path('sdmc/probe.log').write_text('PROBE_READY\\n')\n"
        "while True: time.sleep(1)\n",
        encoding="utf-8",
    )
    emulator.chmod(0o755)
    rom = tmp_path / "probe.3dsx"
    rom.touch()
    scenario = tmp_path / "smoke.yaml"
    scenario.write_text(f"steps:\n  - wait_log: {pattern}\n    timeout: 1\n", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-m", "azahar_mcp.cli", "run", str(rom), str(scenario),
         "--mode", "live", "--log", "probe.log", "--log-dir", str(tmp_path / "logs")],
        env={**os.environ, "AZAHAR_PATH": str(emulator), "HOME": str(tmp_path),
             "XDG_CACHE_HOME": str(tmp_path / "cache")},
        capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == exit_code, (result.stdout, result.stderr)
    verdict = json.loads(result.stdout)
    assert verdict["status"] == ("completed" if exit_code == 0 else "failed")
    assert verdict["stop"]["returncode"] == 0
    archive = verdict["stop"]["archived_logs"]
    assert Path(archive["files"]["app_log"]).read_text().strip() == "PROBE_READY"
    assert Path(archive["meta"]).exists()


def test_live_memory_assertion_reports_actual_value(monkeypatch):
    monkeypatch.setattr(server.state, "process", SimpleNamespace(running=lambda: True))
    monkeypatch.setattr(server.state, "elf", None)
    monkeypatch.setattr(server.state, "rpc", SimpleNamespace(read=lambda address, size: b"\x07"))
    step = {"assert_memory": {"target": "0x100000", "format": "u8", "size": 1, "equals": 7}}
    assert server.azahar_run_scenario(steps=[step], mode="live")["steps_executed"] == 1
    step["assert_memory"]["equals"] = 8
    with pytest.raises(RuntimeError, match="expected 8, got 7"):
        server.azahar_run_scenario(steps=[step], mode="live")


def test_wait_memory_observes_condition(monkeypatch):
    values = iter((b"\x01", b"\x03"))
    monkeypatch.setattr(server.state, "process", SimpleNamespace(running=lambda: True))
    monkeypatch.setattr(server.state, "elf", None)
    monkeypatch.setattr(server.state, "rpc", SimpleNamespace(read=lambda address, size: next(values)))
    assert server.azahar_wait_memory("0x100000", 2, op="ge", format="u8")["value"] == 3


def test_stop_detaches_external_session(monkeypatch, tmp_path):
    closed = []
    monkeypatch.setattr(server, "state", server.State())
    monkeypatch.setattr(server.tempfile, "mkdtemp", lambda **_: str(tmp_path))
    process = SimpleNamespace(to_dict=lambda: {"pid": 42})
    rpc = SimpleNamespace(process_list=lambda: [process], close=lambda: closed.append(True))
    monkeypatch.setattr(server, "AzaharRpc", lambda **_: rpc)
    assert server.azahar_attach()["processes"] == [{"pid": 42}]
    assert server.azahar_status()["running"] is True
    assert server.azahar_stop() == {"status": "detached"}
    assert closed == [True]
    assert server.azahar_status()["running"] is False


def test_preflight_rejects_nested_bad_button_before_input(monkeypatch):
    calls = []
    monkeypatch.setattr(server.state, "process", SimpleNamespace(running=lambda: True))
    monkeypatch.setattr(server, "azahar_press_buttons", lambda *_args, **_kwargs: calls.append("press"))
    steps = [{"press": "A"}, {"repeat": 2, "steps": [{"press": "TYPO"}]}]
    with pytest.raises(ValueError, match=r"2\.1.*TYPO"):
        server.azahar_run_scenario(steps=steps, mode="live")
    assert calls == []


def test_runtime_failure_keeps_report_of_executed_steps(monkeypatch):
    monkeypatch.setattr(server.state, "process", SimpleNamespace(running=lambda: True))
    monkeypatch.setattr(server.state, "logs", LogSet())
    with pytest.raises(TimeoutError) as failure:
        server.azahar_run_scenario(steps=[{"wait": 0}, {"wait_log": "MISSING", "timeout": 0}], mode="live")
    report = failure.value.scenario_report
    assert report["steps_executed"] == 1
    assert [(step["action"], step["status"]) for step in report["steps"]] == [
        ("wait", "completed"), ("wait_log", "failed")
    ]
