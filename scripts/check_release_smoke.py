"""Verify the installed release against real Azahar and save the run evidence."""

import argparse
import json
import shutil
import subprocess
from pathlib import Path

from PIL import Image


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runner", type=Path)
    parser.add_argument("bundle", type=Path)
    parser.add_argument("evidence", type=Path)
    args = parser.parse_args()
    evidence = args.evidence.resolve()
    evidence.mkdir(parents=True, exist_ok=True)
    rom = args.bundle / "smoke.3dsx"
    native = args.bundle / "native.yaml"
    negative = evidence / "negative.yaml"
    negative.write_text(native.read_text().replace("equals: 1", "equals: 2"), encoding="utf-8")

    failures = []
    for name, scenario, expected in (
        ("mailbox", args.bundle / "scenario.yaml", 0),
        ("native", native, 0),
        ("state", args.bundle / "state.yaml", 0),
        ("negative", negative, 1),
    ):
        case = evidence / name
        case.mkdir()
        try:
            with (case / "verdict.json").open("w", encoding="utf-8") as stdout, (
                case / "runner.stderr"
            ).open("w", encoding="utf-8") as stderr:
                result = subprocess.run(
                    [str(args.runner), "run", str(rom), str(scenario), "--mode", "live",
                     "--log", "smoke.log", "--log-dir", str(case)],
                    stdout=stdout, stderr=stderr, timeout=120,
                )
            verdict = json.loads((case / "verdict.json").read_text())
            archive = verdict["stop"]["archived_logs"]
            # One folder per session; the scenario label is a subfolder of it.
            session_dir = Path(archive["session_dir"])
            assert Path(archive["mcp_logs_dir"]) == session_dir / scenario.stem, archive
            assert Path(archive["files"]["app_log"]).read_text().splitlines() == [
                "SMOKE_READY", "SMOKE_A_RECEIVED"
            ]
            if name in {"native", "state"}:
                screenshot, = (Path(path) for key, path in archive["files"].items()
                               if key.startswith("screenshot:"))
                assert screenshot.parent == session_dir / "screenshots", screenshot
                shutil.copy2(screenshot, case / "frame.png")
                with Image.open(case / "frame.png") as frame:
                    frame.verify()
            if expected:
                assert "expected 2, got 1" in verdict["error"], verdict
            assert verdict["stop"]["returncode"] == 0, verdict
            assert result.returncode == expected, verdict
            print(f"{name}: exit {expected}, evidence in {case}", flush=True)
        except (AssertionError, OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
            failures.append(name)
            print(f"{name}: failed in {case}: {exc}", flush=True)
    if failures:
        raise SystemExit(f"Smoke cases failed: {', '.join(failures)}")



if __name__ == "__main__":
    main()
