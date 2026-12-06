"""Generic ``key=value`` performance log summarizer.

Many 3DS homebrew apps emit structured telemetry lines such as::

    PERF doc=0x82d4b00 page=0 stage=cover.decode us=447127 ok=1
    PERF ... stage=memory heap_used=5278248 linear_free=31941632 sample=x

This module groups records by a key (default ``stage``) and reports
count/min/median/p90/max for numeric fields. A project specific script can be
plugged in through the profile (``perf.script``) for deeper analysis.
"""

from __future__ import annotations

import shlex
import statistics
import subprocess
from pathlib import Path


def parse_fields(line: str, marker: str = "PERF ") -> dict[str, str] | None:
    if marker not in line:
        return None
    tail = line.split(marker, 1)[1]
    try:
        tokens = shlex.split(tail)
    except ValueError:
        tokens = tail.split()
    out = {}
    for t in tokens:
        if "=" in t:
            k, v = t.split("=", 1)
            out[k] = v
    return out or None


def _num(v: str) -> float | None:
    try:
        return float(int(v, 0)) if v.lower().startswith("0x") else float(v)
    except ValueError:
        return None


def _stats(values: list[float]) -> dict:
    values = sorted(values)
    n = len(values)
    return {"n": n, "min": values[0], "median": statistics.median(values),
            "p90": values[min(n - 1, int(round(0.9 * (n - 1))))], "max": values[-1]}


def summarize(lines: list[str], marker: str = "PERF ", group_by: str = "stage",
              value_fields: tuple[str, ...] = ("us",),
              memory_fields: tuple[str, ...] = ("heap_used", "heap_free", "linear_free",
                                                "region_free"),
              stage_filter: str | None = None) -> dict:
    groups: dict[str, dict[str, list[float]]] = {}
    memory: dict[str, list[float]] = {}
    memory_samples: list[dict] = []
    count = 0
    for line in lines:
        f = parse_fields(line, marker)
        if not f:
            continue
        count += 1
        key = f.get(group_by, "?")
        if stage_filter and stage_filter not in key:
            continue
        if any(m in f for m in memory_fields):
            sample = {m: _num(f[m]) for m in memory_fields if m in f}
            for m, v in sample.items():
                if v is not None:
                    memory.setdefault(m, []).append(v)
            sample["sample"] = f.get("sample", key)
            memory_samples.append(sample)
        for vf in value_fields:
            if vf in f:
                v = _num(f[vf])
                if v is not None:
                    groups.setdefault(key, {}).setdefault(vf, []).append(v)
    result = {"records": count,
              "groups": {k: {vf: _stats(vs) for vf, vs in d.items()} for k, d in sorted(groups.items())},
              "memory": {m: _stats(vs) for m, vs in memory.items()}}
    if memory_samples:
        result["memory_first"] = memory_samples[0]
        result["memory_last"] = memory_samples[-1]
    return result


def run_external(script: list[str], log_path: Path, cwd: Path | None = None,
                 timeout: float = 120) -> dict:
    """Run a project-provided analyzer. ``{log}`` in args is replaced by the log path."""
    args = [a.replace("{log}", str(log_path)) for a in script]
    try:
        res = subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                             cwd=str(cwd) if cwd else None)
    except (OSError, subprocess.TimeoutExpired) as e:
        return {"ok": False, "error": str(e)}
    out = res.stdout
    if len(out) > 20000:
        out = out[:20000] + "\n... (truncated)"
    return {"ok": res.returncode == 0, "returncode": res.returncode, "stdout": out,
            "stderr": res.stderr[-4000:]}
