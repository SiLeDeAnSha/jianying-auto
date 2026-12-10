"""Argument parsing and command handlers for the footage screener."""
from __future__ import annotations

import argparse
import concurrent.futures
import json
from pathlib import Path
import sys
import threading
import time
from typing import Any
from .api_proxy import (
    _load_machine_profile_tier,
    _resume_tasks,
    evaluate_task,
    find_binary,
    probe_video_meta,
    resolve_api_key,
)
from .artifacts import (
    export_artifacts,
)
from .calibrate import (
    _collect_dir_videos,
    _expand_dir_tasks,
    build_catalog_updates,
    calibrate_preset_from_draft,
    expand_catalog_tasks,
)
from .rubric import (
    DEFAULT_RUBRIC_JSON,
    _fps_value,
    build_api_questions,
    compute_preset_score,
    load_rubric,
    map_to_catalog_shot_type,
    slowmo_hint,
)
from .server import (
    cmd_serve,
)

def cmd_screen(args: argparse.Namespace) -> int:
    rubric = load_rubric(args.rubric, args.addon)
    if args.preset not in rubric.get("presets", {}):
        print(f"Unknown preset '{args.preset}'. Available: {', '.join(rubric['presets'].keys())}", file=sys.stderr)
        return 2

    api_key = resolve_api_key(args.api_key)
    if not api_key:
        print(
            "No Gemini API key found (checked GEMINI_API_KEY, GOOGLE_API_KEY, macOS Keychain 'gemini-api').",
            file=sys.stderr,
        )
        return 1

    ffmpeg_bin = find_binary("ffmpeg")
    ffprobe_bin = find_binary("ffprobe")

    active_profile = "lite" if getattr(args, "low_spec", False) else _load_machine_profile_tier(getattr(args, "profile", "auto"))
    is_lite = active_profile == "lite"
    eff_workers = args.workers if args.workers is not None else (1 if is_lite else (6 if active_profile == "performance" else 4))
    eff_fps = args.fps if args.fps is not None else (0.5 if is_lite else 2.0)
    eff_max_height = 360 if is_lite else 480
    eff_ff_threads = args.ffmpeg_threads if getattr(args, "ffmpeg_threads", None) is not None else (2 if is_lite else 0)
    eff_ff_conc = args.ffmpeg_concurrency if getattr(args, "ffmpeg_concurrency", None) is not None else (1 if is_lite else 2)
    eff_sem = threading.Semaphore(max(1, eff_ff_conc))
    eff_seg_over = args.segment_over if args.segment_over is not None else (90.0 if is_lite else 180.0)
    eff_seg_sec = args.segment_sec if args.segment_sec is not None else (25.0 if is_lite else 45.0)

    if args.catalog:
        cat_path = Path(args.catalog).expanduser().resolve()
        catalog = json.loads(cat_path.read_text(encoding="utf-8-sig"))
        clips = list(catalog.get("clips") or [])
        if args.limit and args.limit > 0:
            clips = clips[: args.limit]
        tasks = expand_catalog_tasks(clips, segment_over=eff_seg_over, segment_sec=eff_seg_sec,
                                     timeline_fps=args.timeline_fps, ffprobe_bin=ffprobe_bin)
        source_label = ", ".join(catalog.get("sources") or [str(cat_path)])
        out_dir = Path(args.out_dir).expanduser().resolve() if args.out_dir else (cat_path.parent / "decision_screen")
    elif args.dir:
        root = Path(args.dir).expanduser().resolve()
        if not root.exists():
            print(f"Directory not found: {root}", file=sys.stderr)
            return 2
        limit = None if not args.limit else args.limit
        files = _collect_dir_videos(root, limit, args.sample_balanced, args.files)
        tasks = _expand_dir_tasks(root, files, ffprobe_bin, eff_seg_over, eff_seg_sec, args.timeline_fps)
        source_label = str(root)
        out_dir = Path(args.out_dir).expanduser().resolve() if args.out_dir else (Path.cwd() / "decision_screen" / root.name)
    else:
        print("Provide --dir <folder> or --catalog <catalog.json>.", file=sys.stderr)
        return 2

    if not tasks:
        print("No matching video clips found.", file=sys.stderr)
        return 1

    out_dir.mkdir(parents=True, exist_ok=True)
    raw_json_path = out_dir / "raw_decisions.json"
    cache_dir = out_dir / ".proxy_cache"
    thumb_dir = out_dir / "thumbs"

    api_questions = build_api_questions(rubric)
    to_run, items = _resume_tasks(
        tasks, raw_json_path, rubric, api_questions, resolution=args.resolution, fps=eff_fps,
        max_height=eff_max_height, low_spec=is_lite, allow_resume=not args.no_resume,
    )
    errors: list[dict[str, str]] = []

    t0 = time.perf_counter()
    if to_run:
        print(
            f"Screening {len(to_run)} clips ({len(api_questions)} dims/clip, cached={len(items)}, "
            f"profile={active_profile}, workers={eff_workers}, fps={eff_fps}, max_h={eff_max_height}, ff_conc={eff_ff_conc})...",
            flush=True,
        )
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, eff_workers)) as pool:
            fmap = {
                pool.submit(
                    evaluate_task,
                    t,
                    api_key,
                    api_questions,
                    rubric,
                    cache_dir,
                    thumb_dir,
                    ffmpeg_bin,
                    ffprobe_bin,
                    args.resolution,
                    eff_fps,
                    eff_max_height,
                    is_lite,
                    eff_ff_threads,
                    eff_sem,
                ): t
                for t in to_run
            }
            done = 0
            for fut in concurrent.futures.as_completed(fmap):
                t = fmap[fut]
                done += 1
                try:
                    it = fut.result()
                    items.append(it)
                    sc = compute_preset_score(it, rubric, args.preset)
                    shot_zh = map_to_catalog_shot_type(it["answers"])
                    print(
                        f"[{done}/{len(to_run)}] {it['clip_id']} | {it['duration_sec']}s "
                        f"({it['size_mb']}MB->{it['proxy_mb']}MB) | proxy={it['proxy_sec']}s api={it['api_sec']}s | "
                        f"[{sc['tier']} {sc['score_100']:5.1f}] {shot_zh} | tok={it['input_tokens']} (${it['est_cost_usd']:.5f})",
                        flush=True,
                    )
                    if done == 1 or done % 5 == 0:
                        export_artifacts(items, rubric, args.preset, out_dir, source_label)
                except Exception as exc:
                    errors.append({"clip_id": t["clip_id"], "error": str(exc)})
                    print(f"[{done}/{len(to_run)}] ERROR {t['clip_id']}: {exc}", file=sys.stderr, flush=True)

    wall = round(time.perf_counter() - t0, 2)
    if errors and not items:
        print("No new results; previous score artifacts were left unchanged.", file=sys.stderr)
        return 2
    raw_p, csv_p, html_p = export_artifacts(items, rubric, args.preset, out_dir, source_label)

    updates_p = None
    if args.emit_catalog_updates:
        updates = build_catalog_updates(items, rubric, args.preset, auto_exclude_d=not args.no_auto_exclude_d)
        updates_p = Path(args.emit_catalog_updates).expanduser().resolve()
        updates_p.parent.mkdir(parents=True, exist_ok=True)
        updates_p.write_text(json.dumps(updates, ensure_ascii=False, indent=2), encoding="utf-8")

    tot_tokens = sum(int(i.get("input_tokens") or 0) for i in items)
    tot_cost = sum(float(i.get("est_cost_usd") or 0.0) for i in items)
    print("\n=== SUMMARY ===")
    print(f"Succeeded: {len(items)} | Failed: {len(errors)} | Wall: {wall}s")
    print(f"Tokens: {tot_tokens:,} input / 0 output | Est. cost: ${tot_cost:.5f}")
    print(f"RAW    : {raw_p}")
    print(f"CSV    : {csv_p}")
    print(f"HTML   : {html_p}")
    if updates_p:
        print(f"UPDATES: {updates_p}")
    return 0 if not errors else 2

def cmd_recompute(args: argparse.Namespace) -> int:
    raw_path = Path(args.raw).expanduser().resolve()
    if not raw_path.exists():
        print(f"raw_decisions.json not found: {raw_path}", file=sys.stderr)
        return 1

    rubric = load_rubric(args.rubric, args.addon)
    if args.preset not in rubric.get("presets", {}):
        print(f"Unknown preset '{args.preset}'. Available: {', '.join(rubric['presets'].keys())}", file=sys.stderr)
        return 2

    raw_data = json.loads(raw_path.read_text(encoding="utf-8-sig"))
    items = raw_data.get("items") or []
    out_dir = Path(args.out_dir).expanduser().resolve() if args.out_dir else raw_path.parent
    ffprobe_bin = find_binary("ffprobe") if args.probe_source_fps else None
    probe_cache: dict[str, float] = {}
    for item in items:
        rate = item.get("src_fps")
        src = str(item.get("abs_path") or "")
        if not _fps_value(rate) and ffprobe_bin and src and Path(src).is_file():
            if src not in probe_cache:
                probe_cache[src] = probe_video_meta(Path(src), ffprobe_bin)["src_fps"]
            rate = probe_cache[src]
        item.update(slowmo_hint(rate, args.timeline_fps if args.timeline_fps is not None else item.get("timeline_fps", 30)))
    raw_p, csv_p, html_p = export_artifacts(items, rubric, args.preset, out_dir, raw_data.get("source_dir", ""))

    out_info: dict[str, Any] = {
        "ok": True,
        "mode": "recompute_offline",
        "preset": args.preset,
        "clip_count": len(items),
        "est_cost_usd": 0.0,
        "raw_decisions": str(raw_p),
        "ranking_csv": str(csv_p),
        "review_html": str(html_p),
    }
    if args.preset == "opening_hook":
        shortlist = []
        seen = set()
        ranked = sorted(((it, compute_preset_score(it, rubric, args.preset)) for it in items),
                        key=lambda pair: (-pair[1]["score_100"], pair[0]["clip_id"]))
        for it, sc in ranked:
            key = it.get("abs_path") or it["file"]
            if key in seen or sc["tier"] in ("C", "D"):
                continue
            shortlist.append({
                **{key: it.get(key) for key in ("file", "start_sec", "end_sec", "duration_sec", "can_slowmo")},
                "score_100": sc["score_100"],
            })
            seen.add(key)
            if len(shortlist) == 3:
                break
        out_info["opening_shortlist"] = shortlist
    if args.emit_catalog_updates:
        updates = build_catalog_updates(items, rubric, args.preset, auto_exclude_d=not args.no_auto_exclude_d)
        up = Path(args.emit_catalog_updates).expanduser().resolve()
        up.parent.mkdir(parents=True, exist_ok=True)
        up.write_text(json.dumps(updates, ensure_ascii=False, indent=2), encoding="utf-8")
        out_info["catalog_updates"] = str(up)

    print(json.dumps(out_info, ensure_ascii=False, indent=2))
    return 0

def cmd_calibrate(args: argparse.Namespace) -> int:
    raw_path = Path(args.raw).expanduser().resolve()
    draft_path = Path(args.draft).expanduser().resolve()
    if not raw_path.exists():
        print(f"raw_decisions.json not found: {raw_path}", file=sys.stderr)
        return 1
    if not draft_path.exists():
        print(f"Draft/plan file not found: {draft_path}", file=sys.stderr)
        return 1

    res = calibrate_preset_from_draft(
        raw_decisions_path=raw_path,
        draft_or_plan_path=draft_path,
        preset_key=args.preset_key,
        preset_name_zh=args.preset_name,
        proxy_suffix=args.proxy_suffix,
    )
    if not res.get("ok"):
        print(json.dumps(res, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1

    if args.output:
        op = Path(args.output).expanduser().resolve()
        op.parent.mkdir(parents=True, exist_ok=True)
        op.write_text(json.dumps({"presets": res["preset"]}, ensure_ascii=False, indent=2), encoding="utf-8")
        res["output_file"] = str(op)

    if args.merge_into:
        mp = Path(args.merge_into).expanduser().resolve()
        rub = json.loads(mp.read_text(encoding="utf-8-sig"))
        rub.setdefault("presets", {}).update(res["preset"])
        mp.write_text(json.dumps(rub, ensure_ascii=False, indent=2), encoding="utf-8")
        res["merged_into"] = str(mp)

    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0

def cmd_dump_rubric(args: argparse.Namespace) -> int:
    if args.output:
        op = Path(args.output).expanduser().resolve()
        op.parent.mkdir(parents=True, exist_ok=True)
        op.write_text(DEFAULT_RUBRIC_JSON + "\n", encoding="utf-8")
        print(json.dumps({"ok": True, "rubric_file": str(op)}, ensure_ascii=False))
    else:
        print(DEFAULT_RUBRIC_JSON)
    return 0

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Standalone Universal Video Footage Screener (Gemini Decision 1).")
    sub = p.add_subparsers(dest="cmd", required=True)

    ps = sub.add_parser("screen", help="Screen a video folder or catalog.json with Gemini Decision 1.")
    ps.add_argument("--dir", help="Video folder to scan.")
    ps.add_argument("--catalog", help="Optional jianying-auto catalog.json (read-only input).")
    ps.add_argument("--files", nargs="*", help="Optional explicit relative/absolute files inside --dir.")
    ps.add_argument("--rubric", help="Custom rubric.json path.")
    ps.add_argument("--addon", help="Optional topic add-on questions/presets JSON.")
    ps.add_argument("--preset", default="promo_hype", help="Weight preset name.")
    ps.add_argument("--timeline-fps", type=float, default=30, help="Output timeline rate for source slow-motion hints (default 30).")
    ps.add_argument("--limit", type=int, default=0, help="Max clips (0 = all).")
    ps.add_argument("--sample-balanced", action="store_true", help="Interleave across subdirectories.")
    ps.add_argument("--segment-over", type=float, default=None, help="Auto-split clips > N sec (0 = disable; default 90 in lite, 180 otherwise).")
    ps.add_argument("--segment-sec", type=float, default=None, help="Segment duration for long clips (default 25 in lite, 45 otherwise).")
    ps.add_argument("--resolution", choices=["low", "medium", "high"], default="low")
    ps.add_argument("--fps", type=float, default=None, help="Proxy sampling fps (default 0.5 in lite, 2.0 otherwise).")
    ps.add_argument("--workers", type=int, default=None, help="Parallel worker count (default 1 in lite, 4 in standard, 6 in performance).")
    ps.add_argument("--profile", choices=["auto", "lite", "standard", "performance"], default="auto", help="Hardware tier override (default: auto from ~/.jianying-auto/profile.json).")
    ps.add_argument("--low-spec", action="store_true", help="Force low-spec mode (1 worker, 1 FFmpeg at low priority, 2 threads, 360p@0.5fps ultrafast).")
    ps.add_argument("--ffmpeg-threads", type=int, default=None, help="Optional FFmpeg -threads cap.")
    ps.add_argument("--ffmpeg-concurrency", type=int, default=None, help="Max concurrent FFmpeg processes (default 1 in lite, 2 otherwise).")
    ps.add_argument("--out-dir", help="Output directory.")
    ps.add_argument("--no-resume", action="store_true")
    ps.add_argument("--no-auto-exclude-d", action="store_true")
    ps.add_argument("--emit-catalog-updates", help="Optional path to write updates.json for jianying-auto annotate.")
    ps.add_argument("--api-key", help="Optional explicit API key.")
    ps.set_defaults(func=cmd_screen)

    pr = sub.add_parser("recompute", help="Zero-cost offline re-ranking from raw_decisions.json.")
    pr.add_argument("--raw", required=True, help="Path to raw_decisions.json.")
    pr.add_argument("--preset", default="promo_hype", help="Target preset name.")
    pr.add_argument("--rubric", help="Custom rubric.json path.")
    pr.add_argument("--addon", help="Optional addon preset JSON.")
    pr.add_argument("--timeline-fps", type=float, help="Override output timeline rate for slow-motion hints.")
    pr.add_argument("--probe-source-fps", action="store_true", help="Read source headers locally to fill FPS missing from older caches.")
    pr.add_argument("--out-dir", help="Optional output directory.")
    pr.add_argument("--no-auto-exclude-d", action="store_true")
    pr.add_argument("--emit-catalog-updates", help="Optional path to write updates.json for jianying-auto annotate.")
    pr.set_defaults(func=cmd_recompute)

    pc = sub.add_parser("calibrate", help="Calibrate personal rubric weights from a finished draft_content.json or plan.json.")
    pc.add_argument("--raw", required=True, help="Path to raw_decisions.json.")
    pc.add_argument("--draft", required=True, help="Path to JianYing draft_content.json or plan.json.")
    pc.add_argument("--proxy-suffix", help="Explicit source provenance convention for renamed graded proxies, e.g. _v10. Match only a unique original clip stem.")
    pc.add_argument("--preset-key", default="personal_calibrated")
    pc.add_argument("--preset-name", default="个人历史成片校准预设")
    pc.add_argument("-o", "--output", help="Optional standalone addon preset JSON path.")
    pc.add_argument("--merge-into", help="Optional rubric.json path to merge into.")
    pc.set_defaults(func=cmd_calibrate)

    pd = sub.add_parser("dump-rubric", help="Print or save the built-in default rubric.json for editing.")
    pd.add_argument("-o", "--output", help="Optional output file path.")
    pd.set_defaults(func=cmd_dump_rubric)

    pv = sub.add_parser("serve", help="Start fixed local WebUI server with project switcher & in-browser video preview.")
    pv.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1).")
    pv.add_argument("--port", type=int, default=8765, help="Bind port (default: 8765).")
    pv.add_argument(
        "--runs-root",
        default=str(Path.home() / ".gemini" / "antigravity" / "scratch" / "decision_runs"),
        help="Root directory holding screened project folders.",
    )
    pv.add_argument("--rubric", help="Optional custom rubric.json path.")
    pv.add_argument("--open", dest="open_browser", action="store_true", help="Open browser automatically on start.")
    pv.set_defaults(func=cmd_serve)

    return p

def main() -> int:
    if sys.platform == "win32" and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args()
    return args.func(args)
