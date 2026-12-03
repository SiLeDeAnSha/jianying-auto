#!/usr/bin/env python3
"""Minimal verification script for pyJianYingDraft + JianyingPro draft directory."""
from pathlib import Path
import shutil
import sys

import pyJianYingDraft as draft
from pymediainfo import MediaInfo

DRAFT_DIR = Path.home() / "Movies/JianyingPro/User Data/Projects/com.lveditor.draft"


def main() -> int:
    print(f"Python: {sys.executable} ({sys.version.split()[0]})")
    print(f"pyJianYingDraft: {draft.__file__}")
    print(f"ISWIN: {draft.ISWIN}")
    print(f"pymediainfo can_parse: {MediaInfo.can_parse()}")
    print(f"ffmpeg: {shutil.which('ffmpeg')}")
    print(f"Draft dir exists: {DRAFT_DIR.is_dir()} -> {DRAFT_DIR}")

    if DRAFT_DIR.is_dir():
        folder = draft.DraftFolder(str(DRAFT_DIR))
        drafts = folder.list_drafts()
        print(f"Detected drafts ({len(drafts)}): {drafts}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
