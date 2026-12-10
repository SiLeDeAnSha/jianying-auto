"""Offline raster title cards, lower thirds and mobile playback previews."""
from __future__ import annotations

import argparse
import io
import json
import os
from functools import lru_cache
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unicodedata

from PIL import Image, ImageColor, ImageDraw, ImageFilter, ImageFont, ImageOps

if __package__:
    from .jy_core import fs_atomic, media_env
else:
    from jy_core import fs_atomic, media_env


class GraphicsError(ValueError):
    """An input or layout could not be rendered as requested."""


CANVAS = (1920, 1080)
SAFE_X = (231, 1689)
SAFE_Y = (130, 950)
_DOT = re.compile(r"[ \t\u3000]*[·・][ \t\u3000]*")
_WINDOWS_FONTS = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
_MAC_FONTS = Path("/System/Library/Fonts/Supplemental")
_NOTO = Path("/usr/share/fonts/opentype/noto")
_FONT_OPTIONS = {
    "serif": [
        (_MAC_FONTS / "Songti.ttc", 1), (_WINDOWS_FONTS / "simsun.ttc", 0),
        (_NOTO / "NotoSerifCJK-Bold.ttc", 2), (_NOTO / "NotoSerifCJK-Regular.ttc", 2),
    ],
    "sans": [
        (_MAC_FONTS / "Hiragino Sans GB.ttc", 2), (_WINDOWS_FONTS / "msyhbd.ttc", 0),
        (_NOTO / "NotoSansCJK-Bold.ttc", 2), (Path("/System/Library/Fonts/STHeiti Medium.ttc"), 1),
    ],
}
_LATIN = {
    "serif": [(_MAC_FONTS / "Times New Roman Bold.ttf", 0), (_WINDOWS_FONTS / "timesbd.ttf", 0),
              ("DejaVuSerif-Bold.ttf", 0), (Path("/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf"), 0)],
    "sans": [(_MAC_FONTS / "Arial Bold.ttf", 0), (_WINDOWS_FONTS / "arialbd.ttf", 0),
             ("DejaVuSans-Bold.ttf", 0), (Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"), 0)],
}


def local_input(value) -> Path:
    path = media_env.source_path(value)
    if not path.is_file():
        raise GraphicsError(f"Input file not found: {path}")
    return path


def clean_label(value, name: str, *, required: bool = False) -> str:
    if not isinstance(value, str) or "\n" in value or "\r" in value or len(value) > 160:
        raise GraphicsError(f"{name} must be a single line of at most 160 characters.")
    label = _DOT.sub("·", value.strip())
    if required and not label:
        raise GraphicsError(f"{name} must not be empty.")
    return label


@lru_cache(maxsize=64)
def _load_font(path: str, size: int, index: int):
    return ImageFont.truetype(path, size, index=index)


def font_for(label: str, size: int, style: str, explicit: Path | None):
    if explicit:
        options = [(local_input(explicit), 0)]
    else:
        cjk = any(ord(char) > 591 and ord(char) not in (0x2013, 0x2014, 0x2026) for char in label)
        options = _FONT_OPTIONS[style] if cjk else _LATIN[style]
    for path, index in options:
        try:
            return _load_font(str(path), size, index)
        except OSError:
            continue
    if not explicit and not cjk:
        return ImageFont.load_default(size=size)
    raise GraphicsError(f"No usable {style} font; provide a local font covering your text.")


def text_mask(label: str, *, style: str, font_path: Path | None, max_width: int, max_height: int,
              size: int, minimum: int, letter_spacing: float = 0) -> tuple[Image.Image, int]:
    """Fit using visible glyph boxes. Render interpuncts as a symmetric compact circle."""
    draw = ImageDraw.Draw(Image.new("L", (1, 1)))
    # Preserve font shaping for ordinary text when tracking is zero (e.g. Latin kerning).
    parts = []
    if letter_spacing:
        for char in label:
            if (unicodedata.combining(char) or "\ufe00" <= char <= "\ufe0f") and parts:
                parts[-1] += char
            else:
                parts.append(char)
    else:
        parts = [piece for piece in re.split(r"(·)", label) if piece]
    for px in range(size, minimum - 1, -1):
        font = font_for(label, px, style, font_path)
        glyphs = []
        cursor = 0.0
        padding = max(2, round(px * .095))
        radius = max(1, round(px * .049))
        for index, token in enumerate(parts):
            if token == "·":
                # Compact tracking independent of the fullwidth spacing in the font.
                y = -round(px * .35)
                prior_edge = glyphs[-1][2][2] if glyphs else round(cursor)
                cx = prior_edge + padding + radius
                box = (cx - radius, y - radius, cx + radius + 1, y + radius + 1)
                glyphs.append((token, None, box))
                cursor = box[2] + padding
            else:
                x = round(cursor)
                box = draw.textbbox((x, 0), token, font=font, anchor="ls")
                if index and parts[index - 1] == "·":
                    correction = round(cursor) - box[0]
                    x += correction
                    box = (box[0]+correction, box[1], box[2]+correction, box[3])
                glyphs.append((token, x, box))
                cursor = x + draw.textlength(token, font=font)
            if index < len(parts) - 1 and token != "·" and parts[index + 1] != "·":
                cursor += letter_spacing
        visible = [box for _, _, box in glyphs if box[3] > box[1]]
        if not visible:
            break
        left = min(box[0] for box in visible)
        top = min(box[1] for box in visible)
        right = max(box[2] for box in visible)
        bottom = max(box[3] for box in visible)
        if right - left > max_width or bottom - top > max_height:
            continue
        mask = Image.new("L", (max(1, right-left), max(1, bottom-top)))
        layer = ImageDraw.Draw(mask)
        for token, x, box in glyphs:
            if token == "·":
                x1, y1, x2, y2 = box
                layer.ellipse((x1-left, y1-top, x2-left-1, y2-top-1), fill=255)
            else:
                layer.text((x-left, -top), token, font=font, anchor="ls", fill=255)
        actual = mask.getbbox()
        if actual:
            return mask.crop(actual), px
    raise GraphicsError(f"Text exceeds the title-safe area: {label!r}. Shorten it or use another font.")


def paste_text(canvas: Image.Image, mask: Image.Image, xy: tuple[int, int], color, *, shadow: bool = True):
    x, y = xy
    if shadow:
        pad = 27
        offset_mask = Image.new("L", (mask.width + 2 * pad, mask.height + 2 * pad))
        offset_mask.paste(mask, (pad, pad))
        for blur, opacity, offset in ((9, .80, 3), (3, .75, 2)):
            soft = offset_mask.filter(ImageFilter.GaussianBlur(blur)).point(lambda value: int(value * opacity))
            layer = Image.new("RGBA", soft.size, (0, 0, 0, 0))
            layer.putalpha(soft)
            canvas.alpha_composite(layer, (x - pad, y - pad + offset))
    rgba = Image.new("RGBA", mask.size, color)
    rgba.putalpha(mask)
    canvas.alpha_composite(rgba, xy)
    return [x, y, x + mask.width, y + mask.height]


def read_frame(path: Path, *, at: float = 0, ffmpeg: str = "ffmpeg") -> Image.Image:
    if path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tiff", ".tif"}:
        with Image.open(path) as image:
            return ImageOps.exif_transpose(image).convert("RGB")
    if not 0 <= at < float("inf"):
        raise GraphicsError("--at must be a finite non-negative time in seconds.")
    ffmpeg = find_binary(ffmpeg, "ffmpeg")
    process = run_local([ffmpeg, "-hide_banner", "-loglevel", "error", "-protocol_whitelist",
                         "file,pipe", "-ss", str(at), "-i", str(path), "-map", "0:V:0",
                         "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "pipe:1"])
    if not process.stdout:
        raise GraphicsError(f"No video frame found at {at:g}s in {path.name}.")
    with Image.open(io.BytesIO(process.stdout)) as image:
        return image.convert("RGB")


def find_binary(requested: str, usual: str) -> str:
    if requested != usual:
        return requested
    return media_env.find_jianying_binary(usual, is_win=os.name == "nt", is_mac=sys.platform == "darwin")


def run_local(command: list[str], *, timeout: int = 120):
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GraphicsError(f"Could not run {Path(command[0]).name}: {exc}") from exc
    if result.returncode:
        error = result.stderr.decode("utf-8", "replace").strip().splitlines()
        raise GraphicsError(f"{Path(command[0]).name} failed: {'; '.join(error[-3:])}")
    return result


def output_path(path: Path, extension: str) -> Path:
    if path is None or path.suffix.lower() != extension:
        raise GraphicsError(f"--out must be a {extension} path.")
    path = path.expanduser().absolute()
    if path.exists() or path.is_symlink():
        raise GraphicsError(f"Output already exists: {path}")
    return path


def write_png(image: Image.Image, output: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="jy-editorial-still-") as folder:
        temporary = Path(folder) / "still.png"
        image.save(temporary, format="PNG")
        fs_atomic.publish_new_file(temporary, output)


def _preview_text_box(raw: str) -> tuple[str, tuple[int, int, int, int]]:
    try:
        label, coords = raw.rsplit(":", 1)
        x, y, width, height = map(int, coords.split(","))
        label = clean_label(label, "label", required=True)
        if min(x, y) < 0 or min(width, height) <= 0:
            raise ValueError()
    except ValueError as exc:
        raise argparse.ArgumentTypeError("Use LABEL:X,Y,W,H in source-frame pixels.") from exc
    return label, (x, y, width, height)


def mobile_preview(args):
    output = output_path(args.out, ".png")
    if not 160 <= args.width <= 2160:
        raise GraphicsError("--width must be 160–2160.")
    if not 0 <= args.at < float("inf"):
        raise GraphicsError("--at must be a finite non-negative time in seconds.")
    source = read_frame(local_input(args.input), at=args.at, ffmpeg=args.ffmpeg)
    phone = (args.width, round(args.width * 16 / 9))
    scale = min(phone[0] / source.width, phone[1] / source.height)
    frame_size = (max(1, round(source.width * scale)), max(1, round(source.height * scale)))
    origin = ((phone[0] - frame_size[0]) // 2, (phone[1] - frame_size[1]) // 2)
    preview = Image.new("RGB", phone)
    preview.paste(source.resize(frame_size, Image.Resampling.LANCZOS), origin)
    draw = ImageDraw.Draw(preview)
    overlays = []
    caption_px = max(10, round(args.width * .032))
    # Put numbered markers around the supplied text boxes, not over the text being assessed.
    marker_font = ImageFont.load_default(size=caption_px)
    for index, (label, (x, y, w, h)) in enumerate(args.text_box, 1):
        if x + w > source.width or y + h > source.height:
            raise GraphicsError(f"Text box {label!r} exceeds the source frame.")
        corners = [origin[0]+round(x*scale), origin[1]+round(y*scale),
                   origin[0]+round((x+w)*scale)-1, origin[1]+round((y+h)*scale)-1]
        mapped_h = h * frame_size[1] / source.height
        if corners[0] <= corners[2] and corners[1] <= corners[3]:
            draw.rectangle(corners, outline="#f2cc72", width=1)
        overlays.append({"label": label, "source_height_px": h,
                         "phone_height_px": round(mapped_h, 2), "source_box": [x, y, w, h]})
        # The legend in the lower letterbox keeps critical labels visibly untouched.
        legend_y = origin[1] + frame_size[1] + 9 + (index - 1) * (caption_px + 5)
        if legend_y + caption_px + 2 < preview.height:
            legend = f"{index}. {label}: {mapped_h:.1f}px"
            legend_font = font_for(legend, caption_px, "sans", None)
            if draw.textlength(legend, font=legend_font) > preview.width - 18:
                legend = f"{index}. {mapped_h:.1f}px"
            draw.text((9, legend_y), legend, font=legend_font, fill="#f2cc72")
        if corners[0] > caption_px + 5:
            draw.text((corners[0]-caption_px-3, corners[1]), str(index), font=marker_font, fill="#f2cc72")
    write_png(preview, output)
    return {"out": str(output), "phone_size": list(phone), "source_size": list(source.size),
            "player_box": [*origin, *frame_size], "text_heights": overlays,
            "notes": [] if overlays else ["No boxes supplied; pass --text-box to measure key text (no OCR)."]}


def _relative_luminance(rgb) -> float:
    def linear(byte):
        value = byte / 255
        return value / 12.92 if value <= .04045 else ((value + .055) / 1.055)**2.4
    r, g, b = (linear(channel) for channel in rgb[:3])
    return .2126*r + .7152*g + .0722*b


def _contrast(color, background: Image.Image, box: list[int]) -> float:
    lum = _relative_luminance(color)
    sampled = background.crop(box).resize((16, 8), Image.Resampling.BOX)
    return round(min((max(lum, other)+.05)/(min(lum, other)+.05)
                     for pixel in sampled.getdata() for other in [_relative_luminance(pixel)]), 2)


def compose_namecard(name: str, line1: str, line2: str, *, preset: str = "navy_card",
                     name_font: Path | None = None, identity_font: Path | None = None,
                     letter_spacing: float = 0, highlight: str = "#e2c898",
                     bg_sample: Path | None = None):
    if preset not in {"navy_card", "minimal_shadow"}:
        raise GraphicsError(f"Unknown namecard preset: {preset!r}.")
    try:
        letter_spacing = float(letter_spacing)
        if not 0 <= letter_spacing <= 15:
            raise ValueError()
        color = ImageColor.getrgb(highlight)
        if len(color) != 3:
            raise ValueError()
    except (TypeError, ValueError) as exc:
        raise GraphicsError("letter_spacing must be 0–15 and highlight an opaque color (e.g. #e2c898).") from exc
    texts = [clean_label(string, key, required=True) for key, string in
             (("name", name), ("line1", line1), ("line2", line2))]
    prepared = [text_mask(label, style=style, font_path=font, max_width=1300, max_height=82,
                          size=size, minimum=minimum, letter_spacing=letter_spacing)
                for label, style, font, size, minimum in zip(
                    texts, ("serif", "sans", "sans"), (name_font, identity_font, identity_font),
                    (81, 40, 40), (52, 33, 33))]
    panel = Image.new("RGBA", CANVAS, (0, 0, 0, 0))
    panel_box = None
    left, top = SAFE_X[0], 691
    inset = 34 if preset == "navy_card" else 0
    if preset == "navy_card":
        width = max(410, prepared[0][0].width+2*inset, max(m.width for m, _ in prepared[1:])+2*inset)
        height = 141
        panel_x, panel_y = left, 804
        tile = Image.new("RGBA", (width, height))
        draw = ImageDraw.Draw(tile)
        for y in range(height):
            t = y/(height-1)
            draw.line((0, y, width-1, y), fill=(round(19-8*t), round(41-11*t), round(68-11*t), 220))
        mask = Image.new("L", tile.size)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, width-1, height-1), radius=25, fill=220)
        tile.putalpha(mask)
        panel.alpha_composite(tile, (panel_x, panel_y))
        panel_box = [panel_x, panel_y, panel_x + width, panel_y + height]
    rendered = panel.copy()
    positions = [(left+inset, top), (left+inset, 825), (left+inset, 878)]
    fills = [(255, 255, 255), (255, 255, 255), color]
    report = {"preset": preset, "size": list(CANVAS), "panel_box": panel_box,
              "lines": [], "contrast": None, "warnings": []}
    for label, (mask, font_px), xy, fill in zip(texts, prepared, positions, fills):
        box = paste_text(rendered, mask, xy, fill)
        if box[2] > SAFE_X[1] or box[3] > SAFE_Y[1]:
            raise GraphicsError(f"Text exceeds the title-safe area: {label!r}.")
        report["lines"].append({"text": label, "box": box, "font_px": font_px})
    if bg_sample:
        sample = read_frame(local_input(bg_sample)).resize(CANVAS, Image.Resampling.LANCZOS).convert("RGBA")
        sample.alpha_composite(panel)
        ratios = [_contrast(fill, sample, line["box"]) for fill, line in zip(fills, report["lines"])]
        report["contrast"] = {"approx_wcag": ratios, "threshold": 4.5, "shadow_excluded": True}
        if any(ratio < 4.5 for ratio in ratios):
            if preset == "minimal_shadow":
                report["warnings"].append("Low contrast on this frame; use navy_card or reposition on a darker area.")
            else:
                report["warnings"].append("Low contrast on this frame; move the card to a darker area or darken the area behind the name.")
    return rendered, report


def render_namecards(args, new_output_dir):
    if args.batch:
        if args.out or args.name or args.line1 or args.line2 or args.bg_sample:
            raise GraphicsError("Use either --batch with --out-dir or --name/--line1/--line2 with --out.")
        if args.out_dir is None:
            raise GraphicsError("--batch requires --out-dir.")
        spec = local_input(args.batch)
        rows = json.loads(spec.read_text(encoding="utf-8-sig"))
        if not isinstance(rows, list) or not 1 <= len(rows) <= 100 or any(not isinstance(row, dict) for row in rows):
            raise GraphicsError("--batch expects a JSON array of 1–100 namecard objects.")
        target = args.out_dir.expanduser().absolute()
        results, taken = [], set()
        with new_output_dir(target) as staging:
            for index, row in enumerate(rows, 1):
                basename = row.get("output", f"namecard-{index:02d}.png")
                if (not isinstance(basename, str) or not re.fullmatch(r"[^<>:\"/\\|?*\x00-\x1f]+\.png", basename, re.I)
                        or basename.casefold() in taken):
                    raise GraphicsError(f"Batch output must be a unique PNG basename: {basename!r}.")
                taken.add(basename.casefold())
                paths = {}
                for name in ("name_font", "identity_font", "bg_sample"):
                    if row.get(name) is not None and not isinstance(row[name], str):
                        raise GraphicsError(f"Batch {name} must be a file path.")
                    paths[name] = spec.parent / row[name] if row.get(name) else getattr(args, name)
                image, report = compose_namecard(
                    row.get("name"), row.get("line1"), row.get("line2"), **paths,
                    preset=row.get("preset", args.preset), letter_spacing=row.get("letter_spacing", args.letter_spacing),
                    highlight=row.get("highlight", args.highlight))
                image.save(staging / basename)
                results.append({"out": str(target / basename), **report})
        return {"out_dir": str(target), "cards": results}
    if args.out_dir:
        raise GraphicsError("--out-dir is only for --batch.")
    out = output_path(args.out, ".png")
    image, report = compose_namecard(args.name, args.line1, args.line2, preset=args.preset,
                                     letter_spacing=args.letter_spacing, highlight=args.highlight,
                                     name_font=args.name_font, identity_font=args.identity_font, bg_sample=args.bg_sample)
    write_png(image, out)
    return {"out": str(out), **report}
