"""Deterministic, opt-in editorial checks for serious interview projects."""
from __future__ import annotations

import json
import math
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PRESETS = frozenset({"documentary", "government_interview", "education_feature"})


def _finite(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{label}: expected a finite number.")
    return float(value)


def _video_is_reframed(segment: dict[str, Any]) -> bool:
    clip = segment.get("clip") or {}
    if any(clip.get(key, 1.0) != 1.0 for key in ("scale", "scale_x", "scale_y")):
        return True
    if any(clip.get(key, 0.0) != 0.0 for key in ("tx", "ty", "rotation")):
        return True
    zoom = segment.get("zoom")
    if zoom is not None and any(value != 1.0 for value in zoom):
        return True
    return any(
        str(k.get("prop", "")).lower() in
        {"uniform_scale", "scale_x", "scale_y", "position_x", "position_y", "rotation"}
        for k in segment.get("keyframes", []) if isinstance(k, dict)
    )

_INTERVIEW_ROLES = frozenset({"interview", "talking_head", "采访", "同期采访"})
_BROLL_ROLES = frozenset({"broll", "b_roll", "cutaway", "垫画", "classroom_highlight"})
_TAIL_US = 2_500_000
_JUMP_US = 250_000
_PROXY_SUFFIX = re.compile(r"[_-](?:v\d+|graded|proxy|denoised|dm)(?:[_-]\d+)?$", re.I)
_PROXY_FOLDER = re.compile(r"(?:graded|proxies|proxy)(?:[_-]v?\d+)?$", re.I)


def _role(segment: dict[str, Any]) -> str:
    return str(segment.get("role") or segment.get("shot_role") or "").strip().lower().replace("-", "_")


def is_interview(segment: dict[str, Any]) -> bool:
    return _role(segment) in _INTERVIEW_ROLES or segment.get("interview") is True


def is_broll(segment: dict[str, Any], track_name: str = "") -> bool:
    """Explicit roles win; support conventional B-roll track names in older plans."""
    if is_interview(segment):
        return False
    role = _role(segment)
    if role:
        return role in _BROLL_ROLES
    track = re.sub(r"[^\w]|_", "", track_name.casefold())
    return track in {"broll", "brolloverlay", "垫画"}


def _timing(segment: dict[str, Any]) -> tuple[int, int]:
    start = int(segment.get("_start_us", 0))
    return start, start + int(segment.get("_dur_us", 0))


def _covers(spans: list[tuple[int, int]], start: int, end: int) -> bool:
    for left, right in sorted(spans):
        if right <= start:
            continue
        if left > start:
            break
        start = right
        if start >= end:
            return True
    return False


@dataclass(frozen=True)
class _Source:
    source_id: str
    raw: Path | None
    path: Path | None
    origin: tuple[str, str] | None
    proxy: bool
    offset_sec: float


_ManifestCache = dict[Path, dict[Path, tuple[Path, float]]]


def _manifest_source(proxy: Path, cache: _ManifestCache) -> tuple[Path, float] | None:
    """Use the exact provenance recorded by color_grade.py for per-shot proxies."""
    folder = proxy.parent
    if folder not in cache:
        entries: dict[Path, tuple[Path, float]] = {}
        cache[folder] = entries
        manifest = folder / "graded_manifest.json"
        try:
            if manifest.is_symlink() or not manifest.is_file():
                return None
            data = json.loads(manifest.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or not isinstance(data.get("shots"), list):
            return None
        for row in data["shots"]:
            if not isinstance(row, dict) or not _text(row.get("proxy")) or not _text(row.get("source")):
                continue
            try:
                offset = _finite(row.get("proxy_source_in"), "proxy_source_in")
            except (ValueError, OverflowError):
                continue
            if offset < 0:
                continue
            destination, source = Path(row["proxy"]), Path(row["source"])
            if destination.is_absolute() and source.is_absolute() and destination.parent == folder:
                entries[destination] = source, offset
    return cache[folder].get(proxy)


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _source(segment: dict[str, Any], plan: dict[str, Any], cache: _ManifestCache) -> _Source:
    media_map = plan.get("media") or {}
    root = Path(plan["media_root"]).expanduser() if plan.get("media_root") else Path.cwd()

    def resolve(raw: Any) -> Path | None:
        value = _text(raw)
        if not value:
            return None
        p = Path(value).expanduser()
        return (root / p).resolve()

    src = _text(segment.get("src"))
    path = resolve(media_map.get(src, src))
    raw = resolve(segment.get("raw_path"))
    recorded = _manifest_source(path, cache) if path is not None else None
    offset = 0.0
    if recorded is not None:
        manifest_raw, offset = recorded
        raw = raw or manifest_raw
    if "source_offset_sec" in segment:
        offset = _finite(segment["source_offset_sec"], "source_offset_sec")
        if offset < 0:
            raise ValueError("source_offset_sec must be nonnegative.")
    origin = None
    proxy = False
    if path is not None:
        stem = path.stem
        while stripped := _PROXY_SUFFIX.sub("", stem):
            if stripped == stem:
                break
            stem = stripped
        parent = path.parent
        while _PROXY_FOLDER.fullmatch(parent.name):
            parent = parent.parent
        proxy = stem != path.stem or parent != path.parent
        origin = os.path.normcase(str(parent)), os.path.normcase(stem)
    return _Source(_text(segment.get("source_id")), raw, path, origin, proxy, offset)


def _same_source(a: _Source, b: _Source) -> bool:
    if a.source_id and b.source_id:
        return a.source_id == b.source_id
    if a.raw is not None and b.raw is not None:
        return a.raw == b.raw
    if a.path is not None and a.path in (b.path, b.raw):
        return True
    if b.path is not None and b.path == a.raw:
        return True
    # Equal camera basenames in unrelated folders need explicit raw_path/source_id.
    return a.origin is not None and a.origin == b.origin and (a.proxy or b.proxy)


def _visible_broll(segment: dict[str, Any], track: str) -> bool:
    if not is_broll(segment, track):
        return False
    return float((segment.get("clip") or {}).get("alpha", 1.0)) > 0


def _new_editorial_rules(
    plan: dict[str, Any],
    tracks: list[tuple[str, str, list[dict[str, Any]]]],
    preset: str | None,
) -> list[str]:
    warnings: list[str] = []
    source_cache: _ManifestCache = {}
    footage: list[tuple[int, str, str, dict[str, Any]]] = []
    for ti, (kind, name, segments) in enumerate(tracks):
        if kind == "video":
            footage.extend((ti, name, seg.get("_label", f"{name}[{si}]"), seg)
                           for si, seg in enumerate(segments))
    broll = [(ti, label, seg) for ti, track, label, seg in footage if _visible_broll(seg, track)]
    if preset or plan.get("check_broll_reuse") is True:
        past: list[tuple[str, dict[str, Any], _Source]] = []
        for _, label, seg in sorted(broll, key=lambda item: _timing(item[2])):
            source = _source(seg, plan, source_cache)
            match = next(((prior_label, prior) for prior_label, prior, prior_source in past
                          if _same_source(source, prior_source)), None)
            if match is not None and seg.get("allow_reuse") is not True:
                prior_label, prior = match
                msg = (f"B-roll source reuse: {prior_label} ({_timing(prior)[0] / 1e6:.3f}s) and "
                       f"{label} ({_timing(seg)[0] / 1e6:.3f}s) use the same source "
                       f"({source.source_id or source.raw or source.path}); replace the repeated shot "
                       "or set allow_reuse=true on its segment.")
                if preset:
                    raise ValueError(msg)
                warnings.append(f"WARN {msg}")
            past.append((label, seg, source))

    for ti, _, label, seg in footage:
        group = _text(seg.get("group"))
        if not group or not is_interview(seg):
            continue
        start, end = _timing(seg)
        for other_ti, other_label, other in broll:
            other_group = _text(other.get("group"))
            other_start, other_end = _timing(other)
            if (other_ti > ti and other_group and other_group != group
                    and max(start, other_start) < min(end, other_end)):
                msg = (f"B-roll group mismatch at {max(start, other_start) / 1e6:.3f}s: "
                       f"{label} ({group}) vs {other_label} ({other_group}); "
                       "use footage from the interviewee's course/group.")
                if plan.get("strict_broll_groups") is True:
                    raise ValueError(msg)
                warnings.append(f"WARN {msg}")

    if not preset:
        return warnings
    for ti, (kind, name, segments) in enumerate(tracks):
        if kind != "video":
            continue
        ordered = sorted(segments, key=_timing)
        cover = [_timing(clip) for other_ti, _, clip in broll
                 if (other_ti > ti and float(clip.get("volume", 0)) == 0
                     and float((clip.get("clip") or {}).get("alpha", 1.0)) >= 1)]
        for previous, incoming in zip(ordered, ordered[1:]):
            if not is_interview(previous) or not is_interview(incoming):
                continue
            if incoming.get("allow_jump_cut") is True:
                continue
            before_start, cut = _timing(previous)
            after_start, after_end = _timing(incoming)
            if abs(after_start - cut) > 1:
                continue
            # Source timecodes are comparable only within the same recording, including proxies.
            source_before = _source(previous, plan, source_cache)
            source_after = _source(incoming, plan, source_cache)
            if not _same_source(source_before, source_after):
                continue
            source_end = ((source_before.offset_sec + float(previous.get("src_start", 0))) * 1e6
                          + (cut - before_start) * float(previous.get("speed", 1)))
            source_in = (source_after.offset_sec + float(incoming.get("src_start", 0))) * 1e6
            jump_us = abs(source_in - source_end)
            if (jump_us >= _JUMP_US
                    and not _covers(cover, max(before_start, cut - _JUMP_US), min(after_end, cut + _JUMP_US))):
                label = incoming.get("_label", name)
                raise ValueError(
                    f"Uncovered interview jump cut at {cut / 1e6:.3f}s ({label}, "
                    f"source jump {jump_us / 1e6:.3f}s): cover both sides of the cut with muted "
                    "B-roll on a higher video track or set allow_jump_cut=true on the incoming segment."
                )
    return warnings


def _tail_review(
    tracks: list[tuple[str, str, list[dict[str, Any]]]],
    index: int,
    segment: dict[str, Any],
    label: str,
    warnings: list[str],
) -> dict[str, Any]:
    start, end = _timing(segment)
    length = end - start
    if length <= 0:
        raise ValueError(f"{label}: interview answer needs a positive duration for tail review.")
    tail = max(start, end - _TAIL_US)
    duration = length / 1e6
    relative_tail = (tail - start) / 1e6
    review = segment.get("tail_review")
    required = f"{label}: sample and review the last {min(duration, 2.5):.2f}s (look at camera, bow, head drop) before approving the cut."
    if not isinstance(review, dict) or review.get("posture") not in ("clean", "needs_cover"):
        raise ValueError(required + " Record tail_review.posture as clean or needs_cover.")
    raw = review.get("sample_offsets_sec")
    if not isinstance(raw, list) or not 2 <= len(raw) <= 24:
        raise ValueError(required + " Record at least two distinct frame offsets in tail_review.sample_offsets_sec.")
    samples = sorted({_finite(v, f"{label}: frame offset") for v in raw})
    tolerance = min(0.45, (end - tail) / 4e6)
    if (len(samples) < 2 or samples[0] < relative_tail or samples[-1] >= duration
            or samples[0] - relative_tail > tolerance or duration - samples[-1] > tolerance):
        raise ValueError(required + " Sample near both ends of that window, using segment-relative offsets (before its out-point).")

    cover = []
    interview_voice = []
    answer_id = segment.get("answer_id")
    for other_index, (kind, _, clips) in enumerate(tracks):
        for clip in clips:
            if clip.get("covers_answer") is not None and clip["covers_answer"] != answer_id:
                continue
            if (kind == "video" and other_index > index and _role(clip) in _BROLL_ROLES
                    and clip.get("volume", 0) == 0):
                cover.append(_timing(clip))
            if (kind == "audio" and _role(clip) in ("interview_voice", "采访人声")
                    and float(clip.get("volume", 1)) > 0):
                interview_voice.append(_timing(clip))

    covered = _covers(cover, tail, end)
    if review["posture"] == "needs_cover" and not covered:
        raise ValueError(f"{label}: awkward posture in the answer tail; cover the sampled tail with muted classroom B-roll on a higher video track, keeping the interview voice, or trim and re-review the answer.")
    if not covered and not str(review.get("keep_on_camera_reason") or "").strip():
        warnings.append(f"{label}: prefer relevant classroom B-roll to cover the answer tail while retaining the interview voice; if the on-camera ending is stronger, record keep_on_camera_reason.")
    voice_planned = float(segment.get("volume", 0)) > 0 or _covers(interview_voice, tail, end)
    if covered and not voice_planned:
        message = f"{label}: tail B-roll is muted, but interview voice is not marked; keep source audio audible or tag the matching separate audio as interview_voice."
        if review["posture"] == "needs_cover":
            raise ValueError(message)
        warnings.append(message)
    return {"segment": label, "start": tail / 1e6, "end": end / 1e6, "sample_offsets_sec": samples,
            "posture": review["posture"], "broll_covered": covered, "voice_marked": voice_planned}


def _check_nameplate_roles(plan: dict[str, Any], warnings: list[str]) -> None:
    raw = plan.get("lower_third")
    cards = raw if isinstance(raw, list) else ([raw] if isinstance(raw, dict) else [])
    roles = set()
    shared = str(plan.get("shared_topic_role") or "").strip()
    for i, card in enumerate(cards):
        if not isinstance(card, dict):
            continue
        label = f"lower_third[{i}]"
        role = str(card.get("topic_role") or "").strip()
        display = str(card.get("title") or "").strip()
        if not role and not (shared and shared in display):
            warnings.append(f"{label}: include a verified topic_role (e.g. 获奖团队成员) alongside the unit and job, not just a job title.")
        if shared and role and role != shared:
            raise ValueError(f"{label}: topic_role must match shared_topic_role; do not invent a hierarchy.")
        if role:
            roles.add(role)
            if any(word in role for word in ("领衔", "组长", "队长", "负责人", "首席", "主要完成人", "核心成员", "带队")) and not str(card.get("topic_role_source") or "").strip():
                raise ValueError(f"{label}: a leading topic_role requires an official topic_role_source; otherwise label members equally.")
    if len(roles) > 1 and not all(
        str(card.get("topic_role_source") or "").strip() for card in cards
        if isinstance(card, dict) and str(card.get("topic_role") or "").strip()
    ):
        raise ValueError("Distinct lower_third topic roles require an official topic_role_source for each person. When the release does not distinguish members, use an equal designation.")


def validate_interview_plan(plan: dict[str, Any], width: int, height: int,
                            tracks: list[tuple[str, str, list[dict[str, Any]]]]) -> dict[str, Any] | None:
    """Validate editorial layout, answer-tail reviews and verified topic names for opt-in presets."""
    preset = plan.get("editorial_preset")
    if not isinstance(preset, str) or preset not in PRESETS:
        warnings = _new_editorial_rules(plan, tracks, None)
        if warnings:
            return {"preset": None, "headroom_checked": 0, "tail_reviews": [], "warnings": warnings}
        return None

    allow_format = plan.get("allow_letterbox") is True
    allow_card = plan.get("allow_black_outro") is True
    if not allow_format and ((width, height) != (1920, 1080) and width * 9 != height * 16):
        raise ValueError(f"{preset}: use a full-frame 16:9 canvas; set allow_letterbox=true only for an intentional alternate format.")
    if plan.get("letterbox") and not allow_format:
        raise ValueError(f"{preset}: do not add letterbox bars without allow_letterbox=true.")
    if plan.get("black_outro") and not allow_card:
        raise ValueError(f"{preset}: do not add a black end card without allow_black_outro=true.")
    warnings = _new_editorial_rules(plan, tracks, preset)
    checked_headroom = 0
    tail_reviews: list[dict[str, Any]] = []
    for index, (kind, track, segments) in enumerate(tracks):
        if kind != "video":
            continue
        for n, segment in enumerate(segments):
            label = segment.get("_label", f"{track}[{n}]")
            role = _role(segment)
            interview = is_interview(segment)
            if (segment.get("letterbox") or role in ("letterbox", "black_bars")) and not allow_format:
                raise ValueError(f"{label}: unexpected letterbox in {preset} plan.")
            if (segment.get("black_outro") or role in ("black_outro", "black_end_card")) and not allow_card:
                raise ValueError(f"{label}: unexpected black end card in {preset} plan.")
            if interview and _video_is_reframed(segment):
                headroom = _finite(segment.get("headroom"), f"{label}: measured headroom after framing")
                if not 0.08 <= headroom <= 1.0:
                    raise ValueError(f"{label}: interview headroom must be at least 8% after the reframing, got {headroom:.1%}.")
                checked_headroom += 1
            if interview:
                tail_reviews.append(_tail_review(tracks, index, segment, label, warnings))
            if role in _BROLL_ROLES:
                duration = segment["_dur_us"] / 1_000_000
                if not 1.4 <= duration <= 2.6:
                    warnings.append(f"{label}: B-roll is {duration:.2f}s; consider 1.4–2.6s unless this beat needs longer.")
    _check_nameplate_roles(plan, warnings)
    return {"preset": preset, "headroom_checked": checked_headroom, "tail_reviews": tail_reviews, "warnings": warnings}
