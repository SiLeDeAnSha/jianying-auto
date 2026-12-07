"""Core platform detection, Focus-Guard cross-process lock, cua-driver IPC, and window lifecycle."""
from __future__ import annotations

import argparse
import csv
import ctypes
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any


IS_WIN = sys.platform == "win32"

IS_MAC = sys.platform == "darwin"

PRIMARY_MOD = "ctrl" if IS_WIN else "cmd"

def _resolve_cua_bin() -> str:
    if os.environ.get("CUA_BIN"):
        return os.environ["CUA_BIN"]
    found = shutil.which("cua-driver") or (shutil.which("cua-driver.exe") if IS_WIN else None)
    if found:
        return found
    if IS_WIN:
        local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData/Local")
        for cand in (
            Path(local_app) / "Programs/Cua/cua-driver/bin/cua-driver.exe",
            Path.home() / ".local/bin/cua-driver.exe",
        ):
            if cand.exists():
                return str(cand)
        return str(Path(local_app) / "Programs/Cua/cua-driver/bin/cua-driver.exe")
    return str(Path.home() / ".local/bin/cua-driver")

def _resolve_jianying_app() -> str:
    if os.environ.get("JIANYING_APP"):
        return os.environ["JIANYING_APP"]
    if IS_WIN:
        local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData/Local")
        for cand in (
            Path(local_app) / "JianyingPro/Apps/JianyingPro.exe",
            Path(local_app) / "JianyingPro/JianyingPro.exe",
            Path("C:/Program Files/JianyingPro/JianyingPro.exe"),
        ):
            if cand.exists():
                return str(cand)
        return str(Path(local_app) / "JianyingPro/Apps/JianyingPro.exe")
    return "/Applications/VideoFusion-macOS.app"

CUA_BIN = _resolve_cua_bin()

CUA_APP = "/Applications/CuaDriver.app"

JIANYING_APP = _resolve_jianying_app()

JIANYING_MAIN_BIN = JIANYING_APP if IS_WIN else "/Applications/VideoFusion-macOS.app/Contents/MacOS/VideoFusion-macOS"

FFPROBE_BIN = shutil.which("ffprobe") or ("" if IS_WIN else ("/opt/homebrew/bin/ffprobe" if Path("/opt/homebrew/bin/ffprobe").exists() else "/Applications/VideoFusion-macOS.app/Contents/Resources/ffprobe"))

FFMPEG_BIN = shutil.which("ffmpeg") or ("" if IS_WIN else ("/opt/homebrew/bin/ffmpeg" if Path("/opt/homebrew/bin/ffmpeg").exists() else "/Applications/VideoFusion-macOS.app/Contents/Resources/ffmpeg"))

SESSION = f"jianying-ui-{os.getpid()}"

KEEP_SESSION = False

ALLOW_FOREGROUND = False

FOCUS_GUARD = True

FOCUS_GUARD_MOUSE_DRIFT_PX = 40.0

FOCUS_RESUME_AUTHORIZED = False

FOCUS_LOCK_TTL_SEC = 1800.0

_FG_ACTIVATED_ONCE = False

_LAST_SCRIPT_CURSOR_PX: tuple[float, float] | None = None

_IN_FOCUS_GUARD_CHECK = False

PERSISTENT_SESSION_NAME = "jianying-work"

_CURSOR_HIDDEN_SESSIONS: set[str] = set()

INTERACTIVE_CUA_TOOLS = frozenset({
    "click",
    "double_click",
    "right_click",
    "drag",
    "type_text",
    "press_key",
    "hotkey",
    "scroll",
    "set_value",
})

POINTER_CUA_TOOLS = frozenset({"click", "double_click", "right_click", "drag", "scroll"})

def _focus_lock_path() -> Path:
    override = os.environ.get("JIANYING_FOCUS_LOCK_PATH")
    if override:
        return Path(override)
    return Path(tempfile.gettempdir()) / "jianying_ui_focus_paused.lock"

def _read_focus_pause_lock() -> dict[str, Any] | None:
    p = _focus_lock_path()
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        ts = float(data.get("timestamp", 0.0))
        if ts > 0 and (time.time() - ts) > FOCUS_LOCK_TTL_SEC:
            p.unlink(missing_ok=True)
            return None
        return data
    except Exception:
        return None

def _write_focus_pause_lock(
    *,
    reason: str,
    frontmost: str,
    stage: str,
    drift_px: float | None = None,
) -> None:
    p = _focus_lock_path()
    payload: dict[str, Any] = {
        "timestamp": time.time(),
        "pid": os.getpid(),
        "reason": reason,
        "frontmost": frontmost,
        "stage": stage,
    }
    if drift_px is not None:
        payload["drift_px"] = drift_px
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(f".tmp.{os.getpid()}")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, p)
    except Exception:
        pass

def _clear_focus_pause_lock() -> None:
    try:
        _focus_lock_path().unlink(missing_ok=True)
    except Exception:
        pass

def _hide_agent_cursor_once() -> None:
    if SESSION in _CURSOR_HIDDEN_SESSIONS:
        return
    _CURSOR_HIDDEN_SESSIONS.add(SESSION)
    if Path(CUA_BIN).exists() or shutil.which(CUA_BIN):
        subprocess.run(
            [CUA_BIN, "call", "set_agent_cursor_enabled", json.dumps({"session": SESSION, "enabled": False})],
            capture_output=True,
        )

def _frontmost_app_info() -> tuple[str, str]:
    """Fast detection of current foreground app (name/title, bundle_id/exe_name) on both macOS and Windows (including SSH Session 0)."""
    if IS_WIN:
        try:
            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32
            hwnd = user32.GetForegroundWindow()
            if hwnd:
                # Local interactive desktop (Session 1): ~1ms Win32 lookup
                tbuf = ctypes.create_unicode_buffer(256)
                user32.GetWindowTextW(hwnd, tbuf, 256)
                title = tbuf.value.strip()
                fg_pid = ctypes.c_ulong()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(fg_pid))
                exe_name = ""
                if fg_pid.value:
                    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
                    hproc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, fg_pid.value)
                    if hproc:
                        try:
                            pbuf = ctypes.create_unicode_buffer(512)
                            psize = ctypes.c_ulong(512)
                            if kernel32.QueryFullProcessImageNameW(hproc, 0, pbuf, ctypes.byref(psize)):
                                exe_name = os.path.basename(pbuf.value)
                        finally:
                            kernel32.CloseHandle(hproc)
                return (title or exe_name, exe_name)
        except Exception:
            pass
        # SSH Session 0 fallback: query Session 1 desktop z-order via cua-driver
        try:
            res = cua_call("list_windows", {"on_screen_only": True}, allow_fail=True)
            wins = [w for w in (res.get("windows") or []) if w.get("is_on_screen", True) and w.get("z_index") is not None]
            if wins:
                top = max(wins, key=lambda w: int(w.get("z_index", -1)))
                return ((top.get("title") or top.get("app_name") or "").strip(), (top.get("app_name") or "").strip())
        except Exception:
            pass
        return ("", "")
    try:
        asn = subprocess.run(["lsappinfo", "front"], capture_output=True, text=True, timeout=1.5)
        if asn.returncode == 0 and asn.stdout.strip():
            info = subprocess.run(
                ["lsappinfo", "info", "-only", "bundleid", "-only", "name", asn.stdout.strip()],
                capture_output=True,
                text=True,
                timeout=1.5,
            )
            if info.returncode == 0 and info.stdout:
                txt = info.stdout
                m_name = re.search(r'^"([^"]+)"', txt)
                m_bid = re.search(r'bundleID="([^"]+)"', txt)
                return (m_name.group(1) if m_name else "", m_bid.group(1) if m_bid else "")
    except Exception:
        pass
    proc = subprocess.run(
        ["osascript", "-e", 'tell application "System Events" to get name of first application process whose frontmost is true'],
        capture_output=True,
        text=True,
    )
    return (proc.stdout.strip() if proc.returncode == 0 else "", "")

def _frontmost_app() -> str:
    name, _ = _frontmost_app_info()
    return name

def _is_jianying_frontmost() -> bool:
    name, bid = _frontmost_app_info()
    low_n = name.lower()
    low_b = bid.lower()
    if IS_WIN:
        if ("jianying" in low_b) or ("jianying" in low_n) or ("剪映" in name) or name.startswith("导出-"):
            return True
        # When neither Win32 nor Session 1 z-order returned an identifiable window, avoid false-positive yield
        if not name and not bid:
            return True
        return False
    return ("com.lemon.lvpro" in low_b) or ("videofusion" in low_n) or ("剪映" in name) or ("jianying" in low_n)

def _restore_frontmost_app(app_name: str) -> None:
    if not app_name:
        return
    if IS_WIN:
        if app_name.isdigit():
            try:
                ctypes.windll.user32.SetForegroundWindow(int(app_name))
            except Exception:
                pass
        return
    if app_name not in ("VideoFusion-macOS", "剪映专业版"):
        subprocess.run(["osascript", "-e", f'tell application "{app_name}" to activate'], capture_output=True)

class UIError(RuntimeError):
    pass

class FocusYieldedError(UIError):
    """Raised when the user leaves JianyingPro foreground or manually moves the mouse so automation pauses immediately."""

    def __init__(
        self,
        frontmost: str,
        stage: str = "",
        *,
        reason: str = "user_left_foreground",
        drift_px: float | None = None,
        completed: list[str] | None = None,
        remaining: list[str] | None = None,
        checkpoint_file: str | None = None,
    ):
        self.frontmost = frontmost or "unknown"
        self.stage = stage
        self.reason = reason
        self.drift_px = drift_px
        self.completed = list(completed) if completed else []
        self.remaining = list(remaining) if remaining else []
        self.checkpoint_file = checkpoint_file
        if reason == "user_moved_mouse":
            msg = f"Paused automatically because user manually moved the mouse (drift={drift_px}px > {FOCUS_GUARD_MOUSE_DRIFT_PX}px, stage={stage!r})."
        elif reason == "focus_paused_lock":
            msg = f"Paused automatically by cross-process Focus-Guard lock (frontmost={self.frontmost!r}, stage={stage!r}). Switch back to JianyingPro or pass --resume-focus after user confirmation."
        else:
            msg = f"Paused automatically because user switched foreground away from JianyingPro (frontmost={self.frontmost!r}, stage={stage!r})."
        super().__init__(msg)

def _get_cursor_xy() -> tuple[float, float] | None:
    """Read current OS cursor position via cua-driver (~5ms); returns None if unavailable (e.g. SSH Session 0)."""
    try:
        res = cua_call("get_cursor_position", {}, allow_fail=True)
        if not isinstance(res, dict):
            return None
        x = res.get("x")
        y = res.get("y")
        if x is None or y is None:
            pos = res.get("position") or res.get("cursor") or {}
            if isinstance(pos, dict):
                x, y = pos.get("x"), pos.get("y")
        if isinstance(x, (int, float)) and isinstance(y, (int, float)):
            return (float(x), float(y))
    except Exception:
        pass
    return None

def _record_script_cursor() -> None:
    """Remember where the script left the OS pointer after a foreground pointer action."""
    global _LAST_SCRIPT_CURSOR_PX
    if not (ALLOW_FOREGROUND and FOCUS_GUARD):
        return
    xy = _get_cursor_xy()
    if xy is not None:
        _LAST_SCRIPT_CURSOR_PX = xy

def check_focus_guard(
    stage: str = "",
    *,
    completed: list[str] | None = None,
    remaining: list[str] | None = None,
) -> None:
    """Pause immediately if cross-process pause lock is active, user left JianyingPro, or mouse drifted > 40px."""
    global _IN_FOCUS_GUARD_CHECK
    if not FOCUS_GUARD or _IN_FOCUS_GUARD_CHECK:
        return
    _IN_FOCUS_GUARD_CHECK = True
    try:
        # 1. Cross-process pause lock ALWAYS blocks foreground input until explicitly cleared via --resume-focus
        lock = _read_focus_pause_lock()
        if lock and not FOCUS_RESUME_AUTHORIZED:
            name, bid = _frontmost_app_info()
            label = f"{name} ({bid})" if (name and bid) else (name or bid or lock.get("frontmost") or "other app")
            raise FocusYieldedError(
                frontmost=label,
                stage=stage or f"locked_from:{lock.get('stage', '')}",
                reason="focus_paused_lock",
                completed=completed,
                remaining=remaining,
            )
        # 2. Foreground ownership check
        if not _is_jianying_frontmost():
            name, bid = _frontmost_app_info()
            label = f"{name} ({bid})" if (name and bid) else (name or bid or "other app")
            _write_focus_pause_lock(reason="user_left_foreground", frontmost=label, stage=stage)
            raise FocusYieldedError(
                frontmost=label,
                stage=stage,
                reason="user_left_foreground",
                completed=completed,
                remaining=remaining,
            )
        # 3. Manual mouse drift check
        if _LAST_SCRIPT_CURSOR_PX is not None:
            cur_xy = _get_cursor_xy()
            if cur_xy is not None:
                dx = cur_xy[0] - _LAST_SCRIPT_CURSOR_PX[0]
                dy = cur_xy[1] - _LAST_SCRIPT_CURSOR_PX[1]
                dist = (dx * dx + dy * dy) ** 0.5
                if dist > FOCUS_GUARD_MOUSE_DRIFT_PX:
                    _write_focus_pause_lock(
                        reason="user_moved_mouse",
                        frontmost="JianyingPro",
                        stage=stage,
                        drift_px=round(dist, 1),
                    )
                    raise FocusYieldedError(
                        frontmost="JianyingPro",
                        stage=stage,
                        reason="user_moved_mouse",
                        drift_px=round(dist, 1),
                        completed=completed,
                        remaining=remaining,
                    )
    finally:
        _IN_FOCUS_GUARD_CHECK = False

def ensure_jianying_frontmost(pid: int, *, stage: str = "", settle: float = 0.45) -> None:
    """Allow bringing JianyingPro forward at most ONCE per authorized session; honor cross-process pause lock."""
    global _FG_ACTIVATED_ONCE
    if FOCUS_GUARD:
        lock = _read_focus_pause_lock()
        if lock and not FOCUS_RESUME_AUTHORIZED:
            name, bid = _frontmost_app_info()
            label = f"{name} ({bid})" if (name and bid) else (name or bid or lock.get("frontmost") or "other app")
            raise FocusYieldedError(
                frontmost=label,
                stage=stage or f"locked_from:{lock.get('stage', '')}",
                reason="focus_paused_lock",
            )
    if _is_jianying_frontmost():
        _FG_ACTIVATED_ONCE = True
        return
    if _FG_ACTIVATED_ONCE and FOCUS_GUARD:
        check_focus_guard(stage=stage)
    activate_app(pid, settle=settle)

def _inspect_checkbox_in_png(
    png_path: str,
    bounds: dict[str, float],
    sx: float,
    sy: float,
    frame: dict[str, float],
    *,
    pixel_box: tuple[int, int, int, int] | None = None,
) -> tuple[bool | None, tuple[float, float] | None, int]:
    """Zero-dependency PNG cyan checkbox detector returning (is_checked, cyan_centroid_px, cyan_count)."""
    import struct
    import zlib

    try:
        with open(png_path, "rb") as f:
            data = f.read()
        if data[:8] != b"\x89PNG\r\n\x1a\n":
            return None, None, 0
        pos = 8
        idat = bytearray()
        w = h = color_type = 0
        while pos < len(data):
            length = struct.unpack(">I", data[pos : pos + 4])[0]
            ctype = data[pos + 4 : pos + 8]
            chunk = data[pos + 8 : pos + 8 + length]
            pos += 12 + length
            if ctype == b"IHDR":
                w, h, _, color_type = struct.unpack(">IIBB", chunk[:10])
            elif ctype == b"IDAT":
                idat.extend(chunk)
            elif ctype == b"IEND":
                break
        if color_type not in (2, 6) or w <= 0 or h <= 0:
            return None, None, 0
        raw = zlib.decompress(bytes(idat))
        bpp = 4 if color_type == 6 else 3
        stride = w * bpp

        if pixel_box is not None:
            x0, y0, x1, y1 = pixel_box
            x0, x1 = max(0, x0), min(w, x1)
            y0, y1 = max(0, y0), min(h, y1)
        else:
            rx = frame["x"] - bounds["x"]
            ry = frame["y"] - bounds["y"]
            # Cover JianYing right-inspector checkbox padding (+0..+44pt) while staying clear of right-side VIP diamond icons
            x0 = max(0, int((rx - 2.0) * sx))
            x1 = min(w, int((rx + 44.0) * sx))
            y0 = max(0, int((ry - 4.0) * sy))
            y1 = min(h, int((ry + max(frame.get("h", 22.0), 22.0) + 18.0) * sy))
        if x1 <= x0 or y1 <= y0:
            return None, None, 0

        prev = bytearray(stride)
        idx = 0
        cyan = 0
        sum_x = 0.0
        sum_y = 0.0
        total = 0
        for y in range(y1):
            ft = raw[idx]
            idx += 1
            row = bytearray(raw[idx : idx + stride])
            idx += stride
            if ft == 1:
                for i in range(bpp, stride):
                    row[i] = (row[i] + row[i - bpp]) & 0xFF
            elif ft == 2:
                for i in range(stride):
                    row[i] = (row[i] + prev[i]) & 0xFF
            elif ft == 3:
                for i in range(stride):
                    a = row[i - bpp] if i >= bpp else 0
                    row[i] = (row[i] + ((a + prev[i]) >> 1)) & 0xFF
            elif ft == 4:
                for i in range(stride):
                    a = row[i - bpp] if i >= bpp else 0
                    b = prev[i]
                    c = prev[i - bpp] if i >= bpp else 0
                    p = a + b - c
                    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                    row[i] = (row[i] + (a if (pa <= pb and pa <= pc) else (b if pb <= pc else c))) & 0xFF
            if y >= y0:
                for x in range(x0, x1):
                    o = x * bpp
                    r, g, b = row[o], row[o + 1], row[o + 2]
                    total += 1
                    if g > 135 and b > 140 and (g - r) > 45:
                        cyan += 1
                        sum_x += x
                        sum_y += y
            prev = row
        if total == 0:
            return None, None, 0
        centroid = (round(sum_x / cyan, 2), round(sum_y / cyan, 2)) if cyan > 0 else None
        return (cyan >= 25), centroid, cyan
    except Exception:
        return None, None, 0

def _detect_checkbox_box_in_png(
    png_path: str,
    bounds: dict[str, float],
    sx: float,
    sy: float,
    frame: dict[str, float],
    *,
    pixel_box: tuple[int, int, int, int] | None = None,
) -> dict[str, Any] | None:
    """Visually locate JianYing's ~12x12pt rounded-square checkbox (checked cyan OR unchecked gray) inside the row ROI.

    Strictly prefers the leftmost valid square component so right-side cyan VIP diamond icons can never hijack clicks.
    Returns {'checked', 'cx', 'cy', 'x0', 'y0', 'x1', 'y1', 'w', 'h', 'fill_ratio'} in screenshot pixels, or None.
    """
    try:
        from PIL import Image
    except Exception:
        return None
    try:
        im = Image.open(png_path).convert("RGB")
        iw, ih = im.size
        if pixel_box is not None:
            x0, y0, x1, y1 = pixel_box
        else:
            rx = frame["x"] - bounds["x"]
            ry = frame["y"] - bounds["y"]
            # Reach slightly left of frame.x (-24pt) in case AX frame starts at text, and cap at +56pt to stay clear of VIP icons
            x0 = int(round((rx - 24.0) * sx))
            x1 = int(round((rx + 56.0) * sx))
            y0 = int(round((ry - 6.0) * sy))
            y1 = int(round((ry + frame["h"] + 6.0) * sy))
        x0, y0 = max(0, x0), max(0, y0)
        x1, y1 = min(iw, x1), min(ih, y1)
        rw, rh = x1 - x0, y1 - y0
        if rw < 10 or rh < 10:
            return None

        px = im.load()
        bg_samples: list[tuple[int, int, int]] = []
        for by in (y0 + 1, max(y0, y1 - 2)):
            for bx in range(x0, x1, max(1, rw // 16)):
                r, g, b = px[bx, by]
                if max(r, g, b) <= 58 and (max(r, g, b) - min(r, g, b)) <= 8:
                    bg_samples.append((r, g, b))
        if bg_samples:
            bg_lum = sum((v[0] + v[1] + v[2]) / 3.0 for v in bg_samples) / len(bg_samples)
        else:
            bg_lum = 38.0

        scale_avg = max(0.5, (sx + sy) / 2.0)
        min_side = max(7, int(round(8.5 * scale_avg)))
        max_side = max(18, int(round(18.0 * scale_avg)))

        def _scan_mode(mode: str) -> dict[str, Any] | None:
            mask = [[False] * rw for _ in range(rh)]
            for dy in range(rh):
                py = y0 + dy
                for dx in range(rw):
                    r, g, b = px[x0 + dx, py]
                    if mode == "cyan":
                        if g > 130 and b > 140 and r < 95 and (g - r) > 45:
                            mask[dy][dx] = True
                    else:
                        lum = (r + g + b) / 3.0
                        if (bg_lum + 20.0 <= lum <= 135.0) and (max(r, g, b) - min(r, g, b) <= 10):
                            mask[dy][dx] = True

            visited = [[False] * rw for _ in range(rh)]
            best: dict[str, Any] | None = None
            for sy_i in range(rh):
                for sx_i in range(rw):
                    if not mask[sy_i][sx_i] or visited[sy_i][sx_i]:
                        continue
                    q = [(sx_i, sy_i)]
                    visited[sy_i][sx_i] = True
                    min_x = max_x = sx_i
                    min_y = max_y = sy_i
                    area = 0
                    while q:
                        cx_i, cy_i = q.pop()
                        area += 1
                        if cx_i < min_x:
                            min_x = cx_i
                        if cx_i > max_x:
                            max_x = cx_i
                        if cy_i < min_y:
                            min_y = cy_i
                        if cy_i > max_y:
                            max_y = cy_i
                        for nx, ny in ((cx_i - 1, cy_i), (cx_i + 1, cy_i), (cx_i, cy_i - 1), (cx_i, cy_i + 1)):
                            if 0 <= nx < rw and 0 <= ny < rh and mask[ny][nx] and not visited[ny][nx]:
                                visited[ny][nx] = True
                                q.append((nx, ny))
                    bw = max_x - min_x + 1
                    bh = max_y - min_y + 1
                    if not (min_side <= bw <= max_side and min_side <= bh <= max_side):
                        continue
                    aspect = bw / float(bh)
                    if not (0.72 <= aspect <= 1.38):
                        continue
                    fill = area / float(bw * bh)
                    min_fill = 0.45 if mode == "cyan" else 0.68
                    if fill < min_fill:
                        continue
                    score = (min_x, -fill)
                    cand = {
                        "checked": mode == "cyan",
                        "cx": round(x0 + (min_x + max_x) / 2.0, 2),
                        "cy": round(y0 + (min_y + max_y) / 2.0, 2),
                        "x0": x0 + min_x,
                        "y0": y0 + min_y,
                        "x1": x0 + max_x,
                        "y1": y0 + max_y,
                        "w": bw,
                        "h": bh,
                        "fill_ratio": round(fill, 3),
                        "_score": score,
                    }
                    if best is None or cand["_score"] < best["_score"]:
                        best = cand
            return best

        res_c = _scan_mode("cyan")
        res_g = _scan_mode("gray")
        if res_c and res_g:
            chosen = res_c if res_c["x0"] <= res_g["x0"] else res_g
        else:
            chosen = res_c or res_g
        if chosen is not None:
            chosen.pop("_score", None)
        return chosen
    except Exception:
        return None


def _is_checkbox_checked_in_png(
    png_path: str,
    bounds: dict[str, float],
    sx: float,
    sy: float,
    frame: dict[str, float],
    *,
    pixel_box: tuple[int, int, int, int] | None = None,
) -> bool | None:
    checked, _, _ = _inspect_checkbox_in_png(png_path, bounds, sx, sy, frame, pixel_box=pixel_box)
    return checked

POPUP_TITLE_KEYWORDS = ("版本更新", "数据图表", "更新", "升级", "VIP", "会员", "公告", "活动", "提示")

POPUP_DISMISS_LABELS = ("automationcloseBtn", "automationcancelBtn", "automationcancel", "暂不更新", "稍后再说", "跳过", "关闭", "取消")

MODAL_SHEET_TITLES = frozenset({"打开", "Open", "存储", "Save"})

def _dismiss_blocking_modals(pid: int, *, max_rounds: int = 5) -> list[dict[str, Any]]:
    """Dismiss on-screen modal sheets/alerts (layer > 0, e.g. missing preset path / NSOpenPanel) blocking Home or Editor."""
    dismissed: list[dict[str, Any]] = []
    for _ in range(max_rounds):
        wins = list_jianying_windows(pid)
        blockers = [
            w for w in wins
            if w.get("is_on_screen")
            and int(w.get("layer") or 0) > 0
            and (w.get("bounds") or {}).get("width", 0) >= 180
            and (w.get("bounds") or {}).get("height", 0) >= 80
            and not (w.get("title") or "").strip().startswith("导出")
        ]
        if not blockers:
            break
        # Dismiss topmost modal first (highest z_index)
        blockers.sort(key=lambda w: int(w.get("z_index") or 0), reverse=True)
        progressed = False
        for w in blockers:
            wid = w["window_id"]
            title = (w.get("title") or "").strip()
            st = cua_call(
                "get_window_state",
                {"pid": pid, "window_id": wid, "tree_format": "elements", "max_elements": 120, "include_screenshot": False},
                allow_fail=True,
            )
            tree_md = str(st.get("tree_markdown") or "")
            cands = (st.get("elements") or []) + (st.get("observations") or [])
            acted = False
            # 1) macOS file sheets (GoToWindow / open-panel / 打开) dismiss cleanly with Escape
            is_sheet = (
                title in MODAL_SHEET_TITLES
                or "AXSheet" in tree_md
                or "GoToWindow" in tree_md
                or "open-panel" in tree_md
            )
            if not is_sheet:
                for cand in cands:
                    lbl = (cand.get("label") or cand.get("title") or "").strip()
                    if lbl in POPUP_DISMISS_LABELS and cand.get("frame"):
                        try:
                            click_frame_center(pid, w, cand["frame"], delivery_mode="background")
                            dismissed.append({"window_id": wid, "title": title, "action": f"click:{lbl}"})
                            acted = True
                            break
                        except Exception:
                            pass
            if not acted:
                cua_call("press_key", {"pid": pid, "window_id": wid, "key": "escape", "delivery_mode": "background"}, allow_fail=True)
                dismissed.append({"window_id": wid, "title": title, "action": "escape_sheet" if is_sheet else "escape"})
                acted = True
            if acted:
                progressed = True
                time.sleep(0.35)
                break
        if not progressed:
            break
    return dismissed

def _close_known_popups(pid: int) -> list[str]:
    """Silently dismiss unexpected JianyingPro update/promo/chart modal windows without stealing focus."""
    closed: list[str] = []
    for w in list_jianying_windows(pid):
        title = (w.get("title") or "").strip()
        if not title or title == "剪映专业版" or title.startswith("导出"):
            continue
        b = w.get("bounds") or {}
        if b.get("width", 0) < 220 or b.get("height", 0) < 120:
            continue
        if not any(k.lower() in title.lower() for k in POPUP_TITLE_KEYWORDS):
            continue
        wid = w["window_id"]
        dismissed = False
        st = cua_call(
            "get_window_state",
            {"pid": pid, "window_id": wid, "tree_format": "elements", "max_elements": 120, "include_screenshot": False},
            allow_fail=True,
        )
        for cand in (st.get("elements") or []) + (st.get("observations") or []):
            lbl = (cand.get("label") or "").strip()
            if lbl in POPUP_DISMISS_LABELS and cand.get("frame"):
                try:
                    click_frame_center(pid, w, cand["frame"], delivery_mode="background")
                    dismissed = True
                    break
                except Exception:
                    pass
        if not dismissed:
            cua_call("press_key", {"pid": pid, "window_id": wid, "key": "escape", "delivery_mode": "background"}, allow_fail=True)
        closed.append(title)
    if closed:
        time.sleep(0.45)
    return closed

_EMIT_SINK: list[dict[str, Any]] | None = None

def _emit(payload: dict[str, Any], code: int = 0) -> int:
    if _EMIT_SINK is not None:
        _EMIT_SINK.append(payload)
        return code
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code

def ensure_cua_daemon(timeout: float = 12.0) -> None:
    if not (Path(CUA_BIN).exists() or shutil.which(CUA_BIN)):
        raise UIError(f"cua-driver binary not found at {CUA_BIN!r}. Install cua-driver or set CUA_BIN.")
    if subprocess.run([CUA_BIN, "status"], capture_output=True).returncode == 0:
        return
    if IS_WIN:
        # Prefer `autostart kick` so the daemon runs in the interactive desktop session (Session 1) even when triggered from SSH (Session 0)
        kick = subprocess.run([CUA_BIN, "autostart", "kick"], capture_output=True)
        if kick.returncode != 0:
            flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            subprocess.Popen([CUA_BIN, "serve"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags)
    else:
        subprocess.run(["open", "-g", CUA_APP], check=True)
    deadline = time.time() + timeout
    while time.time() < deadline:
        if subprocess.run([CUA_BIN, "status"], capture_output=True).returncode == 0:
            return
        time.sleep(0.4)
    raise UIError("CuaDriver daemon failed to start within timeout")

def cua_call(tool: str, args: dict[str, Any], *, allow_fail: bool = False) -> dict[str, Any]:
    if tool not in ("start_session", "end_session", "set_agent_cursor_enabled"):
        _hide_agent_cursor_once()
    payload = dict(args)
    payload["session"] = SESSION

    # Hard Focus-Guard enforcement directly at the cua_call boundary so no caller can bypass it
    is_fg_interactive = False
    if FOCUS_GUARD and not _IN_FOCUS_GUARD_CHECK:
        if tool == "bring_to_front":
            lock = _read_focus_pause_lock()
            if lock and not FOCUS_RESUME_AUTHORIZED:
                name, bid = _frontmost_app_info()
                label = f"{name} ({bid})" if (name and bid) else (name or bid or lock.get("frontmost") or "other app")
                raise FocusYieldedError(frontmost=label, stage="cua_call:bring_to_front", reason="focus_paused_lock")
            if not _is_jianying_frontmost():
                if not ALLOW_FOREGROUND:
                    raise UIError("Refused cua_call('bring_to_front') without --allow-foreground.")
                if _FG_ACTIVATED_ONCE:
                    check_focus_guard(stage="cua_call:bring_to_front")
        elif tool in INTERACTIVE_CUA_TOOLS:
            dmode = str(payload.get("delivery_mode") or "foreground").lower()
            if dmode != "background":
                is_fg_interactive = True
                check_focus_guard(stage=f"cua_call:{tool}")

    for attempt in range(3):
        proc = subprocess.run(
            [CUA_BIN, "call", tool, json.dumps(payload)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        err_text = ((proc.stderr or "") or (proc.stdout or "")).strip()
        if proc.returncode != 0 and attempt < 2:
            if "daemon is not running" in err_text.lower():
                ensure_cua_daemon()
                continue
            if "session_ended" in err_text and tool != "start_session":
                subprocess.run(
                    [CUA_BIN, "call", "start_session", json.dumps({"session": SESSION})],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
                _CURSOR_HIDDEN_SESSIONS.discard(SESSION)
                _hide_agent_cursor_once()
                continue
        break
    if proc.returncode != 0 and not allow_fail:
        raise UIError(f"cua-driver {tool} failed ({proc.returncode}): {err_text}")
    stdout_s = (proc.stdout or "").strip()
    try:
        res = json.loads(stdout_s) if stdout_s else {}
    except json.JSONDecodeError:
        res = {"raw": stdout_s, "stderr": (proc.stderr or "").strip()}
    if is_fg_interactive and tool in POINTER_CUA_TOOLS and isinstance(res, dict) and not res.get("code") and not res.get("refusal"):
        _record_script_cursor()
    return res

WIN_OCR_SCRIPT = Path(__file__).resolve().parent.parent / "win_ocr.ps1"

def _win_ocr_window(pid: int, wid: int) -> tuple[dict[str, Any], list[dict[str, Any]], str]:
    """Capture 1:1 window screenshot locally and run zero-dependency Windows WinRT OCR (0 LLM tokens)."""
    shot = os.path.join(tempfile.gettempdir(), f"jianying_win_ocr_{wid}.png")
    st = cua_call(
        "get_window_state",
        {
            "pid": pid,
            "window_id": wid,
            "tree_format": "elements",
            "include_screenshot": True,
            "max_image_dimension": 0,
            "screenshot_out_file": shot,
        },
        allow_fail=True,
    )
    if not WIN_OCR_SCRIPT.exists() or not Path(shot).exists():
        return st, [], shot
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(WIN_OCR_SCRIPT), shot],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    raw = (proc.stdout or "").strip()
    if not raw:
        return st, [], shot
    try:
        parsed = json.loads(raw)
        items = parsed if isinstance(parsed, list) else [parsed]
        return st, [x for x in items if isinstance(x, dict) and x.get("text")], shot
    except json.JSONDecodeError:
        return st, [], shot

def _find_rightmost_cyan_button(img_path: str, x_min_r: float, x_max_r: float, y_min_r: float, y_max_r: float) -> tuple[int, int] | None:
    """Locate JianYing's signature cyan button (Export) by rightmost contiguous cyan pixel run."""
    try:
        from PIL import Image
        import numpy as np
    except ImportError:
        return None
    if not Path(img_path).exists():
        return None
    arr = np.asarray(Image.open(img_path).convert("RGB"))
    h, w, _ = arr.shape
    x0, x1 = int(w * x_min_r), int(w * x_max_r)
    y0, y1 = int(h * y_min_r), int(h * y_max_r)
    roi = arr[y0:y1, x0:x1]
    mask = (roi[:, :, 0] < 80) & (roi[:, :, 1] > 170) & (roi[:, :, 2] > 175)
    active = np.where(mask.sum(axis=0) >= 6)[0]
    if len(active) < 10:
        return None
    splits = np.where(np.diff(active) > 6)[0] + 1
    runs = np.split(active, splits)
    valid = [r for r in runs if (r[-1] - r[0]) >= 25] or [max(runs, key=len)]
    r = valid[-1]
    ys, xs = np.where(mask[:, r[0]:r[-1] + 1])
    if len(xs) < 40:
        return None
    return (int(x0 + r[0] + xs.mean()), int(y0 + ys.mean()))

def get_main_pid() -> int | None:
    if IS_WIN:
        # Prefer the JianyingPro.exe PID that owns a real visible "剪映专业版" window in Session 1
        if Path(CUA_BIN).exists() or shutil.which(CUA_BIN):
            try:
                lw = cua_call("list_windows", {}, allow_fail=True)
                jy_wins = [
                    w for w in (lw.get("windows") or [])
                    if (w.get("title") or "") == "剪映专业版"
                    or (w.get("app_name") or "").lower() == "jianyingpro.exe"
                ]
                jy_wins.sort(key=lambda x: ((x.get("title") == "剪映专业版"), (x.get("bounds") or {}).get("width", 0)), reverse=True)
                if jy_wins and jy_wins[0].get("pid"):
                    return int(jy_wins[0]["pid"])
            except Exception:
                pass
        ps_cmd = (
            "Get-Process -Name JianyingPro -ErrorAction SilentlyContinue | "
            "Sort-Object @{e={$_.MainWindowHandle -ne 0};Descending=$true}, WS -Descending | "
            "Select-Object -First 1 -ExpandProperty Id"
        )
        proc = subprocess.run(["powershell", "-NoProfile", "-Command", ps_cmd], capture_output=True, text=True, encoding="utf-8", errors="replace")
        out = (proc.stdout or "").strip()
        if out.isdigit():
            return int(out)
        tl = subprocess.run(["tasklist", "/FI", "IMAGENAME eq JianyingPro.exe", "/FO", "CSV", "/NH"], capture_output=True, text=True, encoding="utf-8", errors="replace")
        for row in csv.reader(io.StringIO(tl.stdout or "")):
            if len(row) >= 2 and row[1].strip().isdigit():
                return int(row[1].strip())
        return None
    proc = subprocess.run(["pgrep", "-f", JIANYING_MAIN_BIN], capture_output=True, text=True)
    pids = [int(x) for x in proc.stdout.split() if x.strip().isdigit()]
    return pids[0] if pids else None

def list_jianying_windows(pid: int) -> list[dict[str, Any]]:
    return cua_call("list_windows", {"pid": pid}).get("windows") or []

def classify_windows(pid: int) -> dict[str, Any]:
    wins = list_jianying_windows(pid)
    export_win = next(
        (
            w for w in wins
            if (w.get("title") or "").startswith("导出")
            and (w.get("bounds") or {}).get("width", 0) >= 400
            and (w.get("bounds") or {}).get("height", 0) >= 300
        ),
        None,
    )
    main_cands = [
        w for w in wins
        if w.get("title") == "剪映专业版"
    ]

    editor_win = None
    home_win = None
    drafts_visible: list[str] = []
    export_done = False

    if export_win:
        st = cua_call("get_window_state", {"pid": pid, "window_id": export_win["window_id"], "tree_format": "elements", "include_screenshot": False}, allow_fail=True)
        labels = {e.get("label") for e in (st.get("elements") or [])}
        export_done = "automationcloseBtn" in labels

    for w in sorted(main_cands, key=lambda x: (bool(x.get("is_on_screen")), (x.get("bounds") or {}).get("width", 0)), reverse=True):
        st = cua_call("get_window_state", {"pid": pid, "window_id": w["window_id"], "tree_format": "elements", "include_screenshot": False}, allow_fail=True)
        el_labels = {e.get("label") for e in (st.get("elements") or [])}
        obs_labels = [o.get("label") or "" for o in (st.get("observations") or [])]
        if "MainWindowTitleBarExportBtn" in el_labels:
            editor_win = w
        elif any(lbl.startswith("HomePageDraftTitle:") for lbl in obs_labels) or "HomePageStartProjectDesp" in obs_labels:
            home_win = w
            drafts_visible = [
                lbl[len("HomePageDraftTitle:"):]
                for lbl in obs_labels
                if lbl.startswith("HomePageDraftTitle:")
            ]
        elif IS_WIN and not obs_labels and (w.get("bounds") or {}).get("width", 0) >= 600:
            # Windows JianYing 11.9+ Qt6Quick strips UIA children; classify cleanly via local WinRT OCR
            _, ocr_items, _ = _win_ocr_window(pid, w["window_id"])
            joined = " ".join(it["text"] for it in ocr_items)
            if any(k in joined for k in ("本地草稿", "开始创作", "发现更多")):
                home_win = w
                local_anchor = next((it for it in ocr_items if "本地草稿" in it["text"]), None)
                if local_anchor:
                    drafts_visible = [
                        it["text"] for it in ocr_items
                        if it["y"] > local_anchor["y"] + 40 and it["x"] >= local_anchor["x"] - 30
                        and not any(s in it["text"] for s in ("M", "00：", "00:"))
                    ][:20]
            elif any(k in joined for k in ("播放器", "时间线", "音频", "音頻", "特效", "转场", "草稿名称")):
                editor_win = w

    # Off-Space editor windows may have an empty AX tree before activation; identify by size + distinct window_id
    if not editor_win:
        home_id = home_win["window_id"] if home_win else None
        for w in main_cands:
            if w["window_id"] != home_id and (w.get("bounds") or {}).get("width", 0) >= 800:
                editor_win = w
                break

    if export_win:
        stage = "export_done" if export_done else "export_dialog"
    elif editor_win and editor_win.get("is_on_screen"):
        stage = "editor"
    elif home_win:
        stage = "home"
    elif editor_win:
        stage = "editor"
    else:
        stage = "starting"

    return {
        "pid": pid,
        "stage": stage,
        "home_window": home_win,
        "editor_window": editor_win,
        "export_window": export_win,
        "drafts_visible": drafts_visible,
        "window_count": len(wins),
    }

def click_frame_center(
    pid: int,
    window: dict[str, Any],
    frame: dict[str, float],
    *,
    x_offset_pt: float | None = None,
    y_offset_pt: float = 0.0,
    delivery_mode: str = "foreground",
) -> None:
    wid = window["window_id"]
    cur_win = window
    for retry in range(2):
        bounds = cur_win["bounds"]
        shot_path = os.path.join(tempfile.gettempdir(), f"jianying_ui_{wid}.png")
        st = cua_call(
            "get_window_state",
            {
                "pid": pid,
                "window_id": wid,
                "tree_format": "elements",
                "include_screenshot": True,
                "max_image_dimension": 0,
                "screenshot_out_file": shot_path,
            },
        )
        sw = st.get("screenshot_width") or bounds["width"]
        sh = st.get("screenshot_height") or bounds["height"]
        sx = sw / bounds["width"]
        sy = sh / bounds["height"]

        pt_x = (frame["x"] + x_offset_pt) if x_offset_pt is not None else (frame["x"] + frame["w"] / 2.0)
        pt_y = frame["y"] + frame["h"] / 2.0 + y_offset_pt
        cx = int(round((pt_x - bounds["x"]) * sx))
        cy = int(round((pt_y - bounds["y"]) * sy))
        if delivery_mode == "foreground":
            ensure_jianying_frontmost(pid, stage="click_frame_center")
            check_focus_guard(stage="click_frame_center")
        res = cua_call(
            "click",
            {"pid": pid, "window_id": wid, "x": cx, "y": cy, "delivery_mode": delivery_mode},
            allow_fail=True,
        )
        if delivery_mode == "foreground" and not res.get("code") and not res.get("refusal"):
            _record_script_cursor()
        err_code = res.get("code") or (res.get("refusal") or {}).get("code")
        if err_code in ("px_frame_mismatch", "screenshot_context_missing") and retry == 0:
            if not ALLOW_FOREGROUND:
                raise UIError(f"Aborted without stealing focus ({err_code}): JianyingPro window is off-screen or resized. Pass --allow-foreground only when foreground interaction is authorized.")
            ensure_jianying_frontmost(pid, stage="click_frame_center_retry", settle=0.4)
            wins_now = list_jianying_windows(pid)
            cur_win = next((w for w in wins_now if w["window_id"] == wid), cur_win)
            continue
        if err_code == "target_occluded" and delivery_mode == "background":
            if not ALLOW_FOREGROUND:
                raise UIError("Aborted without stealing focus (target_occluded): JianyingPro is covered by another window. Pass --allow-foreground to allow bringing it forward.")
            ensure_jianying_frontmost(pid, stage="click_target_occluded", settle=0.35)
            res = cua_call(
                "click",
                {"pid": pid, "window_id": wid, "x": cx, "y": cy, "delivery_mode": "foreground"},
                allow_fail=True,
            )
            err_code = res.get("code") or (res.get("refusal") or {}).get("code")
        if err_code == "foreground_unavailable":
            if not ALLOW_FOREGROUND:
                raise UIError("Aborted without stealing focus (foreground_unavailable). Pass --allow-foreground to authorize foreground click.")
            ensure_jianying_frontmost(pid, stage="click_desktop_fallback", settle=0.35)
            dshot = os.path.join(tempfile.gettempdir(), f"jianying_ui_desktop_{os.getpid()}.png")
            dst = cua_call(
                "get_desktop_state",
                {"max_image_dimension": 0, "screenshot_out_file": dshot},
            )
            scr = cua_call("get_screen_size", {})
            scale = float(scr.get("scale_factor") or dst.get("scale_factor") or sx)
            dx = int(round(pt_x * scale))
            dy = int(round(pt_y * scale))
            check_focus_guard(stage="click_desktop_fallback_exec")
            cua_call("click", {"scope": "desktop", "x": dx, "y": dy, "delivery_mode": "foreground"})
            return
        if err_code:
            raise UIError(f"click failed: {json.dumps(res, ensure_ascii=False)}")
        return

def activate_app(pid: int, settle: float = 0.7) -> None:
    global _FG_ACTIVATED_ONCE, _LAST_SCRIPT_CURSOR_PX
    if FOCUS_GUARD:
        lock = _read_focus_pause_lock()
        if lock and not FOCUS_RESUME_AUTHORIZED:
            name, bid = _frontmost_app_info()
            label = f"{name} ({bid})" if (name and bid) else (name or bid or lock.get("frontmost") or "other app")
            raise FocusYieldedError(frontmost=label, stage="activate_app_blocked_by_lock", reason="focus_paused_lock")
    if not ALLOW_FOREGROUND:
        raise UIError("Refused to activate JianyingPro without --allow-foreground (strict no-focus-steal mode).")
    if FOCUS_GUARD and _FG_ACTIVATED_ONCE and not _is_jianying_frontmost():
        check_focus_guard(stage="activate_app_blocked_reacquire")
    if FOCUS_RESUME_AUTHORIZED:
        _clear_focus_pause_lock()
    if IS_MAC:
        subprocess.run(
            ["osascript", "-e", f'tell application "{JIANYING_APP}" to activate'],
            capture_output=True,
        )
    cua_call("bring_to_front", {"pid": pid}, allow_fail=True)
    _FG_ACTIVATED_ONCE = True
    time.sleep(settle)
    _LAST_SCRIPT_CURSOR_PX = _get_cursor_xy()

def stop_jianying(timeout: float = 10.0) -> bool:
    pid = get_main_pid()
    if not pid:
        return False
    if IS_WIN:
        subprocess.run(["taskkill", "/PID", str(pid)], capture_output=True)
        deadline = time.time() + timeout
        while time.time() < deadline:
            if not get_main_pid():
                time.sleep(0.9)
                return True
            time.sleep(0.3)
        subprocess.run(["taskkill", "/F", "/IM", "JianyingPro.exe"], capture_output=True)
        time.sleep(1.0)
        return True
    subprocess.run(["kill", "-TERM", str(pid)], capture_output=True)
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not get_main_pid():
            time.sleep(0.9)
            return True
        time.sleep(0.3)
    subprocess.run(["kill", "-KILL", str(pid)], capture_output=True)
    time.sleep(1.0)
    return True

def launch_and_wait_home(wait_sec: float = 25.0) -> dict[str, Any]:
    if not get_main_pid():
        if IS_WIN:
            if not Path(JIANYING_APP).exists():
                raise UIError(f"JianyingPro.exe not found at {JIANYING_APP!r}. Install JianyingPro or set JIANYING_APP.")
            # Prefer cua-driver launch_app so JianyingPro starts inside Session 1 interactive desktop even when invoked from SSH
            lr = cua_call("launch_app", {"path": JIANYING_APP}, allow_fail=True)
            if lr.get("status") == "refused" or lr.get("refusal"):
                flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                subprocess.Popen([JIANYING_APP], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags)
        else:
            last_err = None
            for _ in range(3):
                proc = subprocess.run(["open", "-g", JIANYING_APP], capture_output=True, text=True)
                if proc.returncode == 0:
                    last_err = None
                    break
                last_err = (proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}"
                time.sleep(1.0)
            if last_err is not None and not get_main_pid():
                raise UIError(f"Failed to launch JianyingPro via open -g: {last_err}")
    deadline = time.time() + wait_sec
    pid = None
    while time.time() < deadline:
        pid = get_main_pid()
        if pid:
            _dismiss_blocking_modals(pid)
            _close_known_popups(pid)
            state = classify_windows(pid)
            if state["home_window"] and state["drafts_visible"]:
                return state
        time.sleep(0.8)
    raise UIError(f"JianyingPro Home screen did not become ready within {wait_sec}s (pid={pid})")

def cmd_status(_: argparse.Namespace) -> int:
    ensure_cua_daemon()
    pid = get_main_pid()
    if not pid:
        return _emit({"ok": True, "running": False, "pid": None, "stage": "stopped", "drafts_visible": []})
    st = classify_windows(pid)
    return _emit(
        {
            "ok": True,
            "running": True,
            "pid": pid,
            "stage": st["stage"],
            "home_window_id": st["home_window"]["window_id"] if st["home_window"] else None,
            "editor_window_id": st["editor_window"]["window_id"] if st["editor_window"] else None,
            "export_window_id": st["export_window"]["window_id"] if st["export_window"] else None,
            "drafts_visible": st["drafts_visible"],
        }
    )

def cmd_restart(args: argparse.Namespace) -> int:
    ensure_cua_daemon()
    was_running = stop_jianying()
    state = launch_and_wait_home(wait_sec=args.wait)
    return _emit(
        {
            "ok": True,
            "was_running": was_running,
            "pid": state["pid"],
            "stage": state["stage"],
            "home_window_id": state["home_window"]["window_id"],
            "drafts_visible": state["drafts_visible"],
        }
    )

def _pbpaste() -> str:
    if IS_WIN:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", "[Console]::OutputEncoding=[Text.Encoding]::UTF8; Get-Clipboard -Raw"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        return proc.stdout if proc.returncode == 0 else ""
    proc = subprocess.run(["pbpaste"], capture_output=True, text=True)
    return proc.stdout if proc.returncode == 0 else ""

def _pbcopy(text: str) -> None:
    if IS_WIN:
        subprocess.run(
            ["powershell", "-NoProfile", "-Command", "[Console]::InputEncoding=[Text.Encoding]::UTF8; $t=[Console]::In.ReadToEnd(); Set-Clipboard -Value $t"],
            input=text,
            text=True,
            encoding="utf-8",
            capture_output=True,
        )
        return
    subprocess.run(["pbcopy"], input=text, text=True, capture_output=True)

def _is_numeric_like(text: str) -> bool:
    s = text.strip().replace("%", "").replace("°", "").replace("x", "").replace("X", "").replace("dB", "").replace("s", "").strip()
    if not s:
        return False
    try:
        float(s)
        return True
    except ValueError:
        return False
