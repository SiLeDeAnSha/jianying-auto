#!/usr/bin/env python3
"""Cross-platform (macOS + Windows) environment, UI smoke & draft disk-audit CLI for jianying-auto.

Usage:
  python scripts/check_env.py                  # Basic dependency & draft root check
  python scripts/check_env.py --ui-smoke       # Read-only smoke check against live JianYing Editor controls
  python scripts/check_env.py --disk-audit     # Audit draft folder & stabilization/proxy cache disk usage
  python scripts/check_env.py --prune-cache all --confirm  # Safely delete regenerable cache folders only
"""
from __future__ import annotations

import argparse
import ctypes
from datetime import datetime
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
from typing import Any

if __package__:
    from .jy_core import draft_io as _draft_io, media_env
else:
    from jy_core import draft_io as _draft_io, media_env

IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"

PROFILE_TIERS: dict[str, dict[str, Any]] = {
    "lite": {
        "label": "低配省电档 (Lite)",
        "screener_workers": 1,
        "screener_ffmpeg_concurrency": 1,
        "screener_ffmpeg_threads": 2,
        "screener_fps": 0.5,
        "screener_max_height": 360,
        "screener_low_priority": True,
        "screener_sample_long_clip_sec": 90,
        "draft_default_res": "1080p",
        "draft_default_fps": 30,
        "allow_ui_automation": False,
        "prefer_static_review_html": True,
        "suggest_pack_draft_for_export": True,
    },
    "standard": {
        "label": "均衡标准档 (Standard)",
        "screener_workers": 3,
        "screener_ffmpeg_concurrency": 2,
        "screener_ffmpeg_threads": 4,
        "screener_fps": 1.0,
        "screener_max_height": 480,
        "screener_low_priority": False,
        "screener_sample_long_clip_sec": 0,
        "draft_default_res": "1080p",
        "draft_default_fps": 30,
        "allow_ui_automation": True,
        "prefer_static_review_html": False,
        "suggest_pack_draft_for_export": False,
    },
    "performance": {
        "label": "满血高配档 (Performance)",
        "screener_workers": 6,
        "screener_ffmpeg_concurrency": 2,
        "screener_ffmpeg_threads": 0,
        "screener_fps": 2.0,
        "screener_max_height": 480,
        "screener_low_priority": False,
        "screener_sample_long_clip_sec": 0,
        "draft_default_res": "source",
        "draft_default_fps": 0,
        "allow_ui_automation": True,
        "prefer_static_review_html": False,
        "suggest_pack_draft_for_export": False,
    },
}


def _profile_path(explicit: str | None = None) -> Path:
    return media_env.profile_path(explicit)


def _detect_ram_gb() -> float | None:
    return media_env.detect_ram_gb(is_mac=IS_MAC, is_win=IS_WIN, check_output=subprocess.check_output)


def _detect_gpus() -> tuple[list[str], bool]:
    return media_env.detect_gpus(is_mac=IS_MAC, is_win=IS_WIN, run=subprocess.run, check_output=subprocess.check_output)


def _detect_ffmpeg_hwaccels() -> list[str]:
    ff = media_env.find_path_binary("ffmpeg", is_mac=IS_MAC, mac_fallbacks=media_env.mac_jianying_binary_paths("ffmpeg"))
    return media_env.probe_ffmpeg_hwaccels(ff, run=subprocess.run)


def probe_hardware(draft_dir: Path | None = None) -> dict[str, Any]:
    cores = os.cpu_count() or 2
    ram_gb = _detect_ram_gb()
    arch = platform.machine()
    apple_silicon = bool(IS_MAC and arch.lower() in ("arm64", "aarch64"))
    gpu_names, has_discrete_gpu = _detect_gpus()
    hwaccels = _detect_ffmpeg_hwaccels()
    probe_root = draft_dir if (draft_dir and draft_dir.exists()) else Path.home()
    try:
        disk_free_gb = round(shutil.disk_usage(probe_root).free / (1024 ** 3), 1)
    except Exception:
        disk_free_gb = None
    cua_bin = shutil.which("cua-driver") or shutil.which("cua-driver.exe")
    return {
        "os": platform.system(),
        "os_release": platform.release(),
        "arch": arch,
        "cpu_cores_logical": cores,
        "ram_gb": ram_gb,
        "apple_silicon": apple_silicon,
        "gpu_names": gpu_names,
        "has_discrete_gpu": has_discrete_gpu,
        "ffmpeg_hwaccels": hwaccels,
        "disk_free_gb": disk_free_gb,
        "cua_driver_installed": bool(cua_bin),
    }


def recommend_profile(hw: dict[str, Any]) -> tuple[str, list[str]]:
    return media_env.recommend_profile(hw)


def load_saved_profile(profile_path: Path | None = None) -> dict[str, Any] | None:
    p = profile_path or _profile_path()
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("profile") in PROFILE_TIERS:
            return data
    except Exception:
        pass
    return None


def save_machine_profile(
    tier: str,
    hw: dict[str, Any],
    recommended_tier: str,
    reasons: list[str],
    *,
    auto_selected: bool = True,
    profile_path: Path | None = None,
) -> dict[str, Any]:
    if tier not in PROFILE_TIERS:
        raise ValueError(f"Unknown profile tier {tier!r}; choose from {sorted(PROFILE_TIERS.keys())}")
    p = profile_path or _profile_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "version": 1,
        "profile": tier,
        "recommended_profile": recommended_tier,
        "auto_selected": bool(auto_selected),
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "hardware": hw,
        "settings": dict(PROFILE_TIERS[tier]),
        "reasons": reasons,
    }
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload

# Subdirectories inside a JianYing draft folder that may contain regenerable cache;
# A candidate cache can contain draft-referenced audio/stickers/resources.
# Never delete from any candidate unless all sibling and nested timelines are inspectable.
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


_json_state = _draft_io.audit_json_state


_DRAFT_PLACEHOLDER_RE = _draft_io.DRAFT_PLACEHOLDER_RE


_extract_strings_from_obj = _draft_io.extract_strings_from_obj


def _collect_draft_referenced_paths(
    draft_path: Path,
    *,
    scope_root: Path | None = None,
) -> tuple[set[Path], bool]:
    return _draft_io.collect_draft_referenced_paths(
        draft_path, scope_root=scope_root, extract_strings=_extract_strings_from_obj,
        placeholder_pattern=_DRAFT_PLACEHOLDER_RE,
    )


_is_path_referenced = _draft_io.is_path_referenced


def _prune_cache_subdir(
    cdir: Path,
    referenced: set[Path],
    *,
    can_inspect_refs: bool,
    confirm: bool,
) -> dict[str, Any]:
    """Prune unreferenced files inside cdir while preserving draft-referenced assets and reporting delete errors."""
    total_b = _dir_size_bytes(cdir)
    if not can_inspect_refs:
        return {
            "path": str(cdir),
            "size_mb": round(total_b / (1024 * 1024), 2),
            "freed_bytes": 0,
            "action": "skipped_encrypted_draft_refs_unknown",
            "preserved_referenced_files": [],
            "failed_deletes": [],
        }

    to_delete_files: list[tuple[Path, int]] = []
    preserved_files: list[str] = []
    for root, _, files in os.walk(cdir):
        for fn in files:
            fp = Path(root) / fn
            if _is_path_referenced(fp, referenced):
                preserved_files.append(str(fp))
            else:
                try:
                    sz = fp.stat().st_size
                except OSError:
                    sz = 0
                to_delete_files.append((fp, sz))

    if not to_delete_files and preserved_files:
        return {
            "path": str(cdir),
            "size_mb": round(total_b / (1024 * 1024), 2),
            "freed_bytes": 0,
            "action": "preserved_all_referenced",
            "preserved_referenced_files": sorted(preserved_files),
            "failed_deletes": [],
        }

    if not confirm:
        would_free = sum(sz for _, sz in to_delete_files)
        return {
            "path": str(cdir),
            "size_mb": round(would_free / (1024 * 1024), 2),
            "freed_bytes": 0,
            "action": "dry_run_would_prune_unreferenced" if preserved_files else "dry_run_would_delete",
            "preserved_referenced_files": sorted(preserved_files),
            "failed_deletes": [],
        }

    freed = 0
    failed_deletes: list[dict[str, str]] = []
    for fp, sz in to_delete_files:
        try:
            fp.unlink()
            freed += sz
        except OSError as exc:
            failed_deletes.append({"path": str(fp), "error": str(exc)})

    # Remove empty subdirectories bottom-up (never remove cdir if preserved files or failed deletes remain)
    for root, dirs, files in os.walk(cdir, topdown=False):
        rpath = Path(root)
        if _is_path_referenced(rpath, referenced):
            continue
        try:
            if not any(rpath.iterdir()):
                rpath.rmdir()
        except OSError as exc:
            failed_deletes.append({"path": str(rpath), "error": str(exc)})

    if failed_deletes:
        action = "partial_delete_with_errors" if freed > 0 else "delete_failed"
    elif preserved_files:
        action = "pruned_unreferenced_only"
    else:
        action = "deleted"

    return {
        "path": str(cdir),
        "size_mb": round(freed / (1024 * 1024), 2),
        "freed_bytes": freed,
        "action": action,
        "preserved_referenced_files": sorted(preserved_files),
        "failed_deletes": failed_deletes,
    }


def run_disk_audit(draft_dir: Path, *, prune_target: str | None = None, confirm: bool = False) -> dict[str, Any]:
    if not draft_dir.is_dir():
        return {"ok": False, "error": f"Draft root does not exist: {draft_dir}"}

    entries: list[dict[str, Any]] = []
    total_bytes = 0
    total_cache_bytes = 0
    pruned_items: list[dict[str, Any]] = []
    all_failed_deletes: list[dict[str, str]] = []
    freed_bytes = 0

    # Pre-scan ALL drafts under draft_dir so pruning one draft NEVER deletes files referenced by sibling drafts
    all_children = [c for c in sorted(draft_dir.iterdir()) if c.is_dir() and not c.name.startswith(".")]
    global_referenced: set[Path] = set()
    draft_can_inspect: dict[str, bool] = {}
    if prune_target:
        for other in all_children:
            refs, can_inspect = _collect_draft_referenced_paths(other, scope_root=draft_dir)
            global_referenced.update(refs)
            draft_can_inspect[other.name] = can_inspect

    for child in all_children:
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
            # Sibling drafts can reference each other's Resources. If any timeline
            # is opaque, known references are incomplete for the whole draft root.
            can_inspect_refs = bool(draft_can_inspect) and all(draft_can_inspect.values())
            for cdir, _cb in cache_dirs:
                res = _prune_cache_subdir(
                    cdir,
                    global_referenced,
                    can_inspect_refs=can_inspect_refs,
                    confirm=confirm,
                )
                freed_bytes += int(res["freed_bytes"])
                all_failed_deletes.extend(res["failed_deletes"])
                pruned_items.append({"draft": child.name, **{k: v for k, v in res.items() if k != "freed_bytes"}})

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
        "ok": len(all_failed_deletes) == 0,
        "draft_root": str(draft_dir),
        "draft_count": len(entries),
        "total_gb": round(total_bytes / (1024 ** 3), 3),
        "total_cache_gb": round(total_cache_bytes / (1024 ** 3), 3),
        "drafts": entries,
        "prune_target": prune_target,
        "prune_confirmed": bool(confirm),
        "pruned_items": pruned_items,
        "drafts_with_unknown_references": sorted(name for name, complete in draft_can_inspect.items() if not complete),
        "failed_deletes": all_failed_deletes,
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

    stage = insp.get("stage")
    if not insp.get("pid") or stage != "editor":
        return {
            "ok": False,
            "running": bool(insp.get("pid")),
            "stage": stage,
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
    }


def main() -> int:
    if IS_WIN and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="Environment, UI smoke & draft disk-audit CLI for jianying-auto.")
    parser.add_argument("--root", default=str(_default_draft_dir()), help="Override JianYing draft root directory.")
    parser.add_argument("--profile-path", help="Override machine profile JSON path (default: ~/.jianying-auto/profile.json).")
    parser.add_argument("--probe-hardware", action="store_true", help="Inspect CPU/RAM/GPU/FFmpeg hwaccels and recommend a performance tier (read-only).")
    parser.add_argument("--init-wizard", action="store_true", help="Run first-run hardware wizard and save performance profile to ~/.jianying-auto/profile.json.")
    parser.add_argument("--set-profile", choices=["auto", "lite", "standard", "performance"], help="Non-interactive profile choice for --init-wizard.")
    parser.add_argument("--ui-smoke", action="store_true", help="Run read-only anchor smoke check against live JianYing Editor (no clicks).")
    parser.add_argument("--disk-audit", action="store_true", help="Audit draft folder & regenerable cache disk usage.")
    parser.add_argument("--prune-cache", metavar="TARGET", help="Dry-run (or delete with --confirm) regenerable cache subdirs for 'all' or draft substring.")
    parser.add_argument("--confirm", action="store_true", help="Actually delete cache subdirs when used with --prune-cache.")
    parser.add_argument("--json", action="store_true", help="Emit structured JSON output.")
    args = parser.parse_args()

    draft_dir = Path(args.root).expanduser()
    prof_path = _profile_path(args.profile_path)

    if args.probe_hardware or args.init_wizard:
        hw = probe_hardware(draft_dir)
        rec_tier, reasons = recommend_profile(hw)
        saved = load_saved_profile(prof_path)
        env_override = os.environ.get("JIANYING_AUTO_PROFILE", "").strip().lower()
        if args.init_wizard:
            if args.set_profile:
                chosen = rec_tier if args.set_profile == "auto" else args.set_profile
                auto_sel = args.set_profile == "auto"
            elif sys.stdin.isatty() and not args.json:
                print("=== jianying-auto 首次运行硬件向导 ===")
                print(f"  系统: {hw['os']} ({hw['arch']}) | CPU: {hw['cpu_cores_logical']} 核 | 内存: {hw['ram_gb']} GB")
                print(f"  显卡: {', '.join(hw['gpu_names']) or '未检出'} | 独显: {hw['has_discrete_gpu']} | Apple Silicon: {hw['apple_silicon']}")
                print(f"  FFmpeg 硬解: {', '.join(hw['ffmpeg_hwaccels']) or '无'}")
                print(f"  推荐档位: {rec_tier} ({PROFILE_TIERS[rec_tier]['label']}) — {'; '.join(reasons)}")
                raw_choice = input("选择档位 [直接回车采纳推荐 / 1=lite低配 / 2=standard均衡 / 3=performance高配]: ").strip().lower()
                choice_map = {"": rec_tier, "1": "lite", "2": "standard", "3": "performance", "lite": "lite", "standard": "standard", "performance": "performance"}
                chosen = choice_map.get(raw_choice, rec_tier)
                auto_sel = raw_choice == ""
            else:
                chosen = rec_tier
                auto_sel = True
            saved = save_machine_profile(
                chosen,
                hw,
                rec_tier,
                reasons,
                auto_selected=auto_sel,
                profile_path=prof_path,
            )
            payload: dict[str, Any] = {
                "ok": True,
                "profile_initialized": True,
                "profile_path": str(prof_path),
                "active_profile": env_override if env_override in PROFILE_TIERS else saved["profile"],
                "env_override": env_override or None,
                "recommended_profile": rec_tier,
                "reasons": reasons,
                "hardware": hw,
                "settings": saved["settings"],
                "saved_profile": saved,
            }
        else:
            active_tier = (
                env_override
                if env_override in PROFILE_TIERS
                else (saved["profile"] if saved else rec_tier)
            )
            payload = {
                "ok": True,
                "profile_initialized": bool(saved is not None or env_override in PROFILE_TIERS),
                "profile_path": str(prof_path),
                "active_profile": active_tier,
                "env_override": env_override or None,
                "recommended_profile": rec_tier,
                "reasons": reasons,
                "hardware": hw,
                "settings": dict(PROFILE_TIERS[active_tier]),
                "saved_profile": saved,
            }
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            st_lbl = "已初始化" if payload["profile_initialized"] else "未初始化（建议运行 --init-wizard）"
            print(f"Hardware Profile [{st_lbl}]: active={payload['active_profile']} ({PROFILE_TIERS[payload['active_profile']]['label']}), recommended={rec_tier}")
            print(f"  CPU={hw['cpu_cores_logical']}c | RAM={hw['ram_gb']}GB | GPU={', '.join(hw['gpu_names']) or '-'} | hwaccels={', '.join(hw['ffmpeg_hwaccels']) or 'none'}")
            print(f"  Reasons: {'; '.join(reasons)}")
            print(f"  Profile file: {prof_path}")
        return 0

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
        if "disk_audit" in out:
            da = out["disk_audit"]
            print(f"Disk Audit: {da.get('draft_root')} ({da.get('draft_count', 0)} drafts, Total={da.get('total_gb', 0)} GB, Cache={da.get('total_cache_gb', 0)} GB)")
            for d in (da.get("drafts") or [])[:15]:
                c_str = ", ".join(d["cache_subdirs"]) if d["cache_subdirs"] else "none"
                print(f"  - {d['name']}: {d['total_mb']:.1f} MB (cache {d['cache_mb']:.1f} MB: {c_str}) [{d['draft_info']}] {d['modified']}")
            if da.get("pruned_items"):
                mode_lbl = "CONFIRMED" if da["prune_confirmed"] else "DRY-RUN (add --confirm to delete)"
                print(f"  Prune [{mode_lbl}]: {len(da['pruned_items'])} cache dir(s), freed={da['freed_mb']} MB")
                if da["drafts_with_unknown_references"]:
                    print("  Cache removal skipped: opaque/incomplete references in "
                          + ", ".join(da["drafts_with_unknown_references"]))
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

    script_path = Path(__file__).resolve()
    skill_dir = script_path.parent.parent
    try:
        pyjd_ver = importlib.metadata.version("pyJianYingDraft")
    except Exception:
        pyjd_ver = "unknown"

    saved_prof = load_saved_profile(prof_path)
    env_prof = os.environ.get("JIANYING_AUTO_PROFILE", "").strip().lower()
    active_prof = env_prof if env_prof in PROFILE_TIERS else (saved_prof["profile"] if saved_prof else None)

    info: dict[str, Any] = {
        "platform": f"{platform.system()} {platform.release()} ({platform.machine()})",
        "loaded_script": str(script_path),
        "skill_dir": str(skill_dir),
        "python": f"{sys.executable} ({sys.version.split()[0]})",
        "pyJianYingDraft_version": pyjd_ver,
        "pyJianYingDraft": f"{draft.__file__} (ISWIN={draft.ISWIN})",
        "pymediainfo_can_parse": MediaInfo.can_parse(),
        "ffmpeg": media_env.find_path_binary("ffmpeg"),
        "ffprobe": media_env.find_path_binary("ffprobe"),
        "cua_driver": cua_bin,
        "jianying_app": _find_jianying_app(),
        "draft_dir_exists": draft_dir.is_dir(),
        "draft_dir": str(draft_dir),
        "profile_initialized": bool(active_prof is not None),
        "profile": active_prof or "uninitialized",
        "profile_path": str(prof_path),
    }
    if draft_dir.is_dir():
        folder = draft.DraftFolder(str(draft_dir))
        info["drafts"] = folder.list_drafts()

    if args.json:
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0

    print(f"Platform: {info['platform']}")
    print(f"Skill dir: {info['skill_dir']}")
    print(f"Loaded script: {info['loaded_script']}")
    print(f"Python: {info['python']}")
    print(f"pyJianYingDraft: v{info['pyJianYingDraft_version']} -> {info['pyJianYingDraft']}")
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
    print(f"Machine profile: {info['profile']} (initialized={info['profile_initialized']}, path={info['profile_path']})")
    print(f"Draft dir exists: {info['draft_dir_exists']} -> {info['draft_dir']}")
    if "drafts" in info:
        print(f"Detected drafts ({len(info['drafts'])}): {info['drafts']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
