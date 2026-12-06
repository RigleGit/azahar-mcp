"""Isolated Azahar profiles.

Each session gets its own fake ``HOME`` so Azahar reads and writes
``$HOME/Library/Application Support/Azahar`` (macOS) or
``$HOME/.config/azahar-emu`` + ``$HOME/.local/share/azahar-emu`` (Linux)
inside a throwaway directory. The user's real configuration, NAND and SD card
are never modified unless ``sdmc_mode="direct"`` is requested explicitly.
"""

from __future__ import annotations

import os
import platform
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

from .input.cemuhook_dsu import DSU_PORT

# ---------------------------------------------------------------------------
# Qt INI handling (QSettings IniFormat, as written by Azahar)
# ---------------------------------------------------------------------------


class QtIni:
    """Minimal order-preserving editor for QSettings INI files.

    Azahar stores ``key=value`` plus an optional ``key\\default=true`` marker.
    When the marker is true the stored value is ignored, so every override
    also forces ``key\\default=false``.
    """

    def __init__(self) -> None:
        self.sections: dict[str, list[tuple[str, str]]] = {}

    @classmethod
    def parse(cls, text: str) -> "QtIni":
        ini = cls()
        current = None
        for raw in text.splitlines():
            line = raw.rstrip("\r")
            if not line.strip():
                continue
            if line.startswith("[") and line.endswith("]"):
                current = line[1:-1]
                ini.sections.setdefault(current, [])
                continue
            if current is None or "=" not in line:
                continue
            key, value = line.split("=", 1)
            ini.sections[current].append((key, value))
        return ini

    @classmethod
    def load(cls, path: Path) -> "QtIni":
        return cls.parse(path.read_text(encoding="utf-8", errors="replace"))

    def get(self, section: str, key: str) -> str | None:
        for k, v in self.sections.get(section, []):
            if k == key:
                return v
        return None

    def _put(self, section: str, key: str, value: str) -> None:
        entries = self.sections.setdefault(section, [])
        for i, (k, _) in enumerate(entries):
            if k == key:
                entries[i] = (key, value)
                return
        entries.append((key, value))

    def remove_prefix(self, section: str, prefix: str) -> None:
        if section in self.sections:
            self.sections[section] = [
                (k, v) for k, v in self.sections[section] if not k.startswith(prefix)
            ]

    def set(self, section: str, key: str, value: object) -> None:
        if isinstance(value, bool):
            text = "true" if value else "false"
        else:
            text = str(value)
        if any(c in text for c in ",;") and not (text.startswith('"') and text.endswith('"')):
            text = '"' + text + '"'
        self._put(section, key, text)
        self._put(section, key + "\\default", "false")

    def dumps(self) -> str:
        out: list[str] = []
        for section, entries in self.sections.items():
            out.append(f"[{section}]")
            out.extend(f"{k}={v}" for k, v in entries)
            out.append("")
        return "\n".join(out)

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.dumps(), encoding="utf-8")


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------


def user_dir_for_home(home: Path) -> Path:
    """Azahar's user directory for a given HOME (config/, log/, sdmc/, ...)."""
    sys_name = platform.system()
    if sys_name == "Darwin":
        return home / "Library" / "Application Support" / "Azahar"
    if sys_name == "Windows":
        return home / "AppData" / "Roaming" / "Azahar"
    return home / ".local" / "share" / "azahar-emu"


def _config_dir(user_dir: Path, home: Path) -> Path:
    """Linux keeps config under XDG ~/.config; macOS and Windows inside the user dir."""
    if platform.system() in ("Darwin", "Windows"):
        return user_dir / "config"
    return home / ".config" / "azahar-emu"


def config_dir_for_home(home: Path) -> Path:
    return _config_dir(user_dir_for_home(home), home)


def default_user_dir() -> Path:
    if platform.system() == "Windows" and os.environ.get("APPDATA"):
        return Path(os.environ["APPDATA"]) / "Azahar"
    return user_dir_for_home(Path.home())


def default_config_path() -> Path:
    return _config_dir(default_user_dir(), Path.home()) / "qt-config.ini"


def bundle_for_exe(exe: Path) -> Path | None:
    """Return the .app bundle containing ``exe`` (macOS), if any."""
    for parent in exe.parents:
        if parent.suffix == ".app":
            return parent
    return None


def default_cache_root() -> Path:
    env = os.environ.get("AZAHAR_MCP_HOME")
    if env:
        return Path(env).expanduser()
    if platform.system() == "Windows" and os.environ.get("LOCALAPPDATA"):
        return Path(os.environ["LOCALAPPDATA"]) / "azahar-mcp"
    return Path.home() / ".cache" / "azahar-mcp"


def default_sdmc_from_config(base_config: Path | None = None) -> Path | None:
    """Resolve the user's configured SDMC directory from Azahar's qt-config.ini."""
    cfg = base_config or default_config_path()
    if cfg and cfg.exists():
        ini = QtIni.load(cfg)
        raw = ini.get("Data%20Storage", "sdmc_directory")
        if raw:
            p = Path(raw.strip('"').rstrip("/")).expanduser()
            if p.is_dir():
                return p.resolve()
    fallback = default_user_dir() / "sdmc"
    return fallback.resolve() if fallback.is_dir() else None


def resolve_mcp_logs_dir(
    exe: Path | None = None,
    source_sdmc: Path | None = None,
    explicit: str | Path | None = None,
    profile: dict | None = None,
) -> Path:
    """Resolve the mcp_logs directory inside Azahar's own folder (or user override)."""
    if explicit:
        return Path(os.path.expandvars(str(explicit))).expanduser().resolve()
    if profile:
        cfg_dir = profile.get("mcp_logs_dir") or profile.get("logs_dir")
        if cfg_dir:
            return Path(os.path.expandvars(str(cfg_dir))).expanduser().resolve()
    env = os.environ.get("AZAHAR_MCP_LOGS_DIR")
    if env:
        return Path(os.path.expandvars(env)).expanduser().resolve()

    # Check if Azahar executable lives in a dedicated/portable Azahar folder
    if exe:
        bundle = bundle_for_exe(exe)
        azahar_dir = bundle.parent if bundle else exe.parent
        system_dirs = {
            Path("/Applications"),
            Path("/usr/bin"),
            Path("/usr/local/bin"),
            Path("/bin"),
        }
        for env_key in ("ProgramFiles", "ProgramFiles(x86)", "SystemRoot"):
            if os.environ.get(env_key):
                system_dirs.add(Path(os.environ[env_key]))
        if azahar_dir not in system_dirs and not any(p in system_dirs for p in azahar_dir.parents):
            if os.access(azahar_dir, os.W_OK):
                return (azahar_dir / "mcp_logs").resolve()

    sdmc = source_sdmc or default_sdmc_from_config()
    if sdmc:
        sdmc_parent = Path(sdmc).expanduser().resolve().parent
        if os.access(sdmc_parent, os.W_OK):
            return sdmc_parent / "mcp_logs"

    return default_user_dir() / "mcp_logs"


# ---------------------------------------------------------------------------
# Sandbox
# ---------------------------------------------------------------------------

TOUCH_UDP = "engine:cemuhookudp,min_x:0,min_y:0,max_x:320,max_y:240"
TOUCH_WINDOW = "engine:emu_window"
SDMC_MODES = frozenset({"copy", "direct", "isolated"})


@dataclass
class SandboxOptions:
    is_new_3ds: bool = True
    upright_screen: bool = False
    # "isolated": empty SD (plus staged files), "copy": copy of source_sdmc
    # honoring exclude/link lists, "direct": point Azahar at source_sdmc.
    sdmc_mode: str = "copy"
    source_sdmc: Path | None = None
    # Relative SD paths (inside source_sdmc) that are symlinked instead of
    # copied (large read-only content such as book libraries).
    sdmc_link: list[str] = field(default_factory=list)
    # Relative SD paths that are skipped when copying (e.g. caches for a cold run).
    sdmc_exclude: list[str] = field(default_factory=list)
    # Relative paths restricting what is copied from source_sdmc. Empty = all.
    sdmc_include: list[str] = field(default_factory=list)
    # NAND: "isolated" (fresh) or "shared" (use nand_directory from base config).
    nand_mode: str = "isolated"
    base_config: Path | None = None
    touch_source: str = "udp"  # "udp" or "window"
    udp_port: int = DSU_PORT
    rpc: bool = True
    gdb_port: int | None = None
    log_filter: str = "*:Info"
    extra_settings: dict[str, dict[str, object]] = field(default_factory=dict)


@dataclass
class Sandbox:
    root: Path
    home: Path
    user_dir: Path
    config_path: Path
    sdmc_dir: Path
    nand_dir: Path
    azahar_log: Path

    def to_dict(self) -> dict:
        return {k: str(v) for k, v in self.__dict__.items()}


def _link_entry(src: Path, dst: Path) -> None:
    """Symlink src to dst, falling back to NTFS junction or copy on Windows without privileges."""
    resolved = src.resolve()
    try:
        dst.symlink_to(resolved, target_is_directory=src.is_dir())
        return
    except OSError:
        pass
    if platform.system() == "Windows" and src.is_dir():
        try:
            import _winapi  # type: ignore[import-not-found]

            _winapi.CreateJunction(str(resolved), str(dst))
            return
        except Exception:
            pass
    if src.is_dir():
        shutil.copytree(resolved, dst, dirs_exist_ok=True)
    else:
        shutil.copy2(resolved, dst)


def _copy_tree(src: Path, dst: Path, rel_root: Path, exclude: set[str], link: set[str],
               include: list[str]) -> None:
    for entry in sorted(src.iterdir()):
        rel = (rel_root / entry.name).as_posix()
        if rel in exclude:
            continue
        if include and not any(rel == p or rel.startswith(p + "/") or p.startswith(rel + "/")
                               for p in include):
            continue
        target = dst / entry.name
        if rel in link:
            _link_entry(entry, target)
            continue
        if entry.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            _copy_tree(entry, target, rel_root / entry.name, exclude, link, include)
        else:
            shutil.copy2(entry, target)


def _norm(paths: Iterable[str]) -> list[str]:
    return [p.strip("/").replace("\\", "/") for p in paths if p and p.strip("/")]


def create_sandbox(root: Path, opts: SandboxOptions) -> Sandbox:
    """Create (or reuse) an isolated Azahar profile under ``root``."""
    if opts.sdmc_mode not in SDMC_MODES:
        raise ValueError(f"sdmc_mode must be one of {sorted(SDMC_MODES)}, got {opts.sdmc_mode!r}")
    root = root.resolve()
    home = root / "home"
    user_dir = user_dir_for_home(home)
    config_path = config_dir_for_home(home) / "qt-config.ini"
    nand_dir = root / "nand"
    sdmc_dir = root / "sdmc"
    for d in (home, user_dir, config_path.parent, nand_dir):
        d.mkdir(parents=True, exist_ok=True)

    base_path = opts.base_config or default_config_path()
    ini = QtIni.load(base_path) if base_path and base_path.exists() else QtIni()

    # --- storage -----------------------------------------------------------
    effective_source_sdmc = opts.source_sdmc or default_sdmc_from_config(base_path)
    if opts.sdmc_mode == "direct":
        if not effective_source_sdmc:
            raise ValueError("sdmc_mode='direct' requires source_sdmc")
        sdmc_dir = Path(effective_source_sdmc).expanduser().resolve()
    else:
        if sdmc_dir.exists() and not sdmc_dir.is_symlink():
            shutil.rmtree(sdmc_dir)
        sdmc_dir.mkdir(parents=True, exist_ok=True)
        if opts.sdmc_mode == "copy" and effective_source_sdmc:
            src = Path(effective_source_sdmc).expanduser().resolve()
            if not src.is_dir():
                raise FileNotFoundError(f"source_sdmc not found: {src}")
            _copy_tree(src, sdmc_dir, Path(""), set(_norm(opts.sdmc_exclude)),
                       set(_norm(opts.sdmc_link)), _norm(opts.sdmc_include))

    if opts.nand_mode == "shared":
        shared = ini.get("Data%20Storage", "nand_directory")
        if shared:
            nand_dir = Path(shared.strip('"'))

    ini.set("Data%20Storage", "use_custom_storage", True)
    ini.set("Data%20Storage", "use_virtual_sd", True)
    ini.set("Data%20Storage", "sdmc_directory", str(sdmc_dir) + "/")
    ini.set("Data%20Storage", "nand_directory", str(nand_dir) + "/")

    # --- debugging / automation friendliness ------------------------------
    ini.set("Debugging", "enable_rpc_server", opts.rpc)
    ini.set("Debugging", "instant_debug_log", True)
    if opts.gdb_port:
        ini.set("Debugging", "use_gdbstub", True)
        ini.set("Debugging", "gdbstub_port", opts.gdb_port)
    else:
        ini.set("Debugging", "use_gdbstub", False)
    ini.set("Miscellaneous", "check_for_update_on_start", False)
    ini.set("Miscellaneous", "log_filter", opts.log_filter)
    ini.set("UI", "pauseWhenInBackground", False)
    ini.set("UI", "muteWhenInBackground", True)
    ini.set("UI", "confirmClose", False)
    ini.set("UI", "firstStart", False)
    ini.set("UI", "calloutFlags", 1)
    ini.set("UI", "saveStateWarning", False)
    ini.set("UI", "enable_discord_presence", False)
    ini.set("UI", "showStatusBar", False)
    ini.set("UI", "showFilterBar", False)
    ini.set("UI", "singleWindowMode", True)
    ini.remove_prefix("UI", "UILayout\\")
    ini.set("UI", "Paths\\screenshotPath", str(root / "screenshots") + "/")
    ini.set("System", "is_new_3ds", opts.is_new_3ds)
    ini.set("Layout", "upright_screen", opts.upright_screen)
    ini.set("Layout", "layout_option", 0)
    ini.set("Layout", "swap_screen", False)

    # --- input -------------------------------------------------------------
    profile = "profiles\\1\\"
    ini.set("Controls", profile + "touch_device",
            TOUCH_UDP if opts.touch_source == "udp" else TOUCH_WINDOW)
    ini.set("Controls", profile + "udp_input_address", "127.0.0.1")
    ini.set("Controls", profile + "udp_input_port", opts.udp_port)
    ini.set("Controls", profile + "udp_pad_index", 0)

    for section, values in (opts.extra_settings or {}).items():
        for key, value in values.items():
            ini.set(section, key, value)

    ini.save(config_path)
    (root / "screenshots").mkdir(exist_ok=True)
    return Sandbox(root=root, home=home, user_dir=user_dir, config_path=config_path,
                   sdmc_dir=sdmc_dir, nand_dir=nand_dir,
                   azahar_log=user_dir / "log" / "azahar_log.txt")
