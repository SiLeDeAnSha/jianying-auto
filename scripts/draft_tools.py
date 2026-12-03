#!/usr/bin/env python3
"""Cross-platform utility CLI for jianying-auto (macOS & Windows JianyingPro + pyJianYingDraft).

Subcommands:
  sync-info    Copy draft_content.json -> draft_info.json safely (refuses encrypted targets).
  validate     Static sanity check on a draft folder (JSON, tracks, duration, media paths, overlaps).
  inspect      List drafts in the JianyingPro drafts directory or inspect one draft summary.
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
            warnings.append(
                "draft_info.json is absent (normal on Windows JianyingPro 5.x/6.x which reads draft_content.json directly; "
                "run sync-info if your version uses draft_info.json)."
            )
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
        if not p.is_absolute() and not re.match(r"^[A-Za-z]:[\\/]", raw_path) and not raw_path.startswith("\\\\"):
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

    if args.output:
        dst_dir = Path(args.output).expanduser().resolve()
        if dst_dir.exists() and not args.force:
            print(f"ERROR: output draft directory already exists: {dst_dir} (pass --force to overwrite).", file=sys.stderr)
            return 1
        if dst_dir.exists():
            shutil.rmtree(dst_dir)
        shutil.copytree(src_dir, dst_dir)
    elif args.in_place:
        dst_dir = src_dir
    else:
        print("ERROR: specify either --output <new_draft_dir> (recommended) or --in-place.", file=sys.stderr)
        return 1

    def mapper(p: str) -> tuple[str, bool]:
        return _apply_path_rules(p, rules, args.target_os)

    updated_files: list[str] = []
    all_remapped: list[dict[str, str]] = []
    all_unmapped: set[str] = set()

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
        if args.in_place and not args.no_backup:
            shutil.copy2(fp, fp.with_suffix(".json.bak"))
        res = _rewrite_draft_json_paths(data, mapper)
        fp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        updated_files.append(fname)
        all_remapped.extend(res["remapped"])
        all_unmapped.update(res["unmapped"])

    if not updated_files:
        print(f"ERROR: no plaintext draft_content.json / draft_info.json found in {dst_dir}.", file=sys.stderr)
        return 1

    # Sync draft_content -> draft_info if draft_info was missing or encrypted-stale
    c_path = dst_dir / "draft_content.json"
    i_path = dst_dir / "draft_info.json"
    if c_path.exists() and "draft_info.json" not in updated_files and (not i_path.exists() or args.force):
        shutil.copy2(c_path, i_path)
        updated_files.append("draft_info.json(synced)")

    meta_hits = _rewrite_meta_info_paths(dst_dir / "draft_meta_info.json", mapper)

    missing_on_host: list[str] = []
    if args.check_exists:
        for item in all_remapped:
            if not Path(item["to"]).exists():
                missing_on_host.append(item["to"])

    payload = {
        "ok": len(missing_on_host) == 0,
        "source_draft": str(src_dir),
        "target_draft": str(dst_dir),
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
        print(f"OK: remapped {len(all_remapped)} path reference(s) -> {dst_dir}")
        print(f"  Updated files: {', '.join(updated_files)} (meta_info hits: {meta_hits})")
        if all_unmapped:
            print(f"  WARN: {len(all_unmapped)} path(s) did not match any --map prefix.")
        if missing_on_host:
            print(f"  ERR:  {len(set(missing_on_host))} remapped path(s) not found on current host.")
    return 0 if payload["ok"] else 1


def cmd_pack_draft(args: argparse.Namespace) -> int:
    src_dir = _resolve_draft_dir(args.draft, Path(args.root).expanduser())
    out_dir = Path(args.output).expanduser().resolve()
    if out_dir.exists():
        if not args.force:
            print(f"ERROR: output bundle already exists: {out_dir} (pass --force to overwrite).", file=sys.stderr)
            return 1
        shutil.rmtree(out_dir)

    # Read primary plaintext JSON
    ok_c, data_c, state_c = _is_plaintext_json(src_dir / "draft_content.json")
    ok_i, data_i, state_i = _is_plaintext_json(src_dir / "draft_info.json")
    base_data = data_c if ok_c else data_i
    if not isinstance(base_data, dict):
        print(
            f"ERROR: no plaintext draft JSON to pack (content={state_c}, info={state_i}). "
            "Use the pre-UI unencrypted backup draft.",
            file=sys.stderr,
        )
        return 2

    out_dir.mkdir(parents=True, exist_ok=True)
    # Copy draft metadata/config files (excluding huge caches/tmp)
    skip_dirs = {"Timelines", "Resources", "common_attachment", "matting"} if args.slim else set()
    for child in src_dir.iterdir():
        if child.name.startswith(".") or child.name in skip_dirs:
            continue
        dst_child = out_dir / child.name
        if child.is_dir():
            shutil.copytree(child, dst_child)
        else:
            shutil.copy2(child, dst_child)

    media_dir = out_dir / "media"
    media_dir.mkdir(parents=True, exist_ok=True)

    target_root = args.target_root.strip() if args.target_root else str(out_dir)
    eff_os = args.target_os
    if eff_os == "auto":
        eff_os = "windows" if _looks_windows_path(target_root) else "posix"
    sep = "\\" if eff_os == "windows" else "/"
    target_media_root = f"{_format_target_path(target_root, eff_os).rstrip('\\/')}{sep}media"

    # Deduplicate all referenced media files and copy/hardlink into bundle/media/
    unique_paths = sorted({p for _, p in _collect_media_paths(base_data)})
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

    for fname in ("draft_content.json", "draft_info.json"):
        fp = out_dir / fname
        ok, data, _ = _is_plaintext_json(fp)
        if ok and isinstance(data, dict):
            _rewrite_draft_json_paths(data, mapper)
            fp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    # Guarantee both draft_content.json and draft_info.json exist in plaintext inside bundle
    if (out_dir / "draft_content.json").exists() and not _is_plaintext_json(out_dir / "draft_info.json")[0]:
        shutil.copy2(out_dir / "draft_content.json", out_dir / "draft_info.json")
    elif (out_dir / "draft_info.json").exists() and not _is_plaintext_json(out_dir / "draft_content.json")[0]:
        shutil.copy2(out_dir / "draft_info.json", out_dir / "draft_content.json")

    _rewrite_meta_info_paths(out_dir / "draft_meta_info.json", mapper)

    manifest = {
        "ok": len(missing_sources) == 0,
        "source_draft": str(src_dir),
        "bundle_dir": str(out_dir),
        "target_root": target_root,
        "target_os": eff_os,
        "mode": args.mode,
        "media_count": len(manifest_media),
        "total_media_mb": round(copied_bytes / (1024 * 1024), 2),
        "missing_sources": missing_sources,
        "media": manifest_media,
    }
    (out_dir / "pack_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    if args.json:
        print(json.dumps(manifest, ensure_ascii=False, indent=2))
    else:
        print(f"OK: packed portable draft -> {out_dir}")
        print(f"  Media files: {len(manifest_media)} ({manifest['total_media_mb']} MB, mode={args.mode})")
        print(f"  Target root: {target_root} ({eff_os})")
        if missing_sources:
            print(f"  ERR: {len(missing_sources)} missing source file(s): {missing_sources[:5]}")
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
    freeze_events: list[dict[str, float]] = []
    if v_s:
        vf_parts = [f"blackdetect=d={args.black_min_sec}:pix_th=0.10"]
        if not args.skip_freeze:
            vf_parts.append(f"freezedetect=n=-60dB:d={args.freeze_min_sec}")
        v_proc = subprocess.run(
            [ffmpeg_bin, "-v", "info", "-i", str(video_path), "-an", "-vf", ",".join(vf_parts), "-f", "null", "-"],
            capture_output=True,
            text=True,
        )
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

    for b in black_events:
        # Brief fade-in/out at very start (0.0s) or very end (<0.5s) is a warning; mid-video black is FAIL
        is_edge = (b["start_sec"] <= 0.05 or b["end_sec"] >= duration - 0.1) and b["duration_sec"] <= 0.6
        msg = f"Black frames {b['start_sec']}s–{b['end_sec']}s ({b['duration_sec']}s)"
        if is_edge:
            warnings.append(f"Edge {msg}")
        else:
            issues.append(msg)

    for fr in freeze_events:
        warnings.append(f"Static/frozen frame {fr['start_sec']}s–{fr['end_sec']}s ({fr['duration_sec']}s)")

    # 3. Single-pass FFmpeg audio QC: silencedetect + ebur128 + volumedetect
    silence_events: list[dict[str, float]] = []
    audio_metrics: dict[str, Any] = {}
    if a_s:
        af = f"silencedetect=n={args.silence_db}dB:d={args.silence_min_sec},ebur128=peak=true,volumedetect"
        a_proc = subprocess.run(
            [ffmpeg_bin, "-v", "info", "-i", str(video_path), "-vn", "-af", af, "-f", "null", "-"],
            capture_output=True,
            text=True,
        )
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
                has_exact = r["title"] in txt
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
    p_pk.add_argument("draft", help="Source draft name or path.")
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
