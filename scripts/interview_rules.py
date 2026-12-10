"""Deterministic, opt-in editorial checks for serious interview projects."""
from __future__ import annotations

import math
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


def _role(segment: dict[str, Any]) -> str:
    return str(segment.get("role") or segment.get("shot_role") or "").strip().lower().replace("-", "_")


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
        return None

    allow_format = plan.get("allow_letterbox") is True
    allow_card = plan.get("allow_black_outro") is True
    if not allow_format and ((width, height) != (1920, 1080) and width * 9 != height * 16):
        raise ValueError(f"{preset}: use a full-frame 16:9 canvas; set allow_letterbox=true only for an intentional alternate format.")
    if plan.get("letterbox") and not allow_format:
        raise ValueError(f"{preset}: do not add letterbox bars without allow_letterbox=true.")
    if plan.get("black_outro") and not allow_card:
        raise ValueError(f"{preset}: do not add a black end card without allow_black_outro=true.")
    warnings: list[str] = []
    checked_headroom = 0
    tail_reviews: list[dict[str, Any]] = []
    for index, (kind, track, segments) in enumerate(tracks):
        if kind != "video":
            continue
        for n, segment in enumerate(segments):
            label = segment.get("_label", f"{track}[{n}]")
            role = _role(segment)
            is_interview = role in _INTERVIEW_ROLES or segment.get("interview") is True
            if (segment.get("letterbox") or role in ("letterbox", "black_bars")) and not allow_format:
                raise ValueError(f"{label}: unexpected letterbox in {preset} plan.")
            if (segment.get("black_outro") or role in ("black_outro", "black_end_card")) and not allow_card:
                raise ValueError(f"{label}: unexpected black end card in {preset} plan.")
            if is_interview and _video_is_reframed(segment):
                headroom = _finite(segment.get("headroom"), f"{label}: measured headroom after framing")
                if not 0.08 <= headroom <= 1.0:
                    raise ValueError(f"{label}: interview headroom must be at least 8% after the reframing, got {headroom:.1%}.")
                checked_headroom += 1
            if is_interview:
                tail_reviews.append(_tail_review(tracks, index, segment, label, warnings))
            if role in _BROLL_ROLES:
                duration = segment["_dur_us"] / 1_000_000
                if not 1.4 <= duration <= 2.6:
                    warnings.append(f"{label}: B-roll is {duration:.2f}s; consider 1.4–2.6s unless this beat needs longer.")
    _check_nameplate_roles(plan, warnings)
    return {"preset": preset, "headroom_checked": checked_headroom, "tail_reviews": tail_reviews, "warnings": warnings}
