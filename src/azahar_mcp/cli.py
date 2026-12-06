"""CLI runner for azahar-mcp scenarios and TAS recordings."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

import yaml

from .input.ctm_format import HOLD_OPEN_MS, Header, compile_steps, decompile_movie
from .server import (
    azahar_launch,
    azahar_run_scenario,
    azahar_stop,
    validate_live_scenario,
)
from .session import (
    archive_session_logs,
    calibrate_timing,
    cleanup_sandbox,
    elf_for_rom,
    load_profile,
    movie_report,
    prepare_session,
    purge_stale_sessions,
    read_scenario,
    timing_from_profile,
)
from .session_manager import AzaharProcess, LaunchOptions, find_azahar

# Time for Azahar to boot the ROM before movie playback starts.
MOVIE_BOOT_MARGIN_S = 8.0


def sdmc_settings(source_arg: str | None, profile: dict) -> tuple[str, str | None]:
    """Pick (sdmc_mode, source_sdmc) the same way for every CLI mode.

    A source SD (from ``--source-sdmc`` or ``profile.sdmc.source``) is copied
    into the sandbox; without one the sandbox starts with an empty SD.
    """
    source = source_arg or (profile.get("sdmc", {}) or {}).get("source")
    return ("copy" if source else "isolated"), source


def main() -> None:
    parser = argparse.ArgumentParser(description="Azahar automation & TAS runner")
    subparsers = parser.add_subparsers(dest="command", required=True)

    # run command
    run_parser = subparsers.add_parser("run", help="Run a test scenario")
    run_parser.add_argument("rom", help="Path to .3dsx or .elf ROM")
    run_parser.add_argument("scenario", help="Path to scenario YAML file")
    run_parser.add_argument("--mode", choices=("movie", "live"), default="movie")
    run_parser.add_argument("--profile", help="Path to app profile YAML")
    run_parser.add_argument("--log", action="append", default=[], help="SDMC log path or glob to capture (repeatable)")
    run_parser.add_argument("--log-dir", help="Custom mcp_logs output directory (defaults to <azahar_dir>/mcp_logs)")
    run_parser.add_argument("--label", default="",
                            help="Subfolder of the session's mcp_logs folder for this run's logs "
                                 "(default: the scenario file name)")
    run_parser.add_argument("--old3ds", action="store_false", dest="new3ds", default=True,
                            help="Use Old 3DS profile (default: New 3DS)")
    run_parser.add_argument("--source-sdmc", help="Source SDMC directory to copy into the sandbox")
    run_parser.add_argument("--keep-sandbox", action="store_true",
                            help="Keep the session sandbox on disk after the run")

    # record command
    rec_parser = subparsers.add_parser("record", help="Record a TAS movie")
    rec_parser.add_argument("rom", help="Path to .3dsx or .elf ROM")
    rec_parser.add_argument("output", help="Output .ctm movie path")
    rec_parser.add_argument("--author", default="azahar-mcp", help="Author tag")
    rec_parser.add_argument("--log", action="append", default=[], help="SDMC log path or glob to capture (repeatable)")
    rec_parser.add_argument("--log-dir", help="Custom mcp_logs output directory")
    rec_parser.add_argument("--profile", help="Path to app profile YAML")
    rec_parser.add_argument("--old3ds", action="store_false", dest="new3ds", default=True,
                            help="Use Old 3DS profile (default: New 3DS)")
    rec_parser.add_argument("--source-sdmc", help="Source SDMC directory to copy into the sandbox")

    # calibrate command
    cal_parser = subparsers.add_parser(
        "calibrate", help="Fit the movie record timing of an app from one of its recordings")
    cal_parser.add_argument("movie", help="Path to a .ctm movie recorded from the target app")
    cal_parser.add_argument("--profile",
                            help="Profile YAML to write the timing: block into (other keys are kept)")

    # decompile command
    dec_parser = subparsers.add_parser("decompile", help="Turn a .ctm movie into scenario steps")
    dec_parser.add_argument("movie", help="Path to a .ctm movie")
    dec_parser.add_argument("-o", "--output", help="Write the steps YAML here instead of stdout")

    args = parser.parse_args()

    if args.command == "calibrate":
        try:
            result = calibrate_timing(args.movie, args.profile, write=bool(args.profile))
        except (OSError, ValueError) as exc:
            sys.exit(f"calibrate failed: {exc}")
        if result["written"]:
            print(f"Timing written to {result['profile_path']}", file=sys.stderr)
        else:
            print(yaml.safe_dump({"timing": result["timing"]}, sort_keys=False), end="")
        return

    if args.command == "decompile":
        try:
            steps = decompile_movie(args.movie)
        except (OSError, ValueError) as exc:
            sys.exit(f"decompile failed: {exc}")
        text = yaml.safe_dump({"steps": steps}, sort_keys=False, default_flow_style=None)
        if args.output:
            out = Path(args.output).expanduser().resolve()
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(text, encoding="utf-8")
            print(f"{len(steps)} steps written to {out}", file=sys.stderr)
        else:
            print(text, end="")
        return

    if args.command == "run":
        rom = Path(args.rom).resolve()
        scenario_file = Path(args.scenario).resolve()
        if not rom.is_file():
            parser.error(f"ROM not found: {rom}")
        if args.mode == "live":
            label = args.label or scenario_file.stem
            verdict = {"status": "failed", "mode": "live", "steps_executed": 0, "steps": []}
            try:
                steps = read_scenario(scenario_file)
                validate_live_scenario(steps, elf_for_rom(rom))
                sdmc_mode, sdmc_src = sdmc_settings(args.source_sdmc, load_profile(args.profile))
                launch = azahar_launch(
                    str(rom),
                    is_new_3ds=args.new3ds,
                    sdmc_mode=sdmc_mode,
                    source_sdmc=sdmc_src,
                    profile_path=args.profile,
                    app_logs=args.log,
                    log_archive_dir=args.log_dir,
                )
                verdict["session_root"] = launch["session_root"]
                verdict.update(azahar_run_scenario(steps=steps, mode="live"))
            except (Exception, KeyboardInterrupt) as exc:
                verdict.update(getattr(exc, "scenario_report", {}) or {})
                verdict["error"] = str(exc) or type(exc).__name__
            finally:
                try:
                    stop = azahar_stop(label=label, keep_sandbox=args.keep_sandbox)
                    verdict["stop"] = stop
                    if stop.get("returncode") != 0:
                        verdict["status"] = "failed"
                except Exception as exc:
                    verdict.update(status="failed", cleanup_error=str(exc))
            print(json.dumps(verdict))
            sys.exit(0 if verdict["status"] == "completed" else 1)

        steps = read_scenario(scenario_file)
        profile = load_profile(args.profile)
        movie, dur = compile_steps(steps, timing=timing_from_profile(profile),
                                   header=Header(author="azahar-mcp-cli"), tail_ms=HOLD_OPEN_MS)

        exe = find_azahar()
        purge_stale_sessions()
        sdmc_mode, sdmc_src = sdmc_settings(args.source_sdmc, profile)
        session = prepare_session(
            rom,
            profile,
            is_new_3ds=args.new3ds,
            sdmc_mode=sdmc_mode,
            source_sdmc=sdmc_src,
            app_logs=args.log or None,
            log_archive_dir=args.log_dir,
            exe=exe,
            prefix="cli_",
        )
        try:
            movie_path = session.sandbox.root / "scenario.ctm"
            movie.save(movie_path)
            print(f"Compiled {len(movie.states)} input records ({round(dur)} ms)")

            proc = AzaharProcess(exe, session.sandbox, LaunchOptions(rom=rom, movie_play=movie_path))
            print("Launching Azahar...")
            exited_early = False
            try:
                proc.start()
                # Boot margin, then stop while the hold-open padding still plays:
                # letting the movie end opens a modal dialog that blocks the close.
                exited_early = proc.wait(dur / 1000.0 + MOVIE_BOOT_MARGIN_S)
            finally:
                rc = proc.stop()
                archived = archive_session_logs(session, proc, label=args.label or scenario_file.stem)
                playback = movie_report(session.sandbox.azahar_log)
                print(f"Azahar return code: {rc}")
                print(f"Logs saved to: {archived.get('mcp_logs_dir')}")
                if playback["out_of_sync"]:
                    print(f"Warning: {playback['out_of_sync']} movie records were out of sync with "
                          "what the app polled, so input may have been misread. Record the app "
                          "once and run `azahar-mcp-run calibrate <movie.ctm> --profile <profile>`.",
                          file=sys.stderr)
                if playback["finished"]:
                    print("Warning: the movie ended before Azahar was stopped (boot took longer "
                          "than expected).", file=sys.stderr)
        finally:
            if args.keep_sandbox:
                print(f"Sandbox kept at: {session.sandbox.root}")
            else:
                cleanup_sandbox(session.sandbox)
        if exited_early or rc != 0:
            sys.exit(1)

    elif args.command == "record":
        rom = Path(args.rom).resolve()
        out = Path(args.output).resolve()
        if not rom.is_file():
            parser.error(f"ROM not found: {rom}")
        out.parent.mkdir(parents=True, exist_ok=True)

        profile = load_profile(args.profile)
        exe = find_azahar()
        purge_stale_sessions()
        sdmc_mode, sdmc_src = sdmc_settings(args.source_sdmc, profile)
        session = prepare_session(
            rom,
            profile,
            is_new_3ds=args.new3ds,
            sdmc_mode=sdmc_mode,
            source_sdmc=sdmc_src,
            app_logs=args.log or None,
            log_archive_dir=args.log_dir,
            exe=exe,
            prefix="record_",
        )
        try:
            recorded_movie = session.sandbox.root / "recording.ctm"
            proc = AzaharProcess(
                exe, session.sandbox, LaunchOptions(rom=rom, movie_record=recorded_movie, movie_author=args.author)
            )
            print(f"Recording movie to {out}. Close Azahar when finished.")
            try:
                proc.start()
                if not proc.wait(timeout=3600):
                    raise TimeoutError("Azahar did not finish recording within one hour.")
                if (proc.returncode() not in (0, None)
                        or not recorded_movie.is_file() or recorded_movie.stat().st_size == 0):
                    raise RuntimeError("Azahar did not produce a recording.")
            finally:
                if proc.running():
                    proc.stop()
                archive_session_logs(session, proc, label="record")
            shutil.move(recorded_movie, out)
            print("Recording saved successfully.")
        finally:
            cleanup_sandbox(session.sandbox)


if __name__ == "__main__":
    main()
