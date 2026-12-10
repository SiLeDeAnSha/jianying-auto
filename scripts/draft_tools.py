#!/usr/bin/env python3
"""Cross-platform utility CLI for jianying-auto (macOS & Windows JianyingPro + pyJianYingDraft).

Subcommands:
  sync-info    Copy draft_content.json -> draft_info.json safely (refuses encrypted targets).
  validate     Static sanity check on a draft folder (JSON, tracks, duration, media paths, overlaps).
  inspect      List drafts or inspect a draft (read-only metadata on encrypted drafts).
  resolve-music Resolve a selected track from exact draft/cache metadata.
  search-enum  Search real enum names in the installed pyJianYingDraft package.
  remap-paths  Batch-remap absolute media paths across macOS/Windows/NAS for dual-machine rendering.
  pack-draft   Bundle draft JSON + all referenced media into a portable folder ready for Win11/NAS.
  qc-mp4       Automated post-export audiovisual QC (ffprobe + blackdetect + freezedetect + silencedetect + ebur128).
"""
from __future__ import annotations

import argparse
import enum
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any

IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"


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


def _default_user_data_root(draft_root: Path | None = None, explicit: str | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser()
    env_ud = os.environ.get("JIANYING_USER_DATA")
    if env_ud:
        return Path(env_ud).expanduser()
    if draft_root is not None:
        dr = Path(draft_root).expanduser()
        if dr.name == "com.lveditor.draft" and dr.parent.name == "Projects":
            return dr.parent.parent
    if IS_WIN:
        local_app = os.environ.get("LOCALAPPDATA")
        base = Path(local_app) if local_app else (Path.home() / "AppData/Local")
        return base / "JianyingPro/User Data"
    return Path.home() / "Movies/JianyingPro/User Data"


def _find_binary(name: str) -> str:
    env_key = f"JIANYING_{name.upper()}"
    if os.environ.get(env_key) and Path(os.environ[env_key]).exists():
        return os.environ[env_key]
    found = shutil.which(name) or (shutil.which(f"{name}.exe") if IS_WIN else None)
    if found:
        return found
    if IS_MAC:
        for cand in (
            f"/opt/homebrew/bin/{name}",
            f"/usr/local/bin/{name}",
            f"/Applications/VideoFusion-macOS.app/Contents/Resources/{name}",
        ):
            if Path(cand).exists():
                return cand
    elif IS_WIN:
        local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData/Local")
        for cand in (
            Path(local_app) / f"Microsoft/WinGet/Links/{name}.exe",
            Path(f"C:/ffmpeg/bin/{name}.exe"),
            Path(local_app) / f"JianyingPro/Apps/{name}.exe",
        ):
            if cand.exists():
                return str(cand)
    raise FileNotFoundError(f"{name} binary not found on PATH or standard install locations.")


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


def _collect_known_material_ids(data: dict[str, Any]) -> set[str]:
    known: set[str] = set()
    materials = data.get("materials") or {}
    if not isinstance(materials, dict):
        return known
    for bucket_val in materials.values():
        if isinstance(bucket_val, list):
            for item in bucket_val:
                if isinstance(item, dict) and item.get("id"):
                    known.add(str(item["id"]))
    return known


def _check_segments_integrity(data: dict[str, Any]) -> list[str]:
    """Validate segment timeranges (no negative start, no <=0 duration) and material_id references."""
    errs: list[str] = []
    tracks = data.get("tracks") or []
    known_ids = _collect_known_material_ids(data)
    for t_idx, trk in enumerate(tracks):
        t_type = trk.get("type", "unknown")
        for s_idx, seg in enumerate(trk.get("segments") or []):
            loc = f"track[{t_idx}]({t_type}).segment[{s_idx}]"
            tr = seg.get("target_timerange")
            if not isinstance(tr, dict):
                errs.append(f"{loc}: missing target_timerange.")
            else:
                st = int(tr.get("start") or 0)
                dur = int(tr.get("duration") or 0)
                if st < 0:
                    errs.append(f"{loc}: negative target_timerange.start ({st}us).")
                if dur <= 0:
                    errs.append(f"{loc}: non-positive target_timerange.duration ({dur}us).")

            sr = seg.get("source_timerange")
            if sr is not None:
                if not isinstance(sr, dict):
                    errs.append(f"{loc}: invalid source_timerange.")
                else:
                    s_st = int(sr.get("start") or 0)
                    s_dur = int(sr.get("duration") or 0)
                    if s_st < 0:
                        errs.append(f"{loc}: negative source_timerange.start ({s_st}us).")
                    if s_dur <= 0:
                        errs.append(f"{loc}: non-positive source_timerange.duration ({s_dur}us).")

            mid = seg.get("material_id")
            if not mid or str(mid) not in known_ids:
                errs.append(f"{loc}: dangling material_id {mid!r} (not found in materials).")
    return errs


_DRAFT_SIDECAR_PATHS = (
    "key_value.json",
    "attachment_editing.json",
    "common_attachment/attachment_id_mapping.json",
)
_AUDIO_EXTS = frozenset({".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".opus"})


def _metadata_dict(path: Path) -> dict[str, Any]:
    try:
        obj = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, ValueError, RecursionError):
        return {}
    return obj if isinstance(obj, dict) else {}


def _scalar_id(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return ""
    return str(value).strip()


def _iter_metadata_objects(obj: Any):
    # Iterate rather than recursing through optional sidecar schemas.
    pending = [(obj, ())]
    while pending:
        value, ancestors = pending.pop()
        if isinstance(value, dict):
            yield value, ancestors
            pending.extend((child, (*ancestors, str(key).casefold()))
                           for key, child in reversed(list(value.items())))
        elif isinstance(value, list):
            pending.extend((child, ancestors) for child in reversed(value))


def _first_id(obj: dict[str, Any], keys: tuple[str, ...]) -> str:
    return next((v for k in keys if (v := _scalar_id(obj.get(k)))), "")


def _track_title(obj: dict[str, Any]) -> str:
    return _first_id(obj, ("musicName", "music_name", "materialName", "material_name", "title", "name"))


def _declared_sound_refs(sidecars: list[tuple[str, dict[str, Any]]]) -> list[dict[str, Any]]:
    refs = []
    for source, data in sidecars:
        if source == "draft_content.json" or source == "draft_info.json":
            materials = data.get("materials")
            rows = materials.get("audios", []) if isinstance(materials, dict) else []
            if not isinstance(rows, list):
                continue
            rows = ((row, ("audios",)) for row in rows)
        else:
            rows = _iter_metadata_objects(data)
        for row, ancestors in rows:
            if not isinstance(row, dict):
                continue
            mid = _first_id(row, ("materialId", "material_id", "local_material_id"))
            rid = _first_id(row, ("resourceId", "resource_id", "musicId", "music_id"))
            if source in ("draft_content.json", "draft_info.json"):
                mid = mid or _scalar_id(row.get("id"))
            if not mid and not rid:
                continue
            path = _first_id(row, ("path", "filePath", "file_path"))
            is_audio = (any("music" in k or "bgm" in k or "audio" in k for k in ancestors)
                        or any(k in row for k in ("musicName", "music_name", "musicId", "music_id"))
                        or Path(path).suffix.casefold() in _AUDIO_EXTS)
            ref = {"material_id": mid, "resource_id": rid, "title": _track_title(row),
                   "path": path, "source": source, "audio_metadata": is_audio}
            if ref not in refs:
                refs.append(ref)
    return refs


def _read_sidecars(draft_dir: Path) -> list[tuple[str, dict[str, Any]]]:
    return [(name, obj) for name in _DRAFT_SIDECAR_PATHS
            if (obj := _metadata_dict(draft_dir / name))]


def _attachment_id_map(sidecars: list[tuple[str, dict[str, Any]]]) -> list[dict[str, str]]:
    for name, obj in sidecars:
        if name == "common_attachment/attachment_id_mapping.json":
            body = obj.get("id_mapping", obj)
            entries = body.get("mapping") if isinstance(body, dict) else None
            if isinstance(entries, list):
                return [{"short_id": short, "uuid": long}
                        for row in entries if isinstance(row, dict)
                        if (short := _scalar_id(row.get("short_id")))
                        and (long := _scalar_id(row.get("uuid")))]
    return []


def _find_root_metadata(draft_dir: Path) -> tuple[dict[str, Any], str | None]:
    for file in (draft_dir / "root_meta_info.json", draft_dir.parent / "root_meta_info.json"):
        root = _metadata_dict(file)
        if not root:
            continue
        stores = root.get("all_draft_store")
        if isinstance(stores, list):
            for row in stores:
                if not isinstance(row, dict):
                    continue
                raw = _scalar_id(row.get("draft_fold_path"))
                if raw and Path(raw).expanduser().resolve() == draft_dir:
                    return row, file.name
            # Never report another draft's metadata, even if its name is similar.
            continue
        if file.parent == draft_dir:
            return root, file.name
    return {}, None


def _is_opaque_draft_file(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        with path.open("rb") as fh:
            head = fh.read(8192).lstrip()
    except OSError:
        return False
    if len(head) < 32 or head.startswith((b"{", b"[", b"\\xef\\xbb\\xbf{", b"\\xef\\xbb\\xbf[")):
        return False
    # JianYing 12 opaque files are ASCII/base64 envelopes; also recognize binary.
    return b"\\x00" in head or re.fullmatch(rb"[A-Za-z0-9+/=_\\-\\r\\n]+", head) is not None


def _metadata_number(row: dict[str, Any], *keys: str) -> int | None:
    for key in keys:
        value = _scalar_id(row.get(key))
        if value.isdecimal() and int(value) > 0:
            return int(value)
    return None


def _encrypted_draft_report(
    draft_dir: Path, state_info: str, state_content: str, *, inspecting: bool, as_json: bool,
) -> int:
    root, root_source = _find_root_metadata(draft_dir)
    sidecars = _read_sidecars(draft_dir)
    audio_refs = _declared_sound_refs(sidecars)
    duration = _metadata_number(root, "tm_duration", "duration_us", "duration")
    mt = _metadata_number(root, "tm_draft_modified", "modified_at_us")
    files = [draft_dir / name for name in ("draft_info.json", "draft_meta_info.json") if (draft_dir / name).is_file()]
    fs_mt = max((file.stat().st_mtime for file in files), default=None)
    sources = [name for name, _ in sidecars]
    if root_source:
        sources.insert(0, root_source)
    warning = (
        "Current JianYing draft is opaque/encrypted. Only plaintext companion metadata was read; "
        "an older draft_content.json is not proof of the current timeline. Do not overwrite this draft. "
        "Create a new version from a plaintext plan.json."
    )
    errors = [] if inspecting else ["Full validation unavailable: the current timeline is unreadable."]
    payload = {
        "ok": inspecting and bool(sources),
        "mode": "encrypted_draft",
        "metadata_only": True,
        "full_validation": False,
        "draft_dir": str(draft_dir),
        "draft_info_state": state_info,
        "draft_content_state": state_content,
        "metadata_sources": sources,
        "duration_sec": round(duration / 1_000_000, 3) if duration is not None else None,
        "duration_us": duration,
        "draft_modified_at_us": mt,
        "filesystem_modified_at_sec": fs_mt,
        "attachment_id_mappings": _attachment_id_map(sidecars),
        "media_mappings": [ref for ref in audio_refs if ref["audio_metadata"]],
        "bgm_material_ids": sorted({ref["material_id"] for ref in audio_refs
                                    if ref["material_id"] and ref["audio_metadata"]}),
        "warnings": [warning],
        "errors": errors,
    }
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"Draft: {draft_dir} [encrypted_draft, read-only metadata]")
        print(f"  Duration: {payload['duration_sec']}s | Modified (us): {mt} | Sources: {', '.join(sources) or 'none'}")
        print(f"  Attachment IDs: {len(payload['attachment_id_mappings'])} | BGM IDs: {', '.join(payload['bgm_material_ids']) or 'not available'}")
        print(f"  WARN: {warning}")
        for error in errors:
            print(f"  ERR: {error}")
    return 0 if payload["ok"] else 1


def cmd_validate(args: argparse.Namespace) -> int:
    draft_dir = _resolve_draft_dir(args.draft, Path(args.root).expanduser())
    info_path = draft_dir / "draft_info.json"
    content_path = draft_dir / "draft_content.json"

    errors: list[str] = []
    warnings: list[str] = []

    ok_info, info_data, state_info = _is_plaintext_json(info_path)
    ok_content, content_data, state_content = _is_plaintext_json(content_path)

    if ((not ok_info and _is_opaque_draft_file(info_path))
            or (not ok_info and not ok_content and _is_opaque_draft_file(draft_dir / "draft_meta_info.json"))):
        return _encrypted_draft_report(draft_dir, state_info, state_content,
                                       inspecting=getattr(args, "inspect_metadata", False), as_json=args.json)

    if not info_path.exists():
        if IS_WIN and ok_content:
            warnings.append(
                "draft_info.json is absent (normal on Windows JianyingPro 5.x/6.x which reads draft_content.json directly; "
                "run sync-info if your version uses draft_info.json)."
            )
        else:
            errors.append("draft_info.json is missing (run sync-info for macOS JianyingPro).")
    elif not ok_info:
        warnings.append(f"draft_info.json is {state_info} (encrypted by JianyingPro); falling back to draft_content.json.")

    if ok_info and ok_content:
        if json.dumps(info_data, sort_keys=True, ensure_ascii=False) != json.dumps(content_data, sort_keys=True, ensure_ascii=False):
            errors.append(
                "draft_info.json and draft_content.json are both plaintext JSON but differ in content (run sync-info to reconcile)."
            )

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
        if not p.is_absolute() and not re.match(r"^[A-Za-z]:[\\/]", raw_path) and not raw_path.startswith("\\\\"):
            relative_media.append(f"[{bucket}] {raw_path}")
        if not p.exists():
            missing_media.append(f"[{bucket}] {raw_path}")

    if relative_media:
        warnings.append(f"{len(relative_media)} non-absolute media path(s): " + "; ".join(relative_media[:5]))
    if missing_media:
        errors.append(f"{len(missing_media)} missing media file(s): " + "; ".join(missing_media[:5]))

    for seg_err in _check_segments_integrity(data):
        errors.append(seg_err)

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
        "tracks": [{"type": t.get("type"), "segments": len(t.get("segments") or [])} for t in tracks],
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
        ns = argparse.Namespace(draft=args.draft, root=str(root), json=args.json, inspect_metadata=True)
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
    except ImportError:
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


def _looks_windows_path(p: str) -> bool:
    return bool(re.match(r"^[A-Za-z]:[\\/]", p)) or p.startswith("\\\\")


def _format_target_path(raw: str, target_os: str) -> str:
    if target_os == "windows":
        is_unc = raw.startswith("\\\\") or raw.startswith("//")
        norm = raw.replace("/", "\\")
        if is_unc:
            return "\\\\" + norm.lstrip("\\")
        return re.sub(r"\\{2,}", r"\\", norm)
    if target_os == "posix":
        return re.sub(r"/{2,}", "/", raw.replace("\\", "/"))
    return raw


def _apply_path_rules(raw_path: str, rules: list[tuple[str, str]], target_os: str) -> tuple[str, bool]:
    norm_in = raw_path.replace("\\", "/")
    for src_prefix, dst_prefix in rules:
        src_norm = src_prefix.replace("\\", "/").rstrip("/")
        if norm_in == src_norm or norm_in.startswith(src_norm + "/"):
            tail = norm_in[len(src_norm) :].lstrip("/")
            eff_os = target_os
            if eff_os == "auto":
                eff_os = "windows" if _looks_windows_path(dst_prefix) else "posix"
            sep = "\\" if eff_os == "windows" else "/"
            dst_base = _format_target_path(dst_prefix, eff_os).rstrip("\\/")
            mapped = f"{dst_base}{sep}{tail}" if tail else dst_base
            return _format_target_path(mapped, eff_os), True
    return raw_path, False


def _rewrite_draft_json_paths(data: dict[str, Any], mapper) -> dict[str, Any]:
    materials = data.get("materials") or {}
    remapped: list[dict[str, str]] = []
    unmapped: list[str] = []
    for bucket in ("videos", "audios", "images"):
        for item in materials.get(bucket) or []:
            if not isinstance(item, dict):
                continue
            old_p = item.get("path")
            if isinstance(old_p, str) and old_p.strip():
                new_p, changed = mapper(old_p)
                if changed:
                    item["path"] = new_p
                    remapped.append({"bucket": bucket, "from": old_p, "to": new_p})
                else:
                    unmapped.append(old_p)
    return {"remapped": remapped, "unmapped": sorted(set(unmapped))}


def _rewrite_meta_info_paths(meta_path: Path, mapper) -> int:
    ok, meta, _ = _is_plaintext_json(meta_path)
    if not ok or not isinstance(meta, dict):
        return 0
    changed_count = 0
    for group in meta.get("draft_materials") or []:
        if not isinstance(group, dict):
            continue
        for item in group.get("value") or []:
            if not isinstance(item, dict):
                continue
            old_p = item.get("file_Path")
            if isinstance(old_p, str) and old_p.strip():
                new_p, changed = mapper(old_p)
                if changed:
                    item["file_Path"] = new_p
                    changed_count += 1
    if changed_count > 0:
        meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return changed_count


def _validate_distinct_non_nested_dirs(src: Path, dst: Path, *, action: str) -> None:
    """Reject identical or mutually nested source/destination directories (resolving symlinks)."""
    s_res = src.expanduser().resolve()
    d_res = dst.expanduser().resolve()
    if s_res == d_res:
        raise ValueError(f"{action}: source and destination resolve to the same directory: {s_res}")
    if d_res.is_relative_to(s_res):
        raise ValueError(f"{action}: destination ({d_res}) cannot be nested inside source ({s_res}).")
    if s_res.is_relative_to(d_res):
        raise ValueError(f"{action}: source ({s_res}) cannot be nested inside destination ({d_res}).")


def _atomic_replace_dir(staged_dir: Path, target_dir: Path, *, allow_overwrite: bool) -> None:
    """Atomically publish staged_dir to target_dir, restoring the previous target if replacement fails."""
    if target_dir.exists() and not allow_overwrite:
        raise FileExistsError(f"Target directory already exists: {target_dir} (pass --force to overwrite).")
    target_dir.parent.mkdir(parents=True, exist_ok=True)
    backup_dir: Path | None = None
    if target_dir.exists():
        backup_dir = target_dir.parent / f".tmp_bak_{os.getpid()}_{int(time.time() * 1000)}_{target_dir.name}"
        os.replace(target_dir, backup_dir)
    try:
        os.replace(staged_dir, target_dir)
    except Exception:
        if backup_dir is not None and backup_dir.exists() and not target_dir.exists():
            try:
                os.replace(backup_dir, target_dir)
            except OSError:
                pass
        raise
    else:
        if backup_dir is not None and backup_dir.exists():
            shutil.rmtree(backup_dir, ignore_errors=True)


def cmd_remap_paths(args: argparse.Namespace) -> int:
    src_dir = _resolve_draft_dir(args.draft, Path(args.root).expanduser())
    if not args.map:
        print("ERROR: provide at least one --map SRC_PREFIX=DST_PREFIX rule.", file=sys.stderr)
        return 1

    rules: list[tuple[str, str]] = []
    for spec in args.map:
        if "=" not in spec:
            print(f"ERROR: invalid --map rule {spec!r}; expected SRC=DST.", file=sys.stderr)
            return 1
        s, d = spec.split("=", 1)
        rules.append((s.strip(), d.strip()))
    # Longest source prefix first for deterministic nested mapping
    rules.sort(key=lambda kv: len(kv[0]), reverse=True)

    stage_parent: Path | None = None
    final_dst: Path
    if args.output:
        final_dst = Path(args.output).expanduser().resolve()
        try:
            _validate_distinct_non_nested_dirs(src_dir, final_dst, action="remap-paths")
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        if final_dst.exists() and not args.force:
            print(f"ERROR: output draft directory already exists: {final_dst} (pass --force to overwrite).", file=sys.stderr)
            return 1
        final_dst.parent.mkdir(parents=True, exist_ok=True)
        stage_parent = Path(tempfile.mkdtemp(prefix=f".tmp_remap_{os.getpid()}_", dir=str(final_dst.parent)))
        dst_dir = stage_parent / final_dst.name
        try:
            shutil.copytree(src_dir, dst_dir)
        except Exception as exc:
            shutil.rmtree(stage_parent, ignore_errors=True)
            print(f"ERROR: failed to copy draft into staging directory: {exc}", file=sys.stderr)
            return 1
    elif args.in_place:
        final_dst = src_dir
        dst_dir = src_dir
    else:
        print("ERROR: specify either --output <new_draft_dir> (recommended) or --in-place.", file=sys.stderr)
        return 1

    def mapper(p: str) -> tuple[str, bool]:
        return _apply_path_rules(p, rules, args.target_os)

    updated_files: list[str] = []
    all_remapped: list[dict[str, str]] = []
    all_unmapped: set[str] = set()
    missing_on_host: list[str] = []
    meta_hits = 0

    try:
        # Prepare all rewritten JSON payloads in memory first so --in-place NEVER mutates disk if --check-exists fails
        pending_writes: list[tuple[Path, str]] = []
        content_rewritten_text: str | None = None
        for fname in ("draft_content.json", "draft_info.json"):
            fp = dst_dir / fname
            if not fp.exists():
                continue
            ok, data, state = _is_plaintext_json(fp)
            if not ok or not isinstance(data, dict):
                if fname == "draft_info.json" and (dst_dir / "draft_content.json").exists():
                    continue
                print(f"ERROR: {fp} is {state} (cannot remap encrypted JSON).", file=sys.stderr)
                return 2
            res = _rewrite_draft_json_paths(data, mapper)
            serialized = json.dumps(data, ensure_ascii=False)
            pending_writes.append((fp, serialized))
            if fname == "draft_content.json":
                content_rewritten_text = serialized
            updated_files.append(fname)
            all_remapped.extend(res["remapped"])
            all_unmapped.update(res["unmapped"])

        if not updated_files:
            print(f"ERROR: no plaintext draft_content.json / draft_info.json found in {final_dst}.", file=sys.stderr)
            return 1

        if args.check_exists:
            for item in all_remapped:
                if not Path(item["to"]).exists():
                    missing_on_host.append(item["to"])

        if args.check_exists and missing_on_host:
            # Abort cleanly BEFORE touching any target file (protects both --in-place and --output --force)
            updated_files = []
        else:
            for fp, serialized in pending_writes:
                if args.in_place and not args.no_backup and fp.exists():
                    shutil.copy2(fp, fp.with_suffix(".json.bak"))
                tmp_fp = fp.with_suffix(f".json.tmp.{os.getpid()}")
                tmp_fp.write_text(serialized, encoding="utf-8")
                os.replace(tmp_fp, fp)

            # Sync draft_content -> draft_info if draft_info was missing or encrypted-stale
            c_path = dst_dir / "draft_content.json"
            i_path = dst_dir / "draft_info.json"
            if content_rewritten_text is not None and "draft_info.json" not in updated_files and (not i_path.exists() or args.force):
                tmp_i = i_path.with_suffix(f".json.tmp.{os.getpid()}")
                tmp_i.write_text(content_rewritten_text, encoding="utf-8")
                os.replace(tmp_i, i_path)
                updated_files.append("draft_info.json(synced)")

            meta_hits = _rewrite_meta_info_paths(dst_dir / "draft_meta_info.json", mapper)

            if stage_parent is not None:
                _atomic_replace_dir(dst_dir, final_dst, allow_overwrite=args.force)
    finally:
        if stage_parent is not None and stage_parent.exists():
            shutil.rmtree(stage_parent, ignore_errors=True)

    payload = {
        "ok": len(missing_on_host) == 0,
        "source_draft": str(src_dir),
        "target_draft": str(final_dst),
        "target_os": args.target_os,
        "updated_files": updated_files,
        "meta_paths_updated": meta_hits,
        "remapped_count": len(all_remapped),
        "unmapped_count": len(all_unmapped),
        "unmapped_paths": sorted(all_unmapped),
        "missing_on_current_host": sorted(set(missing_on_host)),
        "sample_mappings": all_remapped[:10],
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"OK: remapped {len(all_remapped)} path reference(s) -> {final_dst}")
        print(f"  Updated files: {', '.join(updated_files)} (meta_info hits: {meta_hits})")
        if all_unmapped:
            print(f"  WARN: {len(all_unmapped)} path(s) did not match any --map prefix.")
        if missing_on_host:
            print(f"  ERR:  {len(set(missing_on_host))} remapped path(s) not found on current host.")
    return 0 if payload["ok"] else 1


def cmd_pack_draft(args: argparse.Namespace) -> int:
    src_dir = _resolve_draft_dir(args.draft, Path(args.root).expanduser())
    out_dir = Path(args.output).expanduser().resolve()
    try:
        _validate_distinct_non_nested_dirs(src_dir, out_dir, action="pack-draft")
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if out_dir.exists() and not args.force:
        print(f"ERROR: output bundle already exists: {out_dir} (pass --force to overwrite).", file=sys.stderr)
        return 1

    def unreadable_source(error: str) -> int:
        if args.json:
            print(json.dumps({"ok": False, "source_draft": str(src_dir),
                              "bundle_dir": str(out_dir), "error": error}, ensure_ascii=False, indent=2))
        else:
            print(f"ERROR: {error}", file=sys.stderr)
        return 2

    # JianYing may leave the old, plaintext builder output in draft_content.json
    # after encrypting its current draft_info.json. A present but unreadable
    # draft_info is not equivalent to a content-only Windows/plaintext backup.
    info_path = src_dir / "draft_info.json"
    has_info = os.path.lexists(info_path)
    try:
        ok_i, data_i, state_i = _is_plaintext_json(info_path)
    except OSError as exc:
        return unreadable_source(f"Cannot read the current draft_info.json: {exc}. Use a separate plaintext backup draft.")
    has_info = has_info or state_i != "missing"
    if has_info and not (ok_i and isinstance(data_i, dict)):
        return unreadable_source(
            f"Current draft_info.json is opaque, malformed or not a JSON object ({state_i}). "
            "Refusing to package draft_content.json as the current draft; it may be stale. "
            "Pass a separate plaintext backup draft directory explicitly."
        )

    ok_c, data_c, state_c = _is_plaintext_json(src_dir / "draft_content.json")
    base_data = data_i if ok_i else data_c
    if not isinstance(base_data, dict):
        return unreadable_source(
            f"No plaintext draft JSON to pack (content={state_c}, info={state_i}). "
            "Pass a separate plaintext backup draft directory explicitly."
        )

    out_dir.parent.mkdir(parents=True, exist_ok=True)
    stage_parent = Path(tempfile.mkdtemp(prefix=f".tmp_pack_{os.getpid()}_", dir=str(out_dir.parent)))
    stage_dir = stage_parent / out_dir.name
    try:
        stage_dir.mkdir(parents=True, exist_ok=True)
        # Copy draft metadata/config files (excluding huge caches/tmp)
        skip_dirs = {"Timelines", "Resources", "common_attachment", "matting"} if args.slim else set()
        for child in src_dir.iterdir():
            if child.name.startswith(".") or child.name in skip_dirs:
                continue
            dst_child = stage_dir / child.name
            if child.is_dir():
                shutil.copytree(child, dst_child)
            else:
                shutil.copy2(child, dst_child)

        media_dir = stage_dir / "media"
        media_dir.mkdir(parents=True, exist_ok=True)

        target_root = args.target_root.strip() if args.target_root else str(out_dir)
        eff_os = args.target_os
        if eff_os == "auto":
            eff_os = "windows" if _looks_windows_path(target_root) else "posix"
        sep = "\\" if eff_os == "windows" else "/"
        target_media_root = f"{_format_target_path(target_root, eff_os).rstrip('\\/')}{sep}media"

        # Enumerate ALL draft JSONs in the bundle (top-level + Timelines/** when not --slim)
        bundle_draft_jsons: list[Path] = []
        for fname in ("draft_content.json", "draft_info.json"):
            fp = stage_dir / fname
            if fp.exists():
                bundle_draft_jsons.append(fp)
        tl_dir = stage_dir / "Timelines"
        if tl_dir.is_dir():
            for fp in sorted(tl_dir.rglob("*.json")):
                if fp.name in ("draft_content.json", "draft_info.json"):
                    bundle_draft_jsons.append(fp)

        # Deduplicate all referenced media files across primary draft AND Timelines/** JSONs
        all_source_paths: set[str] = {p for _, p in _collect_media_paths(base_data)}
        for fp in bundle_draft_jsons:
            ok_j, data_j, _ = _is_plaintext_json(fp)
            if ok_j and isinstance(data_j, dict):
                for _, p in _collect_media_paths(data_j):
                    all_source_paths.add(p)
        unique_paths = sorted(all_source_paths)
        path_map: dict[str, str] = {}
        used_names: set[str] = set()
        copied_bytes = 0
        missing_sources: list[str] = []
        manifest_media: list[dict[str, Any]] = []

        for old_p in unique_paths:
            src_file = Path(old_p)
            if not src_file.exists():
                missing_sources.append(old_p)
                continue
            base_name = src_file.name
            if base_name in used_names:
                short_h = hashlib.md5(old_p.encode("utf-8")).hexdigest()[:6]
                base_name = f"{src_file.stem}_{short_h}{src_file.suffix}"
            used_names.add(base_name)

            local_dst = media_dir / base_name
            if args.mode == "copy":
                shutil.copy2(src_file, local_dst)
            elif args.mode == "hardlink":
                try:
                    os.link(src_file, local_dst)
                except OSError:
                    shutil.copy2(src_file, local_dst)
            # manifest-only skips copying bytes

            fsize = src_file.stat().st_size
            copied_bytes += fsize
            mapped_target = _format_target_path(f"{target_media_root}{sep}{base_name}", eff_os)
            path_map[old_p] = mapped_target
            manifest_media.append(
                {
                    "source": old_p,
                    "bundle_rel": f"media/{base_name}",
                    "target_path": mapped_target,
                    "size_bytes": fsize,
                }
            )

        def mapper(p: str) -> tuple[str, bool]:
            if p in path_map:
                return path_map[p], True
            return p, False

        for fp in bundle_draft_jsons:
            ok, data, _ = _is_plaintext_json(fp)
            if ok and isinstance(data, dict):
                _rewrite_draft_json_paths(data, mapper)
                fp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

        # Supply a compatibility copy only if draft_info was genuinely absent
        # in the input. If it appeared or became unreadable during staging, the
        # verification below must reject it rather than overwrite it.
        staged_info = stage_dir / "draft_info.json"
        staged_content = stage_dir / "draft_content.json"
        if not has_info and not os.path.lexists(staged_info) and staged_content.is_file():
            shutil.copy2(staged_content, staged_info)
        elif _is_plaintext_json(staged_info)[0] and not _is_plaintext_json(staged_content)[0]:
            shutil.copy2(staged_info, staged_content)

        _rewrite_meta_info_paths(stage_dir / "draft_meta_info.json", mapper)

        # Verify EVERY draft JSON in the staged bundle (top-level + Timelines/**) resolves cleanly inside the bundle
        verify_jsons: list[Path] = [stage_dir / "draft_content.json", stage_dir / "draft_info.json"]
        if tl_dir.is_dir():
            for fp in sorted(tl_dir.rglob("*.json")):
                if fp.name in ("draft_content.json", "draft_info.json"):
                    verify_jsons.append(fp)

        expected_targets = {m["target_path"]: m["bundle_rel"] for m in manifest_media}
        unresolved_refs: list[str] = []
        for fp in verify_jsons:
            rel_label = str(fp.relative_to(stage_dir))
            ok_v, data_v, state_v = _is_plaintext_json(fp)
            if not ok_v or not isinstance(data_v, dict):
                unresolved_refs.append(f"{rel_label}: unreadable/encrypted JSON ({state_v}) in packed bundle")
                continue
            for bucket, ref_p in _collect_media_paths(data_v):
                rel = expected_targets.get(ref_p)
                if not rel:
                    unresolved_refs.append(f"{rel_label}[{bucket}]: unmapped media reference {ref_p!r}")
                elif args.mode != "manifest-only" and not (stage_dir / rel).exists():
                    unresolved_refs.append(f"{rel_label}[{bucket}]: packed file missing at {rel}")

        pack_ok = (len(missing_sources) == 0) and (len(unresolved_refs) == 0)
        manifest = {
            "ok": pack_ok,
            "source_draft": str(src_dir),
            "bundle_dir": str(out_dir),
            "target_root": target_root,
            "target_os": eff_os,
            "mode": args.mode,
            "media_count": len(manifest_media),
            "total_media_mb": round(copied_bytes / (1024 * 1024), 2),
            "missing_sources": missing_sources,
            "unresolved_bundle_refs": unresolved_refs,
            "media": manifest_media,
        }
        (stage_dir / "pack_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

        if pack_ok:
            _atomic_replace_dir(stage_dir, out_dir, allow_overwrite=args.force)
    finally:
        if stage_parent.exists():
            shutil.rmtree(stage_parent, ignore_errors=True)

    if args.json:
        print(json.dumps(manifest, ensure_ascii=False, indent=2))
    else:
        if manifest["ok"]:
            print(f"OK: packed portable draft -> {out_dir}")
        else:
            print(f"FAIL: pack-draft aborted without modifying {out_dir}")
        print(f"  Media files: {len(manifest_media)} ({manifest['total_media_mb']} MB, mode={args.mode})")
        print(f"  Target root: {target_root} ({eff_os})")
        if missing_sources:
            print(f"  ERR: {len(missing_sources)} missing source file(s): {missing_sources[:5]}")
        if unresolved_refs:
            print(f"  ERR: {len(unresolved_refs)} unresolved bundle ref(s): {unresolved_refs[:5]}")
    return 0 if manifest["ok"] else 1


def _parse_fps(rate_str: str | None) -> float:
    if not rate_str or rate_str in ("0/0", "N/A"):
        return 0.0
    if "/" in rate_str:
        n, d = rate_str.split("/", 1)
        try:
            df = float(d)
            return round(float(n) / df, 3) if df else 0.0
        except ValueError:
            return 0.0
    try:
        return round(float(rate_str), 3)
    except ValueError:
        return 0.0


def cmd_qc_mp4(args: argparse.Namespace) -> int:
    video_path = Path(args.video).expanduser().resolve()
    if not video_path.exists():
        payload = {"ok": False, "grade": "FAIL", "error": f"Video file not found: {video_path}"}
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 1

    ffmpeg_bin = _find_binary("ffmpeg")
    ffprobe_bin = _find_binary("ffprobe")

    # 1. ffprobe container & stream audit
    pr = subprocess.run(
        [ffprobe_bin, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(video_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if pr.returncode != 0:
        print(json.dumps({"ok": False, "grade": "FAIL", "error": f"ffprobe failed: {pr.stderr.strip()}"}, ensure_ascii=False, indent=2))
        return 1
    pdata = json.loads(pr.stdout or "{}")
    fmt = pdata.get("format") or {}
    streams = pdata.get("streams") or []
    v_s = next((s for s in streams if s.get("codec_type") == "video"), None)
    a_s = next((s for s in streams if s.get("codec_type") == "audio"), None)

    duration = round(float(fmt.get("duration") or (v_s or {}).get("duration") or 0.0), 3)
    width = int((v_s or {}).get("width") or 0)
    height = int((v_s or {}).get("height") or 0)
    fps = _parse_fps((v_s or {}).get("avg_frame_rate")) or _parse_fps((v_s or {}).get("r_frame_rate"))
    bitrate_kbps = round(float(fmt.get("bit_rate") or 0) / 1000.0, 1)

    issues: list[str] = []
    warnings: list[str] = []

    if not v_s:
        issues.append("No video stream detected.")
    if duration <= 0:
        issues.append("Video duration is 0s.")
    if not a_s and not args.allow_silent_video:
        warnings.append("No audio stream detected.")

    if args.expected_duration is not None and abs(duration - args.expected_duration) > args.duration_tolerance:
        issues.append(f"Duration mismatch: actual {duration}s vs expected {args.expected_duration}s (±{args.duration_tolerance}s).")
    if args.expected_res and f"{width}x{height}" != args.expected_res:
        issues.append(f"Resolution mismatch: actual {width}x{height} vs expected {args.expected_res}.")
    if args.expected_fps is not None and abs(fps - args.expected_fps) > 0.25:
        issues.append(f"FPS mismatch: actual {fps} vs expected {args.expected_fps}.")

    # 2. Single-pass FFmpeg video QC: blackdetect + freezedetect
    black_events: list[dict[str, float]] = []
    freeze_events: list[dict[str, Any]] = []
    if v_s:
        vf_parts = [f"blackdetect=d={args.black_min_sec}:pix_th=0.10"]
        if not args.skip_freeze:
            vf_parts.append(f"freezedetect=n=-60dB:d={args.freeze_min_sec}")
        try:
            v_proc = subprocess.run(
                [ffmpeg_bin, "-v", "info", "-i", str(video_path), "-an", "-vf", ",".join(vf_parts), "-f", "null", "-"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except OSError as exc:
            issues.append(f"FFmpeg video QC failed to launch ({ffmpeg_bin}): {exc}")
            v_proc = None
        if v_proc is not None and v_proc.returncode != 0:
            err_tail = " | ".join((v_proc.stderr or v_proc.stdout or "").strip().splitlines()[-4:])
            issues.append(f"FFmpeg video QC subprocess failed (exit={v_proc.returncode}): {err_tail}")
        elif v_proc is not None:
            v_log = v_proc.stderr or ""
            for m in re.finditer(
                r"black_start:([0-9.]+)\s+black_end:([0-9.]+)\s+black_duration:([0-9.]+)", v_log
            ):
                black_events.append(
                    {"start_sec": round(float(m.group(1)), 3), "end_sec": round(float(m.group(2)), 3), "duration_sec": round(float(m.group(3)), 3)}
                )
            cur_fs: float | None = None
            for line in v_log.splitlines():
                m_s = re.search(r"freeze_start:\s*([0-9.]+)", line)
                if m_s:
                    cur_fs = float(m_s.group(1))
                m_d = re.search(r"freeze_duration:\s*([0-9.]+)", line)
                m_e = re.search(r"freeze_end:\s*([0-9.]+)", line)
                if m_e and cur_fs is not None:
                    fe = float(m_e.group(1))
                    fd = float(m_d.group(1)) if m_d else max(0.0, fe - cur_fs)
                    freeze_events.append({"start_sec": round(cur_fs, 3), "end_sec": round(fe, 3), "duration_sec": round(fd, 3)})
                    cur_fs = None
            # Handle freeze continuing to EOF (freezedetect prints freeze_start without freeze_end at EOF)
            if cur_fs is not None and duration > cur_fs:
                fd_eof = round(max(0.0, duration - cur_fs), 3)
                freeze_events.append({"start_sec": round(cur_fs, 3), "end_sec": round(duration, 3), "duration_sec": fd_eof, "to_eof": True})

    for b in black_events:
        # Brief fade-in/out at very start (0.0s) or very end (<0.5s) is a warning; mid-video black is FAIL
        is_edge = (b["start_sec"] <= 0.05 or b["end_sec"] >= duration - 0.1) and b["duration_sec"] <= 0.6
        msg = f"Black frames {b['start_sec']}s–{b['end_sec']}s ({b['duration_sec']}s)"
        if is_edge:
            warnings.append(f"Edge {msg}")
        else:
            issues.append(msg)

    for fr in freeze_events:
        eof_tag = " [to EOF]" if fr.get("to_eof") else ""
        warnings.append(f"Static/frozen frame {fr['start_sec']}s–{fr['end_sec']}s ({fr['duration_sec']}s){eof_tag}")

    # 3. Single-pass FFmpeg audio QC: silencedetect + ebur128 + volumedetect
    silence_events: list[dict[str, Any]] = []
    audio_metrics: dict[str, Any] = {}
    if a_s:
        af = f"silencedetect=n={args.silence_db}dB:d={args.silence_min_sec},ebur128=peak=true,volumedetect"
        try:
            a_proc = subprocess.run(
                [ffmpeg_bin, "-v", "info", "-i", str(video_path), "-vn", "-af", af, "-f", "null", "-"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except OSError as exc:
            issues.append(f"FFmpeg audio QC failed to launch ({ffmpeg_bin}): {exc}")
            a_proc = None
        if a_proc is not None and a_proc.returncode != 0:
            err_tail = " | ".join((a_proc.stderr or a_proc.stdout or "").strip().splitlines()[-4:])
            issues.append(f"FFmpeg audio QC subprocess failed (exit={a_proc.returncode}): {err_tail}")
        elif a_proc is not None:
            a_log = a_proc.stderr or ""
            cur_ss: float | None = None
            for line in a_log.splitlines():
                m_s = re.search(r"silence_start:\s*([0-9.]+)", line)
                if m_s:
                    cur_ss = float(m_s.group(1))
                m_e = re.search(r"silence_end:\s*([0-9.]+)\s*\|\s*silence_duration:\s*([0-9.]+)", line)
                if m_e:
                    se = float(m_e.group(1))
                    sd = float(m_e.group(2))
                    ss = cur_ss if cur_ss is not None else max(0.0, se - sd)
                    silence_events.append({"start_sec": round(ss, 3), "end_sec": round(se, 3), "duration_sec": round(sd, 3)})
                    cur_ss = None
            if cur_ss is not None and duration > cur_ss:
                silence_events.append({"start_sec": round(cur_ss, 3), "end_sec": round(duration, 3), "duration_sec": round(max(0.0, duration - cur_ss), 3), "to_eof": True})

            m_i = re.findall(r"I:\s*(-?[0-9.]+)\s*LUFS", a_log)
            m_lra = re.findall(r"LRA:\s*(-?[0-9.]+)\s*LU", a_log)
            m_tp = re.findall(r"Peak:\s*(-?[0-9.]+)\s*dBFS", a_log)
            m_mean = re.search(r"mean_volume:\s*(-?[0-9.]+)\s*dB", a_log)
            m_max = re.search(r"max_volume:\s*(-?[0-9.]+)\s*dB", a_log)

            if m_i:
                audio_metrics["integrated_lufs"] = float(m_i[-1])
            if m_lra:
                audio_metrics["lra_lu"] = float(m_lra[-1])
            if m_tp:
                audio_metrics["true_peak_dbtp"] = float(m_tp[-1])
            if m_mean:
                audio_metrics["mean_volume_db"] = float(m_mean.group(1))
            if m_max:
                audio_metrics["max_volume_db"] = float(m_max.group(1))

            tp = audio_metrics.get("true_peak_dbtp")
            if tp is not None:
                if tp > 0.0:
                    issues.append(f"Audio true-peak clipping: {tp} dBTP (> 0.0 dBTP).")
                elif tp > -0.5:
                    warnings.append(f"Audio near-clipping true peak: {tp} dBTP (> -0.5 dBTP).")
            lufs = audio_metrics.get("integrated_lufs")
            if lufs is not None:
                if lufs < -24.0:
                    warnings.append(f"Audio is quiet: {lufs} LUFS (< -24 LUFS; check if JianYing Loudness Normalization was left on).")
                elif lufs > -9.0:
                    warnings.append(f"Audio is very loud: {lufs} LUFS (> -9 LUFS).")
            for si in silence_events:
                warnings.append(f"Audio silence gap {si['start_sec']}s–{si['end_sec']}s ({si['duration_sec']}s)")

    # 4. Optional visual QC contact sheet via sibling media_tools.py
    cs_out = None
    if args.contact_sheet:
        media_tools = Path(__file__).resolve().parent / "media_tools.py"
        if media_tools.exists():
            cs_proc = subprocess.run(
                [
                    sys.executable,
                    str(media_tools),
                    "contact-sheet",
                    str(video_path),
                    "-o",
                    str(Path(args.contact_sheet).expanduser().resolve()),
                    "--frames",
                    str(args.cs_frames),
                    "--cols",
                    "4",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env={**os.environ, "PYTHONUTF8": "1"},
            )
            if cs_proc.returncode == 0:
                cs_out = str(Path(args.contact_sheet).expanduser().resolve())

    grade = "FAIL" if issues else ("WARN" if warnings else "PASS")
    payload = {
        "ok": grade != "FAIL",
        "grade": grade,
        "file": str(video_path),
        "size_mb": round(video_path.stat().st_size / (1024 * 1024), 2),
        "duration_sec": duration,
        "resolution": f"{width}x{height}",
        "fps": fps,
        "video_codec": (v_s or {}).get("codec_name"),
        "pix_fmt": (v_s or {}).get("pix_fmt"),
        "bitrate_kbps": bitrate_kbps,
        "audio_codec": (a_s or {}).get("codec_name") if a_s else None,
        "audio_sample_rate": int((a_s or {}).get("sample_rate") or 0) if a_s else 0,
        "audio_channels": int((a_s or {}).get("channels") or 0) if a_s else 0,
        "audio_metrics": audio_metrics,
        "black_events": black_events,
        "freeze_events": freeze_events,
        "silence_events": silence_events,
        "contact_sheet": cs_out,
        "issues": issues,
        "warnings": warnings,
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"QC [{grade}] {video_path.name} ({payload['resolution']} @ {fps}fps, {duration}s, {payload['size_mb']} MB)")
        if audio_metrics:
            print(
                f"  Audio: I={audio_metrics.get('integrated_lufs')} LUFS, "
                f"TP={audio_metrics.get('true_peak_dbtp')} dBTP, "
                f"LRA={audio_metrics.get('lra_lu')} LU, max={audio_metrics.get('max_volume_db')} dB"
            )
        for w in warnings:
            print(f"  WARN: {w}")
        for e in issues:
            print(f"  FAIL: {e}")
        if cs_out:
            print(f"  Contact sheet: {cs_out}")
    return 0 if grade != "FAIL" else 1


def _extract_text_material_plain(raw_content: Any) -> str:
    if not isinstance(raw_content, str):
        return ""
    s = raw_content.strip()
    if s.startswith("{"):
        try:
            obj = json.loads(s)
            if isinstance(obj, dict) and isinstance(obj.get("text"), str):
                return obj["text"]
        except Exception:
            pass
    return s


_TITLE_FIELD_SEP_RE = re.compile(r"[\s|｜·•—\-/:：，,()（）【】]+")


def _leader_title_matches_exactly(txt: str, name: str, expected_title: str) -> bool:
    """Compare the full title field of a lower-third card against expected_title (rejects substring and split-line modifier bypasses)."""
    exp = expected_title.strip()
    if not exp:
        return True
    lines = [ln.strip() for ln in txt.splitlines() if ln.strip()]
    # Multi-line lower-third card: all non-name lines combined form the full title field
    if len(lines) >= 2:
        if name in lines:
            non_name_lines = [ln for ln in lines if ln != name]
        else:
            non_name_lines = [ln.replace(name, " ", 1).strip() if name in ln else ln for ln in lines]
            non_name_lines = [ln for ln in non_name_lines if ln]
        if not non_name_lines:
            return False
        joined_tight = "".join(non_name_lines).strip()
        joined_space = " ".join(non_name_lines).strip()
        return joined_tight == exp or joined_space == exp
    # Single-line card (e.g. "张三 副主任" or "副主任 张三" or "张三｜副主任")
    raw = lines[0] if lines else txt.strip()
    if name in raw:
        remainder = raw.replace(name, " ", 1).strip()
        cleaned = _TITLE_FIELD_SEP_RE.sub(" ", remainder).strip()
        if cleaned == exp:
            return True
        parts = [p for p in _TITLE_FIELD_SEP_RE.split(remainder) if p]
        if len(parts) == 1 and parts[0] == exp:
            return True
    return False


def cmd_check_leaders(args: argparse.Namespace) -> int:
    draft_dir = _resolve_draft_dir(args.draft, Path(args.root).expanduser())
    roster_path = Path(args.roster).expanduser().resolve()
    if not roster_path.exists():
        print(json.dumps({"ok": False, "error": f"Roster file not found: {roster_path}"}, ensure_ascii=False, indent=2))
        return 1

    loaded = json.loads(roster_path.read_text(encoding="utf-8-sig"))
    roster_raw = loaded.get("roster") if isinstance(loaded, dict) else loaded
    if not isinstance(roster_raw, list) or not roster_raw:
        print(json.dumps({"ok": False, "error": "Roster JSON has no 'roster' list."}, ensure_ascii=False, indent=2))
        return 1

    roster: list[dict[str, Any]] = []
    for idx, entry in enumerate(roster_raw):
        clips: list[str] = []
        if entry.get("clip"):
            clips.append(str(entry["clip"]).strip())
        for c in entry.get("clips") or []:
            if str(c).strip():
                clips.append(str(c).strip())
        roster.append(
            {
                "order": int(entry.get("order", idx + 1)),
                "name": str(entry.get("name") or "").strip(),
                "title": str(entry.get("title") or "").strip(),
                "clips": clips,
            }
        )
    roster.sort(key=lambda r: r["order"])

    ok_i, data_i, _ = _is_plaintext_json(draft_dir / "draft_info.json")
    ok_c, data_c, _ = _is_plaintext_json(draft_dir / "draft_content.json")
    data = data_i if ok_i else data_c
    if not isinstance(data, dict):
        print(json.dumps({"ok": False, "error": f"No readable plaintext draft JSON in {draft_dir}."}, ensure_ascii=False, indent=2))
        return 2

    materials = data.get("materials") or {}
    vid_by_id = {m.get("id"): m for m in (materials.get("videos") or []) if isinstance(m, dict) and m.get("id")}
    txt_by_id = {m.get("id"): _extract_text_material_plain(m.get("content")) for m in (materials.get("texts") or []) if isinstance(m, dict) and m.get("id")}

    appearances: list[tuple[int, dict[str, Any], str]] = []
    text_hits: list[tuple[int, str, str]] = []
    for tr in data.get("tracks") or []:
        t_type = tr.get("type")
        for seg in tr.get("segments") or []:
            trange = seg.get("target_timerange") or {}
            start_us = int(trange.get("start") or 0)
            mid = seg.get("material_id")
            if t_type == "video" and mid in vid_by_id:
                vpath = str(vid_by_id[mid].get("path") or "")
                vname = Path(vpath).name.lower()
                for r in roster:
                    if any(c.lower() in vname or c.lower() == Path(vpath).stem.lower() for c in r["clips"]):
                        appearances.append((start_us, r, Path(vpath).name))
                        break
            elif t_type == "text" and mid in txt_by_id:
                txt = txt_by_id[mid]
                if txt:
                    text_hits.append((start_us, tr.get("name") or "text", txt))

    appearances.sort(key=lambda x: x[0])
    violations: list[str] = []
    first_seen: dict[int, float] = {}
    max_order = -1
    max_info: tuple[int, dict[str, Any]] | None = None

    for start_us, ldr, fname in appearances:
        o = ldr["order"]
        if o not in first_seen:
            first_seen[o] = round(start_us / 1e6, 3)
        if o < max_order and max_info is not None:
            prev_us, prev_ldr = max_info
            violations.append(
                f"Order violation: #{o} {ldr['name']} ({fname}) at {start_us/1e6:.3f}s "
                f"appears AFTER #{prev_ldr['order']} {prev_ldr['name']} at {prev_us/1e6:.3f}s."
            )
        elif o > max_order:
            max_order = o
            max_info = (start_us, ldr)

    missing = [r for r in roster if r["order"] not in first_seen]
    if missing and not args.allow_missing:
        violations.append(
            "Missing leader(s) from video tracks: " + ", ".join(f"#{r['order']} {r['name']}({r['title']})" for r in missing)
        )

    title_matches: list[dict[str, Any]] = []
    for start_us, tname, txt in text_hits:
        for r in roster:
            if r["name"] in txt:
                has_exact = _leader_title_matches_exactly(txt, r["name"], r["title"])
                title_matches.append(
                    {"order": r["order"], "name": r["name"], "time_sec": round(start_us / 1e6, 3), "text": txt, "exact_title": has_exact}
                )
                if not has_exact and ("\n" in txt or len(txt) <= 45):
                    violations.append(
                        f"Title mismatch at {start_us/1e6:.3f}s: found {txt!r}, expected exact title {r['title']!r} for {r['name']}."
                    )

    payload = {
        "ok": len(violations) == 0,
        "draft_dir": str(draft_dir),
        "roster": str(roster_path),
        "roster_count": len(roster),
        "ordered_sequence": [
            {"order": r["order"], "name": r["name"], "title": r["title"], "first_sec": first_seen[r["order"]]}
            for r in roster
            if r["order"] in first_seen
        ],
        "title_cards_checked": title_matches,
        "violations": violations,
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"Leader Audit [{'PASS' if payload['ok'] else 'FAIL'}]: {draft_dir.name}")
        for item in payload["ordered_sequence"]:
            print(f"  #{item['order']} {item['name']} ({item['title']}) @ {item['first_sec']}s")
        for v in violations:
            print(f"  ERR: {v}")
    return 0 if payload["ok"] else 1


def _rgb_to_hex(rgb: Any) -> str:
    if not isinstance(rgb, (list, tuple)) or len(rgb) < 3:
        return ""
    try:
        vals = [int(round(max(0.0, min(1.0, float(c))) * 255)) for c in rgb[:3]]
        return "#{:02X}{:02X}{:02X}".format(*vals)
    except Exception:
        return ""


def _collect_known_word_art_names(draft_root: Path) -> dict[str, str]:
    names: dict[str, str] = {}
    if not draft_root.is_dir():
        return names
    for d in draft_root.iterdir():
        if not d.is_dir():
            continue
        dc = d / "draft_content.json"
        ok, data, _ = _is_plaintext_json(dc)
        if not ok or not isinstance(data, dict):
            continue
        for eff in data.get("materials", {}).get("effects", []) or []:
            if not isinstance(eff, dict) or eff.get("type") != "text_effect":
                continue
            eid = str(eff.get("effect_id") or eff.get("resource_id") or "").strip()
            nm = str(eff.get("name") or "").strip()
            if eid and nm and nm != eid and eid not in names:
                names[eid] = nm
    return names


def cmd_list_word_arts(args: argparse.Namespace) -> int:
    draft_root = Path(args.root).expanduser()
    user_data = _default_user_data_root(draft_root, args.user_data)
    artist_root = user_data / "Cache/artistEffect"
    known_names = _collect_known_word_art_names(draft_root)
    items: list[dict[str, Any]] = []

    if artist_root.is_dir():
        for eid_dir in sorted(artist_root.iterdir()):
            if not eid_dir.is_dir():
                continue
            eid = eid_dir.name
            candidates = [
                p for p in eid_dir.glob("*/effectStyle.json") if p.is_file()
            ]
            if not candidates:
                continue
            es_path = max(candidates, key=lambda p: p.stat().st_mtime)
            hash_dir = es_path.parent
            try:
                es_data = json.loads(es_path.read_text(encoding="utf-8"))
            except Exception:
                continue
            fill_content = (es_data.get("fill") or {}).get("content") or {}
            render_type = str(fill_content.get("render_type") or "solid")
            fill_hex = ""
            if render_type == "solid":
                fill_hex = _rgb_to_hex((fill_content.get("solid") or {}).get("color"))
            elif render_type == "gradient":
                g_colors = (fill_content.get("gradient") or {}).get("color") or []
                if g_colors:
                    fill_hex = "->".join(c for c in (_rgb_to_hex(x) for x in g_colors[:2]) if c)
            cover = hash_dir / "cover_icon.png"
            items.append({
                "effect_id": eid,
                "name": known_names.get(eid, ""),
                "render_type": render_type,
                "fill_color": fill_hex,
                "strokes": len(es_data.get("strokes") or []),
                "shadows": len(es_data.get("shadows") or []),
                "has_cover_icon": cover.is_file(),
                "cover_icon": str(cover) if cover.is_file() else "",
                "path": str(hash_dir),
                "mtime": round(es_path.stat().st_mtime, 1),
            })

    items.sort(key=lambda x: (-x["mtime"], x["effect_id"]))
    payload = {
        "ok": True,
        "user_data_root": str(user_data),
        "artist_effect_dir": str(artist_root),
        "count": len(items),
        "word_arts": items,
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"Found {len(items)} cached JianYing native word-art(s) in {artist_root}")
        for it in items:
            nm = f" ({it['name']})" if it["name"] else ""
            print(
                f"  - {it['effect_id']}{nm}: type={it['render_type']} "
                f"fill={it['fill_color'] or '-'} strokes={it['strokes']} shadows={it['shadows']}"
            )
    return 0


def cmd_list_music(args: argparse.Namespace) -> int:
    draft_root = Path(args.root).expanduser()
    user_data = _default_user_data_root(draft_root, args.user_data)
    music_root = user_data / "Cache/music"
    audio_exts = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"}
    meta_by_file: dict[str, dict[str, Any]] = {}

    cfg_path = music_root / "downLoadcfg"
    if cfg_path.is_file():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8", errors="replace"))
            for row in cfg.get("list") or []:
                if isinstance(row, dict) and row.get("path"):
                    meta_by_file[str(row["path"])] = row
        except Exception:
            pass

    ffprobe_bin = None
    if args.probe:
        try:
            ffprobe_bin = _find_binary("ffprobe")
        except FileNotFoundError:
            ffprobe_bin = None

    items: list[dict[str, Any]] = []
    if music_root.is_dir():
        for f in music_root.iterdir():
            if not f.is_file() or f.suffix.lower() not in audio_exts:
                continue
            row = meta_by_file.get(f.name, {})
            beat_file = music_root / f"{f.stem}.beat"
            entry: dict[str, Any] = {
                "filename": f.name,
                "path": str(f.resolve()),
                "resource_id": str(row.get("resourceId") or ""),
                "size_kb": round(f.stat().st_size / 1024.0, 1),
                "has_beat_file": beat_file.is_file(),
                "beat_path": str(beat_file.resolve()) if beat_file.is_file() else "",
                "mtime": round(f.stat().st_mtime, 1),
            }
            if ffprobe_bin:
                proc = subprocess.run(
                    [
                        ffprobe_bin,
                        "-v", "error",
                        "-show_entries", "format=duration:stream=sample_rate,channels",
                        "-of", "json",
                        str(f),
                    ],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
                if proc.returncode == 0:
                    try:
                        pr = json.loads(proc.stdout)
                        dur = pr.get("format", {}).get("duration")
                        if dur is not None:
                            entry["duration_sec"] = round(float(dur), 2)
                        streams = pr.get("streams") or []
                        if streams:
                            sr = streams[0].get("sample_rate")
                            if sr:
                                entry["sample_rate"] = int(sr)
                    except Exception:
                        pass
            items.append(entry)

    items.sort(key=lambda x: (-x["mtime"], x["filename"]))
    if args.limit > 0:
        items = items[: args.limit]
    payload = {
        "ok": True,
        "user_data_root": str(user_data),
        "music_cache_dir": str(music_root),
        "count": len(items),
        "tracks": items,
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"Found {len(items)} cached JianYing music track(s) in {music_root}")
        for it in items:
            dur = f" {it['duration_sec']}s" if "duration_sec" in it else ""
            beat = " [beat]" if it["has_beat_file"] else ""
            rid = f" id={it['resource_id']}" if it["resource_id"] else ""
            print(f"  - {it['filename']}{dur} ({it['size_kb']} KB){beat}{rid}")
    return 0


def _cache_records(music_root: Path) -> list[dict[str, str]]:
    cfg = _metadata_dict(music_root / "downLoadcfg")
    rows = cfg.get("list") or []
    if not isinstance(rows, list):
        return []
    results = []
    resolved_root = music_root.resolve()
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = _scalar_id(row.get("path"))
        rid = _first_id(row, ("resourceId", "materialId"))
        if not name or not rid or rid.startswith("beat#"):
            continue
        # Config paths must be names rooted in this cache, not arbitrary paths.
        if name != Path(name).name or "/" in name or chr(92) in name or ":" in name:
            continue
        path = music_root / name
        if path.suffix.lower() not in _AUDIO_EXTS or not path.is_file():
            continue
        resolved = path.resolve()
        if resolved.parent != resolved_root:
            continue
        results.append({"resource_id": rid, "filename": name, "path": str(resolved),
                        "title": _track_title(row)})
    return results


def cmd_resolve_music(args: argparse.Namespace) -> int:
    root = Path(args.root).expanduser()
    payload: dict[str, Any] = {"ok": False, "matches": []}
    try:
        draft_arg = args.draft_flag or args.draft
        draft_dir = _resolve_draft_dir(draft_arg, root) if draft_arg else None
        chosen_id = (args.material_id or "").strip()
        keyword = (args.name or "").strip().casefold()
        if not (draft_dir or chosen_id or keyword):
            raise ValueError("Supply a draft, --name, or --material-id. Refusing to guess from cache order.")
        standard_root = draft_dir.parent if draft_dir and draft_dir.parent.name == "com.lveditor.draft" else root
        music_root = _default_user_data_root(standard_root, args.user_data) / "Cache/music"
        records = _cache_records(music_root)
        payload["music_cache_dir"] = str(music_root)
        if not records:
            raise ValueError("No readable cache files with IDs in Cache/music/downLoadcfg.")
        if draft_dir:
            payload["draft_dir"] = str(draft_dir)
            sidecars = _read_sidecars(draft_dir)
            id_pairs = _attachment_id_map(sidecars)
            # Only use authoritative draft_info, or a plaintext-only work draft.
            # An encrypted saved draft can leave stale authored draft_content behind.
            info = draft_dir / "draft_info.json"
            source = "draft_info.json" if info.is_file() else "draft_content.json"
            stored = _metadata_dict(draft_dir / source)
            if stored:
                sidecars.append((source, stored))
            refs = _declared_sound_refs(sidecars)
        else:
            id_pairs = []
            refs = [{"material_id": "", "resource_id": row["resource_id"], "title": row["title"],
                     "path": "", "source": "downLoadcfg"} for row in records]

        def equivalents(value: str) -> set[str]:
            if not value:
                return set()
            result = {value}
            for pair in id_pairs:
                if value in pair.values():
                    result.update(pair.values())
            return result

        # A selected title may live in key_value while the ID bridge lives in
        # attachment_editing. Join names only through an identical or mapped ID.
        title_by_id: dict[str, set[str]] = {}
        for ref in refs:
            if ref["title"]:
                for id_value in equivalents(ref["material_id"]) | equivalents(ref["resource_id"]):
                    title_by_id.setdefault(id_value, set()).add(ref["title"])
        candidates: dict[str, dict[str, Any]] = {}
        # A material ID links through a declared resource ID (or an identical cache ID).
        # Titles can filter those results; they never resolve by cache mtime or proximity.
        for ref in refs:
            material_ids = equivalents(ref["material_id"])
            resource_ids = equivalents(ref["resource_id"])
            ids = resource_ids or material_ids
            if chosen_id and chosen_id not in material_ids | resource_ids:
                continue
            recorded_filename = ref["path"].replace(chr(92), "/").rsplit("/", 1)[-1]
            for row in records:
                if row["resource_id"] not in ids:
                    continue
                title_options = {ref["title"], row["title"]}
                for id_value in material_ids | resource_ids:
                    title_options.update(title_by_id.get(id_value, ()))
                title_options.discard("")
                if keyword and not any(keyword in title.casefold() for title in title_options):
                    continue
                title = ref["title"] or row["title"] or (
                    next(iter(title_options)) if len(title_options) == 1 else ""
                )
                match = candidates.setdefault(row["path"], {
                    **row, "title": title, "material_ids": [], "sources": [],
                })
                if ref["material_id"] and ref["material_id"] not in match["material_ids"]:
                    match["material_ids"].append(ref["material_id"])
                if ref["source"] not in match["sources"]:
                    match["sources"].append(ref["source"])
                if recorded_filename == row["filename"]:
                    match["exact_draft_filename"] = True
        matches = list(candidates.values())
        exact = [match for match in matches if match.get("exact_draft_filename")]
        if len(exact) == 1:
            # Exact paths break ties only between alternate downloads of the SAME track.
            if all(match["resource_id"] == exact[0]["resource_id"] for match in matches):
                matches = exact
        payload["matches"] = sorted(matches, key=lambda item: (item["resource_id"], item["filename"]))
        if len(matches) != 1:
            raise ValueError(
                "No deterministic match. Select the track in JianYing and provide its draft or exact material ID."
                if not matches else
                "Ambiguous cache matches. Specify an exact material ID or use a draft that records its exact cache filename."
            )
        payload["ok"] = True
        payload["track"] = matches[0]
    except (OSError, ValueError) as exc:
        payload["error"] = str(exc)
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    elif payload["ok"]:
        track = payload["track"]
        print(f"{track['path']} (resourceId={track['resource_id']}, source={', '.join(track['sources'])})")
    else:
        print(f"ERROR: {payload['error']}", file=sys.stderr)
    return 0 if payload["ok"] else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Cross-platform utilities for jianying-auto (macOS & Windows).")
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

    p_rm = sub.add_parser("remap-paths", help="Batch-remap absolute media paths across Mac/Windows/NAS.")
    p_rm.add_argument("draft", help="Source draft name or path.")
    p_rm.add_argument("--map", action="append", default=[], help="Prefix mapping SRC=DST (repeatable).")
    p_rm.add_argument("--target-os", choices=["auto", "windows", "posix"], default="auto")
    p_rm.add_argument("--output", help="Write remapped copy to a new draft directory (recommended).")
    p_rm.add_argument("--in-place", action="store_true", help="Modify draft JSON files in place (creates .bak by default).")
    p_rm.add_argument("--no-backup", action="store_true", help="Skip .bak files when using --in-place.")
    p_rm.add_argument("--check-exists", action="store_true", help="Check whether remapped paths exist on current host.")
    p_rm.add_argument("--force", action="store_true", help="Overwrite existing output dir or stale draft_info.json.")
    p_rm.add_argument("--json", action="store_true", help="Print JSON output.")
    p_rm.set_defaults(func=cmd_remap_paths)

    p_pk = sub.add_parser("pack-draft", help="Pack a draft + all referenced media into a portable self-contained folder.")
    p_pk.add_argument("draft", help="Plaintext source draft name or path; for encrypted drafts, pass a separate plaintext backup.")
    p_pk.add_argument("-o", "--output", required=True, help="Destination portable bundle directory.")
    p_pk.add_argument("--target-root", help="Absolute path where this bundle will live on the render machine (e.g. D:\\Render\\my_draft).")
    p_pk.add_argument("--target-os", choices=["auto", "windows", "posix"], default="auto")
    p_pk.add_argument("--mode", choices=["copy", "hardlink", "manifest-only"], default="copy")
    p_pk.add_argument("--slim", action="store_true", help="Skip heavy cache subdirectories when copying draft metadata.")
    p_pk.add_argument("--force", action="store_true", help="Overwrite existing output bundle directory.")
    p_pk.add_argument("--json", action="store_true", help="Print JSON output.")
    p_pk.set_defaults(func=cmd_pack_draft)

    p_qc = sub.add_parser("qc-mp4", help="Automated audiovisual QC on exported MP4 (black/freeze/silence/LUFS/peak).")
    p_qc.add_argument("video", help="Exported video file path.")
    p_qc.add_argument("--expected-duration", type=float, default=None, help="Assert expected duration in seconds.")
    p_qc.add_argument("--duration-tolerance", type=float, default=0.35, help="Allowed duration delta in seconds (default: 0.35).")
    p_qc.add_argument("--expected-res", help="Assert expected resolution, e.g. 1920x1080 or 3840x2160.")
    p_qc.add_argument("--expected-fps", type=float, default=None, help="Assert expected FPS, e.g. 30, 50, 60.")
    p_qc.add_argument("--black-min-sec", type=float, default=0.15, help="Minimum black duration to flag (default: 0.15s).")
    p_qc.add_argument("--freeze-min-sec", type=float, default=2.5, help="Minimum static frame duration to warn (default: 2.5s).")
    p_qc.add_argument("--skip-freeze", action="store_true", help="Skip freezedetect filter.")
    p_qc.add_argument("--silence-db", type=float, default=-45.0, help="Silence threshold in dB (default: -45).")
    p_qc.add_argument("--silence-min-sec", type=float, default=1.5, help="Minimum silence gap to warn (default: 1.5s).")
    p_qc.add_argument("--allow-silent-video", action="store_true", help="Do not warn if audio stream is absent.")
    p_qc.add_argument("--contact-sheet", help="Optional PNG path to also generate a visual QC contact sheet.")
    p_qc.add_argument("--cs-frames", type=int, default=12, help="Frames in QC contact sheet (default: 12).")
    p_qc.add_argument("--json", action="store_true", help="Print JSON output.")
    p_qc.set_defaults(func=cmd_qc_mp4)

    p_cl = sub.add_parser("check-leaders", help="Audit a plaintext draft against an official leaders.json protocol order & verbatim title roster.")
    p_cl.add_argument("draft", help="Draft name or path.")
    p_cl.add_argument("--roster", required=True, help="Path to leaders.json roster file.")
    p_cl.add_argument("--allow-missing", action="store_true", help="Do not fail if some roster leaders are absent.")
    p_cl.add_argument("--json", action="store_true", help="Print JSON output.")
    p_cl.set_defaults(func=cmd_check_leaders)

    p_wa = sub.add_parser("list-word-arts", help="List locally cached JianYing native word-arts (Cache/artistEffect) across macOS & Windows.")
    p_wa.add_argument("--user-data", help="Optional override for JianyingPro User Data directory.")
    p_wa.add_argument("--json", action="store_true", help="Print JSON output.")
    p_wa.set_defaults(func=cmd_list_word_arts)

    p_mu = sub.add_parser("list-music", help="List locally cached JianYing music library tracks (Cache/music) across macOS & Windows.")
    p_mu.add_argument("--user-data", help="Optional override for JianyingPro User Data directory.")
    p_mu.add_argument("--probe", action="store_true", help="Run ffprobe to include duration_sec and sample_rate.")
    p_mu.add_argument("--limit", type=int, default=50, help="Max tracks to return (0 = all, default: 50).")
    p_mu.add_argument("--json", action="store_true", help="Print JSON output.")
    p_mu.set_defaults(func=cmd_list_music)

    p_rmu = sub.add_parser("resolve-music", help="Resolve a selected music track from draft and cache IDs (never mtime).")
    music_draft = p_rmu.add_mutually_exclusive_group()
    music_draft.add_argument("draft", nargs="?", help="Optional draft name or absolute path.")
    music_draft.add_argument("--draft", dest="draft_flag", help="Optional draft name or absolute path.")
    p_rmu.add_argument("--name", help="Substring of a title recorded in trusted local metadata.")
    p_rmu.add_argument("--material-id", help="Exact material or resource ID.")
    p_rmu.add_argument("--user-data", help="Override JianYing User Data.")
    p_rmu.add_argument("--json", action="store_true", help="Print JSON.")
    p_rmu.set_defaults(func=cmd_resolve_music)

    return parser


def main() -> int:
    if IS_WIN and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
