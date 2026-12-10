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
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

IS_WIN = sys.platform == "win32"

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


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


def _compute_shots(track: dict[str, Any], plan: dict[str, Any]) -> list[dict[str, Any]]:
    media_root = Path(plan["media_root"]).expanduser().resolve() if plan.get("media_root") else None
    media_map = {str(k): str(v) for k, v in (plan.get("media") or {}).items()}
    shots: list[dict[str, Any]] = []
    cursor = 0.0
    for idx, seg in enumerate(track.get("segments") or []):
        start_s = float(seg["start"]) if seg.get("start") is not None else cursor
        if seg.get("duration") is not None:
            dur_s = float(seg["duration"])
        elif seg.get("end") is not None:
            dur_s = float(seg["end"]) - start_s
        else:
            raise ValueError(f"Segment #{idx} missing duration/end.")
        end_s = start_s + dur_s
        cursor = end_s
        src_raw = str(seg.get("src") or "")
        resolved = _resolve_media_path(src_raw, media_map, media_root) if src_raw else None
        shots.append(
            {
                "index": idx,
                "start_sec": round(start_s, 3),
                "end_sec": round(end_s, 3),
                "duration_sec": round(dur_s, 3),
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
    if index is not None:
        if index < 0 or index >= len(shots):
            raise IndexError(f"Shot --index {index} out of range (0..{len(shots) - 1}).")
        return index
    if at_sec is not None:
        t = float(at_sec)
        for s in shots:
            if s["start_sec"] - 1e-6 <= t < s["end_sec"] + 1e-6:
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


def cmd_replace_shot(args: argparse.Namespace) -> int:
    import media_tools

    plan_path, plan = _load_plan(args.plan)
    track = _find_video_track(plan, args.track)
    shots = _compute_shots(track, plan)
    target_idx = _pick_target_index(shots, args.index, args.at)
    old_shot = shots[target_idx]
    seg = track["segments"][target_idx]

    media_root = Path(plan["media_root"]).expanduser().resolve() if plan.get("media_root") else None
    media_map = {str(k): str(v) for k, v in (plan.get("media") or {}).items()}

    new_src_key = args.new_src.strip()
    new_path = _resolve_media_path(new_src_key, media_map, media_root)
    if not new_path.exists():
        return _emit({"ok": False, "error": f"Replacement media file not found: {new_path}"}, code=1)

    ffprobe_bin = media_tools._find_binary("ffprobe")
    meta = media_tools.probe_file(new_path, ffprobe_bin)
    if not meta.get("ok"):
        return _emit({"ok": False, "error": f"Failed to probe replacement clip: {meta.get('error')}"}, code=1)

    file_dur = float(meta.get("duration_sec") or 0.0)
    dur_s = old_shot["duration_sec"]
    speed = float(args.speed) if args.speed is not None else float(seg.get("speed", 1.0))
    needed_src_dur = dur_s * speed

    is_image = new_path.suffix.lower() in media_tools.IMAGE_EXTS
    if not is_image and file_dur > 0:
        if needed_src_dur > file_dur + 0.02:
            if args.auto_fit_speed:
                speed = max(0.25, round((file_dur - 0.05) / max(0.1, dur_s), 3))
                needed_src_dur = dur_s * speed
            else:
                return _emit(
                    {
                        "ok": False,
                        "error": (
                            f"Replacement clip {new_path.name} ({file_dur:.2f}s) is shorter than required "
                            f"{needed_src_dur:.2f}s (shot {dur_s:.2f}s @ {speed}x). "
                            "Pick a longer clip or pass --auto-fit-speed / lower --speed."
                        ),
                    },
                    code=1,
                )
        if args.src_start is not None:
            new_src_start = float(args.src_start)
        else:
            headroom = max(0.0, file_dur - needed_src_dur)
            new_src_start = round(min(1.0, headroom * 0.25), 2)
        if new_src_start + needed_src_dur > file_dur + 0.02:
            new_src_start = round(max(0.0, file_dur - needed_src_dur - 0.02), 2)
    else:
        new_src_start = float(args.src_start or 0.0)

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

    seg["src_start"] = new_src_start
    if abs(speed - 1.0) > 1e-4 or "speed" in seg:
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
        plan["draft_name"] = f"{plan.get('draft_name', 'draft')}_swap{target_idx}"

    out_plan_path = Path(args.output).expanduser().resolve() if args.output else plan_path
    out_plan_path.parent.mkdir(parents=True, exist_ok=True)
    out_plan_path.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")

    result: dict[str, Any] = {
        "ok": True,
        "plan_written": str(out_plan_path),
        "draft_name": plan.get("draft_name"),
        "track": track.get("name"),
        "replaced_index": target_idx,
        "time_range_sec": [old_shot["start_sec"], old_shot["end_sec"]],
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

    if args.build:
        builder = SCRIPTS_DIR / "build_from_plan.py"
        cmd = [sys.executable, str(builder), "--plan", str(out_plan_path)]
        if args.root:
            cmd += ["--root", args.root]
        if args.allow_replace:
            cmd.append("--allow-replace")
        proc = subprocess.run(cmd, capture_output=True, text=True)
        try:
            result["build"] = json.loads(proc.stdout)
        except Exception:
            result["build"] = {"ok": proc.returncode == 0, "raw": (proc.stdout or proc.stderr).strip()}
        if proc.returncode != 0:
            result["ok"] = False
            return _emit(result, code=1)

    return _emit(result)


def cmd_suggest_alternatives(args: argparse.Namespace) -> int:
    import media_tools
    from decision_screener import slowmo_hint

    plan_path, plan = _load_plan(args.plan)
    track = _find_video_track(plan, args.track)
    shots = _compute_shots(track, plan)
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
    pool_inputs = args.pool or ([str(media_root)] if media_root else [])
    if not pool_inputs:
        return _emit({"ok": False, "error": "Specify --pool <footage_dir> (or set media_root in plan.json)."}, code=1)

    ffprobe_bin = media_tools._find_binary("ffprobe")
    pool_files = media_tools._collect_inputs(pool_inputs, media_tools.VIDEO_EXTS, recursive=not args.no_recursive)

    candidates: list[dict[str, Any]] = []
    for fp in pool_files:
        fp_str = str(fp)
        if fp_str == current_resolved:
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

    candidates.sort(key=lambda c: (-c["score"], c["file"]))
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
    p_rp.add_argument("--auto-fit-speed", action="store_true", help="Auto-adjust speed if replacement clip is slightly shorter.")
    p_rp.add_argument("--color-profile", default=None, help="Optional replacement color_profile key.")
    p_rp.add_argument("--volume", type=float, default=None, help="Optional replacement clip volume.")
    p_rp.add_argument("--reset-clip", action="store_true", help="Clear previous crop/scale/zoom keyframes on the replaced shot.")
    p_rp.add_argument("-o", "--output", help="Write updated plan to a new JSON path (default: overwrite input plan).")
    p_rp.add_argument("--new-draft-name", help="Set a new draft_name for the rebuilt draft.")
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
