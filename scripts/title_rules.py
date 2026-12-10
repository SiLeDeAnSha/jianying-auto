"""Title-safe geometry, native spacing diagnostics and independent text animation timing."""
from __future__ import annotations

import math
import re
from typing import Any, Callable

try:
    from .subtitle_tools import visual_width
except ImportError:  # CLI invoked as python scripts/build_from_plan.py
    from subtitle_tools import visual_width

TITLE_SAFE_FRACTION = .76
MOBILE_FONT_FLOORS = {"main_title": 7.5, "subtitle_title": 4.0, "interview_caption": 5.0}
# A conservative estimate calibrated against the oversized real v11 titles and the corrected v13.
# JianYing's native editable text renderer does not expose glyph bounds to the plan builder.
_TITLE_EM_RESERVE = 1.5
_TITLE_MARKERS = (
    "title", "chapter", "filmsub", "opening", "intro",
    "标题", "片名", "片头", "主标", "副标", "章节",
)
_HAN = r"[\u3400-\u9fff\U00020000-\U000323af]"
_HSPACE = r"[^\S\r\n]"
_SPACED_MID_DOT = re.compile(rf"(?:{_HSPACE}[·・]|[·・]{_HSPACE})")
_CJK_SPACING = re.compile(rf"{_HAN}{_HSPACE}+{_HAN}|[？，。！：；、]{_HSPACE}+{_HAN}|{_HAN}{_HSPACE}+[？，。！：；、]")
_DURATION_TEXT = re.compile(
    r"(?:(?:\d+(?:\.\d+)?|\.\d+)h)?"
    r"(?:(?:\d+(?:\.\d+)?|\.\d+)m)?"
    r"(?:(?:\d+(?:\.\d+)?|\.\d+)s)?",
    re.IGNORECASE,
)


class TitleRulesError(ValueError):
    """Carry warnings and measured title checks even when build is blocked."""

    def __init__(self, errors: list[str], report: dict[str, Any]):
        super().__init__(" | ".join(errors))
        self.title_report = report


def native_spacing(value: Any, label: str) -> int:
    """Preserve native JianYing integer control steps; don't truncate fractional values."""
    if isinstance(value, bool):
        raise ValueError(f"{label}: letter_spacing must be an integer number of native steps.")
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return int(value)
    if isinstance(value, str) and re.fullmatch(r"[+-]?\d+", value.strip()):
        return int(value)
    raise ValueError(f"{label}: letter_spacing must be an integer number of native steps.")


def animation_duration(
    style: dict[str, Any], direction: str, label: str, native_time: Callable[[str], int],
) -> int:
    """Resolve directional duration first; public numeric values are seconds, native values µs."""
    field = f"anim_{direction}_dur"
    value = style.get(field)
    if value is None:
        field = "anim_dur"
        value = style.get(field, .25)
        if value is None:
            value = .25
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        duration = round(value * 1_000_000)
    elif isinstance(value, str) and value.strip() and _DURATION_TEXT.fullmatch(value.strip()):
        duration = native_time(value.strip())
    else:
        duration = 0
    if duration <= 0:
        raise ValueError(f"{label}: {field} must be positive seconds or a time string such as '0.35s'.")
    return duration


def _is_title(track: str, seg: dict[str, Any], style: dict[str, Any]) -> bool:
    if seg.get("title_safe") is True or style.get("title_safe") is True:
        return True
    role = str(seg.get("role") or style.get("role") or "").casefold().strip()
    if role in ("caption", "subtitle", "lower_third", "nameplate", "字幕", "名牌"):
        return False
    raw_style = seg.get("style")
    style_names = [str(raw_style.get("base") or "")] if isinstance(raw_style, dict) else [str(raw_style or "")]
    terms = [track, role, *style_names]
    names = [re.sub(r"[^\w]|_", "", term.casefold()) for term in terms]
    return any(any(marker in name for marker in _TITLE_MARKERS) for name in names
               if not name.startswith(("subtitle", "caption")))


def _horz_transform(seg: dict[str, Any]) -> tuple[float, float]:
    clip = seg.get("clip") or {}
    pos = seg.get("pos")
    pos_x = pos[0] if pos else 0.0
    tx = float(clip.get("transform_x", clip.get("tx", pos_x)))
    scale_x = abs(float(clip.get("scale_x", clip.get("scale", 1))))
    if not math.isfinite(tx) or not math.isfinite(scale_x):
        raise ValueError(f"{seg['_label']}: title horizontal transform must be finite.")
    return tx, scale_x


def _mobile_text_role(track: str, seg: dict[str, Any], style: dict[str, Any]) -> str | None:
    role = str(seg.get("role") or style.get("role") or "").strip().casefold().replace("-", "_")
    if role in ("eyebrow", "chapter", "chapter_title", "chapter_question", "nameplate", "lower_third"):
        return None
    if role in ("main_title", "film_title", "title", "主标题", "主标"):
        return "main_title"
    if role in ("subtitle_title", "sub_title", "film_subtitle", "secondary_title", "副标题", "副标"):
        return "subtitle_title"
    if role in ("interview_caption", "interview_subtitle", "caption", "subtitle", "采访字幕", "字幕"):
        return "interview_caption"
    raw = seg.get("style")
    base = str(raw.get("base") if isinstance(raw, dict) else raw or "").casefold()
    if base in ("film_title", "main_title"):
        return "main_title"
    if base in ("film_sub", "film_subtitle", "subtitle_title", "secondary_title"):
        return "subtitle_title"
    if base in ("subtitle", "caption", "interview_caption") or track.casefold() in (
        "subtitles", "captions", "interviewsubtitles", "采访字幕", "字幕",
    ):
        return "interview_caption"
    return None


def _estimate_width(lines: list[str], em: float, spacing: int, scale: float) -> float:
    # Use nonnegative spacing for a conservative threshold; hand-measured bounds may be supplied.
    pad_per_char = max(0, spacing) * .05 * em * _TITLE_EM_RESERVE
    needed = max((visual_width(line) * em * _TITLE_EM_RESERVE
                  + max(0, len(line) - 1) * pad_per_char for line in lines), default=0.0)
    return needed * scale


def prepare_title_layout(
    resolved_tracks: list, text_styles: dict, width: int, height: int,
    resolve_style: Callable[[dict, dict], dict], *, auto_optical: bool = False,
    check_mobile: bool = False,
) -> dict[str, Any] | None:
    """Normalize optical corrections on copied segments and block titles outside the safe zone."""
    if width <= 0 or height <= 0:
        raise ValueError("Canvas dimensions must be positive.")
    errors: list[str] = []
    report: dict[str, Any] = {
        "safe_fraction": TITLE_SAFE_FRACTION, "titles": [], "spacing_warnings": [],
        "optical_adjustments": [], "errors": errors,
    }
    if check_mobile:
        report["mobile_warnings"] = []
    margin = (1 - TITLE_SAFE_FRACTION) / 2 * width
    for kind, track, segments in resolved_tracks:
        if kind != "text":
            continue
        for seg in segments:
            text = str(seg.get("text") or "")
            label = seg["_label"]
            style = resolve_style(seg, text_styles)
            warnings = report["spacing_warnings"]
            if _SPACED_MID_DOT.search(text):
                warnings.append(f"{label}: unnecessary spaces around the middle dot (·/・); remove them and use letter_spacing instead.")
            if _CJK_SPACING.search(text):
                warnings.append(f"{label}: manual spaces between Chinese characters or adjacent to fullwidth punctuation; use letter_spacing if tracking is needed.")
            spacing = native_spacing(style.get("letter_spacing", 0), label)
            if check_mobile and text.strip():
                role = _mobile_text_role(track, seg, style)
                if role:
                    clip = seg.get("clip") or {}
                    effective = float(style.get("size", 6)) * abs(float(clip.get("scale_y", clip.get("scale", 1))))
                    floor = MOBILE_FONT_FLOORS[role]
                    if not math.isfinite(effective) or effective < floor:
                        suggestion = (" Try an eyebrow + main title + subtitle instead of shrinking."
                                      if role == "subtitle_title" else " Increase the size for mobile playback.")
                        report["mobile_warnings"].append(
                            f"WARN {label}: {role} size {effective:g} is below the 1080p-equivalent "
                            f"mobile minimum {floor:g}.{suggestion}"
                        )
            centered = int(style.get("align", 1)) == 1
            title = _is_title(track, seg, style) and (centered or style.get("title_safe") is True)
            if (not title and style.get("optical_center_punct") is not True) or not text.strip():
                continue
            lines = text.strip().splitlines()
            em = float(style.get("size", 6)) * min(width, height) / 100
            if not math.isfinite(em) or em <= 0:
                errors.append(f"ERROR {label}: title size must be positive and finite.")
                continue
            tx, scale_x = _horz_transform(seg)
            optical = style.get("optical_center_punct")
            if optical is not None and not isinstance(optical, bool):
                errors.append(f"ERROR {label}: optical_center_punct must be true or false.")
                continue
            measured = seg.get("layout_bbox")
            if ((optical is True or (optical is None and auto_optical and title))
                    and centered and len(lines) == 1 and abs(tx) <= 1e-9
                    and not seg.get("keyframes") and text.rstrip().endswith(("？", "！", "。", "："))
                    and (measured is None or optical is True)):
                dx = .25 * em * scale_x
                tx += 2 * dx / width
                seg["clip"] = {**(seg.get("clip") or {}), "transform_x": tx}
                if measured is not None:
                    measured = [float(measured[0]) + dx / width, *measured[1:]]
                    seg["layout_bbox"] = measured
                report["optical_adjustments"].append({"label": label, "shift_px": round(dx, 3), "tx": round(tx, 6)})
            if not title:
                continue
            if measured is not None:
                x, _, w, _ = map(float, measured)
                left, right = x * width, (x + w) * width
                basis = "measured_bbox"
            else:
                estimated = _estimate_width(lines, em, spacing, scale_x)
                center = (1 + tx) * width / 2
                left = center - estimated / 2
                right = center + estimated / 2
                basis = "estimated_native_text"
            ratio = (right - left) / width
            ok = left >= margin - 1e-6 and right <= width - margin + 1e-6
            report["titles"].append({
                "label": label, "width_px": round(right - left, 2), "width_fraction": round(ratio, 4),
                "left_px": round(left, 2), "right_px": round(right, 2), "basis": basis, "ok": ok,
            })
            if not ok:
                errors.append(
                    f"ERROR {label}: title extends outside the 76% safe width "
                    f"(width {ratio:.1%}, horizontal bounds {left:.1f}–{right:.1f}px; "
                    f"require {margin:.1f}–{width - margin:.1f}px). Reduce its size, split the line, or reposition."
                )
    if errors:
        raise TitleRulesError(errors, report)
    if check_mobile or any(report[key] for key in ("titles", "spacing_warnings", "optical_adjustments")):
        return report
    return None
