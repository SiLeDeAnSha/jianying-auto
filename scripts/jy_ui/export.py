"""Export orchestration (macOS CUA, WinRT OCR, pyjianying), backup/rollback, and ffprobe verification."""
from __future__ import annotations

import argparse
import csv
import ctypes
import errno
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
    _emit,
    _win_ocr_window,
    activate_app,
    classify_windows,
    click_frame_center,
    cua_call,
    ensure_cua_daemon,
    ensure_jianying_frontmost,
    get_main_pid,
    list_jianying_windows,
    stop_jianying,
)
from .timeline import (
    _open_draft_internal,
)


def _parse_fps_value(rate_str: str | None) -> float | None:
    if not rate_str or rate_str in ("0/0", "N/A"):
        return None
    if "/" in rate_str:
        n, d = rate_str.split("/", 1)
        try:
            df = float(d)
            return round(float(n) / df, 3) if df > 0 else None
        except ValueError:
            return None
    try:
        return round(float(rate_str), 3)
    except ValueError:
        return None

def probe_mp4(path: Path) -> dict[str, Any]:
    info: dict[str, Any] = {"path": str(path), "size_bytes": path.stat().st_size, "probe_ok": False}
    if not core.FFPROBE_BIN or not Path(core.FFPROBE_BIN).exists():
        info["probe_error"] = "ffprobe binary not found"
        return info
    proc = subprocess.run(
        [
            core.FFPROBE_BIN,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=codec_name,width,height,avg_frame_rate,r_frame_rate",
            "-show_entries",
            "format=duration,size",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        info["probe_error"] = (proc.stderr or proc.stdout or f"ffprobe exit {proc.returncode}").strip()
        return info
    try:
        data = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        info["probe_error"] = f"invalid ffprobe json: {exc}"
        return info
    streams = data.get("streams") or []
    fmt = data.get("format") or {}
    if streams:
        s0 = streams[0]
        info["codec"] = s0.get("codec_name")
        info["width"] = int(s0.get("width") or 0)
        info["height"] = int(s0.get("height") or 0)
        info["avg_frame_rate"] = s0.get("avg_frame_rate")
        info["r_frame_rate"] = s0.get("r_frame_rate")
        info["fps"] = _parse_fps_value(s0.get("avg_frame_rate")) or _parse_fps_value(s0.get("r_frame_rate"))
    if fmt.get("duration") is not None:
        try:
            info["duration_sec"] = round(float(fmt["duration"]), 3)
        except ValueError:
            pass
    info["probe_ok"] = bool(
        streams
        and int(info.get("width") or 0) > 0
        and int(info.get("height") or 0) > 0
        and float(info.get("duration_sec") or 0.0) > 0.0
    )
    if not info["probe_ok"] and "probe_error" not in info:
        info["probe_error"] = "no valid video stream or duration <= 0"
    return info

RES_SHORT_SIDE_PX: dict[str, int] = {
    "480p": 480,
    "720p": 720,
    "1080p": 1080,
    "2k": 1440,
    "4k": 2160,
}

def _require_new_export_path(path: Path | None, *, at: str) -> Path:
    if path is None:
        raise UIError(f"Could not verify the {at} path before exporting. Choose a new, readable export path in JianYing.")
    if path.exists() or path.is_symlink():
        raise UIError(f"Refusing to overwrite an existing {at} file: {path}. Choose a new name or output folder.")
    return path


def _planned_publish_path(render_path: Path | None, output_dir: str | None) -> Path:
    render_path = _require_new_export_path(render_path, at="JianYing output")
    if not output_dir:
        return render_path
    publish = Path(output_dir).expanduser().resolve() / render_path.name
    return _require_new_export_path(publish, at="destination")


def _publish_new_export(source: Path, target: Path) -> Path:
    """Publish without overwriting, even when destination is on another volume."""
    if source.resolve() == target.resolve():
        return source
    _require_new_export_path(target, at="destination")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".jy-publish-", dir=target.parent) as tmp:
        staged = Path(tmp) / target.name
        shutil.copy2(source, staged)
        try:
            os.link(staged, target)
        except FileExistsError as exc:
            raise UIError(f"Destination appeared during export; it was not overwritten: {target}. New render retained at {source}.") from exc
        except OSError as exc:
            if exc.errno not in (errno.EPERM, errno.ENOSYS, errno.ENOTSUP, errno.EXDEV, errno.EACCES):
                raise
            created = False
            try:
                with target.open("xb") as out:
                    created = True
                    with staged.open("rb") as data:
                        shutil.copyfileobj(data, out, length=1024 * 1024)
                    out.flush()
                    os.fsync(out.fileno())
            except FileExistsError as collision:
                raise UIError(f"Destination appeared during export; it was not overwritten: {target}. New render retained at {source}.") from collision
            except BaseException:
                if created:
                    target.unlink(missing_ok=True)
                raise
    # Only remove the separate render after complete publication. An inability to
    # clean up a duplicate must not invalidate the already verified user output.
    try:
        source.unlink()
    except OSError:
        pass
    return target


def _backup_existing_output(path: Path | None) -> Path | None:
    if path is None or not path.exists():
        return None
    backup = path.with_name(f".{path.stem}.bak_{os.getpid()}_{int(time.time() * 1000)}{path.suffix}")
    os.replace(path, backup)
    return backup

def _restore_backup_output(backup: Path | None, original: Path | None) -> None:
    if backup is None or original is None or not backup.exists():
        return
    try:
        if original.exists():
            original.unlink()
        os.replace(backup, original)
    except OSError:
        pass

def _cleanup_backup_output(backup: Path | None) -> None:
    if backup is not None and backup.exists():
        try:
            backup.unlink()
        except OSError:
            pass

def _verify_exported_mp4(
    path: Path | None,
    *,
    started_at: float,
    pre_render_since: float | None = None,
    expected_res: str | None = None,
    expected_fps: str | None = None,
) -> dict[str, Any]:
    """Verify exported output exists, was created during this export run, is ffprobe-valid, and matches res/fps."""
    if path is None or not path.exists() or not path.is_file():
        raise UIError(f"Export did not produce a verifiable output video file (path={path}).")
    st = path.stat()
    if st.st_size <= 0:
        raise UIError(f"Exported file is empty (0 bytes): {path}")
    # JianYing Pro 11.9+ may background pre-render the MP4 while the Export dialog is open and atomically
    # rename() it onto the output path when ExportOkBtn is clicked (preserving pre-render mtime while updating ctime).
    is_fresh_mtime = st.st_mtime >= started_at - 2.0
    is_prerender_rename = (
        pre_render_since is not None
        and st.st_mtime >= pre_render_since - 2.0
        and (core.IS_WIN or st.st_ctime >= started_at - 2.0)
    )
    if not (is_fresh_mtime or is_prerender_rename):
        raise UIError(
            f"Exported file {path} predates this export run (mtime={st.st_mtime:.2f} < started_at={started_at:.2f})."
        )
    media_info = probe_mp4(path)
    if not media_info.get("probe_ok"):
        raise UIError(
            f"Exported file {path} failed ffprobe verification: {media_info.get('probe_error', 'invalid video stream')}"
        )
    if expected_res and expected_res.lower() in RES_SHORT_SIDE_PX:
        want_short = RES_SHORT_SIDE_PX[expected_res.lower()]
        w = int(media_info.get("width") or 0)
        h = int(media_info.get("height") or 0)
        got_short = min(w, h)
        if abs(got_short - want_short) > 16:
            raise UIError(
                f"Exported resolution mismatch: requested {expected_res} (short side {want_short}px), "
                f"got {w}x{h} (short side {got_short}px)."
            )
    if expected_fps:
        want_fps = float(expected_fps)
        got_fps = media_info.get("fps")
        if got_fps is None or abs(float(got_fps) - want_fps) > 0.6:
            raise UIError(
                f"Exported FPS mismatch: requested {want_fps}fps, got {got_fps}fps "
                f"(r_frame_rate={media_info.get('r_frame_rate')}, avg_frame_rate={media_info.get('avg_frame_rate')})."
            )
    return media_info

def _extract_win_ocr_export_path(ocr_items: list[dict[str, Any]]) -> Path | None:
    for it in ocr_items:
        txt = str(it.get("text") or "").strip()
        m = re.search(r"([A-Za-z]:[\\/][^\r\n]+?\.(?:mp4|mov))", txt, re.IGNORECASE)
        if m:
            return Path(m.group(1))
    return None

def _snapshot_mp4_dirs(dirs: list[Path]) -> dict[Path, tuple[float, int]]:
    snap: dict[Path, tuple[float, int]] = {}
    for sd in dirs:
        if not sd.exists():
            continue
        for p in sd.glob("*.mp4"):
            try:
                st = p.stat()
                snap[p.resolve()] = (st.st_mtime, st.st_size)
            except OSError:
                continue
    return snap

def _find_new_win_export_mp4(
    dirs: list[Path],
    pre_snap: dict[Path, tuple[float, int]],
    *,
    started_at: float,
    pre_render_since: float | None = None,
    draft_stem: str,
    ocr_target: Path | None = None,
) -> Path | None:
    """Identify an MP4 that strictly belongs to the current Windows OCR export run."""
    floor_ts = (min(started_at, pre_render_since) if pre_render_since is not None else started_at) - 2.0
    if ocr_target is not None and ocr_target.exists():
        res = ocr_target.resolve()
        st = res.stat()
        prev = pre_snap.get(res)
        if st.st_size > 10_000 and st.st_mtime >= floor_ts and (prev is None or prev != (st.st_mtime, st.st_size)):
            return res

    changed: list[Path] = []
    for sd in dirs:
        if not sd.exists():
            continue
        for p in sd.glob("*.mp4"):
            try:
                res = p.resolve()
                st = res.stat()
            except OSError:
                continue
            if st.st_size <= 10_000 or st.st_mtime < floor_ts:
                continue
            prev = pre_snap.get(res)
            if prev is None or prev != (st.st_mtime, st.st_size):
                changed.append(res)

    if not changed:
        return None
    changed.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    if draft_stem:
        stem_low = draft_stem.strip().lower()
        exact_pat = re.compile(rf"^{re.escape(stem_low)}(?:[ _-]*\(\d+\)|_\d+)?$")
        matched = [
            p for p in changed
            if exact_pat.match(p.stem.strip().lower())
        ]
        # Require an exact (or JianYing numeric dedup) stem match and reject ambiguous multi-file matches
        return matched[0] if len(matched) == 1 else None
    return changed[0] if len(changed) == 1 else None

def _open_export_dialog(pid: int, ed_win: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    wins = list_jianying_windows(pid)
    ed_live = next(w for w in wins if w["window_id"] == ed_win["window_id"])
    st = cua_call("get_window_state", {"pid": pid, "window_id": ed_live["window_id"], "tree_format": "elements", "include_screenshot": False})
    ebtn = next((e for e in (st.get("elements") or []) if e.get("label") == "MainWindowTitleBarExportBtn"), None)
    if not ebtn:
        if core.IS_WIN:
            # Windows JianYing 11.9+ Qt6Quick strips UIA children: focus editor window and send native Ctrl+E first
            # (avoids DPI-sensitive titlebar coordinates that could hit the Minimize button), then fall back to OCR "导出".
            activate_app(pid, settle=0.45)
            cua_call("bring_to_front", {"pid": pid, "window_id": ed_live["window_id"]}, allow_fail=True)
            time.sleep(0.35)
            cua_call(
                "hotkey",
                {"pid": pid, "window_id": ed_live["window_id"], "keys": ["ctrl", "e"], "delivery_mode": "foreground"},
                allow_fail=True,
            )
            sub_deadline = time.time() + 4.5
            while time.time() < sub_deadline:
                time.sleep(0.5)
                cur = classify_windows(pid)
                if cur["export_window"]:
                    exp_win = cur["export_window"]
                    est = cua_call("get_window_state", {"pid": pid, "window_id": exp_win["window_id"], "tree_format": "elements", "include_screenshot": False})
                    return exp_win, est

            st_ocr, items, _ = _win_ocr_window(pid, ed_live["window_id"])
            sw = int(st_ocr.get("screenshot_width") or (ed_live.get("bounds") or {}).get("width") or 1920)
            sh = int(st_ocr.get("screenshot_height") or (ed_live.get("bounds") or {}).get("height") or 1080)
            exp_ocr = next((it for it in items if "导出" in it["text"] and it["x"] > sw * 0.72 and it["y"] < sh * 0.12), None)
            if exp_ocr:
                cx = exp_ocr["x"] + exp_ocr["w"] // 2
                cy = exp_ocr["y"] + exp_ocr["h"] // 2
                cua_call("click", {"pid": pid, "window_id": ed_live["window_id"], "x": cx, "y": cy, "delivery_mode": "foreground"})
                sub_deadline = time.time() + 5.0
                while time.time() < sub_deadline:
                    time.sleep(0.5)
                    cur = classify_windows(pid)
                    if cur["export_window"]:
                        exp_win = cur["export_window"]
                        est = cua_call("get_window_state", {"pid": pid, "window_id": exp_win["window_id"], "tree_format": "elements", "include_screenshot": False})
                        return exp_win, est
            raise UIError("Export dialog did not appear after Ctrl+E and WinRT OCR fallback")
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

def _is_transient_cua_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(
        tok in msg
        for tok in (
            "connection refused",
            "os error 61",
            "broken pipe",
            "daemon request",
            "connection reset",
            "timed out",
        )
    )


def _read_combobox_current_value(exp_state: dict[str, Any], trigger_obs: dict[str, Any]) -> str | None:
    """Best-effort read of the currently selected value displayed inside a Qt ComboBox."""
    for key in ("value", "text", "title"):
        v = trigger_obs.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip()
    tf = trigger_obs.get("frame") or {}
    tx, ty, tw, th = float(tf.get("x") or 0), float(tf.get("y") or 0), float(tf.get("w") or 0), float(tf.get("h") or 0)
    if tw <= 0 or th <= 0:
        return None
    target_lbl = str(trigger_obs.get("label") or "")
    for pool_key in ("observations", "elements"):
        for item in exp_state.get(pool_key) or []:
            if item is trigger_obs:
                continue
            lbl = str(item.get("label") or "").strip()
            val = str(item.get("value") or item.get("title") or "").strip()
            if lbl == target_lbl and not val:
                continue
            f = item.get("frame") or {}
            cx = float(f.get("x") or 0) + float(f.get("w") or 0) / 2.0
            cy = float(f.get("y") or 0) + float(f.get("h") or 0) / 2.0
            if (tx - 6.0) <= cx <= (tx + tw + 6.0) and (ty - 4.0) <= cy <= (ty + th + 4.0):
                cand = val or lbl
                if cand and cand != target_lbl:
                    return cand
    return None


def _combobox_value_matches(current_val: str | None, expected: str) -> bool:
    if not current_val:
        return False
    cur = re.sub(r"\s+", "", current_val).lower()
    exp = re.sub(r"\s+", "", expected).lower()
    if cur == exp:
        return True
    # Match numeric FPS like "30fps" / "30帧" against "30"
    if exp.replace(".", "", 1).isdigit():
        m = re.match(r"^(\d+(?:\.\d+)?)(?:fps|帧)?$", cur)
        if m and m.group(1) == exp:
            return True
    return False


def _select_combobox_popup_option(
    pid: int,
    parent_win: dict[str, Any],
    trigger_frame: dict[str, float],
    option_label: str,
) -> str:
    """Click a Qt ComboBox in parent_win (foreground), locate its layer-8 popup, and click option_label."""
    popup_win = None
    popup_state = None
    for attempt in range(2):
        ensure_jianying_frontmost(pid, stage=f"combobox:{option_label}", settle=0.35)
        # Explicitly raise parent_win (e.g. Export dialog) above the main editor window before clicking
        cua_call("bring_to_front", {"pid": pid, "window_id": parent_win["window_id"]}, allow_fail=True)
        time.sleep(0.25 if attempt == 0 else 0.45)
        # Refresh parent_win bounds after frontmost activation in case window moved/re-appeared
        refreshed = next((w for w in list_jianying_windows(pid) if w["window_id"] == parent_win["window_id"]), None)
        if refreshed:
            parent_win = refreshed
        known_onscreen_ids = {
            w["window_id"]
            for w in list_jianying_windows(pid)
            if w.get("is_on_screen") or (not core.IS_WIN and w.get("layer", 0) == 0)
        }
        known_onscreen_ids.add(parent_win["window_id"])
        click_frame_center(pid, parent_win, trigger_frame, delivery_mode="foreground")
        deadline = time.time() + (3.2 if attempt == 0 else 4.0)
        while time.time() < deadline:
            time.sleep(0.35)
            for w in list_jianying_windows(pid):
                wb = w.get("bounds") or {}
                w_w = wb.get("width", 0)
                w_h = wb.get("height", 0)
                if (
                    w["window_id"] not in known_onscreen_ids
                    and w.get("is_on_screen")
                    and w_h >= 40
                    and w_w >= 60
                    and (core.IS_WIN or (w.get("layer", 0) > 0 and w_w <= 600))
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

EXPORT_BACKENDS: dict[str, Any] = {}


def register_export_backend(name: str, handler: Any) -> None:
    """Register a pluggable export backend handler(args) -> int."""
    EXPORT_BACKENDS[str(name).strip().lower()] = handler


def _export_via_pyjianying_win(args: argparse.Namespace) -> int:
    """Windows-only fallback export via pyJianYingDraft.JianyingController (uiautomation)."""
    if not core.IS_WIN:
        raise UIError("--backend pyjianying is only available on Windows.")
    if not args.draft:
        raise UIError("--backend pyjianying requires --draft <name>.")

    out_dir = Path(args.output_dir).expanduser().resolve() if args.output_dir else Path.cwd()
    out_file = out_dir / f"{args.draft}.mp4"

    if getattr(args, "dry_run", False):
        return _emit(
            {
                "ok": True,
                "dry_run": True,
                "backend": "pyjianying",
                "draft": args.draft,
                "planned_output": str(out_file),
                "applied_res": args.res,
                "applied_fps": args.fps,
                "triggered_export": False,
            }
        )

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
    out_dir.mkdir(parents=True, exist_ok=True)
    _require_new_export_path(out_file, at="destination")
    t0 = time.time()
    staging_dir = Path(tempfile.mkdtemp(prefix=".jy-render-", dir=out_dir))
    render = staging_dir / out_file.name
    verified = published = False
    try:
        ctrl = JianyingController()
        ctrl.export_draft(
            args.draft,
            str(render),
            resolution=res_map.get((args.res or "").lower()),
            framerate=fps_map.get(str(args.fps or "")),
            timeout=args.timeout,
        )
        media_info = _verify_exported_mp4(
            render,
            started_at=t0,
            expected_res=args.res,
            expected_fps=args.fps,
        )
        verified = True
        _publish_new_export(render, out_file)
        published = True
        media_info["path"] = str(out_file)
    finally:
        if published or not verified:
            shutil.rmtree(staging_dir, ignore_errors=True)

    elapsed = round(time.time() - t0, 2)
    if args.quit_after:
        stop_jianying()
    return _emit(
        {
            "ok": True,
            "dry_run": False,
            "backend": "pyjianying",
            "elapsed_sec": elapsed,
            "applied_res": args.res,
            "applied_fps": args.fps,
            "output": media_info,
            "quit_after": bool(args.quit_after),
        }
    )

def cmd_export(args: argparse.Namespace) -> int:
    cmd_started_at = time.time()
    backend = str(getattr(args, "backend", "auto") or "auto").strip().lower()
    cua_available = bool(Path(core.CUA_BIN).exists() or shutil.which(core.CUA_BIN))
    if backend not in ("auto", "cua", "pyjianying") and backend in EXPORT_BACKENDS:
        return EXPORT_BACKENDS[backend](args)
    if backend == "pyjianying" or (backend == "auto" and core.IS_WIN and not cua_available):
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
    if args.res and ("ExportSharpnessInput" in obs_labels or not core.IS_WIN):
        res_target = RES_LABELS[args.res.lower()]
        res_obs = next((o for o in (exp_state.get("observations") or []) if o.get("label") == "ExportSharpnessInput"), None)
        if not res_obs:
            raise UIError("ExportSharpnessInput not found in Export dialog")
        cur_res = _read_combobox_current_value(exp_state, res_obs)
        if _combobox_value_matches(cur_res, res_target):
            applied_res = res_target
        else:
            applied_res = _select_combobox_popup_option(pid, exp_win, res_obs["frame"], res_target)
            exp_state = cua_call("get_window_state", {"pid": pid, "window_id": exp_win["window_id"], "tree_format": "elements", "include_screenshot": False})

    if args.fps and ("FrameRateInput" in obs_labels or not core.IS_WIN):
        fps_obs = next((o for o in (exp_state.get("observations") or []) if o.get("label") == "FrameRateInput"), None)
        if not fps_obs:
            raise UIError("FrameRateInput not found in Export dialog")
        cur_fps = _read_combobox_current_value(exp_state, fps_obs)
        if _combobox_value_matches(cur_fps, args.fps):
            applied_fps = args.fps
        else:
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
        if core.IS_WIN:
            # Windows JianYing 11.9+ Qt6Quick Export dialog: drive via local WinRT OCR + verified run-owned MP4 check
            st_exp, exp_items, _ = _win_ocr_window(pid, exp_win["window_id"])
            sh_e = int(st_exp.get("screenshot_height") or (exp_win.get("bounds") or {}).get("height") or 1438)
            sw_e = int(st_exp.get("screenshot_width") or (exp_win.get("bounds") or {}).get("width") or 1278)
            ok_ocr = next((it for it in exp_items if it["text"].strip() == "导出" and it["y"] > sh_e * 0.85), None)
            cancel_ocr = next((it for it in exp_items if it["text"].strip() == "取消" and it["y"] > sh_e * 0.85), None)
            if args.dry_run:
                if cancel_ocr and not args.keep_open:
                    cua_call("click", {"pid": pid, "window_id": exp_win["window_id"], "x": cancel_ocr["x"] + cancel_ocr["w"] // 2, "y": cancel_ocr["y"] + cancel_ocr["h"] // 2, "delivery_mode": "foreground"}, allow_fail=True)
                return _emit({"ok": True, "dry_run": True, "backend": "win_ocr", "dialog_title": exp_win.get("title"), "has_export_ok_btn": bool(ok_ocr), "triggered_export": False})
            cx = (ok_ocr["x"] + ok_ocr["w"] // 2) if ok_ocr else int(sw_e * 0.793)
            cy = (ok_ocr["y"] + ok_ocr["h"] // 2) if ok_ocr else int(sh_e * 0.962)
            draft_stem = (args.draft or (exp_win.get("title") or "").replace("导出-", "")).strip()
            ocr_target = _extract_win_ocr_export_path(exp_items)
            home = Path.home()
            search_dirs = [home / "Videos", home / "Desktop", home / "Documents"]
            if ocr_target is not None:
                search_dirs.insert(0, ocr_target.parent)
            if args.output_dir:
                search_dirs.append(Path(args.output_dir).expanduser())
            pre_snap = _snapshot_mp4_dirs(search_dirs)
            planned_ocr_dst = _planned_publish_path(ocr_target, args.output_dir)
            t0 = time.time()
            try:
                cua_call("click", {"pid": pid, "window_id": exp_win["window_id"], "x": cx, "y": cy, "delivery_mode": "foreground"})
                found_mp4: Path | None = None
                done_ocr = False
                done_polls = 0
                close_ocr = None
                deadline = time.time() + args.timeout
                transient_errs_win = 0
                while time.time() < deadline:
                    time.sleep(1.5)
                    try:
                        _, cur_items, _ = _win_ocr_window(pid, exp_win["window_id"])
                        transient_errs_win = 0
                    except UIError as exc:
                        if _is_transient_cua_error(exc) and transient_errs_win < 8:
                            transient_errs_win += 1
                            try:
                                ensure_cua_daemon()
                            except Exception:
                                pass
                            time.sleep(1.0)
                            continue
                        raise
                    texts = [it["text"] for it in cur_items]
                    found_mp4 = _find_new_win_export_mp4(
                        search_dirs,
                        pre_snap,
                        started_at=t0,
                        pre_render_since=cmd_started_at,
                        draft_stem=draft_stem,
                        ocr_target=ocr_target,
                    )
                    if any(k in t for t in texts for k in ("关闭", "已导出", "导出成功", "打开文件夹", "继续编辑")):
                        done_ocr = True
                        done_polls += 1
                        close_ocr = next((it for it in cur_items if it["text"].strip() in ("关闭", "取消") and it["y"] > sh_e * 0.80), None)
                        if found_mp4 and found_mp4.exists():
                            s1 = found_mp4.stat().st_size
                            time.sleep(0.8)
                            if found_mp4.exists() and found_mp4.stat().st_size == s1:
                                break
                        elif done_polls >= 4:
                            break
                elapsed = round(time.time() - t0, 2)
                if not done_ocr:
                    raise UIError(
                        f"Windows WinRT OCR export timed out after {args.timeout}s without completion signal (preserving previous output)."
                    )
                if not found_mp4 or not found_mp4.exists():
                    raise UIError(
                        f"Windows WinRT OCR export could not verify an output MP4 belonging to {draft_stem!r} within {args.timeout}s."
                    )
                media_info = _verify_exported_mp4(
                    found_mp4,
                    started_at=t0,
                    pre_render_since=cmd_started_at,
                    expected_res=args.res,
                    expected_fps=args.fps,
                )
                if found_mp4.resolve() != ocr_target.resolve():
                    raise UIError(f"Detected export did not match its verified target; file left in place: {found_mp4}")
                final_path = _publish_new_export(found_mp4, planned_ocr_dst)
                media_info["path"] = str(final_path)
            except Exception:
                # Never unlink a user file or an unverified render on failure.
                raise
            if args.close_after and close_ocr:
                cua_call("click", {"pid": pid, "window_id": exp_win["window_id"], "x": close_ocr["x"] + close_ocr["w"] // 2, "y": close_ocr["y"] + close_ocr["h"] // 2, "delivery_mode": "foreground"}, allow_fail=True)
                time.sleep(0.4)
            if args.quit_after:
                stop_jianying()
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

    # Refuse before clicking Export if either path exists or cannot be checked.
    planned_dst = _planned_publish_path(detected_out, args.output_dir)
    t0 = time.time()
    done_close_btn = None
    handled_confirm_wids: set[int] = set()
    try:
        click_frame_center(pid, exp_win, ok_btn["frame"], delivery_mode="background")

        deadline = time.time() + args.timeout
        transient_errs = 0
        while time.time() < deadline:
            time.sleep(1.0)
            # Auto-confirm JianYing's "当前有任务执行中 -> 继续导出" modal (triggered after enabling AI Super-Resolution)
            try:
                cur_wins = list_jianying_windows(pid)
                transient_errs = 0
            except UIError as exc:
                if _is_transient_cua_error(exc) and transient_errs < 8:
                    transient_errs += 1
                    try:
                        ensure_cua_daemon()
                    except Exception:
                        pass
                    time.sleep(1.0)
                    continue
                raise
            for w_pop in cur_wins:
                pwid = int(w_pop.get("window_id") or 0)
                if not pwid or pwid == exp_win["window_id"] or pwid in handled_confirm_wids:
                    continue
                pb = w_pop.get("bounds") or {}
                pw, ph = float(pb.get("width") or 0), float(pb.get("height") or 0)
                ptitle = (w_pop.get("title") or "").strip()
                if int(w_pop.get("layer") or 0) >= 8 and not ptitle and 260 <= pw <= 520 and 100 <= ph <= 240:
                    pst = cua_call(
                        "get_window_state",
                        {"pid": pid, "window_id": pwid, "tree_format": "elements", "include_screenshot": False},
                        allow_fail=True,
                    )
                    pels = pst.get("elements") or []
                    pobs = pst.get("observations") or []
                    all_txt = " ".join(str(x.get("label") or x.get("title") or x.get("value") or "") for x in (pels + pobs))
                    cont_btn = next(
                        (
                            e for e in pels
                            if any(k in str(e.get("label") or e.get("title") or "") for k in ("继续导出", "仍然导出", "confirm", "Confirm", "OkBtn"))
                        ),
                        None,
                    )
                    if cont_btn and cont_btn.get("frame"):
                        click_frame_center(pid, w_pop, cont_btn["frame"], delivery_mode="foreground")
                        handled_confirm_wids.add(pwid)
                        time.sleep(0.6)
                    elif ("继续导出" in all_txt or "任务执行中" in all_txt) or (not pels and 310 <= pw <= 420 and 120 <= ph <= 185):
                        # Fallback to bottom-right cyan "继续导出" button on Qt modal without exposed AX labels
                        cx_rel = round(pw * 0.85, 1)
                        cy_rel = round(ph * 0.81, 1)
                        cua_call(
                            "click",
                            {"pid": pid, "window_id": pwid, "x": cx_rel, "y": cy_rel, "delivery_mode": "foreground"},
                            allow_fail=True,
                        )
                        handled_confirm_wids.add(pwid)
                        time.sleep(0.6)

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
        if not done_close_btn:
            raise UIError(
                f"Export timed out after {args.timeout}s without completion dialog (preserving any previous output)."
            )
        media_info = _verify_exported_mp4(
            detected_out,
            started_at=t0,
            pre_render_since=cmd_started_at,
            expected_res=args.res,
            expected_fps=args.fps,
        )
        final_path = _publish_new_export(detected_out, planned_dst)
        media_info["path"] = str(final_path)
    except Exception:
        # Keep the render and destination intact if attribution or publication fails.
        raise

    if args.close_after and done_close_btn:
        wins_live = list_jianying_windows(pid)
        ew_live = next((w for w in wins_live if w["window_id"] == exp_win["window_id"]), exp_win)
        click_frame_center(pid, ew_live, done_close_btn["frame"], delivery_mode="foreground")
        time.sleep(0.5)

    if args.quit_after:
        stop_jianying()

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
