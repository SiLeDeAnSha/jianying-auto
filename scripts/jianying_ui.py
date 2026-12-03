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
FFPROBE_BIN = shutil.which("ffprobe") or ("" if IS_WIN else "/opt/homebrew/bin/ffprobe")
SESSION = f"jianying-ui-{os.getpid()}"
KEEP_SESSION = False
ALLOW_FOREGROUND = False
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


def _frontmost_app() -> str:
    if IS_WIN:
        try:
            hwnd = ctypes.windll.user32.GetForegroundWindow()
            return str(int(hwnd)) if hwnd else ""
        except Exception:
            return ""
    proc = subprocess.run(
        ["osascript", "-e", 'tell application "System Events" to get name of first application process whose frontmost is true'],
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip() if proc.returncode == 0 else ""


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
    if app_name != "VideoFusion-macOS":
        subprocess.run(["osascript", "-e", f'tell application "{app_name}" to activate'], capture_output=True)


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


class UIError(RuntimeError):
    pass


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
        res = cua_call(
            "click",
            {"pid": pid, "window_id": wid, "x": cx, "y": cy, "delivery_mode": delivery_mode},
            allow_fail=True,
        )
        err_code = res.get("code") or (res.get("refusal") or {}).get("code")
        if err_code in ("px_frame_mismatch", "screenshot_context_missing") and retry == 0:
            if not ALLOW_FOREGROUND:
                raise UIError(f"Aborted without stealing focus ({err_code}): JianyingPro window is off-screen or resized. Pass --allow-foreground only when foreground interaction is authorized.")
            activate_app(pid, settle=0.4)
            wins_now = list_jianying_windows(pid)
            cur_win = next((w for w in wins_now if w["window_id"] == wid), cur_win)
            continue
        if err_code == "target_occluded" and delivery_mode == "background":
            if not ALLOW_FOREGROUND:
                raise UIError("Aborted without stealing focus (target_occluded): JianyingPro is covered by another window. Pass --allow-foreground to allow bringing it forward.")
            res = cua_call(
                "click",
                {"pid": pid, "window_id": wid, "x": cx, "y": cy, "delivery_mode": "foreground"},
                allow_fail=True,
            )
            err_code = res.get("code") or (res.get("refusal") or {}).get("code")
        if err_code == "foreground_unavailable":
            if not ALLOW_FOREGROUND:
                raise UIError("Aborted without stealing focus (foreground_unavailable). Pass --allow-foreground to authorize foreground click.")
            dshot = os.path.join(tempfile.gettempdir(), f"jianying_ui_desktop_{os.getpid()}.png")
            dst = cua_call(
                "get_desktop_state",
                {"max_image_dimension": 0, "screenshot_out_file": dshot},
            )
            scr = cua_call("get_screen_size", {})
            scale = float(scr.get("scale_factor") or dst.get("scale_factor") or sx)
            dx = int(round(pt_x * scale))
            dy = int(round(pt_y * scale))
            cua_call("click", {"scope": "desktop", "x": dx, "y": dy, "delivery_mode": "foreground"})
            return
        if err_code:
            raise UIError(f"click failed: {json.dumps(res, ensure_ascii=False)}")
        return


def activate_app(pid: int, settle: float = 0.7) -> None:
    if not ALLOW_FOREGROUND:
        raise UIError("Refused to activate JianyingPro without --allow-foreground (strict no-focus-steal mode).")
    if IS_MAC:
        subprocess.run(
            ["osascript", "-e", f'tell application "{JIANYING_APP}" to activate'],
            capture_output=True,
        )
    cua_call("bring_to_front", {"pid": pid}, allow_fail=True)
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

    # Windows JianYing 11.9+ Qt6Quick fallback: locate draft card via local WinRT OCR & pure-background click
    if not target and IS_WIN and not obs:
        st_ocr, ocr_items, _ = _win_ocr_window(pid, home_win["window_id"])
        clean_req = re.sub(r"[^a-zA-Z0-9\u4e00-\u9fff]+", "", draft_name).lower()
        prefix = clean_req[:4]
        suffix = clean_req[-4:] if len(clean_req) >= 4 else clean_req
        local_anc = next((it for it in ocr_items if "本地草稿" in it["text"]), None)
        min_y = (local_anc["y"] + 40) if local_anc else 300
        cand_ocr = None
        for it in ocr_items:
            if it["y"] < min_y:
                continue
            t_clean = re.sub(r"[^a-zA-Z0-9\u4e00-\u9fff]+", "", it["text"]).lower()
            if not t_clean:
                continue
            if clean_req in t_clean or t_clean in clean_req or (prefix and prefix in t_clean) or (suffix and suffix in t_clean):
                cand_ocr = it
                break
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
    """Click timeline toolbar `quicklyAdjustZoomFit` so long timelines fit inside one visible viewport."""
    wid = ed_win["window_id"]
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


def _select_video_clip(
    pid: int,
    ed_win: dict[str, Any],
    clip_filter: str | None,
    clip_index: int,
) -> dict[str, Any]:
    wid = ed_win["window_id"]

    def _find_clip() -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        st = cua_call("get_window_state", {"pid": pid, "window_id": wid, "tree_format": "elements", "max_elements": 600, "include_screenshot": False})
        vclips = [o for o in (st.get("observations") or []) if (o.get("label") or "").startswith("MTLSVideoP:")]
        vclips.sort(key=lambda o: o["frame"]["x"])
        if not vclips:
            return [], None
        if clip_filter:
            cand = next((c for c in vclips if clip_filter.lower() in (c.get("label") or "").lower()), None)
        else:
            cand = vclips[clip_index] if 0 <= clip_index < len(vclips) else None
        return vclips, cand

    clips, chosen = _find_clip()
    if not chosen:
        # Long-timeline fallback: click quicklyAdjustZoomFit to bring all clips into view and retry once
        if _zoom_timeline_fit(pid, ed_win):
            clips, chosen = _find_clip()

    if not clips:
        raise UIError("No video clips (MTLSVideoP:*) found on timeline")
    if not chosen:
        if clip_filter:
            raise UIError(f"Clip matching {clip_filter!r} not found even after zoom-fit; available: {[c['label'] for c in clips]}")
        raise UIError(f"--index {clip_index} out of range after zoom-fit (found {len(clips)} clip(s))")

    for mode in ("background", "foreground"):
        if mode == "foreground":
            activate_app(pid, settle=0.35)
        click_frame_center(pid, ed_win, chosen["frame"], delivery_mode=mode)
        time.sleep(0.65)
        st_chk = cua_call("get_window_state", {"pid": pid, "window_id": wid, "tree_format": "elements", "max_elements": 600, "include_screenshot": False})
        if any(o.get("label") == "video_screen" for o in (st_chk.get("observations") or [])):
            return chosen
    raise UIError(f"Clicked {chosen['label']!r} but right inspector did not switch to video panel (possible blocking modal or occluded timeline)")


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
) -> dict[str, Any]:
    pid, ed_win = _require_editor_window(draft_name, wait_sec=wait_sec)
    wid = ed_win["window_id"]
    chosen = _select_video_clip(pid, ed_win, clip_filter, clip_index)
    _select_right_main_panel(pid, ed_win, "video_screen")

    # 2. Switch to requested right-panel sub-tab (base / keying / mask / beauty)
    st = cua_call(
        "get_window_state",
        {
            "pid": pid,
            "window_id": wid,
            "tree_format": "elements",
            "max_elements": 400,
            "include_screenshot": True,
            "max_image_dimension": 0,
            "screenshot_out_file": os.path.join(tempfile.gettempdir(), f"jy_panel_{wid}.png"),
        },
    )
    tab_label = f"automation_VESettingPanelSubTabControl:{sub_tab}"
    tab_obs = next((o for o in (st.get("observations") or []) if o.get("label") == tab_label), None)
    if tab_obs:
        click_frame_center(pid, ed_win, tab_obs["frame"], delivery_mode="background")
        time.sleep(0.45)

    # 3. Scroll right inspector until group_name (exact or substring) is inside visible viewport y in [150, 470]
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
        st_cur = cua_call("get_window_state", {"pid": pid, "window_id": wid, "tree_format": "elements", "max_elements": 400, "include_screenshot": False})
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
            if 150 <= gy <= 470:
                group_obs = cand
                break
            direction = "down" if gy > 470 else "up"
            cua_call("scroll", {"pid": pid, "window_id": wid, "x": scroll_x, "y": scroll_y, "direction": direction, "amount": 6, "delivery_mode": "background"}, allow_fail=True)
        else:
            cua_call("scroll", {"pid": pid, "window_id": wid, "x": scroll_x, "y": scroll_y, "direction": "down", "amount": 8, "delivery_mode": "background"}, allow_fail=True)
        time.sleep(0.35)

    if not group_obs:
        raise UIError(f"Group {group_name!r} not found in right inspector ({sub_tab}); seen: {seen_groups[:25]}")

    click_frame_center(pid, ed_win, group_obs["frame"], x_offset_pt=8.0, delivery_mode="background")
    time.sleep(0.8)

    selected_option = None
    if option_label:
        st_after = cua_call("get_window_state", {"pid": pid, "window_id": wid, "tree_format": "elements", "max_elements": 400, "include_screenshot": False})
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
        "clip": chosen["label"],
        "tab": sub_tab,
        "toggled": group_obs["label"],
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

    # 1. Select timeline clip (with video-panel verification)
    chosen = _select_video_clip(pid, ed_win, args.clip, args.index)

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

    # 3. Optional vertical scroll so top of panel starts clean, then locate SpinBox up-button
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

    # 4. Pure-background double-click + clear + per-key press_key (zero foreground steal when hidden in virtual display)
    u_frame = target_up["frame"]
    cx = int(round((u_frame["x"] - 22.0 - bounds["x"]) * sx))
    cy = int(round((u_frame["y"] + 6.0 - bounds["y"]) * sy))

    orig_front = _frontmost_app()
    before_val = None
    after_val = None
    verified = False

    if args.verify:
        # Optional exact readback via foreground clipboard check (restores clipboard & frontmost app)
        saved_clip = _pbpaste()
        try:
            activate_app(pid, settle=0.3)
            sentinel = f"__JY_PROBE_{os.getpid()}__"
            _pbcopy(sentinel)
            focused_ok = False
            for offset_x in (22.0, 30.0, 16.0):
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
            cua_call("press_key", {"pid": pid, "window_id": wid, "key": "backspace", "delivery_mode": "foreground"}, allow_fail=True)
            time.sleep(0.08)
            cua_call("type_text", {"pid": pid, "window_id": wid, "text": str(args.value), "delivery_mode": "foreground"})
            time.sleep(0.12)
            cua_call("press_key", {"pid": pid, "window_id": wid, "key": "return", "delivery_mode": "foreground"})
            time.sleep(0.35)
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
            _restore_frontmost_app(orig_front)
        if after_val is not None and _is_numeric_like(after_val) and _is_numeric_like(str(args.value)):
            def _num(s: str) -> float:
                return float(s.strip().replace("%", "").replace("°", "").replace("x", "").replace("X", "").replace("dB", "").replace("s", "").strip())
            verified = abs(_num(after_val) - _num(str(args.value))) <= 0.15
    else:
        # Pure background mode: double_click + Cmd+A + clear backspaces + per-key digits + return, then restore frontmost
        try:
            cua_call("double_click", {"pid": pid, "window_id": wid, "x": cx, "y": cy, "delivery_mode": "background"})
            time.sleep(0.18)
            cua_call("hotkey", {"pid": pid, "window_id": wid, "keys": [PRIMARY_MOD, "a"], "delivery_mode": "background"}, allow_fail=True)
            time.sleep(0.06)
            for _ in range(6):
                cua_call("press_key", {"pid": pid, "window_id": wid, "key": "backspace", "delivery_mode": "background"}, allow_fail=True)
                time.sleep(0.02)
            for _ in range(4):
                cua_call("press_key", {"pid": pid, "window_id": wid, "key": "delete", "delivery_mode": "background"}, allow_fail=True)
                time.sleep(0.02)
            for ch in str(args.value).strip():
                key_name = {"-": "minus", ".": "period"}.get(ch, ch)
                cua_call("press_key", {"pid": pid, "window_id": wid, "key": key_name, "delivery_mode": "background"})
                time.sleep(0.04)
            cua_call("press_key", {"pid": pid, "window_id": wid, "key": "return", "delivery_mode": "background"})
            time.sleep(0.35)
        finally:
            _restore_frontmost_app(orig_front)

    return _emit(
        {
            "ok": True,
            "pid": pid,
            "editor_window_id": wid,
            "clip": chosen["label"],
            "panel": panel_used,
            "tab": args.tab,
            "target_control": matched_label,
            "mode": "foreground_verified" if args.verify else "background",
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
    )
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
    if args.res:
        res_target = RES_LABELS[args.res.lower()]
        res_obs = next((o for o in (exp_state.get("observations") or []) if o.get("label") == "ExportSharpnessInput"), None)
        if not res_obs:
            raise UIError("ExportSharpnessInput not found in Export dialog")
        applied_res = _select_combobox_popup_option(pid, exp_win, res_obs["frame"], res_target)
        exp_state = cua_call("get_window_state", {"pid": pid, "window_id": exp_win["window_id"], "tree_format": "elements", "include_screenshot": False})

    if args.fps:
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
    p = argparse.ArgumentParser(description="Zero-token local CLI bridge for JianYing Pro (macOS) via cua-driver.")
    p.add_argument("--session", help="Reuse a persistent cua-driver session (e.g. jianying-work) without ending it on exit.")
    p.add_argument("--allow-foreground", action="store_true", help="Explicitly authorize bringing JianyingPro to foreground when needed (default: strictly disabled to never steal focus).")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_st = sub.add_parser("status", help="Inspect JianyingPro running state and visible drafts.")
    p_st.set_defaults(func=cmd_status)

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

    p_st2 = sub.add_parser("stabilize", help="Select a timeline video clip and toggle native AI stabilization (防抖).")
    p_st2.add_argument("--draft", help="Optional draft name to open first.")
    p_st2.add_argument("--clip", help="Substring match on clip filename (MTLSVideoP:<name>).")
    p_st2.add_argument("--index", type=int, default=0, help="0-based video clip index when --clip is omitted.")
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

    p_tp = sub.add_parser("toggle-panel", help="Universal right-inspector native toggle (stabilization, denoise, super-res, deflicker, etc.).")
    p_tp.add_argument("--group", required=True, help="Group automation label or substring (see references/ui-index.md).")
    p_tp.add_argument("--clip", help="Substring match on timeline video clip filename.")
    p_tp.add_argument("--index", type=int, default=0, help="0-based video clip index when --clip is omitted.")
    p_tp.add_argument("--tab", default="base", help="Right-panel sub-tab: base, keying, mask, beauty (default: base).")
    p_tp.add_argument("--selector", help="Optional selector label for picking an option after toggling.")
    p_tp.add_argument("--option", help="Optional dropdown option label to select after toggling.")
    p_tp.add_argument("--draft", help="Optional draft name to open first.")
    p_tp.add_argument("--wait", type=float, default=25.0)
    p_tp.set_defaults(func=cmd_toggle_panel)

    p_sp = sub.add_parser("set-param", help="Set exact numeric value in any right-panel SpinBox via background key input (or --verify readback).")
    p_sp.add_argument("--panel", default="screen", help="Main right panel: screen/画面, audio/音频, speed/变速, animation/动画, adjust/调节.")
    p_sp.add_argument("--tab", help="Optional sub-tab (e.g. base, beauty, keying, hsl, curve, conventional_shifting).")
    p_sp.add_argument("--label", help="Row automation label or numeric ID (e.g. automationrotateSpinBox, videoSpeedSpinBox, 7408076339699322112).")
    p_sp.add_argument("--slot", type=int, default=0, help="0-based visible SpinBox slot index (from `inspect-ui --region right`) when --label is omitted.")
    p_sp.add_argument("--value", required=True, help="Exact numeric value to type (e.g. 125, 1.5, -12, 30).")
    p_sp.add_argument("--verify", action="store_true", help="Enable clipboard readback verification (briefly focuses window).")
    p_sp.add_argument("--clip", help="Substring match on timeline video clip filename.")
    p_sp.add_argument("--index", type=int, default=0, help="0-based video clip index when --clip is omitted.")
    p_sp.add_argument("--draft", help="Optional draft name to open first.")
    p_sp.add_argument("--wait", type=float, default=25.0)
    p_sp.set_defaults(func=cmd_set_param)

    return p


def main() -> int:
    global SESSION, KEEP_SESSION, ALLOW_FOREGROUND
    parser = build_parser()
    args = parser.parse_args()
    ALLOW_FOREGROUND = bool(getattr(args, "allow_foreground", False))
    if getattr(args, "session", None):
        SESSION = args.session
        KEEP_SESSION = True
    try:
        return args.func(args)
    except Exception as exc:
        return _emit({"ok": False, "error": str(exc)}, code=1)
    finally:
        # Cleanly end ephemeral CLI session; keep persistent virtual-display sessions alive until `stop`
        if not KEEP_SESSION and (Path(CUA_BIN).exists() or shutil.which(CUA_BIN)):
            if subprocess.run([CUA_BIN, "status"], capture_output=True).returncode == 0:
                cua_call("end_session", {}, allow_fail=True)


if __name__ == "__main__":
    raise SystemExit(main())
