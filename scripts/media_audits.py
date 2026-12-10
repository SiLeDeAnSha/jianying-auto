"""Read-only source-range checks and plan timing shared by offline media commands."""
from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
import json
import math
from pathlib import Path
import re
import statistics
import subprocess
from typing import Any, Iterator

if __package__:
    from .build_from_plan import _compute_seg_timing, _parse_srt, _resolve_media_path, _to_us
else:
    from build_from_plan import _compute_seg_timing, _parse_srt, _resolve_media_path, _to_us

STILL_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff", ".heic", ".heif", ".avif"}
_VOICE_ROLES = {"interview_voice", "采访人声"}
_INTERVIEW_ROLES = {"interview", "talking_head", "采访", "同期采访"}


@dataclass(frozen=True)
class PlanSegment:
    kind: str
    track: str
    index: int
    segment: dict[str, Any]
    start_us: int
    duration_us: int

    @property
    def end_us(self) -> int:
        return self.start_us + self.duration_us

    @property
    def label(self) -> str:
        return f"track[{self.track}].segments[{self.index}]"


def load_plan(path: str | Path) -> dict[str, Any]:
    plan = json.loads(Path(path).expanduser().read_text(encoding="utf-8-sig"))
    if not isinstance(plan, dict):
        raise ValueError("The plan must be a JSON object.")
    return plan


def resolve_plan_media(plan: dict[str, Any], src: str) -> Path:
    if not isinstance(src, str) or not src.strip():
        raise ValueError("Plan media needs a nonempty src field.")
    media_map = {str(key): str(value) for key, value in (plan.get("media") or {}).items()}
    media_root = Path(plan["media_root"]).expanduser().resolve() if plan.get("media_root") else None
    return _resolve_media_path(src, media_map, media_root)


def iter_plan_segments(plan: dict[str, Any]) -> Iterator[PlanSegment]:
    for n, track in enumerate(plan.get("tracks") or [], start=1):
        kind = str(track.get("type") or "").strip().lower()
        name = str(track.get("name") or f"{kind.capitalize()}Track_{n}")
        cursor = 0
        for index, segment in enumerate(track.get("segments") or []):
            start, duration = _compute_seg_timing(segment, cursor / 1e6, f"track[{name}].segments[{index}]")
            if not math.isfinite(start) or not math.isfinite(duration):
                raise ValueError(f"track[{name}].segments[{index}]: timing must be finite.")
            item = PlanSegment(kind, name, index, segment, _to_us(start), _to_us(duration))
            if item.duration_us <= 0:
                raise ValueError(f"{item.label}: segment has zero length at microsecond precision.")
            cursor = item.end_us
            yield item


def source_bounds(item: PlanSegment) -> tuple[float, float]:
    start = float(item.segment.get("src_start", 0.0))
    speed = float(item.segment.get("speed", 1.0))
    if not math.isfinite(start) or start < 0 or not math.isfinite(speed) or speed <= 0:
        raise ValueError(f"{item.label}: src_start must be finite/nonnegative and speed finite/positive.")
    start_us = _to_us(start)
    length_us = _to_us(item.duration_us / 1e6 * speed)
    if length_us <= 0:
        raise ValueError(f"{item.label}: empty source range.")
    return start_us / 1e6, (start_us + length_us) / 1e6


def is_interview_voice(item: PlanSegment) -> bool:
    if item.kind not in {"audio", "video"}:
        return False
    segment = item.segment
    role = str(segment.get("role") or segment.get("shot_role") or "").strip().lower().replace("-", "_")
    marked = role in _VOICE_ROLES or segment.get("interview_voice") is True
    if item.kind == "audio":
        return marked and float(segment.get("volume", 1.0)) > 0
    if float(segment.get("volume", 0.0)) <= 0:
        return False
    tagged_interview = (role in _INTERVIEW_ROLES or segment.get("interview") is True
                        or bool(segment.get("speaker") or segment.get("speaker_id")))
    # Older plans label the audible interview clips by their media aliases, not by role.
    legacy_interview = (not role and re.match(r"^(?:iv|interview|talking[_-]head)[_-]",
                                             str(segment.get("src") or ""), re.IGNORECASE))
    return marked or tagged_interview or bool(legacy_interview)


def plan_audio_geometry(
    plan: dict[str, Any], *, duration_for_audio=None, gap_sec: float = 0.12,
) -> tuple[float, list[tuple[float, float]]]:
    """Return end of edit and audible voice windows (in the builder's timeline clock)."""
    end_us = 0
    voice: list[tuple[int, int]] = []
    for item in iter_plan_segments(plan):
        actual_end = item.end_us
        if item.kind == "audio" and duration_for_audio is not None:
            source = resolve_plan_media(plan, item.segment.get("src"))
            source_duration = duration_for_audio(source)
            if source_duration is not None:
                src_start, src_end = source_bounds(item)
                if src_end > source_duration:
                    if not item.segment.get("clamp_to_source", True):
                        raise ValueError(f"{item.label}: audio source overflow in {source.name}.")
                    avail = max(1, _to_us(source_duration) - _to_us(src_start))
                    actual_end = item.start_us + round(avail / float(item.segment.get("speed", 1.0)))
        end_us = max(end_us, actual_end)
        if actual_end > item.start_us and is_interview_voice(item):
            voice.append((item.start_us, actual_end))

    raw = plan.get("lower_third")
    if raw:
        cards = raw if isinstance(raw, list) else [raw]
        cursor = 0.0
        for index, card in enumerate(cards):
            start, duration = _compute_seg_timing(card, cursor, f"lower_third[{index}]")
            cursor = start + duration
            end_us = max(end_us, _to_us(start) + _to_us(duration))
    if plan.get("subtitles_srt"):
        spec = plan["subtitles_srt"]
        path = resolve_plan_media(plan, spec if isinstance(spec, str) else spec["path"])
        for segment in _parse_srt(path):
            end_us = max(end_us, _to_us(segment["start"]) + _to_us(segment["duration"]))

    merged: list[tuple[int, int]] = []
    for start, end in sorted(voice):
        if merged and start - merged[-1][1] <= round(gap_sec * 1e6):
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return end_us / 1e6, [(start / 1e6, end / 1e6) for start, end in merged]


def read_video_frame(path: Path, second: float, ffmpeg: str, *, max_long_edge: int = 320):
    """Read one timestamp on the first real video stream, excluding embedded album art."""
    from PIL import Image

    if not math.isfinite(second) or second < 0:
        raise ValueError("Frame time must be finite and nonnegative.")
    proc = subprocess.run(
        [ffmpeg, "-nostdin", "-v", "error", "-ss", f"{second:.6f}",
         "-protocol_whitelist", "file,pipe", "-i", str(path),
         "-map", "0:V:0", "-frames:v", "1", "-filter_threads", "1", "-vf",
         f"scale={max_long_edge}:{max_long_edge}:force_original_aspect_ratio=decrease",
         "-c:v", "png", "-threads:v", "1", "-f", "image2pipe", "pipe:1"],
        capture_output=True, timeout=30,
    )
    if proc.returncode or not proc.stdout:
        detail = proc.stderr.decode("utf-8", "replace").strip()[-600:] or "no frame was returned"
        raise RuntimeError(f"{path.name} at {second:.3f}s: {detail}")
    with Image.open(BytesIO(proc.stdout)) as image:
        return image.copy()


def laplacian_variance(image) -> float:
    """Variance of the signed 5-point discrete Laplacian on an 8-bit luminance image."""
    gray = image if image.mode == "L" else image.convert("L")
    pixels = gray.tobytes()
    width, height = gray.size
    count = (width - 2) * (height - 2)
    if width <= 2 or height <= 2:
        raise ValueError("Need at least a 3×3 frame to measure focus.")
    delta_sum = power = 0
    for y in range(1, height - 1):
        for i in range(y * width + 1, (y + 1) * width - 1):
            delta = 4 * pixels[i] - pixels[i - 1] - pixels[i + 1] - pixels[i - width] - pixels[i + width]
            delta_sum += delta
            power += delta * delta
    return max(0.0, power / count - (delta_sum / count) ** 2)


def focus_report(
    path: Path, start: float, end: float, ffmpeg: str, *, threshold: float = 65.0, ratio: float = 0.50,
) -> dict[str, Any]:
    from PIL import Image

    if not all(math.isfinite(t) for t in (start, end)) or not 0 <= start < end:
        raise ValueError("Focus range must have finite 0 <= src_start < src_end.")
    pad = min(0.2, (end - start) * 0.2)
    times = (start + pad, (start + end) / 2, end - pad)
    frames: dict[float, tuple[float, bytes]] = {}

    def frame_metrics(t: float) -> tuple[float, bytes]:
        key = round(t, 6)
        if key not in frames:
            gray = read_video_frame(path, t, ffmpeg).convert("L")
            # Box downsampling largely discards focus-sensitive high frequencies.
            # Remaining luminance changes catch changing graphics, lighting, or composition.
            thumbnail = gray.resize((16, 9), Image.Resampling.BOX).tobytes()
            frames[key] = laplacian_variance(gray), thumbnail
        return frames[key]

    (head, head_view), (mid, mid_view), (tail, tail_view) = (frame_metrics(t) for t in times)
    reference = statistics.mean((mid, tail))
    similar_content = any(
        statistics.mean(abs(a - b) for a, b in zip(head_view, view)) <= 18.0
        for view in (mid_view, tail_view)
    )
    hunting = similar_content and reference >= threshold and head < reference * ratio
    low = [name for name, value in zip(("head", "middle", "tail"), (head, mid, tail)) if value < threshold]
    flags = (["soft_frames"] if low else []) + (["head_focus_hunt"] if hunting else [])
    suggestion = None
    if head < threshold or hunting:
        floor = max(threshold, reference * 0.70 if hunting else threshold)
        # Confirm on two frames so a brief edge or focus pulse does not become the suggested in-point.
        for step in range(2, 13):
            t = start + step * 0.25
            if t + 0.15 >= end:
                break
            if frame_metrics(t)[0] >= floor and frame_metrics(t + 0.15)[0] >= floor:
                suggestion = t
                break
    return {
        "status": "WARN" if flags else "PASS", "src_start": start, "src_end": end,
        "samples": [{"position": name, "src_sec": round(t, 6), "laplacian_variance": round(value, 3)}
                    for name, t, value in zip(("head", "middle", "tail"), times, (head, mid, tail))],
        "low_focus_positions": low, "flags": flags,
        "suggested_src_start": round(suggestion, 6) if suggestion is not None else None,
    }


def tail_energy_report(samples, decode_start: float, cut: float, sample_rate: int, energy_db, threshold: float | None):
    """Find an energy crossing at the out-point and a sustained later quiet window."""
    clock = sample_rate * 2  # Two interleaved channels, no cancellation on summing.
    step = max(1, round(clock * 0.02))
    cut_at_requested = max(0, round((cut - decode_start) * sample_rate) * 2)
    if cut_at_requested > len(samples) + step:
        raise ValueError("Audio stream ends before the requested cut.")
    cut_at = min(len(samples), cut_at_requested)
    bins = [
        (i / clock + decode_start, energy_db(samples, i, i + step))
        for i in range(0, len(samples) - step + 1, step)
    ]
    if not bins or cut_at < 2:
        raise ValueError("Not enough audio before the requested cut to measure tail energy.")

    before = energy_db(samples, max(0, cut_at - round(clock * .08)), cut_at)
    after = energy_db(samples, cut_at, cut_at + round(clock * .4))
    neighborhood = [db if db is not None else -120.0 for t, db in bins if cut - .08 <= t < cut + .4]
    if threshold is None:
        baseline = sorted(neighborhood)[len(neighborhood) // 5] if neighborhood else -60.0
        threshold = max(-60.0, min(-38.0, baseline + 9.0))
    pre = energy_db(samples, max(0, cut_at - step), cut_at)
    post = energy_db(samples, cut_at, cut_at + step)
    # A loud sound starting later is not a cut through an existing syllable.
    active = pre is not None and post is not None and min(pre, post) >= threshold
    quiet_start = None
    if active:
        for i, (stamp, db) in enumerate(bins):
            if stamp < cut or stamp > cut + 3.0:
                continue
            if len(bins[i:i + 4]) == 4 and all(v is None or v < threshold for _, v in bins[i:i + 4]):
                quiet_start = stamp
                break
    return {
        "status": "WARN" if active else "PASS", "src_end": cut,
        "threshold_dbfs": round(threshold, 2),
        "pre_cut_rms_dbfs": round(before, 2) if before is not None else None,
        "post_cut_rms_dbfs": round(after, 2) if after is not None else None,
        "suggested_extension_sec": round(quiet_start - cut, 3) if quiet_start is not None else None,
        "suggested_src_end": round(quiet_start, 3) if quiet_start is not None else None,
        "warning": "Energy crosses the out-point. Listen for a clipped word or fade; RMS does not identify speech." if active else None,
    }
