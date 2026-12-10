"""Clip collection, catalog integration, and finished-draft calibration."""
from __future__ import annotations

import concurrent.futures
import json
import math
from pathlib import Path
import re
import time
from typing import Any
if '.' in __package__:
    from ..jy_core import draft_io
else:
    from jy_core import draft_io
from .api_proxy import (
    VIDEO_EXTS,
    evaluate_task,
    probe_video_meta,
)
from .artifacts import (
    export_artifacts,
)
from .rubric import (
    TIER_TO_QUALITY,
    _fps_value,
    build_api_questions,
    compute_preset_score,
    extract_decision_tags,
    fmt_tc,
    map_to_catalog_shot_type,
    slowmo_hint,
    stretch_score_1_5,
)

def build_catalog_updates(
    items: list[dict[str, Any]],
    rubric: dict[str, Any],
    preset_name: str,
    auto_exclude_d: bool = True,
) -> list[dict[str, Any]]:
    """Build standard updates.json compatible with jianying-auto `catalog_tools.py annotate --updates`."""
    grouped: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = {}
    for it in items:
        sc = compute_preset_score(it, rubric, preset_name)
        key = it.get("catalog_id") or it["abs_path"]
        grouped.setdefault(key, []).append((it, sc))

    updates: list[dict[str, Any]] = []
    for _, pairs in grouped.items():
        pairs.sort(key=lambda pair: -pair[1]["score_100"])
        best_it, best_sc = pairs[0]
        ans = best_it.get("answers") or {}
        tier = best_sc["tier"]
        u: dict[str, Any] = {
            "id": best_it.get("catalog_id") or Path(best_it["file"]).name,
            "file": Path(best_it["file"]).name,
            "shot_type": map_to_catalog_shot_type(ans),
            "quality": TIER_TO_QUALITY.get(tier, 3),
            "tags": extract_decision_tags(ans, rubric, tier),
        }
        if auto_exclude_d and tier == "D":
            u["exclude"] = True
            u["exclude_reason"] = "; ".join(best_sc["veto_reasons"] or [f"decision_tier_D({best_sc['score_100']})"])
        if best_it.get("can_slowmo"):
            u["tags"].append("可升格")
        if best_sc["detail_review"]:
            u["tags"].append("静物保留复看")
        updates.append(u)
    return updates

def expand_catalog_tasks(
    clips: list[dict[str, Any]],
    segment_over: float = 180.0,
    segment_sec: float = 45.0,
    timeline_fps: float = 30,
    ffprobe_bin: str | None = None,
) -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []
    for c in clips:
        p = Path(c["path"])
        if not p.exists():
            continue
        dur = float(c.get("duration_sec") or 0.0)
        src_fps = _fps_value(c.get("fps")) or _fps_value(c.get("src_fps"))
        if not src_fps and ffprobe_bin:
            src_fps = probe_video_meta(p, ffprobe_bin)["src_fps"]
        extra = {"src_fps": src_fps, "timeline_fps": timeline_fps, "tags": c.get("tags") or []}
        size_mb = round(p.stat().st_size / (1024 * 1024), 2)
        rel = f"{c.get('folder')}/{c.get('file')}" if c.get("folder") else c.get("file", p.name)
        cid = c.get("id", "")
        if segment_over > 0 and dur > segment_over:
            n_segs = max(1, math.ceil(dur / segment_sec))
            for i in range(n_segs):
                s = i * segment_sec
                e = min(dur, (i + 1) * segment_sec)
                if e - s < 2.0:
                    continue
                seg_label = f"{fmt_tc(s)}-{fmt_tc(e)}"
                tasks.append(
                    {
                        "clip_id": f"{cid}#{seg_label}" if cid else f"{rel}#{seg_label}",
                        "catalog_id": cid,
                        **extra,
                        "rel_path": rel,
                        "abs_path": str(p),
                        "segment_label": seg_label,
                        "start_sec": round(s, 2),
                        "end_sec": round(e, 2),
                        "seg_dur": round(e - s, 2),
                        "eval_duration_sec": round(e - s, 2),
                        "orig_duration_sec": dur,
                        "size_mb": size_mb,
                    }
                )
        else:
            tasks.append(
                {
                    "clip_id": cid or rel,
                    "catalog_id": cid,
                    **extra,
                    "rel_path": rel,
                    "abs_path": str(p),
                    "segment_label": "",
                    "start_sec": None,
                    "end_sec": None,
                    "seg_dur": None,
                    "eval_duration_sec": dur,
                    "orig_duration_sec": dur,
                    "size_mb": size_mb,
                }
            )
    return tasks

def apply_decisions_to_catalog(
    catalog: dict[str, Any],
    items: list[dict[str, Any]],
    rubric: dict[str, Any],
    preset_name: str,
    auto_exclude_d: bool = True,
    overwrite_manual: bool = False,
) -> dict[str, Any]:
    """Merge Gemini Decision 1 scores/tags/exclusions back into catalog.json clips."""
    by_clip_path: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = {}
    by_cat_id: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = {}

    for it in items:
        sc = compute_preset_score(it, rubric, preset_name)
        if it.get("catalog_id"):
            by_cat_id.setdefault(it["catalog_id"], []).append((it, sc))
        by_clip_path.setdefault(str(Path(it["abs_path"]).resolve()), []).append((it, sc))

    tier_counts = {"S": 0, "A": 0, "B": 0, "C": 0, "D": 0}
    updated_clips = 0
    auto_excluded = 0

    for c in catalog.get("clips") or []:
        c_path = str(Path(c["path"]).resolve()) if c.get("path") else ""
        matches = by_cat_id.get(c.get("id", "")) or by_clip_path.get(c_path)
        if not matches:
            continue

        matches.sort(key=lambda pair: -pair[1]["score_100"])
        best_item, best_sc = matches[0]
        ans = best_item.get("answers") or {}
        tier = best_sc["tier"]
        tier_counts[tier] = tier_counts.get(tier, 0) + 1
        updated_clips += 1

        # Update shot_type if previously unclassified or overwrite requested
        mapped_shot = map_to_catalog_shot_type(ans)
        if mapped_shot != "未分类" and (overwrite_manual or not c.get("shot_type") or c.get("shot_type") == "未分类"):
            c["shot_type"] = mapped_shot

        # Update quality (1-5)
        c["quality"] = TIER_TO_QUALITY.get(tier, 3)

        # Merge tags (strip old tier:* tags before appending current tier)
        old_tags = [t for t in (c.get("tags") or []) if not str(t).startswith("tier:")]
        new_tags = extract_decision_tags(ans, rubric, tier)
        c["tags"] = sorted(set(old_tags) | set(new_tags))

        # Auto-exclude D-tier waste clips unless manual flag exists
        if auto_exclude_d and tier == "D":
            if overwrite_manual or not c.get("exclude"):
                c["exclude"] = True
                reasons = best_sc["veto_reasons"] or [f"decision_tier_D({best_sc['score_100']})"]
                c["exclude_reason"] = "; ".join(reasons)
                auto_excluded += 1
        elif ((overwrite_manual or (auto_exclude_d and best_sc["detail_review"])) and tier != "D"
              and str(c.get("exclude_reason", "")).startswith("decision_tier_D(")):
            c["exclude"] = False
            c["exclude_reason"] = ""

        # Attach structured decision summary + top segments for long recordings
        best_segments = [
            {
                "segment": it["segment_label"],
                "start_sec": it["start_sec"],
                "end_sec": it["end_sec"],
                "score_100": sc["score_100"],
                "tier": sc["tier"],
            }
            for it, sc in matches[:3]
            if it.get("segment_label")
        ]
        c["decision"] = {
            "preset": preset_name,
            "score_100": best_sc["score_100"],
            "tier": tier,
            "veto_reasons": best_sc["veto_reasons"],
            "aesthetics_1_5": (ans.get("visual_aesthetics") or {}).get("score_1_5"),
            "energy_1_5": (ans.get("action_energy") or {}).get("score_1_5"),
            "hook_1_5": (ans.get("hook_potential") or {}).get("score_1_5"),
            "usability_1_5": (ans.get("overall_usability") or {}).get("score_1_5"),
            "best_segments": best_segments,
            "detail_review": best_sc["detail_review"],
            **slowmo_hint(best_item.get("src_fps") or c.get("fps"), best_item.get("timeline_fps", 30)),
        }

    return {
        "updated_clips": updated_clips,
        "auto_excluded": auto_excluded,
        "tier_breakdown": tier_counts,
    }

def screen_catalog_clips(
    catalog: dict[str, Any],
    rubric: dict[str, Any],
    preset_name: str,
    out_dir: Path,
    api_key: str,
    ffmpeg_bin: str,
    ffprobe_bin: str,
    workers: int = 4,
    limit: int = 0,
    segment_over: float = 180.0,
    segment_sec: float = 45.0,
    resolution: str = "low",
    fps: int = 2,
    resume: bool = True,
    auto_exclude_d: bool = True,
    overwrite_manual: bool = False,
) -> dict[str, Any]:
    clips = list(catalog.get("clips") or [])
    if limit > 0:
        clips = clips[:limit]
    tasks = expand_catalog_tasks(clips, segment_over=segment_over, segment_sec=segment_sec,
                                 timeline_fps=catalog.get("timeline_fps", 30), ffprobe_bin=ffprobe_bin)
    if not tasks:
        return {"ok": False, "error": "No existing video clips to screen."}

    out_dir.mkdir(parents=True, exist_ok=True)
    raw_json_path = out_dir / "raw_decisions.json"
    cache_dir = out_dir / ".proxy_cache"
    thumb_dir = out_dir / "thumbs"

    existing: dict[str, dict[str, Any]] = {}
    if resume and raw_json_path.exists():
        try:
            old = json.loads(raw_json_path.read_text(encoding="utf-8-sig"))
            for it in old.get("items") or []:
                existing[it["clip_id"]] = it
        except Exception:
            pass

    to_run = [t for t in tasks if t["clip_id"] not in existing]
    items: list[dict[str, Any]] = [
        {**existing[t["clip_id"]], **slowmo_hint(t.get("src_fps"), t.get("timeline_fps", 30)),
         "tags": t.get("tags") or existing[t["clip_id"]].get("tags") or []}
        for t in tasks if t["clip_id"] in existing
    ]
    errors: list[dict[str, str]] = []
    api_questions = build_api_questions(rubric)

    t0 = time.perf_counter()
    if to_run:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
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
                    resolution,
                    fps,
                ): t
                for t in to_run
            }
            for fut in concurrent.futures.as_completed(fmap):
                t = fmap[fut]
                try:
                    items.append(fut.result())
                except Exception as exc:
                    errors.append({"clip_id": t["clip_id"], "error": str(exc)})

    wall_sec = round(time.perf_counter() - t0, 2)
    source_dir = ", ".join(catalog.get("sources") or [])
    raw_p, csv_p, html_p = export_artifacts(items, rubric, preset_name, out_dir, source_dir)
    merge_stats = apply_decisions_to_catalog(
        catalog, items, rubric, preset_name, auto_exclude_d=auto_exclude_d, overwrite_manual=overwrite_manual
    )
    tot_tokens = sum(int(i.get("input_tokens") or 0) for i in items)
    tot_cost = round(sum(float(i.get("est_cost_usd") or 0.0) for i in items), 6)

    return {
        "ok": len(errors) == 0,
        "preset": preset_name,
        "evaluated_now": len(to_run) - len(errors),
        "reused_cache": len(tasks) - len(to_run),
        "failed_count": len(errors),
        "errors": errors[:10],
        "wall_sec": wall_sec,
        "total_input_tokens": tot_tokens,
        "total_output_tokens": 0,
        "est_cost_usd": tot_cost,
        "raw_decisions": str(raw_p),
        "ranking_csv": str(csv_p),
        "review_html": str(html_p),
        **merge_stats,
    }

def _path_token(path: str) -> str:
    return draft_io.path_token(path)

def _extract_selected_paths_from_draft(draft_or_plan: Path) -> set[str]:
    """Resolve only timeline-selected video paths, including declarative plan aliases."""
    return draft_io.extract_selected_paths_from_draft(draft_or_plan, path_tokenizer=_path_token)

def _resolve_calibration_sources(
    selected: set[str], items: list[dict[str, Any]], proxy_suffix: str | None = None
) -> tuple[set[str], dict[str, int]]:
    paths = {_path_token(str(it.get("abs_path") or it.get("file") or "")) for it in items}
    by_name: dict[str, set[str]] = {}
    by_stem: dict[str, set[str]] = {}
    for path in paths:
        base = Path(path)
        by_name.setdefault(base.name, set()).add(path)
        by_stem.setdefault(base.stem, set()).add(path)
    used: set[str] = set()
    counts = {"exact": 0, "unique_name": 0, "proxy_suffix": 0, "unmatched": 0, "ambiguous": 0}
    for target in sorted(selected):
        if target in paths:
            used.add(target)
            counts["exact"] += 1
            continue
        base = Path(target)
        # A bare name (or a relative plan path) can use a unique basename; never mix
        # two same-named sources. Absolute mismatches require proxy provenance.
        windows_absolute = bool(re.match(r"^[a-z]:/", target))
        candidates = by_name.get(base.name, set()) if not base.is_absolute() and not windows_absolute else set()
        kind = "unique_name"
        if not candidates and proxy_suffix and base.stem.endswith(proxy_suffix):
            candidates = by_stem.get(base.stem[:-len(proxy_suffix)], set())
            kind = "proxy_suffix"
        if len(candidates) == 1:
            used.update(candidates)
            counts[kind] += 1
        else:
            counts["ambiguous" if candidates else "unmatched"] += 1
    return used, counts

def calibrate_preset_from_draft(
    raw_decisions_path: Path,
    draft_or_plan_path: Path,
    preset_key: str = "personal_calibrated",
    preset_name_zh: str = "个人历史成片校准预设",
    proxy_suffix: str | None = None,
) -> dict[str, Any]:
    """Derive personalized rubric weights by comparing clips used in a finished draft vs unused pool."""
    raw = json.loads(raw_decisions_path.read_text(encoding="utf-8-sig"))
    rubric = raw["rubric"]
    items: list[dict[str, Any]] = raw.get("items") or []
    picked_keys, source_matches = _resolve_calibration_sources(
        _extract_selected_paths_from_draft(draft_or_plan_path), items,
        proxy_suffix.casefold() if proxy_suffix else None,
    )

    pos_items: list[dict[str, Any]] = []
    neg_items: list[dict[str, Any]] = []
    for it in items:
        source = _path_token(str(it.get("abs_path") or it.get("file") or ""))
        if source in picked_keys:
            pos_items.append(it)
        else:
            neg_items.append(it)

    if not pos_items or not neg_items:
        return {
            "ok": False,
            "error": f"Need both selected ({len(pos_items)}) and unselected ({len(neg_items)}) clips to calibrate.",
            "positive_count": len(pos_items),
            "negative_count": len(neg_items),
            "source_matches": source_matches,
        }

    pos_dims = [
        "visual_aesthetics",
        "action_energy",
        "hook_potential",
        "overall_usability",
        "has_usable_speech",
        "has_atmosphere_audio",
        "has_establishing_info",
    ]
    pen_dims = [
        "is_out_of_focus",
        "is_shaky",
        "bad_exposure",
        "is_accidental_dead",
        "has_obstruction_flaw",
        "speech_has_ng",
        "has_privacy_leak",
    ]

    def _dim_val(it: dict[str, Any], qid: str) -> float:
        a = (it.get("answers") or {}).get(qid)
        if not a:
            return 0.0
        if a["type"] == "score":
            return stretch_score_1_5(float(a.get("score_1_5", 1.0)), rubric)
        if a["type"] == "noul":
            return float(a.get("noul", 0.0))
        return 0.0

    def _mean(group: list[dict[str, Any]], qid: str) -> float:
        return sum(_dim_val(x, qid) for x in group) / max(1, len(group))

    # Positive weights proportional to positive lift (with smooth floor so no core visual dimension collapses to 0)
    pos_lifts: dict[str, float] = {}
    diagnostics: list[dict[str, Any]] = []
    for qid in pos_dims:
        mp, mn = _mean(pos_items, qid), _mean(neg_items, qid)
        lift = mp - mn
        pos_lifts[qid] = max(0.02, lift + 0.08)
        diagnostics.append(
            {
                "dimension": qid,
                "label_zh": rubric["questions"].get(qid, {}).get("label_zh", qid),
                "kind": "positive",
                "selected_mean": round(mp, 3),
                "unselected_mean": round(mn, 3),
                "lift": round(lift, 3),
            }
        )

    lift_sum = sum(pos_lifts.values()) or 1.0
    learned_weights = {qid: int(round((v / lift_sum) * 100)) for qid, v in pos_lifts.items()}

    # Defect penalties proportional to avoidance delta (unselected_mean - selected_mean)
    learned_penalties: dict[str, int] = {}
    for qid in pen_dims:
        mp, mn = _mean(pos_items, qid), _mean(neg_items, qid)
        avoidance = mn - mp
        base_p = 25 if qid in ("is_out_of_focus", "is_shaky", "bad_exposure", "is_accidental_dead") else 12
        learned_penalties[qid] = int(max(0, min(60, round(base_p + avoidance * 60))))
        diagnostics.append(
            {
                "dimension": qid,
                "label_zh": rubric["questions"].get(qid, {}).get("label_zh", qid),
                "kind": "penalty",
                "selected_mean": round(mp, 3),
                "unselected_mean": round(mn, 3),
                "avoidance_delta": round(avoidance, 3),
            }
        )

    # Choice bonuses from log-lift of choice frequencies
    learned_bonuses: dict[str, dict[str, int]] = {}
    for qid in ("camera_motion", "shot_scale", "subject_role"):
        cmap: dict[str, int] = {}
        choices = list((rubric["questions"].get(qid, {}).get("criteria") or {}).keys())
        for ch in choices:
            p_rate = sum(1 for x in pos_items if (x.get("answers", {}).get(qid) or {}).get("choice") == ch) / len(pos_items)
            n_rate = sum(1 for x in neg_items if (x.get("answers", {}).get(qid) or {}).get("choice") == ch) / len(neg_items)
            diff = p_rate - n_rate
            if abs(diff) >= 0.08:
                cmap[ch] = int(max(-10, min(10, round(diff * 18))))
        if cmap:
            learned_bonuses[qid] = cmap

    diagnostics.sort(key=lambda d: -abs(d.get("lift", d.get("avoidance_delta", 0.0))))

    preset_obj = {
        preset_key: {
            "name_zh": preset_name_zh,
            "description": f"基于 {draft_or_plan_path.name} 自动校准（正样本 {len(pos_items)} 条 / 未选 {len(neg_items)} 条）。",
            "weights": learned_weights,
            "bonuses": learned_bonuses,
            "penalties": learned_penalties,
        }
    }
    return {
        "ok": True,
        "positive_count": len(pos_items),
        "negative_count": len(neg_items),
        "preset_key": preset_key,
        "source_matches": source_matches,
        "preset": preset_obj,
        "diagnostics": diagnostics,
    }

def _collect_dir_videos(
    root: Path,
    limit: int | None,
    sample_balanced: bool,
    explicit_files: list[str] | None,
) -> list[Path]:
    if explicit_files:
        return [Path(f) if Path(f).is_absolute() else root / f for f in explicit_files]
    all_files = sorted([p for p in root.rglob("*") if p.is_file() and p.suffix.lower() in VIDEO_EXTS])
    if limit is None or limit >= len(all_files):
        return all_files
    if not sample_balanced:
        return all_files[:limit]

    groups: dict[str, list[Path]] = {}
    for p in all_files:
        parts = p.relative_to(root).parts
        top = parts[0] if len(parts) > 1 else "."
        groups.setdefault(top, []).append(p)
    picked: list[Path] = []
    keys = sorted(groups.keys())
    idx = 0
    while len(picked) < limit:
        added = False
        for k in keys:
            if idx < len(groups[k]) and len(picked) < limit:
                picked.append(groups[k][idx])
                added = True
        if not added:
            break
        idx += 1
    return picked

def _expand_dir_tasks(
    root: Path,
    files: list[Path],
    ffprobe_bin: str,
    segment_over: float,
    segment_sec: float,
    timeline_fps: float = 30,
) -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []
    for p in files:
        rel = str(p.relative_to(root))
        meta = probe_video_meta(p, ffprobe_bin)
        dur = meta["duration_sec"]
        extra = {"src_fps": meta["src_fps"], "timeline_fps": timeline_fps}
        if segment_over > 0 and dur > segment_over:
            n_segs = max(1, math.ceil(dur / segment_sec))
            for i in range(n_segs):
                s = i * segment_sec
                e = min(dur, (i + 1) * segment_sec)
                if e - s < 2.0:
                    continue
                seg_label = f"{fmt_tc(s)}-{fmt_tc(e)}"
                tasks.append(
                    {
                        "clip_id": f"{rel}#{seg_label}",
                        "catalog_id": "",
                        **extra,
                        "rel_path": rel,
                        "abs_path": str(p),
                        "segment_label": seg_label,
                        "start_sec": round(s, 2),
                        "end_sec": round(e, 2),
                        "seg_dur": round(e - s, 2),
                        "eval_duration_sec": round(e - s, 2),
                        "orig_duration_sec": dur,
                        "size_mb": meta["size_mb"],
                    }
                )
        else:
            tasks.append(
                {
                    "clip_id": rel,
                    "catalog_id": "",
                    **extra,
                    "rel_path": rel,
                    "abs_path": str(p),
                    "segment_label": "",
                    "start_sec": None,
                    "end_sec": None,
                    "seg_dur": None,
                    "eval_duration_sec": dur,
                    "orig_duration_sec": dur,
                    "size_mb": meta["size_mb"],
                }
            )
    return tasks
