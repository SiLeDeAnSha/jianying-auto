#!/usr/bin/env python3
"""Flue-style zero-token local CLI bridge for JianYing Pro (macOS) via cua-driver.

All subcommands emit a single JSON object to stdout and exit 0 on success, non-zero on failure.

Subcommands:
  status   Inspect JianyingPro process, window stage, and visible drafts (read-only).
  restart  Gracefully quit & relaunch JianyingPro so macOS scans newly written drafts.
  open     Open a named draft from the Home screen and wait until Editor is ready.
  export   Open the Export dialog, optionally dry-run, or export MP4 and verify with ffprobe.
"""
from __future__ import annotations

import argparse
import csv
import ctypes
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
_FG_ACTIVATED_ONCE = False
_LAST_SCRIPT_CURSOR_PX: tuple[float, float] | None = None
PERSISTENT_SESSION_NAME = "jianying-work"
_CURSOR_HIDDEN_SESSIONS: set[str] = set()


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
    ):
        self.frontmost = frontmost or "unknown"
        self.stage = stage
        self.reason = reason
        self.drift_px = drift_px
        self.completed = list(completed) if completed else []
        self.remaining = list(remaining) if remaining else []
        if reason == "user_moved_mouse":
            msg = f"Paused automatically because user manually moved the mouse (drift={drift_px}px > {FOCUS_GUARD_MOUSE_DRIFT_PX}px, stage={stage!r})."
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
    """Pause immediately if user switched foreground away from JianyingPro OR manually moved the mouse > 40px."""
    if not FOCUS_GUARD:
        return
    if not _is_jianying_frontmost():
        name, bid = _frontmost_app_info()
        label = f"{name} ({bid})" if (name and bid) else (name or bid or "other app")
        raise FocusYieldedError(
            frontmost=label,
            stage=stage,
            reason="user_left_foreground",
            completed=completed,
            remaining=remaining,
        )
    if _LAST_SCRIPT_CURSOR_PX is not None:
        cur_xy = _get_cursor_xy()
        if cur_xy is not None:
            dx = cur_xy[0] - _LAST_SCRIPT_CURSOR_PX[0]
            dy = cur_xy[1] - _LAST_SCRIPT_CURSOR_PX[1]
            dist = (dx * dx + dy * dy) ** 0.5
            if dist > FOCUS_GUARD_MOUSE_DRIFT_PX:
                raise FocusYieldedError(
                    frontmost="JianyingPro",
                    stage=stage,
                    reason="user_moved_mouse",
                    drift_px=round(dist, 1),
                    completed=completed,
                    remaining=remaining,
                )


def ensure_jianying_frontmost(pid: int, *, stage: str = "", settle: float = 0.45) -> None:
    """Allow bringing JianyingPro forward at most ONCE per invocation; if user leaves afterwards, yield immediately."""
    global _FG_ACTIVATED_ONCE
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
POPUP_DISMISS_LABELS = ("automationcloseBtn", "automationcancel", "暂不更新", "稍后再说", "跳过", "关闭", "取消")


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


def _emit(payload: dict[str, Any], code: int = 0) -> int:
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
        return json.loads(stdout_s) if stdout_s else {}
    except json.JSONDecodeError:
        return {"raw": stdout_s, "stderr": (proc.stderr or "").strip()}


WIN_OCR_SCRIPT = Path(__file__).resolve().parent / "win_ocr.ps1"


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
    global _FG_ACTIVATED_ONCE
    if not ALLOW_FOREGROUND:
        raise UIError("Refused to activate JianyingPro without --allow-foreground (strict no-focus-steal mode).")
    if _FG_ACTIVATED_ONCE and FOCUS_GUARD and not _is_jianying_frontmost():
        check_focus_guard(stage="activate_app_blocked_reacquire")
    if IS_MAC:
        subprocess.run(
            ["osascript", "-e", f'tell application "{JIANYING_APP}" to activate'],
            capture_output=True,
        )
    cua_call("bring_to_front", {"pid": pid}, allow_fail=True)
    _FG_ACTIVATED_ONCE = True
    time.sleep(settle)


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
            state = classify_windows(pid)
            if state["home_window"] and state["drafts_visible"]:
                return state
        time.sleep(0.8)
    raise UIError(f"JianyingPro Home screen did not become ready within {wait_sec}s (pid={pid})")


def probe_mp4(path: Path) -> dict[str, Any]:
    info: dict[str, Any] = {"path": str(path), "size_bytes": path.stat().st_size}
    if not FFPROBE_BIN or not Path(FFPROBE_BIN).exists():
        return info
    proc = subprocess.run(
        [
            FFPROBE_BIN,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=codec_name,width,height,r_frame_rate",
            "-show_entries",
            "format=duration,size",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        text=True,
    )
    if proc.returncode == 0:
        data = json.loads(proc.stdout)
        streams = data.get("streams") or []
        fmt = data.get("format") or {}
        if streams:
            s0 = streams[0]
            info["codec"] = s0.get("codec_name")
            info["width"] = s0.get("width")
            info["height"] = s0.get("height")
            info["r_frame_rate"] = s0.get("r_frame_rate")
        if fmt.get("duration") is not None:
            info["duration_sec"] = round(float(fmt["duration"]), 3)
    return info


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


def _open_draft_internal(draft_name: str, wait_sec: float = 25.0) -> dict[str, Any]:
    ensure_cua_daemon()
    pid = get_main_pid()
    if not pid:
        state = launch_and_wait_home(wait_sec=wait_sec)
        pid = state["pid"]
    else:
        state = classify_windows(pid)
        if not state["home_window"] and state["editor_window"]:
            # Return to home via menu
            cua_call("invoke_menu", {"pid": pid, "window_id": state["editor_window"]["window_id"], "path": ["剪映专业版", "返回首页"]}, allow_fail=True)
            deadline = time.time() + 12.0
            while time.time() < deadline:
                state = classify_windows(pid)
                if state["home_window"] and state["home_window"].get("is_on_screen"):
                    break
                time.sleep(0.6)

    if not state["home_window"]:
        raise UIError("Home window not available; run `jianying_ui.py restart` first.")

    home_wid = state["home_window"]["window_id"]
    used_virtual_display = False
    if IS_MAC:
        disp = cua_call(
            "agent_display",
            {"action": "create", "width": 1920, "height": 1080, "name": "JianyingHome"},
            allow_fail=True,
        )
        if disp.get("display_id") is not None:
            used_virtual_display = True
            cua_call(
                "set_window_frame",
                {
                    "pid": pid,
                    "window_id": home_wid,
                    "x": disp["x"],
                    "y": disp["y"] + 30,
                    "width": 1440,
                    "height": 900,
                },
                allow_fail=True,
            )
            time.sleep(0.5)
        else:
            activate_app(pid, settle=0.8)
    else:
        if ALLOW_FOREGROUND:
            activate_app(pid, settle=0.6)

    wins = list_jianying_windows(pid)
    home_win = next((w for w in wins if w["window_id"] == home_wid), None)
    if not home_win or home_win["bounds"]["width"] < 600:
        activate_app(pid, settle=0.8)
        wins = list_jianying_windows(pid)
        home_win = next((w for w in wins if w["window_id"] == home_wid), None)
    if not home_win or home_win["bounds"]["width"] < 600:
        raise UIError(f"Home window is collapsed or missing: {home_win}")

    st = cua_call("get_window_state", {"pid": pid, "window_id": home_win["window_id"], "tree_format": "elements", "include_screenshot": False})
    target_label = f"HomePageDraftTitle:{draft_name}"
    obs = st.get("observations") or []
    target = next((o for o in obs if o.get("label") == target_label), None)

    # Windows JianYing 11.9+ Qt6Quick fallback: ensure Home window is tall enough to show Local Drafts shelf, then OCR
    if not target and IS_WIN and not obs:
        hb = home_win.get("bounds") or {}
        if hb.get("height", 0) < 760:
            cua_call("set_window_frame", {"pid": pid, "window_id": home_win["window_id"], "x": 80, "y": 40, "width": 1440, "height": 960}, allow_fail=True)
            time.sleep(0.7)
        clean_req = re.sub(r"[^a-zA-Z0-9\u4e00-\u9fff]+", "", draft_name).lower()
        prefix = clean_req[:4]
        suffix = clean_req[-4:] if len(clean_req) >= 4 else clean_req
        cand_ocr = None
        ocr_items: list[dict[str, Any]] = []
        min_y = 200
        for scroll_pass in range(4):
            st_ocr, ocr_items, _ = _win_ocr_window(pid, home_win["window_id"])
            sw = int(st_ocr.get("screenshot_width") or (home_win.get("bounds") or {}).get("width") or 1280)
            sh = int(st_ocr.get("screenshot_height") or (home_win.get("bounds") or {}).get("height") or 720)
            local_anc = next((it for it in ocr_items if "本地草稿" in it["text"] or "草稿" == it["text"].strip()), None)
            min_y = (local_anc["y"] + 30) if local_anc else int(sh * 0.25)
            for it in ocr_items:
                if it["y"] < min_y:
                    continue
                t_clean = re.sub(r"[^a-zA-Z0-9\u4e00-\u9fff]+", "", it["text"]).lower()
                if len(t_clean) < 3:
                    continue
                if clean_req in t_clean or t_clean in clean_req or (len(prefix) >= 4 and prefix in t_clean) or (len(suffix) >= 4 and suffix in t_clean):
                    cand_ocr = it
                    break
            if cand_ocr:
                break
            if scroll_pass < 3:
                # Scroll down over right-hand Home pane to reveal the Local Drafts shelf below banners
                cua_call(
                    "scroll",
                    {
                        "pid": pid,
                        "window_id": home_win["window_id"],
                        "x": int(sw * 0.62),
                        "y": int(sh * 0.68),
                        "delta_x": 0,
                        "delta_y": -600,
                    },
                    allow_fail=True,
                )
                time.sleep(0.65)
        if not cand_ocr:
            vis = [it["text"] for it in ocr_items if it["y"] >= min_y]
            raise UIError(f"Draft {draft_name!r} not found via WinRT OCR on Home screen. Visible OCR text: {vis[:15]}")
        cx = cand_ocr["x"] + max(cand_ocr["w"] // 2, 25)
        cy = max(cand_ocr["y"] - 80, 10)
        for attempt_idx, mode in enumerate(("background", "foreground")):
            if mode == "foreground" and not ALLOW_FOREGROUND:
                break
            cua_call("click", {"pid": pid, "window_id": home_win["window_id"], "x": cx, "y": cy, "delivery_mode": mode}, allow_fail=True)
            sub_deadline = time.time() + 6.0
            while time.time() < sub_deadline:
                time.sleep(0.8)
                wins_poll = list_jianying_windows(pid)
                ed_cand = next(
                    (w for w in wins_poll if w["window_id"] != home_wid and w.get("title") == "剪映专业版" and (w.get("bounds") or {}).get("width", 0) >= 800),
                    None,
                )
                if ed_cand:
                    time.sleep(1.5)
                    return {
                        "ok": True,
                        "pid": pid,
                        "draft": draft_name,
                        "editor_window_id": ed_cand["window_id"],
                        "stage": "editor",
                        "attempt": attempt_idx + 1,
                        "mode": f"win_ocr_{mode}",
                    }
        raise UIError(f"Editor window did not appear after WinRT OCR click on {cand_ocr['text']!r}")

    if not target:
        visible = [o["label"][len("HomePageDraftTitle:"):] for o in obs if (o.get("label") or "").startswith("HomePageDraftTitle:")]
        raise UIError(f"Draft {draft_name!r} not found on Home screen. Visible drafts: {visible}. Run `restart` if newly created.")

    # On 1:1 virtual display, pure background click opens the draft with zero focus steal.
    # Newly launched Qt windows occasionally absorb the first click for activation, so retry cleanly.
    attempts = ["background", "background", "foreground"] if used_virtual_display else ["foreground", "foreground"]
    deadline = time.time() + wait_sec
    for idx, mode in enumerate(attempts):
        if mode == "foreground" and idx > 0:
            activate_app(pid, settle=0.6)
            wins_now = list_jianying_windows(pid)
            home_win = next((w for w in wins_now if w["window_id"] == home_wid), home_win)
            st_now = cua_call("get_window_state", {"pid": pid, "window_id": home_win["window_id"], "tree_format": "elements", "include_screenshot": False}, allow_fail=True)
            t_now = next((o for o in (st_now.get("observations") or []) if o.get("label") == target_label), None)
            if t_now:
                target = t_now
        click_frame_center(pid, home_win, target["frame"], y_offset_pt=-45.0, delivery_mode=mode)
        sub_deadline = min(deadline, time.time() + 4.5)
        while time.time() < sub_deadline:
            time.sleep(0.7)
            wins_poll = list_jianying_windows(pid)
            ed_cand = next(
                (w for w in wins_poll if w["window_id"] != home_wid and w.get("title") == "剪映专业版" and (w.get("bounds") or {}).get("width", 0) >= 800),
                None,
            )
            if ed_cand:
                time.sleep(1.5)
                return {
                    "ok": True,
                    "pid": pid,
                    "draft": draft_name,
                    "editor_window_id": ed_cand["window_id"],
                    "stage": "editor",
                    "attempt": idx + 1,
                    "mode": mode,
                }
    raise UIError(f"Editor window did not appear after clicking draft {draft_name!r}")


def cmd_open(args: argparse.Namespace) -> int:
    res = _open_draft_internal(args.draft, wait_sec=args.wait)
    return _emit(res)


def _open_export_dialog(pid: int, ed_win: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    wins = list_jianying_windows(pid)
    ed_live = next(w for w in wins if w["window_id"] == ed_win["window_id"])
    st = cua_call("get_window_state", {"pid": pid, "window_id": ed_live["window_id"], "tree_format": "elements", "include_screenshot": False})
    ebtn = next((e for e in (st.get("elements") or []) if e.get("label") == "MainWindowTitleBarExportBtn"), None)
    if not ebtn:
        if IS_WIN:
            # Windows JianYing 11.9+ Qt6Quick strips UIA children: click top-right cyan "导出" button via WinRT OCR / verified geometry
            st_ocr, items, _ = _win_ocr_window(pid, ed_live["window_id"])
            sw = int(st_ocr.get("screenshot_width") or (ed_live.get("bounds") or {}).get("width") or 1920)
            sh = int(st_ocr.get("screenshot_height") or (ed_live.get("bounds") or {}).get("height") or 1080)
            exp_ocr = next((it for it in items if "导出" in it["text"] and it["x"] > sw * 0.80 and it["y"] < sh * 0.08), None)
            cx = (exp_ocr["x"] + exp_ocr["w"] // 2) if exp_ocr else int(sw * 0.918)
            cy = (exp_ocr["y"] + exp_ocr["h"] // 2) if exp_ocr else int(sh * 0.018)
            activate_app(pid, settle=0.5)
            cua_call("click", {"pid": pid, "window_id": ed_live["window_id"], "x": cx, "y": cy, "delivery_mode": "foreground"})
            sub_deadline = time.time() + 6.0
            while time.time() < sub_deadline:
                time.sleep(0.5)
                cur = classify_windows(pid)
                if cur["export_window"]:
                    exp_win = cur["export_window"]
                    est = cua_call("get_window_state", {"pid": pid, "window_id": exp_win["window_id"], "tree_format": "elements", "include_screenshot": False})
                    return exp_win, est
            raise UIError("Export dialog did not appear after clicking Windows top-right 导出 button")
        raise UIError("MainWindowTitleBarExportBtn not found in Editor window")

    for mode in ("background", "background", "foreground"):
        if mode == "foreground":
            activate_app(pid, settle=0.5)
        click_frame_center(pid, ed_live, ebtn["frame"], delivery_mode=mode)
        sub_deadline = time.time() + 4.0
        while time.time() < sub_deadline:
            time.sleep(0.5)
            cur = classify_windows(pid)
            if cur["export_window"]:
                exp_win = cur["export_window"]
                est = cua_call("get_window_state", {"pid": pid, "window_id": exp_win["window_id"], "tree_format": "elements", "include_screenshot": False})
                return exp_win, est
    raise UIError("Export dialog did not appear after clicking MainWindowTitleBarExportBtn")


def _extract_export_path(exp_state: dict[str, Any]) -> Path | None:
    for ob in exp_state.get("observations") or []:
        val = ob.get("value") or ob.get("label") or ""
        if not isinstance(val, str):
            continue
        s = val.strip()
        is_abs = s.startswith("/") or bool(re.match(r"^[A-Za-z]:[\\/]", s))
        if is_abs and s.lower().endswith((".mp4", ".mov")):
            return Path(s)
    return None


RES_LABELS = {
    "480p": "480P",
    "720p": "720P",
    "1080p": "1080P",
    "2k": "2K",
    "4k": "4K",
    "original": "原始",
}
FPS_LABELS = {"24", "25", "29.97", "30", "50", "59.94", "60", "120"}


def _select_combobox_popup_option(
    pid: int,
    parent_win: dict[str, Any],
    trigger_frame: dict[str, float],
    option_label: str,
) -> str:
    """Click a Qt ComboBox in parent_win (foreground), locate its layer-8 popup, and click option_label."""
    known_onscreen_ids = {
        w["window_id"]
        for w in list_jianying_windows(pid)
        if w.get("is_on_screen")
    }
    known_onscreen_ids.add(parent_win["window_id"])
    click_frame_center(pid, parent_win, trigger_frame, delivery_mode="foreground")
    deadline = time.time() + 4.0
    popup_win = None
    popup_state = None
    while time.time() < deadline:
        time.sleep(0.35)
        for w in list_jianying_windows(pid):
            if (
                w["window_id"] not in known_onscreen_ids
                and w.get("is_on_screen")
                and (w.get("bounds") or {}).get("height", 0) >= 60
                and (w.get("bounds") or {}).get("width", 0) >= 80
            ):
                pst = cua_call(
                    "get_window_state",
                    {"pid": pid, "window_id": w["window_id"], "tree_format": "elements", "include_screenshot": False},
                    allow_fail=True,
                )
                if pst.get("observations"):
                    popup_win, popup_state = w, pst
                    break
        if popup_win:
            break

    if not popup_win or not popup_state:
        raise UIError(f"Dropdown popup did not appear while selecting {option_label!r}")

    obs = popup_state.get("observations") or []
    match = next(
        (
            o for o in obs
            if (o.get("label") or "").strip().lower() == option_label.lower()
            or (o.get("value") or "").strip().lower() == option_label.lower()
        ),
        None,
    )
    if not match:
        avail = [o.get("label") or o.get("value") for o in obs]
        raise UIError(f"Option {option_label!r} not found in dropdown; available: {avail}")

    click_frame_center(pid, popup_win, match["frame"], delivery_mode="foreground")
    time.sleep(0.35)
    return str(match.get("label") or match.get("value"))


def _require_editor_window(draft_name: str | None, wait_sec: float = 25.0) -> tuple[int, dict[str, Any]]:
    ensure_cua_daemon()
    if draft_name:
        opened = _open_draft_internal(draft_name, wait_sec=wait_sec)
        pid = opened["pid"]
        cur = classify_windows(pid)
    else:
        pid = get_main_pid()
        if not pid:
            raise UIError("JianyingPro is not running. Pass --draft <name> or run `open` first.")
        cur = classify_windows(pid)
    if not cur["editor_window"]:
        raise UIError(f"Editor window not active (stage={cur['stage']}). Pass --draft <name> or run `open` first.")
    _close_known_popups(pid)
    return pid, cur["editor_window"]


def _parse_timecode_sec(raw: str, fps: float = 30.0) -> float:
    """Parse seconds ('2.5', '12.5s') or timecode ('MM:SS', 'HH:MM:SS', 'HH:MM:SS:FF') into seconds."""
    s = raw.strip()
    if s.endswith(("s", "S")) and ":" not in s:
        s = s[:-1].strip()
    if ":" not in s:
        return max(0.0, float(s))
    parts = [p.strip() for p in s.split(":")]
    if len(parts) == 2:
        return int(parts[0]) * 60.0 + float(parts[1])
    if len(parts) == 3:
        return int(parts[0]) * 3600.0 + int(parts[1]) * 60.0 + float(parts[2])
    if len(parts) == 4:
        return int(parts[0]) * 3600.0 + int(parts[1]) * 60.0 + int(parts[2]) + (float(parts[3]) / max(fps, 1.0))
    raise UIError(f"Unrecognized timecode format: {raw!r}")


def _read_timeline_progress(pid: int, ed_win: dict[str, Any], fps: float = 30.0) -> dict[str, Any]:
    wid = ed_win["window_id"]
    bounds = ed_win["bounds"]
    st = cua_call("get_window_state", {"pid": pid, "window_id": wid, "tree_format": "elements", "max_elements": 600, "include_screenshot": False})
    obs = st.get("observations") or []
    cur_o = next(
        (o for o in obs if (o.get("label") or "").startswith("currentProgress|") and (o.get("frame") or {}).get("x", 0) - bounds["x"] >= 340.0),
        None,
    )
    tot_o = next(
        (o for o in obs if (o.get("label") or "").startswith("totalProgress|") and (o.get("frame") or {}).get("x", 0) - bounds["x"] >= 340.0),
        None,
    )
    cur_tc = cur_o["label"].split("|", 1)[1].strip() if cur_o else None
    tot_tc = tot_o["label"].split("|", 1)[1].strip() if tot_o else None
    return {
        "current_tc": cur_tc,
        "total_tc": tot_tc,
        "current_sec": round(_parse_timecode_sec(cur_tc, fps=fps), 3) if cur_tc else None,
        "total_sec": round(_parse_timecode_sec(tot_tc, fps=fps), 3) if tot_tc else None,
        "obs": obs,
    }


def _zoom_timeline_fit(pid: int, ed_win: dict[str, Any]) -> bool:
    """Fit full timeline into one viewport: prefer native Shift+Z shortcut, fall back to quicklyAdjustZoomFit button."""
    wid = ed_win["window_id"]
    if _is_jianying_frontmost():
        cua_call("hotkey", {"pid": pid, "window_id": wid, "keys": ["shift", "z"], "delivery_mode": "foreground"}, allow_fail=True)
        time.sleep(0.45)
        return True
    st = cua_call("get_window_state", {"pid": pid, "window_id": wid, "tree_format": "elements", "max_elements": 600, "include_screenshot": False})
    btn = next((o for o in (st.get("observations") or []) if o.get("label") == "quicklyAdjustZoomFit"), None)
    if not btn:
        return False
    click_frame_center(pid, ed_win, btn["frame"], delivery_mode="background")
    time.sleep(0.55)
    return True


def _seek_timeline(
    pid: int,
    ed_win: dict[str, Any],
    *,
    target_sec: float | None = None,
    clip_filter: str | None = None,
    edge: str = "start",
    offset_sec: float = 0.0,
    fps: float = 30.0,
) -> dict[str, Any]:
    """Position the timeline playhead precisely using ruler geometry + closed-loop currentProgress verification."""
    wid = ed_win["window_id"]
    bounds = ed_win["bounds"]
    zoomed_fit = _zoom_timeline_fit(pid, ed_win)

    prog = _read_timeline_progress(pid, ed_win, fps=fps)
    obs = prog["obs"]
    total_sec = prog["total_sec"]
    clips = [o for o in obs if (o.get("label") or "").startswith("MTLSVideoP:")]
    if not clips:
        clips = [o for o in obs if (o.get("label") or "").startswith("MTLS")]
    if not clips:
        raise UIError("No timeline segments (MTLS*) found to calibrate timeline ruler.")

    clips.sort(key=lambda o: o["frame"]["x"])
    x_left = min(c["frame"]["x"] for c in clips)
    x_right = max(c["frame"]["x"] + c["frame"]["w"] for c in clips)
    span_px = max(x_right - x_left, 1.0)

    # Locate the timeline ruler y-band directly below the timeline toolbar (quicklyAdjustZoomFit / adsorb)
    tb = next((o for o in obs if o.get("label") in ("quicklyAdjustZoomFit", "adsorb", "zoomOut")), None)
    if tb:
        ruler_y = tb["frame"]["y"] + tb["frame"]["h"] + 16.0
    else:
        ruler_y = min(c["frame"]["y"] for c in clips) - 24.0
    # Clamp ruler_y safely above the top-most timeline segment
    min_clip_y = min(c["frame"]["y"] for c in clips)
    if ruler_y >= min_clip_y - 4.0:
        ruler_y = max(bounds["y"] + bounds["height"] * 0.56, min_clip_y - 18.0)

    # Mode A: seek directly to a named clip's start/end edge (+ optional offset_sec)
    matched_clip = None
    if clip_filter:
        vclips = [o for o in obs if (o.get("label") or "").startswith("MTLSVideoP:")]
        chosen = next((c for c in vclips if clip_filter.lower() in (c.get("label") or "").lower()), None)
        if not chosen:
            raise UIError(f"Clip matching {clip_filter!r} not found after zoom-fit; available: {[c['label'] for c in vclips]}")
        matched_clip = chosen["label"]
        edge_x = (chosen["frame"]["x"] + 1.5) if edge == "start" else (chosen["frame"]["x"] + chosen["frame"]["w"] - 1.5)
        if offset_sec != 0.0 and total_sec and total_sec > 0:
            edge_x += (offset_sec / total_sec) * span_px
        edge_x = max(x_left, min(x_right, edge_x))
        click_frame_center(pid, ed_win, {"x": edge_x - 3.0, "y": ruler_y - 6.0, "w": 6.0, "h": 12.0}, delivery_mode="background")
        time.sleep(0.45)
        after = _read_timeline_progress(pid, ed_win, fps=fps)
        return {
            "ok": True,
            "mode": f"clip_{edge}",
            "clip": matched_clip,
            "offset_sec": offset_sec,
            "zoomed_fit": zoomed_fit,
            "before_tc": prog["current_tc"],
            "after_tc": after["current_tc"],
            "after_sec": after["current_sec"],
            "total_tc": after["total_tc"],
            "total_sec": after["total_sec"],
        }

    # Mode B: seek to an exact timestamp with closed-loop calibration using currentProgress|
    if target_sec is None:
        raise UIError("Specify --to <seconds|TC> or --clip <name> for seek.")
    if not total_sec or total_sec <= 0:
        raise UIError(f"Cannot calibrate seek: totalProgress unavailable ({prog['total_tc']!r})")

    clamped_sec = max(0.0, min(float(target_sec), float(total_sec)))
    est_x = x_left + (clamped_sec / total_sec) * span_px
    got_sec = prog["current_sec"]
    got_tc = prog["current_tc"]
    attempts = 0
    for attempt in range(3):
        attempts = attempt + 1
        click_x = max(x_left, min(x_right, est_x))
        click_frame_center(pid, ed_win, {"x": click_x - 3.0, "y": ruler_y - 6.0, "w": 6.0, "h": 12.0}, delivery_mode="background")
        time.sleep(0.45)
        after = _read_timeline_progress(pid, ed_win, fps=fps)
        got_sec = after["current_sec"]
        got_tc = after["current_tc"]
        if got_sec is None:
            break
        err = clamped_sec - got_sec
        if abs(err) <= 0.12:
            break
        # Closed-loop proportional correction using observed px/sec scale
        px_per_sec = span_px / total_sec
        est_x = click_x + err * px_per_sec

    return {
        "ok": True,
        "mode": "timestamp",
        "zoomed_fit": zoomed_fit,
        "requested_sec": round(clamped_sec, 3),
        "before_tc": prog["current_tc"],
        "after_tc": got_tc,
        "after_sec": got_sec,
        "error_sec": round(abs(clamped_sec - got_sec), 3) if got_sec is not None else None,
        "total_tc": prog["total_tc"],
        "total_sec": total_sec,
        "attempts": attempts,
    }


def cmd_zoom_fit(args: argparse.Namespace) -> int:
    pid, ed_win = _require_editor_window(args.draft, wait_sec=args.wait)
    ok_btn = _zoom_timeline_fit(pid, ed_win)
    if not ok_btn:
        raise UIError("quicklyAdjustZoomFit button not found on timeline toolbar.")
    prog = _read_timeline_progress(pid, ed_win)
    vclips = [o["label"] for o in prog["obs"] if (o.get("label") or "").startswith("MTLSVideoP:")]
    return _emit(
        {
            "ok": True,
            "pid": pid,
            "editor_window_id": ed_win["window_id"],
            "visible_video_clips": vclips,
            "current_tc": prog["current_tc"],
            "total_tc": prog["total_tc"],
        }
    )


def cmd_seek(args: argparse.Namespace) -> int:
    pid, ed_win = _require_editor_window(args.draft, wait_sec=args.wait)
    target_sec = _parse_timecode_sec(args.to, fps=args.fps) if args.to is not None else None
    res = _seek_timeline(
        pid,
        ed_win,
        target_sec=target_sec,
        clip_filter=args.clip,
        edge=args.edge,
        offset_sec=args.offset,
        fps=args.fps,
    )
    res["pid"] = pid
    res["editor_window_id"] = ed_win["window_id"]
    return _emit(res)


def _overlay_preview_labels(img_path: Path, labels: list[str], cols: int, tile_w: int, tile_h: int) -> bool:
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        return False
    try:
        im = Image.open(img_path).convert("RGBA")
        overlay = Image.new("RGBA", im.size, (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)
        font = ImageFont.load_default()
        for idx, text in enumerate(labels):
            r, c = divmod(idx, cols)
            x0, y0 = c * tile_w, r * tile_h
            bar_h = min(22, max(16, tile_h // 10))
            draw.rectangle([x0, y0, x0 + tile_w, y0 + bar_h], fill=(0, 0, 0, 180))
            draw.text((x0 + 5, y0 + 3), text[:44], fill=(255, 255, 255, 255), font=font)
        Image.alpha_composite(im, overlay).convert("RGB").save(img_path, format="PNG")
        return True
    except Exception:
        return False


def cmd_preview_frames(args: argparse.Namespace) -> int:
    """Seek key timestamps in JianYing Editor, capture preview canvas frames, and tile into a visual QC sheet."""
    pid, ed_win = _require_editor_window(args.draft, wait_sec=args.wait)
    wid = ed_win["window_id"]
    bounds = ed_win["bounds"]

    ffmpeg_bin = FFMPEG_BIN or shutil.which("ffmpeg")
    if not ffmpeg_bin:
        raise UIError("ffmpeg not found; required to crop and tile preview frames.")

    if args.times:
        timestamps = [_parse_timecode_sec(tok.strip(), fps=args.fps) for tok in args.times.split(",") if tok.strip()]
    else:
        total_sec = args.duration
        if not total_sec or total_sec <= 0:
            prog = _read_timeline_progress(pid, ed_win, fps=args.fps)
            total_sec = prog.get("total_sec")
        if not total_sec or total_sec <= 0:
            raise UIError("Cannot auto-compute sample timestamps: timeline total_sec unavailable (pass --times or --duration).")
        count = max(1, min(args.count, 24))
        pad = min(0.35, total_sec * 0.05)
        if count == 1:
            timestamps = [round(total_sec * 0.5, 3)]
        else:
            step = max(0.05, (total_sec - 2 * pad) / (count - 1))
            timestamps = [round(pad + i * step, 3) for i in range(count)]

    if not timestamps:
        raise UIError("No target timestamps specified for preview-frames.")

    out_path = Path(args.output).expanduser().resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    keep_dir = Path(args.keep_frames_dir).expanduser().resolve() if args.keep_frames_dir else None
    if keep_dir:
        keep_dir.mkdir(parents=True, exist_ok=True)

    cols = max(1, args.cols)
    tile_w = max(160, args.tile_width)
    tile_h = max(90, int(round(tile_w * 9 / 16)))

    captured: list[dict[str, Any]] = []
    labels: list[str] = []

    with tempfile.TemporaryDirectory(prefix="jy_prev_") as tmp_dir:
        tmp = Path(tmp_dir)
        for idx, ts in enumerate(timestamps):
            if ALLOW_FOREGROUND:
                _assert_focus_guard(stage=f"preview_frames@{ts:.2f}s")
            seek_res = _seek_timeline(pid, ed_win, target_sec=ts, fps=args.fps)
            time.sleep(max(0.15, float(args.settle)))

            raw_shot = tmp / f"raw_{idx:03d}.png"
            st = cua_call(
                "get_window_state",
                {
                    "pid": pid,
                    "window_id": wid,
                    "tree_format": "elements",
                    "max_elements": 80,
                    "include_screenshot": True,
                    "max_image_dimension": 0,
                    "screenshot_out_file": str(raw_shot),
                },
            )
            if not raw_shot.exists():
                raise UIError(f"Failed to capture preview screenshot at {ts:.2f}s.")

            sw = int(st.get("screenshot_width") or bounds["width"] or 1920)
            sh = int(st.get("screenshot_height") or bounds["height"] or 1080)
            # Default JianYing Editor top-center preview player bounding region (can opt out with --full-window)
            if args.full_window:
                vf = (
                    f"scale={tile_w}:{tile_h}:force_original_aspect_ratio=decrease,"
                    f"pad={tile_w}:{tile_h}:(ow-iw)/2:(oh-ih)/2:black"
                )
            else:
                cx = int(round(sw * args.crop_x))
                cy = int(round(sh * args.crop_y))
                cw = max(64, int(round(sw * args.crop_w)))
                ch = max(64, int(round(sh * args.crop_h)))
                vf = (
                    f"crop={cw}:{ch}:{cx}:{cy},"
                    f"scale={tile_w}:{tile_h}:force_original_aspect_ratio=decrease,"
                    f"pad={tile_w}:{tile_h}:(ow-iw)/2:(oh-ih)/2:black"
                )

            tile_png = tmp / f"tile_{idx:03d}.png"
            proc = subprocess.run(
                [ffmpeg_bin, "-y", "-v", "error", "-i", str(raw_shot), "-vf", vf, "-frames:v", "1", str(tile_png)],
                capture_output=True,
                text=True,
            )
            if proc.returncode != 0 or not tile_png.exists():
                raise UIError(f"ffmpeg crop/scale failed at {ts:.2f}s: {proc.stderr.strip()}")

            saved_frame = None
            if keep_dir:
                saved_frame = keep_dir / f"frame_{idx:03d}_{ts:.2f}s.png"
                shutil.copy2(tile_png, saved_frame)

            actual_tc = seek_res.get("after_tc") or f"{ts:.2f}s"
            labels.append(f"#{idx + 1} req={ts:.2f}s tc={actual_tc}")
            captured.append(
                {
                    "index": idx,
                    "requested_sec": round(ts, 3),
                    "actual_sec": seek_res.get("after_sec"),
                    "actual_tc": actual_tc,
                    "saved_frame": str(saved_frame) if saved_frame else None,
                }
            )

        rows = (len(captured) + cols - 1) // cols
        tile_proc = subprocess.run(
            [
                ffmpeg_bin,
                "-y",
                "-v",
                "error",
                "-framerate",
                "1",
                "-i",
                str(tmp / "tile_%03d.png"),
                "-vf",
                f"tile={cols}x{rows}:padding=2:color=black",
                "-frames:v",
                "1",
                str(out_path),
            ],
            capture_output=True,
            text=True,
        )
        if tile_proc.returncode != 0 or not out_path.exists():
            raise UIError(f"ffmpeg tile contact sheet failed: {tile_proc.stderr.strip()}")

        labeled = False if args.no_labels else _overlay_preview_labels(out_path, labels, cols, tile_w + 2, tile_h + 2)

    return _emit(
        {
            "ok": True,
            "pid": pid,
            "editor_window_id": wid,
            "output": str(out_path),
            "cols": cols,
            "rows": rows,
            "tile_size": [tile_w, tile_h],
            "labels_drawn": labeled,
            "frame_count": len(captured),
            "frames": captured,
        }
    )


def _select_video_clips(
    pid: int,
    ed_win: dict[str, Any],
    *,
    clip_filter: str | None = None,
    clips_csv: str | None = None,
    exclude_csv: str | None = None,
    clip_index: int = 0,
) -> list[dict[str, Any]]:
    """Select one or multiple timeline video clips (Cmd/Ctrl+click multi-select) with Focus-Guard protection."""
    wid = ed_win["window_id"]
    bounds = ed_win["bounds"]

    include_tokens = [s.strip().lower() for s in (clips_csv or "").split(",") if s.strip()]
    exclude_tokens = [s.strip().lower() for s in (exclude_csv or "").split(",") if s.strip()]
    select_all = any(t in ("all", "*") for t in include_tokens)

    def _find_clips() -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
        shot_path = os.path.join(tempfile.gettempdir(), f"jy_sel_{wid}.png")
        st = cua_call(
            "get_window_state",
            {
                "pid": pid,
                "window_id": wid,
                "tree_format": "elements",
                "max_elements": 600,
                "include_screenshot": True,
                "max_image_dimension": 0,
                "screenshot_out_file": shot_path,
            },
        )
        vclips = [o for o in (st.get("observations") or []) if (o.get("label") or "").startswith("MTLSVideoP:")]
        # Stable track-then-time sort: bottom/main track vs overlay tracks separated cleanly by y, then left-to-right x
        vclips.sort(key=lambda o: (round(o["frame"]["y"] / 12.0), o["frame"]["x"]))
        if not vclips:
            return [], [], st

        def _is_excluded(c: dict[str, Any]) -> bool:
            lbl = (c.get("label") or "").lower()
            return any(ex in lbl for ex in exclude_tokens)

        if include_tokens:
            if select_all:
                matched = [c for c in vclips if not _is_excluded(c)]
            else:
                matched = [
                    c for c in vclips
                    if any(tok in (c.get("label") or "").lower() for tok in include_tokens) and not _is_excluded(c)
                ]
        elif clip_filter:
            cand = next((c for c in vclips if clip_filter.lower() in (c.get("label") or "").lower() and not _is_excluded(c)), None)
            matched = [cand] if cand else []
        else:
            cand = vclips[clip_index] if 0 <= clip_index < len(vclips) else None
            matched = [cand] if cand else []
        return vclips, matched, st

    clips, matched, st_sel = _find_clips()
    if not matched:
        if _zoom_timeline_fit(pid, ed_win):
            clips, matched, st_sel = _find_clips()

    if not clips and IS_WIN:
        # Windows JianYing 11.9+ (Qt6Quick strips UIA children): fall back to WinRT OCR on timeline area
        st_ocr, ocr_items, _ = _win_ocr_window(pid, wid)
        sw = float(st_ocr.get("screenshot_width") or bounds["width"] or 1920)
        sh = float(st_ocr.get("screenshot_height") or bounds["height"] or 1080)
        if select_all and not exclude_tokens:
            ensure_jianying_frontmost(pid, stage="win_select_all_clips", settle=0.35)
            check_focus_guard(stage="win_select_all_click")
            cua_call("click", {"pid": pid, "window_id": wid, "x": int(sw * 0.35), "y": int(sh * 0.80), "delivery_mode": "foreground"})
            time.sleep(0.2)
            cua_call("hotkey", {"pid": pid, "window_id": wid, "keys": [PRIMARY_MOD, "a"], "delivery_mode": "foreground"})
            time.sleep(0.45)
            return [{"label": "WIN_OCR:ALL_CLIPS", "frame": {"x": bounds["x"], "y": bounds["y"], "w": 0, "h": 0}}]

        tl_items = [it for it in ocr_items if it["y"] >= sh * 0.56]
        tl_items.sort(key=lambda it: (round(it["y"] / 18.0), it["x"]))

        def _win_excl(txt: str) -> bool:
            low = txt.lower()
            return any(ex in low for ex in exclude_tokens)

        if include_tokens:
            ocr_matched = [
                it for it in tl_items
                if (select_all or any(tok in it["text"].lower() for tok in include_tokens)) and not _win_excl(it["text"])
            ]
        elif clip_filter:
            cand = next((it for it in tl_items if clip_filter.lower() in it["text"].lower() and not _win_excl(it["text"])), None)
            ocr_matched = [cand] if cand else []
        else:
            ocr_matched = [tl_items[clip_index]] if 0 <= clip_index < len(tl_items) else []

        if not ocr_matched:
            raise UIError(
                f"Windows OCR found no timeline clips matching (clip={clip_filter!r}, clips={clips_csv!r}, exclude={exclude_csv!r}); "
                f"visible timeline texts: {[it['text'] for it in tl_items[:25]]}"
            )
        if len(ocr_matched) > 1:
            ensure_jianying_frontmost(pid, stage="win_multi_select_start", settle=0.35)
        for idx, it in enumerate(ocr_matched):
            cx = int(it["x"] + it["w"] / 2)
            cy = int(it["y"] + it["h"] / 2)
            if len(ocr_matched) > 1:
                check_focus_guard(stage=f"win_multi_select_{idx + 1}_of_{len(ocr_matched)}")
                params: dict[str, Any] = {
                    "pid": pid,
                    "window_id": wid,
                    "x": cx,
                    "y": cy,
                    "delivery_mode": "foreground",
                    "post_action_wait": "none",
                }
                if idx > 0:
                    params["modifier"] = [PRIMARY_MOD]
                cua_call("click", params)
                time.sleep(0.18)
            else:
                cua_call("click", {"pid": pid, "window_id": wid, "x": cx, "y": cy, "delivery_mode": "background"})
                time.sleep(0.5)
        time.sleep(0.5)
        return [{"label": f"WIN_OCR:{it['text']}", "frame": {"x": it["x"], "y": it["y"], "w": it["w"], "h": it["h"]}} for it in ocr_matched]

    if not clips:
        raise UIError("No video clips (MTLSVideoP:*) found on timeline")
    if not matched:
        raise UIError(
            f"No video clips matched (clip={clip_filter!r}, clips={clips_csv!r}, exclude={exclude_csv!r}, index={clip_index}); "
            f"available: {[c['label'] for c in clips]}"
        )

    # Single-clip fast path (background first, then foreground under Focus-Guard)
    if len(matched) == 1:
        chosen = matched[0]
        for mode in ("background", "foreground"):
            if mode == "foreground":
                ensure_jianying_frontmost(pid, stage="select_video_clip", settle=0.35)
            click_frame_center(pid, ed_win, chosen["frame"], delivery_mode=mode)
            time.sleep(0.55)
            st_chk = cua_call("get_window_state", {"pid": pid, "window_id": wid, "tree_format": "elements", "max_elements": 600, "include_screenshot": False})
            if any(o.get("label") == "video_screen" for o in (st_chk.get("observations") or [])):
                return [chosen]
        raise UIError(f"Clicked {chosen['label']!r} but right inspector did not switch to video panel (possible blocking modal or occluded timeline)")

    # Multi-select path: activate JianYing at most once, then pick fastest strategy (select_all / invert_deselect / shift_range / cmd_click)
    ensure_jianying_frontmost(pid, stage="multi_select_start", settle=0.35)
    sx = (st_sel.get("screenshot_width") or bounds["width"]) / bounds["width"]
    sy = (st_sel.get("screenshot_height") or bounds["height"]) / bounds["height"]

    def _clip_px(c: dict[str, Any]) -> tuple[int, int]:
        f = c["frame"]
        return (
            int(round((f["x"] - bounds["x"] + f["w"] / 2.0) * sx)),
            int(round((f["y"] - bounds["y"] + f["h"] / 2.0) * sy)),
        )

    def _fg_click_clip(c: dict[str, Any], *, modifier: list[str] | None = None) -> None:
        cx, cy = _clip_px(c)
        params: dict[str, Any] = {
            "pid": pid,
            "window_id": wid,
            "x": cx,
            "y": cy,
            "delivery_mode": "foreground",
            "post_action_wait": "none",
        }
        if modifier:
            params["modifier"] = modifier
        cua_call("click", params)
        _record_script_cursor()
        time.sleep(0.16)

    matched_ids = {id(c) for c in matched}
    excluded_clips = [c for c in clips if id(c) not in matched_ids]
    matched_indices = [i for i, c in enumerate(clips) if id(c) in matched_ids]
    same_track_all = len({round(c["frame"]["y"] / 12.0) for c in clips}) == 1
    done_labels: list[str] = []

    if len(matched) == len(clips) and len(clips) >= 4:
        # Strategy 1: select_all via Cmd/Ctrl+A (1 click + 1 hotkey for 50+ clips)
        check_focus_guard(stage="multi_select_all", completed=[], remaining=[c["label"] for c in matched])
        _fg_click_clip(clips[0])
        cua_call("hotkey", {"pid": pid, "window_id": wid, "keys": [PRIMARY_MOD, "a"], "delivery_mode": "foreground"})
        time.sleep(0.35)
    elif same_track_all and len(clips) >= 6 and len(matched) > len(clips) * 0.55 and len(excluded_clips) + 2 < len(matched):
        # Strategy 2: invert_deselect (Cmd/Ctrl+A then Cmd/Ctrl+click only the few excluded clips)
        check_focus_guard(stage="multi_select_invert_all", completed=[], remaining=[c["label"] for c in excluded_clips])
        _fg_click_clip(clips[0])
        cua_call("hotkey", {"pid": pid, "window_id": wid, "keys": [PRIMARY_MOD, "a"], "delivery_mode": "foreground"})
        time.sleep(0.3)
        for ex_i, ex_c in enumerate(excluded_clips):
            check_focus_guard(
                stage=f"multi_select_deselect_{ex_i + 1}_of_{len(excluded_clips)}",
                completed=done_labels,
                remaining=[c["label"] for c in excluded_clips[ex_i:]],
            )
            _fg_click_clip(ex_c, modifier=[PRIMARY_MOD])
            done_labels.append(f"deselected:{ex_c['label']}")
    else:
        # Strategy 3: decompose sorted target indices into contiguous same-track runs; Shift+click runs >= 4 clips
        runs: list[list[dict[str, Any]]] = []
        for idx_i in matched_indices:
            c = clips[idx_i]
            if runs:
                prev_idx = clips.index(runs[-1][-1])
                same_row = round(c["frame"]["y"] / 12.0) == round(runs[-1][-1]["frame"]["y"] / 12.0)
                if idx_i == prev_idx + 1 and same_row:
                    runs[-1].append(c)
                    continue
            runs.append([c])

        first_click_done = False
        all_labels = [c["label"] for c in matched]
        for run in runs:
            if len(run) >= 4:
                rem = [lbl for lbl in all_labels if lbl not in done_labels]
                check_focus_guard(stage=f"multi_select_shift_run_start({len(run)})", completed=done_labels, remaining=rem)
                _fg_click_clip(run[0], modifier=[PRIMARY_MOD] if first_click_done else None)
                first_click_done = True
                done_labels.append(run[0]["label"])
                check_focus_guard(stage=f"multi_select_shift_run_end({len(run)})", completed=done_labels, remaining=rem)
                _fg_click_clip(run[-1], modifier=["shift"])
                done_labels.extend(c["label"] for c in run[1:])
            else:
                for c in run:
                    rem = [lbl for lbl in all_labels if lbl not in done_labels]
                    check_focus_guard(stage=f"multi_select_clip_{len(done_labels) + 1}_of_{len(matched)}", completed=done_labels, remaining=rem)
                    _fg_click_clip(c, modifier=[PRIMARY_MOD] if first_click_done else None)
                    first_click_done = True
                    done_labels.append(c["label"])

    time.sleep(0.55)
    return matched


def _select_video_clip(
    pid: int,
    ed_win: dict[str, Any],
    clip_filter: str | None,
    clip_index: int,
) -> dict[str, Any]:
    return _select_video_clips(pid, ed_win, clip_filter=clip_filter, clip_index=clip_index)[0]


WIN_PANEL_LABELS: dict[str, tuple[str, ...]] = {
    "video_screen": ("画面",),
    "video_audio": ("音频",),
    "video_speed": ("变速",),
    "video_animation": ("动画",),
    "video_adjust": ("调整", "调节"),
}

WIN_SUBTAB_LABELS: dict[str, tuple[str, ...]] = {
    "base": ("基础",),
    "keying": ("抠像",),
    "mask": ("蒙版",),
    "beauty": ("美颜美体", "美颜"),
    "vc": ("换音色",),
    "effects": ("声音效果",),
}

WIN_GROUP_LABELS: dict[str, tuple[str, ...]] = {
    "automationantishakinggroup": ("视频防抖", "画面防抖", "防抖"),
    "automationdenoiseswitch": ("音频降噪", "降噪"),
    "automationloudnessswitch": ("响度统一",),
    "automationvocalbeautifygroup": ("人声美化",),
    "automationsoundseparationview": ("声音分离",),
    "automationintelligentqualitygroup": ("一键画质提升", "智能画质"),
    "automationqualityenhancegroup": ("画质增强",),
    "automationsuperresolutiongroup": ("超清画质",),
    "automationvideonoisereductiongroup": ("画面降噪",),
    "automationvideosmartcomplementframegroup": ("智能补帧",),
    "automationdeflickgroup": ("消除频闪",),
    "automationsmartmotion": ("运动模糊", "智能运动"),
    "automationoutlinegroup": ("描边",),
    "automationshadowgroup": ("阴影",),
}


def _toggle_right_panel_group_win_ocr(
    pid: int,
    ed_win: dict[str, Any],
    selected: list[dict[str, Any]],
    *,
    panel_used: str,
    sub_tab: str,
    group_name: str,
    option_label: str | None,
    desired_state: str,
) -> dict[str, Any]:
    """Windows 11.9+ Qt6Quick WinRT OCR fallback for right-inspector idempotent toggles (with Focus-Guard)."""
    wid = ed_win["window_id"]
    bounds = ed_win["bounds"]
    st0, items0, _ = _win_ocr_window(pid, wid)
    sw = float(st0.get("screenshot_width") or bounds["width"] or 1920)
    sh = float(st0.get("screenshot_height") or bounds["height"] or 1080)

    # Switch sub-tab if requested
    sub_cands = WIN_SUBTAB_LABELS.get(sub_tab.lower(), (sub_tab,))
    sub_hit = next(
        (it for it in items0 if it["x"] >= sw * 0.70 and sh * 0.06 <= it["y"] <= sh * 0.18 and any(c in it["text"] for c in sub_cands)),
        None,
    )
    if sub_hit:
        mode = "foreground" if _FG_ACTIVATED_ONCE else "background"
        if mode == "foreground":
            check_focus_guard(stage=f"win_subtab_{sub_tab}")
        cua_call("click", {"pid": pid, "window_id": wid, "x": int(sub_hit["x"] + sub_hit["w"] / 2), "y": int(sub_hit["y"] + sub_hit["h"] / 2), "delivery_mode": mode})
        time.sleep(0.45)

    # Scroll to top of right inspector, then search down for Chinese group label
    scroll_x = int(sw * 0.88)
    scroll_y = int(sh * 0.32)
    cua_call("scroll", {"pid": pid, "window_id": wid, "x": scroll_x, "y": scroll_y, "direction": "up", "amount": 35, "delivery_mode": "background"}, allow_fail=True)
    time.sleep(0.35)

    keywords = WIN_GROUP_LABELS.get(group_name.lower(), (group_name,))
    hit = None
    shot_hit = ""
    seen: list[str] = []
    for _ in range(9):
        if _FG_ACTIVATED_ONCE:
            check_focus_guard(stage=f"win_scroll_{group_name}")
        _, items, shot_path = _win_ocr_window(pid, wid)
        right_items = [it for it in items if it["x"] >= sw * 0.72 and sh * 0.13 <= it["y"] <= sh * 0.56]
        for it in right_items:
            if it["text"] not in seen:
                seen.append(it["text"])
        cand = next((it for it in right_items if any(k.lower() in it["text"].lower() for k in keywords)), None)
        if cand:
            hit = cand
            shot_hit = shot_path
            break
        cua_call("scroll", {"pid": pid, "window_id": wid, "x": scroll_x, "y": scroll_y, "direction": "down", "amount": 8, "delivery_mode": "background"}, allow_fail=True)
        time.sleep(0.35)

    if not hit:
        raise UIError(f"Windows OCR did not find {group_name!r} ({keywords}) in {panel_used}/{sub_tab}; seen: {seen[:25]}")

    # Check cyan checkbox pixel region immediately to the LEFT of the Chinese label text (returns exact centroid when ON)
    cb_box = (
        max(0, int(hit["x"] - 42)),
        max(0, int(hit["y"] - 6)),
        max(0, int(hit["x"] - 2)),
        int(hit["y"] + hit["h"] + 8),
    )
    was_checked, cyan_centroid, _ = _inspect_checkbox_in_png(shot_hit, bounds, 1.0, 1.0, {}, pixel_box=cb_box)
    should_click = True
    action_taken = "toggled"
    if desired_state == "on" and was_checked is True:
        should_click = False
        action_taken = "already_on"
    elif desired_state == "off" and was_checked is False:
        should_click = False
        action_taken = "already_off"

    verified_checked = was_checked
    if should_click:
        click_mode = "foreground" if (len(selected) > 1 or _FG_ACTIVATED_ONCE) else "background"
        if click_mode == "foreground":
            check_focus_guard(stage=f"win_toggle_{group_name}")
        if was_checked is True and cyan_centroid is not None:
            cb_x = int(round(cyan_centroid[0]))
            cb_y = int(round(cyan_centroid[1]))
        else:
            cb_x = max(0, int(hit["x"] - 18))
            cb_y = int(hit["y"] + hit["h"] / 2)
        cua_call("click", {"pid": pid, "window_id": wid, "x": cb_x, "y": cb_y, "delivery_mode": click_mode})
        if click_mode == "foreground":
            _record_script_cursor()
        time.sleep(0.75)
        _, _, post_shot = _win_ocr_window(pid, wid)
        verified_checked, _, _ = _inspect_checkbox_in_png(post_shot, bounds, 1.0, 1.0, {}, pixel_box=cb_box)
        action_taken = "turned_on" if desired_state == "on" else ("turned_off" if desired_state == "off" else "toggled")

    selected_option = None
    if option_label and desired_state != "off":
        # Open dropdown right below the toggled row via OCR
        _, items_after, _ = _win_ocr_window(pid, wid)
        below = [it for it in items_after if it["x"] >= sw * 0.78 and hit["y"] + 8 < it["y"] <= hit["y"] + 75]
        below.sort(key=lambda it: it["y"])
        if below:
            dd = below[0]
            ensure_jianying_frontmost(pid, stage="win_dropdown_open", settle=0.25)
            check_focus_guard(stage="win_dropdown_click")
            cua_call("click", {"pid": pid, "window_id": wid, "x": int(dd["x"] + dd["w"] / 2), "y": int(dd["y"] + dd["h"] / 2), "delivery_mode": "foreground"})
            time.sleep(0.45)
            _, items_pop, _ = _win_ocr_window(pid, wid)
            opt_hit = next((it for it in items_pop if option_label.lower() in it["text"].lower() and it["x"] >= sw * 0.72), None)
            if opt_hit:
                check_focus_guard(stage="win_dropdown_pick")
                cua_call("click", {"pid": pid, "window_id": wid, "x": int(opt_hit["x"] + opt_hit["w"] / 2), "y": int(opt_hit["y"] + opt_hit["h"] / 2), "delivery_mode": "foreground"})
                selected_option = opt_hit["text"]
                time.sleep(0.35)

    return {
        "ok": True,
        "pid": pid,
        "editor_window_id": wid,
        "engine": "winrt_ocr",
        "clip": selected[0]["label"],
        "clips": [c["label"] for c in selected],
        "clip_count": len(selected),
        "panel": panel_used,
        "tab": sub_tab,
        "toggled": hit["text"],
        "was_checked": was_checked,
        "verified_checked": verified_checked,
        "desired_state": desired_state,
        "action": action_taken,
        "option": selected_option,
    }


VIP_FEATURE_GROUPS: dict[str, str] = {
    "automationloudnessswitch": "响度统一 💎",
    "automationdenoiseswitch": "音频降噪 💎",
    "automationvocalbeautifygroup": "人声美化 💎",
    "automationsoundseparationview": "声音分离 💎",
    "automationintelligentqualitygroup": "一键画质提升 💎",
    "automationqualityenhancegroup": "画质增强 💎",
    "automationsuperresolutiongroup": "超清画质 💎",
    "automationvideonoisereductiongroup": "画面降噪 💎",
    "automationvideosmartcomplementframegroup": "智能补帧 💎",
    "automationsmartrelightsettings": "重新打光 💎",
    "automationeyecorrectsettingsgroup": "眼神矫正 💎",
    "automationmouthshapedrivergroup": "口型驱动 💎",
    "响度统一": "响度统一 💎",
    "音频降噪": "音频降噪 💎",
    "人声美化": "人声美化 💎",
    "声音分离": "声音分离 💎",
    "超清画质": "超清画质 💎",
    "一键画质提升": "一键画质提升 💎",
    "画质增强": "画质增强 💎",
    "画面降噪": "画面降噪 💎",
    "智能补帧": "智能补帧 💎",
}


def _mac_ocr_titlebar(png_path: str) -> list[str]:
    """Zero-dependency macOS Vision OCR on the top titlebar strip (~6% height) for unlabeled Qt VIP banners."""
    if not IS_MAC or not Path(png_path).exists():
        return []
    swift_bin = shutil.which("swift")
    if not swift_bin:
        return []
    swift_code = r'''
import Foundation
import Vision
import AppKit

let path = CommandLine.arguments[1]
guard let img = NSImage(contentsOfFile: path),
      let cgFull = img.cgImage(forProposedRect: nil, context: nil, hints: nil) else { exit(0) }
let w = cgFull.width
let h = cgFull.height
let cropRect = CGRect(x: Int(Double(w) * 0.50), y: 0, width: Int(Double(w) * 0.49), height: max(60, Int(Double(h) * 0.08)))
guard let cg = cgFull.cropping(to: cropRect) else { exit(0) }
let req = VNRecognizeTextRequest()
req.recognitionLanguages = ["zh-Hans", "en-US"]
req.recognitionLevel = .accurate
let handler = VNImageRequestHandler(cgImage: cg, options: [:])
try? handler.perform([req])
for obs in (req.results ?? []) {
    if let top = obs.topCandidates(1).first { print(top.string) }
}
'''
    sf = os.path.join(tempfile.gettempdir(), "jy_mac_titlebar_ocr.swift")
    try:
        if not os.path.exists(sf):
            Path(sf).write_text(swift_code, encoding="utf-8")
        proc = subprocess.run([swift_bin, sf, png_path], capture_output=True, text=True, timeout=20)
        if proc.returncode == 0:
            return [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    except Exception:
        pass
    return []


def _detect_vip_status(pid: int, ed_win: dict[str, Any] | None, exp_win: dict[str, Any] | None = None) -> dict[str, Any]:
    """Read-only programmatic VIP status detection (zero clicks, zero focus steal) on macOS & Windows."""
    free_cues = ("现在开通", "开通会员", "享新人福利", "低至", "首月", "立即开通", "续费会员", "点击登录账户")
    vip_cues = ("黑钻vip", "svip", "尊享会员", "vip会员", "专业版会员")

    evidence: list[str] = []
    export_vip_items: list[str] = []
    free_hits = 0
    vip_hits = 0

    def _scan_text(txt: str) -> None:
        nonlocal free_hits, vip_hits
        s = txt.strip()
        if not s:
            return
        low = s.lower()
        if "会员权益" in s:
            export_vip_items.append(s)
        if any(k in s for k in free_cues):
            free_hits += 1
            if s not in evidence:
                evidence.append(s)
        elif any(k in low for k in vip_cues) and not any(k in s for k in ("开通", "低至", "首月", "续费")):
            vip_hits += 1
            if s not in evidence:
                evidence.append(s)

    if ed_win:
        wid = ed_win["window_id"]
        bounds = ed_win["bounds"]
        st = cua_call("get_window_state", {"pid": pid, "window_id": wid, "tree_format": "elements", "max_elements": 260, "include_screenshot": False}, allow_fail=True)
        obs = (st.get("observations") or []) + (st.get("elements") or [])
        if obs:
            top_limit = bounds["y"] + 90.0
            for item in obs:
                fr = item.get("frame") or {}
                if fr.get("y", 0) <= top_limit:
                    for fld in ("label", "title", "value", "text"):
                        v = item.get(fld)
                        if isinstance(v, str):
                            _scan_text(v)
        if IS_WIN and free_hits == 0 and vip_hits == 0:
            st_ocr, ocr_items, _ = _win_ocr_window(pid, wid)
            sh = float(st_ocr.get("screenshot_height") or bounds.get("height") or 1080)
            for it in ocr_items:
                if it["y"] <= sh * 0.12:
                    _scan_text(it["text"])

        # macOS fallback: unlabeled Qt titlebar VIP banner ("现在开通，低至...") via native Vision OCR on top 6.5% strip
        if IS_MAC and free_hits == 0 and vip_hits == 0:
            vip_shot = os.path.join(tempfile.gettempdir(), f"jy_vip_{wid}.png")
            cua_call(
                "get_window_state",
                {
                    "pid": pid,
                    "window_id": wid,
                    "include_accessibility_tree": False,
                    "include_screenshot": True,
                    "max_image_dimension": 0,
                    "screenshot_out_file": vip_shot,
                },
                allow_fail=True,
            )
            for txt in _mac_ocr_titlebar(vip_shot):
                _scan_text(txt)

    if exp_win:
        est = cua_call("get_window_state", {"pid": pid, "window_id": exp_win["window_id"], "tree_format": "elements", "max_elements": 260, "include_screenshot": False}, allow_fail=True)
        eobs = (est.get("observations") or []) + (est.get("elements") or [])
        for item in eobs:
            for fld in ("label", "title", "value", "text"):
                v = item.get(fld)
                if isinstance(v, str):
                    _scan_text(v)

    if free_hits > 0:
        status, conf, safe = "free", "high", False
    elif vip_hits > 0:
        status, conf, safe = "vip", "medium", True
    else:
        status, conf, safe = "unknown", "low", False

    return {
        "ok": True,
        "pid": pid,
        "vip_status": status,
        "confidence": conf,
        "safe_for_vip_features": safe,
        "evidence": evidence[:10],
        "export_vip_notices": export_vip_items[:5],
    }


def cmd_check_vip(args: argparse.Namespace) -> int:
    ensure_cua_daemon()
    pid = get_main_pid()
    if not pid:
        return _emit({"ok": False, "error": "JianyingPro is not running."}, code=1)
    cur = classify_windows(pid)
    target_win = cur["editor_window"] or cur["home_window"]
    res = _detect_vip_status(pid, target_win, cur["export_window"])
    res["stage"] = cur["stage"]
    return _emit(res)


def _toggle_right_panel_group(
    *,
    draft_name: str | None,
    clip_filter: str | None,
    clip_index: int,
    sub_tab: str,
    group_name: str,
    selector_name: str | None,
    option_label: str | None,
    wait_sec: float,
    panel_key: str = "screen",
    clips_csv: str | None = None,
    exclude_csv: str | None = None,
    desired_state: str = "on",
    allow_vip: bool = False,
) -> dict[str, Any]:
    pid, ed_win = _require_editor_window(draft_name, wait_sec=wait_sec)
    wid = ed_win["window_id"]

    # VIP pre-flight guard: block enabling known 💎 paid features on non-VIP accounts unless --allow-vip is explicitly passed
    g_low = group_name.strip().lower()
    vip_label = next((v for k, v in VIP_FEATURE_GROUPS.items() if k in g_low or g_low in k), None)
    if vip_label and desired_state == "on" and not allow_vip:
        vip_info = _detect_vip_status(pid, ed_win)
        if vip_info.get("vip_status") == "free":
            return {
                "ok": False,
                "blocked_by_vip_guard": True,
                "feature": vip_label,
                "group": group_name,
                "vip_status": vip_info["vip_status"],
                "evidence": vip_info["evidence"],
                "error": f"Blocked enabling VIP feature {vip_label} on a non-VIP account ({vip_info['evidence']}). Pass --allow-vip to override.",
            }
    selected = _select_video_clips(
        pid,
        ed_win,
        clip_filter=clip_filter,
        clips_csv=clips_csv,
        exclude_csv=exclude_csv,
        clip_index=clip_index,
    )
    panel_used = _select_right_main_panel(pid, ed_win, panel_key)

    # 2. Switch to requested right-panel sub-tab (e.g. base / keying / mask / beauty / vc / effects)
    panel_shot = os.path.join(tempfile.gettempdir(), f"jy_panel_{wid}.png")
    st = cua_call(
        "get_window_state",
        {
            "pid": pid,
            "window_id": wid,
            "tree_format": "elements",
            "max_elements": 450,
            "include_screenshot": True,
            "max_image_dimension": 0,
            "screenshot_out_file": panel_shot,
        },
    )
    if IS_WIN and not (st.get("observations") or []):
        return _toggle_right_panel_group_win_ocr(
            pid,
            ed_win,
            selected,
            panel_used=panel_used,
            sub_tab=sub_tab,
            group_name=group_name,
            option_label=option_label,
            desired_state=desired_state,
        )
    tab_label = sub_tab if sub_tab.startswith("automation_VESettingPanelSubTabControl:") else f"automation_VESettingPanelSubTabControl:{sub_tab}"
    tab_obs = next((o for o in (st.get("observations") or []) if o.get("label") == tab_label), None)
    if tab_obs:
        click_frame_center(pid, ed_win, tab_obs["frame"], delivery_mode="background")
        time.sleep(0.45)

    # 3. Scroll right inspector until group_name (exact or substring) is inside visible viewport y in [140, 470]
    bounds = ed_win["bounds"]
    sx = (st.get("screenshot_width") or bounds["width"]) / bounds["width"]
    sy = (st.get("screenshot_height") or bounds["height"]) / bounds["height"]
    scroll_x = int(round((bounds["width"] - 170) * sx))
    scroll_y = int(round(300 * sy))

    cua_call("scroll", {"pid": pid, "window_id": wid, "x": scroll_x, "y": scroll_y, "direction": "up", "amount": 35, "delivery_mode": "background"}, allow_fail=True)
    time.sleep(0.35)

    g_low = group_name.lower()
    group_obs = None
    seen_groups: list[str] = []
    for _ in range(10):
        if _FG_ACTIVATED_ONCE:
            check_focus_guard(stage=f"scroll_to_{group_name}")
        st_cur = cua_call("get_window_state", {"pid": pid, "window_id": wid, "tree_format": "elements", "max_elements": 450, "include_screenshot": False})
        obs_cur = st_cur.get("observations") or []
        for o in obs_cur:
            lbl = o.get("label") or ""
            f = o.get("frame") or {}
            if f.get("x", 0) > bounds["x"] + bounds["width"] - 360 and lbl.startswith("automation") and lbl not in seen_groups:
                seen_groups.append(lbl)
        cand = next((o for o in obs_cur if (o.get("label") or "").lower() == g_low), None)
        if not cand:
            cand = next((o for o in obs_cur if g_low in (o.get("label") or "").lower() and (o.get("frame") or {}).get("x", 0) > bounds["x"] + bounds["width"] - 360), None)
        if cand:
            gy = cand["frame"]["y"] - bounds["y"]
            if 140 <= gy <= 470:
                group_obs = cand
                break
            direction = "down" if gy > 470 else "up"
            cua_call("scroll", {"pid": pid, "window_id": wid, "x": scroll_x, "y": scroll_y, "direction": direction, "amount": 6, "delivery_mode": "background"}, allow_fail=True)
        else:
            cua_call("scroll", {"pid": pid, "window_id": wid, "x": scroll_x, "y": scroll_y, "direction": "down", "amount": 8, "delivery_mode": "background"}, allow_fail=True)
        time.sleep(0.35)

    if not group_obs:
        raise UIError(f"Group {group_name!r} not found in right inspector ({panel_used}/{sub_tab}); seen: {seen_groups[:25]}")

    # 4. Idempotent state check before clicking (prevents accidentally toggling OFF an already-enabled switch)
    chk_shot = os.path.join(tempfile.gettempdir(), f"jy_chk_{wid}.png")
    st_chk = cua_call(
        "get_window_state",
        {
            "pid": pid,
            "window_id": wid,
            "include_accessibility_tree": False,
            "include_screenshot": True,
            "max_image_dimension": 0,
            "screenshot_out_file": chk_shot,
        },
    )
    sx_c = (st_chk.get("screenshot_width") or bounds["width"]) / bounds["width"]
    sy_c = (st_chk.get("screenshot_height") or bounds["height"]) / bounds["height"]
    was_checked, cyan_centroid, cyan_count = _inspect_checkbox_in_png(chk_shot, bounds, sx_c, sy_c, group_obs["frame"])

    action_taken = "toggled"
    should_click = True
    if desired_state == "on" and was_checked is True:
        should_click = False
        action_taken = "already_on"
    elif desired_state == "off" and was_checked is False:
        should_click = False
        action_taken = "already_off"

    verified_checked = was_checked
    click_x_off = 28.0
    click_y_off = 0.0
    if should_click:
        click_mode = "foreground" if (len(selected) > 1 or _FG_ACTIVATED_ONCE) else "background"
        if was_checked is True and cyan_centroid is not None:
            # Click the exact measured cyan checkbox centroid when turning OFF
            click_x_off = round((cyan_centroid[0] / sx_c) + bounds["x"] - group_obs["frame"]["x"], 2)
            click_y_off = round((cyan_centroid[1] / sy_c) + bounds["y"] - (group_obs["frame"]["y"] + group_obs["frame"]["h"] / 2.0), 2)
        else:
            # Verified center of JianYing 11.9+ right-inspector checkbox (+25..+36pt from AX frame left edge)
            click_x_off = 28.0
            click_y_off = 0.0
        click_frame_center(pid, ed_win, group_obs["frame"], x_offset_pt=click_x_off, y_offset_pt=click_y_off, delivery_mode=click_mode)
        time.sleep(0.65)
        # Post-click readback verification
        post_shot = os.path.join(tempfile.gettempdir(), f"jy_chk_post_{wid}.png")
        st_post = cua_call(
            "get_window_state",
            {
                "pid": pid,
                "window_id": wid,
                "include_accessibility_tree": False,
                "include_screenshot": True,
                "max_image_dimension": 0,
                "screenshot_out_file": post_shot,
            },
            allow_fail=True,
        )
        if os.path.exists(post_shot):
            sx_p = (st_post.get("screenshot_width") or bounds["width"]) / bounds["width"]
            sy_p = (st_post.get("screenshot_height") or bounds["height"]) / bounds["height"]
            verified_checked, _, _ = _inspect_checkbox_in_png(post_shot, bounds, sx_p, sy_p, group_obs["frame"])
        action_taken = "turned_on" if desired_state == "on" else ("turned_off" if desired_state == "off" else "toggled")

    selected_option = None
    if option_label and desired_state != "off":
        st_after = cua_call("get_window_state", {"pid": pid, "window_id": wid, "tree_format": "elements", "max_elements": 450, "include_screenshot": False})
        obs_after = st_after.get("observations") or []
        sel = None
        if selector_name:
            sel = next((o for o in obs_after if selector_name.lower() in (o.get("label") or "").lower()), None)
        if not sel:
            gy_abs = group_obs["frame"]["y"]
            cands = [
                o for o in obs_after
                if any(k in (o.get("label") or "").lower() for k in ("selector", "seletor", "combobox"))
                and gy_abs < (o.get("frame") or {}).get("y", 0) <= gy_abs + 90
            ]
            cands.sort(key=lambda o: o["frame"]["y"])
            sel = cands[0] if cands else None
        if not sel:
            raise UIError(f"Could not find selector below {group_obs['label']!r} to pick {option_label!r}")
        selected_option = _select_combobox_popup_option(pid, ed_win, sel["frame"], option_label)

    return {
        "ok": True,
        "pid": pid,
        "editor_window_id": wid,
        "clip": selected[0]["label"],
        "clips": [c["label"] for c in selected],
        "clip_count": len(selected),
        "panel": panel_used,
        "tab": sub_tab,
        "toggled": group_obs["label"],
        "was_checked": was_checked,
        "verified_checked": verified_checked,
        "click_offset_pt": [click_x_off, click_y_off] if should_click else None,
        "desired_state": desired_state,
        "action": action_taken,
        "option": selected_option,
    }


def cmd_stabilize(args: argparse.Namespace) -> int:
    res = _toggle_right_panel_group(
        draft_name=args.draft,
        clip_filter=args.clip,
        clip_index=args.index,
        sub_tab="base",
        group_name="automationantiShakingGroup",
        selector_name="automationantiShakingTypeSelector",
        option_label=args.level,
        wait_sec=args.wait,
        panel_key="screen",
        clips_csv=getattr(args, "clips", None),
        exclude_csv=getattr(args, "exclude", None),
        desired_state=getattr(args, "state", "on"),
    )
    res["level"] = res.pop("option")
    return _emit(res)


PANEL_ALIASES = {
    "screen": "video_screen",
    "画面": "video_screen",
    "video_screen": "video_screen",
    "audio": "video_audio",
    "音频": "video_audio",
    "video_audio": "video_audio",
    "speed": "video_speed",
    "变速": "video_speed",
    "video_speed": "video_speed",
    "animation": "video_animation",
    "动画": "video_animation",
    "video_animation": "video_animation",
    "adjust": "video_adjust",
    "调节": "video_adjust",
    "调整": "video_adjust",
    "video_adjust": "video_adjust",
}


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


def _select_right_main_panel(pid: int, ed_win: dict[str, Any], panel_key: str) -> str:
    wid = ed_win["window_id"]
    bounds = ed_win["bounds"]
    target_lbl = PANEL_ALIASES.get(panel_key.strip().lower(), panel_key.strip())
    for _ in range(3):
        st = cua_call(
            "get_window_state",
            {
                "pid": pid,
                "window_id": wid,
                "tree_format": "elements",
                "max_elements": 600,
                "include_screenshot": True,
                "max_image_dimension": 0,
                "screenshot_out_file": os.path.join(tempfile.gettempdir(), f"jy_rtab_{wid}.png"),
            },
        )
        obs = st.get("observations") or []
        if IS_WIN and not obs:
            # Windows 11.9+ Qt6Quick OCR fallback for switching right main panels (画面/音频/变速/动画/调整)
            st_ocr, ocr_items, _ = _win_ocr_window(pid, wid)
            sw = float(st_ocr.get("screenshot_width") or bounds["width"] or 1920)
            sh = float(st_ocr.get("screenshot_height") or bounds["height"] or 1080)
            cands = WIN_PANEL_LABELS.get(target_lbl, (panel_key.strip(),))
            hit = next(
                (it for it in ocr_items if it["x"] >= sw * 0.68 and it["y"] <= sh * 0.14 and any(c in it["text"] for c in cands)),
                None,
            )
            if not hit:
                raise UIError(f"Windows OCR did not find right main panel {target_lbl!r} ({cands}); top-right texts: {[it['text'] for it in ocr_items if it['x'] >= sw * 0.68 and it['y'] <= sh * 0.16]}")
            mode = "foreground" if _FG_ACTIVATED_ONCE else "background"
            if mode == "foreground":
                check_focus_guard(stage=f"win_panel_{target_lbl}")
            cua_call("click", {"pid": pid, "window_id": wid, "x": int(hit["x"] + hit["w"] / 2), "y": int(hit["y"] + hit["h"] / 2), "delivery_mode": mode})
            time.sleep(0.55)
            return target_lbl
        tab = next((o for o in obs if o.get("label") == target_lbl), None)
        if not tab:
            avail = [o["label"] for o in obs if (o.get("label") or "").startswith("video_")]
            raise UIError(f"Right main panel {target_lbl!r} not found; available: {avail}")
        rel_x = tab["frame"]["x"] - bounds["x"]
        min_right_x = bounds["width"] - 350
        if min_right_x <= rel_x <= bounds["width"] - 30:
            click_frame_center(pid, ed_win, tab["frame"], delivery_mode="background")
            time.sleep(0.55)
            return target_lbl
        # Panel tab scrolled outside visible strip; scroll tab strip horizontally
        sx = (st.get("screenshot_width") or bounds["width"]) / bounds["width"]
        sy = (st.get("screenshot_height") or bounds["height"]) / bounds["height"]
        direction = "right" if rel_x < min_right_x else "left"
        cua_call(
            "scroll",
            {
                "pid": pid,
                "window_id": wid,
                "x": int(round((bounds["width"] - 180) * sx)),
                "y": int(round(56 * sy)),
                "direction": direction,
                "amount": 12,
                "delivery_mode": "background",
            },
            allow_fail=True,
        )
        time.sleep(0.35)
    # Fallback: click it directly anyway
    click_frame_center(pid, ed_win, tab["frame"], delivery_mode="background")
    time.sleep(0.55)
    return target_lbl


def _is_numeric_like(text: str) -> bool:
    s = text.strip().replace("%", "").replace("°", "").replace("x", "").replace("X", "").replace("dB", "").replace("s", "").strip()
    if not s:
        return False
    try:
        float(s)
        return True
    except ValueError:
        return False


def cmd_hide(args: argparse.Namespace) -> int:
    """Create/reuse a virtual display (agent_display) and drag JianyingPro Editor completely onto it (macOS only)."""
    global SESSION, KEEP_SESSION
    if not IS_MAC:
        raise UIError("`hide` (virtual display drag) is macOS-only.")
    if not ALLOW_FOREGROUND:
        raise UIError("`hide` requires dragging the editor titlebar across displays; pass --allow-foreground explicitly.")
    SESSION = args.session or PERSISTENT_SESSION_NAME
    KEEP_SESSION = True
    ensure_cua_daemon()
    orig_front = _frontmost_app()

    pid, ed_win = _require_editor_window(args.draft, wait_sec=args.wait)
    wid = ed_win["window_id"]
    _close_known_popups(pid)

    disp_list = cua_call("agent_display", {"action": "list"}, allow_fail=True).get("displays") or []
    disp = next((d for d in disp_list if d.get("name") == "JianyingWork"), None)
    if not disp:
        disp = cua_call("agent_display", {"action": "create", "width": args.width, "height": args.height, "name": "JianyingWork"})

    scr = cua_call("get_screen_size", {})
    scale = float(scr.get("scale_factor") or 2.0)
    orig_cursor = cua_call("get_cursor_position", {}, allow_fail=True)
    orig_cx = orig_cursor.get("x")
    orig_cy = orig_cursor.get("y")

    wins = list_jianying_windows(pid)
    ed = next((w for w in wins if w["window_id"] == wid), ed_win)
    moved_steps = 0
    try:
        # Multi-stage drag (up to 7 hops) to overcome macOS display edge resistance until x >= disp["x"]
        grab_candidates = [0.36, 0.50, 0.25]
        cand_idx = 0
        for _ in range(7):
            b = ed["bounds"]
            if b["x"] >= disp["x"] - 2:
                break
            if moved_steps == 0:
                activate_app(pid, settle=0.35)
                wins = list_jianying_windows(pid)
                ed = next((w for w in wins if w["window_id"] == wid), ed)
                b = ed["bounds"]
                if b["x"] >= disp["x"] - 2:
                    break
            cua_call("get_desktop_state", {"max_image_dimension": 0, "screenshot_out_file": os.path.join(tempfile.gettempdir(), "jy_hide_drag.png")})
            # Grab blank titlebar area strictly inside main display ([280, disp.x - 60])
            ratio = grab_candidates[min(cand_idx, len(grab_candidates) - 1)]
            vis_left = max(b["x"] + 260.0, 280.0)
            vis_right = min(b["x"] + b["width"] - 260.0, disp["x"] - 60.0)
            grab_x = vis_left + (vis_right - vis_left) * ratio if vis_right > vis_left else min(max(b["x"] + 90.0, 120.0), disp["x"] - 40.0)
            shift = (disp["x"] + 25.0) - b["x"]
            target_x = grab_x + shift
            prev_x = b["x"]
            cua_call(
                "drag",
                {
                    "scope": "desktop",
                    "from_x": int(round(grab_x * scale)),
                    "from_y": int(round((b["y"] + 14.0) * scale)),
                    "to_x": int(round(target_x * scale)),
                    "to_y": int(round((disp["y"] + 44.0) * scale)),
                    "duration_ms": 420,
                    "steps": 18,
                    "delivery_mode": "foreground",
                },
                allow_fail=True,
            )
            moved_steps += 1
            time.sleep(0.55)
            wins = list_jianying_windows(pid)
            ed = next((w for w in wins if w["window_id"] == wid), ed)
            if abs(ed["bounds"]["x"] - prev_x) < 10.0:
                cand_idx += 1
    finally:
        if moved_steps > 0:
            # Return real OS pointer immediately back to main screen (desktop scope uses screenshot pixels)
            back_x = orig_cx if isinstance(orig_cx, (int, float)) and orig_cx < disp["x"] else (disp["x"] / 2.0)
            back_y = orig_cy if isinstance(orig_cy, (int, float)) else ((scr.get("height") or 900) / 2.0)
            cua_call(
                "move_cursor",
                {
                    "scope": "desktop",
                    "x": int(round(back_x * scale)),
                    "y": int(round(back_y * scale)),
                    "delivery_mode": "foreground",
                },
                allow_fail=True,
            )
            _restore_frontmost_app(orig_front)

    in_vdisp = (ed.get("bounds") or {}).get("x", 0) >= disp["x"] - 5
    return _emit(
        {
            "ok": True,
            "session": SESSION,
            "pid": pid,
            "editor_window_id": wid,
            "virtual_display": disp,
            "drag_hops": moved_steps,
            "in_virtual_display": in_vdisp,
            "editor_bounds": ed.get("bounds"),
            "on_screen": ed.get("is_on_screen"),
            "frontmost_restored": _frontmost_app(),
        }
    )


def cmd_show(args: argparse.Namespace) -> int:
    """Destroy the virtual display without quitting JianyingPro so macOS returns the editor to the main screen."""
    global SESSION, KEEP_SESSION
    sess = args.session or PERSISTENT_SESSION_NAME
    destroyed = False
    if subprocess.run([CUA_BIN, "status"], capture_output=True).returncode == 0:
        proc = subprocess.run([CUA_BIN, "call", "end_session", json.dumps({"session": sess})], capture_output=True, text=True)
        destroyed = proc.returncode == 0
    KEEP_SESSION = True
    pid = get_main_pid()
    return _emit({"ok": True, "session_ended": sess, "destroyed_virtual_display": destroyed, "jianying_running": bool(pid), "pid": pid})


def cmd_stop(args: argparse.Namespace) -> int:
    """Gracefully stop JianyingPro and destroy any persistent virtual display session."""
    global SESSION, KEEP_SESSION
    stopped = stop_jianying()
    ended_sessions: list[str] = []
    if subprocess.run([CUA_BIN, "status"], capture_output=True).returncode == 0:
        for sess in dict.fromkeys([args.session or PERSISTENT_SESSION_NAME, SESSION]):
            proc = subprocess.run([CUA_BIN, "call", "end_session", json.dumps({"session": sess})], capture_output=True, text=True)
            if proc.returncode == 0:
                ended_sessions.append(sess)
    KEEP_SESSION = True  # already cleaned up above
    return _emit({"ok": True, "stopped_jianying": stopped, "ended_sessions": ended_sessions})


def cmd_set_param(args: argparse.Namespace) -> int:
    pid, ed_win = _require_editor_window(args.draft, wait_sec=args.wait)
    wid = ed_win["window_id"]
    bounds = ed_win["bounds"]
    right_x = bounds["x"] + bounds["width"] - 380

    # 1. Select one or multiple timeline clips (multi-select supported via --clips / --exclude)
    selected = _select_video_clips(
        pid,
        ed_win,
        clip_filter=args.clip,
        clips_csv=getattr(args, "clips", None),
        exclude_csv=getattr(args, "exclude", None),
        clip_index=args.index,
    )
    chosen = selected[0]

    # 2. Switch main right panel & optional sub-tab
    panel_used = _select_right_main_panel(pid, ed_win, args.panel)
    if args.tab:
        st_sub = cua_call("get_window_state", {"pid": pid, "window_id": wid, "tree_format": "elements", "max_elements": 600, "include_screenshot": False})
        sub_lbl = args.tab if args.tab.startswith("automation_VESettingPanelSubTabControl:") else f"automation_VESettingPanelSubTabControl:{args.tab}"
        sub_obs = next((o for o in (st_sub.get("observations") or []) if o.get("label") == sub_lbl), None)
        if not sub_obs:
            avail = [o["label"] for o in (st_sub.get("observations") or []) if "SubTabControl:" in (o.get("label") or "")]
            raise UIError(f"Sub-tab {sub_lbl!r} not found under {panel_used}; available: {avail}")
        click_frame_center(pid, ed_win, sub_obs["frame"], delivery_mode="background")
        time.sleep(0.55)

    # 3. Locate SpinBox up-button, then target the numeric input field immediately to its left (NEVER step with up/down arrows)
    st_shot = cua_call(
        "get_window_state",
        {
            "pid": pid,
            "window_id": wid,
            "tree_format": "elements",
            "max_elements": 600,
            "include_screenshot": True,
            "max_image_dimension": 0,
            "screenshot_out_file": os.path.join(tempfile.gettempdir(), f"jy_param_{wid}.png"),
        },
    )
    sx = (st_shot.get("screenshot_width") or bounds["width"]) / bounds["width"]
    sy = (st_shot.get("screenshot_height") or bounds["height"]) / bounds["height"]
    obs = st_shot.get("observations") or []

    ups = [
        o for o in obs
        if o.get("label") in ("automationupButton", "automationfirstUpButton", "automationsecondUpButton")
        and (o.get("frame") or {}).get("x", 0) > right_x
        and 110 <= (o.get("frame") or {}).get("y", 0) - bounds["y"] <= 515
    ]
    ups.sort(key=lambda o: (round(o["frame"]["y"] / 6.0), o["frame"]["x"]))

    target_up = None
    matched_label = None
    cx = cy = 0

    if IS_WIN and not ups:
        # Windows 11.9+ Qt6Quick OCR fallback: directly locate numeric input box on right panel (NEVER click ▲/▼)
        st_ocr, ocr_items, _ = _win_ocr_window(pid, wid)
        sw = float(st_ocr.get("screenshot_width") or bounds["width"] or 1920)
        sh = float(st_ocr.get("screenshot_height") or bounds["height"] or 1080)
        right_items = [it for it in ocr_items if it["x"] >= sw * 0.70 and sh * 0.10 <= it["y"] <= sh * 0.60]
        num_boxes = [it for it in right_items if _is_numeric_like(it["text"]) and it["x"] >= sw * 0.84]
        num_boxes.sort(key=lambda it: (round(it["y"] / 10.0), it["x"]))
        if not num_boxes:
            raise UIError(f"Windows OCR found no numeric SpinBox fields in {panel_used}/{args.tab}; right texts: {[it['text'] for it in right_items[:25]]}")
        if args.label:
            lbl_low = args.label.strip().lower()
            anchor = next((it for it in right_items if lbl_low in it["text"].lower() and not _is_numeric_like(it["text"])), None)
            if not anchor:
                raise UIError(f"Windows OCR did not find label {args.label!r} in {panel_used}/{args.tab}; visible: {[it['text'] for it in right_items[:25]]}")
            same_row = [nb for nb in num_boxes if abs(nb["y"] - anchor["y"]) <= 22]
            if not same_row:
                raise UIError(f"Windows OCR found label {anchor['text']!r} but no adjacent numeric input box on the same row.")
            same_row.sort(key=lambda nb: nb["x"])
            nb_hit = same_row[0]
            matched_label = anchor["text"]
        else:
            if args.slot < 0 or args.slot >= len(num_boxes):
                raise UIError(f"--slot {args.slot} out of range for Windows OCR numeric boxes (found {len(num_boxes)})")
            nb_hit = num_boxes[args.slot]
            matched_label = f"win_ocr_slot:{args.slot}"
        cx = int(nb_hit["x"] + nb_hit["w"] / 2)
        cy = int(nb_hit["y"] + nb_hit["h"] / 2)
        u_frame = {"x": bounds["x"] + (cx + 22.0) / sx, "y": bounds["y"] + (cy - 6.0) / sy}
    else:
        if args.label:
            lbl_low = args.label.strip().lower()
            anchor = next(
                (o for o in obs if (o.get("frame") or {}).get("x", 0) > right_x - 30 and lbl_low in (o.get("label") or "").lower()),
                None,
            )
            if not anchor:
                raise UIError(f"Label {args.label!r} not found in visible right panel ({panel_used}/{args.tab}). Run `inspect-ui --region right` first.")
            ay = anchor["frame"]["y"]
            same_row = [u for u in ups if abs(u["frame"]["y"] - ay) <= 14]
            if not same_row:
                raise UIError(f"No SpinBox up-button aligned with {anchor['label']!r} (y={round(ay - bounds['y'], 1)})")
            same_row.sort(key=lambda u: abs(u["frame"]["x"] - (anchor["frame"]["x"] + anchor["frame"]["w"])))
            target_up = same_row[0]
            matched_label = anchor["label"]
        else:
            if args.slot < 0 or args.slot >= len(ups):
                raise UIError(f"--slot {args.slot} out of range (found {len(ups)} visible SpinBox(es) in {panel_used}/{args.tab})")
            target_up = ups[args.slot]
            matched_label = f"slot:{args.slot}"

        # 4. Direct numeric input box entry (double-click box 22pt left of upButton -> select all -> type exact value -> Return)
        u_frame = target_up["frame"]
        cx = int(round((u_frame["x"] - 22.0 - bounds["x"]) * sx))
        cy = int(round((u_frame["y"] + 6.0 - bounds["y"]) * sy))

    before_val = None
    after_val = None
    verified = False

    if args.verify:
        # Exact readback via foreground clipboard check (protected by Focus-Guard: never steals focus back if user switches away)
        saved_clip = _pbpaste()
        try:
            ensure_jianying_frontmost(pid, stage="set_param_verify_start", settle=0.3)
            sentinel = f"__JY_PROBE_{os.getpid()}__"
            _pbcopy(sentinel)
            focused_ok = False
            for offset_x in (22.0, 30.0, 16.0):
                check_focus_guard(stage="set_param_focus_probe")
                cx_try = int(round((u_frame["x"] - offset_x - bounds["x"]) * sx))
                cua_call("double_click", {"pid": pid, "window_id": wid, "x": cx_try, "y": cy, "delivery_mode": "foreground"})
                time.sleep(0.22)
                cua_call("hotkey", {"pid": pid, "window_id": wid, "keys": [PRIMARY_MOD, "c"], "delivery_mode": "foreground"}, allow_fail=True)
                time.sleep(0.12)
                got = _pbpaste().strip()
                if got != sentinel and _is_numeric_like(got):
                    before_val = got
                    cx = cx_try
                    focused_ok = True
                    break
            if not focused_ok:
                raise UIError(f"SpinBox numeric field did not focus for {matched_label!r} (aborted safely)")
            check_focus_guard(stage="set_param_type_value")
            cua_call("press_key", {"pid": pid, "window_id": wid, "key": "backspace", "delivery_mode": "foreground"}, allow_fail=True)
            time.sleep(0.08)
            cua_call("type_text", {"pid": pid, "window_id": wid, "text": str(args.value), "delivery_mode": "foreground"})
            time.sleep(0.12)
            cua_call("press_key", {"pid": pid, "window_id": wid, "key": "return", "delivery_mode": "foreground"})
            time.sleep(0.35)
            check_focus_guard(stage="set_param_readback")
            _pbcopy(sentinel)
            cua_call("double_click", {"pid": pid, "window_id": wid, "x": cx, "y": cy, "delivery_mode": "foreground"})
            time.sleep(0.2)
            cua_call("hotkey", {"pid": pid, "window_id": wid, "keys": [PRIMARY_MOD, "c"], "delivery_mode": "foreground"}, allow_fail=True)
            time.sleep(0.12)
            rb = _pbpaste().strip()
            after_val = rb if rb != sentinel else None
            cua_call("press_key", {"pid": pid, "window_id": wid, "key": "return", "delivery_mode": "foreground"}, allow_fail=True)
        finally:
            _pbcopy(saved_clip)
        if after_val is not None and _is_numeric_like(after_val) and _is_numeric_like(str(args.value)):
            def _num(s: str) -> float:
                return float(s.strip().replace("%", "").replace("°", "").replace("x", "").replace("X", "").replace("dB", "").replace("s", "").strip())
            verified = abs(_num(after_val) - _num(str(args.value))) <= 0.15
    else:
        # Direct SpinBox typing without stealing focus (or under Focus-Guard if already in foreground multi-select)
        mode = "foreground" if (len(selected) > 1 or _FG_ACTIVATED_ONCE) else "background"
        if mode == "foreground":
            check_focus_guard(stage="set_param_direct_input")
        cua_call("double_click", {"pid": pid, "window_id": wid, "x": cx, "y": cy, "delivery_mode": mode})
        time.sleep(0.18)
        cua_call("hotkey", {"pid": pid, "window_id": wid, "keys": [PRIMARY_MOD, "a"], "delivery_mode": mode}, allow_fail=True)
        time.sleep(0.06)
        cua_call("press_key", {"pid": pid, "window_id": wid, "key": "backspace", "delivery_mode": mode}, allow_fail=True)
        time.sleep(0.05)
        for ch in str(args.value).strip():
            if mode == "foreground":
                check_focus_guard(stage="set_param_typing")
            key_name = {"-": "minus", ".": "period"}.get(ch, ch)
            cua_call("press_key", {"pid": pid, "window_id": wid, "key": key_name, "delivery_mode": mode})
            time.sleep(0.03)
        cua_call("press_key", {"pid": pid, "window_id": wid, "key": "return", "delivery_mode": mode})
        time.sleep(0.35)

    return _emit(
        {
            "ok": True,
            "pid": pid,
            "editor_window_id": wid,
            "clip": chosen["label"],
            "clips": [c["label"] for c in selected],
            "clip_count": len(selected),
            "panel": panel_used,
            "tab": args.tab,
            "target_control": matched_label,
            "mode": "foreground_verified" if args.verify else ("foreground_batch" if len(selected) > 1 else "background"),
            "before": before_val,
            "requested": str(args.value),
            "after": after_val,
            "verified": verified if args.verify else None,
        }
    )


def cmd_toggle_panel(args: argparse.Namespace) -> int:
    res = _toggle_right_panel_group(
        draft_name=args.draft,
        clip_filter=args.clip,
        clip_index=args.index,
        sub_tab=args.tab,
        group_name=args.group,
        selector_name=args.selector,
        option_label=args.option,
        wait_sec=args.wait,
        panel_key=getattr(args, "panel", "screen"),
        clips_csv=getattr(args, "clips", None),
        exclude_csv=getattr(args, "exclude", None),
        desired_state=getattr(args, "state", "on"),
        allow_vip=bool(getattr(args, "allow_vip", False)),
    )
    if res.get("blocked_by_vip_guard"):
        return _emit(res, code=3)
    return _emit(res)


def cmd_inspect_ui(args: argparse.Namespace) -> int:
    ensure_cua_daemon()
    pid = get_main_pid()
    if not pid:
        return _emit({"ok": True, "running": False, "stage": "stopped"})
    cur = classify_windows(pid)
    q = (args.query or "").strip().lower()

    def _match(s: str) -> bool:
        return (not q) or (q in s.lower())

    out: dict[str, Any] = {"ok": True, "pid": pid, "stage": cur["stage"]}

    if args.region in ("all", "export") and cur["export_window"]:
        ew = cur["export_window"]
        est = cua_call("get_window_state", {"pid": pid, "window_id": ew["window_id"], "tree_format": "elements", "max_elements": 400, "include_screenshot": False})
        out["export_dialog"] = {
            "window_id": ew["window_id"],
            "title": ew.get("title"),
            "output_path": str(_extract_export_path(est)) if _extract_export_path(est) else None,
            "buttons": [e.get("label") for e in (est.get("elements") or []) if e.get("label") and _match(e["label"])],
            "fields": sorted({o.get("label") for o in (est.get("observations") or []) if o.get("label") and _match(o["label"])}),
        }

    if cur["editor_window"] and args.region != "export":
        ew = cur["editor_window"]
        bounds = ew["bounds"]
        st = cua_call("get_window_state", {"pid": pid, "window_id": ew["window_id"], "tree_format": "elements", "max_elements": 500, "include_screenshot": False})
        obs = st.get("observations") or []
        els = st.get("elements") or []
        right_x = bounds["x"] + bounds["width"] - 360

        if IS_WIN and not obs:
            st_ocr, ocr_items, shot_path = _win_ocr_window(pid, ew["window_id"])
            sw = float(st_ocr.get("screenshot_width") or bounds["width"] or 1920)
            sh = float(st_ocr.get("screenshot_height") or bounds["height"] or 1080)
            out["engine"] = "winrt_ocr"
            out["screenshot_size"] = [int(sw), int(sh)]
            if args.region in ("all", "top"):
                out["top_tabs"] = [it for it in ocr_items if it["y"] < sh * 0.08 and _match(it["text"])]
                cbtn = _find_rightmost_cyan_button(shot_path, 0.80, 0.98, 0.0, 0.06)
                if cbtn:
                    out["export_button_px"] = {"x": cbtn[0], "y": cbtn[1]}
            if args.region in ("all", "left"):
                out["left_panel"] = [it for it in ocr_items if sh * 0.08 <= it["y"] < sh * 0.56 and it["x"] < sw * 0.52 and _match(it["text"])][:50]
            if args.region in ("all", "right"):
                out["right_panel"] = [it for it in ocr_items if sh * 0.03 <= it["y"] < sh * 0.58 and it["x"] >= sw * 0.76 and _match(it["text"])][:50]
            if args.region in ("all", "timeline"):
                out["timeline"] = [it for it in ocr_items if it["y"] >= sh * 0.56 and _match(it["text"])][:50]
            return _emit(out)

        if args.region in ("all", "top"):
            out["top_tabs"] = [o["label"] for o in obs if (o.get("label") or "").startswith("root_") and _match(o["label"])]

        if args.region in ("all", "left"):
            cats = [o["label"] for o in obs if (o.get("label") or "").startswith(("VETreeMainCellItem:", "VETreeSubCellItem:")) and _match(o["label"])]
            items = []
            for o in obs:
                lbl = o.get("label") or ""
                if lbl.startswith(("EffectItemView:", "OnlineResourceInfoView:")) and _match(lbl):
                    iy0, iy1 = o["frame"]["y"], o["frame"]["y"] + o["frame"]["h"]
                    has_imp = any(x.get("label") == "ImportBtn" and iy0 <= (x.get("frame") or {}).get("y", -1) <= iy1 for x in obs)
                    has_dl = any(x.get("label") == "OnlineResourceInfoViewDownloadBtn" and iy0 <= (x.get("frame") or {}).get("y", -1) <= iy1 for x in obs)
                    items.append({"label": lbl, "ready_import": has_imp, "needs_download": has_dl})
            search_fields = [
                {"token": e.get("element_token"), "frame": e.get("frame")}
                for e in els
                if e.get("role") == "AXTextField" and (e.get("frame") or {}).get("x", 9999) < bounds["x"] + 550
            ]
            out["left_panel"] = {"categories": cats, "search_fields": search_fields, "resources": items}

        if args.region in ("all", "right"):
            rmain = [o["label"] for o in obs if (o.get("label") or "").startswith("video_") and _match(o["label"])]
            rtabs = [o["label"] for o in obs if (o.get("label") or "").startswith("automation_VESettingPanelSubTabControl:") and _match(o["label"])]
            rctrls = []
            seen_r: set[str] = set()
            for o in obs:
                lbl = o.get("label") or ""
                f = o.get("frame") or {}
                if f.get("x", 0) > right_x and lbl.startswith("automation") and not lbl.startswith("automation_VESettingPanel") and lbl not in seen_r and _match(lbl):
                    seen_r.add(lbl)
                    rctrls.append({"label": lbl, "y": round(f.get("y", 0) - bounds["y"], 1)})
            # Detect numeric SpinBox slots via automationupButton / automationfirstUpButton / automationsecondUpButton
            ups = [
                o for o in obs
                if o.get("label") in ("automationupButton", "automationfirstUpButton", "automationsecondUpButton")
                and (o.get("frame") or {}).get("x", 0) > right_x
                and 110 <= (o.get("frame") or {}).get("y", 0) - bounds["y"] <= 515
            ]
            ups.sort(key=lambda o: (round(o["frame"]["y"] / 6.0), o["frame"]["x"]))
            spinboxes = []
            for idx_u, u in enumerate(ups):
                uy = u["frame"]["y"]
                ux = u["frame"]["x"]
                # Find nearest sibling row label on the same y-band (within +-14pt)
                near = [
                    o.get("label")
                    for o in obs
                    if o is not u
                    and (o.get("frame") or {}).get("x", 0) > right_x - 30
                    and abs((o.get("frame") or {}).get("y", -999) - uy) <= 14
                    and (o.get("label") or "") not in ("automationupButton", "automationdownButton", "automationfirstUpButton", "automationfirstDownButton", "automationsecondUpButton", "automationsecondDownButton", "automationkeyFrame", "automationkeyFrameBtn", "automation")
                ]
                spinboxes.append({
                    "slot": idx_u,
                    "button": u["label"],
                    "x": round(ux - bounds["x"], 1),
                    "y": round(uy - bounds["y"], 1),
                    "row_labels": near[:4],
                })
            out["right_panel"] = {"main_tabs": rmain, "tabs": rtabs, "controls": rctrls, "spinboxes": spinboxes}

        if args.region in ("all", "timeline"):
            clips = [o["label"] for o in obs if (o.get("label") or "").startswith("MTLS") and _match(o["label"])]
            prog = [o["label"] for o in obs if (o.get("label") or "").startswith(("currentProgress|", "totalProgress|"))]
            out["timeline"] = {"progress": prog, "segments": clips}

    elif cur["home_window"] and args.region == "all":
        out["home_drafts"] = cur["drafts_visible"]

    return _emit(out)


def _search_left_panel(pid: int, ed_win: dict[str, Any], keyword: str) -> None:
    wid = ed_win["window_id"]
    bounds = ed_win["bounds"]
    st = cua_call("get_window_state", {"pid": pid, "window_id": wid, "tree_format": "elements", "max_elements": 400, "include_screenshot": False})
    tf = next(
        (e for e in (st.get("elements") or []) if e.get("role") == "AXTextField" and (e.get("frame") or {}).get("x", 9999) < bounds["x"] + 550),
        None,
    )
    if not tf:
        raise UIError("Search AXTextField not found in left resource panel")

    # Try background AX set_value + Return first
    sv = cua_call("set_value", {"element_token": tf["element_token"], "value": keyword}, allow_fail=True)
    if not (sv.get("code") or (sv.get("refusal") or {}).get("code")):
        cua_call("press_key", {"element_token": tf["element_token"], "key": "return", "delivery_mode": "background"}, allow_fail=True)
        time.sleep(1.8)
        return

    # Fallback: foreground focus + clipboard paste + Return
    click_frame_center(pid, ed_win, tf["frame"], delivery_mode="foreground")
    time.sleep(0.25)
    cua_call("clipboard_write", {"text": keyword})
    cua_call("hotkey", {"pid": pid, "window_id": wid, "keys": [PRIMARY_MOD, "a"], "delivery_mode": "foreground"}, allow_fail=True)
    cua_call("hotkey", {"pid": pid, "window_id": wid, "keys": [PRIMARY_MOD, "v"], "delivery_mode": "foreground"}, allow_fail=True)
    cua_call("press_key", {"pid": pid, "window_id": wid, "key": "return", "delivery_mode": "foreground"}, allow_fail=True)
    time.sleep(1.8)


def _switch_top_tab(pid: int, ed_win: dict[str, Any], tab_label: str) -> None:
    """Switch left top-bar tab (root_*), dynamically clicking the >>/<< toggle at the right edge of the left panel."""
    wid = ed_win["window_id"]
    for _ in range(4):
        wins_live = list_jianying_windows(pid)
        cur_win = next((w for w in wins_live if w["window_id"] == wid), ed_win)
        bounds = cur_win["bounds"]
        st = cua_call("get_window_state", {"pid": pid, "window_id": wid, "tree_format": "elements", "max_elements": 450, "include_screenshot": False})
        obs = st.get("observations") or []
        root_tabs = [o for o in obs if (o.get("label") or "").startswith("root_")]

        # Anchor left-panel right edge precisely using the player's currentProgress left edge (sits in middle pane, x >= 340)
        prog = next(
            (
                o for o in obs
                if (o.get("label") or "").startswith("currentProgress|")
                and (o.get("frame") or {}).get("x", 0) - bounds["x"] >= 340.0
            ),
            None,
        )
        if prog:
            panel_right_rel = (prog["frame"]["x"] - bounds["x"]) - 12.0
        else:
            panel_right_rel = max(360.0, min(bounds["width"] * 0.295, 430.0))

        # The >> / << button sits right inside panel_right_rel (center ~ panel_right_rel - 14pt).
        # A tab is safely clickable only when its entire body stays left of the >>/<< toggle.
        toggle_rel_x = panel_right_rel - 14.0
        tab_obs = next((o for o in root_tabs if o.get("label") == tab_label), None)
        if tab_obs:
            rel_x = tab_obs["frame"]["x"] - bounds["x"]
            rel_r = rel_x + tab_obs["frame"]["w"]
            if rel_x >= 4.0 and rel_r <= toggle_rel_x - 10.0:
                click_frame_center(pid, cur_win, tab_obs["frame"], delivery_mode="background")
                time.sleep(1.3)
                return

        # Both >> and << live at the exact same toggle spot on the right end of the left tab bar.
        # Probe slight horizontal offsets around toggle_rel_x and verify root_tabs actually shifted.
        before_sig = [(o["label"], round(o["frame"]["x"])) for o in root_tabs]
        tab_y = root_tabs[0]["frame"]["y"] + 8.0 if root_tabs else (bounds["y"] + 46.0)
        shifted = False
        for dx in (0.0, -10.0, 10.0, -20.0, 22.0, -32.0):
            click_frame_center(
                pid,
                cur_win,
                {"x": bounds["x"] + toggle_rel_x + dx - 8.0, "y": tab_y, "w": 16.0, "h": 24.0},
                delivery_mode="background",
            )
            time.sleep(0.55)
            st_chk = cua_call("get_window_state", {"pid": pid, "window_id": wid, "tree_format": "elements", "max_elements": 450, "include_screenshot": False})
            after_tabs = [o for o in (st_chk.get("observations") or []) if (o.get("label") or "").startswith("root_")]
            after_sig = [(o["label"], round(o["frame"]["x"])) for o in after_tabs]
            if after_sig != before_sig:
                shifted = True
                break
        if not shifted:
            raise UIError(f"Top tab toggle >>/<< did not paginate near rel_x={round(toggle_rel_x, 1)} while locating {tab_label!r}")
    raise UIError(f"Top tab {tab_label!r} not reachable after pagination")


def cmd_add_resource(args: argparse.Namespace) -> int:
    pid, ed_win = _require_editor_window(args.draft, wait_sec=args.wait)
    wid = ed_win["window_id"]
    wins_before = {w["window_id"] for w in list_jianying_windows(pid)}

    # 0. Optional playhead seek before inserting resource (--at <sec|TC> or --at-clip <name>)
    seek_info = None
    if getattr(args, "at", None) is not None or getattr(args, "at_clip", None):
        target_sec = _parse_timecode_sec(args.at, fps=args.fps) if getattr(args, "at", None) is not None else None
        seek_info = _seek_timeline(
            pid,
            ed_win,
            target_sec=target_sec,
            clip_filter=getattr(args, "at_clip", None),
            edge=getattr(args, "edge", "start"),
            offset_sec=getattr(args, "offset", 0.0),
            fps=getattr(args, "fps", 30.0),
        )

    # Record timeline segments before adding
    st0 = cua_call("get_window_state", {"pid": pid, "window_id": wid, "tree_format": "elements", "max_elements": 450, "include_screenshot": False})
    before_segs = [o["label"] for o in (st0.get("observations") or []) if (o.get("label") or "").startswith("MTLS")]

    # 1. Switch top tab (root_<tab>), auto-paginating >> / << for tabs like 滤镜/调节/模板/数字人/插件
    tab_label = args.tab if args.tab.startswith("root_") else f"root_{args.tab}"
    _switch_top_tab(pid, ed_win, tab_label)

    # 2. Optional category path (supports "主类/子类" e.g. "音效库/转场")
    if args.category:
        for seg_cat in [s.strip() for s in args.category.split("/") if s.strip()]:
            for cat_try in range(2):
                st_c = cua_call("get_window_state", {"pid": pid, "window_id": wid, "tree_format": "elements", "max_elements": 450, "include_screenshot": False})
                obs_c = st_c.get("observations") or []
                items_before_cat = [o["label"] for o in obs_c if (o.get("label") or "").startswith(("EffectItemView:", "OnlineResourceInfoView:"))][:5]
                cat_obs = next(
                    (o for o in obs_c if o.get("label") in (f"VETreeMainCellItem:{seg_cat}", f"VETreeSubCellItem:{seg_cat}", seg_cat)),
                    None,
                )
                if not cat_obs:
                    cat_obs = next(
                        (o for o in obs_c if (o.get("label") or "").startswith(("VETreeMainCellItem:", "VETreeSubCellItem:")) and seg_cat in o["label"]),
                        None,
                    )
                if not cat_obs:
                    avail = [o["label"] for o in obs_c if (o.get("label") or "").startswith(("VETreeMainCellItem:", "VETreeSubCellItem:"))]
                    raise UIError(f"Category {seg_cat!r} not found under {tab_label}; available: {avail}")
                click_frame_center(pid, ed_win, cat_obs["frame"], delivery_mode="background")
                time.sleep(1.3)
                st_after_cat = cua_call("get_window_state", {"pid": pid, "window_id": wid, "tree_format": "elements", "max_elements": 450, "include_screenshot": False})
                items_after_cat = [o["label"] for o in (st_after_cat.get("observations") or []) if (o.get("label") or "").startswith(("EffectItemView:", "OnlineResourceInfoView:"))][:5]
                if items_after_cat != items_before_cat or cat_try == 1:
                    break

    # 3. Optional search keyword
    if args.search:
        _search_left_panel(pid, ed_win, args.search)

    # 4. Find target resource item (skip unnamed special entry tiles like 'EffectItemView:' e.g. 数据图表)
    def _find_resource():
        s = cua_call("get_window_state", {"pid": pid, "window_id": wid, "tree_format": "elements", "max_elements": 500, "include_screenshot": False})
        obs = s.get("observations") or []
        items = [
            o for o in obs
            if (o.get("label") or "").startswith(("EffectItemView:", "OnlineResourceInfoView:"))
            and o["label"].split(":", 1)[1].strip() != ""
        ]
        if args.name:
            exact = next((o for o in items if o["label"].split(":", 1)[1].strip().lower() == args.name.strip().lower()), None)
            chosen = exact or next((o for o in items if args.name.strip().lower() in o["label"].lower()), None)
        else:
            chosen = items[args.index] if 0 <= args.index < len(items) else None
        return obs, items, chosen

    obs, items, chosen = _find_resource()
    if not chosen:
        raise UIError(f"Resource {args.name!r} (index={args.index}) not found; visible: {[i['label'] for i in items[:15]]}")

    chosen_label = chosen["label"]
    downloaded = False

    # 5. Download if needed, then click ImportBtn
    for _ in range(3):
        iy0, iy1 = chosen["frame"]["y"], chosen["frame"]["y"] + chosen["frame"]["h"]
        ix0, ix1 = chosen["frame"]["x"], chosen["frame"]["x"] + chosen["frame"]["w"]
        imp = next((o for o in obs if o.get("label") == "ImportBtn" and iy0 - 4 <= o["frame"]["y"] <= iy1 + 4 and ix0 - 4 <= o["frame"]["x"] <= ix1 + 4), None)
        if imp:
            click_frame_center(pid, ed_win, imp["frame"], delivery_mode="background")
            time.sleep(1.5)
            break
        dl = next((o for o in obs if o.get("label") == "OnlineResourceInfoViewDownloadBtn" and iy0 - 4 <= o["frame"]["y"] <= iy1 + 4 and ix0 - 4 <= o["frame"]["x"] <= ix1 + 4), None)
        if dl:
            click_frame_center(pid, ed_win, dl["frame"], delivery_mode="background")
            downloaded = True
            dl_deadline = time.time() + 15.0
            while time.time() < dl_deadline:
                time.sleep(1.0)
                obs, _, chosen_now = _find_resource()
                if chosen_now:
                    chosen = chosen_now
                    iy0, iy1 = chosen["frame"]["y"], chosen["frame"]["y"] + chosen["frame"]["h"]
                    ix0, ix1 = chosen["frame"]["x"], chosen["frame"]["x"] + chosen["frame"]["w"]
                    if any(o.get("label") == "ImportBtn" and iy0 - 4 <= o["frame"]["y"] <= iy1 + 4 and ix0 - 4 <= o["frame"]["x"] <= ix1 + 4 for o in obs):
                        break
        else:
            # Click item center directly (reveals ImportBtn or downloads+selects on card grids)
            click_frame_center(pid, ed_win, chosen["frame"], delivery_mode="background")
            time.sleep(1.1)
            obs, _, chosen_now = _find_resource()
            if chosen_now:
                chosen = chosen_now

    # Check if an unexpected modal dialog popped up
    unexpected_modals = [
        w.get("title")
        for w in list_jianying_windows(pid)
        if w["window_id"] not in wins_before and w.get("is_on_screen") and (w.get("bounds") or {}).get("width", 0) >= 400
    ]
    if unexpected_modals:
        raise UIError(f"Adding {chosen_label!r} opened unexpected modal window(s): {unexpected_modals}")

    # 6. Verify timeline diff
    st_after = cua_call("get_window_state", {"pid": pid, "window_id": wid, "tree_format": "elements", "max_elements": 450, "include_screenshot": False})
    after_segs = [o["label"] for o in (st_after.get("observations") or []) if (o.get("label") or "").startswith("MTLS")]
    added = [s for s in after_segs if after_segs.count(s) > before_segs.count(s)]
    return _emit(
        {
            "ok": True,
            "pid": pid,
            "editor_window_id": wid,
            "tab": tab_label,
            "category": args.category,
            "search": args.search,
            "resource": chosen_label,
            "downloaded": downloaded,
            "seek": seek_info,
            "added_segments": list(dict.fromkeys(added)),
            "timeline_segments": after_segs,
        }
    )


def cmd_auto_captions(args: argparse.Namespace) -> int:
    pid, ed_win = _require_editor_window(args.draft, wait_sec=args.wait)
    wid = ed_win["window_id"]

    _switch_top_tab(pid, ed_win, "root_字幕")

    st = cua_call("get_window_state", {"pid": pid, "window_id": wid, "tree_format": "elements", "max_elements": 400, "include_screenshot": False})
    rec_item = next((o for o in (st.get("observations") or []) if o.get("label") == "VETreeSubCellItem:识别字幕"), None)
    if rec_item:
        click_frame_center(pid, ed_win, rec_item["frame"], delivery_mode="background")
        time.sleep(0.8)
        st = cua_call("get_window_state", {"pid": pid, "window_id": wid, "tree_format": "elements", "max_elements": 400, "include_screenshot": False})

    obs = st.get("observations") or []
    combo = next((o for o in obs if o.get("label") == "automationnewBilingualCombobox"), None)
    prog = next((o for o in obs if (o.get("label") or "").startswith("currentProgress|")), None)
    if not combo or not prog:
        raise UIError("Could not locate subtitle panel anchors (automationnewBilingualCombobox / currentProgress)")

    if args.clear_existing:
        clear_frame = {"x": combo["frame"]["x"], "y": prog["frame"]["y"] - 4.0, "w": 16.0, "h": 22.0}
        click_frame_center(pid, ed_win, clear_frame, x_offset_pt=7.0, delivery_mode="background")
        time.sleep(0.3)

    # Cyan '开始识别' button is right-aligned with combo right edge, vertically aligned with currentProgress
    btn_frame = {
        "x": combo["frame"]["x"] + combo["frame"]["w"] - 72.0,
        "y": prog["frame"]["y"] - 5.0,
        "w": 72.0,
        "h": 26.0,
    }
    wins_before = {w["window_id"] for w in list_jianying_windows(pid)}
    click_frame_center(pid, ed_win, btn_frame, delivery_mode="background")
    time.sleep(1.5)

    new_popups = [
        {"window_id": w["window_id"], "title": w.get("title"), "bounds": w.get("bounds")}
        for w in list_jianying_windows(pid)
        if w["window_id"] not in wins_before and w.get("is_on_screen") and (w.get("bounds") or {}).get("width", 0) >= 200
    ]
    return _emit(
        {
            "ok": True,
            "pid": pid,
            "editor_window_id": wid,
            "action": "auto_captions_triggered",
            "clear_existing": bool(args.clear_existing),
            "new_popups": new_popups,
            "note": "Check new_popups for SVIP upgrade prompt if account lacks SVIP; otherwise captions generate asynchronously on timeline.",
        }
    )


def _export_via_pyjianying_win(args: argparse.Namespace) -> int:
    """Windows-only fallback export via pyJianYingDraft.JianyingController (uiautomation)."""
    if not IS_WIN:
        raise UIError("--backend pyjianying is only available on Windows.")
    if not args.draft:
        raise UIError("--backend pyjianying requires --draft <name>.")
    try:
        from pyJianYingDraft import JianyingController, ExportResolution, ExportFramerate
    except ImportError as exc:
        raise UIError(f"pyJianYingDraft.JianyingController unavailable ({exc}); run inside .venv with uiautomation installed.") from exc

    res_map = {
        "480p": ExportResolution.RES_480P,
        "720p": ExportResolution.RES_720P,
        "1080p": ExportResolution.RES_1080P,
        "2k": ExportResolution.RES_2K,
        "4k": ExportResolution.RES_4K,
    }
    fps_map = {
        "24": ExportFramerate.FR_24,
        "25": ExportFramerate.FR_25,
        "30": ExportFramerate.FR_30,
        "50": ExportFramerate.FR_50,
        "60": ExportFramerate.FR_60,
    }
    out_dir = Path(args.output_dir).expanduser().resolve() if args.output_dir else Path.cwd()
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / f"{args.draft}.mp4"
    t0 = time.time()
    ctrl = JianyingController()
    ctrl.export_draft(
        args.draft,
        str(out_file),
        resolution=res_map.get((args.res or "").lower()),
        framerate=fps_map.get(str(args.fps or "")),
        timeout=args.timeout,
    )
    elapsed = round(time.time() - t0, 2)
    if args.quit_after:
        stop_jianying()
    media_info = probe_mp4(out_file) if out_file.exists() else None
    return _emit(
        {
            "ok": True,
            "backend": "pyjianying",
            "elapsed_sec": elapsed,
            "applied_res": args.res,
            "applied_fps": args.fps,
            "output": media_info,
            "quit_after": bool(args.quit_after),
        }
    )


def cmd_export(args: argparse.Namespace) -> int:
    backend = getattr(args, "backend", "auto")
    cua_available = bool(Path(CUA_BIN).exists() or shutil.which(CUA_BIN))
    if backend == "pyjianying" or (backend == "auto" and IS_WIN and not cua_available):
        return _export_via_pyjianying_win(args)

    ensure_cua_daemon()
    if args.draft:
        opened = _open_draft_internal(args.draft, wait_sec=args.wait)
        pid = opened["pid"]
        cur = classify_windows(pid)
    else:
        pid = get_main_pid()
        if not pid:
            raise UIError("JianyingPro is not running. Pass --draft <name> or run `open` first.")
        cur = classify_windows(pid)

    exp_win = cur["export_window"]
    if exp_win and cur["stage"] == "export_done":
        est_done = cua_call("get_window_state", {"pid": pid, "window_id": exp_win["window_id"], "tree_format": "elements", "include_screenshot": False}, allow_fail=True)
        cbtn = next((e for e in (est_done.get("elements") or []) if e.get("label") == "automationcloseBtn"), None)
        if cbtn:
            click_frame_center(pid, exp_win, cbtn["frame"], delivery_mode="foreground")
            time.sleep(0.8)
            cur = classify_windows(pid)
            exp_win = cur["export_window"]

    exp_state: dict[str, Any]
    if exp_win:
        exp_state = cua_call("get_window_state", {"pid": pid, "window_id": exp_win["window_id"], "tree_format": "elements", "include_screenshot": False})
    else:
        if not cur["editor_window"]:
            raise UIError(f"Editor window not active (current stage={cur['stage']}). Pass --draft <name> to open it first.")
        exp_win, exp_state = _open_export_dialog(pid, cur["editor_window"])

    applied_res = None
    applied_fps = None
    obs_labels = {o.get("label") for o in (exp_state.get("observations") or [])}
    if args.res and ("ExportSharpnessInput" in obs_labels or not IS_WIN):
        res_target = RES_LABELS[args.res.lower()]
        res_obs = next((o for o in (exp_state.get("observations") or []) if o.get("label") == "ExportSharpnessInput"), None)
        if not res_obs:
            raise UIError("ExportSharpnessInput not found in Export dialog")
        applied_res = _select_combobox_popup_option(pid, exp_win, res_obs["frame"], res_target)
        exp_state = cua_call("get_window_state", {"pid": pid, "window_id": exp_win["window_id"], "tree_format": "elements", "include_screenshot": False})

    if args.fps and ("FrameRateInput" in obs_labels or not IS_WIN):
        fps_obs = next((o for o in (exp_state.get("observations") or []) if o.get("label") == "FrameRateInput"), None)
        if not fps_obs:
            raise UIError("FrameRateInput not found in Export dialog")
        applied_fps = _select_combobox_popup_option(pid, exp_win, fps_obs["frame"], args.fps)
        exp_state = cua_call("get_window_state", {"pid": pid, "window_id": exp_win["window_id"], "tree_format": "elements", "include_screenshot": False})

    detected_out = _extract_export_path(exp_state)
    elements = exp_state.get("elements") or []
    ok_btn = next((e for e in elements if e.get("label") == "ExportOkBtn"), None)
    cancel_btn = next((e for e in elements if e.get("label") == "automationcancel"), None)

    if args.dry_run:
        if cancel_btn and not args.keep_open:
            click_frame_center(pid, exp_win, cancel_btn["frame"], delivery_mode="background")
        return _emit(
            {
                "ok": True,
                "dry_run": True,
                "pid": pid,
                "export_window_id": exp_win["window_id"],
                "dialog_title": exp_win.get("title"),
                "applied_res": applied_res,
                "applied_fps": applied_fps,
                "detected_output_path": str(detected_out) if detected_out else None,
                "has_export_ok_btn": bool(ok_btn),
                "closed_dialog": bool(cancel_btn and not args.keep_open),
            }
        )

    if not ok_btn:
        if IS_WIN:
            # Windows JianYing 11.9+ Qt6Quick Export dialog: drive via local WinRT OCR + disk MP4 completion check
            st_exp, exp_items, _ = _win_ocr_window(pid, exp_win["window_id"])
            sh_e = int(st_exp.get("screenshot_height") or (exp_win.get("bounds") or {}).get("height") or 1438)
            sw_e = int(st_exp.get("screenshot_width") or (exp_win.get("bounds") or {}).get("width") or 1278)
            ok_ocr = next((it for it in exp_items if it["text"].strip() == "导出" and it["y"] > sh_e * 0.85), None)
            cancel_ocr = next((it for it in exp_items if it["text"].strip() == "取消" and it["y"] > sh_e * 0.85), None)
            if args.dry_run:
                if cancel_ocr and not args.keep_open:
                    cua_call("click", {"pid": pid, "window_id": exp_win["window_id"], "x": cancel_ocr["x"] + cancel_ocr["w"] // 2, "y": cancel_ocr["y"] + cancel_ocr["h"] // 2, "delivery_mode": "foreground"}, allow_fail=True)
                return _emit({"ok": True, "dry_run": True, "backend": "win_ocr", "dialog_title": exp_win.get("title"), "has_export_ok_btn": bool(ok_ocr)})
            cx = (ok_ocr["x"] + ok_ocr["w"] // 2) if ok_ocr else int(sw_e * 0.793)
            cy = (ok_ocr["y"] + ok_ocr["h"] // 2) if ok_ocr else int(sh_e * 0.962)
            draft_stem = (args.draft or (exp_win.get("title") or "").replace("导出-", "")).strip()
            home = Path.home()
            search_dirs = [home / "Videos", home / "Desktop", home / "Documents"]
            if args.output_dir:
                search_dirs.append(Path(args.output_dir).expanduser())
            t0 = time.time()
            cua_call("click", {"pid": pid, "window_id": exp_win["window_id"], "x": cx, "y": cy, "delivery_mode": "foreground"})
            found_mp4: Path | None = None
            done_ocr = False
            done_polls = 0
            close_ocr = None
            deadline = time.time() + args.timeout
            while time.time() < deadline:
                time.sleep(1.5)
                _, cur_items, _ = _win_ocr_window(pid, exp_win["window_id"])
                texts = [it["text"] for it in cur_items]
                for sd in search_dirs:
                    if sd.exists():
                        cands = sorted(
                            [p for p in sd.glob("*.mp4") if p.stat().st_mtime >= t0 - 5.0 and p.stat().st_size > 10_000],
                            key=lambda p: p.stat().st_mtime,
                            reverse=True,
                        )
                        if draft_stem:
                            pref = [p for p in cands if draft_stem.lower() in p.name.lower()]
                            cands = pref or cands
                        if cands:
                            found_mp4 = cands[0]
                            break
                if any(k in t for t in texts for k in ("关闭", "已导出", "打开文件夹", "继续编辑")):
                    done_ocr = True
                    done_polls += 1
                    close_ocr = next((it for it in cur_items if it["text"].strip() in ("关闭", "取消") and it["y"] > sh_e * 0.80), None)
                    if found_mp4 and found_mp4.exists():
                        s1 = found_mp4.stat().st_size
                        time.sleep(0.8)
                        if found_mp4.stat().st_size == s1:
                            break
                    elif done_polls >= 2:
                        break
                elif found_mp4 and found_mp4.exists():
                    s1 = found_mp4.stat().st_size
                    time.sleep(1.2)
                    if found_mp4.stat().st_size == s1:
                        break
            elapsed = round(time.time() - t0, 2)
            if not done_ocr and not (found_mp4 and found_mp4.exists()):
                raise UIError(f"Windows WinRT OCR export did not complete within {args.timeout}s")
            final_path = found_mp4
            if final_path and args.output_dir:
                out_dir = Path(args.output_dir).expanduser().resolve()
                out_dir.mkdir(parents=True, exist_ok=True)
                dest = out_dir / final_path.name
                if dest.resolve() != final_path.resolve():
                    shutil.move(str(final_path), str(dest))
                    final_path = dest
            if args.close_after and close_ocr:
                cua_call("click", {"pid": pid, "window_id": exp_win["window_id"], "x": close_ocr["x"] + close_ocr["w"] // 2, "y": close_ocr["y"] + close_ocr["h"] // 2, "delivery_mode": "foreground"}, allow_fail=True)
                time.sleep(0.4)
            if args.quit_after:
                stop_jianying()
            media_info = probe_mp4(final_path) if (final_path and final_path.exists()) else None
            return _emit(
                {
                    "ok": True,
                    "dry_run": False,
                    "backend": "win_ocr",
                    "elapsed_sec": elapsed,
                    "dialog_title": exp_win.get("title"),
                    "applied_res": applied_res,
                    "applied_fps": applied_fps,
                    "export_done_signal": done_ocr,
                    "output": media_info,
                    "quit_after": bool(args.quit_after),
                }
            )
        raise UIError("ExportOkBtn not found in Export dialog")

    # Remove stale file if overwriting the exact same detected path
    if detected_out and detected_out.exists():
        detected_out.unlink()

    t0 = time.time()
    click_frame_center(pid, exp_win, ok_btn["frame"], delivery_mode="background")

    done_close_btn = None
    deadline = time.time() + args.timeout
    while time.time() < deadline:
        time.sleep(1.0)
        est_now = cua_call(
            "get_window_state",
            {"pid": pid, "window_id": exp_win["window_id"], "tree_format": "elements", "include_screenshot": False},
            allow_fail=True,
        )
        els_now = est_now.get("elements") or []
        close_cand = next((e for e in els_now if e.get("label") == "automationcloseBtn"), None)
        if close_cand:
            done_close_btn = close_cand
            if not detected_out or (detected_out.exists() and detected_out.stat().st_size > 0):
                break
        elif detected_out and detected_out.exists() and detected_out.stat().st_size > 1024:
            s1 = detected_out.stat().st_size
            time.sleep(1.0)
            if detected_out.exists() and detected_out.stat().st_size == s1:
                est_now2 = cua_call(
                    "get_window_state",
                    {"pid": pid, "window_id": exp_win["window_id"], "tree_format": "elements", "include_screenshot": False},
                    allow_fail=True,
                )
                done_close_btn = next((e for e in (est_now2.get("elements") or []) if e.get("label") == "automationcloseBtn"), None)
                if done_close_btn:
                    break

    elapsed = round(time.time() - t0, 2)
    if not done_close_btn and (not detected_out or not detected_out.exists()):
        raise UIError(f"Export did not complete within {args.timeout}s")

    final_path = detected_out
    if final_path and args.output_dir:
        out_dir = Path(args.output_dir).expanduser().resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        dest = out_dir / final_path.name
        if dest.resolve() != final_path.resolve():
            shutil.move(str(final_path), str(dest))
            final_path = dest

    if args.close_after and done_close_btn:
        wins_live = list_jianying_windows(pid)
        ew_live = next((w for w in wins_live if w["window_id"] == exp_win["window_id"]), exp_win)
        click_frame_center(pid, ew_live, done_close_btn["frame"], delivery_mode="foreground")
        time.sleep(0.5)

    if args.quit_after:
        stop_jianying()

    media_info = probe_mp4(final_path) if (final_path and final_path.exists()) else None
    return _emit(
        {
            "ok": True,
            "dry_run": False,
            "elapsed_sec": elapsed,
            "dialog_title": exp_win.get("title"),
            "applied_res": applied_res,
            "applied_fps": applied_fps,
            "export_done_signal": bool(done_close_btn),
            "output": media_info,
            "quit_after": bool(args.quit_after),
        }
    )


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Zero-token local CLI bridge for JianYing Pro (macOS/Windows) via cua-driver.")
    p.add_argument("--session", help="Reuse a persistent cua-driver session (e.g. jianying-work) without ending it on exit.")
    p.add_argument("--allow-foreground", action="store_true", help="Explicitly authorize bringing JianyingPro to foreground once at start (default: strictly disabled).")
    p.add_argument("--no-focus-guard", action="store_true", help="Disable auto-pause when the user switches foreground away from JianyingPro (NOT recommended).")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_st = sub.add_parser("status", help="Inspect JianyingPro running state and visible drafts.")
    p_st.set_defaults(func=cmd_status)

    p_vip = sub.add_parser("check-vip", help="Read-only programmatic VIP status check (zero focus steal) before enabling 💎 features.")
    p_vip.set_defaults(func=cmd_check_vip)

    p_rs = sub.add_parser("restart", help="Quit and relaunch JianyingPro to refresh draft list.")
    p_rs.add_argument("--wait", type=float, default=25.0, help="Seconds to wait for Home screen.")
    p_rs.set_defaults(func=cmd_restart)

    p_op = sub.add_parser("open", help="Open a draft from Home screen.")
    p_op.add_argument("draft", help="Exact draft folder name.")
    p_op.add_argument("--wait", type=float, default=25.0, help="Seconds to wait for Editor window.")
    p_op.set_defaults(func=cmd_open)

    p_hd = sub.add_parser("hide", help="Move JianyingPro Editor completely into an invisible virtual display (requires --allow-foreground).")
    p_hd.add_argument("--draft", help="Optional draft name to open first.")
    p_hd.add_argument("--width", type=int, default=1680, help="Virtual display width.")
    p_hd.add_argument("--height", type=int, default=1050, help="Virtual display height.")
    p_hd.add_argument("--wait", type=float, default=25.0)
    p_hd.set_defaults(func=cmd_hide)

    p_sh = sub.add_parser("show", help="Destroy the virtual display without quitting JianyingPro so it returns to your main screen.")
    p_sh.set_defaults(func=cmd_show)

    p_sp0 = sub.add_parser("stop", help="Gracefully stop JianyingPro and tear down any persistent virtual display session.")
    p_sp0.set_defaults(func=cmd_stop)

    p_ex = sub.add_parser("export", help="Open Export dialog or run full export and verify MP4.")
    p_ex.add_argument("--draft", help="Optional draft name to open automatically before exporting.")
    p_ex.add_argument("--backend", choices=["auto", "cua", "pyjianying"], default="auto", help="Export driver backend (pyjianying is Windows-only via uiautomation).")
    p_ex.add_argument("--res", choices=sorted(RES_LABELS.keys()), help="Target resolution (480p/720p/1080p/2k/4k/original).")
    p_ex.add_argument("--fps", choices=sorted(FPS_LABELS, key=float), help="Target frame rate (24/25/29.97/30/50/59.94/60/120).")
    p_ex.add_argument("--output-dir", help="Move exported MP4 into this directory after completion.")
    p_ex.add_argument("--dry-run", action="store_true", help="Open Export dialog, inspect/apply params, do not export.")
    p_ex.add_argument("--keep-open", action="store_true", help="With --dry-run, keep Export dialog open.")
    p_ex.add_argument("--wait", type=float, default=25.0, help="Wait timeout when opening draft.")
    p_ex.add_argument("--timeout", type=float, default=600.0, help="Max seconds to wait for export completion.")
    p_ex.add_argument("--close-after", action="store_true", help="Click automationcloseBtn after export completes.")
    p_ex.add_argument("--quit-after", action="store_true", help="Gracefully stop JianyingPro after export completes.")
    p_ex.set_defaults(func=cmd_export)

    p_st2 = sub.add_parser("stabilize", help="Select one or multiple timeline video clips (Cmd+click batch) and enable native AI stabilization (防抖) idempotently.")
    p_st2.add_argument("--draft", help="Optional draft name to open first.")
    p_st2.add_argument("--clip", help="Substring match on a single clip filename (MTLSVideoP:<name>).")
    p_st2.add_argument("--clips", help="Comma-separated clip substrings or 'all' for one-shot Cmd/Ctrl+click multi-select batch stabilization.")
    p_st2.add_argument("--exclude", help="Comma-separated clip substrings to exclude when using --clips.")
    p_st2.add_argument("--index", type=int, default=0, help="0-based video clip index when --clip/--clips are omitted.")
    p_st2.add_argument("--state", choices=["on", "off", "toggle"], default="on", help="Idempotent desired checkbox state (default: on; skips click if already checked).")
    p_st2.add_argument("--level", help="Optional stabilization level option label (e.g. 推荐 / 最小裁剪 / 最稳定).")
    p_st2.add_argument("--wait", type=float, default=25.0)
    p_st2.set_defaults(func=cmd_stabilize)

    p_ac = sub.add_parser("auto-captions", help="Open 字幕 -> 识别字幕 and click 开始识别.")
    p_ac.add_argument("--draft", help="Optional draft name to open first.")
    p_ac.add_argument("--clear-existing", action="store_true", help="Toggle 同时清空已有字幕 before starting.")
    p_ac.add_argument("--wait", type=float, default=25.0)
    p_ac.set_defaults(func=cmd_auto_captions)

    p_ins = sub.add_parser("inspect-ui", help="Zero-screenshot dump of live JianyingPro automation labels by region.")
    p_ins.add_argument("--region", choices=["all", "top", "left", "right", "timeline", "export"], default="all")
    p_ins.add_argument("--query", help="Optional case-insensitive substring filter.")
    p_ins.set_defaults(func=cmd_inspect_ui)

    p_zf = sub.add_parser("zoom-fit", help="Click timeline quicklyAdjustZoomFit so long multi-clip timelines fit in one viewport.")
    p_zf.add_argument("--draft", help="Optional draft name to open first.")
    p_zf.add_argument("--wait", type=float, default=25.0)
    p_zf.set_defaults(func=cmd_zoom_fit)

    p_sk = sub.add_parser("seek", help="Move timeline playhead to an exact timestamp (--to) or clip boundary (--clip/--edge) with closed-loop verification.")
    p_sk.add_argument("--to", help="Target time in seconds or timecode (e.g. 2.5, 00:12, 00:00:02:15).")
    p_sk.add_argument("--clip", help="Alternative to --to: seek directly to start/end edge of a named video clip.")
    p_sk.add_argument("--edge", choices=["start", "end"], default="start", help="With --clip, jump to clip start or end (default: start).")
    p_sk.add_argument("--offset", type=float, default=0.0, help="With --clip, optional seconds offset from the chosen edge (e.g. -0.2).")
    p_sk.add_argument("--fps", type=float, default=30.0, help="Timeline FPS for HH:MM:SS:FF parsing (default: 30).")
    p_sk.add_argument("--draft", help="Optional draft name to open first.")
    p_sk.add_argument("--wait", type=float, default=25.0)
    p_sk.set_defaults(func=cmd_seek)

    p_pf = sub.add_parser("preview-frames", help="Seek key timestamps in JianYing Editor and tile preview canvas frames into one visual QC PNG.")
    p_pf.add_argument("-o", "--output", required=True, help="Output tiled contact-sheet PNG path.")
    p_pf.add_argument("--times", help="Comma-separated timestamps or timecodes (e.g. '0.5,4.0,8.0,15.0,25.0').")
    p_pf.add_argument("--count", type=int, default=8, help="Number of evenly spaced frames when --times is omitted (default: 8).")
    p_pf.add_argument("--duration", type=float, default=0.0, help="Optional timeline duration override in seconds.")
    p_pf.add_argument("--fps", type=float, default=30.0, help="Timeline FPS for timecode parsing (default: 30).")
    p_pf.add_argument("--cols", type=int, default=4, help="Grid columns (default: 4).")
    p_pf.add_argument("--tile-width", type=int, default=480, help="Each preview tile width in px (default: 480).")
    p_pf.add_argument("--settle", type=float, default=0.35, help="Seconds to wait after seek before capture (default: 0.35).")
    p_pf.add_argument("--full-window", action="store_true", help="Capture entire Editor window instead of cropping preview canvas.")
    p_pf.add_argument("--crop-x", type=float, default=0.315, help="Preview canvas crop left ratio (default: 0.315).")
    p_pf.add_argument("--crop-y", type=float, default=0.065, help="Preview canvas crop top ratio (default: 0.065).")
    p_pf.add_argument("--crop-w", type=float, default=0.415, help="Preview canvas crop width ratio (default: 0.415).")
    p_pf.add_argument("--crop-h", type=float, default=0.44, help="Preview canvas crop height ratio (default: 0.44).")
    p_pf.add_argument("--keep-frames-dir", help="Optional directory to also save individual captured frames.")
    p_pf.add_argument("--no-labels", action="store_true", help="Skip timestamp label overlays.")
    p_pf.add_argument("--draft", help="Optional draft name to open first.")
    p_pf.add_argument("--wait", type=float, default=25.0)
    p_pf.set_defaults(func=cmd_preview_frames)

    p_add = sub.add_parser("add-resource", help="Universal online library adder (music/SFX/effects/filters/stickers/transitions/text).")
    p_add.add_argument("--tab", required=True, help="Top tab name, e.g. 音频, 特效, 滤镜, 转场, 贴纸, 文本, 字幕.")
    p_add.add_argument("--category", help="Optional category or path, e.g. 音效库 or 音效库/转场 or 音乐库/轻快.")
    p_add.add_argument("--search", help="Optional search keyword to type into the panel search box.")
    p_add.add_argument("--name", help="Resource name (exact or substring match on EffectItemView:* / OnlineResourceInfoView:*).")
    p_add.add_argument("--index", type=int, default=0, help="0-based item index when --name is omitted.")
    p_add.add_argument("--at", help="Optional playhead time (sec or TC) to seek to before inserting.")
    p_add.add_argument("--at-clip", help="Optional clip name to seek to before inserting (paired with --edge/--offset).")
    p_add.add_argument("--edge", choices=["start", "end"], default="start", help="With --at-clip, insert at clip start or end.")
    p_add.add_argument("--offset", type=float, default=0.0, help="With --at-clip, seconds offset from edge.")
    p_add.add_argument("--fps", type=float, default=30.0, help="Timeline FPS for timecode parsing (default: 30).")
    p_add.add_argument("--draft", help="Optional draft name to open first.")
    p_add.add_argument("--wait", type=float, default=25.0)
    p_add.set_defaults(func=cmd_add_resource)

    p_tp = sub.add_parser("toggle-panel", help="Universal right-inspector native toggle with batch multi-select & idempotent on/off state check.")
    p_tp.add_argument("--group", required=True, help="Group automation label or substring (see references/ui-index.md).")
    p_tp.add_argument("--panel", default="screen", help="Main right panel: screen/画面, audio/音频, speed/变速, adjust/调节 (default: screen).")
    p_tp.add_argument("--clip", help="Substring match on a single timeline video clip filename.")
    p_tp.add_argument("--clips", help="Comma-separated clip substrings or 'all' for batch multi-select.")
    p_tp.add_argument("--exclude", help="Comma-separated clip substrings to exclude when using --clips.")
    p_tp.add_argument("--index", type=int, default=0, help="0-based video clip index when --clip/--clips are omitted.")
    p_tp.add_argument("--tab", default="base", help="Right-panel sub-tab: base, keying, mask, beauty, vc, effects (default: base).")
    p_tp.add_argument("--state", choices=["on", "off", "toggle"], default="on", help="Idempotent desired checkbox state (default: on).")
    p_tp.add_argument("--allow-vip", action="store_true", help="Override VIP guard when enabling known 💎 paid features.")
    p_tp.add_argument("--selector", help="Optional selector label for picking an option after toggling.")
    p_tp.add_argument("--option", help="Optional dropdown option label to select after toggling.")
    p_tp.add_argument("--draft", help="Optional draft name to open first.")
    p_tp.add_argument("--wait", type=float, default=25.0)
    p_tp.set_defaults(func=cmd_toggle_panel)

    p_sp = sub.add_parser("set-param", help="Set exact numeric value by typing directly into the SpinBox input field (never stepping ▲/▼ arrows); supports batch --clips.")
    p_sp.add_argument("--panel", default="screen", help="Main right panel: screen/画面, audio/音频, speed/变速, animation/动画, adjust/调节.")
    p_sp.add_argument("--tab", help="Optional sub-tab (e.g. base, beauty, keying, hsl, curve, conventional_shifting).")
    p_sp.add_argument("--label", help="Row automation label or numeric ID (e.g. automationrotateSpinBox, videoSpeedSpinBox, 7408076339699322112).")
    p_sp.add_argument("--slot", type=int, default=0, help="0-based visible SpinBox slot index (from `inspect-ui --region right`) when --label is omitted.")
    p_sp.add_argument("--value", required=True, help="Exact numeric value to type directly into the input box (e.g. 0.1, 0.2, 125, 1.5, -12).")
    p_sp.add_argument("--verify", action="store_true", help="Enable clipboard readback verification (protected by Focus-Guard).")
    p_sp.add_argument("--clip", help="Substring match on a single timeline video clip filename.")
    p_sp.add_argument("--clips", help="Comma-separated clip substrings or 'all' for batch multi-select.")
    p_sp.add_argument("--exclude", help="Comma-separated clip substrings to exclude when using --clips.")
    p_sp.add_argument("--index", type=int, default=0, help="0-based video clip index when --clip/--clips are omitted.")
    p_sp.add_argument("--draft", help="Optional draft name to open first.")
    p_sp.add_argument("--wait", type=float, default=25.0)
    p_sp.set_defaults(func=cmd_set_param)

    return p


def main() -> int:
    global SESSION, KEEP_SESSION, ALLOW_FOREGROUND, FOCUS_GUARD, _FG_ACTIVATED_ONCE, _LAST_SCRIPT_CURSOR_PX
    parser = build_parser()
    args = parser.parse_args()
    ALLOW_FOREGROUND = bool(getattr(args, "allow_foreground", False))
    FOCUS_GUARD = not bool(getattr(args, "no_focus_guard", False))
    _FG_ACTIVATED_ONCE = False
    _LAST_SCRIPT_CURSOR_PX = None
    if getattr(args, "session", None):
        SESSION = args.session
        KEEP_SESSION = True
    try:
        return args.func(args)
    except FocusYieldedError as exc:
        payload: dict[str, Any] = {
            "ok": False,
            "paused": True,
            "reason": exc.reason,
            "frontmost": exc.frontmost,
            "stage": exc.stage,
            "error": str(exc),
        }
        if exc.drift_px is not None:
            payload["drift_px"] = exc.drift_px
        if exc.completed:
            payload["completed"] = exc.completed
        if exc.remaining:
            payload["remaining"] = exc.remaining
        return _emit(payload, code=2)
    except Exception as exc:
        return _emit({"ok": False, "error": str(exc)}, code=1)
    finally:
        if not KEEP_SESSION and (Path(CUA_BIN).exists() or shutil.which(CUA_BIN)):
            if subprocess.run([CUA_BIN, "status"], capture_output=True).returncode == 0:
                cua_call("end_session", {}, allow_fail=True)


if __name__ == "__main__":
    raise SystemExit(main())
