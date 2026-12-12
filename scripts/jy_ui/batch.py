"""Declarative batch execution engine, atomic checkpoints, draft identity guards, and CLI entrypoint."""
from __future__ import annotations

import argparse
import csv
import ctypes
import hashlib
import io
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

from . import core
from .core import (
    FocusYieldedError,
    UIError,
    _clear_focus_pause_lock,
    _emit,
    check_focus_guard,
    cmd_restart,
    cmd_status,
    cua_call,
)
from .timeline import (
    TimelineSafetyError,
    _detect_editor_draft_identity,
    _verify_timeline_length,
    cmd_hide,
    cmd_open,
    cmd_preview_frames,
    cmd_seek,
    cmd_show,
    cmd_stop,
    cmd_zoom_fit,
)
from .export import (
    FPS_LABELS,
    RES_LABELS,
    cmd_export,
)
from .inspector import (
    cmd_add_resource,
    cmd_auto_captions,
    cmd_inspect_ui,
    cmd_set_param,
    cmd_stabilize,
    cmd_toggle_panel,
)


BATCH_ALLOWED_OPS = frozenset({
    "restart",
    "open",
    "zoom-fit",
    "seek",
    "stabilize",
    "toggle-panel",
    "set-param",
    "add-resource",
    "preview-frames",
    "export",
    "sleep",
})

def _join_csv_arg(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, (list, tuple)):
        parts = [str(x).strip() for x in val if str(x).strip()]
        return ",".join(parts) if parts else None
    s = str(val).strip()
    return s if s else None

def _validate_batch_spec(spec: dict[str, Any]) -> list[dict[str, Any]]:
    if not isinstance(spec, dict):
        raise UIError("Batch spec root must be a JSON object.")
    raw_ops = spec.get("ops")
    if not isinstance(raw_ops, list) or not raw_ops:
        raise UIError("Batch spec must contain a non-empty 'ops' list.")

    normalized: list[dict[str, Any]] = []
    top_draft = spec.get("draft")
    if top_draft and str(raw_ops[0].get("op") or "").strip().lower() not in ("open", "restart"):
        normalized.append({"op": "open", "draft": str(top_draft), "wait": float(spec.get("wait", 25.0)), "_auto": True})

    for idx, item in enumerate(raw_ops):
        if not isinstance(item, dict):
            raise UIError(f"ops[{idx}] must be a JSON object.")
        op = str(item.get("op") or "").strip().lower()
        if op not in BATCH_ALLOWED_OPS:
            raise UIError(f"ops[{idx}]: unsupported op {op!r}; allowed: {sorted(BATCH_ALLOWED_OPS)}")
        if op == "open" and not item.get("draft"):
            raise UIError(f"ops[{idx}] (open): missing required field 'draft'.")
        if op == "toggle-panel" and not item.get("group"):
            raise UIError(f"ops[{idx}] (toggle-panel): missing required field 'group'.")
        if op == "set-param" and item.get("value") is None:
            raise UIError(f"ops[{idx}] (set-param): missing required field 'value'.")
        if op == "add-resource" and not item.get("tab"):
            raise UIError(f"ops[{idx}] (add-resource): missing required field 'tab'.")
        if op == "preview-frames" and not (item.get("output") or item.get("out")):
            raise UIError(f"ops[{idx}] (preview-frames): missing required field 'output' (or 'out').")
        if op == "sleep":
            sec = float(item.get("seconds", 0.0))
            if sec < 0.0 or sec > 30.0:
                raise UIError(f"ops[{idx}] (sleep): 'seconds' must be in [0, 30], got {sec}.")
        normalized.append(dict(item, op=op))
    return normalized

def _batch_step_label(idx: int, step: dict[str, Any]) -> str:
    op = step["op"]
    detail = (
        step.get("draft")
        or step.get("group")
        or step.get("label")
        or step.get("name")
        or step.get("output")
        or step.get("out")
        or step.get("to")
        or step.get("clip")
        or _join_csv_arg(step.get("clips"))
        or ""
    )
    return f"#{idx}:{op}({detail})" if detail else f"#{idx}:{op}"

def _write_checkpoint_atomic(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)

def _verify_batch_resume_draft_identity(
    expected_draft: str | None,
    saved_identity: dict[str, Any] | None,
) -> dict[str, Any]:
    """Fail-closed check that active Editor draft matches checkpoint before executing any resumed write op."""
    live = _detect_editor_draft_identity()
    live_name = (live.get("draft_name") or "").strip() or None
    exp_name = (expected_draft or (saved_identity or {}).get("draft_name") or "").strip() or None

    if exp_name and live_name and live_name != exp_name:
        raise UIError(
            f"Batch resume aborted (draft mismatch): checkpoint belongs to draft {exp_name!r}, "
            f"but JianYing Editor currently has {live_name!r} open. No write operations were sent."
        )

    saved_clips = list((saved_identity or {}).get("timeline_clips") or [])
    live_clips = list(live.get("timeline_clips") or [])
    saved_tc = (saved_identity or {}).get("total_tc")
    live_tc = live.get("total_tc")

    # Reject any timeline divergence (even when two drafts share some common clips)
    if saved_clips and live_clips and set(saved_clips) != set(live_clips):
        raise UIError(
            f"Batch resume aborted (timeline clip set mismatch for {exp_name or 'checkpoint'}): "
            f"saved clips {saved_clips[:5]} != active editor clips {live_clips[:5]}. "
            "No write operations were sent."
        )
    if saved_tc and live_tc and saved_tc != live_tc:
        raise UIError(
            f"Batch resume aborted (timeline duration mismatch for {exp_name or 'checkpoint'}): "
            f"saved total_tc={saved_tc!r} != live total_tc={live_tc!r}. "
            "No write operations were sent."
        )

    # When editor does not expose draft_name, require strict exact match on BOTH clip set AND total_tc
    if exp_name and not live_name:
        if not (saved_clips and live_clips and set(saved_clips) == set(live_clips) and saved_tc and live_tc and saved_tc == live_tc):
            raise UIError(
                f"Batch resume aborted: could not strictly verify active Editor is draft {exp_name!r} "
                f"(live_name=None, saved_clips={len(saved_clips)}, live_clips={len(live_clips)}, "
                f"saved_tc={saved_tc!r}, live_tc={live_tc!r}). Re-open {exp_name!r} or run without --resume."
            )
    return live

def _require_batch_identity(expected: str | None, *, pid: int | None = None) -> dict[str, Any]:
    """Never substitute a requested name for unreadable live editor evidence."""
    try:
        identity = _detect_editor_draft_identity(pid=pid, include_fingerprint=True)
    except FocusYieldedError:
        raise
    except Exception as exc:
        raise TimelineSafetyError(f"Cannot verify active draft: {exc}") from exc
    name = str(identity.get("draft_name") or "").strip()
    if not name or identity.get("draft_name_verified") is False or (expected and name != expected):
        raise TimelineSafetyError(f"Cannot verify draft identity: expected {expected!r}, observed {name!r}.")
    return identity


def _standalone_export(step: dict[str, Any]) -> bool:
    # This backend opens its own named draft and does not use a CUA editor session.
    if step["op"] != "export" or not step.get("draft"):
        return False
    backend = str(step.get("backend", "auto")).lower().strip()
    return backend == "pyjianying" or (
        backend == "auto" and core.IS_WIN and not (Path(core.CUA_BIN).exists() or shutil.which(core.CUA_BIN))
    )


def _dispatch_batch_step(step: dict[str, Any], default_wait: float = 25.0) -> dict[str, Any]:
    op = step["op"]
    if op == "sleep":
        sec = float(step.get("seconds", 0.5))
        if core.FOCUS_GUARD and core._FG_ACTIVATED_ONCE:
            check_focus_guard(stage="batch_sleep")
        time.sleep(sec)
        return {"ok": True, "op": "sleep", "seconds": sec}

    wait = float(step.get("wait", default_wait))
    sink: list[dict[str, Any]] = []
    prev_sink = core._EMIT_SINK
    core._EMIT_SINK = sink
    step_rc = 0
    before = None
    # Opening/restarting changes the editor; resource insertion and speed can change length intentionally.
    # Windows OCR-only builds do not expose a reliable totalProgress label.
    panel = str(step.get("panel", "")).lower()
    guard = op in ("stabilize", "toggle-panel") or (
        op == "set-param" and panel not in ("speed", "video_speed", "变速")
    )
    try:
        if guard and not core.IS_WIN:
            try:
                before = _detect_editor_draft_identity()
            except FocusYieldedError:
                raise
            except Exception as exc:
                raise TimelineSafetyError("Could not verify timeline before the inspector step.") from exc
            if not before.get("total_tc"):
                raise TimelineSafetyError("Could not read timeline duration before the inspector step.")
        if op == "restart":
            step_rc = cmd_restart(argparse.Namespace(wait=wait))
        elif op == "open":
            step_rc = cmd_open(argparse.Namespace(draft=str(step["draft"]), wait=wait))
        elif op == "zoom-fit":
            step_rc = cmd_zoom_fit(argparse.Namespace(draft=step.get("draft"), wait=wait))
        elif op == "seek":
            step_rc = cmd_seek(argparse.Namespace(
                to=str(step["to"]) if step.get("to") is not None else None,
                clip=step.get("clip"),
                edge=str(step.get("edge", "start")),
                offset=float(step.get("offset", 0.0)),
                fps=float(step.get("fps", 30.0)),
                draft=step.get("draft"),
                wait=wait,
            ))
        elif op == "stabilize":
            step_rc = cmd_stabilize(argparse.Namespace(
                draft=step.get("draft"),
                clip=step.get("clip"),
                clips=_join_csv_arg(step.get("clips")),
                exclude=_join_csv_arg(step.get("exclude")),
                index=int(step.get("index", 0)),
                state=str(step.get("state", "on")),
                level=step.get("level"),
                wait=wait,
            ))
        elif op == "toggle-panel":
            step_rc = cmd_toggle_panel(argparse.Namespace(
                group=str(step["group"]),
                panel=str(step.get("panel", "screen")),
                clip=step.get("clip"),
                clips=_join_csv_arg(step.get("clips")),
                exclude=_join_csv_arg(step.get("exclude")),
                index=int(step.get("index", 0)),
                tab=str(step.get("tab", "base")),
                state=str(step.get("state", "on")),
                selector=step.get("selector"),
                option=step.get("option"),
                draft=step.get("draft"),
                wait=wait,
            ))
        elif op == "set-param":
            step_rc = cmd_set_param(argparse.Namespace(
                panel=str(step.get("panel", "screen")),
                tab=step.get("tab"),
                label=step.get("label"),
                slot=int(step.get("slot", 0)),
                value=str(step["value"]),
                verify=bool(step.get("verify", True)),
                clip=step.get("clip"),
                clips=_join_csv_arg(step.get("clips")),
                exclude=_join_csv_arg(step.get("exclude")),
                index=int(step.get("index", 0)),
                draft=step.get("draft"),
                wait=wait,
            ))
        elif op == "add-resource":
            step_rc = cmd_add_resource(argparse.Namespace(
                tab=str(step["tab"]),
                category=step.get("category"),
                search=step.get("search"),
                name=step.get("name"),
                index=int(step.get("index", 0)),
                at=str(step["at"]) if step.get("at") is not None else None,
                at_clip=step.get("at_clip"),
                edge=str(step.get("edge", "start")),
                offset=float(step.get("offset", 0.0)),
                fps=float(step.get("fps", 30.0)),
                draft=step.get("draft"),
                wait=wait,
            ))
        elif op == "preview-frames":
            step_rc = cmd_preview_frames(argparse.Namespace(
                output=str(step.get("output") or step.get("out")),
                times=_join_csv_arg(step.get("times")),
                count=int(step.get("count", 8)),
                duration=float(step.get("duration", 0.0)),
                fps=float(step.get("fps", 30.0)),
                cols=int(step.get("cols", 4)),
                tile_width=int(step.get("tile_width", 480)),
                settle=float(step.get("settle", 0.35)),
                full_window=bool(step.get("full_window", False)),
                crop_x=float(step.get("crop_x", 0.315)),
                crop_y=float(step.get("crop_y", 0.065)),
                crop_w=float(step.get("crop_w", 0.415)),
                crop_h=float(step.get("crop_h", 0.44)),
                keep_frames_dir=step.get("keep_frames_dir"),
                no_labels=bool(step.get("no_labels", False)),
                no_auto_trim=bool(step.get("no_auto_trim", False)),
                draft=step.get("draft"),
                wait=wait,
            ))
        elif op == "export":
            step_rc = cmd_export(argparse.Namespace(
                draft=step.get("draft"),
                backend=str(step.get("backend", "auto")),
                res=step.get("res"),
                fps=str(step["fps"]) if step.get("fps") is not None else None,
                output_dir=step.get("output_dir"),
                dry_run=bool(step.get("dry_run", False)),
                keep_open=bool(step.get("keep_open", False)),
                wait=wait,
                timeout=float(step.get("timeout", 600.0)),
                close_after=bool(step.get("close_after", False)),
                quit_after=bool(step.get("quit_after", False)),
            ))
        else:
            raise UIError(f"Unsupported batch op: {op!r}")
        if before:
            _verify_timeline_length(before, _detect_editor_draft_identity())
    except FocusYieldedError:
        raise
    except TimelineSafetyError:
        raise
    except Exception:
        if before:
            try:
                after = _detect_editor_draft_identity()
            except Exception as exc:
                raise TimelineSafetyError("Could not verify timeline after a failed inspector step; stopped.") from exc
            _verify_timeline_length(before, after)
        raise
    finally:
        core._EMIT_SINK = prev_sink

    if not sink:
        raise UIError(f"Batch step {op!r} produced no verifiable result payload (exit={step_rc}).")
    res = sink[-1]
    if step_rc != 0 or not isinstance(res, dict) or res.get("ok") is not True:
        err_msg = (res.get("error") if isinstance(res, dict) else None) or f"Batch step {op!r} failed (exit={step_rc})."
        raise UIError(str(err_msg))
    return res

def cmd_batch(args: argparse.Namespace) -> int:
    ops_path = Path(args.ops).expanduser().resolve()
    if not ops_path.exists():
        raise UIError(f"Batch ops file not found: {ops_path}")
    try:
        spec = json.loads(ops_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise UIError(f"Invalid JSON in batch ops file {ops_path}: {exc}") from exc

    steps = _validate_batch_spec(spec)
    ops_hash = hashlib.sha256(json.dumps(steps, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]
    ckpt_path = Path(args.checkpoint).expanduser().resolve() if args.checkpoint else ops_path.with_suffix(".checkpoint.json")

    if args.dry_run:
        return _emit(
            {
                "ok": True,
                "dry_run": True,
                "ops_file": str(ops_path),
                "ops_hash": ops_hash,
                "checkpoint_file": str(ckpt_path),
                "step_count": len(steps),
                "steps": [_batch_step_label(i, s) for i, s in enumerate(steps)],
            }
        )

    completed_indices: set[int] = set()
    step_results: list[dict[str, Any]] = []
    expected_draft: str | None = str(spec["draft"]).strip() if spec.get("draft") else None
    draft_identity: dict[str, Any] | None = None
    resumed_from_ckpt = False

    if args.resume and ckpt_path.exists():
        ckpt = json.loads(ckpt_path.read_text(encoding="utf-8"))
        if ckpt.get("timeline_safety_stop"):
            raise TimelineSafetyError(
                "This batch stopped on timeline safety. Inspect the draft and use a fresh batch/checkpoint."
            )
        if ckpt.get("ops_hash") != ops_hash:
            raise UIError(
                f"Checkpoint {ckpt_path} ops_hash mismatch ({ckpt.get('ops_hash')} != {ops_hash}); "
                "re-run without --resume or pass a fresh --checkpoint path."
            )
        completed_indices = {int(i) for i in (ckpt.get("completed_indices") or [])}
        step_results = list(ckpt.get("results") or [])
        if ckpt.get("expected_draft"):
            expected_draft = str(ckpt["expected_draft"])
        if isinstance(ckpt.get("draft_identity"), dict):
            draft_identity = ckpt["draft_identity"]
        resumed_from_ckpt = len(completed_indices) > 0

    default_wait = float(spec.get("wait", 25.0))
    all_labels = [_batch_step_label(i, s) for i, s in enumerate(steps)]
    failed_steps: list[dict[str, Any]] = []
    resume_identity_verified = False

    def _save_ckpt(*, paused_at: str | None = None, failed_at: str | None = None, safety_stop: bool = False) -> None:
        payload: dict[str, Any] = {
            "ops_file": str(ops_path),
            "ops_hash": ops_hash,
            "expected_draft": expected_draft,
            "draft_identity": draft_identity,
            "completed_indices": sorted(completed_indices),
            "results": step_results,
            "updated_at": time.time(),
        }
        if paused_at:
            payload["paused_at"] = paused_at
        if failed_at:
            payload["failed_at"] = failed_at
        if safety_stop:
            payload["timeline_safety_stop"] = True
        _write_checkpoint_atomic(ckpt_path, payload)

    for idx, step in enumerate(steps):
        if idx in completed_indices:
            continue
        label = all_labels[idx]
        done_labels = [all_labels[i] for i in sorted(completed_indices)]
        rem_labels = [all_labels[i] for i in range(idx, len(steps)) if i not in completed_indices]

        # On --resume, verify active Editor draft identity BEFORE sending any write/mutating op
        if resumed_from_ckpt and not resume_identity_verified and step["op"] not in ("open", "restart", "sleep"):
            if expected_draft or draft_identity:
                _verify_batch_resume_draft_identity(expected_draft, draft_identity)
            resume_identity_verified = True

        try:
            # A step-local draft would otherwise open and edit in a single call,
            # leaving no chance to verify the actual editor between those operations.
            action = step
            standalone = _standalone_export(step)
            if step["op"] not in ("open", "restart", "sleep") and not standalone:
                if step.get("draft"):
                    expected_draft = str(step["draft"]).strip()
                    opened = _dispatch_batch_step(
                        {"op": "open", "draft": expected_draft, "wait": step.get("wait", default_wait)},
                        default_wait=default_wait,
                    )
                    draft_identity = _require_batch_identity(expected_draft, pid=opened.get("pid"))
                    action = dict(step, draft=None)
                elif step["op"] not in ("seek", "zoom-fit"):
                    # A sleep, manual editor switch or restart can invalidate an earlier check.
                    draft_identity = _require_batch_identity(expected_draft)
                    expected_draft = draft_identity["draft_name"]
            res = _dispatch_batch_step(action, default_wait=default_wait)
            if step["op"] == "open":
                expected_draft = str(step["draft"]).strip()
                draft_identity = _require_batch_identity(expected_draft, pid=res.get("pid"))
                resume_identity_verified = True
            elif step["op"] == "restart" or standalone:
                if standalone:
                    expected_draft = str(step["draft"]).strip()
                draft_identity = None
                resume_identity_verified = False
            elif draft_identity is None and step["op"] != "sleep":
                draft_identity = _require_batch_identity(expected_draft)
                expected_draft = draft_identity["draft_name"]

            completed_indices.add(idx)
            entry = {"index": idx, "label": label, "op": step["op"], "ok": True, "result": res}
            step_results = [r for r in step_results if r.get("index") != idx]
            step_results.append(entry)
            _save_ckpt()
        except FocusYieldedError as exc:
            _save_ckpt(paused_at=label)
            raise FocusYieldedError(
                frontmost=exc.frontmost,
                stage=f"{label}:{exc.stage}",
                reason=exc.reason,
                drift_px=exc.drift_px,
                completed=done_labels,
                remaining=rem_labels,
                checkpoint_file=str(ckpt_path),
            ) from exc
        except Exception as exc:
            err_entry = {"index": idx, "label": label, "op": step["op"], "ok": False, "error": str(exc)}
            failed_steps.append(err_entry)
            step_results = [r for r in step_results if r.get("index") != idx]
            step_results.append(err_entry)
            stop = isinstance(exc, TimelineSafetyError) or step["op"] in ("open", "restart") or bool(step.get("draft"))
            _save_ckpt(failed_at=label, safety_stop=stop)
            if stop or not args.continue_on_error:
                return _emit(
                    {
                        "ok": False,
                        "ops_file": str(ops_path),
                        "checkpoint_file": str(ckpt_path),
                        "expected_draft": expected_draft,
                        "completed": done_labels,
                        "failed": err_entry,
                        "remaining": all_labels[idx + 1 :],
                        "error": f"Batch stopped at {label}: {exc}",
                    },
                    code=1,
                )

    return _emit(
        {
            "ok": len(failed_steps) == 0,
            "ops_file": str(ops_path),
            "ops_hash": ops_hash,
            "checkpoint_file": str(ckpt_path),
            "expected_draft": expected_draft,
            "step_count": len(steps),
            "completed_count": len(completed_indices),
            "failed_count": len(failed_steps),
            "results": step_results,
        },
        code=0 if not failed_steps else 1,
    )

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Zero-token local CLI bridge for JianYing Pro (macOS/Windows) via cua-driver.")
    p.add_argument("--session", help="Reuse a persistent cua-driver session (e.g. jianying-work) without ending it on exit.")
    p.add_argument("--allow-foreground", action="store_true", help="Explicitly authorize bringing JianyingPro to foreground once at start (default: strictly disabled).")
    p.add_argument("--resume-focus", action="store_true", help="Explicitly clear a cross-process Focus-Guard pause lock after user confirmation.")
    p.add_argument("--no-focus-guard", action="store_true", help="Disable auto-pause when the user switches foreground away from JianyingPro (NOT recommended).")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_st = sub.add_parser("status", help="Inspect JianyingPro running state and visible drafts.")
    p_st.set_defaults(func=cmd_status)

    p_rs = sub.add_parser("restart", help="Quit and relaunch JianyingPro to refresh draft list.")
    p_rs.add_argument("--wait", type=float, default=25.0, help="Seconds to wait for Home screen.")
    p_rs.set_defaults(func=cmd_restart)

    p_op = sub.add_parser("open", help="Open a draft from Home screen.")
    p_op.add_argument("draft", help="Exact draft folder name.")
    p_op.add_argument("--wait", type=float, default=25.0, help="Seconds to wait for Editor window.")
    p_op.set_defaults(func=cmd_open)

    p_hd = sub.add_parser("hide", help="Move JianyingPro Editor completely into an invisible virtual display (requires --allow-foreground).")
    p_hd.add_argument("--draft", help="Optional draft name to open first.")
    p_hd.add_argument("--width", type=int, default=1680, help="Virtual display width.")
    p_hd.add_argument("--height", type=int, default=1050, help="Virtual display height.")
    p_hd.add_argument("--wait", type=float, default=25.0)
    p_hd.set_defaults(func=cmd_hide)

    p_sh = sub.add_parser("show", help="Destroy the virtual display without quitting JianyingPro so it returns to your main screen.")
    p_sh.set_defaults(func=cmd_show)

    p_sp0 = sub.add_parser("stop", help="Gracefully stop JianyingPro and tear down any persistent virtual display session.")
    p_sp0.set_defaults(func=cmd_stop)

    p_ex = sub.add_parser("export", help="Open Export dialog or run full export and verify MP4.")
    p_ex.add_argument("--draft", help="Optional draft name to open automatically before exporting.")
    p_ex.add_argument("--backend", choices=["auto", "cua", "pyjianying"], default="auto", help="Export driver backend (pyjianying is Windows-only via uiautomation).")
    p_ex.add_argument("--res", choices=sorted(RES_LABELS.keys()), help="Target resolution (480p/720p/1080p/2k/4k/original).")
    p_ex.add_argument("--fps", choices=sorted(FPS_LABELS, key=float), help="Target frame rate (24/25/29.97/30/50/59.94/60/120).")
    p_ex.add_argument("--output-dir", help="Move exported MP4 into this directory after completion.")
    p_ex.add_argument("--dry-run", action="store_true", help="Open Export dialog, inspect/apply params, do not export.")
    p_ex.add_argument("--keep-open", action="store_true", help="With --dry-run, keep Export dialog open.")
    p_ex.add_argument("--wait", type=float, default=25.0, help="Wait timeout when opening draft.")
    p_ex.add_argument("--timeout", type=float, default=600.0, help="Max seconds to wait for export completion.")
    p_ex.add_argument("--close-after", action="store_true", help="Click automationcloseBtn after export completes.")
    p_ex.add_argument("--quit-after", action="store_true", help="Gracefully stop JianyingPro after export completes.")
    p_ex.set_defaults(func=cmd_export)

    p_st2 = sub.add_parser("stabilize", help="Select one or multiple timeline video clips (Cmd+click batch) and enable native AI stabilization (防抖) idempotently.")
    p_st2.add_argument("--draft", help="Optional draft name to open first.")
    p_st2.add_argument("--clip", help="Substring match on a single clip filename (MTLSVideoP:<name>).")
    p_st2.add_argument("--clips", help="Comma-separated clip substrings or 'all' for one-shot Cmd/Ctrl+click multi-select batch stabilization.")
    p_st2.add_argument("--exclude", help="Comma-separated clip substrings to exclude when using --clips.")
    p_st2.add_argument("--index", type=int, default=0, help="0-based video clip index when --clip/--clips are omitted.")
    p_st2.add_argument("--state", choices=["on", "off", "toggle"], default="on", help="Idempotent desired checkbox state (default: on; skips click if already checked).")
    p_st2.add_argument("--level", help="Optional stabilization level option label (e.g. 推荐 / 最小裁剪 / 最稳定).")
    p_st2.add_argument("--wait", type=float, default=25.0)
    p_st2.set_defaults(func=cmd_stabilize)

    p_ac = sub.add_parser("auto-captions", help="Open 字幕 -> 识别字幕 and click 开始识别.")
    p_ac.add_argument("--draft", help="Optional draft name to open first.")
    p_ac.add_argument("--clear-existing", action="store_true", help="Toggle 同时清空已有字幕 before starting.")
    p_ac.add_argument("--wait", type=float, default=25.0)
    p_ac.set_defaults(func=cmd_auto_captions)

    p_ins = sub.add_parser("inspect-ui", help="Zero-screenshot dump of live JianyingPro automation labels by region.")
    p_ins.add_argument("--region", choices=["all", "top", "left", "right", "timeline", "export"], default="all")
    p_ins.add_argument("--query", help="Optional case-insensitive substring filter.")
    p_ins.set_defaults(func=cmd_inspect_ui)

    p_zf = sub.add_parser("zoom-fit", help="Click timeline quicklyAdjustZoomFit so long multi-clip timelines fit in one viewport.")
    p_zf.add_argument("--draft", help="Optional draft name to open first.")
    p_zf.add_argument("--wait", type=float, default=25.0)
    p_zf.set_defaults(func=cmd_zoom_fit)

    p_sk = sub.add_parser("seek", help="Move timeline playhead to an exact timestamp (--to) or clip boundary (--clip/--edge) with closed-loop verification.")
    p_sk.add_argument("--to", help="Target time in seconds or timecode (e.g. 2.5, 00:12, 00:00:02:15).")
    p_sk.add_argument("--clip", help="Alternative to --to: seek directly to start/end edge of a named video clip.")
    p_sk.add_argument("--edge", choices=["start", "end"], default="start", help="With --clip, jump to clip start or end (default: start).")
    p_sk.add_argument("--offset", type=float, default=0.0, help="With --clip, optional seconds offset from the chosen edge (e.g. -0.2).")
    p_sk.add_argument("--fps", type=float, default=30.0, help="Timeline FPS for HH:MM:SS:FF parsing (default: 30).")
    p_sk.add_argument("--draft", help="Optional draft name to open first.")
    p_sk.add_argument("--wait", type=float, default=25.0)
    p_sk.set_defaults(func=cmd_seek)

    p_pf = sub.add_parser("preview-frames", help="Seek key timestamps in JianYing Editor and tile preview canvas frames into one visual QC PNG.")
    p_pf.add_argument("-o", "--output", required=True, help="Output tiled contact-sheet PNG path.")
    p_pf.add_argument("--times", help="Comma-separated timestamps or timecodes (e.g. '0.5,4.0,8.0,15.0,25.0').")
    p_pf.add_argument("--count", type=int, default=8, help="Number of evenly spaced frames when --times is omitted (default: 8).")
    p_pf.add_argument("--duration", type=float, default=0.0, help="Optional timeline duration override in seconds.")
    p_pf.add_argument("--fps", type=float, default=30.0, help="Timeline FPS for timecode parsing (default: 30).")
    p_pf.add_argument("--cols", type=int, default=4, help="Grid columns (default: 4).")
    p_pf.add_argument("--tile-width", type=int, default=480, help="Each preview tile width in px (default: 480).")
    p_pf.add_argument("--settle", type=float, default=0.35, help="Seconds to wait after seek before capture (default: 0.35).")
    p_pf.add_argument("--full-window", action="store_true", help="Capture entire Editor window instead of cropping preview canvas.")
    p_pf.add_argument("--crop-x", type=float, default=0.315, help="Preview canvas crop left ratio (default: 0.315).")
    p_pf.add_argument("--crop-y", type=float, default=0.065, help="Preview canvas crop top ratio (default: 0.065).")
    p_pf.add_argument("--crop-w", type=float, default=0.415, help="Preview canvas crop width ratio (default: 0.415).")
    p_pf.add_argument("--crop-h", type=float, default=0.44, help="Preview canvas crop height ratio (default: 0.44).")
    p_pf.add_argument("--keep-frames-dir", help="Optional directory to also save individual captured frames.")
    p_pf.add_argument("--no-labels", action="store_true", help="Skip timestamp label overlays.")
    p_pf.add_argument("--no-auto-trim", action="store_true", help="Disable automatic portrait pillarbox trimming on preview canvas.")
    p_pf.add_argument("--draft", help="Optional draft name to open first.")
    p_pf.add_argument("--wait", type=float, default=25.0)
    p_pf.set_defaults(func=cmd_preview_frames)

    p_add = sub.add_parser("add-resource", help="Universal online library adder (music/SFX/effects/filters/stickers/transitions/text).")
    p_add.add_argument("--tab", required=True, help="Top tab name, e.g. 音频, 特效, 滤镜, 转场, 贴纸, 文本, 字幕.")
    p_add.add_argument("--category", help="Optional category or path, e.g. 音效库 or 音效库/转场 or 音乐库/轻快.")
    p_add.add_argument("--search", help="Optional search keyword to type into the panel search box.")
    p_add.add_argument("--name", help="Resource name (exact or substring match on EffectItemView:* / OnlineResourceInfoView:*).")
    p_add.add_argument("--index", type=int, default=0, help="0-based item index when --name is omitted.")
    p_add.add_argument("--at", help="Optional playhead time (sec or TC) to seek to before inserting.")
    p_add.add_argument("--at-clip", help="Optional clip name to seek to before inserting (paired with --edge/--offset).")
    p_add.add_argument("--edge", choices=["start", "end"], default="start", help="With --at-clip, insert at clip start or end.")
    p_add.add_argument("--offset", type=float, default=0.0, help="With --at-clip, seconds offset from edge.")
    p_add.add_argument("--fps", type=float, default=30.0, help="Timeline FPS for timecode parsing (default: 30).")
    p_add.add_argument("--draft", help="Optional draft name to open first.")
    p_add.add_argument("--wait", type=float, default=25.0)
    p_add.set_defaults(func=cmd_add_resource)

    p_tp = sub.add_parser("toggle-panel", help="Universal right-inspector native toggle with batch multi-select & idempotent on/off state check.")
    p_tp.add_argument("--group", required=True, help="Group automation label or substring (see references/ui-index.md).")
    p_tp.add_argument("--panel", default="screen", help="Main right panel: screen/画面, audio/音频, speed/变速, adjust/调节 (default: screen).")
    p_tp.add_argument("--clip", help="Substring match on a single timeline video clip filename.")
    p_tp.add_argument("--clips", help="Comma-separated clip substrings or 'all' for batch multi-select.")
    p_tp.add_argument("--exclude", help="Comma-separated clip substrings to exclude when using --clips.")
    p_tp.add_argument("--index", type=int, default=0, help="0-based video clip index when --clip/--clips are omitted.")
    p_tp.add_argument("--tab", default="base", help="Right-panel sub-tab: base, keying, mask, beauty, vc, effects (default: base).")
    p_tp.add_argument("--state", choices=["on", "off", "toggle"], default="on", help="Idempotent desired checkbox state (default: on).")
    p_tp.add_argument("--selector", help="Optional selector label for picking an option after toggling.")
    p_tp.add_argument("--option", help="Optional dropdown option label to select after toggling.")
    p_tp.add_argument("--draft", help="Optional draft name to open first.")
    p_tp.add_argument("--wait", type=float, default=25.0)
    p_tp.set_defaults(func=cmd_toggle_panel)

    p_sp = sub.add_parser("set-param", help="Set exact numeric value by typing directly into the SpinBox input field (never stepping ▲/▼ arrows); supports batch --clips.")
    p_sp.add_argument("--panel", default="screen", help="Main right panel: screen/画面, audio/音频, speed/变速, animation/动画, adjust/调节.")
    p_sp.add_argument("--tab", help="Optional sub-tab (e.g. base, beauty, keying, hsl, curve, conventional_shifting).")
    p_sp.add_argument("--label", help="Row automation label or numeric ID (e.g. automationrotateSpinBox, videoSpeedSpinBox, 7408076339699322112).")
    p_sp.add_argument("--slot", type=int, default=0, help="0-based visible SpinBox slot index (from `inspect-ui --region right`) when --label is omitted.")
    p_sp.add_argument("--value", required=True, help="Exact numeric value to type directly into the input box (e.g. 0.1, 0.2, 125, 1.5, -12).")
    p_sp.add_argument("--verify", action="store_true", help="Enable clipboard readback verification (protected by Focus-Guard).")
    p_sp.add_argument("--clip", help="Substring match on a single timeline video clip filename.")
    p_sp.add_argument("--clips", help="Comma-separated clip substrings or 'all' for batch multi-select.")
    p_sp.add_argument("--exclude", help="Comma-separated clip substrings to exclude when using --clips.")
    p_sp.add_argument("--index", type=int, default=0, help="0-based video clip index when --clip/--clips are omitted.")
    p_sp.add_argument("--draft", help="Optional draft name to open first.")
    p_sp.add_argument("--wait", type=float, default=25.0)
    p_sp.set_defaults(func=cmd_set_param)

    p_bt = sub.add_parser("batch", help="Execute a declarative JSON list of UI ops in a single process with atomic checkpoints and Focus-Guard resume.")
    p_bt.add_argument("--ops", required=True, help="Path to batch JSON file ({\"draft\": \"...\", \"ops\": [...]}).")
    p_bt.add_argument("--dry-run", action="store_true", help="Validate batch ops JSON and print execution plan without touching JianyingPro.")
    p_bt.add_argument("--resume", action="store_true", help="Skip steps already recorded in the matching checkpoint file.")
    p_bt.add_argument("--checkpoint", help="Optional custom checkpoint JSON path (default: <ops>.checkpoint.json).")
    p_bt.add_argument("--continue-on-error", action="store_true", help="Continue after ordinary failures only; setup and draft safety failures always stop.")
    p_bt.set_defaults(func=cmd_batch)

    return p

def main() -> int:
    pass
    parser = build_parser()
    args = parser.parse_args()
    core.ALLOW_FOREGROUND = bool(getattr(args, "allow_foreground", False))
    core.FOCUS_GUARD = not bool(getattr(args, "no_focus_guard", False))
    core.FOCUS_RESUME_AUTHORIZED = bool(getattr(args, "resume_focus", False))
    core._FG_ACTIVATED_ONCE = False
    core._LAST_SCRIPT_CURSOR_PX = None
    if core.FOCUS_RESUME_AUTHORIZED:
        _clear_focus_pause_lock()
    if getattr(args, "session", None):
        core.SESSION = args.session
        core.KEEP_SESSION = True
    try:
        return args.func(args)
    except FocusYieldedError as exc:
        payload: dict[str, Any] = {
            "ok": False,
            "paused": True,
            "reason": exc.reason,
            "frontmost": exc.frontmost,
            "stage": exc.stage,
            "error": str(exc),
        }
        if exc.drift_px is not None:
            payload["drift_px"] = exc.drift_px
        if exc.completed:
            payload["completed"] = exc.completed
        if exc.remaining:
            payload["remaining"] = exc.remaining
        if exc.checkpoint_file:
            payload["checkpoint_file"] = exc.checkpoint_file
        return _emit(payload, code=2)
    except Exception as exc:
        return _emit({"ok": False, "error": str(exc)}, code=1)
    finally:
        if not core.KEEP_SESSION and (Path(core.CUA_BIN).exists() or shutil.which(core.CUA_BIN)):
            if subprocess.run([core.CUA_BIN, "status"], capture_output=True).returncode == 0:
                cua_call("end_session", {}, allow_fail=True)
