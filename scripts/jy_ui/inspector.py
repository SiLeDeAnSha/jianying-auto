"""Right-panel controls, AI stabilization, SpinBox parameters, online resources, and commercial OCR."""
from __future__ import annotations

import argparse
import csv
import ctypes
from contextlib import contextmanager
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

from . import core
from .core import (
    UIError,
    _detect_checkbox_box_in_png,
    _emit,
    _find_rightmost_cyan_button,
    _inspect_checkbox_in_png,
    _is_jianying_frontmost,
    _is_numeric_like,
    _pbcopy,
    _pbpaste,
    _record_script_cursor,
    _win_ocr_window,
    check_focus_guard,
    classify_windows,
    click_frame_center,
    cua_call,
    ensure_cua_daemon,
    ensure_jianying_frontmost,
    get_main_pid,
    list_jianying_windows,
)
from .timeline import (
    _clear_clip_selection,
    _parse_timecode_sec,
    _require_editor_window,
    _seek_timeline,
    _select_video_clips,
)
from .export import (
    _extract_export_path,
    _select_combobox_popup_option,
)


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
    "automationqualityenhancegroup": ("超清画质", "画质增强"),
    "automationsuperresolutiongroup": ("补分辨率", "超清画质"),
    "automationvideonoisereductiongroup": ("画面降噪",),
    "automationvideosmartcomplementframegroup": ("AI补帧", "智能补帧"),
    "automationsmartrelightsettings": ("智能打光", "重新打光"),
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
        mode = "foreground" if core._FG_ACTIVATED_ONCE else "background"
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
        if core._FG_ACTIVATED_ONCE:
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

    # Visually locate the gray/cyan rounded checkbox square to the LEFT of the OCR label text (DPI-adaptive for 100%–200% 4K)
    dpi_scale = max(1.0, min(3.0, float(hit.get("h") or 16) / 14.0))
    cb_box = (
        max(0, int(round(hit["x"] - 48.0 * dpi_scale))),
        max(0, int(round(hit["y"] - 8.0 * dpi_scale))),
        max(0, int(round(hit["x"] - 2.0))),
        int(round(hit["y"] + hit["h"] + 10.0 * dpi_scale)),
    )
    pre_box = _detect_checkbox_box_in_png(shot_hit, bounds, dpi_scale, dpi_scale, {}, pixel_box=cb_box)
    if pre_box is not None:
        was_checked: bool | None = bool(pre_box["checked"])
        cyan_centroid: tuple[float, float] | None = (pre_box["cx"], pre_box["cy"]) if was_checked else None
    else:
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
        click_mode = "foreground" if (len(selected) > 1 or core._FG_ACTIVATED_ONCE) else "background"
        if click_mode == "foreground":
            check_focus_guard(stage=f"win_toggle_{group_name}")
        win_cands: list[tuple[int, int]] = []
        if pre_box is not None:
            win_cands.append((int(round(pre_box["cx"])), int(round(pre_box["cy"]))))
        elif was_checked is True and cyan_centroid is not None:
            win_cands.append((int(round(cyan_centroid[0])), int(round(cyan_centroid[1]))))
        fallback_y = int(round(hit["y"] + hit["h"] / 2.0))
        for mult in (16.0, 24.0, 12.0):
            fx = max(0, int(round(hit["x"] - mult * dpi_scale)))
            if all(abs(fx - cx) >= max(4, int(4 * dpi_scale)) for cx, _ in win_cands):
                win_cands.append((fx, fallback_y))

        achieved = False
        for cb_x, cb_y in win_cands[:3]:
            cua_call("click", {"pid": pid, "window_id": wid, "x": cb_x, "y": cb_y, "delivery_mode": click_mode})
            if click_mode == "foreground":
                _record_script_cursor()
            time.sleep(0.75)
            _, _, post_shot = _win_ocr_window(pid, wid)
            post_box = _detect_checkbox_box_in_png(post_shot, bounds, dpi_scale, dpi_scale, {}, pixel_box=cb_box)
            if post_box is not None:
                verified_checked = bool(post_box["checked"])
            else:
                verified_checked, _, _ = _inspect_checkbox_in_png(post_shot, bounds, 1.0, 1.0, {}, pixel_box=cb_box)
            if desired_state == "on" and verified_checked is True:
                achieved = True
                break
            if desired_state == "off" and verified_checked is False:
                achieved = True
                break
            if desired_state == "toggle" and (was_checked is None or verified_checked != was_checked):
                achieved = True
                break
            if verified_checked is None:
                achieved = True
                break
        if not achieved and desired_state in ("on", "off"):
            raise UIError(
                f"Windows OCR failed to toggle {hit['text']!r} to {desired_state!r}: "
                f"was_checked={was_checked}, verified_checked={verified_checked}, tried={win_cands[:3]}"
            )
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

def _resolve_checkbox_click_candidates(
    png_path: str,
    bounds: dict[str, float],
    sx: float,
    sy: float,
    group_obs: dict[str, Any],
    obs_cur: list[dict[str, Any]],
    *,
    was_checked: bool | None,
    cyan_centroid: tuple[float, float] | None,
) -> tuple[list[tuple[float, float]], float | None]:
    """Build ordered (x_offset_pt, y_offset_pt) click candidates for a right-inspector checkbox.

    Priority:
    1. Direct visual detection of this row's own ~12x12pt rounded-square box (checked cyan OR unchecked gray).
    2. Same-column alignment from a visually detected peer checkbox in the right inspector (immune to VIP diamonds).
    3. Conservative left-edge fallback offsets (6.0, 14.0, 22.0, 28.0).
    """
    gf = group_obs["frame"]
    own_box = _detect_checkbox_box_in_png(png_path, bounds, sx, sy, gf)
    if own_box is not None:
        cx_off = round((own_box["cx"] / sx) + bounds["x"] - gf["x"], 2)
        cy_off = round((own_box["cy"] / sy) + bounds["y"] - (gf["y"] + gf["h"] / 2.0), 2)
        cands: list[tuple[float, float]] = [(cx_off, cy_off)]
        for fx in (6.0, 14.0, 22.0):
            if all(abs(fx - x) >= 3.5 for x, _ in cands):
                cands.append((fx, cy_off))
        return cands, cx_off

    if was_checked is True and cyan_centroid is not None:
        cx_off = round((cyan_centroid[0] / sx) + bounds["x"] - gf["x"], 2)
        cy_off = round((cyan_centroid[1] / sy) + bounds["y"] - (gf["y"] + gf["h"] / 2.0), 2)
        return [(cx_off, cy_off), (6.0, 0.0), (14.0, 0.0), (28.0, 0.0)], cx_off

    aligned_x_off: float | None = None
    right_min_x = bounds["x"] + bounds["width"] - 360
    target_lbl = group_obs.get("label") or ""
    for peer in obs_cur:
        plbl = peer.get("label") or ""
        pf = peer.get("frame") or {}
        if not plbl or plbl == target_lbl or not pf:
            continue
        if pf.get("x", 0) <= right_min_x or pf.get("h", 0) < 12 or pf.get("h", 0) > 48:
            continue
        if not plbl.startswith("automation"):
            continue
        p_box = _detect_checkbox_box_in_png(png_path, bounds, sx, sy, pf)
        if p_box is not None:
            anchor_abs_x = (p_box["cx"] / sx) + bounds["x"]
            cand_off = round(anchor_abs_x - gf["x"], 2)
            if -20.0 <= cand_off <= 42.0:
                aligned_x_off = cand_off
                break
        p_checked, p_centroid, _ = _inspect_checkbox_in_png(png_path, bounds, sx, sy, pf)
        if p_checked is True and p_centroid is not None:
            anchor_abs_x = (p_centroid[0] / sx) + bounds["x"]
            cand_off = round(anchor_abs_x - gf["x"], 2)
            if 4.0 <= cand_off <= 42.0:
                aligned_x_off = cand_off
                break

    raw_x: list[float] = []
    if aligned_x_off is not None:
        raw_x.append(aligned_x_off)
    for fallback_x in (6.0, 14.0, 22.0, 28.0):
        if all(abs(fallback_x - x) >= 3.5 for x in raw_x):
            raw_x.append(fallback_x)
    return [(x, 0.0) for x in raw_x], aligned_x_off

@contextmanager
def _inspector_selection(pid: int, ed_win: dict[str, Any]):
    try:
        yield
    except core.FocusYieldedError:
        # Do not send anything after the user takes back control.
        raise
    except Exception:
        _clear_clip_selection(pid, ed_win)
        raise
    else:
        _clear_clip_selection(pid, ed_win)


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
) -> dict[str, Any]:
    pid, ed_win = _require_editor_window(draft_name, wait_sec=wait_sec)
    with _inspector_selection(pid, ed_win):
        return _apply_panel_group(
            pid, ed_win, clip_filter, clip_index, sub_tab, group_name,
            selector_name, option_label, panel_key, clips_csv, exclude_csv, desired_state,
        )

def _apply_panel_group(
    pid: int, ed_win: dict[str, Any], clip_filter: str | None, clip_index: int,
    sub_tab: str, group_name: str, selector_name: str | None, option_label: str | None,
    panel_key: str, clips_csv: str | None, exclude_csv: str | None, desired_state: str,
) -> dict[str, Any]:
    wid = ed_win["window_id"]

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
    if core.IS_WIN and not (st.get("observations") or []):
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
    obs_at_hit: list[dict[str, Any]] = []
    seen_groups: list[str] = []
    for _ in range(10):
        if core._FG_ACTIVATED_ONCE:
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
                obs_at_hit = obs_cur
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
    pre_box = _detect_checkbox_box_in_png(chk_shot, bounds, sx_c, sy_c, group_obs["frame"])
    if pre_box is not None:
        was_checked = bool(pre_box["checked"])
        cyan_centroid = (pre_box["cx"], pre_box["cy"]) if was_checked else None
        cyan_count = int(pre_box["w"] * pre_box["h"]) if was_checked else 0
    else:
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
    click_x_off = 6.0
    click_y_off = 0.0
    aligned_x_off: float | None = None
    if should_click:
        click_mode = "foreground" if (len(selected) > 1 or core._FG_ACTIVATED_ONCE or core.ALLOW_FOREGROUND) else "background"
        candidates, aligned_x_off = _resolve_checkbox_click_candidates(
            chk_shot,
            bounds,
            sx_c,
            sy_c,
            group_obs,
            obs_at_hit,
            was_checked=was_checked,
            cyan_centroid=cyan_centroid,
        )
        desktop_scale = None
        if core.IS_MAC and click_mode == "foreground":
            scr_info = cua_call("get_screen_size", {}, allow_fail=True)
            if isinstance(scr_info, dict) and scr_info.get("scale_factor"):
                desktop_scale = float(scr_info["scale_factor"])
        achieved = False
        cur_group_frame = dict(group_obs["frame"])
        for try_idx, (cand_x_off, cand_y_off) in enumerate(candidates[:4]):
            if try_idx > 0:
                # Re-read live group frame before retrying in case a prior click expanded/collapsed rows and shifted Y
                st_ref = cua_call(
                    "get_window_state",
                    {"pid": pid, "window_id": wid, "tree_format": "elements", "max_elements": 600, "include_screenshot": False},
                    allow_fail=True,
                )
                ref_cand = next(
                    (o for o in (st_ref.get("observations") or []) if (o.get("label") or "") == (group_obs.get("label") or "")),
                    None,
                )
                if ref_cand and ref_cand.get("frame"):
                    cur_group_frame = dict(ref_cand["frame"])
            click_x_off, click_y_off = cand_x_off, cand_y_off
            if core.IS_MAC and click_mode == "foreground" and desktop_scale and try_idx == 0 and pre_box is not None:
                # Use exact desktop physical pixels for the visually locked square box center (eliminates ~3% Qt window_id drift)
                ensure_jianying_frontmost(pid, stage="toggle_panel_checkbox_desktop")
                check_focus_guard(stage="toggle_panel_checkbox_desktop")
                abs_x_pt = bounds["x"] + (pre_box["cx"] / sx_c)
                abs_y_pt = bounds["y"] + (pre_box["cy"] / sy_c)
                cua_call(
                    "click",
                    {
                        "scope": "desktop",
                        "x": int(round(abs_x_pt * desktop_scale)),
                        "y": int(round(abs_y_pt * desktop_scale)),
                        "delivery_mode": "foreground",
                    },
                )
                _record_script_cursor()
            else:
                click_frame_center(pid, ed_win, cur_group_frame, x_offset_pt=click_x_off, y_offset_pt=click_y_off, delivery_mode=click_mode)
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
                post_box = _detect_checkbox_box_in_png(post_shot, bounds, sx_p, sy_p, cur_group_frame)
                if post_box is not None:
                    verified_checked = bool(post_box["checked"])
                else:
                    verified_checked, _, _ = _inspect_checkbox_in_png(post_shot, bounds, sx_p, sy_p, cur_group_frame)
            if desired_state == "on" and verified_checked is True:
                achieved = True
                break
            if desired_state == "off" and verified_checked is False:
                achieved = True
                break
            if desired_state == "toggle" and (was_checked is None or verified_checked != was_checked):
                achieved = True
                break
            if verified_checked is None:
                # Could not inspect PNG (e.g. non-RGB screenshot); do not blindly retry and flip state
                achieved = True
                break
        if not achieved and desired_state in ("on", "off"):
            raise UIError(
                f"Failed to toggle {group_obs['label']!r} to {desired_state!r}: "
                f"was_checked={was_checked}, verified_checked={verified_checked}, tried_offsets={candidates[:4]}"
            )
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
        "aligned_checkbox_x_offset_pt": aligned_x_off if should_click else None,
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
        if core.IS_WIN and not obs:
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
            mode = "foreground" if core._FG_ACTIVATED_ONCE else "background"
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

def cmd_set_param(args: argparse.Namespace) -> int:
    pid, ed_win = _require_editor_window(args.draft, wait_sec=args.wait)
    with _inspector_selection(pid, ed_win):
        result = _apply_param(pid, ed_win, args)
    return _emit(result)

def _apply_param(pid: int, ed_win: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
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

    if core.IS_WIN and not ups:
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
    clean_val = str(args.value).strip()

    # Safe SpinBox entry: ALWAYS verify text-field focus via clipboard sentinel before writing,
    # then overwrite via Cmd/Ctrl+A + clipboard Cmd/Ctrl+V + Return (NEVER sends Backspace or raw '-' keystrokes).
    if not core.ALLOW_FOREGROUND and not _is_jianying_frontmost():
        raise UIError(
            "Refused blind background SpinBox input (risk of unfocused Backspace/hotkey corruption). "
            "Focus JianyingPro or pass --allow-foreground so safe clipboard focus-probe can run."
        )

    saved_clip = _pbpaste()
    try:
        ensure_jianying_frontmost(pid, stage="set_param_focus_start", settle=0.3)
        sentinel = f"__JY_PROBE_{os.getpid()}_{int(time.time() * 1000)}__"
        _pbcopy(sentinel)
        focused_ok = False
        for offset_x in (22.0, 30.0, 16.0):
            check_focus_guard(stage="set_param_focus_probe")
            cx_try = int(round((u_frame["x"] - offset_x - bounds["x"]) * sx))
            cua_call("double_click", {"pid": pid, "window_id": wid, "x": cx_try, "y": cy, "delivery_mode": "foreground"})
            time.sleep(0.22)
            cua_call("hotkey", {"pid": pid, "window_id": wid, "keys": [core.PRIMARY_MOD, "c"], "delivery_mode": "foreground"}, allow_fail=True)
            time.sleep(0.12)
            got = _pbpaste().strip()
            if got != sentinel and _is_numeric_like(got):
                before_val = got
                cx = cx_try
                focused_ok = True
                break
        if not focused_ok:
            raise UIError(f"SpinBox numeric field did not focus for {matched_label!r} (aborted safely without sending destructive keys)")

        # Focus is 100% confirmed inside the SpinBox: select entire field (incl. negative sign & decimal) and paste exact value
        check_focus_guard(stage="set_param_paste_value")
        _pbcopy(clean_val)
        cua_call("hotkey", {"pid": pid, "window_id": wid, "keys": [core.PRIMARY_MOD, "a"], "delivery_mode": "foreground"}, allow_fail=True)
        time.sleep(0.06)
        cua_call("hotkey", {"pid": pid, "window_id": wid, "keys": [core.PRIMARY_MOD, "v"], "delivery_mode": "foreground"})
        time.sleep(0.10)
        cua_call("press_key", {"pid": pid, "window_id": wid, "key": "return", "delivery_mode": "foreground"})
        time.sleep(0.35)

        if args.verify:
            check_focus_guard(stage="set_param_readback")
            _pbcopy(sentinel)
            cua_call("double_click", {"pid": pid, "window_id": wid, "x": cx, "y": cy, "delivery_mode": "foreground"})
            time.sleep(0.18)
            cua_call("hotkey", {"pid": pid, "window_id": wid, "keys": [core.PRIMARY_MOD, "a"], "delivery_mode": "foreground"}, allow_fail=True)
            time.sleep(0.06)
            cua_call("hotkey", {"pid": pid, "window_id": wid, "keys": [core.PRIMARY_MOD, "c"], "delivery_mode": "foreground"}, allow_fail=True)
            time.sleep(0.12)
            rb = _pbpaste().strip()
            after_val = rb if rb != sentinel else None
            cua_call("press_key", {"pid": pid, "window_id": wid, "key": "return", "delivery_mode": "foreground"}, allow_fail=True)
            if after_val is not None and _is_numeric_like(after_val) and _is_numeric_like(clean_val):
                def _num(s: str) -> float:
                    return float(s.strip().replace("%", "").replace("°", "").replace("x", "").replace("X", "").replace("dB", "").replace("s", "").strip())
                verified = abs(_num(after_val) - _num(clean_val)) <= 0.15
            if not verified:
                raise UIError(
                    f"SpinBox readback mismatch for {matched_label!r}: requested={clean_val!r}, after={after_val!r} (before={before_val!r})"
                )
    finally:
        _pbcopy(saved_clip)

    return {
        "ok": True,
        "pid": pid,
        "editor_window_id": wid,
        "clip": chosen["label"],
        "clips": [c["label"] for c in selected],
        "clip_count": len(selected),
        "panel": panel_used,
        "tab": args.tab,
        "target_control": matched_label,
        "mode": "foreground_paste_verified" if args.verify else "foreground_paste_safe",
        "before": before_val,
        "requested": clean_val,
        "after": after_val,
        "verified": verified if args.verify else None,
    }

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

        if core.IS_WIN and not obs:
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
    cua_call("hotkey", {"pid": pid, "window_id": wid, "keys": [core.PRIMARY_MOD, "a"], "delivery_mode": "foreground"}, allow_fail=True)
    cua_call("hotkey", {"pid": pid, "window_id": wid, "keys": [core.PRIMARY_MOD, "v"], "delivery_mode": "foreground"}, allow_fail=True)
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

def _mac_ocr_preview_header(png_path: str) -> list[str]:
    """Read-only macOS Vision OCR on the JianYing preview player header strip (e.g. '正在预览 — 音频 不可商用')."""
    if not core.IS_MAC or not Path(png_path).exists():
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
let cropRect = CGRect(x: Int(Double(w) * 0.25), y: Int(Double(h) * 0.03), width: Int(Double(w) * 0.48), height: max(60, Int(Double(h) * 0.10)))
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
    sf = os.path.join(tempfile.gettempdir(), "jy_mac_preview_hdr_ocr.swift")
    try:
        if not os.path.exists(sf):
            Path(sf).write_text(swift_code, encoding="utf-8")
        proc = subprocess.run([swift_bin, sf, png_path], capture_output=True, text=True, timeout=20)
        if proc.returncode == 0:
            return [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    except Exception:
        pass
    return []

def _detect_preview_commercial_status(pid: int, ed_win: dict[str, Any]) -> dict[str, Any]:
    """Advisory (non-blocking) check for JianYing preview header '不可商用' / '可商用' badge."""
    wid = ed_win["window_id"]
    bounds = ed_win.get("bounds") or {}
    texts: list[str] = []
    try:
        if core.IS_MAC:
            shot = os.path.join(tempfile.gettempdir(), f"jy_comm_{wid}.png")
            cua_call(
                "get_window_state",
                {
                    "pid": pid,
                    "window_id": wid,
                    "include_accessibility_tree": False,
                    "include_screenshot": True,
                    "max_image_dimension": 0,
                    "screenshot_out_file": shot,
                },
                allow_fail=True,
            )
            texts = _mac_ocr_preview_header(shot)
        elif core.IS_WIN:
            st_ocr, ocr_items, _ = _win_ocr_window(pid, wid)
            sw = float(st_ocr.get("screenshot_width") or bounds.get("width") or 1920)
            sh = float(st_ocr.get("screenshot_height") or bounds.get("height") or 1080)
            texts = [
                it["text"].strip()
                for it in ocr_items
                if sw * 0.25 <= it["x"] <= sw * 0.75 and it["y"] <= sh * 0.14 and it["text"].strip()
            ]
    except Exception:
        texts = []

    joined = " ".join(texts)
    if "不可商用" in joined or "非商用" in joined:
        return {
            "commercial_status": "non_commercial",
            "commercial_evidence": texts[:6],
            "commercial_warning": "⚠️ 剪映预览栏标注「不可商用」（非阻断提醒）：如用于政务/机构/商业发布，请提醒用户确认保留还是替换为可商用素材。",
        }
    if "可商用" in joined:
        return {
            "commercial_status": "commercial",
            "commercial_evidence": texts[:6],
            "commercial_warning": None,
        }
    return {
        "commercial_status": "unknown",
        "commercial_evidence": texts[:6],
        "commercial_warning": None,
    }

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
    commercial_info: dict[str, Any] = {
        "commercial_status": "unknown",
        "commercial_evidence": [],
        "commercial_warning": None,
    }

    # 5. Download if needed, then click ImportBtn
    for _ in range(3):
        iy0, iy1 = chosen["frame"]["y"], chosen["frame"]["y"] + chosen["frame"]["h"]
        ix0, ix1 = chosen["frame"]["x"], chosen["frame"]["x"] + chosen["frame"]["w"]
        imp = next((o for o in obs if o.get("label") == "ImportBtn" and iy0 - 4 <= o["frame"]["y"] <= iy1 + 4 and ix0 - 4 <= o["frame"]["x"] <= ix1 + 4), None)
        if imp:
            if commercial_info["commercial_status"] == "unknown":
                commercial_info = _detect_preview_commercial_status(pid, ed_win)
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
            # Click item center directly (reveals ImportBtn or downloads+selects on card grids & opens preview header)
            click_frame_center(pid, ed_win, chosen["frame"], delivery_mode="background")
            time.sleep(1.1)
            if commercial_info["commercial_status"] == "unknown":
                commercial_info = _detect_preview_commercial_status(pid, ed_win)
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
            "commercial_status": commercial_info["commercial_status"],
            "commercial_evidence": commercial_info["commercial_evidence"],
            "commercial_warning": commercial_info["commercial_warning"],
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
            "note": "Captions generate asynchronously on timeline; check new_popups if an unexpected modal appears.",
        }
    )
