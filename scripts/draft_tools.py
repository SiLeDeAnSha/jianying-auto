#!/usr/bin/env python3
"""Native utility CLI for jianying-auto (macOS JianyingPro + pyJianYingDraft).

Subcommands:
  sync-info   Copy draft_content.json -> draft_info.json safely (refuses encrypted targets).
  validate    Static sanity check on a draft folder (JSON, tracks, duration, media paths, overlaps).
  inspect     List drafts in the JianyingPro drafts directory or inspect one draft summary.
  search-enum Search real enum names in the installed pyJianYingDraft package.
"""
from __future__ import annotations

import argparse
import enum
import json
import os
from pathlib import Path
import shutil
import sys
from typing import Any

IS_WIN = sys.platform == "win32"


def _default_draft_root() -> Path:
    env_root = os.environ.get("JIANYING_DRAFT_ROOT")
    if env_root:
        return Path(env_root).expanduser()
    if IS_WIN:
        local_app = os.environ.get("LOCALAPPDATA")
        base = Path(local_app) if local_app else (Path.home() / "AppData/Local")
        return base / "JianyingPro/User Data/Projects/com.lveditor.draft"
    return Path.home() / "Movies/JianyingPro/User Data/Projects/com.lveditor.draft"


DEFAULT_DRAFT_ROOT = _default_draft_root()


def _is_plaintext_json(path: Path) -> tuple[bool, Any | None, str]:
    if not path.exists():
        return False, None, "missing"
    raw = path.read_bytes()
    if not raw.strip():
        return False, None, "empty"
    try:
        data = json.loads(raw.decode("utf-8"))
        return True, data, "plaintext-json"
    except Exception:
        return False, None, "encrypted-or-binary"


def _resolve_draft_dir(target: str, root: Path) -> Path:
    p = Path(target).expanduser()
    if p.is_dir():
        return p.resolve()
    cand = root / target
    if cand.is_dir():
        return cand.resolve()
    raise FileNotFoundError(f"Draft directory not found: {target} (also checked {cand})")


def cmd_sync_info(args: argparse.Namespace) -> int:
    draft_dir = _resolve_draft_dir(args.draft, Path(args.root).expanduser())
    src = draft_dir / "draft_content.json"
    dst = draft_dir / "draft_info.json"

    ok_src, _, state_src = _is_plaintext_json(src)
    if not ok_src:
        print(f"ERROR: source draft_content.json is invalid ({state_src}): {src}", file=sys.stderr)
        return 1

    if dst.exists() and not args.force:
        ok_dst, _, state_dst = _is_plaintext_json(dst)
        if not ok_dst:
            print(
                f"REFUSED: {dst} appears to be {state_dst} (likely encrypted by JianyingPro). "
                "Create a new draft name instead, or pass --force if you intentionally want to overwrite.",
                file=sys.stderr,
            )
            return 2

    shutil.copy2(src, dst)
    print(f"OK: synced {src.name} -> {dst} ({dst.stat().st_size} bytes)")
    return 0


def _collect_media_paths(data: dict[str, Any]) -> list[tuple[str, str]]:
    materials = data.get("materials") or {}
    found: list[tuple[str, str]] = []
    for bucket in ("videos", "audios", "images"):
        for item in materials.get(bucket) or []:
            if not isinstance(item, dict):
                continue
            path = item.get("path")
            if isinstance(path, str) and path.strip():
                found.append((bucket, path))
    return found


def _check_track_overlaps(tracks: list[dict[str, Any]]) -> list[str]:
    issues: list[str] = []
    for idx, track in enumerate(tracks):
        t_type = track.get("type", "unknown")
        segs = track.get("segments") or []
        spans: list[tuple[int, int, str]] = []
        for s_idx, seg in enumerate(segs):
            tr = seg.get("target_timerange") or {}
            start = tr.get("start")
            dur = tr.get("duration")
            if isinstance(start, (int, float)) and isinstance(dur, (int, float)):
                spans.append((int(start), int(start + dur), seg.get("id", f"seg#{s_idx}")))
        spans.sort(key=lambda x: (x[0], x[1]))
        for prev, curr in zip(spans, spans[1:]):
            if curr[0] < prev[1]:
                overlap_us = prev[1] - curr[0]
                issues.append(
                    f"track[{idx}]({t_type}): {prev[2]} ends at {prev[1]}us, "
                    f"{curr[2]} starts at {curr[0]}us (overlap {overlap_us}us)"
                )
    return issues


def cmd_validate(args: argparse.Namespace) -> int:
    draft_dir = _resolve_draft_dir(args.draft, Path(args.root).expanduser())
    info_path = draft_dir / "draft_info.json"
    content_path = draft_dir / "draft_content.json"

    errors: list[str] = []
    warnings: list[str] = []

    ok_info, info_data, state_info = _is_plaintext_json(info_path)
    ok_content, content_data, state_content = _is_plaintext_json(content_path)

    if not info_path.exists():
        if IS_WIN and ok_content:
            warnings.append("draft_info.json is absent (normal on Windows JianyingPro 5.x/6.x which reads draft_content.json directly; run sync-info if your version uses draft_info.json).")
        else:
            errors.append("draft_info.json is missing (run sync-info for macOS JianyingPro).")
    elif not ok_info:
        warnings.append(f"draft_info.json is {state_info} (encrypted by JianyingPro); falling back to draft_content.json.")

    data = info_data if ok_info else content_data
    if not isinstance(data, dict):
        errors.append(f"No readable plaintext draft JSON found (info={state_info}, content={state_content}).")
        _print_validation(draft_dir, None, errors, warnings, args.json)
        return 1

    tracks = data.get("tracks") or []
    duration_us = int(data.get("duration") or 0)
    canvas = data.get("canvas_config") or {}
    fps = data.get("fps")

    if not tracks:
        errors.append("tracks list is empty.")
    if duration_us <= 0:
        errors.append(f"draft duration is {duration_us}us (expected > 0).")

    missing_media: list[str] = []
    relative_media: list[str] = []
    media_paths = _collect_media_paths(data)
    for bucket, raw_path in media_paths:
        p = Path(raw_path)
        if not p.is_absolute():
            relative_media.append(f"[{bucket}] {raw_path}")
        if not p.exists():
            missing_media.append(f"[{bucket}] {raw_path}")

    if relative_media:
        warnings.append(f"{len(relative_media)} non-absolute media path(s): " + "; ".join(relative_media[:5]))
    if missing_media:
        errors.append(f"{len(missing_media)} missing media file(s): " + "; ".join(missing_media[:5]))

    overlaps = _check_track_overlaps(tracks)
    for ov in overlaps:
        errors.append(f"overlap detected: {ov}")

    summary = {
        "draft_dir": str(draft_dir),
        "draft_info_state": state_info,
        "draft_content_state": state_content,
        "resolution": f"{canvas.get('width')}x{canvas.get('height')}",
        "fps": fps,
        "duration_sec": round(duration_us / 1_000_000, 3),
        "track_count": len(tracks),
        "tracks": [
            {"type": t.get("type"), "segments": len(t.get("segments") or [])}
            for t in tracks
        ],
        "transitions_count": len((data.get("materials") or {}).get("transitions") or []),
        "media_count": len(media_paths),
        "errors": errors,
        "warnings": warnings,
        "ok": len(errors) == 0,
    }
    _print_validation(draft_dir, summary, errors, warnings, args.json)
    return 0 if not errors else 1


def _print_validation(
    draft_dir: Path,
    summary: dict[str, Any] | None,
    errors: list[str],
    warnings: list[str],
    as_json: bool,
) -> None:
    if as_json:
        payload = summary or {"draft_dir": str(draft_dir), "errors": errors, "warnings": warnings, "ok": False}
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    print(f"Draft: {draft_dir}")
    if summary:
        print(
            f"  Format: {summary['resolution']} @ {summary['fps']}fps | "
            f"Duration: {summary['duration_sec']}s | Media: {summary['media_count']} | "
            f"Transitions: {summary['transitions_count']}"
        )
        print(f"  Files: draft_info.json={summary['draft_info_state']}, draft_content.json={summary['draft_content_state']}")
        print("  Tracks:", ", ".join(f"{t['type']}({t['segments']})" for t in summary["tracks"]))
    for w in warnings:
        print(f"  WARN: {w}")
    for e in errors:
        print(f"  ERR:  {e}")
    print("  Result:", "PASS" if not errors else "FAIL")


def cmd_inspect(args: argparse.Namespace) -> int:
    root = Path(args.root).expanduser()
    if args.draft:
        ns = argparse.Namespace(draft=args.draft, root=str(root), json=args.json)
        return cmd_validate(ns)

    if not root.is_dir():
        print(f"ERROR: draft root does not exist: {root}", file=sys.stderr)
        return 1

    entries: list[dict[str, Any]] = []
    for child in sorted(root.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
        if not child.is_dir() or child.name.startswith("."):
            continue
        _, _, info_state = _is_plaintext_json(child / "draft_info.json")
        _, _, content_state = _is_plaintext_json(child / "draft_content.json")
        entries.append(
            {
                "name": child.name,
                "path": str(child),
                "draft_info": info_state,
                "draft_content": content_state,
            }
        )

    if args.json:
        print(json.dumps(entries, ensure_ascii=False, indent=2))
    else:
        print(f"Draft root: {root} ({len(entries)} draft(s))")
        for item in entries:
            print(f"- {item['name']}  [info={item['draft_info']}, content={item['draft_content']}]")
    return 0


CATEGORY_MAP: dict[str, list[str]] = {
    "transition": ["TransitionType"],
    "filter": ["FilterType"],
    "effect": ["VideoSceneEffectType", "VideoCharacterEffectType", "AudioSceneEffectType", "ToneEffectType"],
    "intro": ["IntroType", "TextIntro"],
    "outro": ["OutroType", "TextOutro"],
    "group": ["GroupAnimationType", "TextLoopAnim"],
    "font": ["FontType"],
    "mask": ["MaskType", "MixModeType"],
    "audio": ["AudioSceneEffectType", "ToneEffectType", "SpeechToSongType"],
}


def cmd_search_enum(args: argparse.Namespace) -> int:
    try:
        import pyJianYingDraft as draft
    except ImportError as exc:
        print(
            "ERROR: pyJianYingDraft not importable in current Python. "
            "Run with your pyJianYingDraft virtualenv Python (e.g. .venv/bin/python).",
            file=sys.stderr,
        )
        return 1

    if args.category == "all":
        class_names = sorted(
            name
            for name in dir(draft)
            if isinstance(getattr(draft, name), type) and issubclass(getattr(draft, name), enum.Enum)
        )
    else:
        class_names = CATEGORY_MAP[args.category]

    kw = args.keyword.lower()
    matches: list[str] = []
    for cls_name in class_names:
        cls = getattr(draft, cls_name, None)
        if cls is None:
            continue
        for member in cls:
            if not kw or kw in member.name.lower():
                matches.append(f"{cls_name}.{member.name}")
                if len(matches) >= args.limit:
                    break
        if len(matches) >= args.limit:
            break

    for m in matches:
        print(m)
    if not matches:
        print(f"(no matches for {args.keyword!r} in category={args.category})", file=sys.stderr)
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Utilities for jianying-auto (macOS JianyingPro + pyJianYingDraft).")
    parser.add_argument("--root", default=str(DEFAULT_DRAFT_ROOT), help="JianyingPro draft root directory.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_sync = sub.add_parser("sync-info", help="Copy draft_content.json -> draft_info.json safely.")
    p_sync.add_argument("draft", help="Draft name or absolute path.")
    p_sync.add_argument("--force", action="store_true", help="Overwrite even if draft_info.json is encrypted.")
    p_sync.set_defaults(func=cmd_sync_info)

    p_val = sub.add_parser("validate", help="Validate a draft folder.")
    p_val.add_argument("draft", help="Draft name or absolute path.")
    p_val.add_argument("--json", action="store_true", help="Print JSON output.")
    p_val.set_defaults(func=cmd_validate)

    p_ins = sub.add_parser("inspect", help="List drafts or inspect one draft.")
    p_ins.add_argument("--draft", help="Optional draft name or path to inspect in detail.")
    p_ins.add_argument("--json", action="store_true", help="Print JSON output.")
    p_ins.set_defaults(func=cmd_inspect)

    p_enum = sub.add_parser("search-enum", help="Search real pyJianYingDraft enum members.")
    p_enum.add_argument("keyword", nargs="?", default="", help="Substring keyword (case-insensitive).")
    p_enum.add_argument("--category", choices=["all", *CATEGORY_MAP.keys()], default="all")
    p_enum.add_argument("--limit", type=int, default=30)
    p_enum.set_defaults(func=cmd_search_enum)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
