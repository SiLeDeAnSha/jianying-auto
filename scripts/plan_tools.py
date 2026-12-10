#!/usr/bin/env python3
"""Single-shot hot-swap & alternative-clip recommender for jianying-auto plan.json (macOS & Windows).

Enables 1-command shot replacement when a reviewer/leader rejects one clip ("replace the shot at 10s")
while preserving timeline duration, transitions, color profile, BGM, and subtitles intact.

Subcommands:
  list-shots            List indexed video shots with timeline start/end seconds and attributes.
  replace-shot          Hot-swap one shot by --index or --at <sec>, verify duration, and optionally rebuild draft.
  suggest-alternatives  Rank unused footage candidates matching duration/format + optional contact-sheet PNG.
"""
from __future__ import annotations

import argparse
import json
from fractions import Fraction
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from typing import Any

IS_WIN = sys.platform == "win32"

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

if __package__:
    from .jy_core import fs_atomic
else:
    from jy_core import fs_atomic


def _emit(payload: dict[str, Any], code: int = 0) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


def _load_plan(path_str: str) -> tuple[Path, dict[str, Any]]:
    p = Path(path_str).expanduser().resolve()
    if not p.exists():
        raise FileNotFoundError(f"Plan file not found: {p}")
    return p, json.loads(p.read_text(encoding="utf-8-sig"))


def _resolve_media_path(src: str, media_map: dict[str, str], media_root: Path | None) -> Path:
    raw = media_map.get(src, src)
    p = Path(raw).expanduser()
    if not p.is_absolute() and media_root is not None:
        p = media_root / p
    return p.resolve()


def _find_video_track(plan: dict[str, Any], track_name: str | None) -> dict[str, Any]:
    vtracks = [t for t in (plan.get("tracks") or []) if str(t.get("type") or "").lower() == "video"]
    if not vtracks:
        raise ValueError("Plan contains no video tracks.")
    if not track_name:
        return vtracks[0]
    for t in vtracks:
        if str(t.get("name") or "").lower() == track_name.lower():
            return t
    avail = [t.get("name") for t in vtracks]
    raise ValueError(f"Video track {track_name!r} not found (available: {avail}).")


def _compute_shots(track: dict[str, Any], plan: dict[str, Any], *, exact: bool = False) -> list[dict[str, Any]]:
    from build_from_plan import _compute_seg_timing, _to_us

    def seconds(us: int) -> float:
        value = us / 1_000_000
        return value if exact else round(value, 3)

    media_root = Path(plan["media_root"]).expanduser().resolve() if plan.get("media_root") else None
    media_map = {str(k): str(v) for k, v in (plan.get("media") or {}).items()}
    shots: list[dict[str, Any]] = []
    cursor = 0.0
    for idx, seg in enumerate(track.get("segments") or []):
        start, duration = _compute_seg_timing(seg, cursor, f"video segment #{idx}")
        if not all(math.isfinite(v) for v in (start, duration)):
            raise ValueError(f"Video segment #{idx} timing is not finite.")
        start_us, dur_us = _to_us(start), _to_us(duration)
        if dur_us <= 0:
            raise ValueError(f"Video segment #{idx} has zero duration at builder precision.")
        end_us = start_us + dur_us
        cursor = end_us / 1_000_000
        src_raw = str(seg.get("src") or "")
        resolved = _resolve_media_path(src_raw, media_map, media_root) if src_raw else None
        shots.append(
            {
                "index": idx,
                "start_sec": seconds(start_us),
                "end_sec": seconds(end_us),
                "duration_sec": seconds(dur_us),
                "src": src_raw,
                "resolved_path": str(resolved) if resolved else None,
                "file_name": resolved.name if resolved else None,
                "src_start_sec": float(seg.get("src_start", 0.0)),
                "speed": float(seg.get("speed", 1.0)),
                "volume": float(seg.get("volume", 1.0)),
                "color_profile": seg.get("color_profile"),
                "transition": seg.get("transition"),
                "leader": seg.get("leader"),
            }
        )
    return shots


def _pick_target_index(shots: list[dict[str, Any]], index: int | None, at_sec: float | None) -> int:
    if not shots:
        raise ValueError("Target video track contains no shots.")
    if index is not None:
        if index < 0 or index >= len(shots):
            raise IndexError(f"Shot --index {index} out of range (0..{len(shots) - 1}).")
        return index
    if at_sec is not None:
        t = float(at_sec)
        if not math.isfinite(t) or t < 0:
            raise ValueError("--at must be a finite, nonnegative timeline timestamp.")
        for s in shots:
            if s["start_sec"] <= t < s["end_sec"]:
                return s["index"]
        raise ValueError(f"No video shot covers timestamp --at {t}s (timeline ends at {shots[-1]['end_sec']}s).")
    raise ValueError("Specify either --index <N> or --at <seconds> to target a shot.")


def cmd_list_shots(args: argparse.Namespace) -> int:
    plan_path, plan = _load_plan(args.plan)
    track = _find_video_track(plan, args.track)
    shots = _compute_shots(track, plan)
    payload = {
        "ok": True,
        "plan": str(plan_path),
        "draft_name": plan.get("draft_name"),
        "track": track.get("name"),
        "shot_count": len(shots),
        "shots": shots,
    }
    if args.json:
        return _emit(payload)
    print(f"Plan: {plan_path.name} | Track: {track.get('name')} ({len(shots)} shots)")
    for s in shots:
        tr = s["transition"]
        tr_s = tr.get("name") if isinstance(tr, dict) else (tr or "-")
        print(
            f"  #{s['index']:02d}  {s['start_sec']:5.2f}s–{s['end_sec']:5.2f}s ({s['duration_sec']:.2f}s) | "
            f"src={s['src']} (in={s['src_start_sec']:.2f}s, {s['speed']}x) | "
            f"color={s['color_profile'] or '-'} | trans={tr_s}"
        )
    return 0


def _replacement_duration_us(path: Path, ffprobe: str, *, is_image: bool) -> int:
    """Read the video duration, not a potentially longer audio/container duration."""
    proc = subprocess.run(
        [ffprobe, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if proc.returncode:
        raise ValueError(f"Failed to probe replacement clip {path.name}: {proc.stderr.strip()}")
    probe = json.loads(proc.stdout)
    streams = probe.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if video is None or (video.get("disposition") or {}).get("attached_pic"):
        raise ValueError(f"Replacement {path.name} has no primary video or image stream.")
    if is_image:
        return 0

    candidates: list[Fraction] = []
    try:
        candidates.append(Fraction(str(video["duration_ts"])) * Fraction(str(video["time_base"])))
    except (KeyError, ValueError, ZeroDivisionError):
        pass
    try:
        candidates.append(Fraction(str(video["duration"])))
    except (KeyError, ValueError, ZeroDivisionError):
        pass
    for key, val in (video.get("tags") or {}).items():
        if key.upper() != "DURATION":
            continue
        try:
            hh, mm, ss = str(val).split(":")
            candidates.append(3600 * Fraction(hh) + 60 * Fraction(mm) + Fraction(ss))
        except (TypeError, ValueError, ZeroDivisionError):
            pass
    duration = next((d for d in candidates if d > 0), None)
    # A bare video stream may not advertise its own duration. Only fall back to
    # the container when no other timed stream can extend it.
    if duration is None and len(streams) == 1:
        try:
            duration = Fraction(str((probe.get("format") or {})["duration"]))
        except (KeyError, ValueError, ZeroDivisionError):
            pass
    result = int(duration * 1_000_000) if duration is not None else 0
    if result <= 0:
        raise ValueError(f"Could not verify video duration for replacement {path.name}.")
    return result


def _pin_moved_plan_references(plan: dict[str, Any], source_parent: Path, media_root: Path | None) -> None:
    """Pin references the builder resolves relative to the plan, not its process cwd."""
    from build_from_plan import _resolve_aux_file

    def pin(value: Any) -> Any:
        if isinstance(value, str) and value.strip() and not Path(value.strip()).expanduser().is_absolute():
            return str(_resolve_aux_file(value.strip(), source_parent, media_root))
        return value

    if plan.get("leaders_file"):
        plan["leaders_file"] = pin(plan["leaders_file"])
    for field in ("catalog", "catalog_path"):
        catalog = plan.get(field)
        if isinstance(catalog, str) and catalog.strip():
            plan[field] = str((source_parent / Path(catalog).expanduser()).resolve())
    rules = plan.get("subtitle_rules")
    if isinstance(rules, dict) and "glossary" in rules:
        glossary = rules["glossary"]
        rules["glossary"] = [pin(v) for v in glossary] if isinstance(glossary, list) else pin(glossary)
    cards = plan.get("lower_third")
    for card in cards if isinstance(cards, list) else [cards]:
        if isinstance(card, dict) and "font_path" in card:
            card["font_path"] = pin(card["font_path"])


def _plan_fingerprint(path: Path) -> tuple[int, int, int, int] | None:
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"Plan destination is not a regular file: {path}")
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns


def _next_draft_name(name: Any) -> str:
    """Use a version prefix for a newly generated draft, without appending stylistic suffixes."""
    title = str(name or "").strip() or "draft"
    prefix = re.match(r"^v([0-9]+)_", title, flags=re.IGNORECASE)
    if prefix is not None:
        version = int(prefix[1]) + 1
        title = title[prefix.end():].strip() or "draft"
        return f"v{version}_{title}"
    return f"v2_{title}"


def cmd_replace_shot(args: argparse.Namespace) -> int:
    import media_tools

    original_id = _plan_fingerprint(Path(args.plan).expanduser().resolve())
    plan_path, plan = _load_plan(args.plan)
    track = _find_video_track(plan, args.track)
    shots = _compute_shots(track, plan, exact=True)
    target_idx = _pick_target_index(shots, args.index, args.at)
    old_shot = shots[target_idx]
    seg = track["segments"][target_idx]

    media_root = Path(plan["media_root"]).expanduser().resolve() if plan.get("media_root") else None
    media_map = {str(k): str(v) for k, v in (plan.get("media") or {}).items()}

    new_src_key = args.new_src.strip()
    new_path = _resolve_media_path(new_src_key, media_map, media_root)
    if not new_path.is_file():
        return _emit({"ok": False, "error": f"Replacement media file not found: {new_path}"}, code=1)

    timeline_start_us = round(old_shot["start_sec"] * 1_000_000)
    dur_s = old_shot["duration_sec"]
    dur_us = round(dur_s * 1_000_000)
    speed = float(args.speed) if args.speed is not None else float(seg.get("speed", 1.0))
    requested_start = float(args.src_start) if args.src_start is not None else 0.0
    if not math.isfinite(speed) or speed <= 0:
        raise ValueError("Replacement speed must be finite and > 0.")
    if not math.isfinite(requested_start) or requested_start < 0:
        raise ValueError("Replacement source start must be finite and >= 0.")
    if not math.isfinite(dur_us * speed) or not math.isfinite(requested_start * 1_000_000):
        raise ValueError("Replacement speed or source start exceeds supported timing range.")

    is_image = new_path.suffix.lower() in media_tools.IMAGE_EXTS
    file_us = _replacement_duration_us(new_path, media_tools._find_binary("ffprobe"), is_image=is_image)
    if is_image:
        if requested_start != 0:
            raise ValueError("A still image has no source trim; omit --src-start or set it to 0.")
        new_src_start = 0.0
    else:
        # Match the builder's material limit too, which can be more conservative
        # than ffprobe on sub-millisecond frame boundaries.
        try:
            from pyJianYingDraft import VideoMaterial
        except ImportError:
            pass
        else:
            material_us = int(VideoMaterial(str(new_path)).duration)
            if material_us > 0:
                file_us = min(file_us, material_us)
        start_us = round(requested_start * 1_000_000)
        available_us = file_us - start_us
        needed_us = round(dur_us * speed)
        if needed_us > available_us and args.auto_fit_speed and available_us > 0:
            min_speed = .25
            # Round down, never up past the available source. If the shortest
            # allowed speed still does not fit, do not stage or write anything.
            fit_speed = (available_us * 1000 // dur_us) / 1000
            speed = min(speed, max(min_speed, fit_speed))
            needed_us = max((dur_us + 3) // 4, round(dur_us * speed))
        if available_us <= 0 or not 0 < needed_us <= available_us:
            autofit = " Automatic fitting does not go below 0.25x." if args.auto_fit_speed else " Try --auto-fit-speed, a lower --speed, or an earlier --src-start."
            raise ValueError(
                f"Replacement clip {new_path.name} has too little source after {requested_start:.6f}s "
                f"({max(0, available_us) / 1_000_000:.6f}s available, "
                f"{needed_us / 1_000_000:.6f}s needed for {dur_s:.6f}s at {speed:.6g}x)."
                + autofit
            )
        if args.src_start is None:
            start_us = min(1_000_000, (file_us - needed_us) // 4)
        new_src_start = start_us / 1_000_000
        # VideoSegment recalculates target duration from source duration / speed.
        # Represent the speed as the exact ratio of the chosen integer time ranges.
        speed = needed_us / dur_us

    # Register replacement in plan['media'] safely without clobbering an alias shared by other segments
    if args.alias:
        alias_key = str(args.alias).strip()
        if alias_key in media_map:
            existing_path = _resolve_media_path(alias_key, media_map, media_root)
            other_refs = 0
            for t in plan.get("tracks") or []:
                for s_item in t.get("segments") or []:
                    if s_item is seg:
                        continue
                    if str(s_item.get("src") or "").strip() == alias_key:
                        other_refs += 1
            if other_refs > 0 and existing_path.resolve() != new_path.resolve():
                return _emit(
                    {
                        "ok": False,
                        "error": (
                            f"Alias {alias_key!r} is shared by {other_refs} other segment(s) "
                            f"(currently mapped to {existing_path}); refusing to overwrite shared alias. "
                            "Choose a distinct --alias or omit --alias."
                        ),
                    },
                    code=1,
                )
        plan.setdefault("media", {})[alias_key] = str(new_path)
        seg["src"] = alias_key
    elif new_src_key not in media_map:
        seg["src"] = str(new_path)
    else:
        seg["src"] = new_src_key

    old_path = old_shot["resolved_path"]
    if old_path is None or Path(old_path) != new_path:
        # Provenance and an exception for replaying the old source must not
        # be inherited by a replacement from a different source file.
        for field in ("source_id", "raw_path", "source_offset_sec", "allow_reuse"):
            seg.pop(field, None)
    seg["src_start"] = new_src_start
    if speed != 1.0 or "speed" in seg:
        seg["speed"] = speed
    if args.color_profile is not None:
        seg["color_profile"] = args.color_profile
    if args.volume is not None:
        seg["volume"] = float(args.volume)
    if args.reset_clip:
        seg.pop("clip", None)
        seg.pop("zoom", None)

    if args.new_draft_name:
        plan["draft_name"] = args.new_draft_name
    elif args.build and not args.allow_replace:
        plan["draft_name"] = _next_draft_name(plan.get("draft_name"))

    out_plan_path = Path(args.output).expanduser().resolve() if args.output else plan_path
    if out_plan_path.parent != plan_path.parent:
        _pin_moved_plan_references(plan, plan_path.parent, media_root)
    expected_destination = original_id if out_plan_path == plan_path else _plan_fingerprint(out_plan_path)
    if _plan_fingerprint(plan_path) != original_id:
        raise RuntimeError(f"Input plan changed while checking replacement; not modifying {plan_path}")
    payload = json.dumps(plan, ensure_ascii=False, indent=2, allow_nan=False)
    out_plan_path.parent.mkdir(parents=True, exist_ok=True)

    result: dict[str, Any] = {
        "ok": True,
        "plan_written": None,
        "draft_name": plan.get("draft_name"),
        "track": track.get("name"),
        "replaced_index": target_idx,
        "time_range_sec": [timeline_start_us / 1_000_000, (timeline_start_us + dur_us) / 1_000_000],
        "duration_sec": dur_s,
        "old_src": old_shot["src"],
        "old_file": old_shot["file_name"],
        "new_src": seg["src"],
        "new_file": new_path.name,
        "new_src_start_sec": new_src_start,
        "speed": speed,
        "preserved": {
            "transition": seg.get("transition"),
            "color_profile": seg.get("color_profile"),
            "zoom": seg.get("zoom"),
        },
    }

    with fs_atomic.staged_text(out_plan_path, payload, prefix=".plan_swap_", suffix=".json",
                               newline="\n", sync=True) as staged:
        if args.build:
            builder = SCRIPTS_DIR / "build_from_plan.py"
            cmd = [sys.executable, str(builder), "--plan", str(staged)]
            if args.root:
                cmd += ["--root", args.root]
            if args.allow_replace:
                cmd.append("--allow-replace")
            proc = subprocess.run(
                cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                env={**os.environ, "PYTHONUTF8": "1"},
            )
            try:
                built = json.loads(proc.stdout)
                if not isinstance(built, dict):
                    raise ValueError("Expected builder result object")
            except ValueError:
                built = {"ok": False, "raw": (proc.stdout or proc.stderr).strip()}
            result["build"] = built
            if proc.returncode or built.get("ok") is not True:
                result["ok"] = False
                result["error"] = built.get("error") or "Draft build did not succeed; original and destination plans were left unchanged."
                return _emit(result, code=1)
        if _plan_fingerprint(out_plan_path) != expected_destination:
            raise RuntimeError(f"Plan destination changed while building; not overwriting {out_plan_path}")
        if expected_destination is not None and not IS_WIN:
            os.chmod(staged, stat.S_IMODE(out_plan_path.stat().st_mode))
        fs_atomic.publish_staged_file(staged, out_plan_path)
        result["plan_written"] = str(out_plan_path)
        return _emit(result)


def _suggestion_catalog(
    plan_path: Path, plan: dict[str, Any], override: str | None, media_root: Path | None,
) -> tuple[dict[str, str], list[str]]:
    """Index groups by full path only, never by a potentially repeated basename."""
    configured = override or plan.get("catalog") or plan.get("catalog_path")
    if configured:
        path = Path(configured).expanduser()
        catalog_path = path.resolve() if override else (plan_path.parent / path).resolve()
    else:
        locations = [plan_path.parent / "catalog.json"]
        if media_root is not None:
            locations.append(media_root / "catalog.json")
        catalog_path = next((candidate for candidate in locations if candidate.is_file()), None)
        if catalog_path is None:
            return {}, []

    try:
        catalog = json.loads(catalog_path.read_text(encoding="utf-8-sig"))
        rows = catalog.get("clips") if isinstance(catalog, dict) else None
        if not isinstance(rows, list):
            raise ValueError(f"Expected a clips list in catalog: {catalog_path}")
    except (OSError, ValueError):
        if configured:
            raise
        # An unrelated or stale default catalog must not break legacy, ungrouped plans.
        return {}, []

    paths: dict[str, str] = {}
    groups: dict[str, set[str]] = {}
    for clip in rows:
        if not isinstance(clip, dict):
            continue
        raw = clip.get("path") or clip.get("abs_path")
        if not isinstance(raw, str) or not raw.strip():
            continue
        full_path = str((catalog_path.parent / Path(raw).expanduser()).resolve())
        key = os.path.normcase(full_path)
        paths[key] = full_path
        group = clip.get("group")
        if isinstance(group, str) and group.strip():
            groups.setdefault(key, set()).add(group.strip())

    # Conflicting duplicate rows are unknown, not an arbitrary cross-group assignment.
    return {key: next(iter(values)) for key, values in groups.items() if len(values) == 1}, sorted(paths.values())


def cmd_suggest_alternatives(args: argparse.Namespace) -> int:
    import media_tools
    from decision_screener import slowmo_hint

    plan_path, plan = _load_plan(args.plan)
    track = _find_video_track(plan, args.track)
    shots = _compute_shots(track, plan, exact=True)
    target_idx = _pick_target_index(shots, args.index, args.at)
    target = shots[target_idx]

    needed_dur = round(target["duration_sec"] * target["speed"], 3)
    target_w = int(plan.get("width", 1920))
    target_h = int(plan.get("height", 1080))
    target_landscape = target_w >= target_h

    # Track all currently used video paths across all tracks
    media_root = Path(plan["media_root"]).expanduser().resolve() if plan.get("media_root") else None
    media_map = {str(k): str(v) for k, v in (plan.get("media") or {}).items()}
    used_paths: set[str] = set()
    for t in plan.get("tracks") or []:
        if str(t.get("type") or "").lower() != "video":
            continue
        for s in t.get("segments") or []:
            if s.get("src"):
                used_paths.add(str(_resolve_media_path(str(s["src"]), media_map, media_root)))

    current_resolved = target["resolved_path"]
    catalog_arg = getattr(args, "catalog", None)
    catalog_groups, catalog_files = _suggestion_catalog(plan_path, plan, catalog_arg, media_root)
    requested_group = getattr(args, "group", None)
    plan_group = track["segments"][target_idx].get("group")
    target_group = (requested_group if requested_group is not None else
                    plan_group or catalog_groups.get(os.path.normcase(current_resolved or "")))
    if target_group is not None and (not isinstance(target_group, str) or not target_group.strip()):
        raise ValueError("Target group must be a nonempty string.")
    if target_group:
        target_group = target_group.strip()
        target["group"] = target_group
    allow_cross_group = bool(getattr(args, "allow_cross_group", False))

    pool_inputs = args.pool or ([str(media_root)] if media_root else catalog_files)
    if not pool_inputs:
        return _emit({"ok": False, "error": "Specify --pool <footage_dir>, --catalog, or set media_root in plan.json."}, code=1)

    ffprobe_bin = media_tools._find_binary("ffprobe")
    pool_files = media_tools._collect_inputs(pool_inputs, media_tools.VIDEO_EXTS, recursive=not args.no_recursive)

    candidates: list[dict[str, Any]] = []
    for fp in pool_files:
        fp_str = str(fp)
        if fp_str == current_resolved:
            continue
        candidate_group = catalog_groups.get(os.path.normcase(fp_str))
        if target_group and not allow_cross_group and candidate_group != target_group:
            continue
        meta = media_tools.probe_file(fp, ffprobe_bin)
        if not meta.get("ok") or not meta.get("has_video"):
            continue
        dur = float(meta.get("duration_sec") or 0.0)
        slowmo = slowmo_hint(meta.get("fps"), plan.get("fps", 30))
        prefer_slowmo = getattr(args, "prefer_slowmo", False)
        # Never retime audible interview audio or override a deliberate retime in the plan.
        use_slowmo = prefer_slowmo and slowmo["can_slowmo"] and target["volume"] <= 0 and target["speed"] == 1.0
        candidate_speed = slowmo["suggested_slowmo_speed"] if use_slowmo else target["speed"]
        need = target["duration_sec"] * candidate_speed
        if dur < need + 0.05:
            continue
        is_used = fp_str in used_paths
        if is_used and not args.include_used:
            continue
        w = int(meta.get("width") or 0)
        h = int(meta.get("height") or 0)
        same_orient = (w >= h) == target_landscape
        # Rank score: unused (+100), same orientation (+40), higher resolution (+10), healthy duration headroom (+15)
        score = 0.0
        if not is_used:
            score += 100.0
        if same_orient:
            score += 40.0
        if w >= target_w and h >= target_h:
            score += 15.0
        headroom = dur - need
        score += min(20.0, headroom * 2.0) + (6.0 if use_slowmo else 0.0)

        rec_start = round(min(1.0, max(0.0, headroom * 0.25)), 2)
        candidates.append(
            {
                "score": round(score, 1),
                "unused": not is_used,
                **({"group": candidate_group} if candidate_group or target_group else {}),
                "file": fp.name,
                "path": fp_str,
                "duration_sec": dur,
                "resolution": f"{w}x{h}",
                "fps": meta.get("fps", 0.0),
                **slowmo,
                "recommended_playback_speed": candidate_speed,
                "required_src_duration_sec": round(need, 3),
                "recommended_src_start_sec": rec_start,
                "replace_cmd": (
                    f"python scripts/plan_tools.py replace-shot --plan \"{plan_path}\" "
                    f"--index {target_idx} --new-src \"{fp_str}\" --src-start {rec_start}"
                    + (f" --speed {candidate_speed}" if use_slowmo else "") + " --build"
                ),
            }
        )

    candidates.sort(key=lambda c: (bool(target_group and c.get("group") != target_group), -c["score"], c["file"]))
    top_n = candidates[: max(1, args.top)]

    cs_out = None
    if args.contact_sheet and top_n:
        cs_path = Path(args.contact_sheet).expanduser().resolve()
        cmd = [
            sys.executable,
            str(SCRIPTS_DIR / "media_tools.py"),
            "contact-sheet",
            *[c["path"] for c in top_n],
            "-o",
            str(cs_path),
            "--mode",
            "folder",
            "--cols",
            str(min(len(top_n), 3)),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode == 0 and cs_path.exists():
            cs_out = str(cs_path)

    return _emit(
        {
            "ok": True,
            "plan": str(plan_path),
            "target_shot": target,
            "required_src_duration_sec": needed_dur,
            "pool_scanned": len(pool_files),
            "eligible_count": len(candidates),
            "candidates": top_n,
            "contact_sheet": cs_out,
        }
    )


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Single-shot hot-swap & alternative-clip CLI for jianying-auto plan.json.")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_ls = sub.add_parser("list-shots", help="List indexed video shots with timeline start/end seconds.")
    p_ls.add_argument("--plan", required=True, help="Path to plan.json.")
    p_ls.add_argument("--track", help="Optional video track name (default: first video track).")
    p_ls.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_ls.set_defaults(func=cmd_list_shots)

    p_rp = sub.add_parser("replace-shot", help="Hot-swap one shot by --index or --at <sec> while preserving timing/transitions/subtitles.")
    p_rp.add_argument("--plan", required=True, help="Path to plan.json.")
    p_rp.add_argument("--track", help="Optional video track name (default: first video track).")
    p_rp.add_argument("--index", type=int, default=None, help="0-based shot index on the track.")
    p_rp.add_argument("--at", type=float, default=None, help="Timeline timestamp in seconds (e.g. 10.5).")
    p_rp.add_argument("--new-src", required=True, help="Replacement media alias or file path.")
    p_rp.add_argument("--alias", help="Optional alias key to register under plan['media'].")
    p_rp.add_argument("--src-start", type=float, default=None, help="Optional source trim start seconds (default: smart auto).")
    p_rp.add_argument("--speed", type=float, default=None, help="Optional speed override.")
    p_rp.add_argument("--auto-fit-speed", action="store_true", help="Slow down a short replacement if it fits at 0.25x or faster.")
    p_rp.add_argument("--color-profile", default=None, help="Optional replacement color_profile key.")
    p_rp.add_argument("--volume", type=float, default=None, help="Optional replacement clip volume.")
    p_rp.add_argument("--reset-clip", action="store_true", help="Clear previous crop/scale/zoom keyframes on the replaced shot.")
    p_rp.add_argument("-o", "--output", help="Write updated plan to a new JSON path (default: overwrite input plan).")
    p_rp.add_argument("--new-draft-name", help="Explicit draft_name; overrides the automatic v<N>_ prefix increment on a new build.")
    p_rp.add_argument("--build", action="store_true", help="Immediately invoke build_from_plan.py after replacing.")
    p_rp.add_argument("--root", help="Optional draft root passed through to build_from_plan.py.")
    p_rp.add_argument("--allow-replace", action="store_true", help="Allow build_from_plan.py to replace existing draft folder.")
    p_rp.set_defaults(func=cmd_replace_shot)

    p_sg = sub.add_parser("suggest-alternatives", help="Suggest unused footage candidates for replacing a specific shot.")
    p_sg.add_argument("--plan", required=True, help="Path to plan.json.")
    p_sg.add_argument("--track", help="Optional video track name (default: first video track).")
    p_sg.add_argument("--index", type=int, default=None, help="0-based shot index on the track.")
    p_sg.add_argument("--at", type=float, default=None, help="Timeline timestamp in seconds.")
    p_sg.add_argument("--pool", action="append", default=[], help="Footage directory or file(s) to search (default: plan.media_root).")
    p_sg.add_argument("--catalog", help="Catalog containing candidate groups; defaults to plan catalog or adjacent catalog.json.")
    p_sg.add_argument("--group", help="Override the target shot's course/person group.")
    p_sg.add_argument("--allow-cross-group", action="store_true",
                      help="Also accept ungrouped or other-group candidates, ranked after eligible same-group clips.")
    p_sg.add_argument("--top", type=int, default=5, help="Max candidate recommendations (default: 5).")
    p_sg.add_argument("--prefer-slowmo", action="store_true", help="Recommend ~0.6x playback on eligible high-FPS replacements for muted, unretimed B-roll.")
    p_sg.add_argument("--include-used", action="store_true", help="Also include clips already used elsewhere in the timeline.")
    p_sg.add_argument("--contact-sheet", help="Optional PNG path to render a side-by-side contact sheet of top candidates.")
    p_sg.add_argument("--no-recursive", action="store_true")
    p_sg.set_defaults(func=cmd_suggest_alternatives)

    return p


def main() -> int:
    if IS_WIN and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    parser = build_parser()
    args = parser.parse_args()
    try:
        return args.func(args)
    except Exception as exc:
        return _emit({"ok": False, "error": str(exc)}, code=1)


if __name__ == "__main__":
    raise SystemExit(main())
