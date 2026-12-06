import asyncio
import sys

import pytest
import yaml

from azahar_mcp import cli, server
from azahar_mcp.input.ctm_format import (
    CIRCLE_MAX,
    PAD_PERIOD,
    T_ACCEL,
    T_IRRST,
    T_PAD,
    Movie,
    State,
    Stream,
    TimingModel,
    calibrate,
    compile_steps,
    decompile,
    decompile_movie,
    ms_to_cycles,
)
from azahar_mcp.input.scenario import validate_scenario
from azahar_mcp.session import calibrate_timing, load_profile, read_scenario

STEPS = [
    {"wait": 200},
    {"press": "A", "hold_ms": 100, "after_ms": 100},
    {"hold": ["L", "R"], "ms": 300},
    {"circle": [CIRCLE_MAX, -CIRCLE_MAX], "ms": 300},
    {"tap": [160, 120], "hold_ms": 80, "after_ms": 100},
    {"drag": [[10, 10], [300, 200]], "ms": 400},
]

# New 3DS-like timing: IR:RST every 10 ms and an accelerometer stream, neither
# aligned with the 234 Hz pad updates.
STREAM_TIMING = TimingModel(streams=[
    Stream(T_IRRST, ms_to_cycles(10), PAD_PERIOD // 3),
    Stream(T_ACCEL, ms_to_cycles(25), PAD_PERIOD // 2 + 1000),
])


def _write_movie(path, states):
    Movie(states=states).save(path)
    return path


def test_decompile_round_trip_recompiles():
    movie, _ = compile_steps(STEPS)
    steps = decompile(Movie.from_bytes(movie.to_bytes()))
    validate_scenario(steps, live=False)
    actions = [next(iter(step.keys() & {"wait", "hold", "circle", "tap", "drag"})) for step in steps]
    assert {"hold", "circle", "tap", "drag", "wait"} <= set(actions)
    again, _ = compile_steps(steps)
    # Identical except the final wait, which grows by the 500 ms tail each compile adds.
    redone = decompile(again)
    assert redone[:-1] == steps[:-1]
    assert redone[-1]["wait"] > steps[-1]["wait"]


def test_decompile_clamps_full_deflection_circle(tmp_path):
    states = []
    for cx, cy, n in ((156, -156, 50), (0, 0, 20), (-156, 30, 10)):
        for _ in range(n):
            states += [State.pad(0, cx, cy), State.touch()]
    path = _write_movie(tmp_path / "circle.ctm", states)
    steps = decompile_movie(path)
    circles = [step["circle"] for step in steps if "circle" in step]
    assert circles == [[CIRCLE_MAX, -CIRCLE_MAX], [-CIRCLE_MAX, 30]]
    compile_steps(steps)


def test_decompile_drops_unnamed_pad_bits(tmp_path):
    # ZL/ZR bits travel in IR:RST records; a PadAndCircle with only those bits is idle.
    states = [State.pad(0xC000), State.touch()] * 30 + [State.pad(1), State.touch()] * 30
    steps = decompile_movie(_write_movie(tmp_path / "bits.ctm", states))
    assert list(steps[0]) == ["wait"]
    assert steps[1]["hold"] == ["A"]
    compile_steps(steps)


def test_decompile_movie_rejects_empty(tmp_path):
    with pytest.raises(ValueError, match="no input records"):
        decompile_movie(_write_movie(tmp_path / "empty.ctm", []))


def test_calibrate_recovers_stream_timing():
    movie, _ = compile_steps(STEPS * 3, timing=STREAM_TIMING)
    assert {T_IRRST, T_ACCEL} <= {s.type for s in movie.states}
    model = calibrate(Movie.from_bytes(movie.to_bytes()))
    assert model.verify(movie)
    assert sorted(s.type for s in model.streams) == sorted([T_IRRST, T_ACCEL])
    n = sum(1 for s in movie.states if s.type == T_PAD)
    assert model.sequence(n) == STREAM_TIMING.sequence(n)
    # Recompiling with the fitted model reproduces the recording record for record.
    again, _ = compile_steps(STEPS * 3, timing=model)
    assert again.to_bytes() == movie.to_bytes()


def test_calibrate_rejects_movies_it_cannot_reproduce(tmp_path):
    with pytest.raises(ValueError, match="no PadAndCircle"):
        calibrate(Movie())
    irregular = []
    for k in range(200):
        irregular += [State.pad(), State.touch()]
        if k in (0, 1, 2, 3, 150):
            irregular.append(State.neutral(T_ACCEL))
    with pytest.raises(ValueError):
        calibrate(Movie(states=irregular))


def test_calibrate_timing_merges_into_profile(tmp_path):
    movie, _ = compile_steps(STEPS, timing=STREAM_TIMING)
    movie_path = tmp_path / "rec.ctm"
    movie.save(movie_path)
    profile = tmp_path / "profile.yaml"
    profile.write_text("name: demo\nlogs:\n  - 3ds/demo/demo.log\ntiming:\n  pad_types: [pad]\n",
                       encoding="utf-8")

    preview = calibrate_timing(movie_path, profile)
    assert preview["written"] is False
    assert load_profile(profile)["timing"] == {"pad_types": ["pad"]}

    result = calibrate_timing(movie_path, profile, write=True)
    assert result["written"] is True
    data = load_profile(profile)
    assert data["name"] == "demo" and data["logs"] == ["3ds/demo/demo.log"]
    assert data["timing"] == result["timing"]
    assert TimingModel.from_dict(data["timing"]).verify(movie)

    with pytest.raises(ValueError, match="requires profile_path"):
        calibrate_timing(movie_path, write=True)


def _run_cli(monkeypatch, *argv):
    monkeypatch.setattr(sys, "argv", ["azahar-mcp-run", *map(str, argv)])
    cli.main()


def test_cli_calibrate_prints_or_writes(tmp_path, monkeypatch, capsys):
    movie, _ = compile_steps(STEPS, timing=STREAM_TIMING)
    movie_path = tmp_path / "rec.ctm"
    movie.save(movie_path)

    _run_cli(monkeypatch, "calibrate", movie_path)
    printed = yaml.safe_load(capsys.readouterr().out)
    assert TimingModel.from_dict(printed["timing"]).verify(movie)

    profile = tmp_path / "new" / "profile.yaml"
    _run_cli(monkeypatch, "calibrate", movie_path, "--profile", profile)
    assert load_profile(profile) == printed

    with pytest.raises(SystemExit, match="calibrate failed"):
        _run_cli(monkeypatch, "calibrate", _write_movie(tmp_path / "empty.ctm", []))


def test_cli_decompile_writes_runnable_scenario(tmp_path, monkeypatch, capsys):
    movie, _ = compile_steps(STEPS)
    movie_path = tmp_path / "rec.ctm"
    movie.save(movie_path)
    out = tmp_path / "steps.yaml"
    _run_cli(monkeypatch, "decompile", movie_path, "-o", out)
    steps = read_scenario(out)
    assert steps == decompile(movie)
    compile_steps(steps)

    _run_cli(monkeypatch, "decompile", movie_path)
    assert yaml.safe_load(capsys.readouterr().out)["steps"] == steps


def test_mcp_tools_share_the_helpers(tmp_path):
    movie, _ = compile_steps(STEPS, timing=STREAM_TIMING)
    movie_path = tmp_path / "rec.ctm"
    movie.save(movie_path)

    calibrated = server.azahar_calibrate_timing(str(movie_path))
    assert calibrated["timing"] == calibrate(movie).to_dict()
    decompiled = server.azahar_decompile_movie(str(movie_path))
    assert decompiled["steps"] == decompile_movie(movie_path)
    assert decompiled["step_count"] == len(decompiled["steps"])

    names = {tool.name for tool in asyncio.run(server.mcp.list_tools())}
    assert {"azahar_calibrate_timing", "azahar_decompile_movie"} <= names
