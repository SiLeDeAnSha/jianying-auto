#!/usr/bin/env python3
"""Footage semantic catalog, script-to-shot matching & footage-gap reporter for jianying-auto.

Zero external Python dependencies (pure stdlib + ffmpeg/ffprobe via sibling media_tools.py).
Works identically on macOS and Windows.

Subcommands:
  init      Scan a footage directory -> catalog.json + contact sheet(s) for quick visual review/annotation.
  annotate  Merge visual descriptions, subjects, shot types, quality scores, or exclusions into catalog.json.
  match     Match narration/SRT/JSON script lines against catalog.json -> matched shots + Footage Gap Report.
"""
from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

IS_WIN = sys.platform == "win32"
SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

if __package__:
    from .jy_core import fs_atomic
else:
    from jy_core import fs_atomic

SHOT_TYPE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "航拍": ("航拍", "无人机", "俯拍", "全景", "大景", "飞入", "拉远", "drone", "dji_fly"),
    "特写": ("特写", "近景", "微距", "细节", "局部", "宣传单", "closeup"),
    "采访": ("采访", "访谈", "口播", "讲话", "发言", "市民谈", "interview"),
    "中景": ("中景", "互动", "讲解", "发放", "签字", "入户", "medium"),
    "空镜": ("空镜", "横幅", "巡逻", "街景", "环境", "broll"),
}

STOPWORDS_ZH = {
    "我们", "你们", "他们", "这个", "那个", "一个", "今天", "现在", "非常", "可以",
    "就是", "还是", "已经", "通过", "进行", "开展", "活动", "现场", "视频", "画面",
    "镜头", "素材", "大家", "一起", "还有", "以及", "因为", "所以", "但是", "如果",
    "里面", "时候", "这里", "那里", "这样", "那样", "主要", "全面", "进一步",
}


def _emit(payload: dict[str, Any], code: int = 0) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


def _infer_shot_type(text: str) -> str:
    low = text.lower()
    for stype, kws in SHOT_TYPE_KEYWORDS.items():
        if any(k in low for k in kws):
            return stype
    return "未分类"


def _extract_tokens(text: str, canonical_terms: list[str] | None = None) -> list[str]:
    """Extract meaningful Chinese phrases/bigrams and ASCII words without external NLP deps."""
    if not text:
        return []
    tokens: list[str] = []
    seen: set[str] = set()

    def _add(tok: str) -> None:
        t = tok.strip().lower()
        if len(t) >= 2 and t not in STOPWORDS_ZH and t not in seen:
            seen.add(t)
            tokens.append(t)

    # 1. Exact canonical terms first (atomic entities like 荣县麻辣鸡, 酸汤鱼, 望景楼社区)
    for term in canonical_terms or []:
        if term and term in text:
            _add(term)

    # 2. Split by punctuation/separators into segments
    chunks = re.split(r"[\s_\-/\\,，。！？；：、（）()【】\[\]《》\"'“”‘’]+", text)
    for ch in chunks:
        ch = ch.strip()
        if not ch:
            continue
        # Pure ASCII / alphanumeric tokens (skip noisy timestamps like 20261202100645)
        if re.fullmatch(r"[A-Za-z0-9]+", ch):
            if 2 <= len(ch) <= 10 and not re.fullmatch(r"\d{8,}", ch):
                _add(ch)
            continue
        # Extract CJK runs
        for run in re.findall(r"[\u4e00-\u9fff]+", ch):
            if 2 <= len(run) <= 8:
                _add(run)
            # Generate 2-char and 3-char sliding n-grams for flexible Chinese matching
            if len(run) >= 2:
                for i in range(len(run) - 1):
                    _add(run[i : i + 2])
            if len(run) >= 3:
                for i in range(len(run) - 2):
                    _add(run[i : i + 3])
    return tokens


def cmd_init(args: argparse.Namespace) -> int:
    import media_tools

    ffprobe_bin = media_tools._find_binary("ffprobe")
    exts = media_tools.VIDEO_EXTS | (media_tools.IMAGE_EXTS if args.include_images else set())
    files = media_tools._collect_inputs(args.inputs, exts, recursive=not args.no_recursive)
    if not files:
        return _emit({"ok": False, "error": "No media files found in given inputs."}, code=1)

    out_path = Path(args.output).expanduser().resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)

    # Optional merge with existing catalog so human/AI visual annotations survive incremental footage additions
    existing_by_path: dict[str, dict[str, Any]] = {}
    used_ids: set[str] = set()
    max_id = 0
    if args.merge_existing and out_path.exists():
        try:
            old_cat = json.loads(out_path.read_text(encoding="utf-8-sig"))
            for item in old_cat.get("clips") or []:
                if not isinstance(item, dict):
                    continue
                if item.get("id"):
                    id_key = str(item["id"]).casefold()
                    used_ids.add(id_key)
                    if match := re.fullmatch(r"clip_([0-9]+)", id_key):
                        try:
                            max_id = max(max_id, int(match.group(1)))
                        except ValueError:
                            # Unreasonably long numeric-looking IDs remain reserved.
                            pass
                if item.get("path"):
                    existing_by_path[str((out_path.parent / Path(item["path"]).expanduser()).resolve())] = item
        except Exception:
            pass

    clips: list[dict[str, Any]] = []
    retained_ids: set[str] = set()
    for idx, fp in enumerate(files):
        meta = media_tools.probe_file(fp, ffprobe_bin)
        if not meta.get("ok"):
            continue
        w = int(meta.get("width") or 0)
        h = int(meta.get("height") or 0)
        orient = "landscape" if w >= h else "portrait"
        parent_hint = fp.parent.name
        raw_hint = f"{parent_hint} {fp.stem}"
        auto_tokens = _extract_tokens(raw_hint)
        auto_shot = _infer_shot_type(raw_hint)

        prev = existing_by_path.get(str(fp)) or {}
        prior_id = prev.get("id")
        prior_key = str(prior_id).casefold() if prior_id else ""
        if prior_key and prior_key not in retained_ids:
            clip_id = prior_id
        elif args.merge_existing:
            # Allocate above the old catalog's maximum, regardless of scan
            # order; if old IDs already collide, only the first retains its ID.
            max_id += 1
            clip_id = f"clip_{max_id:03d}"
            while clip_id.casefold() in used_ids:
                max_id += 1
                clip_id = f"clip_{max_id:03d}"
        else:
            clip_id = f"clip_{idx + 1:03d}"
        id_key = str(clip_id).casefold()
        retained_ids.add(id_key)
        used_ids.add(id_key)
        clip_entry: dict[str, Any] = {
            "id": clip_id,
            "file": fp.name,
            "path": str(fp),
            "folder": parent_hint,
            "duration_sec": meta.get("duration_sec", 0.0),
            "width": w,
            "height": h,
            "fps": meta.get("fps", 0.0),
            "orientation": orient,
            "has_audio": bool(meta.get("has_audio")),
            "shot_type": prev.get("shot_type") or auto_shot,
            "description": prev.get("description") or "",
            "subjects": prev.get("subjects") or [],
            "tags": prev.get("tags") or auto_tokens[:16],
            "quality": prev.get("quality", 3),
            "exclude": bool(prev.get("exclude", False)),
            "exclude_reason": prev.get("exclude_reason") or "",
        }
        if "group" in prev:
            clip_entry["group"] = prev["group"]
        clips.append(clip_entry)

    # Optional visual contact sheet generation in batches (e.g. 16 clips per PNG) for fast multimodal annotation
    sheets: list[str] = []
    if args.contact_sheet_dir:
        cs_dir = Path(args.contact_sheet_dir).expanduser().resolve()
        cs_dir.mkdir(parents=True, exist_ok=True)
        video_clips = [c for c in clips if Path(c["path"]).suffix.lower() in media_tools.VIDEO_EXTS]
        batch_size = max(1, args.sheet_size)
        for b_idx in range(0, len(video_clips), batch_size):
            batch = video_clips[b_idx : b_idx + batch_size]
            sheet_file = cs_dir / f"catalog_sheet_{(b_idx // batch_size) + 1:02d}.png"
            cmd = [
                sys.executable,
                str(SCRIPTS_DIR / "media_tools.py"),
                "contact-sheet",
                *[c["path"] for c in batch],
                "-o",
                str(sheet_file),
                "--mode",
                "folder",
                "--cols",
                str(min(4, len(batch))),
                "--per-clip",
                str(max(1, args.frames_per_clip)),
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True)
            if proc.returncode == 0 and sheet_file.exists():
                sheets.append(str(sheet_file))

    catalog = {
        "version": "1.6",
        "sources": [str(Path(i).expanduser().resolve()) for i in args.inputs],
        "clip_count": len(clips),
        "contact_sheets": sheets,
        "clips": clips,
    }
    out_path.write_text(json.dumps(catalog, ensure_ascii=False, indent=2), encoding="utf-8")

    return _emit(
        {
            "ok": True,
            "catalog": str(out_path),
            "clip_count": len(clips),
            "merged_existing": len(existing_by_path),
            "contact_sheets": sheets,
            "shot_type_breakdown": {
                k: sum(1 for c in clips if c["shot_type"] == k)
                for k in sorted({c["shot_type"] for c in clips})
            },
        }
    )


def cmd_annotate(args: argparse.Namespace) -> int:
    cat_path = Path(args.catalog).expanduser().resolve()
    if not cat_path.exists():
        return _emit({"ok": False, "error": f"Catalog not found: {cat_path}"}, code=1)
    original = cat_path.read_bytes()
    catalog = json.loads(original.decode("utf-8-sig"))
    clips: list[dict[str, Any]] = catalog.get("clips") or []

    def file_key(value: Any) -> str:
        return str(value or "").replace(chr(92), "/").strip().casefold()

    def path_key(value: Any) -> str:
        if not value:
            return ""
        path = Path(str(value)).expanduser()
        return os.path.normcase(str((cat_path.parent / path).resolve()))

    def find_candidates(key: str, *, exact: bool = False, path_only: bool = False) -> list[dict[str, Any]]:
        file = file_key(key)
        if path_only:
            expected = path_key(key)
            return [c for c in clips if path_key(c.get("path") or c.get("abs_path")) == expected]
        # Stable ID outranks an exact path/name, then a unique basename, then a substring.
        keys = [
            [c for c in clips if str(c.get("id") or "").casefold() == key.casefold()],
            [c for c in clips if file_key(c.get("file")) == file or file_key(c.get("path") or c.get("abs_path")) == file],
        ]
        if not exact:
            keys.extend([
                [c for c in clips if file_key(c.get("file")).rsplit("/", 1)[-1] == file],
                [c for c in clips if file in file_key(c.get("file"))],
            ])
        return next((group for group in keys if group), [])

    def find_range(selector: str) -> dict[int, list[dict[str, Any]]]:
        numbered = r"([^/\\\d:\-]*)([0-9]+)"
        span = re.fullmatch(rf"\s*{numbered}\s*[-:]\s*{numbered}\s*", selector)
        if span is None:
            raise ValueError(f"Invalid clip range {selector!r}; use C0417-C0420 or clip_001-clip_005.")
        prefix, start, end_prefix, end = span.groups()
        prefix = prefix.strip().casefold()
        if end_prefix.strip().casefold() not in ("", prefix) or int(start) > int(end):
            raise ValueError(f"Clip range {selector!r} must have the same prefix and ascending numbers.")
        low, high = int(start), int(end)
        rows: dict[int, list[dict[str, Any]]] = {}
        for clip in clips:
            stem = file_key(clip.get("file") or clip.get("path") or clip.get("abs_path")).rsplit("/", 1)[-1]
            stem = Path(stem).stem
            key = str(clip.get("id") or "").casefold() if prefix == "clip_" else stem
            match = re.fullmatch(numbered, key)
            if match and match[1] == prefix and low <= (number := int(match[2])) <= high:
                rows.setdefault(number, []).append(clip)
        return rows

    updated: list[str] = []
    not_found: list[str] = []
    ambiguous = {}
    invalid = []
    resolved = []

    updates_list: list[dict[str, Any]] = []
    cli_group = getattr(args, "group", None)
    paths = getattr(args, "path", None) or []
    ranges = getattr(args, "clip_range", None) or []
    if args.updates and (paths or ranges or cli_group is not None):
        return _emit({"ok": False, "error": "Use --updates alone or provide selectors with --group/annotation flags."}, code=1)
    if args.updates:
        up_path = Path(args.updates).expanduser().resolve()
        raw = json.loads(up_path.read_text(encoding="utf-8-sig"))
        updates_list = raw if isinstance(raw, list) else (raw.get("updates") or raw.get("clips") or [])
    elif args.id or paths or ranges:
        u: dict[str, Any] = {}
        if cli_group is not None:
            u["group"] = cli_group
        if args.desc is not None:
            u["description"] = args.desc
        if args.shot_type is not None:
            u["shot_type"] = args.shot_type
        if args.subjects is not None:
            u["subjects"] = [s.strip() for s in args.subjects.split(",") if s.strip()]
        if args.tags is not None:
            u["tags"] = [s.strip() for s in args.tags.split(",") if s.strip()]
        if args.quality is not None:
            u["quality"] = int(args.quality)
        if args.exclude:
            u["exclude"] = True
            u["exclude_reason"] = args.exclude_reason or "excluded"
        updates_list = ([{**u, "id": args.id}] if args.id else [])
        updates_list += [{**u, "path": path} for path in paths]
        updates_list += [{**u, "range": span} for span in ranges]
    else:
        return _emit({"ok": False, "error": "Provide --updates, --id, --path, or --range."}, code=1)

    if not isinstance(updates_list, list):
        return _emit({"ok": False, "error": "Updates must be a list of objects; catalog unchanged."}, code=1)
    def describe_matches(matches: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [{"id": clip.get("id"), "file": clip.get("file"),
                 "path": clip.get("path") or clip.get("abs_path")} for clip in matches]

    for index, u in enumerate(updates_list):
        key = str(u.get("range") or u.get("path") or u.get("id") or u.get("file") or "").strip() if isinstance(u, dict) else ""
        if not key or ("group" in u and (not isinstance(u["group"], str) or not u["group"].strip())):
            invalid.append(index)
            continue
        if u.get("range"):
            try:
                buckets = find_range(key)
            except ValueError as exc:
                return _emit({"ok": False, "error": str(exc), "updated_count": 0}, code=1)
            if not buckets:
                not_found.append(key)
            for number, matches in sorted(buckets.items()):
                if len(matches) > 1:
                    ambiguous[f"{key} ({number})"] = describe_matches(matches)
                else:
                    resolved.append((u, matches[0]))
            continue
        matches = find_candidates(key, exact="group" in u, path_only=bool(u.get("path")))
        if len(matches) > 1:
            ambiguous[key] = describe_matches(matches)
        elif not matches:
            not_found.append(key)
        else:
            resolved.append((u, matches[0]))
    if not_found or ambiguous or invalid:
        return _emit({"ok": False, "error": "One or more selectors are ambiguous, empty, or missing; catalog unchanged.",
                      "catalog": str(cat_path), "updated_count": 0, "updated": [],
                      "not_found": not_found, "ambiguous": ambiguous, "invalid_update_indices": invalid}, code=1)

    for u, target in resolved:
        for field in ("description", "shot_type", "quality", "exclude", "exclude_reason"):
            if field in u and u[field] is not None:
                target[field] = u[field]
        if "group" in u:
            target["group"] = u["group"].strip()
        if "subjects" in u and isinstance(u["subjects"], list):
            target["subjects"] = sorted(set(target.get("subjects") or []) | {str(x).strip() for x in u["subjects"] if str(x).strip()})
        if "tags" in u and isinstance(u["tags"], list):
            target["tags"] = sorted(set(target.get("tags") or []) | {str(x).strip() for x in u["tags"] if str(x).strip()})
        updated.append(target["id"])

    if updated:
        def write_catalog(handle):
            json.dump(catalog, handle, ensure_ascii=False, indent=2)

        with fs_atomic.staged_text(cat_path, write_catalog) as temp:
            temp.chmod(cat_path.stat().st_mode & 0o777)
            if cat_path.read_bytes() != original:
                return _emit({"ok": False, "error": "Catalog changed since read; retry the update."}, code=1)
            fs_atomic.publish_staged_file(temp, cat_path)
    return _emit({"ok": True, "catalog": str(cat_path), "updated_count": len(updated), "updated": updated, "not_found": []})


def _load_script_lines(script_path: Path, default_dur: float) -> list[dict[str, Any]]:
    raw = script_path.read_text(encoding="utf-8-sig").strip()
    if script_path.suffix.lower() == ".json":
        data = json.loads(raw)
        items = data if isinstance(data, list) else (data.get("lines") or data.get("segments") or [])
        out: list[dict[str, Any]] = []
        cursor = 0.0
        for idx, it in enumerate(items):
            if isinstance(it, str):
                it = {"text": it}
            dur = float(it.get("duration") or it.get("duration_sec") or default_dur)
            start = float(it["start"]) if it.get("start") is not None else cursor
            cursor = start + dur
            out.append(
                {
                    "index": idx,
                    "text": str(it.get("text") or "").strip(),
                    "start_sec": round(start, 3),
                    "duration_sec": round(dur, 3),
                    "required_entities": [str(e).strip() for e in (it.get("required_entities") or it.get("entities") or []) if str(e).strip()],
                    "preferred_shot_type": it.get("shot_type"),
                }
            )
        return [x for x in out if x["text"]]

    if script_path.suffix.lower() == ".srt":
        import subtitle_tools

        cues = subtitle_tools.parse_srt_text(raw)
        return [
            {
                "index": idx,
                "text": c["text"],
                "start_sec": c["start"],
                "duration_sec": c["duration"],
                "required_entities": [],
                "preferred_shot_type": None,
            }
            for idx, c in enumerate(cues)
        ]

    # Plain text: split by line or Chinese sentence punctuation
    lines: list[str] = []
    for raw_ln in raw.splitlines():
        ln = raw_ln.strip()
        if not ln or ln.startswith("#"):
            continue
        parts = [p.strip() for p in re.split(r"(?<=[。！？!?])", ln) if p.strip()]
        lines.extend(parts)

    out_txt: list[dict[str, Any]] = []
    cursor = 0.0
    for idx, txt in enumerate(lines):
        # Estimate spoken duration (~4.2 Chinese chars/sec, clamped 1.5s–6.0s)
        est_dur = round(max(1.5, min(6.0, len(txt) / 4.2)), 2) if default_dur <= 0 else default_dur
        out_txt.append(
            {
                "index": idx,
                "text": txt,
                "start_sec": round(cursor, 3),
                "duration_sec": est_dur,
                "required_entities": [],
                "preferred_shot_type": None,
            }
        )
        cursor += est_dur
    return out_txt


def _render_gap_markdown(gaps: list[dict[str, Any]], script_name: str, catalog_name: str) -> str:
    lines = [
        f"# 素材缺口与补采需求单",
        "",
        f"- **脚本文案**：`{script_name}`",
        f"- **素材索引库**：`{catalog_name}`",
        f"- **检出缺口镜头数**：`{len(gaps)}` 处",
        "",
    ]
    if not gaps:
        lines.append("全部文案句均已匹配到合适素材，暂无素材缺口。")
        return "\n".join(lines) + "\n"

    lines += [
        "| # | 时间段 | 对应文案原句 | 缺失关键画面 / 主体 | 建议补采景别与时长 | 临时占位建议 |",
        "|---|---|---|---|---|---|",
    ]
    for g in gaps:
        tr = f"{g['start_sec']:.1f}s–{g['end_sec']:.1f}s ({g['duration_sec']:.1f}s)"
        miss = "、".join(g["missing_entities"]) if g["missing_entities"] else "与文案语义贴合的实拍画面"
        rec = f"{g['suggested_shot_type']}，≥{max(3.0, round(g['duration_sec'] + 1.5, 1))}s"
        fb = g.get("fallback_clip") or "待补拍（暂空）"
        txt = g["text"].replace("|", "｜")
        lines.append(f"| {g['line_index'] + 1} | {tr} | {txt} | **{miss}** | {rec} | {fb} |")
    lines.append("")
    return "\n".join(lines)


def cmd_match(args: argparse.Namespace) -> int:
    cat_path = Path(args.catalog).expanduser().resolve()
    script_path = Path(args.script).expanduser().resolve()
    if not cat_path.exists():
        return _emit({"ok": False, "error": f"Catalog not found: {cat_path}"}, code=1)
    if not script_path.exists():
        return _emit({"ok": False, "error": f"Script file not found: {script_path}"}, code=1)

    catalog = json.loads(cat_path.read_text(encoding="utf-8-sig"))
    all_clips = [c for c in (catalog.get("clips") or []) if not c.get("exclude")]
    if not all_clips:
        return _emit({"ok": False, "error": "Catalog has no usable (non-excluded) clips."}, code=1)

    # Load optional canonical terms from glossary so domain entities (荣县麻辣鸡/酸汤鱼) stay intact
    canonical_terms: list[str] = []
    if args.glossary:
        import subtitle_tools

        rules, terms = subtitle_tools.load_glossary(args.glossary)
        canonical_terms = sorted(set(terms) | {r[1] for r in rules if len(r[1]) >= 2}, key=len, reverse=True)

    # Build searchable corpus per clip
    clip_profiles: list[dict[str, Any]] = []
    for c in all_clips:
        raw_blob = " ".join(
            [
                str(c.get("folder") or ""),
                str(c.get("file") or ""),
                str(c.get("shot_type") or ""),
                str(c.get("description") or ""),
                " ".join(str(x) for x in (c.get("subjects") or [])),
                " ".join(str(x) for x in (c.get("tags") or [])),
            ]
        )
        toks = set(_extract_tokens(raw_blob, canonical_terms))
        clip_profiles.append({"clip": c, "blob": raw_blob.lower(), "tokens": toks})

    lines = _load_script_lines(script_path, default_dur=args.default_dur)
    if not lines:
        return _emit({"ok": False, "error": f"No script lines parsed from {script_path}"}, code=1)

    used_count: dict[str, int] = {}
    matches: list[dict[str, Any]] = []
    gaps: list[dict[str, Any]] = []

    for ln in lines:
        text = ln["text"]
        dur_s = ln["duration_sec"]
        line_tokens = _extract_tokens(text, canonical_terms)

        # Entities to verify: explicit required_entities + any canonical glossary terms present in this line
        line_entities = list(ln["required_entities"])
        for term in canonical_terms:
            if term in text and term not in line_entities:
                if not any(term in longer for longer in line_entities):
                    line_entities.append(term)

        scored: list[tuple[float, dict[str, Any], list[str], list[str]]] = []
        for prof in clip_profiles:
            c = prof["clip"]
            blob = prof["blob"]
            ctoks = prof["tokens"]

            # 1. Entity match score
            hit_entities = [e for e in line_entities if e.lower() in blob]
            miss_entities = [e for e in line_entities if e.lower() not in blob]

            # 2. General token overlap score
            hit_tokens = [t for t in line_tokens if t in ctoks or t in blob]
            tok_ratio = len(hit_tokens) / max(1, len(line_tokens)) if line_tokens else 0.0
            ent_ratio = len(hit_entities) / max(1, len(line_entities)) if line_entities else 0.0

            if line_entities:
                base_score = 0.65 * ent_ratio + 0.35 * min(1.0, tok_ratio * 2.0)
            else:
                base_score = min(1.0, tok_ratio * 2.2)

            # Bonus for preferred shot type and quality
            if ln.get("preferred_shot_type") and c.get("shot_type") == ln["preferred_shot_type"]:
                base_score += 0.12
            if c.get("quality", 3) >= 4:
                base_score += 0.05

            # Duration check penalty if clip is shorter than narration segment
            c_dur = float(c.get("duration_sec") or 0.0)
            if c_dur > 0 and c_dur < dur_s:
                base_score *= 0.45

            # Diversity penalty for reusing the exact same clip repeatedly
            reuses = used_count.get(c["id"], 0)
            if reuses > 0:
                base_score *= max(0.35, 1.0 - 0.30 * reuses)

            scored.append((round(base_score, 3), c, hit_entities, miss_entities))

        scored.sort(key=lambda x: (-x[0], -(x[1].get("quality", 3)), x[1]["file"]))
        top_cands = scored[: max(1, args.top_k)]
        best_score, best_clip, best_hits, best_misses = top_cands[0]

        # Determine if this line has a genuine footage gap
        # If explicit/glossary entities were mentioned in the line and NONE of the clips matched them -> GAP!
        unmatched_entities = [
            e for e in line_entities if not any(e.lower() in p["blob"] for p in clip_profiles)
        ]
        is_gap = (best_score < args.min_score) or bool(unmatched_entities)

        if not is_gap:
            used_count[best_clip["id"]] = used_count.get(best_clip["id"], 0) + 1

        entry: dict[str, Any] = {
            "line_index": ln["index"],
            "start_sec": ln["start_sec"],
            "end_sec": round(ln["start_sec"] + dur_s, 3),
            "duration_sec": dur_s,
            "text": text,
            "detected_entities": line_entities,
            "status": "MISSING_FOOTAGE" if is_gap else "MATCHED",
            "best_score": best_score,
            "selected": None if is_gap else {
                "id": best_clip["id"],
                "file": best_clip["file"],
                "path": best_clip["path"],
                "shot_type": best_clip["shot_type"],
                "duration_sec": best_clip["duration_sec"],
                "matched_entities": best_hits,
            },
            "alternatives": [
                {"id": c["id"], "file": c["file"], "score": sc, "shot_type": c["shot_type"]}
                for sc, c, _, _ in top_cands
            ],
        }
        matches.append(entry)

        if is_gap:
            missing_list = unmatched_entities or best_misses or line_tokens[:3]
            sug_shot = "特写/中景" if any(k in text for k in ("鸡", "鱼", "美食", "宣传单", "产品", "细节")) else "中景/空镜"
            gaps.append(
                {
                    "line_index": ln["index"],
                    "start_sec": ln["start_sec"],
                    "end_sec": round(ln["start_sec"] + dur_s, 3),
                    "duration_sec": dur_s,
                    "text": text,
                    "missing_entities": missing_list,
                    "suggested_shot_type": sug_shot,
                    "fallback_clip": best_clip["file"] if best_score >= 0.12 else None,
                }
            )

    report = {
        "ok": True,
        "catalog": str(cat_path),
        "script": str(script_path),
        "line_count": len(lines),
        "matched_count": len(lines) - len(gaps),
        "gap_count": len(gaps),
        "min_score": args.min_score,
        "matches": matches,
        "gaps": gaps,
    }

    if args.output:
        op = Path(args.output).expanduser().resolve()
        op.parent.mkdir(parents=True, exist_ok=True)
        op.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        report["report_file"] = str(op)

    if args.gap_report:
        gp = Path(args.gap_report).expanduser().resolve()
        gp.parent.mkdir(parents=True, exist_ok=True)
        gp.write_text(_render_gap_markdown(gaps, script_path.name, cat_path.name), encoding="utf-8")
        report["gap_report_md"] = str(gp)

    if args.emit_plan_skeleton:
        sp = Path(args.emit_plan_skeleton).expanduser().resolve()
        sp.parent.mkdir(parents=True, exist_ok=True)
        v_segs: list[dict[str, Any]] = []
        t_segs: list[dict[str, Any]] = []
        for m in matches:
            t_segs.append({"text": m["text"], "start": m["start_sec"], "duration": m["duration_sec"], "style": "subtitle", "pos": [0.0, -0.78]})
            if m["selected"]:
                v_segs.append({"src": m["selected"]["path"], "start": m["start_sec"], "duration": m["duration_sec"], "src_start": 0.5, "volume": 0.0})
            else:
                v_segs.append({"src": "TODO_FILL_GAP", "start": m["start_sec"], "duration": m["duration_sec"], "gap_note": m["text"]})
        skeleton = {
            "draft_name": f"{script_path.stem}_自动配画初稿",
            "width": 1920,
            "height": 1080,
            "fps": 30,
            "text_styles": {
                "subtitle": {"font": "台北黑体_Bold", "size": 5.4, "bold": True, "color": "#FFFFFF", "border": {"color": "#000000", "width": 20}}
            },
            "tracks": [
                {"type": "video", "name": "MainVideo", "segments": v_segs},
                {"type": "text", "name": "Subtitles", "segments": t_segs},
            ],
        }
        sp.write_text(json.dumps(skeleton, ensure_ascii=False, indent=2), encoding="utf-8")
        report["plan_skeleton"] = str(sp)

    return _emit(report)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Footage semantic catalog, script-to-shot matching & footage-gap reporter.")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_in = sub.add_parser("init", help="Scan footage directory into catalog.json + optional contact sheets.")
    p_in.add_argument("inputs", nargs="+", help="One or more footage directories or files.")
    p_in.add_argument("-o", "--output", required=True, help="Output catalog.json path.")
    p_in.add_argument("--contact-sheet-dir", help="Optional directory to render batch contact-sheet PNGs.")
    p_in.add_argument("--sheet-size", type=int, default=16, help="Clips per contact sheet PNG (default: 16).")
    p_in.add_argument("--frames-per-clip", type=int, default=1, help="Representative frames per clip (default: 1).")
    p_in.add_argument("--include-images", action="store_true", help="Also index still images.")
    p_in.add_argument("--merge-existing", action="store_true", help="Preserve existing annotations if catalog.json already exists.")
    p_in.add_argument("--no-recursive", action="store_true")
    p_in.set_defaults(func=cmd_init)

    p_an = sub.add_parser("annotate", help="Merge visual descriptions, subjects, shot types, or exclusions into catalog.json.")
    p_an.add_argument("--catalog", required=True, help="Path to catalog.json.")
    p_an.add_argument("--updates", help="Path to batch updates JSON array/object.")
    p_an.add_argument("--id", help="Exact ID or path/name; legacy non-group edits also accept unique filename substrings.")
    p_an.add_argument("--path", action="append", help="Exact clip path (repeatable; relative paths use the catalog directory).")
    p_an.add_argument("--range", dest="clip_range", action="append", metavar="FIRST-LAST",
                      help="Inclusive filename-number or catalog-ID range, e.g. C0417-C0420 or clip_001-clip_005 (repeatable).")
    p_an.add_argument("--group", help="Course/person group label to assign to the selected clips.")
    p_an.add_argument("--desc", help="Visual description.")
    p_an.add_argument("--shot-type", help="Shot type label (e.g. 航拍/全景/中景/特写/采访/空镜).")
    p_an.add_argument("--subjects", help="Comma-separated visible subjects (e.g. 荣县麻辣鸡,红马甲,市民).")
    p_an.add_argument("--tags", help="Comma-separated extra tags.")
    p_an.add_argument("--quality", type=int, help="Quality rating 1-5.")
    p_an.add_argument("--exclude", action="store_true", help="Mark clip as excluded (unusable).")
    p_an.add_argument("--exclude-reason", help="Reason for excluding clip.")
    p_an.set_defaults(func=cmd_annotate)

    p_mt = sub.add_parser("match", help="Match narration script (.txt/.srt/.json) to catalog & emit Footage Gap Report.")
    p_mt.add_argument("--catalog", required=True, help="Path to catalog.json.")
    p_mt.add_argument("--script", required=True, help="Path to narration script (.txt, .srt, or .json).")
    p_mt.add_argument("--glossary", action="append", default=[], help="Optional glossary .txt/.json so domain terms stay atomic.")
    p_mt.add_argument("--min-score", type=float, default=0.22, help="Minimum match confidence before flagging MISSING_FOOTAGE (default: 0.22).")
    p_mt.add_argument("--top-k", type=int, default=3, help="Alternative candidates returned per line (default: 3).")
    p_mt.add_argument("--default-dur", type=float, default=0.0, help="Fixed duration per plain-text line (0 = auto estimate ~4.2 chars/s).")
    p_mt.add_argument("-o", "--output", help="Optional path to save full JSON match report.")
    p_mt.add_argument("--gap-report", help="Optional path to save human-readable Markdown Footage Gap Report.")
    p_mt.add_argument("--emit-plan-skeleton", help="Optional path to save a starter plan.json skeleton.")
    p_mt.set_defaults(func=cmd_match)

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
