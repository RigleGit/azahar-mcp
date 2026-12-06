"""Azahar process discovery and lifecycle."""

from __future__ import annotations

import ctypes
import ctypes.util
import os
import platform
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .config_sandbox import Sandbox, bundle_for_exe


class AzaharNotFound(RuntimeError):
    pass


def find_azahar(explicit: str | None = None) -> Path:
    """Locate the Azahar executable across macOS, Linux, and Windows.

    Order: explicit argument, ``AZAHAR_PATH`` env var, PATH, common install
    locations (bundles, Flatpak, AppImage, Program Files / AppData), Spotlight (macOS).
    """
    candidates: list[Path] = []
    for value in (explicit, os.environ.get("AZAHAR_PATH")):
        if value:
            candidates.append(Path(value).expanduser())
    for name in ("azahar", "azahar-qt", "azahar.exe", "azahar-qt.exe", "org.azahar_emu.Azahar"):
        found = shutil.which(name)
        if found:
            candidates.append(Path(found))

    sys_name = platform.system()
    if sys_name == "Darwin":
        candidates += [Path("/Applications/Azahar.app"), Path.home() / "Applications/Azahar.app"]
        try:
            res = subprocess.run(["mdfind", "kMDItemCFBundleIdentifier == '*azahar*'c"],
                                 capture_output=True, text=True, timeout=10)
            candidates += [Path(p) for p in res.stdout.splitlines() if p.endswith(".app")]
            res = subprocess.run(["mdfind", "-name", "Azahar.app"], capture_output=True,
                                 text=True, timeout=10)
            candidates += [Path(p) for p in res.stdout.splitlines() if p.endswith("Azahar.app")]
        except (OSError, subprocess.TimeoutExpired):
            pass
    elif sys_name == "Windows":
        for env_key, sub in (
            ("LOCALAPPDATA", "Programs/Azahar/azahar.exe"),
            ("LOCALAPPDATA", "Azahar/azahar.exe"),
            ("LOCALAPPDATA", "Programs/Azahar/azahar-qt.exe"),
            ("ProgramFiles", "Azahar/azahar.exe"),
            ("ProgramFiles", "Azahar/azahar-qt.exe"),
            ("ProgramFiles(x86)", "Azahar/azahar.exe"),
            ("USERPROFILE", "scoop/apps/azahar/current/azahar.exe"),
        ):
            base = os.environ.get(env_key)
            if base:
                candidates.append(Path(base) / sub)
    else:
        candidates += [
            Path("/usr/bin/azahar"),
            Path("/usr/local/bin/azahar"),
            Path("/usr/bin/azahar-qt"),
            Path("/usr/local/bin/azahar-qt"),
            Path.home() / ".local/bin/azahar",
            Path.home() / ".local/share/flatpak/exports/bin/org.azahar_emu.Azahar",
            Path("/var/lib/flatpak/exports/bin/org.azahar_emu.Azahar"),
        ]
        for app_dir in (Path.home() / "Applications", Path.home() / ".local/bin", Path.home() / "Downloads"):
            if app_dir.is_dir():
                candidates += sorted(app_dir.glob("[Aa]zahar*.AppImage"), reverse=True)

    for c in candidates:
        if c.suffix == ".app":
            c = c / "Contents" / "MacOS" / "azahar"
        if c.is_file() and (sys_name == "Windows" or os.access(c, os.X_OK)):
            return c
    raise AzaharNotFound("Azahar executable not found. Set AZAHAR_PATH to the azahar binary "
                         "or Azahar.app bundle.")


@dataclass
class LaunchOptions:
    rom: Path
    movie_play: Path | None = None
    movie_record: Path | None = None
    movie_author: str | None = None
    dump_video: Path | None = None
    gdb_port: int | None = None
    fullscreen: bool = False
    extra_args: list[str] = field(default_factory=list)


def _pid_alive(pid: int) -> bool:
    if platform.system() == "Windows":
        try:
            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return False
            exit_code = ctypes.c_ulong()
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            kernel32.CloseHandle(handle)
            return bool(ok and exit_code.value == STILL_ACTIVE)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # Zombie check (macOS/Linux): ps state starting with Z.
    try:
        res = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True,
                             text=True, timeout=5)
        return bool(res.stdout.strip()) and not res.stdout.strip().startswith("Z")
    except (OSError, subprocess.TimeoutExpired):
        return True


def find_pid_by_env(exe: Path, marker: str) -> int | None:
    """Find a running Azahar whose environment contains ``marker`` (ps -E).

    Matches on the executable name rather than the full path because macOS
    App Translocation may run a quarantined bundle from a random temp path.
    """
    try:
        res = subprocess.run(["ps", "-Eww", "-axo", "pid=,command="], capture_output=True,
                             text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    exe_tail = "/Contents/MacOS/" + exe.name if ".app/" in str(exe) else str(exe)
    for line in res.stdout.splitlines():
        line = line.strip()
        if exe_tail in line and marker in line:
            try:
                return int(line.split(None, 1)[0])
            except ValueError:
                continue
    return None


class AzaharProcess:
    """One Azahar instance bound to a sandbox.

    On macOS the app is launched through its bundle with ``open -n --env``
    (running the inner binary directly triggers a warning dialog and loses
    bundle-only features such as camera access). The PID is then resolved by
    matching the sandbox ``HOME`` in the process environment.
    """

    def __init__(self, exe: Path, sandbox: Sandbox, opts: LaunchOptions,
                 use_bundle: bool | None = None) -> None:
        self.exe = exe
        self.sandbox = sandbox
        self.opts = opts
        self.proc: subprocess.Popen | None = None
        self._pid: int | None = None
        self._exit_code: int | None = None
        self.stdout_path = sandbox.root / "azahar_stdout.txt"
        self.bundle = bundle_for_exe(exe) if platform.system() == "Darwin" else None
        self.use_bundle = (self.bundle is not None) if use_bundle is None else (
            use_bundle and self.bundle is not None)

    def emulator_args(self) -> list[str]:
        o = self.opts
        args: list[str] = []
        if o.gdb_port:
            args += ["-g", str(o.gdb_port)]
        if o.movie_play:
            args += ["-p", str(o.movie_play)]
        if o.movie_record:
            args += ["-r", str(o.movie_record)]
            if o.movie_author:
                args += ["-a", o.movie_author]
        if o.dump_video:
            args += ["-d", str(o.dump_video)]
        args += ["-f"] if o.fullscreen else ["-w"]
        args += list(o.extra_args)
        args.append(str(o.rom))
        return args

    def build_args(self) -> list[str]:
        if self.use_bundle:
            return ["open", "-n", "-F", "-g", "--env", f"HOME={self.sandbox.home}",
                    "--env", f"AZAHAR_MCP_SESSION={self.sandbox.root}",
                    "--stdout", str(self.stdout_path), "--stderr", str(self.stdout_path),
                    "-a", str(self.bundle), "--args", *self.emulator_args()]
        return [str(self.exe), *self.emulator_args()]

    def start(self, pid_timeout: float = 20.0) -> None:
        if self.use_bundle:
            self.stdout_path.write_bytes(b"")
            res = subprocess.run(self.build_args(), capture_output=True, text=True, timeout=30)
            if res.returncode != 0:
                raise RuntimeError(f"open failed: {res.stderr.strip() or res.stdout.strip()}")
            marker = f"AZAHAR_MCP_SESSION={self.sandbox.root}"
            deadline = time.time() + pid_timeout
            while time.time() < deadline:
                self._pid = find_pid_by_env(self.exe, marker)
                if self._pid:
                    return
                time.sleep(0.2)
            raise RuntimeError("Azahar was launched but its PID could not be found")
        env = dict(os.environ)
        env["HOME"] = str(self.sandbox.home)
        env["AZAHAR_MCP_SESSION"] = str(self.sandbox.root)
        sys_name = platform.system()
        if sys_name == "Windows":
            env["USERPROFILE"] = str(self.sandbox.home)
            env["APPDATA"] = str(self.sandbox.home / "AppData" / "Roaming")
            env["LOCALAPPDATA"] = str(self.sandbox.home / "AppData" / "Local")
        elif sys_name != "Darwin":
            env["XDG_CONFIG_HOME"] = str(self.sandbox.home / ".config")
            env["XDG_DATA_HOME"] = str(self.sandbox.home / ".local" / "share")
            env["XDG_CACHE_HOME"] = str(self.sandbox.home / ".cache")
        log = self.stdout_path.open("wb")
        popen_kwargs: dict = {
            "env": env,
            "stdout": log,
            "stderr": subprocess.STDOUT,
            "stdin": subprocess.DEVNULL,
            "cwd": str(self.sandbox.root),
        }
        if sys_name == "Windows":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            popen_kwargs["start_new_session"] = True
        self.proc = subprocess.Popen(self.build_args(), **popen_kwargs)
        self._pid = self.proc.pid

    @property
    def pid(self) -> int | None:
        return self._pid

    def running(self) -> bool:
        if self.proc is not None:
            return self.proc.poll() is None
        return self._pid is not None and _pid_alive(self._pid)

    def returncode(self) -> int | None:
        if self.proc is not None:
            return self.proc.poll()
        return None if self.running() else self._exit_code

    def wait(self, timeout: float) -> bool:
        if self.proc is not None:
            try:
                self.proc.wait(timeout=timeout)
                return True
            except subprocess.TimeoutExpired:
                return False
        deadline = time.time() + timeout
        while time.time() < deadline:
            if not self.running():
                return True
            time.sleep(0.1)
        return not self.running()

    def stop(self, timeout: float = 8.0,
             safe_to_kill: Callable[[], bool] | None = None) -> int | None:
        """Graceful stop across macOS, Windows, and Linux; force kill as last resort.

        Azahar (Qt) requires a clean window close to flush recorded .ctm movies
        and settings to disk. Some closes then stall on a modal dialog (e.g.
        "Movie Saved"); ``safe_to_kill`` lets the caller say that everything
        worth keeping is on disk, so the stop force-kills right away instead
        of waiting out every signal.
        """
        pid = self._pid
        if not pid:
            return None
        sys_name = platform.system()
        if sys_name == "Windows":
            if self.running():
                # Graceful WM_CLOSE via taskkill without /F
                subprocess.run(["taskkill", "/PID", str(pid)], capture_output=True)
                self._await_close(timeout / 2, safe_to_kill)
            killed = False
            if self.running():
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True)
                killed = True
                self.wait(3)
            return self._finish(killed)

        if sys_name == "Darwin" and self.running():
            if macos_terminate_pid(pid):
                self._await_close(timeout, safe_to_kill)
        if sys_name == "Linux" and self.running() and linux_close_window(pid):
            self._await_close(timeout, safe_to_kill)
        for sig in (signal.SIGINT, signal.SIGTERM):
            if not self.running() or (safe_to_kill is not None and safe_to_kill()):
                break
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                break
            if self.wait(timeout / 2):
                break
        killed = False
        sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
        if self.running():
            try:
                os.kill(pid, sigkill)
                killed = True
            except ProcessLookupError:
                pass
            self.wait(3)
        return self._finish(killed)

    def _await_close(self, timeout: float, safe_to_kill: Callable[[], bool] | None) -> None:
        """Wait for a requested close; return early once ``safe_to_kill`` holds."""
        deadline = time.time() + timeout
        while self.running() and time.time() < deadline:
            if safe_to_kill is not None and safe_to_kill():
                self.wait(1.0)  # a brief grace period in case no dialog appears
                return
            time.sleep(0.1)

    def _finish(self, killed: bool) -> int | None:
        """Exit code after stop(): Popen's own, else 0 (or -9 when force-killed)."""
        if self.proc is not None:
            return self.proc.poll()
        self._exit_code = -9 if killed else 0
        return self._exit_code


def linux_close_window(pid: int) -> bool:
    """Ask an X11 window manager to close Azahar's own window."""
    wmctrl = shutil.which("wmctrl")
    if not wmctrl or not os.environ.get("DISPLAY"):
        return False
    try:
        result = subprocess.run([wmctrl, "-lp"], capture_output=True, text=True, timeout=3)
        for line in result.stdout.splitlines():
            fields = line.split(maxsplit=3)
            if len(fields) >= 3 and fields[2] == str(pid):
                close = subprocess.run(
                    [wmctrl, "-ic", fields[0]], capture_output=True, timeout=3
                )
                return close.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        pass
    return False


def macos_terminate_pid(pid: int) -> bool:
    """Ask a Cocoa app to quit via NSRunningApplication (no extra permissions)."""
    try:
        objc = ctypes.cdll.LoadLibrary(ctypes.util.find_library("objc"))
        ctypes.cdll.LoadLibrary("/System/Library/Frameworks/AppKit.framework/AppKit")
        objc.objc_getClass.restype = ctypes.c_void_p
        objc.objc_getClass.argtypes = [ctypes.c_char_p]
        objc.sel_registerName.restype = ctypes.c_void_p
        objc.sel_registerName.argtypes = [ctypes.c_char_p]
        send_pid = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                                    ctypes.c_int)(("objc_msgSend", objc))
        send_bool = ctypes.CFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)(
            ("objc_msgSend", objc))
        cls = objc.objc_getClass(b"NSRunningApplication")
        app = send_pid(cls, objc.sel_registerName(b"runningApplicationWithProcessIdentifier:"),
                       pid)
        if not app:
            return False
        return bool(send_bool(app, objc.sel_registerName(b"terminate")))
    except Exception:
        return False
