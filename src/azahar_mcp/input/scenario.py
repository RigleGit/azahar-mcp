"""Scenario steps: the one validator and the defaults shared by live and movie modes.

``validate_scenario(steps, live=...)`` checks a whole step list (nested
repeats included) before any input is sent or any movie is written. Checks
that need a running session (memory targets, native input, save states)
are passed in by the server as ``checks`` hooks.
"""

from __future__ import annotations

import math
import re
from typing import Any, Callable, Mapping

from .buttons import live_mask, movie_mask

# Durations in milliseconds, wait_log timeout in seconds. Live mode, movie
# compilation and the input tools all read their defaults from here.
DEFAULTS: dict[str, float] = {
    "hold_ms": 100,
    "after_ms": 150,
    "hold.ms": 1000,
    "tap.hold_ms": 80,
    "drag.ms": 400,
    "drag.after_ms": 150,
    "circle.ms": 300,
    "wait_log.timeout": 30,
}

CIRCLE_MAX = 154  # Circle Pad axis range accepted by Azahar RPC v2 and movies
TOUCH_SIZE = (320, 240)

_COMMON_ACTIONS = {"wait", "press", "hold", "tap", "drag", "repeat"}
_LIVE_ACTIONS = _COMMON_ACTIONS | {"wait_log", "screenshot", "native_input", "assert_memory", "wait_memory", "save_state", "load_state"}
_MOVIE_ACTIONS = _COMMON_ACTIONS | {"circle"}
_MAPPING_ACTIONS = {"native_input", "assert_memory", "wait_memory", "save_state", "load_state"}

STEP_OPTIONS = {
    "press": {"hold_ms", "after_ms", "times"}, "hold": {"ms", "after_ms"},
    "tap": {"hold_ms", "after_ms"}, "drag": {"ms", "after_ms"}, "circle": {"ms", "after_ms"},
    "wait_log": {"timeout"}, "repeat": {"steps"},
}

Check = Callable[[Any], Any]


def step_option(step: Mapping, action: str, name: str) -> float:
    """``step[name]`` or its default (``action.name`` first, then ``name``)."""
    if name in step:
        return float(step[name])
    key = f"{action}.{name}"
    return float(DEFAULTS[key] if key in DEFAULTS else DEFAULTS[name])


def check_duration(value, name: str) -> None:
    if isinstance(value, bool) or not math.isfinite(float(value)) or float(value) < 0:
        raise ValueError(f"{name} must be a finite nonnegative duration")


def validate_coordinates(point, name: str) -> None:
    """Touch points use 0..319 x 0..239; ``circle``/``circle_pad`` use ±CIRCLE_MAX."""
    if name in {"circle", "circle_pad"}:
        limits = ((-CIRCLE_MAX, CIRCLE_MAX), (-CIRCLE_MAX, CIRCLE_MAX))
    else:
        limits = ((0, TOUCH_SIZE[0] - 1), (0, TOUCH_SIZE[1] - 1))
    if (not isinstance(point, (list, tuple)) or len(point) != 2
            or any(type(v) is not int or not lo <= v <= hi for v, (lo, hi) in zip(point, limits, strict=True))):
        (xlo, xhi), (ylo, yhi) = limits
        raise ValueError(f"Invalid {name} coordinates: {point!r} (x {xlo}..{xhi}, y {ylo}..{yhi})")


def validate_step(step: dict, *, live: bool) -> str | None:
    """Check the step's shape and return its action (None for a label-only step)."""
    if not isinstance(step, dict):
        raise ValueError(f"Scenario step must be a mapping: {step!r}")
    if set(step) == {"label"}:
        return None
    actions = step.keys() & (_LIVE_ACTIONS | _MOVIE_ACTIONS)
    allowed = _LIVE_ACTIONS if live else _MOVIE_ACTIONS
    if len(actions) != 1 or not actions <= allowed:
        mode = "live" if live else "movie"
        raise ValueError(f"Expected one supported {mode} action: {step!r}")
    if "repeat" in step:
        nested = step.get("steps")
        if type(step["repeat"]) is not int or step["repeat"] < 1 or not isinstance(nested, list) or not nested:
            raise ValueError("repeat requires a positive count and a nonempty steps list")
    return next(iter(actions))


def check_step(step: dict, *, live: bool, checks: Mapping[str, Check] | None = None) -> str | None:
    """Validate one step and its options (not the children of a repeat)."""
    action = validate_step(step, live=live)
    if "label" in step and not isinstance(step["label"], str):
        raise ValueError("label must be a string")
    if action is None:
        return None
    extra = step.keys() - {action, "label"} - STEP_OPTIONS.get(action, set())
    if extra:
        raise ValueError(f"Unsupported {action} options: {sorted(extra)}")
    value = step[action]
    for name in {"ms", "after_ms", "hold_ms", "timeout"} & step.keys():
        check_duration(step[name], name)
    if action in {"press", "hold"}:
        if not value or not isinstance(value, (str, list)) or (
            isinstance(value, list) and not all(isinstance(key, str) for key in value)
        ):
            raise ValueError("Provide one or more button names")
        (live_mask if live else movie_mask)(value)
        if "times" in step and (type(step["times"]) is not int or step["times"] < 1):
            raise ValueError("times must be a positive integer")
    elif action in {"tap", "circle"}:
        validate_coordinates(value, action)
    elif action == "drag":
        if not isinstance(value, (list, tuple)) or len(value) != 2:
            raise ValueError("drag requires a start and end point")
        for point in value:
            validate_coordinates(point, "drag")
    elif action == "wait":
        check_duration(value, "wait")
    elif action == "wait_log":
        if not isinstance(value, str):
            raise ValueError("wait_log requires a regular expression string")
        re.compile(value)
    elif action == "screenshot":
        if value is not True and (not isinstance(value, dict) or
            value.keys() - {"backend", "split", "upright"} or
            value.get("backend", "window") not in {"window", "rpc"} or
            any(type(value[key]) is not bool for key in ("split", "upright") if key in value)):
            raise ValueError("Invalid screenshot options")
    elif action in _MAPPING_ACTIONS:
        if not isinstance(value, dict):
            raise ValueError(f"{action} requires an options mapping")
        check = (checks or {}).get(action)
        if check is not None:
            check(value)
    return action


def validate_scenario(steps, *, live: bool, checks: Mapping[str, Check] | None = None) -> None:
    """Check every step, nested repeats included; errors name the step (``2.1``)."""
    if not isinstance(steps, list) or not steps:
        raise ValueError("Provide a nonempty list of scenario steps.")

    def walk(items, prefix=""):
        for index, step in enumerate(items, 1):
            path = f"{prefix}{index}"
            try:
                action = check_step(step, live=live, checks=checks)
            except (ValueError, TypeError, KeyError, re.error) as exc:
                raise ValueError(f"Step {path}: {exc}") from exc
            if action == "repeat":
                walk(step["steps"], f"{path}.")

    walk(steps)
