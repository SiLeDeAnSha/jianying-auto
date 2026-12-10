"""Draft opening (macOS AX & Windows WinRT OCR), timeline seek/zoom/preview, and clip selection."""
from __future__ import annotations

import argparse
import csv
import ctypes
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any

from . import core
from .core import (
    UIError,
    _close_known_popups,
    _dismiss_blocking_modals,
    _emit,
    _frontmost_app,
    _is_jianying_frontmost,
    _record_script_cursor,
    _restore_frontmost_app,
    _win_ocr_window,
    activate_app,
    check_focus_guard,
    classify_windows,
    click_frame_center,
    cua_call,
    ensure_cua_daemon,
    ensure_jianying_frontmost,
    get_main_pid,
    launch_and_wait_home,
    list_jianying_windows,
    stop_jianying,
)


def _open_draft_internal(draft_name: str, wait_sec: float = 25.0) -> dict[str, Any]:
    ensure_cua_daemon()
    pid = get_main_pid()
    if not pid:
        state = launch_and_wait_home(wait_sec=wait_sec)
        pid = state["pid"]
    else:
        _dismiss_blocking_modals(pid)
        _close_known_popups(pid)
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
    if core.IS_MAC:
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
        if core.ALLOW_FOREGROUND:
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

    # Windows JianYing 11.9+ Qt6Quick fallback: ensure Home window is tall enough (DPI-aware) to expose Local Drafts, then OCR + scroll
    if not target and core.IS_WIN and not obs:
        hb = home_win.get("bounds") or {}
        scr = cua_call("get_screen_size", {}, allow_fail=True) or {}
        scale = float(scr.get("scale_factor") or 1.0)
        phys_w = int(round(float(scr.get("width") or 1920) * scale))
        phys_h = int(round(float(scr.get("height") or 1080) * scale))
        target_h = max(960, int(phys_h * 0.86))
        target_w = min(max(1440, int(hb.get("width") or 1440)), max(1440, int(phys_w * 0.90)))
        if hb.get("height", 0) < int(target_h * 0.90) or hb.get("x", 0) < 0:
            cua_call(
                "set_window_frame",
                {
                    "pid": pid,
                    "window_id": home_win["window_id"],
                    "x": max(40, int(phys_w * 0.03)),
                    "y": max(30, int(phys_h * 0.03)),
                    "width": target_w,
                    "height": target_h,
                },
                allow_fail=True,
            )
            time.sleep(0.75)

        def _ocr_norm(s: str) -> str:
            cleaned = re.sub(r"[^a-zA-Z0-9\u4e00-\u9fff]+", "", s).lower()
            return cleaned.translate(str.maketrans({"l": "1", "i": "1", "o": "0"}))

        clean_req = re.sub(r"[^a-zA-Z0-9\u4e00-\u9fff]+", "", draft_name).lower()
        norm_req = _ocr_norm(draft_name)
        prefix = clean_req[:4]
        suffix = clean_req[-4:] if len(clean_req) >= 4 else clean_req
        norm_prefix = norm_req[:4]
        norm_suffix = norm_req[-4:] if len(norm_req) >= 4 else norm_req

        def _matches_ocr_draft(raw_text: str) -> bool:
            t_clean = re.sub(r"[^a-zA-Z0-9\u4e00-\u9fff]+", "", raw_text).lower()
            if len(t_clean) < 3:
                return False
            t_norm = _ocr_norm(raw_text)
            if "..." in raw_text or "…" in raw_text:
                parts = re.split(r"\.{2,}|…+", raw_text)
                head = _ocr_norm(parts[0]) if parts else ""
                tail = _ocr_norm(parts[-1]) if len(parts) > 1 else ""
                if len(head) >= 3 and len(tail) >= 3 and norm_req.startswith(head) and norm_req.endswith(tail):
                    return True
            return (
                clean_req in t_clean
                or t_clean in clean_req
                or norm_req in t_norm
                or (len(t_norm) >= 5 and t_norm in norm_req)
                or (len(prefix) >= 4 and (prefix in t_clean or norm_prefix in t_norm))
                or (len(suffix) >= 4 and (suffix in t_clean or norm_suffix in t_norm))
            )

        cand_ocr = None
        ocr_items: list[dict[str, Any]] = []
        min_y = 200
        for scroll_pass in range(4):
            st_ocr, ocr_items, _ = _win_ocr_window(pid, home_win["window_id"])
            sw = int(st_ocr.get("screenshot_width") or (home_win.get("bounds") or {}).get("width") or 1280)
            sh = int(st_ocr.get("screenshot_height") or (home_win.get("bounds") or {}).get("height") or 720)
            local_anc = next((it for it in ocr_items if "本地草稿" in it["text"] or "草稿" == it["text"].strip()), None)
            min_y = (local_anc["y"] + 25) if local_anc else int(sh * 0.25)
            for it in ocr_items:
                if it["y"] < min_y:
                    continue
                if _matches_ocr_draft(it["text"]):
                    cand_ocr = it
                    break
            if cand_ocr:
                break
            if scroll_pass < 3:
                # Scroll down over the Local Drafts shelf (or main Home pane) using valid cua-driver scroll schema
                scroll_y = min(int(sh * 0.85), (local_anc["y"] + 160) if local_anc else int(sh * 0.72))
                cua_call(
                    "scroll",
                    {
                        "pid": pid,
                        "window_id": home_win["window_id"],
                        "x": int(sw * 0.50),
                        "y": scroll_y,
                        "direction": "down",
                        "amount": 18,
                        "delivery_mode": "foreground" if core.ALLOW_FOREGROUND else "background",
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
            if mode == "foreground" and not core.ALLOW_FOREGROUND:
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

class TimelineSafetyError(UIError):
    """Do not continue or automatically resume a batch after this error."""


def _clear_clip_selection(pid: int, ed_win: dict[str, Any]) -> None:
    """Clear the selection with a window-targeted Escape, never a guessed click."""
    mode = "foreground" if _is_jianying_frontmost() else "background"
    if mode == "foreground" or core._FG_ACTIVATED_ONCE:
        check_focus_guard(stage="clear_clip_selection")
    try:
        result = cua_call("press_key", {
            "pid": pid, "window_id": ed_win["window_id"], "key": "escape",
            "delivery_mode": mode,
        })
    except core.FocusYieldedError:
        raise
    except UIError as exc:
        raise TimelineSafetyError("Could not clear the clip selection; stopped.") from exc
    if result.get("code") or result.get("refusal") or result.get("ok") is False:
        raise TimelineSafetyError("Could not clear the clip selection; stopped before further timeline actions.")


_TIMELINE_CLIP_LABEL = re.compile(r"^MTLS(?:Video|Audio|Text|Effect|Filter|Sticker|Transition|Adjust|Material)P(?::|$)")
_VIEW_TOLERANCE_PX = 2.0
_EDITOR_KEYS = ("pid", "editor_window_id", "draft_name")


def _timeline_fingerprint(observations: list[dict[str, Any]]) -> tuple[tuple, ...] | None:
    """Visible clip labels and rects only: ignore selection, AX tokens, and the playhead."""
    slots: set[tuple] = set()
    for item in observations:
        label = str(item.get("label") or "").strip()
        if not _TIMELINE_CLIP_LABEL.match(label):
            continue
        frame = item.get("frame") or {}
        try:
            rect = tuple(round(float(frame[key]), 3) for key in ("x", "y", "w", "h"))
        except (KeyError, TypeError, ValueError):
            return None  # AX may transiently publish incomplete or virtualized clip rows.
        if not all(math.isfinite(n) for n in rect) or min(rect[2:]) <= 0:
            return None
        # Do not expose caption content as part of a persisted/loggable clip identity.
        key = hashlib.sha256(label.encode("utf-8")).hexdigest()
        slots.add((key, *rect))
    return tuple(sorted(slots)) or None


def _timeline_viewport(bounds: dict[str, Any]) -> tuple[float, ...] | None:
    try:
        rect = tuple(float(bounds[key]) for key in ("x", "y", "width", "height"))
    except (KeyError, TypeError, ValueError):
        return None
    return rect if all(math.isfinite(v) for v in rect) and min(rect[2:]) > 0 else None


def _same_timeline_fingerprint(left: tuple | None, right: tuple | None) -> bool:
    if not left or not right or len(left) != len(right):
        return False
    candidates = list(right)
    # Multiple instances of the same label are distinct if their locations differ. Match by
    # geometry rather than accessibility tree order, tolerating small selection/render jitter.
    for slot in left:
        match = next((i for i, other in enumerate(candidates) if slot[0] == other[0]
                      and all(abs(a - b) <= _VIEW_TOLERANCE_PX for a, b in zip(slot[1:], other[1:]))), None)
        if match is None:
            return False
        candidates.pop(match)
    return True


def _same_timeline_viewport(before: dict[str, Any], after: dict[str, Any]) -> bool:
    a, b = before.get("timeline_viewport"), after.get("timeline_viewport")
    return bool(a and b and len(a) == len(b) == 4
                and all(abs(x - y) <= _VIEW_TOLERANCE_PX for x, y in zip(a, b)))


def _verify_seek_fingerprint(before: dict[str, Any], after: dict[str, Any]) -> None:
    if not _same_timeline_viewport(before, after):
        raise TimelineSafetyError("Timeline viewport could not be verified; stopped without sending Undo.")
    old, new = before.get("timeline_fingerprint"), after.get("timeline_fingerprint")
    if not old or not new:
        raise TimelineSafetyError("Visible timeline coverage was incomplete; stopped without sending Undo.")
    if not _same_timeline_fingerprint(old, new):
        raise TimelineSafetyError(
            "Visible timeline clips or their positions changed. A viewport shift can look the same; "
            "stopped without sending Undo."
        )


def _verify_timeline_length(
    before: dict[str, Any], after: dict[str, Any], *, fps: float = 30.0, undo_once: bool = False
) -> None:
    """Use total duration plus visible clip fingerprints on the read-only ruler path."""
    old, new = before.get("total_tc"), after.get("total_tc")
    same_window = all(before.get(k) is not None and before[k] == after.get(k) for k in _EDITOR_KEYS[:2])
    name = before.get("draft_name")
    same_draft = bool(name and name == after.get("draft_name"))
    if not same_window or (name and not same_draft) or not old or not new:
        raise TimelineSafetyError("Could not verify the same timeline and duration; stopped without sending Undo.")
    if old == new:
        delta = 0.0
    else:
        try:
            delta = _parse_timecode_sec(new, fps) - _parse_timecode_sec(old, fps)
            if not math.isfinite(delta):
                raise ValueError("non-finite duration")
        except (ValueError, UIError) as exc:
            raise TimelineSafetyError("Unrecognized timeline duration; stopped without sending Undo.") from exc
    if abs(delta) <= (1e-6 if undo_once else .25):
        if undo_once:
            _verify_seek_fingerprint(before, after)
        return

    message = f"Unexpected timeline duration change ({old} → {new})."
    reliable_names = before.get("draft_name_verified") and after.get("draft_name_verified")
    if not (undo_once and delta < -.25 and same_draft and reliable_names and core.FOCUS_GUARD
            and _is_jianying_frontmost() and _same_timeline_viewport(before, after)
            and before.get("timeline_fingerprint") and after.get("timeline_fingerprint")):
        raise TimelineSafetyError(message + " Stopped without sending Undo; inspect the active draft.")
    try:
        check_focus_guard(stage="timeline_safety_undo")
        # A duration loss—not missing labels—triggers Undo. Verify the exact active draft
        # and its visible state again immediately before sending the single targeted keystroke.
        live = _detect_editor_draft_identity(include_fingerprint=True)
        if (any(live.get(k) != after.get(k) for k in (*_EDITOR_KEYS, "total_tc"))
                or not live.get("draft_name_verified")):
            raise TimelineSafetyError(message + " Timeline changed again; no Undo sent.")
        _verify_seek_fingerprint(after, live)
        result = cua_call("hotkey", {
            "pid": before["pid"], "window_id": before["editor_window_id"],
            "keys": [core.PRIMARY_MOD, "z"], "delivery_mode": "foreground",
        })
        if result.get("code") or result.get("refusal") or result.get("ok") is False:
            raise TimelineSafetyError(message + " Undo was refused; inspect the active draft.")
        time.sleep(0.35)
        restored = _detect_editor_draft_identity(include_fingerprint=True)
    except core.FocusYieldedError as exc:
        raise TimelineSafetyError(message + " Focus was yielded; no further input sent.") from exc
    except TimelineSafetyError:
        raise
    except Exception as exc:
        raise TimelineSafetyError(message + " Could not verify Undo; inspect the active draft.") from exc
    if (any(restored.get(k) != before.get(k) for k in (*_EDITOR_KEYS, "total_tc"))
            or not restored.get("draft_name_verified")
            or not _same_timeline_viewport(before, restored)
            or not _same_timeline_fingerprint(before["timeline_fingerprint"], restored.get("timeline_fingerprint"))):
        raise TimelineSafetyError(message + " Undo did not verify restoration; inspect the active draft.")
    raise TimelineSafetyError(message + " Undo restored the previous visible timeline; operation stopped.")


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
    _clear_clip_selection(pid, ed_win)
    prog = _read_timeline_progress(pid, ed_win, fps=fps)
    obs = prog["obs"]
    total_sec = prog["total_sec"]
    visible_clips = [o for o in obs if _TIMELINE_CLIP_LABEL.match(str(o.get("label") or ""))]
    ruler_view = {
        "timeline_fingerprint": _timeline_fingerprint(obs),
        "timeline_viewport": _timeline_viewport(bounds),
    }
    if not ruler_view["timeline_fingerprint"] or not ruler_view["timeline_viewport"]:
        raise TimelineSafetyError("Visible timeline coverage was incomplete; no ruler click sent.")
    clips = [o for o in visible_clips if (o.get("label") or "").startswith("MTLSVideoP:")] or visible_clips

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
    min_clip_y = min(c["frame"]["y"] for c in visible_clips)
    if ruler_y >= min_clip_y - 4.0:
        ruler_y = max(bounds["y"] + bounds["height"] * 0.56, min_clip_y - 18.0)

    if not (bounds["y"] <= ruler_y < min_clip_y - 4.0):
        raise TimelineSafetyError("Could not locate a safe ruler position above the timeline clips.")
    if not prog.get("total_tc"):
        raise TimelineSafetyError("Could not read timeline duration before seeking; no ruler click sent.")

    def _click_ruler(x: float) -> dict[str, Any]:
        try:
            before = _detect_editor_draft_identity(include_fingerprint=True)
        except UIError as exc:
            raise TimelineSafetyError("Could not verify the active editor before ruler click.") from exc
        if before.get("pid") != pid or before.get("editor_window_id") != wid:
            raise TimelineSafetyError("Editor window changed; no ruler click or Undo sent.")
        if before.get("total_tc") != prog["total_tc"]:
            raise TimelineSafetyError("Timeline duration changed since calibration; no ruler click sent.")
        _verify_seek_fingerprint(ruler_view, before)
        try:
            click_frame_center(pid, ed_win, {"x": x - 3.0, "y": ruler_y - 6.0, "w": 6.0, "h": 12.0}, delivery_mode="background")
        except core.FocusYieldedError:
            raise
        except UIError as exc:
            raise TimelineSafetyError("Ruler click could not be verified; stopped.") from exc
        time.sleep(0.45)
        try:
            after = _detect_editor_draft_identity(include_fingerprint=True)
        except Exception as exc:
            raise TimelineSafetyError("Could not verify timeline after ruler click; stopped.") from exc
        _verify_timeline_length(before, after, fps=fps, undo_once=True)
        return _read_timeline_progress(pid, ed_win, fps=fps)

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
        after = _click_ruler(edge_x)
        if after["current_sec"] is None:
            raise UIError(f"Seek to clip {matched_clip!r} ({edge}) could not be verified (currentProgress unavailable).")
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
        after = _click_ruler(click_x)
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

    if got_sec is None:
        raise UIError(
            f"Seek to {clamped_sec:.3f}s failed: playhead position (currentProgress) could not be read after {attempts} attempt(s)."
        )
    final_err = abs(clamped_sec - got_sec)
    if final_err > 0.25:
        raise UIError(
            f"Seek failed to reach target {clamped_sec:.3f}s: playhead ended at {got_sec:.3f}s "
            f"(tc={got_tc!r}, error={final_err:.3f}s > 0.25s after {attempts} attempt(s))."
        )

    return {
        "ok": True,
        "mode": "timestamp",
        "zoomed_fit": zoomed_fit,
        "requested_sec": round(clamped_sec, 3),
        "before_tc": prog["current_tc"],
        "after_tc": got_tc,
        "after_sec": got_sec,
        "error_sec": round(final_err, 3),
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

def _detect_player_content_box(
    raw_shot: Path,
    cx: int,
    cy: int,
    cw: int,
    ch: int,
) -> tuple[int, int, int, int, bool]:
    """Detect and trim uniform dark pillarbox bars around portrait/narrow video inside JianYing's 16:9 player."""
    try:
        from PIL import Image
        im = Image.open(raw_shot).convert("RGB")
        iw, ih = im.size
        x0 = max(0, min(iw - 1, cx))
        y0 = max(0, min(ih - 1, cy))
        x1 = max(x0 + 1, min(iw, cx + cw))
        y1 = max(y0 + 1, min(ih, cy + ch))
        sub = im.crop((x0, y0, x1, y1))
        sw, sh = sub.size
        if sw < 96 or sh < 96:
            return cx, cy, cw, ch, False

        # Skip top ~10% player title header and bottom ~4% chrome when detecting vertical video pillars
        y_top = int(sh * 0.10)
        y_bot = max(y_top + 16, int(sh * 0.96))
        px = sub.load()
        step_y = max(1, (y_bot - y_top) // 64)
        sample_ys = list(range(y_top, y_bot, step_y))

        # Reference background RGB from left/right pillar edges
        ref_cols = [4, 8, sw - 5, sw - 9]
        ref_vals = []
        for rx in ref_cols:
            if 0 <= rx < sw:
                for ry in sample_ys[::4]:
                    r, g, b = px[rx, ry]
                    if max(r, g, b) < 60:
                        ref_vals.append((r, g, b))
        if not ref_vals:
            return cx, cy, cw, ch, False
        bg_r = sum(v[0] for v in ref_vals) / len(ref_vals)
        bg_g = sum(v[1] for v in ref_vals) / len(ref_vals)
        bg_b = sum(v[2] for v in ref_vals) / len(ref_vals)

        def _is_pillar_col(x: int) -> bool:
            non_bg = 0
            for ry in sample_ys:
                r, g, b = px[x, ry]
                if abs(r - bg_r) + abs(g - bg_g) + abs(b - bg_b) > 28:
                    non_bg += 1
            return non_bg <= max(2, int(len(sample_ys) * 0.06))

        left = 0
        while left < sw // 2 and _is_pillar_col(left):
            left += 1
        right = sw - 1
        while right > sw // 2 and _is_pillar_col(right):
            right -= 1

        content_w = right - left + 1
        ratio = content_w / float(sw)
        # Only trim when clearly pillarboxed (e.g., 9:16 portrait canvas occupying ~22%–82% of player width)
        if 0.18 <= ratio <= 0.84 and left >= 16 and (sw - 1 - right) >= 16:
            pad_x = 4
            nx = x0 + max(0, left - pad_x)
            nw = min(iw - nx, content_w + pad_x * 2)
            # Also trim top dark title strip if present
            top_trim = y_top
            while top_trim > 0:
                non_bg_row = 0
                for rx in range(max(0, left), min(sw, right + 1), max(1, content_w // 32)):
                    r, g, b = px[rx, top_trim]
                    if abs(r - bg_r) + abs(g - bg_g) + abs(b - bg_b) > 28:
                        non_bg_row += 1
                if non_bg_row <= 2:
                    break
                top_trim -= 1
            ny = y0 + max(0, top_trim)
            nh = max(64, (y1 - ny))
            return nx, ny, max(64, nw), nh, True
        return cx, cy, cw, ch, False
    except Exception:
        return cx, cy, cw, ch, False


def cmd_preview_frames(args: argparse.Namespace) -> int:
    """Seek key timestamps in JianYing Editor, capture preview canvas frames, and tile into a visual QC sheet."""
    pid, ed_win = _require_editor_window(args.draft, wait_sec=args.wait)
    wid = ed_win["window_id"]
    bounds = ed_win["bounds"]

    ffmpeg_bin = core.FFMPEG_BIN or shutil.which("ffmpeg")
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
    auto_trim = not bool(getattr(args, "no_auto_trim", False))
    locked_trim_box: tuple[int, int, int, int] | None = None
    auto_trimmed = False

    captured: list[dict[str, Any]] = []
    labels: list[str] = []

    with tempfile.TemporaryDirectory(prefix="jy_prev_") as tmp_dir:
        tmp = Path(tmp_dir)
        for idx, ts in enumerate(timestamps):
            if core.ALLOW_FOREGROUND:
                check_focus_guard(stage=f"preview_frames@{ts:.2f}s")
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
                if auto_trim:
                    if locked_trim_box is None:
                        tcx, tcy, tcw, tch, did_trim = _detect_player_content_box(raw_shot, cx, cy, cw, ch)
                        if did_trim:
                            locked_trim_box = (tcx, tcy, tcw, tch)
                            auto_trimmed = True
                            # Adapt tile height for portrait/tall content so text legibility is preserved (3x sharper)
                            if tch > tcw:
                                tile_h = max(tile_h, min(int(round(tile_w * tch / max(1, tcw))), tile_w * 2))
                    if locked_trim_box is not None:
                        cx, cy, cw, ch = locked_trim_box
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
            "auto_trimmed": auto_trimmed,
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

    if not clips and core.IS_WIN:
        # Windows JianYing 11.9+ (Qt6Quick strips UIA children): fall back to WinRT OCR on timeline area
        st_ocr, ocr_items, _ = _win_ocr_window(pid, wid)
        sw = float(st_ocr.get("screenshot_width") or bounds["width"] or 1920)
        sh = float(st_ocr.get("screenshot_height") or bounds["height"] or 1080)
        if select_all and not exclude_tokens:
            ensure_jianying_frontmost(pid, stage="win_select_all_clips", settle=0.35)
            check_focus_guard(stage="win_select_all_click")
            cua_call("click", {"pid": pid, "window_id": wid, "x": int(sw * 0.35), "y": int(sh * 0.80), "delivery_mode": "foreground"})
            time.sleep(0.2)
            cua_call("hotkey", {"pid": pid, "window_id": wid, "keys": [core.PRIMARY_MOD, "a"], "delivery_mode": "foreground"})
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
                    params["modifier"] = [core.PRIMARY_MOD]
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
    non_video_prefixes = ("MTLSTextP:", "MTLSAudioP:", "MTLSEffectP:", "MTLSFilterP:", "MTLSStickerP")
    has_non_video_tracks = any(
        (o.get("label") or "").startswith(non_video_prefixes)
        for o in (st_sel.get("observations") or [])
    )
    done_labels: list[str] = []

    if not has_non_video_tracks and len(matched) == len(clips) and len(clips) >= 4:
        # Strategy 1: select_all via Cmd/Ctrl+A (only safe when timeline has NO text/audio/effect tracks)
        check_focus_guard(stage="multi_select_all", completed=[], remaining=[c["label"] for c in matched])
        _fg_click_clip(clips[0])
        cua_call("hotkey", {"pid": pid, "window_id": wid, "keys": [core.PRIMARY_MOD, "a"], "delivery_mode": "foreground"})
        time.sleep(0.35)
    elif not has_non_video_tracks and same_track_all and len(clips) >= 6 and len(matched) > len(clips) * 0.55 and len(excluded_clips) + 2 < len(matched):
        # Strategy 2: invert_deselect (only safe when timeline has NO non-video tracks)
        check_focus_guard(stage="multi_select_invert_all", completed=[], remaining=[c["label"] for c in excluded_clips])
        _fg_click_clip(clips[0])
        cua_call("hotkey", {"pid": pid, "window_id": wid, "keys": [core.PRIMARY_MOD, "a"], "delivery_mode": "foreground"})
        time.sleep(0.3)
        for ex_i, ex_c in enumerate(excluded_clips):
            check_focus_guard(
                stage=f"multi_select_deselect_{ex_i + 1}_of_{len(excluded_clips)}",
                completed=done_labels,
                remaining=[c["label"] for c in excluded_clips[ex_i:]],
            )
            _fg_click_clip(ex_c, modifier=[core.PRIMARY_MOD])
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
                _fg_click_clip(run[0], modifier=[core.PRIMARY_MOD] if first_click_done else None)
                first_click_done = True
                done_labels.append(run[0]["label"])
                check_focus_guard(stage=f"multi_select_shift_run_end({len(run)})", completed=done_labels, remaining=rem)
                _fg_click_clip(run[-1], modifier=["shift"])
                done_labels.extend(c["label"] for c in run[1:])
            else:
                for c in run:
                    rem = [lbl for lbl in all_labels if lbl not in done_labels]
                    check_focus_guard(stage=f"multi_select_clip_{len(done_labels) + 1}_of_{len(matched)}", completed=done_labels, remaining=rem)
                    _fg_click_clip(c, modifier=[core.PRIMARY_MOD] if first_click_done else None)
                    first_click_done = True
                    done_labels.append(c["label"])

    time.sleep(0.55)
    # Closed-loop check: verify right video inspector is active after multi-select (catches accidental cross-track selection)
    if not core.IS_WIN:
        st_post_sel = cua_call(
            "get_window_state",
            {"pid": pid, "window_id": wid, "tree_format": "elements", "max_elements": 600, "include_screenshot": False},
            allow_fail=True,
        )
        post_obs = st_post_sel.get("observations") or []
        video_panels = {"video_screen", "video_audio", "video_speed", "video_animation", "video_adjust"}
        if post_obs and not any((o.get("label") or "") in video_panels for o in post_obs):
            raise UIError(
                f"Multi-selected {len(matched)} clip(s) but right video inspector panel is missing "
                f"(possible mixed-track selection or blocking modal; aborted safely)."
            )
    return matched

def _select_video_clip(
    pid: int,
    ed_win: dict[str, Any],
    clip_filter: str | None,
    clip_index: int,
) -> dict[str, Any]:
    return _select_video_clips(pid, ed_win, clip_filter=clip_filter, clip_index=clip_index)[0]

def cmd_hide(args: argparse.Namespace) -> int:
    """Create/reuse a virtual display (agent_display) and drag JianyingPro Editor completely onto it (macOS only)."""
    pass
    if not core.IS_MAC:
        raise UIError("`hide` (virtual display drag) is macOS-only.")
    if not core.ALLOW_FOREGROUND:
        raise UIError("`hide` requires dragging the editor titlebar across displays; pass --allow-foreground explicitly.")
    core.SESSION = args.session or core.PERSISTENT_SESSION_NAME
    core.KEEP_SESSION = True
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
            "session": core.SESSION,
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
    pass
    sess = args.session or core.PERSISTENT_SESSION_NAME
    destroyed = False
    if subprocess.run([core.CUA_BIN, "status"], capture_output=True).returncode == 0:
        proc = subprocess.run([core.CUA_BIN, "call", "end_session", json.dumps({"session": sess})], capture_output=True, text=True)
        destroyed = proc.returncode == 0
    core.KEEP_SESSION = True
    pid = get_main_pid()
    return _emit({"ok": True, "session_ended": sess, "destroyed_virtual_display": destroyed, "jianying_running": bool(pid), "pid": pid})

def cmd_stop(args: argparse.Namespace) -> int:
    """Gracefully stop JianyingPro and destroy any persistent virtual display session."""
    pass
    stopped = stop_jianying()
    ended_sessions: list[str] = []
    if subprocess.run([core.CUA_BIN, "status"], capture_output=True).returncode == 0:
        for sess in dict.fromkeys([args.session or core.PERSISTENT_SESSION_NAME, core.SESSION]):
            proc = subprocess.run([core.CUA_BIN, "call", "end_session", json.dumps({"session": sess})], capture_output=True, text=True)
            if proc.returncode == 0:
                ended_sessions.append(sess)
    core.KEEP_SESSION = True  # already cleaned up above
    return _emit({"ok": True, "stopped_jianying": stopped, "ended_sessions": ended_sessions})

def _detect_editor_draft_identity(
    pid: int | None = None, ed_win: dict[str, Any] | None = None, *, include_fingerprint: bool = False,
) -> dict[str, Any]:
    """Read current draft identity and, on demand, the visible timeline inventory."""
    if pid is None:
        pid = get_main_pid()
    if not pid:
        raise UIError("JianyingPro is not running; cannot verify active draft identity.")
    if ed_win is None:
        cur = classify_windows(pid)
        ed_win = cur.get("editor_window")
    if not ed_win:
        raise UIError("JianyingPro Editor window is not open; cannot verify active draft identity.")

    wid = ed_win["window_id"]
    bounds = ed_win.get("bounds") or {}
    st = cua_call(
        "get_window_state",
        {"pid": pid, "window_id": wid, "tree_format": "elements", "max_elements": 600, "include_screenshot": False},
        allow_fail=True,
    )
    if st.get("code") or st.get("refusal") or st.get("ok") is False:
        raise UIError("The active editor window state could not be read.")
    if any(st.get(key) not in (None, expected) for key, expected in (("pid", pid), ("window_id", wid))):
        raise UIError("The timeline snapshot belongs to a different editor window.")
    obs = st.get("observations") or []
    els = st.get("elements") or []
    detected_name: str | None = None
    name_verified = False

    # 1) Direct label match on title bar draft-name element
    for item in els + obs:
        lbl = str(item.get("label") or "").strip()
        val = str(item.get("value") or item.get("title") or "").strip()
        low = lbl.lower()
        if any(k in low for k in (
                "draftname", "draft_name", "projectname", "project_name", "titlebardraft", "editordrafttitle")):
            # A named accessibility control alone is not a project name. Require its
            # value or an explicitly supplied name after the machine-readable prefix.
            cand = (lbl.split(":", 1)[1].strip() if ":" in lbl else "") or val
            if cand and cand not in ("剪映专业版", "JianyingPro", "CapCut", lbl):
                detected_name = cand
                name_verified = True
                break

    # 2) Fallback: center-top titlebar static text in Editor window
    if not detected_name and bounds.get("width", 0) > 600:
        bx = float(bounds.get("x", 0.0))
        by = float(bounds.get("y", 0.0))
        bw = float(bounds.get("width", 0.0))
        for item in obs + els:
            f = item.get("frame") or {}
            txt = str(item.get("value") or item.get("title") or "").strip()
            if not txt or txt in ("剪映专业版", "导出", "菜单", "登录", "开通会员"):
                continue
            if txt.startswith(("automation", "root_", "MTLS", "currentProgress", "totalProgress", "video_")):
                continue
            if f and (by <= f.get("y", 0) <= by + 56.0) and (bx + bw * 0.25 <= f.get("x", 0) <= bx + bw * 0.75):
                detected_name = txt
                break

    # 3) Structured window title is stronger than a guessed centered-text label.
    wt = str(ed_win.get("title") or "").strip()
    if not name_verified and " - " in wt:
        app, draft_name = wt.split(" - ", 1)
        if draft_name.strip() and app.casefold() in ("剪映专业版", "jianyingpro", "jianying pro", "capcut"):
            detected_name = draft_name.strip()
            name_verified = True

    tl_clips = sorted(
        {str(o.get("label")) for o in obs if str(o.get("label") or "").startswith("MTLSVideoP:")}
    )
    total_tc = None
    for o in obs:
        lbl = str(o.get("label") or "")
        if lbl.startswith("totalProgress|"):
            total_tc = lbl.split("|", 1)[1].strip()
            break

    identity = {
        "pid": pid,
        "editor_window_id": wid,
        "draft_name": detected_name,
        "timeline_clips": tl_clips,
        "total_tc": total_tc,
    }
    if include_fingerprint:
        identity.update(
            draft_name_verified=name_verified,
            timeline_fingerprint=None if st.get("truncated") or len(obs) >= 600 else _timeline_fingerprint(obs),
            timeline_viewport=_timeline_viewport(bounds),
        )
    return identity
