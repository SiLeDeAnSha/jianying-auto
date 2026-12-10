"""Animated document insert: PDFs are rasterized locally, first page only."""
from __future__ import annotations

from pathlib import Path
import shutil
import sys
import tempfile

from PIL import Image, ImageDraw, ImageFilter, ImageOps

if __package__:
    from . import editorial_graphics as graphics
    from .jy_core import fs_atomic, media_env
else:
    import editorial_graphics as graphics
    from jy_core import fs_atomic, media_env


BACKGROUNDS = {"navy": (14, 26, 44), "charcoal": (24, 26, 30)}
PANEL = (231, 138, 800, 804)
_MEDIA_FLAGS = ["-hide_banner", "-loglevel", "error", "-nostdin"]


def _read_paper(filename: Path) -> Image.Image:
    with Image.open(filename) as image:
        rgba = ImageOps.exif_transpose(image).convert("RGBA")
    paper = Image.new("RGBA", rgba.size, "white")
    paper.alpha_composite(rgba)
    return paper.convert("RGB")


def raster_document(source: Path, scratch: Path):
    if source.suffix.lower() in {".png", ".jpg", ".jpeg"}:
        return _read_paper(source), "image"
    if source.suffix.lower() != ".pdf":
        raise graphics.GraphicsError("Use a PDF, PNG, or JPG document.")
    calls = []
    if binary := shutil.which("pdftoppm"):
        stem = scratch / "pdf-page"
        calls.append(("pdftoppm", [binary, "-f", "1", "-l", "1", "-singlefile", "-scale-to", "1800",
                                   "-png", str(source), str(stem)], scratch / "pdf-page.png"))
    if sys.platform == "darwin":
        if binary := shutil.which("sips"):
            out = scratch / "sips-page.png"
            calls.append(("sips", [binary, "-s", "format", "png", "-Z", "1800", str(source),
                                    "--out", str(out)], out))
        if binary := shutil.which("qlmanage"):
            calls.append(("qlmanage", [binary, "-t", "-s", "1800", "-o", str(scratch), str(source)],
                          scratch / (source.name + ".png")))
    failures = []
    for name, argv, output in calls:
        try:
            graphics.run_local(argv, timeout=30)
            return _read_paper(output), name
        except (graphics.GraphicsError, OSError, Image.DecompressionBombError) as exc:
            failures.append(f"{name}: {exc}")
    detail = f" Tried {'; '.join(failures)}" if failures else ""
    raise graphics.GraphicsError("Cannot rasterize the PDF locally. Install pdftoppm (Poppler), or export "
                                 f"the first page as PNG/JPG and retry.{detail}")


def _document_plate(source: Image.Image, bg):
    # Supersample the local plate; the zoom moves only this plate, never the typography.
    _, _, width, height = PANEL
    plate = Image.new("RGBA", (width * 2, height * 2), bg + (255,))
    available = (round(width*1.70), round(height*1.70))
    paper = ImageOps.contain(source, available, Image.Resampling.LANCZOS)
    x, y = ((plate.width - paper.width) // 2, (plate.height - paper.height) // 2)
    shadow = Image.new("RGBA", plate.size)
    ImageDraw.Draw(shadow).rectangle((x+9, y+16, x+paper.width+9, y+paper.height+16), fill=(0, 0, 0, 190))
    plate.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(26)))
    plate.paste(paper, (x, y))
    return plate.convert("RGB")


def _title_plate(texts, bg, font):
    plate = Image.new("RGBA", graphics.CANVAS, bg + (255,))
    metrics = []
    title_x = 1097
    prepared = []
    for label, style, px, minimum, color in zip(
            texts, ("serif", "sans", "sans"), (72, 40, 28), (34, 25, 20),
            ("#fff8e9", "#e4cc9b", "#c5cedb")):
        if label:
            mask, font_px = graphics.text_mask(label, style=style, font_path=font, max_width=graphics.SAFE_X[1]-title_x,
                                                max_height=95, size=px, minimum=minimum)
            prepared.append((label, mask, font_px, color))
    height = sum(mask.height for _, mask, _, _ in prepared) + (len(prepared)-1)*29
    y = (graphics.CANVAS[1] - height) // 2
    for label, mask, font_px, color in prepared:
        box = graphics.paste_text(plate, mask, (title_x, y), color, shadow=False)
        metrics.append({"text": label, "box": box, "font_px": font_px})
        y = box[3] + 29
    return plate.convert("RGB"), metrics


def _verify_video(target: Path, binary: str, fps: int, frames: int):
    info = media_env.probe_media_file(target, binary)
    if not info.get("has_video") or (info.get("width"), info.get("height")) != graphics.CANVAS:
        raise graphics.GraphicsError("The rendered MP4 is not a readable 1920×1080 video.")
    if abs(info.get("fps", 0) - fps) > .001 or abs(info["duration_sec"] - frames / fps) > 1 / fps:
        raise graphics.GraphicsError("The rendered MP4 has unexpected timing.")
    return info["duration_sec"]


def render_doc_intro(args):
    source = graphics.local_input(args.input)
    output = graphics.output_path(args.out, ".mp4")
    if not .16 <= args.duration <= 30 or not 10 <= args.fps <= 60:
        raise graphics.GraphicsError("--duration must be 0.16–30 seconds and --fps 10–60.")
    count = max(2, round(args.duration * args.fps))
    title, subtitle, credit = (graphics.clean_label(value, label, required=label == "title")
                               for label, value in (("title", args.title), ("subtitle", args.subtitle), ("credit", args.credit)))
    # Prefer the system binary but support JianYing's local fallback and explicit flags.
    ffmpeg = graphics.find_binary(args.ffmpeg, "ffmpeg")
    ffprobe = graphics.find_binary(args.ffprobe, "ffprobe")
    bg = BACKGROUNDS[args.background]
    title_plate, boxes = _title_plate((title, subtitle, credit), bg, args.font)
    with tempfile.TemporaryDirectory(prefix="jy-document-intro-") as tmp:
        scratch = Path(tmp)
        paper, rasterizer = raster_document(source, scratch)
        base = scratch / "base.png"
        layer = scratch / "document.png"
        partial = scratch / "output.mp4"
        title_plate.save(base)
        _document_plate(paper, bg).save(layer)
        x, y, width, height = PANEL
        t = f"(on/{count-1})"
        zoom = f"1+0.066*{t}*{t}*(3-2*{t})"
        filters = (f"[1:v]zoompan=z='{zoom}':x='iw/2-iw/zoom/2':y='ih/2-ih/zoom/2':"
                   f"d={count}:s={width}x{height}:fps={args.fps},"
                   f"format=yuv420p[doc];[0:v]format=yuv420p[plate];"
                   f"[plate][doc]overlay=x={x}:y={y}:shortest=1[out]")
        graphics.run_local([ffmpeg, *_MEDIA_FLAGS, "-filter_complex_threads", "1", "-loop", "1",
                            "-framerate", str(args.fps), "-i", str(base), "-i", str(layer),
                            "-filter_complex", filters, "-map", "[out]", "-frames:v", str(count), "-an",
                            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
                            "-preset", "fast", "-crf", "18", str(partial)], timeout=240)
        duration = _verify_video(partial, ffprobe, args.fps, count)
        fs_atomic.publish_new_file(partial, output)
    return {"out": str(output), "size": list(graphics.CANVAS), "source_page": 1,
            "rasterizer": rasterizer, "duration_sec": duration, "fps": args.fps,
            "frame_count": count, "text_boxes": boxes}
