"""Screen capture and display extraction for Azahar.

Captures the emulator's window without stealing focus, and crops the image
into individual top and bottom 3DS screens using Pillow.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import platform
import shutil
import subprocess
from pathlib import Path

from PIL import Image


def get_macos_window_id_for_pid(pid: int) -> int | None:
    """Find the main on-screen window ID for a given process on macOS."""
    if platform.system() != "Darwin":
        return None
    try:
        cg = ctypes.cdll.LoadLibrary(ctypes.util.find_library("CoreGraphics"))
        cf = ctypes.cdll.LoadLibrary(ctypes.util.find_library("CoreFoundation"))

        # kCGWindowListOptionOnScreenOnly = 1, kCGWindowListExcludeDesktopElements = 16
        options = 1 | 16
        kCGNullWindowID = 0

        cg.CGWindowListCopyWindowInfo.restype = ctypes.c_void_p
        cg.CGWindowListCopyWindowInfo.argtypes = [ctypes.c_uint32, ctypes.c_uint32]

        cf.CFArrayGetCount.restype = ctypes.c_long
        cf.CFArrayGetCount.argtypes = [ctypes.c_void_p]

        cf.CFArrayGetValueAtIndex.restype = ctypes.c_void_p
        cf.CFArrayGetValueAtIndex.argtypes = [ctypes.c_void_p, ctypes.c_long]

        cf.CFDictionaryGetValue.restype = ctypes.c_void_p
        cf.CFDictionaryGetValue.argtypes = [ctypes.c_void_p, ctypes.c_void_p]

        cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]

        cf.CFNumberGetValue.restype = ctypes.c_bool
        cf.CFNumberGetValue.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]

        cf.CFRelease.restype = None
        cf.CFRelease.argtypes = [ctypes.c_void_p]

        k_owner_pid = cf.CFStringCreateWithCString(None, b"kCGWindowOwnerPID", 0x08000100)
        k_window_num = cf.CFStringCreateWithCString(None, b"kCGWindowNumber", 0x08000100)
        k_bounds = cf.CFStringCreateWithCString(None, b"kCGWindowBounds", 0x08000100)
        k_w_width = cf.CFStringCreateWithCString(None, b"Width", 0x08000100)
        k_w_height = cf.CFStringCreateWithCString(None, b"Height", 0x08000100)

        arr = cg.CGWindowListCopyWindowInfo(options, kCGNullWindowID)
        if not arr:
            return None
        count = cf.CFArrayGetCount(arr)

        best_wid = None
        max_area = 0

        for i in range(count):
            d = cf.CFArrayGetValueAtIndex(arr, i)
            owner_ref = cf.CFDictionaryGetValue(d, k_owner_pid)
            if not owner_ref:
                continue
            cur_pid = ctypes.c_int()
            # 3 = kCFNumberIntType
            if not cf.CFNumberGetValue(owner_ref, 3, ctypes.byref(cur_pid)):
                continue
            if cur_pid.value != pid:
                continue

            num_ref = cf.CFDictionaryGetValue(d, k_window_num)
            wid = ctypes.c_uint32()
            if not cf.CFNumberGetValue(num_ref, 3, ctypes.byref(wid)):
                continue

            bounds_ref = cf.CFDictionaryGetValue(d, k_bounds)
            w, h = 0, 0
            if bounds_ref:
                w_ref = cf.CFDictionaryGetValue(bounds_ref, k_w_width)
                h_ref = cf.CFDictionaryGetValue(bounds_ref, k_w_height)
                w_val, h_val = ctypes.c_double(), ctypes.c_double()
                if cf.CFNumberGetValue(w_ref, 13, ctypes.byref(w_val)): # kCFNumberDoubleType
                    w = w_val.value
                if cf.CFNumberGetValue(h_ref, 13, ctypes.byref(h_val)):
                    h = h_val.value

            area = w * h
            if area > max_area and area > 10000: # filter out 0x0 or tooltip overlays
                max_area = area
                best_wid = wid.value

        cf.CFRelease(arr)
        for k in (k_owner_pid, k_window_num, k_bounds, k_w_width, k_w_height):
            cf.CFRelease(k)
        return best_wid
    except Exception:
        return None


def get_linux_window_id_for_pid(pid: int) -> str | None:
    """Resolve the X11 Window ID for a given PID on Linux."""
    if shutil.which("xdotool"):
        for args in (
            ["xdotool", "search", "--onlyvisible", "--pid", str(pid)],
            ["xdotool", "search", "--pid", str(pid)],
        ):
            try:
                res = subprocess.run(args, capture_output=True, text=True, timeout=5)
                lines = [l.strip() for l in res.stdout.splitlines() if l.strip()]
                if lines:
                    return lines[-1]
            except (OSError, subprocess.TimeoutExpired):
                pass
    if shutil.which("wmctrl"):
        try:
            res = subprocess.run(["wmctrl", "-lp"], capture_output=True, text=True, timeout=5)
            for line in res.stdout.splitlines():
                parts = line.split()
                if len(parts) >= 3 and parts[2] == str(pid):
                    return parts[0]
        except (OSError, subprocess.TimeoutExpired):
            pass
    return None


def get_windows_handle_for_pid(pid: int) -> int | None:
    """Find the handle of the largest visible window for a PID on Windows."""
    if platform.system() != "Windows":
        return None
    try:
        user32 = ctypes.windll.user32  # type: ignore[attr-defined]
        try:
            user32.SetProcessDPIAware()
        except Exception:
            pass

        class RECT(ctypes.Structure):
            _fields_ = [
                ("left", ctypes.c_long),
                ("top", ctypes.c_long),
                ("right", ctypes.c_long),
                ("bottom", ctypes.c_long),
            ]

        best_handle: int | None = None
        max_area = 0

        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def callback(hwnd: int, _lparam: int) -> bool:
            nonlocal best_handle, max_area
            if not user32.IsWindowVisible(hwnd):
                return True
            win_pid = ctypes.c_ulong()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(win_pid))
            if win_pid.value != pid:
                return True
            rect = RECT()
            # Try DWM extended frame bounds first (excludes invisible resize borders)
            got_dwm = False
            try:
                dwmapi = ctypes.windll.dwmapi  # type: ignore[attr-defined]
                DWMWA_EXTENDED_FRAME_BOUNDS = 9
                if dwmapi.DwmGetWindowAttribute(
                    hwnd, DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(rect), ctypes.sizeof(rect)
                ) == 0:
                    got_dwm = True
            except Exception:
                pass
            if not got_dwm and not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                return True
            w = rect.right - rect.left
            h = rect.bottom - rect.top
            area = w * h
            if area > max_area and area > 10000:
                max_area = area
                best_handle = hwnd
            return True

        user32.EnumWindows(WNDENUMPROC(callback), 0)
        return best_handle
    except Exception:
        return None


def capture_window(pid: int, output_path: Path) -> Path:
    """Capture the window of the given PID to output_path across macOS, Linux, and Windows."""
    output_path = Path(output_path).resolve()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    sys_name = platform.system()

    if sys_name == "Darwin":
        wid = get_macos_window_id_for_pid(pid)
        if wid is not None:
            cmd = ["screencapture", "-l", str(wid), "-x", "-o", str(output_path)]
            res = subprocess.run(cmd, capture_output=True, text=True)
            if res.returncode == 0 and output_path.exists() and output_path.stat().st_size > 0:
                return output_path
    elif sys_name == "Linux":
        wid = get_linux_window_id_for_pid(pid)
        if wid is not None:
            if shutil.which("maim"):
                res = subprocess.run(["maim", "-i", str(wid), str(output_path)], capture_output=True)
                if res.returncode == 0 and output_path.exists() and output_path.stat().st_size > 0:
                    return output_path
            if shutil.which("import"):
                res = subprocess.run(["import", "-window", str(wid), str(output_path)], capture_output=True)
                if res.returncode == 0 and output_path.exists() and output_path.stat().st_size > 0:
                    return output_path
    elif sys_name == "Windows":
        from PIL import ImageGrab

        handle = get_windows_handle_for_pid(pid)
        if handle:
            image = ImageGrab.grab(window=handle)
            image.save(output_path)
            return output_path

    raise RuntimeError(f"Could not capture the Azahar window for PID {pid}")


def _detect_viewport_top(img: Image.Image) -> int:
    """Detect the bottom edge of the macOS window titlebar (where black letterbox begins)."""
    w, h = img.size
    rgb = img.convert("RGB")
    max_scan = min(h // 4, 140)
    probe_x = min(w - 1, max(8, w // 20))
    for y in range(max_scan):
        r, g, b = rgb.getpixel((probe_x, y))
        if r <= 4 and g <= 4 and b <= 4:
            return y
    return 0


def split_screens(
    image_path: Path,
    out_dir: Path | None = None,
    upright: bool = False,
    window_chrome: bool = True,
) -> tuple[Path, Path]:
    """Split captured screenshot into (top_screen.png, bottom_screen.png).

    Detects the macOS titlebar and Azahar's letterbox/pillarbox margins to crop
    the exact 3DS top screen (400x240) and bottom screen (320x240).
    """
    img = Image.open(image_path)
    w, h = img.size
    out_dir = (out_dir or image_path.parent).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    top_path = out_dir / f"{image_path.stem}_top.png"
    bottom_path = out_dir / f"{image_path.stem}_bottom.png"

    content_top = _detect_viewport_top(img) if window_chrome else 0
    vw = w
    vh = h - content_top

    if upright:
        # Upright default layout (layout_option=0, upright_screen=true):
        # Rotated 90 deg: combined native is 480x400 (top 240x400 + bottom 240x320)
        scale = min(vw / 480.0, vh / 400.0)
        top_w = round(240 * scale)
        top_h = round(400 * scale)
        bot_w = round(240 * scale)
        bot_h = round(320 * scale)
        stack_left = round((vw - (top_w + bot_w)) / 2)
        top_y = content_top + round((vh - top_h) / 2)
        bot_y = content_top + round((vh - bot_h) / 2)
        left_crop = img.crop((stack_left, top_y, stack_left + top_w, top_y + top_h))
        right_crop = img.crop((stack_left + top_w, bot_y, stack_left + top_w + bot_w, bot_y + bot_h))
        left_crop.save(top_path)
        right_crop.save(bottom_path)
    else:
        # Standard default layout (layout_option=0, upright_screen=false):
        # Combined native is 400x480: Top is 400x240, Bottom is 320x240 centered horizontally.
        scale = min(vw / 400.0, vh / 480.0)
        top_w = round(400 * scale)
        top_h = round(240 * scale)
        bot_w = round(320 * scale)
        bot_h = round(240 * scale)
        stack_top = content_top + round((vh - (top_h + bot_h)) / 2)
        top_x = round((vw - top_w) / 2)
        bot_x = round((vw - bot_w) / 2)

        top_crop = img.crop((top_x, stack_top, top_x + top_w, stack_top + top_h))
        bottom_crop = img.crop((bot_x, stack_top + top_h, bot_x + bot_w, stack_top + top_h + bot_h))
        top_crop.save(top_path)
        bottom_crop.save(bottom_path)

    return top_path, bottom_path
