"""Optional, read-only B-roll midpoint similarity check.

A small grayscale dHash is a cue for review, not proof that two shots match.
"""
from __future__ import annotations

from itertools import combinations
from pathlib import Path
import subprocess
import sys
from typing import Any, Callable

from PIL import Image, ImageOps

if __package__:
    from .interview_rules import is_broll
    from .jy_core import media_env
    from .media_audits import STILL_EXTS, PlanSegment, read_video_frame, source_bounds
else:
    from interview_rules import is_broll
    from jy_core import media_env
    from media_audits import STILL_EXTS, PlanSegment, read_video_frame, source_bounds

DEFAULT_THRESHOLD = 6


def _is_visible(segment: dict[str, Any]) -> bool:
    clip = segment.get("clip")
    # Nonstandard or invalid alpha is left to the builder to validate.
    if not isinstance(clip, dict):
        return True
    try:
        return not (float(clip.get("alpha", 1)) <= 0)
    except (ValueError, TypeError):
        return True


def difference_hash(image: Image.Image) -> int:
    """Encode 64 left-to-right luminance differences into a single integer."""
    small = image.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
    bits = 0
    for y in range(8):
        for x in range(8):
            bits = (bits << 1) | (small.getpixel((x + 1, y)) > small.getpixel((x, y)))
    return bits


def audit_visual_broll(
    tracks: list[tuple[str, str, list[dict[str, Any]]]],
    *,
    resolve_media: Callable[[str], Path],
    threshold: int = DEFAULT_THRESHOLD,
    ffmpeg: str | None = None,
) -> dict[str, Any]:
    """Compare consecutive B-rolls and all high-similarity pairs; never touch output files.

    Tracks must be builder-normalized. Presentation speed determines the source
    range just as it does in the builder; a possibly stale raw src_end does not.
    """
    if type(threshold) is not int or not 0 <= threshold <= 64:
        raise ValueError("Visual dHash threshold must be an integer from 0 to 64.")

    clips = sorted(
        (segment["_start_us"], track_idx, segment_idx, track_name, segment)
        for track_idx, (kind, track_name, segments) in enumerate(tracks)
        if kind == "video"
        for segment_idx, segment in enumerate(segments)
        if is_broll(segment, track_name) and _is_visible(segment)
    )
    frames: list[tuple[int, int, dict[str, Any]]] = []
    errors: list[dict[str, Any]] = []
    warnings: list[str] = []
    hashes: dict[tuple[Path, float], int] = {}
    binary_error = None
    for index, (start, _, segment_idx, track_name, segment) in enumerate(clips):
        item = {
            "segment": segment.get("_label", f"{track_name}[{segment_idx}]"),
            "start_sec": start / 1_000_000,
            "end_sec": (start + segment["_dur_us"]) / 1_000_000,
        }
        try:
            raw = str(segment["src"])
            item["name"] = Path(raw).name
            path = resolve_media(raw)
            item.update(name=path.name, path=str(path))
            if not path.is_file():
                raise FileNotFoundError(f"Media is not a local file: {path.name}")
            still = path.suffix.lower() in STILL_EXTS
            midpoint = 0.0
            if not still:
                src_start, src_end = source_bounds(PlanSegment("video", track_name, segment_idx, segment, start, segment["_dur_us"]))
                midpoint = src_start + (src_end - src_start) / 2
            item["source_sample_sec"] = round(midpoint, 6)
            key = (path, midpoint)
            if key not in hashes:
                if still:
                    with Image.open(path) as image:
                        hashes[key] = difference_hash(ImageOps.exif_transpose(image))
                else:
                    if ffmpeg is None and binary_error is None:
                        try:
                            ffmpeg = media_env.find_jianying_binary(
                                "ffmpeg", is_mac=sys.platform == "darwin", is_win=sys.platform == "win32",
                            )
                        except FileNotFoundError as exc:
                            binary_error = str(exc)
                    if ffmpeg is None:
                        raise FileNotFoundError(binary_error)
                    with read_video_frame(path, midpoint, ffmpeg) as image:
                        hashes[key] = difference_hash(image)
            frames.append((index, hashes[key], item))
        except (KeyError, TypeError, ValueError, OverflowError, OSError, RuntimeError,
                subprocess.TimeoutExpired, Image.DecompressionBombError) as exc:
            errors.append({**item, "error": str(exc)})
            warnings.append(f"WARN: visual audit could not sample {item['segment']} at {item['start_sec']:.3f}s: {exc}")

    matches = []
    for (left_i, left_hash, left), (right_i, right_hash, right) in combinations(frames, 2):
        distance = (left_hash ^ right_hash).bit_count()
        if distance > threshold:
            continue
        adjacent = right_i == left_i + 1
        matches.append({"first": left, "second": right, "distance": distance, "adjacent": adjacent})
        context = "adjacent B-roll" if adjacent else "B-roll across the timeline"
        warnings.append(
            f"WARN: similar {context}: {left['name']} @ {left['start_sec']:.3f}s and "
            f"{right['name']} @ {right['start_sec']:.3f}s (dHash distance {distance}/{64}); "
            "consider alternating with a wide shot, detail, or reverse angle."
        )

    return {
        "threshold": threshold, "eligible": len(clips), "checked": len(frames),
        "matches": matches, "errors": errors, "warnings": warnings,
    }
