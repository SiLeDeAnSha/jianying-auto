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
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

IS_WIN = sys.platform == "win32"

FREE_COMMERCIAL_FONT_KEYWORDS = (
    "思源",
    "阿里",
    "站酷",
    "台北黑体",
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
    "draft_name": "示例项目_30秒精剪版",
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
            "font": "台北黑体_Bold",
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
            "font": "台北黑体_Bold",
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
    text = srt_path.read_text(encoding="utf-8-sig")
    blocks = re.split(r"\r?\n\r?\n+", text.strip())
    items: list[dict[str, Any]] = []
    ts_re = re.compile(
        r"(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})"
    )
    for blk in blocks:
        lines = [ln.strip() for ln in blk.splitlines() if ln.strip()]
        if len(lines) < 2:
            continue
        ts_idx = 0 if ts_re.search(lines[0]) else 1
        if ts_idx >= len(lines):
            continue
        m = ts_re.search(lines[ts_idx])
        if not m:
            continue
        h1, m1, s1, ms1, h2, m2, s2, ms2 = m.groups()
        start = int(h1) * 3600 + int(m1) * 60 + int(s1) + int(ms1.ljust(3, "0")) / 1000.0
        end = int(h2) * 3600 + int(m2) * 60 + int(s2) + int(ms2.ljust(3, "0")) / 1000.0
        body = "\n".join(lines[ts_idx + 1 :]).strip()
        if body and end > start:
            items.append({"text": body, "start": round(start, 3), "duration": round(end - start, 3)})
    return items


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


def build_draft(plan: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    try:
        import pyJianYingDraft as draft
    except ImportError as exc:
        raise RuntimeError(
            "pyJianYingDraft is not installed in the active Python environment. "
            "Run with .venv/bin/python (macOS) or .venv\\Scripts\\python.exe (Windows)."
        ) from exc

    draft_name = str(plan.get("draft_name") or "").strip()
    if not draft_name:
        raise ValueError("Plan is missing required field 'draft_name'.")
    width = int(plan.get("width", 1920))
    height = int(plan.get("height", 1080))
    fps = int(plan.get("fps", 30))
    draft_root = Path(args.root).expanduser().resolve()
    draft_dir = draft_root / draft_name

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

    if not tracks_cfg:
        raise ValueError("Plan has no tracks defined.")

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
        resolved_tracks.append((t_type, t_name, norm_segs))

    # Build script (in-memory during dry_run using ScriptFile, or real DraftFolder on build)
    if args.dry_run:
        script = draft.ScriptFile(width, height, fps, maintrack_adsorb=True)
    else:
        draft_root.mkdir(parents=True, exist_ok=True)
        folder = draft.DraftFolder(str(draft_root))
        script = folder.create_draft(draft_name, width, height, fps=fps, allow_replace=args.allow_replace)

    track_type_enum = {
        "video": draft.TrackType.video,
        "audio": draft.TrackType.audio,
        "text": draft.TrackType.text,
    }
    total_transitions = 0
    total_filters = 0

    for t_type, t_name, norm_segs in resolved_tracks:
        script.append_track(draft.TrackSpec(track_type_enum[t_type], name=t_name))
        for seg_cfg in norm_segs:
            label = seg_cfg["_label"]
            start_us = seg_cfg["_start_us"]
            dur_us = seg_cfg["_dur_us"]

            if t_type == "video":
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

            elif t_type == "text":
                text_body = str(seg_cfg.get("text") or "")
                if not text_body:
                    raise ValueError(f"{label}: text segment has empty 'text'.")
                style_cfg: dict[str, Any] = {}
                raw_style = seg_cfg.get("style")
                if isinstance(raw_style, str):
                    if raw_style not in text_styles:
                        raise ValueError(f"{label}: unknown text_style {raw_style!r}.")
                    style_cfg.update(text_styles[raw_style])
                elif isinstance(raw_style, dict):
                    if raw_style.get("base") and raw_style["base"] in text_styles:
                        style_cfg.update(text_styles[raw_style["base"]])
                    style_cfg.update(raw_style)
                # Direct segment overrides
                for k in ("font", "size", "bold", "italic", "underline", "color", "alpha", "align", "border", "shadow", "background", "anim_in", "anim_out", "anim_dur"):
                    if k in seg_cfg and seg_cfg[k] is not None:
                        style_cfg[k] = seg_cfg[k]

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
                    "letter_spacing": int(style_cfg.get("letter_spacing", 0)),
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

                anim_dur = style_cfg.get("anim_dur", 0.25)
                anim_dur_us = _to_us(float(anim_dur)) if isinstance(anim_dur, (int, float)) else str(anim_dur)
                if style_cfg.get("anim_in"):
                    seg.add_animation(_resolve_enum(draft, ["TextIntro"], str(style_cfg["anim_in"])), duration=anim_dur_us)
                if style_cfg.get("anim_out"):
                    seg.add_animation(_resolve_enum(draft, ["TextOutro"], str(style_cfg["anim_out"])), duration=anim_dur_us)
                if style_cfg.get("anim_loop"):
                    seg.add_animation(_resolve_enum(draft, ["TextLoopAnim"], str(style_cfg["anim_loop"])))
                if seg_cfg.get("keyframes"):
                    _apply_keyframes(draft, seg, seg_cfg["keyframes"])

                script.add_segment(seg, t_name)

        track_summaries.append({"type": t_type, "name": t_name, "segments": len(norm_segs)})

    result: dict[str, Any] = {
        "ok": True,
        "dry_run": bool(args.dry_run),
        "draft_name": draft_name,
        "draft_dir": str(draft_dir),
        "resolution": f"{width}x{height}",
        "fps": fps,
        "duration_sec": round(max_end_us / 1_000_000.0, 3),
        "track_count": len(track_summaries),
        "tracks": track_summaries,
        "transitions_count": total_transitions,
        "filters_count": total_filters,
        "warnings": sorted(set(warnings)),
    }

    if args.dry_run:
        return result

    script.save()

    # Automatically run draft_tools.py sync-info & validate
    draft_tools = Path(__file__).resolve().parent / "draft_tools.py"
    if not args.skip_sync and draft_tools.exists():
        sync_proc = subprocess.run(
            [sys.executable, str(draft_tools), "--root", str(draft_root), "sync-info", str(draft_dir)],
            capture_output=True,
            text=True,
        )
        result["sync_info"] = {
            "ok": sync_proc.returncode == 0,
            "output": (sync_proc.stdout or sync_proc.stderr).strip(),
        }
        if sync_proc.returncode != 0:
            result["ok"] = False

    if not args.skip_validate and draft_tools.exists():
        val_proc = subprocess.run(
            [sys.executable, str(draft_tools), "--root", str(draft_root), "validate", str(draft_dir), "--json"],
            capture_output=True,
            text=True,
        )
        try:
            result["validate"] = json.loads(val_proc.stdout)
        except Exception:
            result["validate"] = {"ok": val_proc.returncode == 0, "raw": (val_proc.stdout or val_proc.stderr).strip()}
        if val_proc.returncode != 0:
            result["ok"] = False

    return result


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Declarative JSON-to-JianYing-Draft builder (pyJianYingDraft 0.3.1).")
    p.add_argument("--plan", help="Path to plan.json (or '-' to read JSON from stdin).")
    p.add_argument("--root", default=str(_default_draft_root()), help="JianyingPro draft root directory.")
    p.add_argument("--allow-replace", action="store_true", help="Allow overwriting an existing draft folder.")
    p.add_argument("--dry-run", action="store_true", help="Validate plan, paths, enums, and overlaps without writing files.")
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
    except Exception as exc:
        return _emit({"ok": False, "error": str(exc)}, code=1)


if __name__ == "__main__":
    raise SystemExit(main())
