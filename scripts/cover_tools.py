#!/usr/bin/env python3
"""Offline portrait candidates and manual-landmark cover composition.

Coordinates in the grid specification are pixels on EXIF-oriented source images.
Audio silence gates frame sampling; it does not establish expression or eye state.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

from PIL import Image, ImageDraw, ImageFont, ImageOps

if __package__:
    from . import doc_intro, editorial_graphics
    from .jy_core import media_env
else:
    import doc_intro
    import editorial_graphics
    from jy_core import media_env


class CoverError(ValueError):
    pass


def run(argv: list[str]) -> subprocess.CompletedProcess:
    try:
        completed = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True,
                                   text=True, encoding="utf-8", errors="replace", timeout=1200)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CoverError(f"Cannot run {argv[0]}: {exc}") from exc
    if completed.returncode:
        detail = completed.stderr.strip().splitlines()
        raise CoverError(f"{argv[0]} failed: {'; '.join(detail[-6:])}")
    return completed


@contextmanager
def new_output_dir(path: Path):
    target = path.expanduser().absolute()
    if target.exists() or target.is_symlink():
        raise CoverError(f"Output directory already exists: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".cover-stage-", dir=target.parent) as temp:
        staged = Path(temp)
        yield staged
        # Refuse any target that appeared while rendering, including empty directories.
        target.mkdir(exist_ok=False)
        published = []
        try:
            for file in staged.iterdir():
                dest = target / file.name
                file.rename(dest)
                published.append(dest)
        except OSError:
            for file in published:
                file.unlink()
            target.rmdir()
            raise


def save_json(out: Path, value: dict) -> None:
    out.write_text(json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2) + "\n",
                   encoding="utf-8")


def finite_number(value, default=None):
    try:
        value = float(value)
    except (ValueError, TypeError, OverflowError):
        return default
    return value if math.isfinite(value) else default


def local_file(path: Path) -> Path:
    path = media_env.source_path(path)
    if not path.is_file():
        raise CoverError(f"Input file not found: {path}")
    return path


_MARKER = re.compile(r"\bsilence_(start|end):\s*(-?(?:\d+(?:\.\d*)?|\.\d+)(?:[Ee][+-]?\d+)?)")


def pause_windows(log: str, video_start: float, video_end: float,
                  min_duration: float) -> list[tuple[float, float]]:
    start = None
    windows = []
    for match in _MARKER.finditer(log):
        kind, raw = match.groups()
        value = float(raw)
        if not math.isfinite(value):
            continue
        if kind == "start":
            start = value
        elif start is not None:
            windows.append((start, value))
            start = None
    if start is not None:
        windows.append((start, video_end))
    clipped = [(max(start, video_start), min(end, video_end)) for start, end in windows]
    return [(start, end) for start, end in clipped if end - start >= min_duration - 1e-4]


def pick_times(windows: list[tuple[float, float]], limit: int) -> list[tuple[float, tuple[float, float]]]:
    if len(windows) > limit:
        # Preserve opening and ending pauses if possible, not just the first few.
        positions = [len(windows) // 2] if limit == 1 else [
            round(i * (len(windows) - 1) / (limit - 1)) for i in range(limit)
        ]
        windows = [windows[i] for i in positions]
    samples = []
    for start, end in windows:
        samples.append(((start + end) / 2, (start, end)))
    # Long natural pauses can yield more than one useful portrait.
    for duration, index in sorted(((b - a, i) for i, (a, b) in enumerate(windows)), reverse=True):
        if len(samples) >= limit or duration < .95:
            break
        start, end = windows[index]
        for fraction in (0.25, 0.75):
            if len(samples) < limit:
                samples.append((start + fraction * duration, (start, end)))
    return sorted(samples)


def capture_candidates(source: Path, staging: Path, source_no: int, args) -> dict:
    local = ["-protocol_whitelist", "file,pipe"]
    probe = run(media_env.ffprobe_command(
        args.ffprobe, source, input_options=local,
        reports=("-show_streams", "-show_format"), json_option="-of",
    ))
    meta = json.loads(probe.stdout)
    streams = meta.get("streams", [])
    video = media_env.first_stream(streams, "video", exclude_attached_picture=True)
    audio = media_env.first_stream(streams, "audio")
    record = {"source": str(source), "status": "ok", "candidates": []}
    if video is None or audio is None:
        record["status"] = "missing_video" if video is None else "missing_audio"
        return record

    fmt = meta.get("format", {})
    origin = finite_number(fmt.get("start_time"), 0.0)
    video_start = finite_number(video.get("start_time"), origin)
    video_duration = finite_number(video.get("duration"))
    fallback_end = origin + finite_number(fmt.get("duration"), 0.0)
    video_end = video_start + video_duration if video_duration else fallback_end
    if video_end <= video_start:
        raise CoverError(f"Could not determine video duration: {source}")
    audio_start = finite_number(audio.get("start_time"), origin)
    audio_duration = finite_number(audio.get("duration"))
    audio_end = min(video_end, audio_start + audio_duration) if audio_duration else video_end
    # With -copyts and no -start_at_zero, filter PTS and stream boundaries use the same origin.
    measured = run([args.ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "info", "-copyts", *local,
                    "-i", str(source), "-map", f"0:{audio['index']}", "-vn", "-sn", "-dn",
                    "-af", f"silencedetect=n={args.silence_db}dB:d={args.min_pause}",
                    "-f", "null", "-"])
    windows = pause_windows(measured.stderr, max(video_start, audio_start), audio_end, args.min_pause)
    if not windows:
        record["status"] = "no_pause_found"
        return record
    record["pause_count"] = len(windows)
    for i, (timestamp, (first, last)) in enumerate(pick_times(windows, args.limit_per_source), 1):
        # At least 0.1s clips from EOF; never seek beyond the video stream.
        if timestamp > video_end - .10:
            continue
        name = f"portrait-{source_no:02d}-{i:02d}.jpg"
        seek = max(0.0, timestamp - origin)
        run([args.ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", *local,
             "-ss", f"{seek:.5f}", "-i", str(source), "-map", f"0:{video['index']}",
             "-t", f"{max(.001, last - timestamp - .005):.5f}", "-frames:v", "1", "-vf", "scale=w='min(1280,iw)':h=-2:flags=lanczos,setsar=1",
             "-q:v", "2", str(staging / name)])
        if not (staging / name).is_file():
            continue
        record["candidates"].append({"file": name, "seconds": round(seek, 4),
                                     "pause_seconds": [round(first - origin, 4), round(last - origin, 4)],
                                     "source_index": source_no})
    if not record["candidates"]:
        record["status"] = "no_frame_found"
    return record


def contact_sheet(staging: Path, records: list[dict]) -> None:
    entries = [candidate for record in records for candidate in record["candidates"]]
    cols = min(4, len(entries))
    tw, th = 320, 180
    rows = math.ceil(len(entries) / cols)
    sheet = Image.new("RGB", (cols * tw, rows * (th + 27)), "#151a21")
    draw = ImageDraw.Draw(sheet)
    for i, entry in enumerate(entries):
        x, y = (i % cols) * tw, (i // cols) * (th + 27)
        with Image.open(staging / entry["file"]) as photo:
            thumb = ImageOps.contain(photo.convert("RGB"), (tw - 4, th - 4))
        sheet.paste(thumb, (x + (tw - thumb.width) // 2, y + (th - thumb.height) // 2))
        draw.text((x + 8, y + th + 4),
                  f"{entry['file']}   {entry['seconds']:.2f} s", fill="#f4f1e9")
    sheet.save(staging / "contact-sheet.jpg", quality=92)


def extract(args) -> dict:
    if not 1 <= args.limit_per_source <= 12 or not 1 <= len(args.sources) <= 16:
        raise CoverError("Use 1–16 sources and 1–12 candidates per source.")
    if not -80 <= args.silence_db <= -12 or not .18 <= args.min_pause <= 5:
        raise CoverError("Use --silence-db between -80 and -12 and --min-pause between 0.18 and 5 seconds.")
    paths = [local_file(x) for x in args.sources]
    with new_output_dir(args.out_dir) as staging:
        records = [capture_candidates(path, staging, i, args) for i, path in enumerate(paths, 1)]
        count = sum(len(record["candidates"]) for record in records)
        if count:
            contact_sheet(staging, records)
        report = {"sources": records, "count": count,
                  "contact_sheet": "contact-sheet.jpg" if count else None,
                  "warning": "Pause detection is not facial-expression recognition. Confirm closed mouth, open eyes and natural expression on the contact sheet before composing."}
        if not count:
            report["action"] = "No candidates; try a less negative silence threshold, shorter minimum pause, or inspect manually. No speech frames substituted."
        save_json(staging / "candidates.json", report)
    return report


def point(value, image_size: tuple[int, int], key: str) -> tuple[float, float]:
    if not isinstance(value, list) or len(value) != 2:
        raise CoverError(f"{key} needs two oriented-image pixel coordinates.")
    x, y = map(finite_number, value)
    width, height = image_size
    if x is None or y is None or not (0 <= x < width and 0 <= y < height):
        raise CoverError(f"{key} is outside the oriented image: {value!r}.")
    return x, y


def font_for(size: int, explicit: Path | None, cjk: bool):
    candidates = [explicit] if explicit else [
        Path("/System/Library/Fonts/Supplemental/Hiragino Sans GB.ttc"),
        Path("/System/Library/Fonts/Hiragino Sans GB.ttc"),
        Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts" / "msyh.ttc",
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
    ]
    if explicit is None and not cjk:
        return ImageFont.load_default(size=size)
    for candidate in candidates:
        try:
            return ImageFont.truetype(str(candidate), size)
        except OSError:
            pass
    raise CoverError("No usable title font found. Set spec.font to a local CJK .otf/.ttf/.ttc file.")


def text_line(draw, label: str, center: tuple[int, int], max_w: int, start_px: int,
              explicit: Path | None, fill: str, bounds_y: tuple[int, int]) -> tuple[int, int, int, int]:
    cjk = any(ord(ch) > 255 for ch in label)
    for size in range(start_px, max(18, round(start_px * .45)) - 1, -2):
        font = font_for(size, explicit, cjk)
        box = draw.textbbox(center, label, font=font, anchor="mm", stroke_width=1)
        if box[2] - box[0] <= max_w and bounds_y[0] <= box[1] <= box[3] <= bounds_y[1]:
            draw.text(center, label, font=font, fill=fill, anchor="mm", stroke_width=1,
                      stroke_fill="#17191d")
            return box
    raise CoverError("Title/subtitle cannot fit its safe zone; shorten it or choose a tighter font.")


def align(image: Image.Image, eyes: tuple[tuple[float, float], tuple[float, float]],
          nose: tuple[float, float], size: tuple[int, int], target_x: float, target_y: float,
          span: float) -> tuple[Image.Image, float, list[tuple[float, float]], float]:
    left, right = sorted(eyes)
    vx, vy = right[0] - left[0], right[1] - left[1]
    distance = math.hypot(vx, vy)
    if distance < 6 or vx / distance < .86:
        raise CoverError("Eye landmarks are too close or head roll exceeds 30 degrees.")
    ux, uy = vx / distance, vy / distance
    if not left[0] - distance * .3 <= nose[0] <= right[0] + distance * .3:
        raise CoverError("Nose bridge must be near the eye midpoint.")
    magnification = span / distance
    sx, sy = ux / magnification, uy / magnification
    # In eye-axis coordinates, align nose x and average eye y, without forcing the nose y.
    nose_proj = ux * nose[0] + uy * nose[1]
    eye_y = -uy * left[0] + ux * left[1]
    bias_x = ux * nose_proj - uy * eye_y - sx * target_x + sy * target_y
    bias_y = uy * nose_proj + ux * eye_y - sy * target_x - sx * target_y
    tile_w, tile_h = size
    for x, y in ((0, 0), (tile_w - 1, 0), (0, tile_h - 1), (tile_w - 1, tile_h - 1)):
        source_x, source_y = sx * x - sy * y + bias_x, sy * x + sx * y + bias_y
        if not 0 <= source_x < image.width or not 0 <= source_y < image.height:
            raise CoverError("Aligned crop extends past source edges; use a wider source or adjust eye_span_fraction/eye_y_fraction.")
    coefficients = (sx, -sy, bias_x, sy, sx, bias_y)
    transformed = image.transform(size, Image.Transform.AFFINE, coefficients, Image.Resampling.BICUBIC)

    def project(mark):
        x, y = mark[0] - bias_x, mark[1] - bias_y
        return (ux * x + uy * y) * magnification, (-uy * x + ux * y) * magnification

    mapped = [project(left), project(right)]
    nose_x = project(nose)[0]
    # Compare raster coordinates, not only the unrounded affine equations.
    error = max(abs(round(p[1]) - target_y) for p in mapped)
    error = max(error, abs(round(nose_x) - target_x))
    if error > 5.0:
        raise CoverError(f"Eye line/nose alignment error {error:.2f}px exceeds 5px.")
    if any(not 0 <= p[0] < tile_w for p in mapped):
        raise CoverError("Aligned eye landmarks are outside the tile.")
    return transformed, error, mapped, nose_x


def layout(records, width: int, height: int, columns: int, title: str, subtitle: str,
           font: Path | None, span_fraction: float, eye_y_fraction: float):
    rows = math.ceil(len(records) / columns)
    image = Image.new("RGB", (width, height), "#17191d")
    # Allocate clear space for a one-line headline and optional one-line subhead.
    caption = round(height * (.24 if subtitle else .19)) if title else 0
    grid_height = height - caption
    tile_w, tile_h = width // columns, grid_height // rows
    QA = []
    for i, (path, face, eyes, nose) in enumerate(records):
        row, col = divmod(i, columns)
        row_count = min(columns, len(records) - row * columns)
        origin_x = (width - row_count * tile_w) // 2 + col * tile_w
        origin_y = row * tile_h
        local_x, local_y = tile_w // 2, round(tile_h * eye_y_fraction)
        try:
            tile, error, in_frame, nose_x = align(face, eyes, nose, (tile_w, tile_h),
                                                  local_x, local_y, tile_w * span_fraction)
        except CoverError as exc:
            raise CoverError(f"{path.name}: {exc}") from exc
        image.paste(tile, (origin_x, origin_y))
        QA.append({"image": path.name, "tile": [origin_x, origin_y, tile_w, tile_h],
                   "eye_line_y": origin_y + local_y, "nose_axis_x": origin_x + local_x,
                   "actual_nose_x": round(origin_x + nose_x, 2),
                   "output_eyes": [[round(origin_x + p[0], 2), round(origin_y + p[1], 2)] for p in in_frame],
                   "max_alignment_error_px": error})
    text_boxes = []
    if title:
        draw = ImageDraw.Draw(image)
        title_size = round(min(width * .056, height * .09))
        top = grid_height + round(height * .012)
        bottom = round(height * .96)
        split = round(top + (bottom - top) * .64) if subtitle else bottom
        title_y = (top + split) // 2
        text_boxes.append(text_line(draw, title, (width // 2, title_y), round(width * .84),
                                    title_size, font, "#f7f3eb", (top, split - 3)))
        if subtitle:
            text_boxes.append(text_line(draw, subtitle, (width // 2, (split + bottom) // 2),
                                        round(width * .79), round(title_size * .54), font, "#dbd0bb",
                                        (split + 3, bottom)))
    return image, QA, text_boxes


def draw_alignment(clean: Image.Image, records: list[dict], crop: tuple[int, int] | None = None) -> Image.Image:
    image = clean.copy()
    draw = ImageDraw.Draw(image)
    for item in records:
        x, y, width, height = item["tile"]
        eye_y, nose_x = item["eye_line_y"], item["nose_axis_x"]
        draw.line((x, eye_y, x + width - 1, eye_y), fill="#ff4356", width=2)
        draw.line((nose_x, y, nose_x, y + height - 1), fill="#25afff", width=2)
        for ex, ey in item["output_eyes"]:
            draw.ellipse((ex - 5, ey - 5, ex + 5, ey + 5), outline="white", width=2)
    if crop:
        draw.rectangle((crop[0], 1, crop[1] - 1, image.height - 2), outline="#fadc63", width=4)
    return image


def make_grid(args) -> dict:
    spec_file = local_file(args.spec)
    spec = json.loads(spec_file.read_text(encoding="utf-8-sig"))
    if not isinstance(spec, dict):
        raise CoverError("Spec must be an object.")
    portraits = spec.get("portraits")
    if not isinstance(portraits, list) or not 1 <= len(portraits) <= 8:
        raise CoverError("Spec needs 1–8 annotated portraits.")
    records = []
    for entry in portraits:
        if not isinstance(entry, dict) or not isinstance(entry.get("image"), str):
            raise CoverError("Each portrait needs an image path and pixel landmarks.")
        path = local_file(spec_file.parent / entry["image"])
        with Image.open(path) as photo:
            face = ImageOps.exif_transpose(photo).convert("RGB")
        eyes = tuple(point(entry.get(k), face.size, k) for k in ("left_eye", "right_eye"))
        nose = point(entry.get("nose"), face.size, "nose")
        records.append((path, face, eyes, nose))
    settings = []
    for key, default in (("columns", min(4, len(records))), ("portrait_columns", min(2, len(records)))):
        value = spec.get(key, default)
        if type(value) is not int or not 1 <= value <= min(4, len(records)):
            raise CoverError(f"{key} must be an integer between 1 and {min(4, len(records))}.")
        settings.append(value)
    span = finite_number(spec.get("eye_span_fraction", .32))
    eye_y = finite_number(spec.get("eye_y_fraction", .38))
    if span is None or eye_y is None or not .20 <= span <= .62 or not .22 <= eye_y <= .58:
        raise CoverError("eye_span_fraction must be 0.20–0.62, eye_y_fraction 0.22–0.58.")
    labels = []
    for key in ("title", "subtitle"):
        value = spec.get(key, "")
        if not isinstance(value, str) or "\n" in value or "\r" in value or len(value) > 100:
            raise CoverError(f"{key} must be a single line of text.")
        labels.append(value.strip())
    if labels[1] and not labels[0]:
        raise CoverError("A subtitle requires a title.")
    font_value = spec.get("font")
    if font_value is not None and not isinstance(font_value, str):
        raise CoverError("font must be a path.")
    font = local_file(spec_file.parent / font_value) if font_value else None

    wide, wide_qa, wide_text = layout(records, 1920, 1080, settings[0], *labels, font, span, eye_y)
    tall, tall_qa, tall_text = layout(records, 1080, 1920, settings[1], *labels, font, span, eye_y)
    # Match 9:16 exactly in the source before resampling; lose 8px total vertically.
    cropw, croph = 603, 1072
    center = ((wide.width - cropw) // 2, (wide.width - cropw) // 2 + cropw)
    top = (wide.height - croph) // 2
    crops = {"left": center[0], "right": center[1], "top": top, "bottom": top + croph}
    preview = wide.crop((center[0], top, center[1], top + croph)).resize((1080, 1920), Image.Resampling.LANCZOS)
    subjects_cut = [i + 1 for i, item in enumerate(wide_qa)
                    if not all(center[0] <= e[0] < center[1] for e in item["output_eyes"])]
    title_cuts = any(box[0] < center[0] or box[2] > center[1] for box in wide_text)
    report = {"landscape": {"size": [1920, 1080], "portraits": wide_qa, "text_boxes": wide_text},
              "portrait_reflow": {"size": [1080, 1920], "portraits": tall_qa, "text_boxes": tall_text},
              "center_crop": {"source_box": crops, "cut_subjects": subjects_cut, "cut_text": title_cuts,
                              "safe": not subjects_cut and not title_cuts},
              "limitation": "QA checks the supplied landmarks and typography placement, not facial expression or landmark detection."}
    with new_output_dir(args.out_dir) as staging:
        for name, output in [
            ("cover-16x9.jpg", wide), ("cover-16x9-qa.jpg", draw_alignment(wide, wide_qa, center)),
            ("cover-9x16.jpg", tall), ("cover-9x16-qa.jpg", draw_alignment(tall, tall_qa)),
            ("cover-9x16-center-preview.jpg", preview),
        ]:
            output.save(staging / name, quality=94, subsampling=0)
        save_json(staging / "cover-report.json", report)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="command", required=True)
    p = modes.add_parser("extract-portraits", help="Sample frames exclusively from detected audio pauses.")
    p.add_argument("sources", type=Path, nargs="+")
    p.add_argument("--out-dir", type=Path, required=True)
    p.add_argument("--limit-per-source", type=int, default=6)
    p.add_argument("--silence-db", type=float, default=-32)
    p.add_argument("--min-pause", type=float, default=.38)
    p.add_argument("--ffmpeg", default="ffmpeg")
    p.add_argument("--ffprobe", default="ffprobe")
    p.set_defaults(func=extract)
    p = modes.add_parser("compose-grid", help="Compose 16:9 and 9:16 using manually supplied eye and nose pixels.")
    p.add_argument("--spec", type=Path, required=True)
    p.add_argument("--out-dir", type=Path, required=True)
    p.set_defaults(func=make_grid)
    p = modes.add_parser("mobile-preview", help="Preview still/video playback in a 9:16 phone viewport.")
    p.add_argument("input", type=Path)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--at", type=float, default=0, help="Video frame time in seconds.")
    p.add_argument("--width", type=int, default=390, help="Phone canvas width in pixels.")
    p.add_argument("--text-box", action="append", type=editorial_graphics._preview_text_box, default=[],
                   help="Key text LABEL:X,Y,W,H in source frame pixels (repeatable).")
    p.add_argument("--ffmpeg", default="ffmpeg")
    p.set_defaults(func=editorial_graphics.mobile_preview)
    p = modes.add_parser("render-namecard", help="Render transparent 1920×1080 interview name cards.")
    p.add_argument("--name")
    p.add_argument("--line1")
    p.add_argument("--line2")
    p.add_argument("--preset", choices=("navy_card", "minimal_shadow"), default="navy_card")
    p.add_argument("--name-font", type=Path)
    p.add_argument("--identity-font", type=Path)
    p.add_argument("--letter-spacing", type=float, default=0)
    p.add_argument("--highlight", default="#e2c898")
    p.add_argument("--bg-sample", type=Path)
    p.add_argument("--batch", type=Path)
    p.add_argument("--out", type=Path)
    p.add_argument("--out-dir", type=Path)
    p.set_defaults(func=lambda args: editorial_graphics.render_namecards(args, new_output_dir))
    p = modes.add_parser("render-doc-intro", help="Render a title intro from the first PDF page or an image.")
    p.add_argument("input", type=Path)
    p.add_argument("--title", required=True)
    p.add_argument("--subtitle", default="")
    p.add_argument("--credit", default="")
    p.add_argument("--duration", type=float, default=3.6)
    p.add_argument("--fps", type=int, default=25)
    p.add_argument("--background", choices=tuple(doc_intro.BACKGROUNDS), default="navy")
    p.add_argument("--font", type=Path)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--ffmpeg", default="ffmpeg")
    p.add_argument("--ffprobe", default="ffprobe")
    p.set_defaults(func=doc_intro.render_doc_intro)
    args = parser.parse_args(argv)
    try:
        result = args.func(args)
    except (CoverError, editorial_graphics.GraphicsError, OSError, json.JSONDecodeError,
            Image.DecompressionBombError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    out_dir = getattr(args, "out_dir", None)
    if out_dir is not None:
        result.setdefault("out_dir", str(out_dir.expanduser().absolute()))
    print(json.dumps({"ok": True, **result}, ensure_ascii=False, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
