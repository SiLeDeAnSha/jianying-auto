#!/usr/bin/env python3
"""Audit plan-selected source ranges and create reviewable, non-destructive SDR grading proxies."""
from __future__ import annotations

import argparse
import errno
from dataclasses import dataclass
from fractions import Fraction
import json
import math
import os
from pathlib import Path
import platform
import shutil
import statistics
import subprocess
import tempfile
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFont

if __package__:
    from .jy_core import media_env
else:
    from jy_core import media_env

# The plan builder is canonical for timing and source resolution.
from build_from_plan import _compute_seg_timing, _resolve_media_path


STILL_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".bmp", ".webp", ".tif", ".tiff", ".heic", ".heif", ".avif"})
HDR_TRANSFERS = frozenset({"smpte2084", "arib-std-b67"})
TILE_W = 224
TILE_H = 126


@dataclass(frozen=True)
class Shot:
    track_index: int
    segment_index: int
    track: str
    source: Path
    src_alias: str
    start: float
    duration: float
    source_start: float
    source_duration: float
    interview: bool

    @property
    def key(self) -> str:
        return f"t{self.track_index + 1:02d}-s{self.segment_index + 1:03d}"


@dataclass(frozen=True)
class Video:
    duration: float | None
    width: int
    height: int
    rotation: int
    hdr: bool
    still: bool
    fps: float


def _run(args: list[str], *, timeout: int = 180) -> bytes:
    result = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
    if result.returncode:
        error = result.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(error[-1600:] or f"{Path(args[0]).name} exited {result.returncode}")
    return result.stdout


def _duration(raw: Any) -> float | None:
    try:
        value = float(raw)
        return value if math.isfinite(value) and value > 0 else None
    except (ValueError, TypeError):
        return None


def _probe(ffprobe: str, path: Path) -> Video:
    data = json.loads(_run(media_env.ffprobe_command(
        ffprobe, path, input_options=("-select_streams", "v:0"),
        reports=("-show_streams", "-show_format"), json_option="-of",
    )))
    if not data.get("streams"):
        raise ValueError(f"No video stream in {path.name}")
    stream = data["streams"][0]
    if stream.get("disposition", {}).get("attached_pic"):
        raise ValueError(f"First video stream is an attached cover, not footage: {path.name}")
    try:
        fps = float(Fraction(stream["avg_frame_rate"]))
    except (KeyError, ValueError, ZeroDivisionError):
        fps = 0.0
    rotation = next((int(s["rotation"]) for s in stream.get("side_data_list", []) if "rotation" in s), 0)
    width, height = int(stream["width"]), int(stream["height"])
    if abs(rotation) % 180 == 90:
        width, height = height, width
    if width <= 0 or height <= 0:
        raise ValueError(f"Invalid image dimensions: {path.name}")
    still = path.suffix.lower() in STILL_SUFFIXES
    duration = _duration(stream.get("duration")) or _duration(data.get("format", {}).get("duration"))
    return Video(duration, width, height, rotation, stream.get("color_transfer") in HDR_TRANSFERS, still, fps)


def _plan_shots(plan_file: Path) -> list[Shot]:
    plan = json.loads(plan_file.read_text(encoding="utf-8-sig"))
    if not isinstance(plan, dict):
        raise ValueError("Plan must be a JSON object")
    media = {str(k): str(v) for k, v in (plan.get("media") or {}).items()}
    media_root = Path(plan["media_root"]).expanduser().resolve() if plan.get("media_root") else None
    shots: list[Shot] = []
    for ti, track in enumerate(plan.get("tracks") or []):
        if str(track.get("type", "")).strip().lower() != "video":
            continue
        name = str(track.get("name") or f"VideoTrack_{ti + 1}")
        cursor = 0.0
        for si, seg in enumerate(track.get("segments") or []):
            label = f"track[{name}].segments[{si}]"
            start, dur = _compute_seg_timing(seg, cursor, label)
            source_start = float(seg.get("src_start", 0))
            speed = float(seg.get("speed", 1))
            cursor = start + dur
            source_duration = dur * speed
            if not all(math.isfinite(x) for x in (start, cursor, dur, speed, source_start, source_duration, source_start + source_duration)):
                raise ValueError(f"{label}: timing must be finite")
            if source_start < 0 or speed <= 0:
                raise ValueError(f"{label}: src_start must be >= 0 and speed must be > 0")
            alias = str(seg["src"])
            source = _resolve_media_path(alias, media, media_root)
            if not source.is_file():
                raise FileNotFoundError(f"{label}: source not found: {source}")
            tag = " ".join(str(v).lower() for v in (
                name, seg.get("color_role", ""), seg.get("color_profile", ""), seg.get("role", ""),
            ))
            shots.append(Shot(ti, si, name, source, alias, start, dur, source_start, source_duration,
                              "interview" in tag or "采访" in tag or "访谈" in tag))
    if not shots:
        raise ValueError("Plan has no video shots")
    return sorted(shots, key=lambda shot: (shot.start, shot.track_index, shot.segment_index))


def _source_bounds(shot: Shot, video: Video) -> tuple[float, float]:
    if video.still:
        return 0.0, 0.0
    if video.duration is None:
        raise ValueError(f"{shot.key}: unknown source video duration; can't bound sampling or proxy handles")
    requested_end = shot.source_start + shot.source_duration
    # Allow only the same small end rounding discrepancy as the plan builder.
    if requested_end > video.duration + 0.020001 or shot.source_start >= video.duration:
        raise ValueError(f"{shot.key}: requested range {shot.source_start:.3f}–{requested_end:.3f}s exceeds source ({video.duration:.3f}s)")
    return shot.source_start, min(requested_end, video.duration)


def _sample_frame(ffmpeg: str, path: Path, second: float, video: Video) -> Image.Image:
    factor = min(TILE_W / video.width, TILE_H / video.height)
    width, height = max(1, round(video.width * factor)), max(1, round(video.height * factor))
    raw = _run([ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
                "-ss", f"{second:.9f}", "-i", str(path), "-map", "0:v:0",
                "-frames:v", "1", "-vf", f"scale={width}:{height}:flags=area,format=rgb24",
                "-f", "rawvideo", "-c:v", "rawvideo", "-threads:v", "1", "pipe:1"])
    if len(raw) != width * height * 3:
        raise ValueError(f"Could not decode a frame from {path.name} at {second:.3f}s")
    return Image.frombytes("RGB", (width, height), raw)


def _measure(images: list[Image.Image]) -> dict[str, float]:
    rgb = np.concatenate([np.asarray(image, dtype=np.float32).reshape(-1, 3) for image in images])
    r, g, b = rgb.T
    y = .2126 * r + .7152 * g + .0722 * b
    p10, p50, p90 = np.percentile(y, [10, 50, 90])
    # Large green regions are a review signal, not a claim about the light source or subject.
    green_fraction = ((g - r > 7) & (g - b > 5) & (y >= 25) & (y < 225)).mean()
    return {
        "Y_mean": round(float(y.mean()), 2),
        "p10": round(float(p10), 2), "p50": round(float(p50), 2), "p90": round(float(p90), 2),
        "dark_pct": round(100 * float((y < 30).mean()), 2),
        "highlight_pct": round(100 * float((y > 235).mean()), 2),
        "R_mean": round(float(r.mean()), 2), "G_mean": round(float(g.mean()), 2), "B_mean": round(float(b.mean()), 2),
        "green_dominant_pct": round(100 * float(green_fraction), 2),
    }


def _recommend(metrics: dict[str, float], interview_target: float | None) -> tuple[list[str], str]:
    flags: list[str] = []
    curves: list[str] = []
    if metrics["dark_pct"] >= 35 and metrics["p50"] < 70:
        flags.append("shadow_lift")
        curves.append("m='0/0.00 0.08/0.12 0.25/0.35 0.55/0.62 1/1'")
    elif metrics["highlight_pct"] >= 12 and metrics["p90"] > 235:
        flags.append("highlight_rolloff")
        curves.append("m='0/0.00 0.50/0.50 0.80/0.76 0.94/0.88 1/0.94'")
    elif interview_target is not None:
        lift = min(.08, max(-.08, (interview_target - metrics["p50"]) / 255))
        if abs(lift) >= 0.018:
            flags.append("interview_match")
            curves.append(f"m='0/0.00 0.10/0.10 0.45/{.45 + lift:.4f} 0.86/0.86 1/1'")
    if metrics["green_dominant_pct"] >= 42 and metrics["G_mean"] - max(metrics["R_mean"], metrics["B_mean"]) >= 6:
        flags.append("green_cast_candidate")
        # Neutralize with limited green reduction. Never lift the red channel independently.
        curves.append("g='0/0.00 0.12/0.115 0.5/0.46 0.82/0.795 1/1'")
    elif interview_target is not None:
        # Gentle mid-tone green/blue balance to neutral reference (red compensation is zero).
        mid = metrics["R_mean"]
        for channel, mean_key in (("g", "G_mean"), ("b", "B_mean")):
            correction = min(.018, max(-.018, (mid - metrics[mean_key]) / 1000))
            if abs(correction) >= .008:
                if "interview_match" not in flags:
                    flags.append("interview_match")
                curves.append(f"{channel}='0/0.00 0.12/0.12 0.50/{.50 + correction:.4f} 0.85/0.85 1/1'")
    return flags or ["neutral"], ("curves=interp=pchip:" + ":".join(curves)) if curves else ""


def _font() -> Any:
    for path in ("/System/Library/Fonts/Supplemental/Hiragino Sans GB.ttc",
                 "/Library/Fonts/Hiragino Sans GB.ttc",
                 r"C:\Windows\Fonts\msyh.ttc"):
        try:
            if Path(path).is_file():
                return ImageFont.truetype(path, 13)
        except OSError:
            continue
    return ImageFont.load_default()


def _sheet(path: Path, items: list[tuple[str, Image.Image, Image.Image | None]], *, compare: bool) -> None:
    gap, label_h, per_row = 8, 23, 3 if compare else 6
    cell_width = TILE_W * (2 if compare else 1) + (gap if compare else 0)
    cell_height = TILE_H + label_h * (2 if compare else 1)
    rows = math.ceil(len(items) / per_row)
    canvas = Image.new("RGB", (gap + min(len(items), per_row) * (cell_width + gap),
                               gap + rows * (cell_height + gap)), (22, 22, 22))
    draw, font = ImageDraw.Draw(canvas), _font()
    for i, (label, before, after) in enumerate(items):
        x = gap + (i % per_row) * (cell_width + gap)
        y = gap + (i // per_row) * (cell_height + gap)
        draw.text((x + 4, y + 1), label, font=font, fill="white")
        y += label_h
        for col, frame in enumerate((before, after) if compare else (before,)):
            xx = x + col * (TILE_W + gap)
            draw.rectangle((xx, y, xx + TILE_W - 1, y + TILE_H - 1), fill="black")
            if frame is not None:
                canvas.paste(frame, (xx + (TILE_W - frame.width) // 2, y + (TILE_H - frame.height) // 2))
            if compare:
                caption = "Before" if col == 0 else "After" if frame is not None else "Skipped"
                draw.text((xx + 4, y + TILE_H + 2), caption, font=font, fill=(219, 209, 182))
    canvas.save(path)


def _encoder_list(encoder: str) -> list[str]:
    if encoder != "auto":
        return [encoder]
    system = platform.system()
    hw = {"Darwin": "h264_videotoolbox", "Windows": "h264_nvenc"}.get(system)
    return ([hw] if hw else []) + ["libx264"]


def _render(ffmpeg: str, source: Path, output: Path, start: float, length: float,
            curve: str, encoder: str) -> tuple[str, list[str]]:
    fallback: list[str] = []
    # Pad (don't crop) odd source dimensions to YUV420 alignment.
    filters = ",".join(v for v in (curve, "pad=ceil(iw/2)*2:ceil(ih/2)*2", "format=yuv420p") if v)
    for candidate in _encoder_list(encoder):
        codec_args = ["-b:v", "22M"] if candidate != "libx264" else [
            "-preset", "fast", "-crf", "16", "-maxrate", "22M", "-bufsize", "44M",
        ]
        try:
            _run([ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-n",
                  "-ss", f"{start:.9f}", "-i", str(source), "-t", f"{length:.9f}",
                  "-map", "0:v:0", "-map", "0:a?", "-map_metadata", "-1",
                  "-vf", filters, "-c:v", candidate, *codec_args, "-pix_fmt", "yuv420p",
                  "-c:a", "aac", "-b:a", "256k", "-movflags", "+faststart", str(output)], timeout=1800)
            return candidate, fallback
        except (RuntimeError, subprocess.TimeoutExpired) as exc:
            output.unlink(missing_ok=True)
            fallback.append(f"{candidate}: {exc}")
    raise RuntimeError("; ".join(fallback))


def _out_file_set(plan: Path, out: Path, *, grade: bool, samples: int,
                  handle: float, encoder: str) -> dict[str, Any]:
    from media_tools import _find_binary
    ffmpeg, ffprobe = _find_binary("ffmpeg"), _find_binary("ffprobe")
    shots = _plan_shots(plan)
    if not (1 <= samples <= 12):
        raise ValueError("--samples must be between 1 and 12")
    if not math.isfinite(handle) or not (0 <= handle <= 10):
        raise ValueError("--handle must be between 0 and 10 seconds")

    # Only a new output folder is allowed. All intermediate and published files are separate
    # from the plan and source media, and existing proxy folders are never overwritten.
    out.parent.mkdir(parents=True, exist_ok=True)
    out.mkdir(exist_ok=False)
    stage: Path | None = None
    try:
        stage = Path(tempfile.mkdtemp(prefix=".work-", dir=out))
        probe_cache: dict[Path, Video] = {}
        inspected = []
        for shot in shots:
            if shot.source not in probe_cache:
                probe_cache[shot.source] = _probe(ffprobe, shot.source)
            video = probe_cache[shot.source]
            clip_start, clip_end = _source_bounds(shot, video)
            if video.still:
                times = [0.0]
            else:
                # Never knowingly request the frame after EOF, even on very short clips.
                sample_end = min(clip_end, max(clip_start, (video.duration or clip_end) - (1 / max(video.fps, 1))))
                times = [clip_start + (sample_end - clip_start) * (i + 0.5) / samples for i in range(samples)]
            frames = [_sample_frame(ffmpeg, shot.source, time, video) for time in times]
            inspected.append((shot, video, clip_start, clip_end, times, _measure(frames), frames[len(frames) // 2]))

        interview_midtones = [m["p50"] for shot, v, _, _, _, m, _ in inspected
                              if shot.interview and not v.hdr and 60 <= m["p50"] <= 185 and m["green_dominant_pct"] < 42]
        target = max(85.0, min(155.0, statistics.median(interview_midtones))) if interview_midtones else 120.0
        originals = []
        comparisons = []
        results: list[dict[str, Any]] = []

        for shot, video, clip_start, clip_end, times, metrics, midframe in inspected:
            label = f"{shot.key}  {shot.start:.2f}s"
            originals.append((label + f"  Y {metrics['Y_mean']:.0f}", midframe, None))
            flags, curve = _recommend(metrics, target if shot.interview else None)
            if video.hdr:
                flags = ["hdr_requires_manual_tonemap"]
                curve = ""
            entry: dict[str, Any] = {
                "shot_id": shot.key, "track": shot.track, "track_index": shot.track_index,
                "segment_index": shot.segment_index, "timeline_start": shot.start, "timeline_duration": shot.duration,
                "source_alias": shot.src_alias, "source": str(shot.source), "source_in": clip_start, "source_out": clip_end,
                "sample_source_seconds": times, "metrics": metrics, "presets": flags,
                "curve": curve or None, "source_kind": "still" if video.still else "hdr" if video.hdr else "sdr",
            }
            if grade:
                after = None
                if video.still or video.hdr:
                    entry["skipped"] = "still image" if video.still else "HDR requires explicit tone mapping; original preserved"
                else:
                    proxy_start = max(0.0, clip_start - handle)
                    proxy_end = min(video.duration if video.duration is not None else clip_end, clip_end + handle)
                    filename = f"{shot.key}.mp4"
                    proxy_path = stage / filename
                    codec, fallback = _render(ffmpeg, shot.source, proxy_path, proxy_start,
                                              proxy_end - proxy_start, curve, encoder)
                    proxy = _probe(ffprobe, proxy_path)
                    # A correctly indexed proxy must include the whole usable segment.
                    proxy_in = clip_start - proxy_start
                    needed_end = clip_end - proxy_start
                    if proxy.duration is None or proxy.duration + (1 / max(proxy.fps, 1)) + .005 < needed_end:
                        raise RuntimeError(f"{shot.key}: rendered proxy is shorter than the selected source range")
                    sample = times[len(times) // 2] - proxy_start
                    after = _sample_frame(ffmpeg, proxy_path, sample, proxy)
                    entry.update({
                        "proxy": str(out / filename), "proxy_encoder": codec,
                        "proxy_source_in": proxy_start, "proxy_source_out": proxy_end,
                        "proxy_src_start": proxy_in, "proxy_duration": proxy.duration,
                        "handle_before": proxy_in, "handle_after": proxy_end - clip_end,
                        "metrics_before_preview_frame": _measure([midframe]),
                        "metrics_after_preview_frame": _measure([after]), "encoder_fallbacks": fallback,
                    })
                comparisons.append((label, midframe, after))

            results.append(entry)

        _sheet(stage / "original_contact_sheet.png", originals, compare=False)
        manifest_name = "graded_manifest.json" if grade else "color_audit.json"
        payload: dict[str, Any] = {
            "ok": True, "mode": "grade" if grade else "audit", "plan": str(plan), "shot_count": len(shots),
            "interview_reference_y_median": target,
            "metrics_space": "8-bit RGB-decoded luma; sampled within selected source ranges. HDR metrics are not tone-mapped.",
            "original_contact_sheet": str(out / "original_contact_sheet.png"), "manifest": str(out / manifest_name),
            "shots": results,
        }
        if grade:
            _sheet(stage / "before_after_contact_sheet.png", comparisons, compare=True)
            payload["before_after_contact_sheet"] = str(out / "before_after_contact_sheet.png")
        (stage / manifest_name).write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        files = sorted((p for p in stage.iterdir() if p.name != manifest_name), key=lambda p: p.name)
        # The manifest is the completion marker: publish it last. Reserve each destination
        # without overwriting unrelated, concurrently-created files.
        published = []
        try:
            for file in [*files, stage / manifest_name]:
                destination = out / file.name
                try:
                    os.link(file, destination)
                    published.append(destination)
                except OSError as exc:
                    if exc.errno not in (errno.EPERM, errno.ENOTSUP, errno.EACCES, errno.EXDEV, errno.ENOSYS):
                        raise
                    with destination.open("xb") as target_file:
                        published.append(destination)
                        with file.open("rb") as source_file:
                            shutil.copyfileobj(source_file, target_file, length=1024 * 1024)
        except BaseException:
            for destination in published:
                destination.unlink(missing_ok=True)
            raise
        return payload
    except BaseException:
        if stage is not None:
            shutil.rmtree(stage, ignore_errors=True)
        try:
            out.rmdir()
        except OSError:
            pass
        raise
    finally:
        if stage is not None:
            shutil.rmtree(stage, ignore_errors=True)


def _execute(args: argparse.Namespace, *, grade: bool) -> int:
    try:
        if not args.out_dir:
            raise ValueError("--out-dir is required for plan color audit/grade and must be a new directory")
        plan = Path(args.plan).expanduser().resolve()
        out = Path(args.out_dir).expanduser().resolve()
        payload = _out_file_set(plan, out, grade=grade, samples=args.samples,
                                handle=getattr(args, "handle", 1.0), encoder=getattr(args, "encoder", "auto"))
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    except (OSError, KeyError, AttributeError, ValueError, TypeError, RuntimeError, subprocess.TimeoutExpired) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1


def cmd_plan_audit(args: argparse.Namespace) -> int:
    """Adapter for media_tools.py audit-color --plan."""
    return _execute(args, grade=False)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    for name in ("audit", "grade"):
        sub = commands.add_parser(name, help=f"{name.capitalize()} actual shots used in a plan")
        sub.add_argument("--plan", required=True, help="Input plan JSON; never modified")
        sub.add_argument("--out-dir", required=True, help="New output directory, e.g. LocalAssets/project/graded")
        sub.add_argument("--samples", type=int, default=3, help="Samples within each actual source cut (1–12)")
        if name == "grade":
            sub.add_argument("--handle", type=float, default=1.0, help="Extra source seconds on each side, clipped to media bounds")
            sub.add_argument("--encoder", choices=("auto", "libx264", "h264_videotoolbox", "h264_nvenc"),
                             default="auto", help="Auto tries native hardware, then libx264 if needed")
    args = parser.parse_args()
    return _execute(args, grade=args.action == "grade")


if __name__ == "__main__":
    raise SystemExit(main())
