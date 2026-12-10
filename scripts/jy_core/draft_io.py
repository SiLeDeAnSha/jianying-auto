"""Shared draft/plan JSON readers and reference scanners.

Keep the different CLI conventions intentional: strict UTF-8 file states,
BOM-tolerant metadata, and conservative recursive scans have different jobs.
"""
from __future__ import annotations

from collections.abc import Callable
import json
import os
from pathlib import Path
import re
from typing import Any


def read_json(path: Path, *, encoding: str = "utf-8-sig") -> Any:
    """Read JSON with the original BOM-tolerant draft metadata encoding."""
    return json.loads(path.read_text(encoding=encoding))


def read_plaintext_json(path: Path) -> tuple[bool, Any | None, str]:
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


def read_metadata_dict(path: Path) -> dict[str, Any]:
    try:
        obj = read_json(path)
    except (OSError, UnicodeError, ValueError, RecursionError):
        return {}
    return obj if isinstance(obj, dict) else {}


def is_opaque_draft_file(path: Path) -> bool:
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


def collect_media_paths(data: dict[str, Any]) -> list[tuple[str, str]]:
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


DRAFT_PLACEHOLDER_RE = re.compile(r"^##_draftpath_placeholder_[^#]+##[\\/]*")


def audit_json_state(path: Path) -> str:
    if not path.exists():
        return "missing"
    try:
        json.loads(path.read_bytes().decode("utf-8"))
        return "plaintext"
    except Exception:
        return "encrypted"


def extract_strings_from_obj(obj: Any, out: list[str]) -> None:
    if isinstance(obj, str):
        if obj.strip():
            out.append(obj.strip())
    elif isinstance(obj, dict):
        for v in obj.values():
            extract_strings_from_obj(v, out)
    elif isinstance(obj, list):
        for v in obj:
            extract_strings_from_obj(v, out)


def collect_draft_referenced_paths(
    draft_path: Path,
    *,
    scope_root: Path | None = None,
    extract_strings: Callable[[Any, list[str]], None] = extract_strings_from_obj,
    placeholder_pattern: re.Pattern[str] = DRAFT_PLACEHOLDER_RE,
) -> tuple[set[Path], bool]:
    """Collect resolved file/dir paths under scope_root (or draft_path) referenced by plaintext draft JSONs.

    Returns (known references, full timeline visibility). Never treat an older plaintext
    draft_content.json as proof of the current timeline while saved draft_info.json is opaque.
    An unreadable nested timeline likewise makes references incomplete.
    """
    draft_resolved = draft_path.resolve()
    scope_resolved = (scope_root or draft_path).resolve()
    json_candidates = [
        draft_path / "draft_content.json",
        draft_path / "draft_info.json",
        draft_path / "draft_meta_info.json",
    ]
    tl_root = draft_path / "Timelines"
    if tl_root.is_dir():
        for p in tl_root.rglob("*.json"):
            if p.name in ("draft_content.json", "draft_info.json"):
                json_candidates.append(p)

    can_inspect_primary = False
    has_opaque_timeline = False
    raw_strings: list[str] = []
    for jp in json_candidates:
        if not jp.exists() and not jp.is_symlink():
            continue
        is_timeline = jp.name in ("draft_content.json", "draft_info.json")
        try:
            data = read_json(jp)
            if not isinstance(data, dict):
                raise ValueError("draft JSON is not an object")
        except (OSError, UnicodeError, ValueError, RecursionError):
            has_opaque_timeline |= is_timeline
            continue
        if is_timeline and jp.parent == draft_path:
            can_inspect_primary = True
        extract_strings(data, raw_strings)

    referenced: set[Path] = set()
    for raw in raw_strings:
        cand_strs: list[str] = []
        if placeholder_pattern.match(raw):
            rel = placeholder_pattern.sub("", raw).replace("\\", "/")
            if rel:
                cand_strs.append(str(draft_resolved / rel))
        elif "/" in raw or "\\" in raw:
            cand_strs.append(raw)
        for cs in cand_strs:
            try:
                p = Path(cs)
                if not p.is_absolute():
                    p = draft_resolved / cs.replace("\\", "/")
                res = p.resolve()
                if res.is_relative_to(scope_resolved) and res.exists():
                    referenced.add(res)
            except Exception:
                continue
    return referenced, can_inspect_primary and not has_opaque_timeline


def is_path_referenced(target: Path, referenced: set[Path]) -> bool:
    try:
        res = target.resolve()
    except OSError:
        res = target
    for ref in referenced:
        if res == ref or res.is_relative_to(ref) or ref.is_relative_to(res):
            return True
    return False


def path_token(path: str) -> str:
    return os.path.normpath(path.replace("\\", "/")).replace("\\", "/").casefold()


def extract_selected_paths_from_draft(
    draft_or_plan: Path, *, path_tokenizer: Callable[[str], str] | None = None,
) -> set[str]:
    """Resolve only timeline-selected video paths, including declarative plan aliases."""
    data = read_json(draft_or_plan)
    normalize = path_token if path_tokenizer is None else path_tokenizer
    picked: set[str] = set()

    def _add(p_str: str, root: Path | None = None) -> None:
        if not p_str or p_str == "TODO_FILL_GAP":
            return
        if root is not None and not (Path(p_str).expanduser().is_absolute() or re.match(r"^[A-Za-z]:[/\\\\]", p_str)):
            p_str = str(root / p_str)
        picked.add(normalize(p_str))

    if isinstance(data.get("tracks"), list) and "materials" not in data:
        media = data.get("media") or {}
        root = Path(data["media_root"]).expanduser() if data.get("media_root") else None
        if root is not None and not root.is_absolute():
            root = draft_or_plan.parent / root
        for tr in data["tracks"]:
            if str(tr.get("type") or "").lower() == "video":
                for seg in tr.get("segments") or []:
                    src = str(seg.get("src") or "")
                    _add(str(media.get(src, src)), root)
        return picked

    used_mids = {str(seg["material_id"]) for tr in (data.get("tracks") or [])
                 if tr.get("type") == "video" for seg in (tr.get("segments") or []) if seg.get("material_id")}
    for v in (data.get("materials") or {}).get("videos") or []:
        if str(v.get("id") or "") in used_mids:
            _add(str(v.get("path") or v.get("material_name") or ""))
    return picked
