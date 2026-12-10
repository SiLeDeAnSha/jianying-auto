#!/usr/bin/env python3
"""Declarative JSON-to-JianYing-Draft builder for jianying-auto (macOS & Windows).

Eliminates ad-hoc pyJianYingDraft boilerplate bugs (microsecond overlaps,
add_transition-after-add_segment ordering, enum typos, source overflows).
Outputs a single structured JSON summary to stdout.

Usage:
  python scripts/build_from_plan.py --plan plan.json
  python scripts/build_from_plan.py --plan plan.json --dry-run
  python scripts/build_from_plan.py --schema
"""
from __future__ import annotations

import argparse
import enum
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any

if __package__:
    from .interview_rules import PRESETS, validate_interview_plan
    from .jy_core import fs_atomic
    from .subtitle_tools import check_cjk_punctuation_font, parse_srt_text, visual_width
    from .title_rules import TitleRulesError, animation_duration, native_spacing, prepare_title_layout
else:
    from interview_rules import PRESETS, validate_interview_plan
    from jy_core import fs_atomic
    from subtitle_tools import check_cjk_punctuation_font, parse_srt_text, visual_width
    from title_rules import TitleRulesError, animation_duration, native_spacing, prepare_title_layout

IS_WIN = sys.platform == "win32"

FREE_COMMERCIAL_FONT_KEYWORDS = (
    "思源",
    "阿里",
    "站酷",
    "得意黑",
    "鸿蒙",
    "harmony",
    "misans",
    "霞鹜",
    "江城",
    "斗鱼",
    "优设",
    "庞门正道",
    "字魂",
    "文泉驿",
    "noto",
    "roboto",
    "inter",
    "system",
)

EXAMPLE_SCHEMA: dict[str, Any] = {
    "draft_name": "v1_示例项目",
    "width": 1920,
    "height": 1080,
    "fps": 30,
    "media_root": "/abs/path/to/media_folder",
    "media": {
        "open": "01_opening.mp4",
        "interview": "02_interview.mp4",
        "bgm": "assets/bgm_ducked.wav",
    },
    "color_profiles": {
        "outdoor": {"brightness": 0.06, "contrast": 0.08, "saturation": 0.12, "filter": "清晰明亮", "filter_intensity": 30.0},
        "interview": {"brightness": 0.18, "contrast": 0.08, "saturation": 0.10, "filter": "清晰明亮", "filter_intensity": 35.0},
    },
    "text_styles": {
        "title": {
            "font": "HarmonyOS_Sans_SC_Bold",
            "size": 11.0,
            "bold": True,
            "color": "#FFFFFF",
            "align": 1,
            "border": {"color": "#0D1424", "alpha": 0.9, "width": 20.0},
            "shadow": {"color": "#000000", "alpha": 0.8, "diffuse": 14.0, "distance": 5.0},
            "anim_in": "渐显",
            "anim_out": "渐隐",
            "anim_dur": 0.2,
        },
        "subtitle": {
            "font": "HarmonyOS_Sans_SC_Bold",
            "size": 5.4,
            "bold": True,
            "color": "#FFFFFF",
            "align": 1,
            "auto_wrapping": True,
            "max_line_width": 0.82,
            "border": {"color": "#000000", "alpha": 0.9, "width": 24.0},
        },
    },
    "tracks": [
        {
            "type": "video",
            "name": "MainVideo",
            "segments": [
                {
                    "src": "open",
                    "duration": 3.0,
                    "src_start": 1.0,
                    "speed": 1.5,
                    "volume": 0.0,
                    "color_profile": "outdoor",
                    "zoom": [1.0, 1.08],
                    "transition": {"name": "叠化", "duration": 0.25},
                },
                {
                    "src": "interview",
                    "duration": 5.0,
                    "src_start": 0.5,
                    "volume": 1.0,
                    "fade_in": 0.1,
                    "fade_out": 0.2,
                    "color_profile": "interview",
                    "clip": {"scale": 1.05, "tx": 0.0, "ty": 0.0},
                },
            ],
        },
        {
            "type": "audio",
            "name": "BGM",
            "segments": [
                {"src": "bgm", "start": 0.0, "duration": 8.0, "volume": 0.85, "fade_in": 0.3, "fade_out": 0.8}
            ],
        },
        {
            "type": "text",
            "name": "Titles",
            "segments": [
                {"text": "主标题示例", "start": 0.2, "duration": 2.6, "style": "title", "pos": [0.0, 0.15]}
            ],
        },
        {
            "type": "text",
            "name": "Subtitles",
            "segments": [
                {"text": "这是底部口播字幕示例", "start": 3.2, "end": 7.8, "style": "subtitle", "pos": [0.0, -0.78]}
            ],
        },
    ],
}


def _default_draft_root() -> Path:
    env_root = os.environ.get("JIANYING_DRAFT_ROOT")
    if env_root:
        return Path(env_root).expanduser()
    if IS_WIN:
        local_app = os.environ.get("LOCALAPPDATA")
        base = Path(local_app) if local_app else (Path.home() / "AppData/Local")
        return base / "JianyingPro/User Data/Projects/com.lveditor.draft"
    return Path.home() / "Movies/JianyingPro/User Data/Projects/com.lveditor.draft"


def _default_user_data_root(draft_root: Path, explicit: str | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser()
    env_ud = os.environ.get("JIANYING_USER_DATA")
    if env_ud:
        return Path(env_ud).expanduser()
    dr = Path(draft_root).expanduser()
    if dr.name == "com.lveditor.draft" and dr.parent.name == "Projects":
        return dr.parent.parent
    if IS_WIN:
        local_app = os.environ.get("LOCALAPPDATA")
        base = Path(local_app) if local_app else (Path.home() / "AppData/Local")
        return base / "JianyingPro/User Data"
    return Path.home() / "Movies/JianyingPro/User Data"


def _resolve_word_art_package(
    effect_id: str,
    user_data_root: Path,
    explicit_path: str | None = None,
) -> tuple[Path, dict[str, Any]] | None:
    if explicit_path:
        p = Path(explicit_path).expanduser()
        es = p if p.name == "effectStyle.json" else (p / "effectStyle.json")
        if es.is_file():
            return es.parent.resolve(), json.loads(es.read_text(encoding="utf-8"))
    eid_dir = user_data_root / "Cache/artistEffect" / str(effect_id)
    if not eid_dir.is_dir():
        return None
    candidates = [p for p in eid_dir.glob("*/effectStyle.json") if p.is_file()]
    if not candidates:
        return None
    es = max(candidates, key=lambda p: p.stat().st_mtime)
    return es.parent.resolve(), json.loads(es.read_text(encoding="utf-8"))


def _resolve_effect_style_textures(obj: Any, hash_dir: Path) -> Any:
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if k == "texture" and isinstance(v, dict):
                tv = dict(v)
                tpath = str(tv.get("path") or "").strip()
                if tpath and not Path(tpath).is_absolute():
                    cand = hash_dir / tpath
                    if cand.exists():
                        tv["path"] = str(cand.resolve())
                out[k] = tv
            else:
                out[k] = _resolve_effect_style_textures(v, hash_dir)
        return out
    if isinstance(obj, list):
        return [_resolve_effect_style_textures(x, hash_dir) for x in obj]
    return obj


def _inject_word_arts_into_draft(
    draft_content_path: Path,
    pending_word_arts: list[dict[str, Any]],
) -> int:
    if not pending_word_arts or not draft_content_path.is_file():
        return 0
    data = json.loads(draft_content_path.read_text(encoding="utf-8"))
    mats = data.get("materials") or {}
    effects_by_id = {
        e.get("id"): e
        for e in (mats.get("effects") or [])
        if isinstance(e, dict) and e.get("id")
    }
    texts_by_id = {
        t.get("id"): t
        for t in (mats.get("texts") or [])
        if isinstance(t, dict) and t.get("id")
    }

    applied = 0
    for item in pending_word_arts:
        hash_dir: Path | None = item.get("hash_dir")
        style_data: dict[str, Any] | None = item.get("style_data")
        eid = str(item["effect_id"])
        name = str(item.get("name") or "")

        eff = effects_by_id.get(item["effect_global_id"])
        if eff is not None:
            if hash_dir is not None:
                eff["path"] = str(hash_dir)
            if name:
                eff["name"] = name

        tm = texts_by_id.get(item["text_material_id"])
        if tm is not None and hash_dir is not None and style_data is not None:
            try:
                content = json.loads(tm.get("content") or "{}")
            except Exception:
                content = {}
            styles = content.get("styles")
            if isinstance(styles, list) and styles and isinstance(styles[0], dict):
                resolved_es = _resolve_effect_style_textures(style_data, hash_dir)
                s0 = styles[0]
                for key in ("fill", "strokes", "shadows", "inner_shadows", "textable"):
                    if key in resolved_es:
                        s0[key] = resolved_es[key]
                s0["effectStyle"] = {"id": eid, "path": str(hash_dir)}
                tm["content"] = json.dumps(content, ensure_ascii=False, separators=(",", ":"))
                if not item.get("has_explicit_bg"):
                    tm["background_alpha"] = 0.0
                    tm["background_color"] = ""
                applied += 1

    draft_content_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return applied


def _emit(payload: dict[str, Any], code: int = 0) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


def _to_us(sec: float) -> int:
    return int(round(float(sec) * 1_000_000))


def _parse_color(val: Any, default: tuple[float, float, float] = (1.0, 1.0, 1.0)) -> tuple[float, float, float]:
    if val is None:
        return default
    if isinstance(val, str):
        s = val.strip().lstrip("#")
        if len(s) == 3:
            s = "".join(c * 2 for c in s)
        if len(s) != 6:
            raise ValueError(f"Invalid hex color {val!r}")
        return (int(s[0:2], 16) / 255.0, int(s[2:4], 16) / 255.0, int(s[4:6], 16) / 255.0)
    if isinstance(val, (list, tuple)) and len(val) == 3:
        nums = [float(x) for x in val]
        if any(x > 1.0 for x in nums):
            return (nums[0] / 255.0, nums[1] / 255.0, nums[2] / 255.0)
        return (nums[0], nums[1], nums[2])
    raise ValueError(f"Unsupported color format: {val!r}")


def _color_to_hex(val: Any, default: str = "#000000") -> str:
    if val is None:
        return default
    if isinstance(val, str):
        s = val.strip()
        return s if s.startswith("#") else f"#{s}"
    r, g, b = _parse_color(val)
    return f"#{int(round(r * 255)):02x}{int(round(g * 255)):02x}{int(round(b * 255)):02x}"


def _resolve_enum(draft_mod: Any, class_names: list[str], raw_name: str) -> Any:
    if not raw_name:
        return None
    name = raw_name.strip()
    if "." in name:
        prefix, member_part = name.split(".", 1)
        if prefix in class_names:
            class_names = [prefix]
            name = member_part

    for cls_name in class_names:
        cls = getattr(draft_mod, cls_name, None)
        if cls is None or not issubclass(cls, enum.Enum):
            continue
        if name in cls.__members__:
            return cls[name]
        # Case-insensitive exact fallback
        low = name.lower()
        for m_name, member in cls.__members__.items():
            if m_name.lower() == low:
                return member

    # Build fuzzy suggestions so lightweight models can self-correct in 1 turn
    suggestions: list[str] = []
    low = name.lower()
    for cls_name in class_names:
        cls = getattr(draft_mod, cls_name, None)
        if cls is None:
            continue
        for m_name in cls.__members__:
            if low in m_name.lower() or any(tok and tok in m_name.lower() for tok in re.split(r"[\s_\-]+", low)):
                suggestions.append(f"{cls_name}.{m_name}")
                if len(suggestions) >= 8:
                    break
        if len(suggestions) >= 8:
            break
    hint = f" Similar enums: {', '.join(suggestions)}" if suggestions else ""
    raise ValueError(f"Unknown enum {raw_name!r} in {class_names}.{hint}")


def _resolve_media_path(src: str, media_map: dict[str, str], media_root: Path | None) -> Path:
    raw = media_map.get(src, src)
    p = Path(raw).expanduser()
    if not p.is_absolute() and media_root is not None:
        p = media_root / p
    return p.resolve()


def _parse_srt(srt_path: Path) -> list[dict[str, Any]]:
    return parse_srt_text(srt_path.read_text(encoding="utf-8-sig"), preserve_line_breaks=True)


def _build_clip_settings(draft_mod: Any, cfg: dict[str, Any] | None, pos: list[float] | None = None) -> Any | None:
    if not cfg and not pos:
        return None
    d = dict(cfg or {})
    kwargs: dict[str, Any] = {}
    if "alpha" in d:
        kwargs["alpha"] = float(d["alpha"])
    if "flip_h" in d or "flip_horizontal" in d:
        kwargs["flip_horizontal"] = bool(d.get("flip_horizontal", d.get("flip_h")))
    if "flip_v" in d or "flip_vertical" in d:
        kwargs["flip_vertical"] = bool(d.get("flip_vertical", d.get("flip_v")))
    if "rotation" in d:
        kwargs["rotation"] = float(d["rotation"])
    if "scale" in d:
        sc = float(d["scale"])
        kwargs["scale_x"] = sc
        kwargs["scale_y"] = sc
    if "scale_x" in d:
        kwargs["scale_x"] = float(d["scale_x"])
    if "scale_y" in d:
        kwargs["scale_y"] = float(d["scale_y"])
    if "tx" in d or "transform_x" in d:
        kwargs["transform_x"] = float(d.get("transform_x", d.get("tx")))
    if "ty" in d or "transform_y" in d:
        kwargs["transform_y"] = float(d.get("transform_y", d.get("ty")))
    if pos and len(pos) >= 2:
        kwargs.setdefault("transform_x", float(pos[0]))
        kwargs.setdefault("transform_y", float(pos[1]))
    return draft_mod.ClipSettings(**kwargs) if kwargs else None


def _is_font_free_hint(font_name: str) -> bool:
    low = font_name.lower()
    return any(kw in low for kw in FREE_COMMERCIAL_FONT_KEYWORDS)


def _apply_keyframes(draft_mod: Any, seg: Any, keyframes: list[dict[str, Any]]) -> None:
    for kf in keyframes:
        prop = _resolve_enum(draft_mod, ["KeyframeProperty"], str(kf["prop"]))
        t_us = _to_us(float(kf.get("time", 0.0)))
        val = float(kf["value"])
        seg.add_keyframe(prop, t_us, val)


def _compute_seg_timing(seg_cfg: dict[str, Any], cursor_s: float, label: str) -> tuple[float, float]:
    start_s = float(seg_cfg["start"]) if "start" in seg_cfg and seg_cfg["start"] is not None else cursor_s
    if "duration" in seg_cfg and seg_cfg["duration"] is not None:
        dur_s = float(seg_cfg["duration"])
    elif "end" in seg_cfg and seg_cfg["end"] is not None:
        dur_s = float(seg_cfg["end"]) - start_s
    else:
        raise ValueError(f"{label}: segment must specify 'duration' or 'end'.")
    if dur_s <= 0:
        raise ValueError(f"{label}: segment duration must be > 0 (got {dur_s}).")
    if start_s < 0:
        raise ValueError(f"{label}: segment start must be >= 0 (got {start_s}).")
    return start_s, dur_s


def _resolve_aux_file(raw_path: str, plan_dir: Path | None, media_root: Path | None) -> Path:
    p = Path(raw_path).expanduser()
    if p.is_absolute():
        return p.resolve()
    for base in (plan_dir, media_root, Path.cwd()):
        if base is not None:
            cand = (base / p).resolve()
            if cand.exists():
                return cand
    return ((plan_dir or media_root or Path.cwd()) / p).resolve()


def _apply_subtitle_rules(
    tracks_cfg: list[dict[str, Any]],
    plan: dict[str, Any],
    *,
    width: int,
    height: int,
    text_styles: dict[str, dict[str, Any]],
    plan_dir: Path | None,
    media_root: Path | None,
    cli_glossaries: list[str] | None = None,
) -> dict[str, Any] | None:
    sr = dict(plan.get("subtitle_rules") or {})
    if not sr and not cli_glossaries:
        return None

    # Import sibling subtitle_tools.py
    scripts_dir = str(Path(__file__).resolve().parent)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import subtitle_tools

    g_raw = sr.get("glossary")
    glossary_paths: list[str] = []
    if isinstance(g_raw, str) and g_raw.strip():
        glossary_paths.append(str(_resolve_aux_file(g_raw.strip(), plan_dir, media_root)))
    elif isinstance(g_raw, list):
        for item in g_raw:
            if str(item).strip():
                glossary_paths.append(str(_resolve_aux_file(str(item).strip(), plan_dir, media_root)))
    for cg in cli_glossaries or []:
        if str(cg).strip():
            glossary_paths.append(str(_resolve_aux_file(str(cg).strip(), plan_dir, media_root)))

    default_max = 13.0 if height > width else 18.0
    max_chars = float(sr.get("max_chars", default_max))
    single_line_mode = str(sr.get("single_line_mode", "auto"))
    min_seg_dur = float(sr.get("min_seg_dur", 0.65))
    min_font_size = float(sr.get("min_font_size", 3.6))
    strip_trailing_punct = bool(sr.get("strip_trailing_punct", False))
    auto_fix_near_terms = bool(sr.get("auto_fix_near_terms", False))
    replacements = sr.get("replacements") or {}
    terms = sr.get("terms") or []
    explicit_tracks = [str(x).lower() for x in (sr.get("apply_tracks") or [])]

    agg_report: dict[str, Any] = {
        "tracks_processed": [],
        "replacements_applied": 0,
        "segments_split": 0,
        "segments_shrunk": 0,
        "max_chars": max_chars,
        "single_line_mode": single_line_mode,
        "changes": [],
        "near_term_suspects": [],
    }

    for t_cfg in tracks_cfg:
        if str(t_cfg.get("type") or "").lower() != "text":
            continue
        t_name = str(t_cfg.get("name") or "")
        t_low = t_name.lower()
        if explicit_tracks:
            if t_low not in explicit_tracks:
                continue
        else:
            if not any(kw in t_low for kw in ("subtitle", "caption", "字幕")):
                continue

        raw_segs = list(t_cfg.get("segments") or [])
        if not raw_segs:
            continue

        # Normalize start/duration before passing to subtitle_tools
        norm_in: list[dict[str, Any]] = []
        cursor = 0.0
        for s_idx, rs in enumerate(raw_segs):
            s_s, d_s = _compute_seg_timing(rs, cursor, f"track[{t_name}].segments[{s_idx}]")
            cursor = s_s + d_s
            sc = dict(rs)
            sc["start"] = s_s
            sc["duration"] = d_s
            sc.pop("end", None)
            # Determine base font size from style preset if not set inline
            if "size" not in sc and isinstance(sc.get("style"), str) and sc["style"] in text_styles:
                sc.setdefault("_base_size_hint", text_styles[sc["style"]].get("size", 5.4))
            norm_in.append(sc)

        base_sz = float(
            sr.get("base_font_size")
            or (norm_in[0].get("size") or norm_in[0].get("_base_size_hint") or 5.4)
        )
        processed, rep = subtitle_tools.process_subtitles(
            norm_in,
            glossary_paths=glossary_paths,
            replacements=replacements,
            terms=terms,
            auto_fix_near_terms=auto_fix_near_terms,
            single_line_mode=single_line_mode,
            max_chars=max_chars,
            min_seg_dur=min_seg_dur,
            base_font_size=base_sz,
            min_font_size=min_font_size,
            strip_trailing_punct=strip_trailing_punct,
        )
        for p_seg in processed:
            p_seg.pop("_base_size_hint", None)
        t_cfg["segments"] = processed
        agg_report["tracks_processed"].append(t_name)
        agg_report["replacements_applied"] += rep["replacements_applied"]
        agg_report["segments_split"] += rep["segments_split"]
        agg_report["segments_shrunk"] += rep["segments_shrunk"]
        for ch in rep["changes"]:
            agg_report["changes"].append({"track": t_name, **ch})
        for sp in rep["near_term_suspects"]:
            agg_report["near_term_suspects"].append({"track": t_name, **sp})

    return agg_report


def _validate_and_apply_leaders(
    resolved_tracks: list[tuple[str, str, list[dict[str, Any]]]],
    plan: dict[str, Any],
    *,
    media_map: dict[str, str],
    media_root: Path | None,
    text_styles: dict[str, dict[str, Any]],
    used_track_names: set[str],
    plan_dir: Path | None,
    cli_leaders_file: str | None = None,
    warnings: list[str] | None = None,
) -> dict[str, Any] | None:
    l_cfg: dict[str, Any] = {}
    leaders_file = cli_leaders_file or plan.get("leaders_file")
    if leaders_file:
        lf_path = _resolve_aux_file(str(leaders_file), plan_dir, media_root)
        if not lf_path.exists():
            raise FileNotFoundError(f"Leaders roster file not found: {lf_path}")
        loaded = json.loads(lf_path.read_text(encoding="utf-8-sig"))
        if isinstance(loaded, list):
            l_cfg["roster"] = loaded
        elif isinstance(loaded, dict):
            l_cfg.update(loaded)
    if isinstance(plan.get("leaders"), dict):
        l_cfg.update(plan["leaders"])
    elif isinstance(plan.get("leaders"), list):
        l_cfg["roster"] = plan["leaders"]

    roster_raw = l_cfg.get("roster") or []
    if not roster_raw:
        return None

    strict = bool(l_cfg.get("strict", True))
    require_all = bool(l_cfg.get("require_all_leaders", True))
    auto_lt = bool(l_cfg.get("auto_lower_thirds", False))
    lt_track_name = str(l_cfg.get("lower_third_track", "LeaderTitles"))
    lt_format = str(l_cfg.get("lower_third_format", "{name}\n{title}"))
    lt_dur = float(l_cfg.get("lower_third_duration", 4.0))
    lt_offset = float(l_cfg.get("lower_third_offset", 0.3))
    lt_pos = l_cfg.get("lower_third_pos", [-0.52, -0.68])
    lt_style = l_cfg.get("lower_third_style")

    # 1. Validate roster integrity
    roster: list[dict[str, Any]] = []
    seen_orders: set[int] = set()
    for idx, entry in enumerate(roster_raw):
        if not isinstance(entry, dict):
            raise ValueError(f"leaders.roster[{idx}] must be an object.")
        order = int(entry.get("order", idx + 1))
        name = str(entry.get("name") or "").strip()
        title = str(entry.get("title") or "").strip()
        if order in seen_orders:
            raise ValueError(f"Duplicate leader order #{order} in leaders.roster.")
        if not name or not title:
            raise ValueError(f"leaders.roster[{idx}] must include non-empty 'name' and 'title'.")
        seen_orders.add(order)
        clips: list[str] = []
        if entry.get("clip"):
            clips.append(str(entry["clip"]).strip())
        for c in entry.get("clips") or []:
            if str(c).strip():
                clips.append(str(c).strip())
        roster.append({"order": order, "name": name, "title": title, "clips": clips})

    roster.sort(key=lambda r: r["order"])
    by_order = {r["order"]: r for r in roster}
    by_name = {r["name"]: r for r in roster}

    def _match_leader_for_video(seg_cfg: dict[str, Any]) -> dict[str, Any] | None:
        if seg_cfg.get("leader_order") is not None:
            o = int(seg_cfg["leader_order"])
            if o not in by_order:
                raise ValueError(f"{seg_cfg['_label']}: unknown leader_order #{o}.")
            return by_order[o]
        if seg_cfg.get("leader"):
            nm = str(seg_cfg["leader"]).strip()
            if nm not in by_name:
                raise ValueError(f"{seg_cfg['_label']}: unknown leader name {nm!r} (not in roster).")
            return by_name[nm]
        src_raw = str(seg_cfg.get("src") or "")
        src_path = str(_resolve_media_path(src_raw, media_map, media_root))
        src_name = Path(src_path).name.lower()
        for r in roster:
            for c in r["clips"]:
                if c == src_raw or c.lower() in src_name or c.lower() == Path(src_path).stem.lower():
                    return r
        return None

    # 2. Collect all leader video appearances across timeline sorted by start_us
    appearances: list[tuple[int, int, str, dict[str, Any], dict[str, Any]]] = []
    for t_type, t_name, norm_segs in resolved_tracks:
        if t_type != "video":
            continue
        for seg_cfg in norm_segs:
            if seg_cfg.get("allow_reappear") or seg_cfg.get("is_montage"):
                continue
            matched = _match_leader_for_video(seg_cfg)
            if matched is not None:
                appearances.append((seg_cfg["_start_us"], seg_cfg["_dur_us"], t_name, seg_cfg, matched))

    appearances.sort(key=lambda x: x[0])

    violations: list[str] = []
    first_seen: dict[int, tuple[int, int]] = {}
    max_seen_order = -1
    max_seen_info: tuple[int, dict[str, Any]] | None = None

    for start_us, dur_us, t_name, seg_cfg, ldr in appearances:
        o = ldr["order"]
        if o not in first_seen:
            first_seen[o] = (start_us, dur_us)
        if o < max_seen_order and max_seen_info is not None:
            prev_t, prev_ldr = max_seen_info
            violations.append(
                f"Leader protocol order violation: #{o} {ldr['name']} ({ldr['title']}) appears at {start_us/1e6:.3f}s "
                f"AFTER #{prev_ldr['order']} {prev_ldr['name']} ({prev_ldr['title']}) at {prev_t/1e6:.3f}s."
            )
        elif o > max_seen_order:
            max_seen_order = o
            max_seen_info = (start_us, ldr)

    # 3. Check missing leaders
    missing_leaders = [r for r in roster if r["order"] not in first_seen]
    if missing_leaders and require_all:
        miss_str = ", ".join(f"#{r['order']} {r['name']}({r['title']})" for r in missing_leaders)
        violations.append(f"Missing required leader(s) on timeline: {miss_str}.")
    elif missing_leaders and warnings is not None:
        miss_str = ", ".join(f"#{r['order']} {r['name']}" for r in missing_leaders)
        warnings.append(f"Leader(s) in roster not present on timeline: {miss_str}.")

    # 4. Check verbatim name + full title field lock on existing text tracks
    sep_re = re.compile(r"[\s|｜·•—\-/:：，,()（）【】]+")

    def _title_matches_full_field(txt: str, name: str, expected_title: str) -> bool:
        exp = expected_title.strip()
        if not exp:
            return True
        lines = [ln.strip() for ln in txt.splitlines() if ln.strip()]
        if len(lines) >= 2:
            # All non-name lines together form the full title field; NEVER match a single line while ignoring extra modifier lines (e.g. 常务\n副主任)
            if name in lines:
                non_name = [ln for ln in lines if ln != name]
            else:
                non_name = [ln.replace(name, " ", 1).strip() if name in ln else ln for ln in lines]
                non_name = [ln for ln in non_name if ln]
            if not non_name:
                return False
            joined_tight = "".join(non_name).strip()
            joined_space = " ".join(non_name).strip()
            return joined_tight == exp or joined_space == exp
        raw = lines[0] if lines else txt.strip()
        if name in raw:
            rem = raw.replace(name, " ", 1).strip()
            if sep_re.sub(" ", rem).strip() == exp:
                return True
            parts = [p for p in sep_re.split(rem) if p]
            if len(parts) == 1 and parts[0] == exp:
                return True
        return False

    for t_type, t_name, norm_segs in resolved_tracks:
        if t_type != "text":
            continue
        is_lt_track = t_name.lower() == lt_track_name.lower() or "leader" in t_name.lower() or "人名" in t_name
        for seg_cfg in norm_segs:
            if seg_cfg.get("skip_title_check"):
                continue
            txt = str(seg_cfg.get("text") or "")
            for r in roster:
                if r["name"] in txt:
                    looks_like_card = (
                        is_lt_track
                        or ("\n" in txt and len(txt) <= 45)
                        or (
                            len(txt) <= 30
                            and not any(p in txt for p in "。！？；")
                            and (r["title"] in txt or any(sep in txt for sep in (" ", "\t", "|", "｜", "·", "—", ":")))
                        )
                    )
                    if looks_like_card and not _title_matches_full_field(txt, r["name"], r["title"]):
                        violations.append(
                            f"Verbatim leader title mismatch on track {t_name!r} at {seg_cfg['_start_us']/1e6:.3f}s: "
                            f"found {txt!r}, expected exact title {r['title']!r} for {r['name']}."
                        )

    if violations and strict:
        raise ValueError(" | ".join(violations))
    if violations and warnings is not None:
        warnings.extend(violations)

    # 5. Optional standardized auto lower-thirds track
    lt_generated = 0
    if auto_lt and first_seen:
        if lt_track_name in used_track_names:
            raise ValueError(f"auto_lower_thirds track name {lt_track_name!r} already exists in plan.tracks.")
        default_lt_style: dict[str, Any] = {
            "font": "HarmonyOS_Sans_SC_Bold",
            "size": 6.2,
            "bold": True,
            "color": "#FFFFFF",
            "align": 0,
            "border": {"color": "#0A1426", "alpha": 0.9, "width": 18.0},
            "shadow": {"color": "#000000", "alpha": 0.75, "diffuse": 12.0, "distance": 4.0},
            "anim_in": "渐显",
            "anim_out": "渐隐",
            "anim_dur": 0.25,
        }
        lt_segs: list[dict[str, Any]] = []
        for r in roster:
            if r["order"] not in first_seen:
                continue
            s_us, d_us = first_seen[r["order"]]
            off_us = min(_to_us(lt_offset), max(0, d_us // 4))
            card_start = s_us + off_us
            card_dur = min(_to_us(lt_dur), max(500_000, d_us - off_us))
            card_txt = lt_format.format(order=r["order"], name=r["name"], title=r["title"])
            seg_obj: dict[str, Any] = {
                "text": card_txt,
                "style": lt_style if (isinstance(lt_style, str) and lt_style in text_styles) else default_lt_style,
                "pos": lt_pos,
                "_start_us": card_start,
                "_dur_us": card_dur,
                "_label": f"track[{lt_track_name}].leader#{r['order']}",
            }
            lt_segs.append(seg_obj)
            lt_generated += 1

        if lt_segs:
            used_track_names.add(lt_track_name)
            resolved_tracks.append(("text", lt_track_name, lt_segs))

    return {
        "ok": len(violations) == 0,
        "strict": strict,
        "roster_count": len(roster),
        "matched_appearances": len(appearances),
        "ordered_sequence": [
            {"order": r["order"], "name": r["name"], "title": r["title"], "first_sec": round(first_seen[r["order"]][0] / 1e6, 3)}
            for r in roster
            if r["order"] in first_seen
        ],
        "auto_lower_thirds_created": lt_generated,
        "violations": violations,
    }


def _validate_draft_name(draft_name: str, draft_root: Path) -> Path:
    """Validate draft_name is a single safe child directory name that cannot escape draft_root or alias another draft."""
    name = draft_name.strip()
    if not name:
        raise ValueError("Plan is missing required field 'draft_name'.")
    if name in (".", "..") or name.startswith("."):
        raise ValueError(f"Invalid draft_name {draft_name!r}: cannot be '.', '..', or hidden.")
    if any(sep in name for sep in ("/", "\\", "\x00")) or any(ord(ch) < 32 for ch in name):
        raise ValueError(f"Invalid draft_name {draft_name!r}: path separators and control characters are forbidden.")
    root_res = draft_root.expanduser().resolve()
    direct = root_res / name
    # Refuse symlinks (even if pointing to a sibling inside draft_root) so an alias can never overwrite another draft
    if direct.is_symlink():
        raise ValueError(
            f"Invalid draft_name {draft_name!r}: {direct} is a symlink alias (-> {direct.resolve()}); "
            "refusing to write through a draft symlink."
        )
    cand = direct.resolve()
    if cand != direct or cand.parent != root_res or cand == root_res:
        raise ValueError(f"Invalid draft_name {draft_name!r}: resolved path {cand} escapes or aliases another directory under {root_res}.")
    return direct


def _atomic_publish_draft_dir(staged_dir: Path, target_dir: Path, *, allow_replace: bool) -> None:
    """Atomically publish staged_dir -> target_dir, restoring old target_dir if replacement fails."""
    fs_atomic.publish_staged_directory(
        staged_dir, target_dir, allow_overwrite=allow_replace, ensure_parent=False,
        backup_prefix=".tmp_backup_",
        exists_message=(f"Draft already exists (refusing to overwrite): {target_dir}. "
                        "Use a new draft_name or pass --allow-replace."),
    )


def _validate_hard_cut_tails(segments: list[dict[str, Any]]) -> None:
    for segment in segments:
        protected = segment.get("hard_cut_tail", False)
        if not isinstance(protected, bool):
            raise ValueError(f"{segment['_label']}: hard_cut_tail must be true or false.")
        # JianYing attaches the transition to the outgoing segment.
        if protected and segment.get("transition"):
            raise ValueError(
                f"{segment['_label']}: hard_cut_tail conflicts with an outgoing transition; "
                "remove the transition to keep rejected source frames out of the cut."
            )


def _effective_text_style(seg: dict[str, Any], text_styles: dict[str, dict[str, Any]]) -> dict[str, Any]:
    raw = seg.get("style")
    style: dict[str, Any] = {}
    if isinstance(raw, str):
        if raw not in text_styles:
            raise ValueError(f"{seg['_label']}: unknown text_style {raw!r}.")
        style.update(text_styles[raw])
    elif isinstance(raw, dict):
        if raw.get("base") in text_styles:
            style.update(text_styles[raw["base"]])
        style.update(raw)
    for key in ("font", "size", "bold", "italic", "underline", "color", "alpha", "align",
                "letter_spacing", "line_spacing", "auto_wrapping", "max_line_width",
                "border", "shadow", "background", "allow_background", "word_art", "effect_id",
                "anim_in", "anim_out", "anim_dur", "anim_in_dur", "anim_out_dur", "anim_loop",
                "optical_center_punct", "title_safe", "role"):
        if seg.get(key) is not None:
            style[key] = seg[key]
    return style


def _estimate_text_box(seg: dict[str, Any], style: dict[str, Any], width: int, height: int, visual_width: Any):
    """Static, canvas-normalized estimate; alignment is inside the centered clip box."""
    if seg.get("layout_bbox") is not None:
        x, y, w, h = map(float, seg["layout_bbox"])
        if not (0 <= x < x + w <= 1 and 0 <= y < y + h <= 1):
            raise ValueError(f"{seg['_label']}: layout_bbox must be [x,y,width,height] inside the normalized canvas.")
        return x, y, x + w, y + h
    clip = seg.get("clip") or {}
    if seg.get("keyframes") or float(clip.get("rotation", 0)) or style.get("word_art") or style.get("effect_id"):
        return None  # Unknown glyph/position bounds; author a measured layout_bbox to validate this layer.
    lines = str(seg.get("text") or "").splitlines()
    if not lines or float(style.get("alpha", 1)) <= 0 or float(clip.get("alpha", 1)) <= 0:
        return None
    em = float(style.get("size", 6)) * height / 100
    if not math.isfinite(em) or em <= 0:
        raise ValueError(f"{seg['_label']}: text size must be positive and finite.")
    line_widths = [visual_width(s) * em + max(0, len(s) - 1) * max(0, float(style.get("letter_spacing", 0)))
                   for s in lines]
    nlines = len(lines)
    pixel_width = max(line_widths)
    if style.get("auto_wrapping"):
        wrap_at = width * float(style.get("max_line_width", .82))
        if not 0 < wrap_at <= width:
            raise ValueError(f"{seg['_label']}: max_line_width must be in (0, 1].")
        nlines = sum(max(1, math.ceil(w / wrap_at)) for w in line_widths)
        pixel_width = min(pixel_width, wrap_at)
    pixel_height = em * (1 + 1.15 * (nlines - 1)) + (nlines - 1) * max(0, float(style.get("line_spacing", 0)))
    px, py = seg.get("pos") or (0, 0)
    cx = (1 + float(clip.get("transform_x", clip.get("tx", px)))) / 2
    cy = (1 - float(clip.get("transform_y", clip.get("ty", py)))) / 2
    half_w = pixel_width * abs(float(clip.get("scale_x", clip.get("scale", 1)))) / (2 * width)
    half_h = pixel_height * abs(float(clip.get("scale_y", clip.get("scale", 1)))) / (2 * height)
    if not all(math.isfinite(v) for v in (cx, cy, half_w, half_h)):
        raise ValueError(f"{seg['_label']}: text bounds must be finite.")
    return cx - half_w, cy - half_h, cx + half_w, cy + half_h


def _validate_text_layout(resolved_tracks: list, text_styles: dict, width: int, height: int,
                          allow_tw_punct: bool, cards: list, warnings: list[str]) -> None:
    overlays = []
    for t_type, _, segments in resolved_tracks:
        if t_type != "text":
            continue
        for seg in segments:
            style = _effective_text_style(seg, text_styles)
            check_cjk_punctuation_font(str(seg.get("text") or ""), str(style.get("font") or ""),
                                       seg["_label"], allow_tw_punct)
            if seg.get("allow_text_overlap") is True:
                continue
            box = _estimate_text_box(seg, style, width, height, visual_width)
            if box is None:
                if seg.get("keyframes") or style.get("word_art") or style.get("effect_id") or (seg.get("clip") or {}).get("rotation"):
                    warnings.append(f"{seg['_label']}: exact text bounds unavailable; supply layout_bbox to check overlap.")
                continue
            start = seg["_start_us"]
            overlays.append((start, start + seg["_dur_us"], seg["_label"], box))
    for card in cards:
        seg = card["segment"]
        if not card["allow_overlap"]:
            start = seg["_start_us"]
            overlays.append((start, start + seg["_dur_us"], seg["_label"], card["box"]))
    active: list[tuple] = []
    for start, end, label, box in sorted(overlays):
        active = [row for row in active if row[0] > start]
        for _, other_label, other in active:
            # Pixel rounding and the approximate font metrics can produce 1–2 px edge noise.
            ix = min(box[2], other[2], 1) - max(box[0], other[0], 0)
            iy = min(box[3], other[3], 1) - max(box[1], other[1], 0)
            if ix * width > 2 and iy * height > 2:
                raise ValueError(
                    f"ERROR text layout overlap at {start / 1e6:.3f}s: {other_label} and {label}. "
                    "Separate the boxes or explicitly allow the intentional overlap."
                )
        active.append((end, label, box))


def _card_font(path: Path | None, size: int, index: int, content: str) -> Any:
    from PIL import ImageFont

    if path is None:
        windows_fonts = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
        paths = [
            Path("/System/Library/Fonts/Hiragino Sans GB.ttc"),
            windows_fonts / "msyh.ttc",
            Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
        ]
    else:
        paths = [path]
    for p in paths:
        if not p.is_file():
            continue
        font = ImageFont.truetype(str(p), size, index=index)
        # FreeType returns its .notdef mask for unrepresented Unicode characters.
        missing = font.getmask(chr(0x10FFFF))
        missing_mask = (missing.size, bytes(missing))
        if all((mask.size, bytes(mask)) != missing_mask for mask in
               (font.getmask(ch) for ch in set(content) if not ch.isspace())):
            return font
    if path is None and content.isascii():
        return ImageFont.load_default(size=size)
    raise ValueError("No lower_third font covers its text; provide font_path to a suitable local OTF/TTF/TTC.")


def _prepare_lower_thirds(raw: Any, width: int, height: int, plan_dir: Path | None,
                          media_root: Path | None, allow_tw_punct: bool) -> list:
    from PIL import Image, ImageDraw
    if raw is None or raw == []:
        return []
    if width <= 0 or height <= 0 or width * height > 35_400_000:
        raise ValueError("lower_third requires a supported positive canvas up to 35.4 megapixels.")
    specs = raw if isinstance(raw, list) else [raw]
    cards: list[dict[str, Any]] = []
    cursor = 0.0
    measure = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    for index, config in enumerate(specs, start=1):
        if not isinstance(config, dict):
            raise ValueError("lower_third must be an object or a list of objects.")
        label = f"lower_third[{index - 1}]"
        name = str(config.get("name") or "").strip()
        title = str(config.get("title") or "").strip()
        topic_role = str(config.get("topic_role") or "").strip()
        if topic_role and topic_role not in title:
            title = f"{title} · {topic_role}"
        if any(not s or len(s) > 120 or any(ord(ch) < 32 for ch in s) for s in (name, title)):
            raise ValueError(f"{label}: require a single-line name and title, each 1–120 characters.")
        start, dur = _compute_seg_timing(config, cursor, label)
        cursor = start + dur
        x, y = map(float, config.get("pos", (.07, .72)))
        sizes = (
            int(config.get("name_size", max(12, round(height * .052)))),
            int(config.get("title_size", max(10, round(height * .031)))),
        )
        if not (0 <= x < 1 and 0 <= y < 1 and all(8 <= size <= min(512, height) for size in sizes)):
            raise ValueError(f"{label}: pos must be normalized from the top left; sizes must fit the canvas.")
        font_path = _resolve_aux_file(str(config["font_path"]), plan_dir, media_root) if config.get("font_path") else None
        fonts = [_card_font(font_path, size, int(config.get("font_index", 0)), content)
                 for size, content in zip(sizes, (name, title), strict=True)]
        for font, body in zip(fonts, (name, title), strict=True):
            family = " ".join(font.getname()) if hasattr(font, "getname") else ""
            check_cjk_punctuation_font(body, f"{family} {font_path.name if font_path else ''}", label, allow_tw_punct)
        # Use measured ink bounds so the glyph edge, not the font bearing, aligns.
        x0, y0 = round(x * width), round(y * height)
        line_width, inset, gap = max(2, round(height * .004)), max(6, round(height * .014)), max(4, round(height * .009))
        text_x = x0 + line_width + inset
        bottom, right = y0, text_x
        glyphs = []
        for body, font, tint in zip((name, title), fonts, ((251, 248, 236, 255), (235, 231, 218, 255)), strict=True):
            left, top, stop_x, stop_y = measure.textbbox((0, 0), body, font=font)
            glyphs.append(((text_x - left, bottom - top), body, font, tint))
            right = max(right, text_x + stop_x - left)
            bottom += stop_y - top + gap
        bottom -= gap
        shadow_pad = max(1, round(height * .001)) + 1
        if right + shadow_pad > width or bottom + shadow_pad > height:
            raise ValueError(f"{label}: card exceeds the canvas; move it or reduce font size.")
        cards.append({
            "segment": {"_start_us": _to_us(start), "_dur_us": _to_us(dur), "_label": label,
                        "_lower_third_index": index - 1},
            "line": (x0, y0, x0 + line_width - 1, bottom - 1),
            "glyphs": glyphs,
            "box": (x0 / width, y0 / height, (right + shadow_pad) / width, (bottom + shadow_pad) / height),
            "allow_overlap": config.get("allow_text_overlap") is True,
            "relative_path": Path("generated") / f"lower_third_{index:03d}.png",
        })
    normalized = sorted(cards, key=lambda card: card["segment"]["_start_us"])
    for a, b in zip(normalized, normalized[1:]):
        s, t = a["segment"], b["segment"]
        if s["_start_us"] + s["_dur_us"] > t["_start_us"]:
            raise ValueError(f"Overlapping lower thirds: {s['_label']} and {t['_label']}.")
    return normalized


def _render_lower_third(card: dict, width: int, height: int, output: Path) -> None:
    from PIL import Image, ImageDraw

    image = Image.new("RGBA", (width, height))
    draw = ImageDraw.Draw(image)
    draw.rectangle(card["line"], fill=(187, 148, 91, 255))
    shift = max(1, round(height * .001))
    for (x, y), body, font, _ in card["glyphs"]:
        draw.text((x + shift, y + shift), body, font=font, fill=(0, 0, 0, 76))
    for xy, body, font, color in card["glyphs"]:
        draw.text(xy, body, font=font, fill=color)
    output.parent.mkdir(parents=True, exist_ok=True)
    image.save(output, format="PNG")


def _relocate_card_paths(stage: Path, destination: Path, cards: list) -> None:
    # Validate existing staging paths first, then rewrite only our generated material paths before rename.
    replacements = {str(stage / c["relative_path"]): str(destination / c["relative_path"]) for c in cards}
    for filename in ("draft_content.json", "draft_info.json"):
        path = stage / filename
        if not path.is_file():
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        materials = data.get("materials") or {}
        relocated = set()
        for item in (materials.get("videos") or []):
            if item.get("path") in replacements:
                old_path = item["path"]
                item["path"] = replacements[old_path]
                relocated.add(old_path)
        if filename == "draft_content.json" and relocated != set(replacements):
            raise ValueError("Generated lower_third assets were not registered in the staging draft.")
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def build_draft(plan: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    try:
        import pyJianYingDraft as draft
    except ImportError as exc:
        raise RuntimeError(
            "pyJianYingDraft is not installed in the active Python environment. "
            "Run with .venv/bin/python (macOS) or .venv\\Scripts\\python.exe (Windows)."
        ) from exc

    draft_name = str(plan.get("draft_name") or "").strip()
    width = int(plan.get("width", 1920))
    height = int(plan.get("height", 1080))
    fps = int(plan.get("fps", 30))
    draft_root = Path(args.root).expanduser().resolve()
    draft_dir = _validate_draft_name(draft_name, draft_root)

    if not args.dry_run and draft_dir.exists() and not args.allow_replace:
        raise FileExistsError(
            f"Draft already exists (refusing to overwrite): {draft_dir}. "
            "Use a new draft_name or pass --allow-replace."
        )

    media_root = Path(plan["media_root"]).expanduser().resolve() if plan.get("media_root") else None
    media_map: dict[str, str] = {str(k): str(v) for k, v in (plan.get("media") or {}).items()}
    color_profiles: dict[str, dict[str, Any]] = plan.get("color_profiles") or {}
    text_styles: dict[str, dict[str, Any]] = plan.get("text_styles") or {}
    allow_commercial_font = bool(plan.get("allow_commercial_font", False))
    allow_background_global = bool(plan.get("allow_background", False))
    user_data_root = _default_user_data_root(draft_root, getattr(args, "user_data", None))
    pending_word_arts: list[dict[str, Any]] = []

    tracks_cfg: list[dict[str, Any]] = list(plan.get("tracks") or [])
    # Optional convenience top-level SRT subtitle import
    if plan.get("subtitles_srt"):
        srt_cfg = plan["subtitles_srt"]
        if isinstance(srt_cfg, str):
            srt_cfg = {"path": srt_cfg}
        srt_path = _resolve_media_path(srt_cfg["path"], media_map, media_root)
        if not srt_path.exists():
            raise FileNotFoundError(f"SRT file not found: {srt_path}")
        srt_segs = _parse_srt(srt_path)
        for s in srt_segs:
            if "style" in srt_cfg:
                s["style"] = srt_cfg["style"]
            if "pos" in srt_cfg:
                s["pos"] = srt_cfg["pos"]
        tracks_cfg.append({"type": "text", "name": srt_cfg.get("track", "Subtitles"), "segments": srt_segs})

    plan_dir = Path(args.plan).expanduser().resolve().parent if (getattr(args, "plan", None) and args.plan != "-") else None
    allow_tw_punct = bool(getattr(args, "allow_tw_punct", False) or plan.get("allow_tw_punct") is True)
    cards = _prepare_lower_thirds(plan.get("lower_third"), width, height, plan_dir, media_root, allow_tw_punct)
    if not tracks_cfg and not cards:
        raise ValueError("Plan has no tracks defined.")
    subtitle_report = _apply_subtitle_rules(
        tracks_cfg,
        plan,
        width=width,
        height=height,
        text_styles=text_styles,
        plan_dir=plan_dir,
        media_root=media_root,
        cli_glossaries=getattr(args, "glossary", None),
    )

    warnings: list[str] = []
    mat_cache_video: dict[str, Any] = {}
    mat_cache_audio: dict[str, Any] = {}

    def _get_video_mat(path: Path) -> Any:
        key = str(path)
        if key not in mat_cache_video:
            if not path.exists():
                raise FileNotFoundError(f"Missing video/image media: {path}")
            mat_cache_video[key] = draft.VideoMaterial(key)
        return mat_cache_video[key]

    def _get_audio_mat(path: Path) -> Any:
        key = str(path)
        if key not in mat_cache_audio:
            if not path.exists():
                raise FileNotFoundError(f"Missing audio media: {path}")
            mat_cache_audio[key] = draft.AudioMaterial(key)
        return mat_cache_audio[key]

    # Pre-validate all tracks, segments, overlaps, paths, enums before touching disk
    track_summaries: list[dict[str, Any]] = []
    max_end_us = 0
    used_track_names: set[str] = set()
    resolved_tracks: list[tuple[str, str, list[dict[str, Any]]]] = []

    for t_idx, t_cfg in enumerate(tracks_cfg):
        t_type = str(t_cfg.get("type") or "").lower().strip()
        if t_type not in ("video", "audio", "text"):
            raise ValueError(f"tracks[{t_idx}]: unsupported track type {t_type!r} (expected video/audio/text).")
        t_name = str(t_cfg.get("name") or f"{t_type.capitalize()}Track_{t_idx + 1}")
        if t_name in used_track_names:
            raise ValueError(f"Duplicate track name: {t_name!r}")
        used_track_names.add(t_name)

        segs = list(t_cfg.get("segments") or [])
        cursor_s = 0.0
        spans: list[tuple[int, int, int]] = []
        norm_segs: list[dict[str, Any]] = []
        for s_idx, raw_seg in enumerate(segs):
            label = f"track[{t_name}].segments[{s_idx}]"
            start_s, dur_s = _compute_seg_timing(raw_seg, cursor_s, label)
            start_us = _to_us(start_s)
            dur_us = _to_us(dur_s)
            end_us = start_us + dur_us
            cursor_s = end_us / 1_000_000.0
            spans.append((start_us, end_us, s_idx))
            max_end_us = max(max_end_us, end_us)

            seg_copy = dict(raw_seg)
            seg_copy["_start_us"] = start_us
            seg_copy["_dur_us"] = dur_us
            seg_copy["_label"] = label
            norm_segs.append(seg_copy)

        # Strict overlap check before building
        spans.sort(key=lambda x: (x[0], x[1]))
        for (s1, e1, i1), (s2, e2, i2) in zip(spans, spans[1:]):
            if s2 < e1:
                raise ValueError(
                    f"Overlap on track {t_name!r}: segment[{i1}] ends at {e1/1e6:.3f}s, "
                    f"segment[{i2}] starts at {s2/1e6:.3f}s (overlap {(e1-s2)/1e6:.3f}s)."
                )
        if t_type == "video":
            _validate_hard_cut_tails(norm_segs)
        resolved_tracks.append((t_type, t_name, norm_segs))

    # Government/conference leader protocol order & verbatim title redline enforcement
    leaders_report = _validate_and_apply_leaders(
        resolved_tracks,
        plan,
        media_map=media_map,
        media_root=media_root,
        text_styles=text_styles,
        used_track_names=used_track_names,
        plan_dir=plan_dir,
        cli_leaders_file=getattr(args, "leaders", None),
        warnings=warnings,
    )

    interview_report = validate_interview_plan(plan, width, height, resolved_tracks)
    preset = plan.get("editorial_preset")
    preset_enabled = isinstance(preset, str) and preset in PRESETS
    title_report = prepare_title_layout(
        resolved_tracks, text_styles, width, height, _effective_text_style,
        auto_optical=preset_enabled,
        check_mobile=preset_enabled or plan.get("check_mobile_font") is True or getattr(args, "check_mobile_font", False),
    )
    if title_report:
        warnings.extend(title_report["spacing_warnings"])
        warnings.extend(title_report.get("mobile_warnings", []))
    if interview_report:
        warnings.extend(warning for warning in interview_report["warnings"] if warning.startswith("WARN "))
    visual_report = None
    if getattr(args, "check_visual", False):
        if __package__:
            from .visual_audit import audit_visual_broll
        else:
            from visual_audit import audit_visual_broll
        visual_report = audit_visual_broll(
            resolved_tracks,
            resolve_media=lambda src: _resolve_media_path(src, media_map, media_root),
            threshold=getattr(args, "visual_threshold", 6),
        )
        warnings.extend(visual_report["warnings"])
    _validate_text_layout(resolved_tracks, text_styles, width, height, allow_tw_punct, cards, warnings)
    cards_track = "LowerThirdCards"
    if cards:
        if cards_track in used_track_names:
            raise ValueError(f"Track name {cards_track!r} is reserved when lower_third is used.")
        resolved_tracks.append(("video", cards_track, [c["segment"] for c in cards]))
    card_map = {c["segment"]["_lower_third_index"]: c for c in cards}

    # Build script (in-memory during dry_run, or inside an isolated staging dir before atomic publish)
    stage_root: Path | None = None
    stage_draft_dir: Path | None = None
    if args.dry_run:
        script = draft.ScriptFile(width, height, fps, maintrack_adsorb=True)
    else:
        draft_root.mkdir(parents=True, exist_ok=True)
        stage_root = fs_atomic.create_staging_dir(draft_root, prefix=f".tmp_build_{os.getpid()}_")
        stage_draft_dir = stage_root / draft_name
        folder = draft.DraftFolder(str(stage_root))
        script = folder.create_draft(draft_name, width, height, fps=fps, allow_replace=True)

    track_type_enum = {
        "video": draft.TrackType.video,
        "audio": draft.TrackType.audio,
        "text": draft.TrackType.text,
    }
    total_transitions = 0
    total_filters = 0
    actual_max_end_us = 0

    try:
        for t_type, t_name, norm_segs in resolved_tracks:
            script.append_track(draft.TrackSpec(track_type_enum[t_type], name=t_name))
            for seg_cfg in norm_segs:
                label = seg_cfg["_label"]
                start_us = seg_cfg["_start_us"]
                dur_us = seg_cfg["_dur_us"]

                if t_type == "video":
                    if cards and t_name == cards_track:
                        card = card_map[seg_cfg["_lower_third_index"]]
                        if args.dry_run:
                            actual_max_end_us = max(actual_max_end_us, start_us + dur_us)
                            continue
                        assert stage_draft_dir is not None
                        path = stage_draft_dir / card["relative_path"]
                        _render_lower_third(card, width, height, path)
                    else:
                        path = _resolve_media_path(str(seg_cfg["src"]), media_map, media_root)
                    mat = _get_video_mat(path)
                    speed = float(seg_cfg.get("speed", 1.0))
                    if speed <= 0:
                        raise ValueError(f"{label}: speed must be > 0 (got {speed}).")
                    src_start_us = _to_us(float(seg_cfg.get("src_start", 0.0)))
                    src_dur_us = _to_us((dur_us / 1_000_000.0) * speed)
                    is_image = getattr(mat, "material_type", "") == "photo"
                    if not is_image and mat.duration > 0 and (src_start_us + src_dur_us) > mat.duration + 20_000:
                        raise ValueError(
                            f"{label}: source overflow on {path.name}: "
                            f"src_start={src_start_us/1e6:.3f}s + src_dur={src_dur_us/1e6:.3f}s "
                            f"> file_duration={mat.duration/1e6:.3f}s."
                        )
                    if not is_image and mat.duration > 0 and (src_start_us + src_dur_us) > mat.duration:
                        src_dur_us = max(1, mat.duration - src_start_us)

                    clip_settings = _build_clip_settings(draft, seg_cfg.get("clip"), seg_cfg.get("pos"))
                    volume = float(seg_cfg.get("volume", 0.0))
                    seg = draft.VideoSegment(
                        mat,
                        draft.Timerange(start_us, dur_us),
                        source_timerange=None if is_image else draft.Timerange(src_start_us, src_dur_us),
                        speed=speed if abs(speed - 1.0) > 1e-4 else None,
                        volume=volume,
                        clip_settings=clip_settings,
                    )

                    # Color profile + per-segment tonal overrides
                    prof: dict[str, Any] = {}
                    if seg_cfg.get("color_profile"):
                        pname = str(seg_cfg["color_profile"])
                        if pname not in color_profiles:
                            raise ValueError(f"{label}: unknown color_profile {pname!r}.")
                        prof.update(color_profiles[pname])
                    for k in ("brightness", "contrast", "saturation", "filter", "filter_intensity"):
                        if k in seg_cfg and seg_cfg[k] is not None:
                            prof[k] = seg_cfg[k]

                    if prof.get("filter"):
                        f_cfg = prof["filter"]
                        if isinstance(f_cfg, dict):
                            f_enum = _resolve_enum(draft, ["FilterType"], str(f_cfg["name"]))
                            f_int = float(f_cfg.get("intensity", prof.get("filter_intensity", 35.0)))
                        else:
                            f_enum = _resolve_enum(draft, ["FilterType"], str(f_cfg))
                            f_int = float(prof.get("filter_intensity", 35.0))
                        seg.add_filter(f_enum, intensity=f_int)
                        total_filters += 1

                    for prop_name in ("brightness", "contrast", "saturation"):
                        if prop_name in prof and prof[prop_name] is not None:
                            seg.add_keyframe(getattr(draft.KeyframeProperty, prop_name), 0, float(prof[prop_name]))

                    # Optional video effect(s)
                    effects = seg_cfg.get("effects") or ([seg_cfg["effect"]] if seg_cfg.get("effect") else [])
                    for eff in effects:
                        eff_name = eff["name"] if isinstance(eff, dict) else str(eff)
                        eff_enum = _resolve_enum(draft, ["VideoSceneEffectType", "VideoCharacterEffectType"], eff_name)
                        seg.add_effect(eff_enum)

                    # Optional Ken Burns zoom shorthand: [z0, z1]
                    if seg_cfg.get("zoom"):
                        z0, z1 = float(seg_cfg["zoom"][0]), float(seg_cfg["zoom"][1])
                        seg.add_keyframe(draft.KeyframeProperty.uniform_scale, 0, z0)
                        seg.add_keyframe(draft.KeyframeProperty.uniform_scale, dur_us, z1)

                    # Optional arbitrary keyframes
                    if seg_cfg.get("keyframes"):
                        _apply_keyframes(draft, seg, seg_cfg["keyframes"])

                    # Optional animations
                    anims = seg_cfg.get("animations") or {}
                    if anims.get("intro"):
                        seg.add_animation(_resolve_enum(draft, ["IntroType"], str(anims["intro"])))
                    if anims.get("outro"):
                        seg.add_animation(_resolve_enum(draft, ["OutroType"], str(anims["outro"])))
                    if anims.get("group"):
                        seg.add_animation(_resolve_enum(draft, ["GroupAnimationType"], str(anims["group"])))

                    # Optional audio fade on video clip
                    fin = float(seg_cfg.get("fade_in", 0.0))
                    fout = float(seg_cfg.get("fade_out", 0.0))
                    if volume > 0 and (fin > 0 or fout > 0) and hasattr(seg, "add_fade"):
                        seg.add_fade(_to_us(fin), _to_us(fout))

                    # CRITICAL RULE: register transition BEFORE script.add_segment
                    if seg_cfg.get("transition"):
                        tr = seg_cfg["transition"]
                        if isinstance(tr, str):
                            tr_name, tr_dur = tr, 0.25
                        else:
                            tr_name = str(tr["name"])
                            tr_dur = float(tr.get("duration", 0.25))
                        tr_enum = _resolve_enum(draft, ["TransitionType"], tr_name)
                        seg.add_transition(tr_enum, duration=_to_us(tr_dur))
                        total_transitions += 1

                    script.add_segment(seg, t_name)
                    actual_max_end_us = max(actual_max_end_us, start_us + dur_us)

                elif t_type == "audio":
                    path = _resolve_media_path(str(seg_cfg["src"]), media_map, media_root)
                    mat = _get_audio_mat(path)
                    speed = float(seg_cfg.get("speed", 1.0))
                    src_start_us = _to_us(float(seg_cfg.get("src_start", 0.0)))
                    src_dur_us = _to_us((dur_us / 1_000_000.0) * speed)
                    if mat.duration > 0 and (src_start_us + src_dur_us) > mat.duration:
                        if seg_cfg.get("clamp_to_source", True):
                            avail = max(1, mat.duration - src_start_us)
                            src_dur_us = avail
                            dur_us = int(round(avail / speed))
                        else:
                            raise ValueError(
                                f"{label}: audio source overflow on {path.name} "
                                f"({(src_start_us + src_dur_us)/1e6:.3f}s > {mat.duration/1e6:.3f}s)."
                            )
                    seg = draft.AudioSegment(
                        mat,
                        draft.Timerange(start_us, dur_us),
                        source_timerange=draft.Timerange(src_start_us, src_dur_us),
                        speed=speed if abs(speed - 1.0) > 1e-4 else None,
                        volume=float(seg_cfg.get("volume", 1.0)),
                    )
                    fin = float(seg_cfg.get("fade_in", 0.0))
                    fout = float(seg_cfg.get("fade_out", 0.0))
                    if fin > 0 or fout > 0:
                        seg.add_fade(_to_us(fin), _to_us(fout))
                    if seg_cfg.get("keyframes"):
                        _apply_keyframes(draft, seg, seg_cfg["keyframes"])
                    script.add_segment(seg, t_name)
                    actual_max_end_us = max(actual_max_end_us, start_us + dur_us)

                elif t_type == "text":
                    text_body = str(seg_cfg.get("text") or "")
                    if not text_body:
                        raise ValueError(f"{label}: text segment has empty 'text'.")
                    style_cfg = _effective_text_style(seg_cfg, text_styles)

                    font_enum = None
                    if style_cfg.get("font"):
                        font_name = str(style_cfg["font"])
                        font_enum = _resolve_enum(draft, ["FontType"], font_name)
                        if not allow_commercial_font and not _is_font_free_hint(font_name):
                            warnings.append(
                                f"Font {font_name!r} on {label} is not in the built-in free-commercial whitelist; "
                                "confirm commercial license or JianYing membership coverage."
                            )

                    ts_kwargs: dict[str, Any] = {
                        "size": float(style_cfg.get("size", 6.0)),
                        "bold": bool(style_cfg.get("bold", False)),
                        "italic": bool(style_cfg.get("italic", False)),
                        "underline": bool(style_cfg.get("underline", False)),
                        "color": _parse_color(style_cfg.get("color"), (1.0, 1.0, 1.0)),
                        "alpha": float(style_cfg.get("alpha", 1.0)),
                        "align": int(style_cfg.get("align", 1)),
                        "letter_spacing": native_spacing(style_cfg.get("letter_spacing", 0), label),
                        "line_spacing": int(style_cfg.get("line_spacing", 0)),
                        "auto_wrapping": bool(style_cfg.get("auto_wrapping", False)),
                        "max_line_width": float(style_cfg.get("max_line_width", 0.82)),
                    }
                    text_style = draft.TextStyle(**ts_kwargs)

                    border_obj = None
                    if style_cfg.get("border"):
                        b = style_cfg["border"]
                        border_obj = draft.TextBorder(
                            alpha=float(b.get("alpha", 1.0)),
                            color=_parse_color(b.get("color"), (0.0, 0.0, 0.0)),
                            width=float(b.get("width", 24.0)),
                        )

                    shadow_obj = None
                    if style_cfg.get("shadow"):
                        sh = style_cfg["shadow"]
                        shadow_obj = draft.TextShadow(
                            alpha=float(sh.get("alpha", 0.8)),
                            color=_parse_color(sh.get("color"), (0.0, 0.0, 0.0)),
                            diffuse=float(sh.get("diffuse", 15.0)),
                            distance=float(sh.get("distance", 5.0)),
                            angle=float(sh.get("angle", -45.0)),
                        )

                    bg_obj = None
                    if style_cfg.get("background"):
                        bg = style_cfg["background"]
                        bg_obj = draft.TextBackground(
                            color=_color_to_hex(bg.get("color"), "#000000"),
                            style=int(bg.get("style", 1)),
                            alpha=float(bg.get("alpha", 0.75)),
                            round_radius=float(bg.get("round_radius", 0.15)),
                            height=float(bg.get("height", 0.14)),
                            width=float(bg.get("width", 0.14)),
                        )
                        if not (allow_background_global or bool(style_cfg.get("allow_background", False))):
                            warnings.append(
                                f"Text segment on {label} uses a solid TextBackground box; prefer JianYing native word_art (花字) unless a box/pill was explicitly requested."
                            )

                    clip_settings = _build_clip_settings(draft, seg_cfg.get("clip"), seg_cfg.get("pos"))
                    seg = draft.TextSegment(
                        text_body,
                        draft.Timerange(start_us, dur_us),
                        font=font_enum,
                        style=text_style,
                        border=border_obj,
                        shadow=shadow_obj,
                        background=bg_obj,
                        clip_settings=clip_settings,
                    )

                    raw_wa = style_cfg.get("word_art") or style_cfg.get("effect_id")
                    if raw_wa:
                        if isinstance(raw_wa, dict):
                            wa_id = str(raw_wa.get("id") or raw_wa.get("effect_id") or "").strip()
                            wa_name = str(raw_wa.get("name") or "").strip()
                            wa_path = raw_wa.get("path")
                        else:
                            wa_id = str(raw_wa).strip()
                            wa_name = ""
                            wa_path = None
                        if wa_id:
                            seg.add_effect(wa_id)
                            pkg = _resolve_word_art_package(wa_id, user_data_root, wa_path)
                            if pkg is None:
                                warnings.append(
                                    f"Native word_art {wa_id!r} on {label} was not found in local Cache/artistEffect "
                                    f"({user_data_root / 'Cache/artistEffect'}); run draft_tools.py list-word-arts or click it once in JianYing."
                                )
                                pending_word_arts.append({
                                    "text_material_id": seg.material_id,
                                    "effect_global_id": seg.effect.global_id,
                                    "effect_id": wa_id,
                                    "name": wa_name,
                                    "hash_dir": None,
                                    "style_data": None,
                                    "has_explicit_bg": bool(bg_obj is not None),
                                })
                            else:
                                wa_hash_dir, wa_style_data = pkg
                                pending_word_arts.append({
                                    "text_material_id": seg.material_id,
                                    "effect_global_id": seg.effect.global_id,
                                    "effect_id": wa_id,
                                    "name": wa_name,
                                    "hash_dir": wa_hash_dir,
                                    "style_data": wa_style_data,
                                    "has_explicit_bg": bool(bg_obj is not None),
                                })

                    if style_cfg.get("anim_in"):
                        seg.add_animation(
                            _resolve_enum(draft, ["TextIntro"], str(style_cfg["anim_in"])),
                            duration=animation_duration(style_cfg, "in", label, draft.tim),
                        )
                    if style_cfg.get("anim_out"):
                        seg.add_animation(
                            _resolve_enum(draft, ["TextOutro"], str(style_cfg["anim_out"])),
                            duration=animation_duration(style_cfg, "out", label, draft.tim),
                        )
                    if style_cfg.get("anim_loop"):
                        seg.add_animation(_resolve_enum(draft, ["TextLoopAnim"], str(style_cfg["anim_loop"])))
                    if seg_cfg.get("keyframes"):
                        _apply_keyframes(draft, seg, seg_cfg["keyframes"])

                    script.add_segment(seg, t_name)
                    actual_max_end_us = max(actual_max_end_us, start_us + dur_us)

            track_summaries.append({"type": t_type, "name": t_name, "segments": len(norm_segs)})

        effective_duration_us = int(getattr(script, "duration", 0) or 0) or actual_max_end_us
        if actual_max_end_us > 0 and effective_duration_us != actual_max_end_us:
            effective_duration_us = actual_max_end_us

        result: dict[str, Any] = {
            "ok": True,
            "dry_run": bool(args.dry_run),
            "draft_name": draft_name,
            "draft_dir": str(draft_dir),
            "resolution": f"{width}x{height}",
            "fps": fps,
            "duration_sec": round(effective_duration_us / 1_000_000.0, 3),
            "track_count": len(track_summaries),
            "tracks": track_summaries,
            "transitions_count": total_transitions,
            "filters_count": total_filters,
            "word_arts_count": len(pending_word_arts),
            "warnings": sorted(set(warnings)),
        }
        if subtitle_report is not None:
            result["subtitle_report"] = subtitle_report
        if leaders_report is not None:
            result["leaders_report"] = leaders_report

        if title_report is not None:
            result["title_layout"] = title_report
        if interview_report is not None:
            result["interview"] = interview_report
        if visual_report is not None:
            result["visual_audit"] = visual_report
        if cards:
            result["lower_thirds"] = [
                {"path": str(draft_dir / c["relative_path"]), "bbox": c["box"]}
                for c in cards
            ]

        if args.dry_run:
            return result

        assert stage_root is not None and stage_draft_dir is not None
        script.save()
        if pending_word_arts:
            _inject_word_arts_into_draft(stage_draft_dir / "draft_content.json", pending_word_arts)

        # Run sync-info & validate inside staging directory BEFORE publishing to draft_dir
        draft_tools = Path(__file__).resolve().parent / "draft_tools.py"
        if not args.skip_sync and draft_tools.exists():
            sync_proc = subprocess.run(
                [sys.executable, str(draft_tools), "--root", str(stage_root), "sync-info", str(stage_draft_dir)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env={**os.environ, "PYTHONUTF8": "1"},
            )
            result["sync_info"] = {
                "ok": sync_proc.returncode == 0,
                "output": (sync_proc.stdout or sync_proc.stderr).strip(),
            }
            if sync_proc.returncode != 0:
                result["ok"] = False

        if result["ok"] and not args.skip_validate and draft_tools.exists():
            val_proc = subprocess.run(
                [sys.executable, str(draft_tools), "--root", str(stage_root), "validate", str(stage_draft_dir), "--json"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env={**os.environ, "PYTHONUTF8": "1"},
            )
            try:
                val_json = json.loads(val_proc.stdout)
                if isinstance(val_json, dict):
                    val_json["draft_dir"] = str(draft_dir)
                result["validate"] = val_json
            except Exception:
                result["validate"] = {"ok": val_proc.returncode == 0, "raw": (val_proc.stdout or val_proc.stderr).strip()}
            if val_proc.returncode != 0:
                result["ok"] = False

        if result["ok"]:
            if cards:
                _relocate_card_paths(stage_draft_dir, draft_dir, cards)
            _atomic_publish_draft_dir(stage_draft_dir, draft_dir, allow_replace=args.allow_replace)
        return result
    finally:
        if stage_root is not None and stage_root.exists():
            shutil.rmtree(stage_root, ignore_errors=True)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Declarative JSON-to-JianYing-Draft builder (pyJianYingDraft 0.3.1).")
    p.add_argument("--plan", help="Path to plan.json (or '-' to read JSON from stdin).")
    p.add_argument("--root", default=str(_default_draft_root()), help="JianyingPro draft root directory.")
    p.add_argument("--user-data", help="Optional override for JianyingPro User Data directory (for Cache/artistEffect native word-arts).")
    p.add_argument("--glossary", action="append", default=[], help="Optional extra glossary .txt/.json file for subtitle typo fixing.")
    p.add_argument("--leaders", help="Optional leaders.json roster file for strict protocol order & title redline validation.")
    p.add_argument("--allow-tw-punct", action="store_true", help="Explicitly allow TW/HK centered punctuation fonts on Chinese text.")
    p.add_argument("--allow-replace", action="store_true", help="Allow overwriting an existing draft folder.")
    p.add_argument("--dry-run", action="store_true", help="Validate plan, paths, enums, and overlaps without writing files.")
    p.add_argument("--check-mobile-font", action="store_true", help="Warn about mobile legibility for known title/caption roles.")
    p.add_argument("--check-visual", action="store_true", help="Compare B-roll midpoint frames offline; use with --dry-run for read-only review.")
    p.add_argument("--visual-threshold", type=int, choices=range(65), metavar="0..64", default=6, help="Maximum dHash distance considered similar (default 6).")
    p.add_argument("--skip-sync", action="store_true", help="Skip automatic draft_tools.py sync-info.")
    p.add_argument("--skip-validate", action="store_true", help="Skip automatic draft_tools.py validate.")
    p.add_argument("--schema", action="store_true", help="Print a complete example plan.json schema and exit.")
    return p


def main() -> int:
    if IS_WIN and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    parser = build_parser()
    args = parser.parse_args()
    if args.schema:
        print(json.dumps(EXAMPLE_SCHEMA, ensure_ascii=False, indent=2))
        return 0
    if not args.plan:
        return _emit({"ok": False, "error": "Missing --plan <plan.json> (or pass --schema to view example)."}, code=1)
    try:
        raw_text = sys.stdin.read() if args.plan == "-" else Path(args.plan).expanduser().read_text(encoding="utf-8")
        plan = json.loads(raw_text)
        res = build_draft(plan, args)
        return _emit(res, code=0 if res.get("ok") else 1)
    except TitleRulesError as exc:
        return _emit({
            "ok": False, "error": str(exc), "title_layout": exc.title_report,
            "warnings": exc.title_report["spacing_warnings"] + exc.title_report.get("mobile_warnings", []),
        }, code=1)
    except Exception as exc:
        return _emit({"ok": False, "error": str(exc)}, code=1)


if __name__ == "__main__":
    raise SystemExit(main())
