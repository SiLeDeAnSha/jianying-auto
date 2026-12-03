#!/usr/bin/env python3
"""Cross-platform (macOS + Windows) environment verification for jianying-auto."""
from __future__ import annotations

import os
from pathlib import Path
import platform
import shutil
import sys

import pyJianYingDraft as draft
from pymediainfo import MediaInfo

IS_WIN = sys.platform == "win32"


def _default_draft_dir() -> Path:
    if os.environ.get("JIANYING_DRAFT_ROOT"):
        return Path(os.environ["JIANYING_DRAFT_ROOT"]).expanduser()
    if IS_WIN:
        local_app = os.environ.get("LOCALAPPDATA")
        base = Path(local_app) if local_app else (Path.home() / "AppData/Local")
        return base / "JianyingPro/User Data/Projects/com.lveditor.draft"
    return Path.home() / "Movies/JianyingPro/User Data/Projects/com.lveditor.draft"


def _find_jianying_app() -> str | None:
    if os.environ.get("JIANYING_APP") and Path(os.environ["JIANYING_APP"]).exists():
        return os.environ["JIANYING_APP"]
    if IS_WIN:
        local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData/Local")
        cands = [
            Path(local_app) / "JianyingPro/Apps/JianyingPro.exe",
            Path(local_app) / "JianyingPro/JianyingPro.exe",
            Path("C:/Program Files/JianyingPro/JianyingPro.exe"),
        ]
        for c in cands:
            if c.exists():
                return str(c)
        return None
    mac_app = Path("/Applications/VideoFusion-macOS.app")
    return str(mac_app) if mac_app.exists() else None


def main() -> int:
    draft_dir = _default_draft_dir()
    print(f"Platform: {platform.system()} {platform.release()} ({platform.machine()})")
    print(f"Python: {sys.executable} ({sys.version.split()[0]})")
    print(f"pyJianYingDraft: {draft.__file__} (ISWIN={draft.ISWIN})")
    print(f"pymediainfo can_parse: {MediaInfo.can_parse()}")
    print(f"ffmpeg: {shutil.which('ffmpeg')}")
    print(f"ffprobe: {shutil.which('ffprobe')}")
    cua_bin = shutil.which("cua-driver") or shutil.which("cua-driver.exe")
    if not cua_bin and IS_WIN:
        local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData/Local")
        cand = Path(local_app) / "Programs/Cua/cua-driver/bin/cua-driver.exe"
        if cand.exists():
            cua_bin = str(cand)
    print(f"cua-driver: {cua_bin}")
    if IS_WIN:
        try:
            import uiautomation  # type: ignore  # noqa: F401
            print("uiautomation: installed (pyJianYingDraft JianyingController ready)")
        except ImportError:
            print("uiautomation: not installed (optional; install via pip install uiautomation)")
    print(f"JianYing app: {_find_jianying_app() or 'NOT FOUND'}")
    print(f"Draft dir exists: {draft_dir.is_dir()} -> {draft_dir}")

    if draft_dir.is_dir():
        folder = draft.DraftFolder(str(draft_dir))
        drafts = folder.list_drafts()
        print(f"Detected drafts ({len(drafts)}): {drafts}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
