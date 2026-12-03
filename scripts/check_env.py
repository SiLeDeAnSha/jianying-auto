#!/usr/bin/env python3
"""Cross-platform (macOS + Windows) environment, UI smoke & draft disk-audit CLI for jianying-auto.

Usage:
  python scripts/check_env.py                  # Basic dependency & draft root check
  python scripts/check_env.py --ui-smoke       # Read-only smoke check against live JianYing Editor controls & VIP status
  python scripts/check_env.py --disk-audit     # Audit draft folder & stabilization/proxy cache disk usage
  python scripts/check_env.py --prune-cache all --confirm  # Safely delete regenerable cache folders only
"""
from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
from typing import Any

IS_WIN = sys.platform == "win32"

# Regenerable cache subdirectories inside a JianYing draft folder (NEVER touches draft JSONs or media/)
CACHE_SUBDIR_NAMES = {
    "resources",
    "common_attachment",
    "matting",
    "proxy",
    "cache",
    "tmp",
    "temp",
    "video_stabilize",
    "adjust_mask",
}
PROTECTED_NAMES = {
    "draft_content.json",
    "draft_info.json",
    "draft_meta_info.json",
    "draft_agency_config.json",
    "pack_manifest.json",
    "media",
}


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
        for c in (
            Path(local_app) / "JianyingPro/Apps/JianyingPro.exe",
            Path(local_app) / "JianyingPro/JianyingPro.exe",
            Path("C:/Program Files/JianyingPro/JianyingPro.exe"),
        ):
            if c.exists():
                return str(c)
        return None
    mac_app = Path("/Applications/VideoFusion-macOS.app")
    return str(mac_app) if mac_app.exists() else None


def _dir_size_bytes(path: Path) -> int:
    total = 0
    if not path.exists():
        return 0
    if path.is_file():
        return path.stat().st_size
    for root, _, files in os.walk(path):
        for fn in files:
            fp = Path(root) / fn
            try:
                total += fp.stat().st_size
            except OSError:
                pass
    return total


def _json_state(path: Path) -> str:
    if not path.exists():
        return "missing"
    try:
        json.loads(path.read_bytes().decode("utf-8"))
        return "plaintext"
    except Exception:
        return "encrypted"


def run_disk_audit(draft_dir: Path, *, prune_target: str | None = None, confirm: bool = False) -> dict[str, Any]:
    if not draft_dir.is_dir():
        return {"ok": False, "error": f"Draft root does not exist: {draft_dir}"}

    entries: list[dict[str, Any]] = []
    total_bytes = 0
    total_cache_bytes = 0
    pruned_items: list[dict[str, Any]] = []
    freed_bytes = 0

    for child in sorted(draft_dir.iterdir()):
        if not child.is_dir() or child.name.startswith("."):
            continue
        size_b = _dir_size_bytes(child)
        cache_dirs: list[tuple[Path, int]] = []
        for sub in child.iterdir():
            if sub.is_dir() and sub.name.lower() in CACHE_SUBDIR_NAMES and sub.name.lower() not in PROTECTED_NAMES:
                cb = _dir_size_bytes(sub)
                if cb > 0:
                    cache_dirs.append((sub, cb))
        cache_b = sum(cb for _, cb in cache_dirs)
        total_bytes += size_b
        total_cache_bytes += cache_b

        if prune_target and (prune_target.lower() == "all" or prune_target.lower() in child.name.lower()):
            for cdir, cb in cache_dirs:
                action = "deleted" if confirm else "dry_run_would_delete"
                if confirm:
                    shutil.rmtree(cdir, ignore_errors=True)
                    freed_bytes += cb
                pruned_items.append(
                    {
                        "draft": child.name,
                        "path": str(cdir),
                        "size_mb": round(cb / (1024 * 1024), 2),
                        "action": action,
                    }
                )

        mtime = datetime.fromtimestamp(child.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
        entries.append(
            {
                "name": child.name,
                "total_mb": round(size_b / (1024 * 1024), 2),
                "cache_mb": round(cache_b / (1024 * 1024), 2),
                "cache_subdirs": [f"{p.name}({round(b/(1024*1024),1)}MB)" for p, b in cache_dirs],
                "draft_info": _json_state(child / "draft_info.json"),
                "draft_content": _json_state(child / "draft_content.json"),
                "modified": mtime,
            }
        )

    entries.sort(key=lambda e: -e["total_mb"])
    return {
        "ok": True,
        "draft_root": str(draft_dir),
        "draft_count": len(entries),
        "total_gb": round(total_bytes / (1024 ** 3), 3),
        "total_cache_gb": round(total_cache_bytes / (1024 ** 3), 3),
        "drafts": entries,
        "prune_target": prune_target,
        "prune_confirmed": bool(confirm),
        "pruned_items": pruned_items,
        "freed_mb": round(freed_bytes / (1024 * 1024), 2),
    }


def run_ui_smoke() -> dict[str, Any]:
    ui_script = Path(__file__).resolve().parent / "jianying_ui.py"
    if not ui_script.exists():
        return {"ok": False, "error": f"jianying_ui.py not found at {ui_script}"}

    sub_env = {**os.environ, "PYTHONUTF8": "1"}
    proc = subprocess.run(
        [sys.executable, str(ui_script), "inspect-ui", "--region", "all"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=sub_env,
    )
    if proc.returncode != 0 or not (proc.stdout or "").strip():
        return {"ok": False, "error": f"inspect-ui failed: {(proc.stdout or proc.stderr or '').strip()}"}
    insp = json.loads(proc.stdout)

    vip_proc = subprocess.run(
        [sys.executable, str(ui_script), "check-vip"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=sub_env,
    )
    vip_info = json.loads(vip_proc.stdout) if (vip_proc.returncode == 0 and (vip_proc.stdout or "").strip()) else {"ok": False}

    stage = insp.get("stage")
    if not insp.get("pid") or stage != "editor":
        return {
            "ok": False,
            "running": bool(insp.get("pid")),
            "stage": stage,
            "vip": vip_info,
            "error": f"Open any draft in JianYing Editor to run full UI smoke check (current stage={stage!r}).",
        }

    # Flatten all observed labels/texts for anchor verification
    blob = json.dumps(insp, ensure_ascii=False)
    if IS_WIN and insp.get("engine") == "winrt_ocr":
        anchors = {
            "top_export_or_menu": ("导出", "菜单"),
            "right_panel_tabs": ("画面", "音频", "调节", "调整"),
            "timeline_or_player": ("时间线", "播放器", "00:00"),
        }
    else:
        anchors = {
            "top_resource_tabs": ("root_音频", "root_素材", "root_文本"),
            "right_panel_tabs": ("video_screen", "video_audio", "video_adjust", "right_panel"),
            "timeline_progress": ("currentProgress|", "totalProgress|"),
            "timeline_segments": ("MTLSVideoP:", "MTLSAudioP:", "MTLSTextP:"),
        }

    passed: list[str] = []
    missing: list[str] = []
    for name, tokens in anchors.items():
        if any(tok in blob for tok in tokens):
            passed.append(name)
        else:
            missing.append(f"{name} (expected one of {tokens})")

    return {
        "ok": len(missing) == 0,
        "platform": platform.system(),
        "stage": stage,
        "engine": insp.get("engine", "ax_tree"),
        "passed_anchors": passed,
        "missing_anchors": missing,
        "vip_status": vip_info.get("vip_status"),
        "vip_evidence": vip_info.get("evidence"),
    }


def main() -> int:
    if IS_WIN and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="Environment, UI smoke & draft disk-audit CLI for jianying-auto.")
    parser.add_argument("--root", default=str(_default_draft_dir()), help="Override JianYing draft root directory.")
    parser.add_argument("--ui-smoke", action="store_true", help="Run read-only anchor smoke check against live JianYing Editor (no clicks).")
    parser.add_argument("--disk-audit", action="store_true", help="Audit draft folder & regenerable cache disk usage.")
    parser.add_argument("--prune-cache", metavar="TARGET", help="Dry-run (or delete with --confirm) regenerable cache subdirs for 'all' or draft substring.")
    parser.add_argument("--confirm", action="store_true", help="Actually delete cache subdirs when used with --prune-cache.")
    parser.add_argument("--json", action="store_true", help="Emit structured JSON output.")
    args = parser.parse_args()

    draft_dir = Path(args.root).expanduser()

    if args.ui_smoke or args.disk_audit or args.prune_cache:
        out: dict[str, Any] = {"ok": True}
        if args.ui_smoke:
            sm = run_ui_smoke()
            out["ui_smoke"] = sm
            if not sm.get("ok"):
                out["ok"] = False
        if args.disk_audit or args.prune_cache:
            da = run_disk_audit(draft_dir, prune_target=args.prune_cache, confirm=args.confirm)
            out["disk_audit"] = da
            if not da.get("ok"):
                out["ok"] = False

        if args.json:
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0 if out["ok"] else 1

        if "ui_smoke" in out:
            sm = out["ui_smoke"]
            print(f"UI Smoke [{'PASS' if sm.get('ok') else 'FAIL'}] ({sm.get('platform', platform.system())}, engine={sm.get('engine', '-')})")
            print(f"  Passed anchors ({len(sm.get('passed_anchors', []))}): {', '.join(sm.get('passed_anchors', []))}")
            if sm.get("missing_anchors"):
                print(f"  MISSING anchors: {sm['missing_anchors']}")
            if sm.get("error"):
                print(f"  ERR: {sm['error']}")
            print(f"  VIP status: {sm.get('vip_status')} {sm.get('vip_evidence') or ''}")
        if "disk_audit" in out:
            da = out["disk_audit"]
            print(f"Disk Audit: {da.get('draft_root')} ({da.get('draft_count', 0)} drafts, Total={da.get('total_gb', 0)} GB, Cache={da.get('total_cache_gb', 0)} GB)")
            for d in (da.get("drafts") or [])[:15]:
                c_str = ", ".join(d["cache_subdirs"]) if d["cache_subdirs"] else "none"
                print(f"  - {d['name']}: {d['total_mb']:.1f} MB (cache {d['cache_mb']:.1f} MB: {c_str}) [{d['draft_info']}] {d['modified']}")
            if da.get("pruned_items"):
                mode_lbl = "DELETED" if da["prune_confirmed"] else "DRY-RUN (add --confirm to delete)"
                print(f"  Prune [{mode_lbl}]: {len(da['pruned_items'])} cache dir(s), freed={da['freed_mb']} MB")
        return 0 if out["ok"] else 1

    # Default basic environment check
    import pyJianYingDraft as draft
    from pymediainfo import MediaInfo

    cua_bin = shutil.which("cua-driver") or shutil.which("cua-driver.exe")
    if not cua_bin and IS_WIN:
        local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData/Local")
        cand = Path(local_app) / "Programs/Cua/cua-driver/bin/cua-driver.exe"
        if cand.exists():
            cua_bin = str(cand)

    info: dict[str, Any] = {
        "platform": f"{platform.system()} {platform.release()} ({platform.machine()})",
        "python": f"{sys.executable} ({sys.version.split()[0]})",
        "pyJianYingDraft": f"{draft.__file__} (ISWIN={draft.ISWIN})",
        "pymediainfo_can_parse": MediaInfo.can_parse(),
        "ffmpeg": shutil.which("ffmpeg"),
        "ffprobe": shutil.which("ffprobe"),
        "cua_driver": cua_bin,
        "jianying_app": _find_jianying_app(),
        "draft_dir_exists": draft_dir.is_dir(),
        "draft_dir": str(draft_dir),
    }
    if draft_dir.is_dir():
        folder = draft.DraftFolder(str(draft_dir))
        info["drafts"] = folder.list_drafts()

    if args.json:
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0

    print(f"Platform: {info['platform']}")
    print(f"Python: {info['python']}")
    print(f"pyJianYingDraft: {info['pyJianYingDraft']}")
    print(f"pymediainfo can_parse: {info['pymediainfo_can_parse']}")
    print(f"ffmpeg: {info['ffmpeg']}")
    print(f"ffprobe: {info['ffprobe']}")
    print(f"cua-driver: {info['cua_driver']}")
    if IS_WIN:
        try:
            import uiautomation  # type: ignore  # noqa: F401
            print("uiautomation: installed (pyJianYingDraft JianyingController ready)")
        except ImportError:
            print("uiautomation: not installed (optional; install via pip install uiautomation)")
    print(f"JianYing app: {info['jianying_app'] or 'NOT FOUND'}")
    print(f"Draft dir exists: {info['draft_dir_exists']} -> {info['draft_dir']}")
    if "drafts" in info:
        print(f"Detected drafts ({len(info['drafts'])}): {info['drafts']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
