#!/usr/bin/env python3
"""Subtitle proofreading (local glossary) & single-line anti-wrap engine for jianying-auto.

Zero external Python dependencies (pure stdlib, macOS & Windows).
Can be used standalone on .srt / .json files OR imported by scripts/build_from_plan.py.

Subcommands:
  process     Run glossary typo correction + single-line split/shrink on an SRT file -> SRT + JSON report.
  fix         Run glossary typo correction only on an SRT file -> SRT + JSON diff report.
  single-line Enforce single-line caption constraints (split / shrink / auto) on an SRT file.
  export-script Export plain spoken review text from a plan, JSON cues, or marked SRT.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys
import unicodedata
from typing import Any

IS_WIN = sys.platform == "win32"

# Punctuation priority for natural Chinese subtitle line splitting
STRONG_BREAK_CHARS = "。！？；…!?"
MEDIUM_BREAK_CHARS = "，、：,:"
CONJUNCTION_PATTERNS = (
    "但是",
    "不过",
    "而且",
    "所以",
    "因为",
    "然后",
    "并且",
    "如果",
    "同时",
    "还有",
    "以及",
    "或者",
    "就是",
    "其实",
    "特别是",
    "尤其是",
)
TRAILING_STRIP_CHARS = "，。、；：,.;:"


def _emit(payload: dict[str, Any], code: int = 0) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


def visual_width(text: str) -> float:
    """Estimate single-line visual width in CJK character units (Han=1.0, ASCII=0.55)."""
    w = 0.0
    for ch in text:
        if ch in "\r\n":
            continue
        code = ord(ch)
        if ch.isspace():
            w += 0.35
        elif code < 128:
            w += 0.55
        elif 0x3000 <= code <= 0x303F or 0xFF00 <= code <= 0xFFEF:
            w += 0.85
        else:
            w += 1.0
    return round(w, 2)


def check_cjk_punctuation_font(text: str, font: str, label: str, allow_tw_punct: bool = False) -> None:
    """Block known TW/HK punctuation conventions for Han text unless explicitly chosen."""
    if allow_tw_punct or not font:
        return
    if not any(0x3400 <= ord(ch) <= 0x9FFF or 0x20000 <= ord(ch) <= 0x323AF for ch in text):
        return
    name = unicodedata.normalize("NFKC", font).casefold().strip().removeprefix("fonttype.")
    compact = re.sub(r"[^\w]+|_", "", name)
    source_family = compact.startswith(("思源黑体", "思源黑體", "思源宋体", "思源宋體",
                                        "sourcehansans", "sourcehanserif", "notosanscjk", "notoserifcjk"))
    regional_source = source_family and bool(re.search(r"(tc|tw|hk)(?=$|[-_ .]|bold|heavy|medium|regular|light)", name))
    regional_other = bool(re.search(r"(^|[-_ .])(tc|tw|hk)($|[-_ .])", name))
    if (any(v in compact for v in ("台北黑体", "台北黑體", "臺北黑體", "taipeisans", "pingfangtc",
                                   "pingfanghk", "蘋方繁", "微軟正黑體", "microsoftjhenghei"))
            or regional_source or regional_other):
        raise ValueError(
            f"{label}: font {font!r} uses TW/HK centered punctuation. "
            "Choose a mainland Simplified Chinese font, or explicitly pass --allow-tw-punct."
        )


def parse_srt_text(raw: str, *, preserve_line_breaks: bool = False) -> list[dict[str, Any]]:
    """Parse timed cues; proofreading flattens each cue, while draft imports keep authored line breaks."""
    join_lines = "\n" if preserve_line_breaks else " "
    # Editors may leave spaces or tabs on the otherwise blank line between cues.
    blocks = re.split(r"\r?\n(?:[ \t]*\r?\n)+", raw.strip())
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
        body = join_lines.join(lines[ts_idx + 1 :]).strip()
        if body and end > start:
            items.append({"text": body, "start": round(start, 3), "duration": round(end - start, 3)})
    return items


def _fmt_srt_ts(sec: float) -> str:
    ms_total = max(0, int(round(sec * 1000)))
    h, rem = divmod(ms_total, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def format_srt(items: list[dict[str, Any]]) -> str:
    out_blocks: list[str] = []
    for idx, it in enumerate(items, 1):
        start = float(it["start"])
        end = start + float(it["duration"])
        out_blocks.append(f"{idx}\n{_fmt_srt_ts(start)} --> {_fmt_srt_ts(end)}\n{it['text'].strip()}")
    return "\n\n".join(out_blocks) + ("\n" if out_blocks else "")


def load_glossary(paths: list[str] | None = None, inline_replacements: dict[str, str] | None = None, inline_terms: list[str] | None = None) -> tuple[list[tuple[str, str]], list[str]]:
    """Load replacement rules (wrong -> right) and canonical terms from .txt/.json files + inline dicts."""
    repl_map: dict[str, str] = {}
    terms: list[str] = []

    for raw_p in paths or []:
        p = Path(raw_p).expanduser()
        if not p.exists():
            raise FileNotFoundError(f"Glossary file not found: {p}")
        content = p.read_text(encoding="utf-8-sig")
        if p.suffix.lower() == ".json":
            data = json.loads(content)
            for k, v in (data.get("replacements") or {}).items():
                if str(k).strip():
                    repl_map[str(k).strip()] = str(v).strip()
            for t in data.get("terms") or []:
                ts = str(t).strip()
                if ts:
                    terms.append(ts)
        else:
            for line in content.splitlines():
                ln = line.strip()
                if not ln or ln.startswith("#"):
                    continue
                sep_match = re.search(r"\s*(?:=>|->|→|=)\s*", ln)
                if sep_match:
                    wrong = ln[: sep_match.start()].strip()
                    right = ln[sep_match.end() :].strip()
                    if wrong and right and wrong != right:
                        repl_map[wrong] = right
                else:
                    terms.append(ln)

    for k, v in (inline_replacements or {}).items():
        if str(k).strip() and str(k).strip() != str(v).strip():
            repl_map[str(k).strip()] = str(v).strip()
    for t in inline_terms or []:
        ts = str(t).strip()
        if ts:
            terms.append(ts)

    # Sort longest wrong-phrase first so specific rules win over short substrings
    sorted_rules = sorted(repl_map.items(), key=lambda kv: len(kv[0]), reverse=True)
    unique_terms = sorted(set(terms), key=len, reverse=True)
    return sorted_rules, unique_terms


def _find_near_term_suspects(text: str, terms: list[str]) -> list[dict[str, Any]]:
    """Flag 1-character substitution near-misses against canonical terms of length >= 3 (e.g. '容县麻辣鸡' vs '荣县麻辣鸡')."""
    suspects: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for term in terms:
        tlen = len(term)
        if tlen < 3 or term in text:
            continue
        for i in range(0, len(text) - tlen + 1):
            window = text[i : i + tlen]
            if any(ch in "，。！？；：、 \t\n" for ch in window):
                continue
            diffs = sum(1 for a, b in zip(window, term) if a != b)
            if diffs == 1 and (window, term) not in seen:
                seen.add((window, term))
                suspects.append({"found": window, "canonical": term})
    return suspects


def apply_glossary_to_text(
    text: str,
    rules: list[tuple[str, str]],
    terms: list[str],
    *,
    auto_fix_near_terms: bool = False,
) -> tuple[str, list[dict[str, str]], list[dict[str, Any]]]:
    cur = text
    applied: list[dict[str, str]] = []
    for wrong, right in rules:
        if wrong in cur:
            cur = cur.replace(wrong, right)
            applied.append({"rule": f"{wrong} -> {right}"})

    suspects = _find_near_term_suspects(cur, terms)
    if auto_fix_near_terms and suspects:
        remaining: list[dict[str, Any]] = []
        for s in suspects:
            if s["found"] in cur:
                cur = cur.replace(s["found"], s["canonical"])
                applied.append({"rule": f"near-term: {s['found']} -> {s['canonical']}"})
            else:
                remaining.append(s)
        suspects = remaining

    return cur, applied, suspects


def _is_ascii_alnum(ch: str) -> bool:
    return ("0" <= ch <= "9") or ("a" <= ch <= "z") or ("A" <= ch <= "Z")


def _choose_split_index(text: str) -> int:
    """Pick the cleanest Chinese split index near the visual midpoint without breaking ASCII words/numbers."""
    n = len(text)
    if n <= 2:
        return n // 2
    total_w = visual_width(text)
    half_w = total_w / 2.0

    # Cumulative visual width at every character boundary
    cum = [0.0]
    for ch in text:
        cum.append(cum[-1] + visual_width(ch))

    best_idx = n // 2
    best_score = -1e9

    for i in range(1, n):
        # Never split inside an ASCII word/number (e.g. '2026', '3080Ti')
        if _is_ascii_alnum(text[i - 1]) and _is_ascii_alnum(text[i]):
            continue
        left_w = cum[i]
        right_w = total_w - left_w
        if left_w < 2.0 or right_w < 2.0:
            continue

        # Balance score: 0 at exact midpoint, penalizes lopsided splits
        imbalance = abs(left_w - half_w) / max(1.0, half_w)
        score = -imbalance * 10.0

        prev_ch = text[i - 1]
        if prev_ch in STRONG_BREAK_CHARS:
            score += 9.0
        elif prev_ch in MEDIUM_BREAK_CHARS:
            score += 7.5
        elif prev_ch.isspace():
            score += 4.5
        else:
            # Bonus for splitting directly before common Chinese conjunctions
            tail = text[i:]
            if any(tail.startswith(conj) for conj in CONJUNCTION_PATTERNS):
                score += 5.0

        if score > best_score:
            best_score = score
            best_idx = i

    return best_idx


def _split_text_recursive(text: str, max_chars: float, max_parts: int = 4) -> list[str]:
    clean = re.sub(r"\s+", " ", text.strip())
    if visual_width(clean) <= max_chars or max_parts <= 1 or len(clean) <= 3:
        return [clean]
    idx = _choose_split_index(clean)
    left = clean[:idx].strip()
    right = clean[idx:].strip()
    if not left or not right:
        return [clean]
    parts: list[str] = []
    for piece in (left, right):
        if visual_width(piece) > max_chars and max_parts > 2:
            parts.extend(_split_text_recursive(piece, max_chars, max_parts=max_parts - 1))
        else:
            parts.append(piece)
    return parts


def _strip_trailing_punct(text: str) -> str:
    s = text.strip()
    while len(s) > 1 and s[-1] in TRAILING_STRIP_CHARS:
        s = s[:-1].rstrip()
    return s


def process_subtitles(
    segments: list[dict[str, Any]],
    *,
    glossary_paths: list[str] | None = None,
    replacements: dict[str, str] | None = None,
    terms: list[str] | None = None,
    auto_fix_near_terms: bool = False,
    single_line_mode: str = "auto",
    max_chars: float = 18.0,
    min_seg_dur: float = 0.65,
    base_font_size: float = 5.4,
    min_font_size: float = 3.6,
    strip_trailing_punct: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Process subtitle segments with glossary proofreading + single-line anti-wrap rules.

    Each input segment must contain at least: {'text', 'start', 'duration'} (optional 'size' or other metadata).
    Returns (processed_segments, structured_report).
    """
    rules, canonical_terms = load_glossary(glossary_paths, replacements, terms)
    out_segs: list[dict[str, Any]] = []
    changes: list[dict[str, Any]] = []
    suspects_all: list[dict[str, Any]] = []
    split_count = 0
    shrunk_count = 0
    replaced_count = 0

    for idx, raw_seg in enumerate(segments):
        seg = dict(raw_seg)
        orig_text = str(seg.get("text") or "").strip()
        start_s = float(seg["start"])
        dur_s = float(seg["duration"])
        seg_base_size = float(seg.get("size") or base_font_size)

        # 1. Glossary typo fix
        fixed_text, applied, suspects = apply_glossary_to_text(
            orig_text, rules, canonical_terms, auto_fix_near_terms=auto_fix_near_terms
        )
        if applied:
            replaced_count += len(applied)
            changes.append(
                {
                    "index": idx,
                    "start_sec": round(start_s, 3),
                    "before": orig_text,
                    "after": fixed_text,
                    "rules": [a["rule"] for a in applied],
                }
            )
        for sp in suspects:
            suspects_all.append({"index": idx, "start_sec": round(start_s, 3), "text": fixed_text, **sp})

        # Collapse accidental embedded newlines before single-line check
        single_text = re.sub(r"\s*\n+\s*", " ", fixed_text).strip()
        if strip_trailing_punct:
            single_text = _strip_trailing_punct(single_text)

        vw = visual_width(single_text)
        mode = (single_line_mode or "off").lower()

        if mode == "off" or vw <= max_chars:
            seg["text"] = single_text
            out_segs.append(seg)
            continue

        # Decide split vs shrink
        can_split = dur_s >= (min_seg_dur * 2.0)
        do_split = (mode == "split") or (mode == "auto" and can_split)

        if do_split:
            max_parts = max(2, min(4, int(dur_s // max(0.3, min_seg_dur)))) if mode == "auto" else 4
            parts = _split_text_recursive(single_text, max_chars, max_parts=max_parts)
            if strip_trailing_punct:
                parts = [_strip_trailing_punct(p) for p in parts if p.strip()]
            parts = [p for p in parts if p.strip()]
            # In auto mode, fall back to shrink if split parts cannot respect min_seg_dur within original window
            if mode == "auto" and len(parts) > 1 and dur_s < (min_seg_dur * len(parts)):
                parts = [single_text]
            if len(parts) > 1:
                split_count += 1
                weights = [max(1.0, visual_width(p)) for p in parts]
                w_sum = sum(weights)
                start_ms = int(round(start_s * 1000))
                total_ms = max(len(parts), int(round(dur_s * 1000)))
                # Allocate integer milliseconds so child spans NEVER exceed [start_s, start_s + dur_s]
                ms_alloc = [max(1, int(round(total_ms * (wt / w_sum)))) for wt in weights]
                diff_ms = total_ms - sum(ms_alloc)
                while diff_ms > 0:
                    j = max(range(len(ms_alloc)), key=lambda k: weights[k])
                    ms_alloc[j] += 1
                    diff_ms -= 1
                while diff_ms < 0:
                    cands = [k for k in range(len(ms_alloc)) if ms_alloc[k] > 1]
                    if not cands:
                        break
                    j = max(cands, key=lambda k: ms_alloc[k])
                    ms_alloc[j] -= 1
                    diff_ms += 1

                cur_ms = start_ms
                for p_txt, p_ms in zip(parts, ms_alloc):
                    child = dict(seg)
                    child["text"] = p_txt
                    child["start"] = round(cur_ms / 1000.0, 3)
                    child["duration"] = round(p_ms / 1000.0, 3)
                    child.pop("end", None)
                    # If any split part is STILL slightly wider than max_chars, gently shrink font size too
                    p_vw = visual_width(p_txt)
                    if p_vw > max_chars:
                        scaled = max(min_font_size, round(seg_base_size * (max_chars / p_vw), 2))
                        child["size"] = scaled
                        shrunk_count += 1
                    out_segs.append(child)
                    cur_ms += p_ms
                continue

        # Shrink fallback (either mode=='shrink' or cue too short to split)
        scaled_size = max(min_font_size, round(seg_base_size * (max_chars / vw), 2))
        seg["text"] = single_text
        seg["size"] = scaled_size
        shrunk_count += 1
        out_segs.append(seg)

    report = {
        "ok": True,
        "input_count": len(segments),
        "output_count": len(out_segs),
        "glossary_rules_loaded": len(rules),
        "canonical_terms_loaded": len(canonical_terms),
        "replacements_applied": replaced_count,
        "segments_split": split_count,
        "segments_shrunk": shrunk_count,
        "single_line_mode": single_line_mode,
        "max_chars": max_chars,
        "changes": changes,
        "near_term_suspects": suspects_all,
    }
    return out_segs, report


def _run_srt_cmd(args: argparse.Namespace, mode_override: str | None = None) -> int:
    in_path = Path(args.input).expanduser().resolve()
    if not in_path.exists():
        return _emit({"ok": False, "error": f"Input SRT not found: {in_path}"}, code=1)

    segs = parse_srt_text(in_path.read_text(encoding="utf-8-sig"))
    if not segs:
        return _emit({"ok": False, "error": f"No valid subtitle cues parsed from {in_path}"}, code=1)

    sl_mode = mode_override if mode_override is not None else args.single_line_mode
    out_segs, report = process_subtitles(
        segs,
        glossary_paths=getattr(args, "glossary", None),
        auto_fix_near_terms=bool(getattr(args, "auto_fix_near_terms", False)),
        single_line_mode=sl_mode,
        max_chars=float(getattr(args, "max_chars", 18.0)),
        min_seg_dur=float(getattr(args, "min_seg_dur", 0.65)),
        base_font_size=float(getattr(args, "base_font_size", 5.4)),
        min_font_size=float(getattr(args, "min_font_size", 3.6)),
        strip_trailing_punct=bool(getattr(args, "strip_trailing_punct", False)),
    )

    out_path = Path(args.output).expanduser().resolve() if args.output else in_path.with_stem(in_path.stem + "_clean")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(format_srt(out_segs), encoding="utf-8")

    report["input"] = str(in_path)
    report["output"] = str(out_path)
    if getattr(args, "emit_json_segments", None):
        jp = Path(args.emit_json_segments).expanduser().resolve()
        jp.parent.mkdir(parents=True, exist_ok=True)
        jp.write_text(json.dumps(out_segs, ensure_ascii=False, indent=2), encoding="utf-8")
        report["json_segments_output"] = str(jp)
    return _emit(report)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Subtitle glossary proofreader & single-line anti-wrap engine for jianying-auto.")
    sub = p.add_subparsers(dest="cmd", required=True)

    def _add_common(sp: argparse.ArgumentParser, include_glossary: bool, include_sl: bool) -> None:
        sp.add_argument("input", help="Input .srt subtitle file.")
        sp.add_argument("-o", "--output", help="Output cleaned .srt file path (default: <stem>_clean.srt).")
        sp.add_argument("--emit-json-segments", help="Optional path to also write segment JSON (preserves shrunk font sizes).")
        if include_glossary:
            sp.add_argument("--glossary", action="append", default=[], help="Glossary .txt or .json file (repeatable).")
            sp.add_argument("--auto-fix-near-terms", action="store_true", help="Auto-fix 1-char near-misses against canonical terms (default: flag only).")
        if include_sl:
            sp.add_argument("--single-line-mode", choices=["auto", "split", "shrink", "off"], default="auto", help="Single-line enforcement mode (default: auto).")
            sp.add_argument("--max-chars", type=float, default=18.0, help="Max CJK visual width per line (landscape ~18, portrait ~13).")
            sp.add_argument("--min-seg-dur", type=float, default=0.65, help="Minimum duration per split segment in seconds (default: 0.65).")
            sp.add_argument("--base-font-size", type=float, default=5.4, help="Reference base font size for shrink calculation (default: 5.4).")
            sp.add_argument("--min-font-size", type=float, default=3.6, help="Floor font size when shrinking (default: 3.6).")
            sp.add_argument("--strip-trailing-punct", action="store_true", help="Strip trailing commas/periods on broadcast captions.")

    p_proc = sub.add_parser("process", help="Run glossary typo fixing + single-line split/shrink on an SRT file.")
    _add_common(p_proc, include_glossary=True, include_sl=True)
    p_proc.set_defaults(func=lambda a: _run_srt_cmd(a))

    p_fix = sub.add_parser("fix", help="Run glossary typo correction only on an SRT file.")
    _add_common(p_fix, include_glossary=True, include_sl=False)
    p_fix.set_defaults(func=lambda a: _run_srt_cmd(a, mode_override="off"))

    p_sl = sub.add_parser("single-line", help="Enforce single-line anti-wrap (split/shrink) on an SRT file.")
    _add_common(p_sl, include_glossary=False, include_sl=True)
    p_sl.set_defaults(func=lambda a: _run_srt_cmd(a))

    def _export_script(args: argparse.Namespace) -> int:
        if __package__:
            from .review_script import cmd_export_script
        else:
            from review_script import cmd_export_script
        return cmd_export_script(args)

    p_export = sub.add_parser("export-script", help="Export clean dialogue for script review.")
    p_export.add_argument("input", help="Timeline plan JSON, marked JSON cues or marked SRT.")
    p_export.add_argument("-o", "--output", help="New .txt or .md file; defaults to stdout.")
    p_export.add_argument("--track", action="append", default=[], help="Select an exact plan caption track; repeatable.")
    p_export.add_argument("--speaker-map", help="JSON mapping of source aliases/paths to displayed speaker names.")
    p_export.add_argument("--default-speaker", default="", help="Name to use for otherwise unlabeled dialogue.")
    p_export.set_defaults(func=_export_script)

    return p


def main() -> int:
    if IS_WIN and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    parser = build_parser()
    args = parser.parse_args()
    try:
        return args.func(args)
    except Exception as exc:
        return _emit({"ok": False, "error": str(exc)}, code=1)


if __name__ == "__main__":
    raise SystemExit(main())
