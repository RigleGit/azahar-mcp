"""Session preparation shared by the MCP server and the CLI.

A session is one Azahar run: a throwaway sandbox under
``default_cache_root()/"sessions"``, the log streams to tail, and the
``mcp_logs`` folder where evidence is archived when the run ends.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

import yaml

from .config_sandbox import (
    SDMC_MODES,
    Sandbox,
    SandboxOptions,
    create_sandbox,
    default_cache_root,
    resolve_mcp_logs_dir,
    user_dir_for_home,
)
from .debug.elf_inspector import ElfInspector
from .input.ctm_format import Movie, TimingModel, calibrate
from .logs.log_tailer import LogSet
from .session_manager import AzaharProcess


def sessions_root() -> Path:
    """Directory that holds every sandbox created by azahar-mcp."""
    return default_cache_root() / "sessions"


def timestamp_tag() -> str:
    return datetime.now().strftime("%Y-%m-%d_%H-%M-%S_%f")


def clean_app_name(rom: Path, profile: dict) -> str:
    if profile.get("name"):
        return str(profile["name"]).strip()
    stem = rom.stem
    for suffix in ("-debug", "_debug", "-release", "_release"):
        if stem.endswith(suffix) and len(stem) > len(suffix):
            return stem[: -len(suffix)]
    return stem


def load_profile(path: str | Path | None) -> dict:
    """Load a profile YAML; an empty path means no profile."""
    if not path:
        return {}
    return yaml.safe_load(Path(path).expanduser().resolve().read_text(encoding="utf-8")) or {}


def read_scenario(path: str | Path) -> list[dict]:
    """The ``steps`` list of a scenario YAML file (validated by the caller)."""
    data = yaml.safe_load(Path(path).expanduser().read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("A scenario must be a mapping with a steps list")
    return data.get("steps")


def timing_from_profile(profile: dict) -> TimingModel:
    return TimingModel.from_dict(profile["timing"]) if "timing" in profile else TimingModel()


def calibrate_timing(movie_path: str | Path, profile_path: str | Path | None = None,
                     write: bool = False) -> dict[str, Any]:
    """Fit and verify a TimingModel from a recorded movie.

    With ``write`` the model is stored as ``timing:`` in ``profile_path``
    (created when missing); every other profile key is kept. Comments and
    formatting in that YAML file are not preserved.
    """
    if write and not profile_path:
        raise ValueError("write=True requires profile_path")
    movie = Movie.load(Path(movie_path).expanduser().resolve())
    timing = calibrate(movie).to_dict()
    result: dict[str, Any] = {"timing": timing, "records": len(movie.states),
                              "pad_ticks": len(movie.ticks()), "written": False}
    if profile_path:
        path = Path(profile_path).expanduser().resolve()
        result["profile_path"] = str(path)
        if write:
            profile = load_profile(path) if path.exists() else {}
            if not isinstance(profile, dict):
                raise ValueError(f"profile must be a YAML mapping: {path}")
            profile["timing"] = timing
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(yaml.safe_dump(profile, sort_keys=False), encoding="utf-8")
            result["written"] = True
    return result


def elf_for_rom(rom: Path) -> ElfInspector | None:
    """Open the ELF that carries symbols for ``rom`` (sibling .elf for .3dsx/.cia)."""
    elf_path = rom.with_suffix(".elf") if rom.suffix in (".3dsx", ".cia") else rom
    if elf_path.suffix == ".elf" and elf_path.is_file():
        return ElfInspector(elf_path)
    return None


def expand_log_specs(
    sdmc_dir: Path,
    app_name: str,
    profile: dict,
    app_logs: list[str] | dict[str, str] | None = None,
) -> tuple[list[tuple[str, Path]], list[str]]:
    """Build (named_streams, glob_patterns) for any homebrew application."""
    named: list[tuple[str, Path]] = []
    globs: list[str] = []
    seen_paths: set[Path] = set()

    def add_stream(name: str, rel: str) -> None:
        rel_clean = rel.strip("/")
        if any(ch in rel_clean for ch in ("*", "?", "[")):
            if rel_clean not in globs:
                globs.append(rel_clean)
            return
        full = (sdmc_dir / rel_clean).resolve()
        if full not in seen_paths:
            seen_paths.add(full)
            named.append((name, full))

    # 1. Profile-defined logs
    for spec in profile.get("logs", []):
        if isinstance(spec, str):
            add_stream(Path(spec).stem or "app_log", spec)
        elif isinstance(spec, dict):
            lname = spec.get("name") or Path(spec.get("sdmc_path", "app_log")).stem
            if spec.get("sdmc_path"):
                add_stream(lname, str(spec["sdmc_path"]))
            if spec.get("sdmc_glob"):
                g = str(spec["sdmc_glob"]).strip("/")
                if g not in globs:
                    globs.append(g)

    # 2. Explicit app_logs parameter passed at launch
    if isinstance(app_logs, dict):
        for lname, rel in app_logs.items():
            add_stream(str(lname), str(rel))
    elif isinstance(app_logs, list):
        for idx, rel in enumerate(app_logs):
            stem = Path(rel).stem
            lname = "app_log" if (idx == 0 and not named) else (stem if stem != "*" else f"log_{idx}")
            add_stream(lname, str(rel))

    # 3. Auto-convention fallback for any homebrew when no explicit logs were configured
    if not named:
        candidates = [
            ("app_log", f"3ds/{app_name}/{app_name}.log"),
            ("boot_trace", f"{app_name}_boot_trace.txt"),
            ("apt_trace", f"{app_name}_apt_trace.txt"),
            ("root_log", f"{app_name}.log"),
        ]
        for cname, crel in candidates:
            add_stream(cname, crel)

    for default_glob in (
        f"3ds/{app_name}/*.log",
        f"3ds/{app_name}/*trace*.txt",
        f"{app_name}*.log",
        f"{app_name}*trace*.txt",
    ):
        if default_glob not in globs:
            globs.append(default_glob)

    return named, globs


def snapshot_baseline_files(
    sdmc_dir: Path, globs: list[str], named: list[tuple[str, Path]]
) -> dict[str, tuple[int, int]]:
    """Record (mtime_ns, size) of existing log files before Azahar starts."""
    baseline: dict[str, tuple[int, int]] = {}
    candidates: set[Path] = {p for _, p in named if p.exists() and p.is_file()}
    for g in globs:
        for p in sdmc_dir.glob(g):
            if p.is_file():
                candidates.add(p.resolve())
    for p in candidates:
        try:
            st = p.stat()
            rel = p.relative_to(sdmc_dir).as_posix()
            baseline[rel] = (st.st_mtime_ns, st.st_size)
        except (OSError, ValueError):
            continue
    return baseline


def archive_relpath(path: Path, sdmc_dir: Path | None) -> Path:
    """Archive-relative name for ``path``: its SD-relative path, else its file name.

    Keeping SD subfolders apart means ``3ds/app/app.log`` and ``app.log``
    never overwrite each other in the archive.
    """
    if sdmc_dir is not None:
        try:
            rel = Path(path).resolve().relative_to(Path(sdmc_dir).resolve())
        except ValueError:
            pass
        else:
            if rel.parts and ".." not in rel.parts:
                return rel
    return Path(Path(path).name)


def archive_pre_existing_logs(
    session_log_dir: Path,
    named: list[tuple[str, Path]],
    sdmc_dir: Path | None = None,
) -> dict[str, str]:
    """Copy pre-existing target log files into pre_session/ without deleting originals.

    Files inside ``sdmc_dir`` keep their SD-relative path under pre_session/.
    """
    archived: dict[str, str] = {}
    pre_dir = session_log_dir / "pre_session"
    copied: set[Path] = set()
    for name, path in named:
        if path.exists() and path.is_file() and path.stat().st_size > 0:
            source = path.resolve()
            if source in copied:
                continue
            dest = pre_dir / archive_relpath(path, sdmc_dir)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, dest)
            copied.add(source)
            archived[name] = str(dest)
    return archived


@dataclass
class PreparedSession:
    """Everything needed to run and archive one Azahar session."""

    sandbox: Sandbox
    rom: Path | None = None
    profile: dict = field(default_factory=dict)
    app_name: str = "homebrew"
    session_tag: str = ""
    mcp_logs_dir: Path | None = None
    named_logs: list[tuple[str, Path]] = field(default_factory=list)
    log_globs: list[str] = field(default_factory=list)
    baseline: dict[str, tuple[int, int]] = field(default_factory=dict)
    logs: LogSet = field(default_factory=LogSet)
    archived_pre_logs: dict[str, str] = field(default_factory=dict)
    timing: TimingModel = field(default_factory=TimingModel)
    elf: ElfInspector | None = None
    upright_screen: bool = False

    @property
    def log_dir(self) -> Path:
        """Per-session folder inside ``mcp_logs_dir``."""
        base = self.mcp_logs_dir or resolve_mcp_logs_dir(profile=self.profile)
        return base / f"{self.app_name}_{self.session_tag or timestamp_tag()}"


def prepare_session(
    rom: Path,
    profile: dict,
    *,
    is_new_3ds: bool = True,
    upright_screen: bool = False,
    sdmc_mode: str = "copy",
    source_sdmc: str | Path | None = None,
    app_logs: list[str] | dict[str, str] | None = None,
    log_archive_dir: str | Path | None = None,
    gdb_port: int | None = None,
    exe: Path | None = None,
    prefix: str = "session_",
) -> PreparedSession:
    """Create a fresh sandbox and set up log tracking before Azahar starts.

    ``source_sdmc`` falls back to ``profile["sdmc"]["source"]``. The sandbox
    root is removed again if anything fails here.
    """
    if sdmc_mode not in SDMC_MODES:
        raise ValueError(f"sdmc_mode must be one of {sorted(SDMC_MODES)}, got {sdmc_mode!r}")
    sdmc_cfg = profile.get("sdmc", {}) or {}
    sdmc_src = source_sdmc or sdmc_cfg.get("source")
    source = Path(sdmc_src).expanduser() if sdmc_src else None
    app_name = clean_app_name(rom, profile)
    session_tag = timestamp_tag()

    sessions = sessions_root()
    sessions.mkdir(parents=True, exist_ok=True)
    root = Path(tempfile.mkdtemp(prefix=prefix, dir=sessions))
    try:
        sandbox = create_sandbox(
            root,
            SandboxOptions(
                is_new_3ds=is_new_3ds,
                upright_screen=upright_screen,
                sdmc_mode=sdmc_mode,
                source_sdmc=source,
                sdmc_include=sdmc_cfg.get("include", []),
                sdmc_exclude=sdmc_cfg.get("exclude", []),
                sdmc_link=sdmc_cfg.get("link", []),
                rpc=True,
                gdb_port=gdb_port,
                log_filter=profile.get("azahar", {}).get("log_filter", "*:Info"),
            ),
        )
        mcp_logs_dir = resolve_mcp_logs_dir(
            exe=exe, source_sdmc=source, explicit=log_archive_dir, profile=profile
        )
        # Set up log streams BEFORE launching Azahar so no boot lines are missed
        named_logs, log_globs = expand_log_specs(sandbox.sdmc_dir, app_name, profile, app_logs=app_logs)
        baseline = snapshot_baseline_files(sandbox.sdmc_dir, log_globs, named_logs)
        archived_pre = archive_pre_existing_logs(
            mcp_logs_dir / f"{app_name}_{session_tag}", named_logs, sandbox.sdmc_dir
        )
        logs = LogSet()
        logs.add("azahar", sandbox.azahar_log)
        for log_name, log_path in named_logs:
            logs.add(log_name, log_path, from_end=True)
        return PreparedSession(
            sandbox=sandbox,
            rom=rom,
            profile=profile,
            app_name=app_name,
            session_tag=session_tag,
            mcp_logs_dir=mcp_logs_dir,
            named_logs=named_logs,
            log_globs=log_globs,
            baseline=baseline,
            logs=logs,
            archived_pre_logs=archived_pre,
            timing=timing_from_profile(profile),
            elf=elf_for_rom(rom),
            upright_screen=upright_screen,
        )
    except BaseException:
        _remove_session_dir(root)
        raise


_RESERVED_ARCHIVE_NAMES = {"pre_session", "screenshots"}


_PLAYBACK_FINISHED = "Playback finished"
_PLAYBACK_OUT_OF_SYNC = "Your playback will be out of sync"
_RECORDING_SAVED = "Saving recorded movie"


def movie_report(azahar_log: Path) -> dict[str, Any]:
    """Summarize movie playback and recording from Azahar's log.

    - ``finished``: a played movie ran to its end, so Azahar paused the game
      and opened its modal "Playback Completed" dialog.
    - ``out_of_sync``: played records whose type did not match what the app
      polled; the movie needs a timing calibrated for this app
      (``azahar-mcp-run calibrate``).
    - ``saved``: a recording was written to disk. Azahar does this while
      closing, then opens a modal "Movie Saved" dialog.

    Either dialog blocks a graceful exit, so after ``finished`` or ``saved``
    a force kill loses nothing.
    """
    report = {"finished": False, "out_of_sync": 0, "saved": False}
    try:
        with azahar_log.open(encoding="utf-8", errors="replace") as log:
            for line in log:
                if _PLAYBACK_OUT_OF_SYNC in line:
                    report["out_of_sync"] += 1
                elif _PLAYBACK_FINISHED in line:
                    report["finished"] = True
                elif _RECORDING_SAVED in line:
                    report["saved"] = True
    except OSError:
        pass
    return report


def safe_archive_label(label: str) -> str:
    """Folder name for a labeled snapshot ('' when the label has no usable characters).

    Names used by the session folder itself get a ``label_`` prefix.
    """
    safe = "".join(c if (c.isalnum() or c in "-_") else "_" for c in label or "").strip("_")
    return f"label_{safe}" if safe in _RESERVED_ARCHIVE_NAMES else safe


def archive_session_logs(
    session: PreparedSession,
    process: AzaharProcess | None = None,
    label: str = "",
    extra_globs: list[str] | None = None,
) -> dict[str, Any]:
    """Save Azahar logs + all homebrew logs into the session folder.

    Everything for one session lives under ``session.log_dir``
    (``<mcp_logs>/<app>_<timestamp>/``): ``pre_session/``, ``screenshots/``
    and an unlabeled archive at its root. A ``label`` puts that snapshot's
    logs and ``session_meta.json`` in the subfolder ``<label>/`` instead,
    so several labeled snapshots of one session sit side by side.

    SD files keep their SD-relative path inside the archive folder.
    Screenshots are already written to ``session.log_dir/screenshots`` while
    the session runs, so they are only listed in the manifest here.
    """
    sandbox = session.sandbox
    session_dir = session.log_dir
    out_dir = session_dir
    safe_label = safe_archive_label(label)
    if safe_label:
        out_dir = session_dir / safe_label

    out_dir.mkdir(parents=True, exist_ok=True)
    saved: dict[str, str] = {}

    # 1. Save Azahar's own emulator log and stdout/stderr if non-empty
    if sandbox.azahar_log.exists() and sandbox.azahar_log.stat().st_size > 0:
        dest = out_dir / "azahar_log.txt"
        shutil.copy2(sandbox.azahar_log, dest)
        saved["azahar_log"] = str(dest)

    if process and process.stdout_path.exists() and process.stdout_path.stat().st_size > 0:
        dest = out_dir / "azahar_stdout.txt"
        shutil.copy2(process.stdout_path, dest)
        saved["azahar_stdout"] = str(dest)

    # 2. Save tracked log streams (both new session slice and full file if modified)
    sdmc = sandbox.sdmc_dir
    logs = session.logs
    already_copied: set[Path] = set()
    for name, stream in logs.streams.items():
        if name == "azahar" or not stream.path.exists():
            continue
        source = stream.path.resolve()
        if source in already_copied:
            continue
        dest = out_dir / archive_relpath(stream.path, sdmc)
        lines = logs.read_session(names=[name], max_lines=0).get(name, [])
        if lines:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text("\n".join(lines) + "\n", encoding="utf-8")
            saved[name] = str(dest)
            already_copied.add(source)
        elif stream.path.stat().st_size > 0:
            try:
                rel = source.relative_to(sdmc.resolve()).as_posix()
            except ValueError:
                rel = ""
            prev = session.baseline.get(rel)
            st = stream.path.stat()
            if prev is None or (st.st_mtime_ns, st.st_size) != prev:
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(stream.path, dest)
                saved[name] = str(dest)
                already_copied.add(source)

    # 3. Save any other homebrew logs matched by globs that were created or modified in this session
    all_globs = list(session.log_globs)
    for g in extra_globs or []:
        if g not in all_globs:
            all_globs.append(g)

    for g in all_globs:
        for p in sorted(sdmc.glob(g.strip("/"))):
            if not p.is_file() or p.stat().st_size == 0:
                continue
            source = p.resolve()
            if source in already_copied:
                continue
            try:
                rel = source.relative_to(sdmc.resolve()).as_posix()
            except ValueError:
                continue
            prev = session.baseline.get(rel)
            st = p.stat()
            if prev is None or (st.st_mtime_ns, st.st_size) != prev:
                dest = out_dir / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(p, dest)
                saved[f"sdmc:{rel}"] = str(dest)
                already_copied.add(source)

    # 4. List screenshots; azahar_screenshot writes them straight into the archive
    for shot in sorted((session_dir / "screenshots").glob("*.png")):
        if shot.is_file() and not shot.is_symlink():
            saved[f"screenshot:{shot.name}"] = str(shot)

    # 5. Write session metadata manifest for scripts
    meta = {
        "app_name": session.app_name,
        "rom_path": str(session.rom) if session.rom else None,
        "session_tag": session.session_tag,
        "archived_at": datetime.now().isoformat(),
        "label": label or None,
        "session_dir": str(session_dir),
        "files": saved,
    }
    meta_path = out_dir / "session_meta.json"
    meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")

    return {"mcp_logs_dir": str(out_dir), "session_dir": str(session_dir),
            "files": saved, "meta": str(meta_path)}


# ---------------------------------------------------------------------------
# Cleanup
# ---------------------------------------------------------------------------


def _session_dir_ok(root: Path) -> bool:
    """True when ``root`` is a real directory directly below ``sessions_root()``."""
    if root.is_symlink() or not root.is_dir():
        return False
    sessions = sessions_root()
    if not sessions.is_dir():
        return False
    parent = Path(os.path.normpath(root.absolute())).parent
    try:
        return os.path.samefile(parent, sessions)
    except OSError:
        return False


def _remove_session_dir(root: Path) -> bool:
    if not _session_dir_ok(root):
        return False
    # rmtree removes symlinks (sdmc_link entries) without following them.
    shutil.rmtree(root)
    return True


def cleanup_sandbox(sandbox: Sandbox) -> bool:
    """Delete a sandbox created by :func:`prepare_session`.

    Only roots directly under ``sessions_root()`` are removed. In ``direct``
    mode the SD card lives outside the root and is never touched; a root
    that sits inside that SD card is refused outright. Returns True when the
    root was removed.
    """
    root = Path(sandbox.root)
    if not _session_dir_ok(root):
        return False
    sdmc = Path(os.path.normpath(Path(sandbox.sdmc_dir).absolute()))
    root_real = root.resolve()
    sdmc_real = sdmc.resolve()
    inside_root = sdmc.is_relative_to(root) and not sdmc.is_symlink() and sdmc_real.is_relative_to(root_real)
    if not inside_root and (root_real.is_relative_to(sdmc_real) or sdmc_real.is_relative_to(root_real)):
        return False
    return _remove_session_dir(root)


def _last_activity(root: Path) -> float:
    """Newest mtime among the session root and Azahar's log inside it."""
    newest = root.lstat().st_mtime
    log = user_dir_for_home(root / "home") / "log" / "azahar_log.txt"
    try:
        newest = max(newest, log.stat().st_mtime)
    except OSError:
        pass
    return newest


def purge_stale_sessions(max_age_h: float = 24, keep: Iterable[Path] = ()) -> list[str]:
    """Remove orphaned session directories older than ``max_age_h`` hours.

    Only real directories directly below ``sessions_root()`` are considered;
    symlinks are skipped and never followed.
    """
    sessions = sessions_root()
    if not sessions.is_dir():
        return []
    keep_set = {Path(p).resolve() for p in keep}
    cutoff = time.time() - max_age_h * 3600
    removed: list[str] = []
    for entry in sessions.iterdir():
        try:
            if entry.is_symlink() or not entry.is_dir() or entry.resolve() in keep_set:
                continue
            if _last_activity(entry) >= cutoff:
                continue
            if _remove_session_dir(entry):
                removed.append(str(entry))
        except OSError:
            continue
    return removed
