#!/usr/bin/env python3
"""Comprehensive regression test suite for jianying-auto (Phases 1-3, items 1-9).

Uses isolated temp draft roots, synthesized FFmpeg media, symlinks, and mocked UI backends.
Never touches live JianYing Pro desktop or real user drafts.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import check_env  # noqa: E402
import draft_tools  # noqa: E402
import jianying_ui as ui  # noqa: E402
import subtitle_tools  # noqa: E402

_ORIG_SUBPROCESS_RUN = subprocess.run


def _run_utf8(*args, **kwargs):
    if kwargs.get("text"):
        kwargs.setdefault("encoding", "utf-8")
        kwargs.setdefault("errors", "replace")
        env = dict(kwargs.get("env") or os.environ)
        env.setdefault("PYTHONUTF8", "1")
        kwargs["env"] = env
    return _ORIG_SUBPROCESS_RUN(*args, **kwargs)


subprocess.run = _run_utf8  # type: ignore[assignment]


def _ffmpeg_bin() -> str:
    found = shutil.which("ffmpeg")
    if found:
        return found
    mac = "/Applications/VideoFusion-macOS.app/Contents/Resources/ffmpeg"
    if Path(mac).exists():
        return mac
    raise RuntimeError("ffmpeg binary not found for synthetic media tests")


def _synth_video(out: Path, *, duration: float = 2.0, size: str = "1080x1920", fps: int = 30, with_audio: bool = True) -> Path:
    cmd = [
        _ffmpeg_bin(), "-y", "-v", "error",
        "-f", "lavfi", "-i", f"testsrc2=duration={duration}:size={size}:rate={fps}",
    ]
    if with_audio:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}"]
    cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast"]
    if with_audio:
        cmd += ["-c:a", "aac", "-shortest"]
    else:
        cmd += ["-an"]
    cmd.append(str(out))
    subprocess.run(cmd, check=True)
    return out


def _synth_wav(out: Path, *, duration: float = 1.2) -> Path:
    subprocess.run(
        [
            _ffmpeg_bin(), "-y", "-v", "error",
            "-f", "lavfi", "-i", f"sine=frequency=520:duration={duration}",
            "-ar", "48000", "-ac", "2", str(out),
        ],
        check=True,
    )
    return out


def _synth_eof_freeze_video(out: Path, *, active_sec: float = 1.0, freeze_sec: float = 4.0) -> Path:
    """Create a video with active motion followed by a ~freeze_sec frozen frame all the way to EOF."""
    cmd = [
        _ffmpeg_bin(), "-y", "-v", "error",
        "-f", "lavfi", "-i", f"testsrc2=duration={active_sec}:size=320x240:rate=25",
        "-f", "lavfi", "-i", f"sine=frequency=440:duration={active_sec + freeze_sec}",
        "-vf", f"tpad=stop_mode=clone:stop_duration={freeze_sec}",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
        "-c:a", "aac", "-t", str(active_sec + freeze_sec),
        str(out),
    ]
    subprocess.run(cmd, check=True)
    return out


class TestPhase1DraftAndExportSafety(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._shared_tmp = tempfile.TemporaryDirectory()
        cls.media_dir = Path(cls._shared_tmp.name)
        cls.vid_ok = _synth_video(cls.media_dir / "clip_1080x1920_30.mp4", duration=2.5, size="1080x1920", fps=30)
        cls.vid_720 = _synth_video(cls.media_dir / "clip_720p_25.mp4", duration=2.0, size="1280x720", fps=25)
        cls.wav_short = _synth_wav(cls.media_dir / "short_1p2s.wav", duration=1.2)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._shared_tmp.cleanup()

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.td = Path(self.tmp.name)
        self.root = self.td / "draft_root"
        self.root.mkdir()
        self.lock_file = self.td / "focus.lock"
        os.environ["JIANYING_FOCUS_LOCK_PATH"] = str(self.lock_file)
        ui.ALLOW_FOREGROUND = True
        ui.FOCUS_GUARD = True
        ui.FOCUS_RESUME_AUTHORIZED = False
        ui._FG_ACTIVATED_ONCE = False
        ui._LAST_SCRIPT_CURSOR_PX = None
        ui._IN_FOCUS_GUARD_CHECK = False
        ui._EMIT_SINK = None
        ui._CURSOR_HIDDEN_SESSIONS.add(ui.SESSION)

    def tearDown(self) -> None:
        os.environ.pop("JIANYING_FOCUS_LOCK_PATH", None)
        ui._EMIT_SINK = None
        self.tmp.cleanup()

    # Item 1: build_from_plan.py
    def test_item1_build_rejects_escape_and_publishes_atomically(self) -> None:
        builder = str(SCRIPTS_DIR / "build_from_plan.py")

        # 1a. Reject draft_name escaping draft_root
        for bad_name in ("../escape", "sub/dir", "/tmp/abs", ".hidden", ".."):
            plan_p = self.td / "esc.json"
            plan_p.write_text(json.dumps({
                "draft_name": bad_name,
                "tracks": [{"type": "text", "name": "T", "segments": [{"text": "ok", "start": 0.0, "duration": 1.0}]}],
            }), encoding="utf-8")
            p = subprocess.run([sys.executable, builder, "--plan", str(plan_p), "--root", str(self.root)], capture_output=True, text=True)
            self.assertNotEqual(p.returncode, 0, f"Must reject bad draft_name {bad_name!r}")

        # 1b. Overwrite existing draft with missing media -> old draft untouched
        old_dir = self.root / "demo_draft"
        old_dir.mkdir()
        sentinel = old_dir / "draft_content.json"
        sentinel.write_text('{"sentinel": "intact"}', encoding="utf-8")

        bad_plan = self.td / "bad_overwrite.json"
        bad_plan.write_text(json.dumps({
            "draft_name": "demo_draft",
            "media": {"v1": str(self.td / "does_not_exist.mp4")},
            "tracks": [{"type": "video", "name": "V", "segments": [{"src": "v1", "duration": 1.5}]}],
        }), encoding="utf-8")
        p_ow = subprocess.run([sys.executable, builder, "--plan", str(bad_plan), "--root", str(self.root), "--allow-replace"], capture_output=True, text=True)
        self.assertNotEqual(p_ow.returncode, 0)
        self.assertEqual(sentinel.read_text(encoding="utf-8"), '{"sentinel": "intact"}')

        # 1c. New draft fails -> no leftover dir -> fix plan -> retry same name without --allow-replace succeeds
        new_plan = self.td / "new_draft.json"
        new_plan.write_text(json.dumps({
            "draft_name": "retry_me",
            "media": {"v1": str(self.td / "missing_first.mp4")},
            "tracks": [{"type": "video", "name": "V", "segments": [{"src": "v1", "duration": 1.5}]}],
        }), encoding="utf-8")
        p_fail = subprocess.run([sys.executable, builder, "--plan", str(new_plan), "--root", str(self.root)], capture_output=True, text=True)
        self.assertNotEqual(p_fail.returncode, 0)
        self.assertFalse((self.root / "retry_me").exists())

        new_plan.write_text(json.dumps({
            "draft_name": "retry_me",
            "media": {"v1": str(self.vid_ok)},
            "tracks": [{"type": "video", "name": "V", "segments": [{"src": "v1", "duration": 1.5}]}],
        }), encoding="utf-8")
        p_ok = subprocess.run([sys.executable, builder, "--plan", str(new_plan), "--root", str(self.root)], capture_output=True, text=True)
        self.assertEqual(p_ok.returncode, 0, p_ok.stdout + p_ok.stderr)
        self.assertTrue((self.root / "retry_me" / "draft_info.json").exists())

    # Item 2: draft_tools.py (same/nested/symlink + atomic overwrite) & check_env.py (preserve referenced Resources + report delete errors)
    def test_item2_pack_and_remap_reject_same_nested_symlink_and_preserve_target_on_fail(self) -> None:
        dt = str(SCRIPTS_DIR / "draft_tools.py")
        builder = str(SCRIPTS_DIR / "build_from_plan.py")
        plan_p = self.td / "p.json"
        plan_p.write_text(json.dumps({
            "draft_name": "src_draft",
            "media": {"v1": str(self.vid_ok)},
            "tracks": [{"type": "video", "name": "V", "segments": [{"src": "v1", "duration": 1.5}]}],
        }), encoding="utf-8")
        subprocess.run([sys.executable, builder, "--plan", str(plan_p), "--root", str(self.root)], check=True, capture_output=True)
        src_dir = self.root / "src_draft"

        # Symlink pointing to same directory
        sym_same = self.td / "sym_to_src"
        os.symlink(src_dir, sym_same)
        for bad_out in (src_dir, sym_same, src_dir / "nested_out", self.root):
            pr = subprocess.run([sys.executable, dt, "--root", str(self.root), "pack-draft", "src_draft", "-o", str(bad_out), "--force"], capture_output=True, text=True)
            self.assertNotEqual(pr.returncode, 0, f"pack-draft must reject {bad_out}")
            pr2 = subprocess.run([sys.executable, dt, "--root", str(self.root), "remap-paths", "src_draft", "--map", "/a=/b", "--output", str(bad_out), "--force"], capture_output=True, text=True)
            self.assertNotEqual(pr2.returncode, 0, f"remap-paths must reject {bad_out}")

        # Pack overwrite failure preserves existing target bundle
        existing_bundle = self.td / "existing_bundle"
        existing_bundle.mkdir()
        keep_marker = existing_bundle / "keep.txt"
        keep_marker.write_text("OLD_BUNDLE_SAFE", encoding="utf-8")

        # Point draft media to missing file so pack-draft fails
        cjson = json.loads((src_dir / "draft_content.json").read_text(encoding="utf-8"))
        cjson["materials"]["videos"][0]["path"] = str(self.td / "vanished.mp4")
        (src_dir / "draft_content.json").write_text(json.dumps(cjson), encoding="utf-8")
        (src_dir / "draft_info.json").write_text(json.dumps(cjson), encoding="utf-8")

        pf = subprocess.run([sys.executable, dt, "--root", str(self.root), "pack-draft", "src_draft", "-o", str(existing_bundle), "--force", "--json"], capture_output=True, text=True)
        self.assertNotEqual(pf.returncode, 0)
        self.assertTrue(keep_marker.exists())
        self.assertEqual(keep_marker.read_text(encoding="utf-8"), "OLD_BUNDLE_SAFE")

    def test_item2_check_env_preserves_referenced_resources_and_reports_delete_errors(self) -> None:
        d = self.root / "cache_test"
        res = d / "Resources"
        res.mkdir(parents=True)
        used = res / "used_voice.wav"
        junk = res / "orphan_cache.tmp"
        used.write_bytes(b"U" * 2048)
        junk.write_bytes(b"J" * 4096)
        (d / "draft_content.json").write_text(json.dumps({
            "materials": {"audios": [{"id": "a1", "path": "##_draftpath_placeholder_0E685133-18CE-45ED-8CB8-2904A212EC80_##/Resources/used_voice.wav"}]},
            "tracks": [],
        }), encoding="utf-8")

        out = check_env.run_disk_audit(self.root, prune_target="cache_test", confirm=True)
        self.assertTrue(out["ok"])
        self.assertTrue(used.exists(), "Referenced Resources file MUST be preserved")
        self.assertFalse(junk.exists(), "Unreferenced cache file should be pruned")

        # Encrypted draft: Resources must be skipped, not blindly deleted
        enc_d = self.root / "enc_draft"
        enc_res = enc_d / "Resources"
        enc_res.mkdir(parents=True)
        enc_f = enc_res / "maybe_used.bin"
        enc_f.write_bytes(b"X" * 1024)
        (enc_d / "draft_info.json").write_bytes(b"ENCRYPTED_BINARY_BLOB")
        out_enc = check_env.run_disk_audit(self.root, prune_target="enc_draft", confirm=True)
        self.assertTrue(enc_f.exists(), "Resources in encrypted draft must not be blindly deleted")
        self.assertEqual(out_enc["pruned_items"][0]["action"], "skipped_encrypted_draft_refs_unknown")

        # Restore complete visibility for the independent simulated permission error.
        (enc_d / "draft_info.json").write_text(json.dumps({"materials": {}, "tracks": []}), encoding="utf-8")
        # Simulated unlink failure must be reported honestly (ok=False, freed_mb=0)
        junk2 = res / "locked_junk.tmp"
        junk2.write_bytes(b"L" * (1024 * 1024))
        with mock.patch.object(Path, "unlink", side_effect=PermissionError("Operation not permitted")):
            out_err = check_env.run_disk_audit(self.root, prune_target="cache_test", confirm=True)
        self.assertFalse(out_err["ok"])
        self.assertTrue(len(out_err["failed_deletes"]) >= 1)
        self.assertEqual(out_err["freed_mb"], 0.0)

    # Item 3: jianying_ui.py export verification, backup rollback, Win OCR attribution, both backends dry-run
    def test_item3_export_dry_run_both_backends_and_backup_rollback(self) -> None:
        # 3a. pyjianying backend --dry-run must NOT call JianyingController
        args_pyj = argparse.Namespace(
            draft="demo", backend="pyjianying", res="1080p", fps="30",
            output_dir=str(self.td), dry_run=True, keep_open=False, wait=5.0,
            timeout=30.0, close_after=False, quit_after=False,
        )
        sink: list[dict] = []
        ui._EMIT_SINK = sink
        with mock.patch.object(ui, "IS_WIN", True):
            rc = ui.cmd_export(args_pyj)
        self.assertEqual(rc, 0)
        self.assertTrue(sink[-1]["dry_run"])
        self.assertFalse(sink[-1]["triggered_export"])

        # 3b. CUA backend --dry-run must NOT click ExportOkBtn
        exp_win = {"window_id": 55, "title": "导出-demo", "bounds": {"x": 0, "y": 0, "width": 700, "height": 500}}
        exp_state = {
            "elements": [
                {"label": "ExportOkBtn", "frame": {"x": 600.0, "y": 450.0, "w": 60.0, "h": 28.0}},
                {"label": "automationcancel", "frame": {"x": 520.0, "y": 450.0, "w": 60.0, "h": 28.0}},
            ],
            "observations": [{"value": str(self.td / "demo.mp4")}],
        }
        clicks: list[dict] = []
        sink.clear()
        args_cua_dry = argparse.Namespace(
            draft=None, backend="cua", res=None, fps=None,
            output_dir=None, dry_run=True, keep_open=True, wait=5.0,
            timeout=30.0, close_after=False, quit_after=False,
        )
        with mock.patch.object(ui, "IS_WIN", False), \
             mock.patch.object(ui, "ensure_cua_daemon"), \
             mock.patch.object(ui, "get_main_pid", return_value=1), \
             mock.patch.object(ui, "classify_windows", return_value={"stage": "export_dialog", "export_window": exp_win, "editor_window": None}), \
             mock.patch.object(ui, "cua_call", return_value=exp_state), \
             mock.patch.object(ui, "click_frame_center", side_effect=lambda *a, **k: clicks.append(k)):
            rc = ui.cmd_export(args_cua_dry)
        self.assertEqual(rc, 0)
        self.assertTrue(sink[-1]["dry_run"])
        self.assertEqual(clicks, [])

        # 3c. Existing output must be refused before clicking Export.
        out_mp4 = self.td / "demo.mp4"
        shutil.copy2(self.vid_ok, out_mp4)
        orig_bytes = out_mp4.read_bytes()

        args_fail = argparse.Namespace(
            draft=None, backend="cua", res="1080p", fps="30",
            output_dir=None, dry_run=False, keep_open=False, wait=5.0,
            timeout=2.0, close_after=False, quit_after=False,
        )
        # Case 1: known destination already exists
        with mock.patch.object(ui, "IS_WIN", False), \
             mock.patch.object(ui, "ensure_cua_daemon"), \
             mock.patch.object(ui, "get_main_pid", return_value=1), \
             mock.patch.object(ui, "classify_windows", return_value={"stage": "export_dialog", "export_window": exp_win, "editor_window": None}), \
             mock.patch.object(ui, "cua_call", return_value=exp_state), \
             mock.patch.object(ui, "_select_combobox_popup_option", return_value="1080P"), \
             mock.patch.object(ui, "click_frame_center", side_effect=ui.UIError("click boom")) as click:
            # patch exp_state to contain inputs
            exp_state_with_inputs = dict(exp_state)
            exp_state_with_inputs["observations"] = [
                {"label": "ExportSharpnessInput", "frame": {"x": 10, "y": 10, "w": 50, "h": 20}},
                {"label": "FrameRateInput", "frame": {"x": 10, "y": 40, "w": 50, "h": 20}},
                {"value": str(out_mp4)},
            ]
            with mock.patch.object(ui, "cua_call", return_value=exp_state_with_inputs):
                with self.assertRaisesRegex(ui.UIError, "Refusing to overwrite"):
                    ui.cmd_export(args_fail)
                click.assert_not_called()
        self.assertTrue(out_mp4.exists())
        self.assertEqual(out_mp4.read_bytes(), orig_bytes, "Existing MP4 must be left untouched")

        # Case 2: new output has the wrong resolution/fps; verification still fails.
        mismatched_render = self.td / "fresh_mismatch.mp4"
        def fake_click_write_wrong(*_a, **_k):
            shutil.copy2(self.vid_720, mismatched_render)
            os.utime(mismatched_render, None)

        state_done = {
            "elements": [{"label": "automationcloseBtn", "frame": {"x": 1, "y": 1, "w": 10, "h": 10}}],
            "observations": [
                {"label": "ExportSharpnessInput", "frame": {"x": 10, "y": 10, "w": 50, "h": 20}},
                {"label": "FrameRateInput", "frame": {"x": 10, "y": 40, "w": 50, "h": 20}},
                {"value": str(mismatched_render)},
            ],
        }
        call_n = {"i": 0}
        def fake_cua_mismatch(tool, _args, **_k):
            call_n["i"] += 1
            if call_n["i"] <= 3:
                return {
                    "elements": exp_state["elements"],
                    "observations": state_done["observations"],
                }
            return state_done

        with mock.patch.object(ui, "IS_WIN", False), \
             mock.patch.object(ui, "ensure_cua_daemon"), \
             mock.patch.object(ui, "get_main_pid", return_value=1), \
             mock.patch.object(ui, "classify_windows", return_value={"stage": "export_dialog", "export_window": exp_win, "editor_window": None}), \
             mock.patch.object(ui, "cua_call", side_effect=fake_cua_mismatch), \
             mock.patch.object(ui, "_select_combobox_popup_option", return_value="OK"), \
             mock.patch.object(ui, "click_frame_center", side_effect=fake_click_write_wrong), \
             mock.patch.object(ui.time, "sleep"):
            with self.assertRaises(ui.UIError) as ctx:
                ui.cmd_export(args_fail)
            self.assertIn("resolution mismatch", str(ctx.exception).lower())
        self.assertEqual(out_mp4.read_bytes(), orig_bytes, "Existing MP4 must be untouched on resolution mismatch")

        # 3d. Windows OCR attribution: unrelated new MP4 must NOT be claimed for draft 'my_draft'
        win_dir = self.td / "win_videos"
        win_dir.mkdir()
        snap = ui._snapshot_mp4_dirs([win_dir])
        t0 = time.time()
        unrelated = win_dir / "other_project.mp4"
        shutil.copyfile(self.vid_ok, unrelated)
        self.assertIsNone(
            ui._find_new_win_export_mp4([win_dir], snap, started_at=t0, draft_stem="my_draft"),
            "Win OCR must NOT attribute unrelated MP4 to my_draft",
        )
        matched = win_dir / "my_draft.mp4"
        shutil.copyfile(self.vid_ok, matched)
        found = ui._find_new_win_export_mp4([win_dir], snap, started_at=t0, draft_stem="my_draft")
        self.assertEqual(found, matched.resolve())


class TestPhase2BatchValidateLeadersQC(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._shared_tmp = tempfile.TemporaryDirectory()
        cls.media_dir = Path(cls._shared_tmp.name)
        cls.vid_norm = _synth_video(cls.media_dir / "normal.mp4", duration=2.5, size="320x240", fps=25)
        cls.vid_freeze_eof = _synth_eof_freeze_video(cls.media_dir / "eof_freeze.mp4", active_sec=1.0, freeze_sec=4.0)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._shared_tmp.cleanup()

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.td = Path(self.tmp.name)
        self.root = self.td / "draft_root"
        self.root.mkdir()
        self.lock_file = self.td / "focus.lock"
        os.environ["JIANYING_FOCUS_LOCK_PATH"] = str(self.lock_file)
        ui._EMIT_SINK = None

    def tearDown(self) -> None:
        os.environ.pop("JIANYING_FOCUS_LOCK_PATH", None)
        ui._EMIT_SINK = None
        self.tmp.cleanup()

    # Item 4: batch resume draft identity (open A -> pause -> switch to B -> resume must NOT write B), seek fail, sub-step ok=False
    def test_item4_batch_resume_blocks_when_switched_to_draft_B(self) -> None:
        ops_file = self.td / "ops_a.json"
        ops_file.write_text(json.dumps({
            "draft": "Draft_A",
            "ops": [
                {"op": "zoom-fit"},
                {"op": "toggle-panel", "group": "automationsuperResolutionGroup", "clips": ["a"]},
            ],
        }), encoding="utf-8")

        writes_sent: list[str] = []
        active_draft = {"name": "Draft_A", "clips": ["MTLSVideoP:a.mp4"]}

        def fake_detect(*_a, **_k):
            return {"pid": 1, "editor_window_id": 10, "draft_name": active_draft["name"], "timeline_clips": active_draft["clips"], "total_tc": "00:00:10:00"}

        def fake_dispatch(step: dict, default_wait: float = 25.0):
            op = step["op"]
            if op == "open":
                return {"ok": True, "pid": 1, "draft": step["draft"]}
            if op == "zoom-fit":
                raise ui.FocusYieldedError(frontmost="Browser", stage="zoom", reason="user_left_foreground")
            writes_sent.append(f"{op}@{active_draft['name']}")
            return {"ok": True, "op": op}

        sink: list[dict] = []
        ui._EMIT_SINK = sink
        with mock.patch.object(ui, "_detect_editor_draft_identity", side_effect=fake_detect), \
             mock.patch.object(ui, "_dispatch_batch_step", side_effect=fake_dispatch):
            # Run 1: opens Draft_A, pauses on zoom-fit
            with self.assertRaises(ui.FocusYieldedError):
                ui.cmd_batch(argparse.Namespace(ops=str(ops_file), dry_run=False, resume=False, checkpoint=None, continue_on_error=False))

            # User manually switches Editor to Draft_B
            active_draft["name"] = "Draft_B"
            active_draft["clips"] = ["MTLSVideoP:other_b.mp4"]

            # Run 2: resume MUST refuse and send ZERO write ops to Draft_B
            with self.assertRaises(ui.UIError) as ctx:
                ui.cmd_batch(argparse.Namespace(ops=str(ops_file), dry_run=False, resume=True, checkpoint=None, continue_on_error=False))
            self.assertIn("Draft_A", str(ctx.exception))
            self.assertIn("Draft_B", str(ctx.exception))
            self.assertEqual(writes_sent, [], "Draft_B must receive ZERO write operations!")

    def test_item4_seek_fails_when_playhead_misses_target_and_batch_catches_ok_false(self) -> None:
        ed_win = {"window_id": 9, "bounds": {"x": 0.0, "y": 0.0, "width": 1200.0, "height": 800.0}}
        stuck_prog = {
            "obs": [
                {"label": "MTLSVideoP:c1.mp4", "frame": {"x": 100.0, "y": 600.0, "w": 800.0, "h": 40.0}},
                {"label": "quicklyAdjustZoomFit", "frame": {"x": 900.0, "y": 540.0, "w": 20.0, "h": 20.0}},
            ],
            "current_tc": "00:00:00:00",
            "current_sec": 0.0,
            "total_tc": "00:00:10:00",
            "total_sec": 10.0,
        }
        identity = {"pid": 1, "editor_window_id": 9, "draft_name": "Test",
                    "total_tc": stuck_prog["total_tc"],
                    "timeline_fingerprint": ui._timeline_fingerprint(stuck_prog["obs"]),
                    "timeline_viewport": ui._timeline_viewport(ed_win["bounds"])}
        with mock.patch.object(ui, "_clear_clip_selection"), \
             mock.patch.object(ui, "_detect_editor_draft_identity", return_value=identity), \
             mock.patch.object(ui, "_zoom_timeline_fit", return_value=True), \
             mock.patch.object(ui, "_read_timeline_progress", return_value=stuck_prog), \
             mock.patch.object(ui, "click_frame_center"), \
             mock.patch.object(ui.time, "sleep"):
            with self.assertRaises(ui.UIError) as ctx:
                ui._seek_timeline(1, ed_win, target_sec=5.0)
            self.assertIn("Seek failed to reach target", str(ctx.exception))

        # Sub-step emitting {"ok": False} must fail batch and NOT mark step completed
        ops_file = self.td / "ops_fail.json"
        ops_file.write_text(json.dumps({"ops": [{"op": "zoom-fit"}]}), encoding="utf-8")
        sink: list[dict] = []
        ui._EMIT_SINK = sink
        with mock.patch.object(ui, "cmd_zoom_fit", side_effect=lambda _a: ui._emit({"ok": False, "error": "boom"}, code=1)):
            rc = ui.cmd_batch(argparse.Namespace(ops=str(ops_file), dry_run=False, resume=False, checkpoint=None, continue_on_error=False))
        self.assertEqual(rc, 1)
        ckpt = json.loads(ops_file.with_suffix(".checkpoint.json").read_text(encoding="utf-8"))
        self.assertEqual(ckpt["completed_indices"], [])

    # Item 5: validate (dangling material_id, negative start, zero duration, missing file, mismatched plaintext pair) & pack-draft verification
    def test_item5_validate_catches_all_integrity_defects_and_pack_verifies_bundle(self) -> None:
        dt = str(SCRIPTS_DIR / "draft_tools.py")
        d = self.root / "bad_integrity"
        d.mkdir()
        valid_base = {
            "duration": 2_000_000,
            "fps": 30,
            "canvas_config": {"width": 1080, "height": 1920},
            "materials": {"videos": [{"id": "vid1", "path": str(self.vid_norm)}]},
            "tracks": [{
                "type": "video",
                "segments": [{
                    "material_id": "vid1",
                    "target_timerange": {"start": 0, "duration": 2_000_000},
                    "source_timerange": {"start": 0, "duration": 2_000_000},
                }],
            }],
        }
        (d / "draft_content.json").write_text(json.dumps(valid_base), encoding="utf-8")
        (d / "draft_info.json").write_text(json.dumps(valid_base), encoding="utf-8")
        p_ok = subprocess.run([sys.executable, dt, "--root", str(self.root), "validate", "bad_integrity", "--json"], capture_output=True, text=True)
        self.assertEqual(p_ok.returncode, 0, p_ok.stdout)

        # Corrupt: dangling material_id + negative start + zero duration + missing media + mismatched info vs content
        corrupt = json.loads(json.dumps(valid_base))
        corrupt["materials"]["videos"].append({"id": "vid_miss", "path": str(self.td / "no_such_file.mp4")})
        corrupt["tracks"][0]["segments"].append({
            "material_id": "dangling_id_999",
            "target_timerange": {"start": -100, "duration": 0},
        })
        (d / "draft_info.json").write_text(json.dumps(corrupt), encoding="utf-8")
        p_bad = subprocess.run([sys.executable, dt, "--root", str(self.root), "validate", "bad_integrity", "--json"], capture_output=True, text=True)
        self.assertEqual(p_bad.returncode, 1)
        rep = json.loads(p_bad.stdout)
        joined = "\n".join(rep["errors"])
        self.assertIn("differ in content", joined)
        self.assertIn("dangling material_id", joined)
        self.assertIn("negative target_timerange.start", joined)
        self.assertIn("non-positive target_timerange.duration", joined)
        self.assertIn("missing media file", joined)

        # Restore valid draft and verify pack-draft succeeds & resolves every ref in output bundle
        (d / "draft_info.json").write_text(json.dumps(valid_base), encoding="utf-8")
        bundle = self.td / "packed_ok"
        p_pk = subprocess.run([sys.executable, dt, "--root", str(self.root), "pack-draft", "bad_integrity", "-o", str(bundle), "--json"], capture_output=True, text=True)
        self.assertEqual(p_pk.returncode, 0, p_pk.stdout + p_pk.stderr)
        man = json.loads(p_pk.stdout)
        self.assertEqual(man["unresolved_bundle_refs"], [])
        self.assertTrue((bundle / man["media"][0]["bundle_rel"]).exists())

    # Item 6: full title field check (副主任 vs 常务副主任 must FAIL in both build_from_plan & check-leaders)
    def test_item6_leader_full_title_rejects_substring_match(self) -> None:
        builder = str(SCRIPTS_DIR / "build_from_plan.py")
        dt = str(SCRIPTS_DIR / "draft_tools.py")
        roster = self.td / "leaders.json"
        roster.write_text(json.dumps({
            "roster": [{"order": 1, "name": "张三", "title": "副主任", "clips": ["normal.mp4"]}],
        }, ensure_ascii=False), encoding="utf-8")

        # Bad card: 常务副主任 (contains 副主任 as substring!)
        plan_bad = self.td / "leader_bad.json"
        plan_bad.write_text(json.dumps({
            "draft_name": "leader_bad",
            "media": {"v1": str(self.vid_norm)},
            "tracks": [
                {"type": "video", "name": "MainVideo", "segments": [{"src": "v1", "duration": 2.0}]},
                {"type": "text", "name": "LowerThirds", "segments": [{"text": "张三\n常务副主任", "start": 0.2, "duration": 1.5}]},
            ],
        }, ensure_ascii=False), encoding="utf-8")
        pb = subprocess.run([sys.executable, builder, "--plan", str(plan_bad), "--root", str(self.root), "--leaders", str(roster)], capture_output=True, text=True)
        self.assertNotEqual(pb.returncode, 0, "build_from_plan must reject 常务副主任 when roster says 副主任")

        # Build without --leaders so we can test draft_tools.py check-leaders on the same draft
        pb_raw = subprocess.run([sys.executable, builder, "--plan", str(plan_bad), "--root", str(self.root)], capture_output=True, text=True)
        self.assertEqual(pb_raw.returncode, 0, pb_raw.stdout)
        pcl = subprocess.run([sys.executable, dt, "--root", str(self.root), "check-leaders", "leader_bad", "--roster", str(roster), "--json"], capture_output=True, text=True)
        self.assertNotEqual(pcl.returncode, 0, "check-leaders must reject 常务副主任 when roster says 副主任")

        # Exact card: 张三\n副主任 -> BOTH must PASS
        plan_ok = self.td / "leader_ok.json"
        plan_ok.write_text(json.dumps({
            "draft_name": "leader_ok",
            "media": {"v1": str(self.vid_norm)},
            "tracks": [
                {"type": "video", "name": "MainVideo", "segments": [{"src": "v1", "duration": 2.0}]},
                {"type": "text", "name": "LowerThirds", "segments": [{"text": "张三\n副主任", "start": 0.2, "duration": 1.5}]},
            ],
        }, ensure_ascii=False), encoding="utf-8")
        pb_ok = subprocess.run([sys.executable, builder, "--plan", str(plan_ok), "--root", str(self.root), "--leaders", str(roster)], capture_output=True, text=True)
        self.assertEqual(pb_ok.returncode, 0, pb_ok.stdout)
        pcl_ok = subprocess.run([sys.executable, dt, "--root", str(self.root), "check-leaders", "leader_ok", "--roster", str(roster), "--json"], capture_output=True, text=True)
        self.assertEqual(pcl_ok.returncode, 0, pcl_ok.stdout)

    # Item 7: qc-mp4 (normal video, ~4s EOF freeze, failed subprocess)
    def test_item7_qc_mp4_normal_eof_freeze_and_subprocess_failure(self) -> None:
        dt = str(SCRIPTS_DIR / "draft_tools.py")
        # 1. Normal video
        p1 = subprocess.run([sys.executable, dt, "qc-mp4", str(self.vid_norm), "--json"], capture_output=True, text=True)
        self.assertEqual(p1.returncode, 0, p1.stdout)
        r1 = json.loads(p1.stdout)
        self.assertEqual(r1["freeze_events"], [])

        # 2. ~4s EOF freeze video
        p2 = subprocess.run([sys.executable, dt, "qc-mp4", str(self.vid_freeze_eof), "--freeze-min-sec", "1.5", "--json"], capture_output=True, text=True)
        r2 = json.loads(p2.stdout)
        self.assertGreaterEqual(len(r2["freeze_events"]), 1, f"Expected EOF freeze event in {r2}")
        self.assertTrue(any(fr.get("to_eof") and fr["duration_sec"] >= 3.0 for fr in r2["freeze_events"]), r2["freeze_events"])

        # 3. Subprocess failure must report diagnostic error & FAIL (never silently PASS)
        fake_args = argparse.Namespace(
            video=str(self.vid_norm), expected_duration=None, duration_tolerance=0.5,
            expected_res=None, expected_fps=None, allow_silent_video=True,
            black_min_sec=0.25, freeze_min_sec=1.5, skip_freeze=False,
            silence_db=-45.0, silence_min_sec=1.5, contact_sheet=None, json=True,
        )
        real_run = subprocess.run
        def fake_sub_run(cmd, *a, **k):
            if "ffprobe" in str(cmd[0]):
                return real_run(cmd, *a, **k)
            return subprocess.CompletedProcess(cmd, returncode=1, stdout="", stderr="Simulated filter crash: freezedetect error")

        buf = mock.patch("sys.stdout", new_callable=mock.MagicMock)
        from io import StringIO
        sio = StringIO()
        with mock.patch.object(draft_tools.subprocess, "run", side_effect=fake_sub_run), \
             mock.patch("sys.stdout", sio):
            rc = draft_tools.cmd_qc_mp4(fake_args)
        self.assertEqual(rc, 1)
        r3 = json.loads(sio.getvalue())
        self.assertEqual(r3["grade"], "FAIL")
        self.assertFalse(r3["ok"])
        self.assertTrue(any("subprocess failed" in iss for iss in r3["issues"]), r3["issues"])


class TestPhase3LocalEditAndDeploy(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._shared_tmp = tempfile.TemporaryDirectory()
        cls.media_dir = Path(cls._shared_tmp.name)
        cls.vid_a = _synth_video(cls.media_dir / "clip_a.mp4", duration=3.0, size="320x240", fps=25)
        cls.vid_b = _synth_video(cls.media_dir / "clip_b.mp4", duration=3.0, size="320x240", fps=25)
        cls.wav_short = _synth_wav(cls.media_dir / "short_1p2s.wav", duration=1.2)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._shared_tmp.cleanup()

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.td = Path(self.tmp.name)
        self.root = self.td / "draft_root"
        self.root.mkdir()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    # Item 8a: plan_tools.py must NOT clobber shared alias
    def test_item8a_replace_shot_protects_shared_alias(self) -> None:
        pt = str(SCRIPTS_DIR / "plan_tools.py")
        plan_p = self.td / "shared_alias.json"
        orig_plan = {
            "draft_name": "shared_demo",
            "media": {"shared_broll": str(self.vid_a)},
            "tracks": [{
                "type": "video",
                "name": "Main",
                "segments": [
                    {"src": "shared_broll", "duration": 1.5},
                    {"src": "shared_broll", "duration": 1.5},
                ],
            }],
        }
        plan_p.write_text(json.dumps(orig_plan, indent=2), encoding="utf-8")

        # Attempting to overwrite shared alias must FAIL and keep original plan untouched
        p_fail = subprocess.run(
            [sys.executable, pt, "replace-shot", "--plan", str(plan_p), "--index", "0", "--new-src", str(self.vid_b), "--alias", "shared_broll"],
            capture_output=True, text=True,
        )
        self.assertNotEqual(p_fail.returncode, 0)
        reloaded = json.loads(plan_p.read_text(encoding="utf-8"))
        self.assertEqual(reloaded["media"]["shared_broll"], str(self.vid_a))

        # Using a distinct alias succeeds and preserves shot #1's original clip
        p_ok = subprocess.run(
            [sys.executable, pt, "replace-shot", "--plan", str(plan_p), "--index", "0", "--new-src", str(self.vid_b), "--alias", "broll_shot0"],
            capture_output=True, text=True,
        )
        self.assertEqual(p_ok.returncode, 0, p_ok.stdout)
        reloaded2 = json.loads(plan_p.read_text(encoding="utf-8"))
        self.assertEqual(reloaded2["media"]["shared_broll"], str(self.vid_a))
        self.assertEqual(reloaded2["tracks"][0]["segments"][0]["src"], "broll_shot0")
        self.assertEqual(reloaded2["tracks"][0]["segments"][1]["src"], "shared_broll")

    # Item 8b: short subtitle split must NEVER overflow original [start, start + duration] window
    def test_item8b_short_subtitle_split_stays_within_original_window(self) -> None:
        segs = [
            {"text": "这是一条非常非常长的测试字幕需要被拆分成多段显示不能越界", "start": 1.0, "duration": 0.45},
            {"text": "下一条", "start": 1.45, "duration": 1.2},
        ]
        out_split, _ = subtitle_tools.process_subtitles(segs, single_line_mode="split", max_chars=8.0, min_seg_dur=0.65)
        split_children = [s for s in out_split if s["text"] != "下一条"]
        self.assertGreaterEqual(len(split_children), 2)
        first_start = split_children[0]["start"]
        last_end = round(split_children[-1]["start"] + split_children[-1]["duration"], 3)
        self.assertAlmostEqual(first_start, 1.0, places=3)
        self.assertLessEqual(last_end, 1.45, f"Split children overflowed original end 1.45s: {split_children}")
        # Check zero overlap across entire output
        for a, b in zip(out_split, out_split[1:]):
            self.assertLessEqual(round(a["start"] + a["duration"], 3), round(b["start"], 3) + 1e-6)

    # Item 8c: audio clamp_to_source summary duration matches actual draft duration
    def test_item8c_audio_clamp_summary_matches_actual_draft_duration(self) -> None:
        builder = str(SCRIPTS_DIR / "build_from_plan.py")
        plan_p = self.td / "clamp_audio.json"
        plan_p.write_text(json.dumps({
            "draft_name": "clamp_demo",
            "media": {"v1": str(self.vid_a), "a1": str(self.wav_short)},
            "tracks": [
                {"type": "video", "name": "V", "segments": [{"src": "v1", "duration": 1.0}]},
                {"type": "audio", "name": "A", "segments": [{"src": "a1", "start": 0.0, "duration": 5.0, "clamp_to_source": True}]},
            ],
        }), encoding="utf-8")
        p = subprocess.run([sys.executable, builder, "--plan", str(plan_p), "--root", str(self.root)], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        res = json.loads(p.stdout)
        content = json.loads((self.root / "clamp_demo" / "draft_content.json").read_text(encoding="utf-8"))
        actual_sec = round(content["duration"] / 1_000_000.0, 3)
        self.assertAlmostEqual(res["duration_sec"], actual_sec, delta=0.01)
        self.assertLess(res["duration_sec"], 2.0, "Clamped audio summary must not report unclamped 5.0s")

    # Item 9: environment identity & pinned lock file
    def test_item9_check_env_reports_loaded_script_and_lockfile_pins_commit(self) -> None:
        p = subprocess.run([sys.executable, str(SCRIPTS_DIR / "check_env.py"), "--root", str(self.root), "--json"], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        info = json.loads(p.stdout)
        self.assertEqual(Path(info["loaded_script"]).resolve(), (SCRIPTS_DIR / "check_env.py").resolve())
        self.assertEqual(Path(info["skill_dir"]).resolve(), REPO_ROOT.resolve())
        self.assertTrue(info.get("pyJianYingDraft_version"))
        lock_txt = (REPO_ROOT / "requirements.lock.txt").read_text(encoding="utf-8")
        self.assertIn("@1e228479dda361e312e85f6037002346cf6dca9a", lock_txt)


        # 9. Review follow-up edge cases (all 7 P1s + 2 migration edge cases)
    def test_review_p1_cross_draft_cache_prune_symlink_alias_split_title_and_timelines_pack(self) -> None:
        builder = str(SCRIPTS_DIR / "build_from_plan.py")
        dt = str(SCRIPTS_DIR / "draft_tools.py")

        # P1-1: Pruning Draft_A must NOT delete Resources file referenced by sibling Draft_B
        da = self.root / "Draft_A"
        db = self.root / "Draft_B"
        (da / "Resources").mkdir(parents=True)
        db.mkdir(parents=True)
        shared_asset = da / "Resources" / "shared_from_b.wav"
        orphan_a = da / "Resources" / "orphan_a.tmp"
        shared_asset.write_bytes(b"S" * 2048)
        orphan_a.write_bytes(b"O" * 2048)
        (da / "draft_content.json").write_text(json.dumps({"materials": {}, "tracks": []}), encoding="utf-8")
        (db / "draft_content.json").write_text(
            json.dumps({"materials": {"audios": [{"id": "a1", "path": str(shared_asset)}]}, "tracks": []}),
            encoding="utf-8",
        )
        audit = check_env.run_disk_audit(self.root, prune_target="Draft_A", confirm=True)
        self.assertTrue(audit["ok"])
        self.assertTrue(shared_asset.exists(), "Cross-draft referenced asset in Draft_A/Resources MUST be preserved")
        self.assertFalse(orphan_a.exists(), "Unreferenced file in Draft_A/Resources should be removed")

        # P1-6: Symlink draft alias inside draft_root must NOT overwrite sibling draft
        real_b = self.root / "real_b"
        real_b.mkdir()
        (real_b / "draft_content.json").write_text('{"real_b": true}', encoding="utf-8")
        alias_a = self.root / "alias_a"
        os.symlink(real_b, alias_a)
        alias_plan = self.td / "alias_plan.json"
        alias_plan.write_text(json.dumps({
            "draft_name": "alias_a",
            "media": {"v1": str(self.vid_a)},
            "tracks": [{"type": "video", "name": "V", "segments": [{"src": "v1", "duration": 1.0}]}],
        }), encoding="utf-8")
        p_al = subprocess.run([sys.executable, builder, "--plan", str(alias_plan), "--root", str(self.root), "--allow-replace"], capture_output=True, text=True)
        self.assertNotEqual(p_al.returncode, 0, "Symlink draft alias must be rejected")
        self.assertEqual((real_b / "draft_content.json").read_text(encoding="utf-8"), '{"real_b": true}')

        # P1-7: Split-line modifier (张三\n常务\n副主任) must FAIL strict leader title check in BOTH build_from_plan & check-leaders
        roster = self.td / "leaders_split.json"
        roster.write_text(json.dumps({
            "roster": [{"order": 1, "name": "张三", "title": "副主任", "clips": ["clip_a.mp4"]}],
        }, ensure_ascii=False), encoding="utf-8")
        split_plan = self.td / "leader_split_bad.json"
        split_plan.write_text(json.dumps({
            "draft_name": "leader_split_bad",
            "media": {"v1": str(self.vid_a)},
            "tracks": [
                {"type": "video", "name": "MainVideo", "segments": [{"src": "v1", "duration": 2.0}]},
                {"type": "text", "name": "LowerThirds", "segments": [{"text": "张三\n常务\n副主任", "start": 0.2, "duration": 1.5}]},
            ],
        }, ensure_ascii=False), encoding="utf-8")
        p_sp1 = subprocess.run([sys.executable, builder, "--plan", str(split_plan), "--root", str(self.root), "--leaders", str(roster)], capture_output=True, text=True)
        self.assertNotEqual(p_sp1.returncode, 0, "build_from_plan must reject split-line 常务\\n副主任")
        subprocess.run([sys.executable, builder, "--plan", str(split_plan), "--root", str(self.root)], check=True, capture_output=True)
        p_sp2 = subprocess.run([sys.executable, dt, "--root", str(self.root), "check-leaders", "leader_split_bad", "--roster", str(roster), "--json"], capture_output=True, text=True)
        self.assertNotEqual(p_sp2.returncode, 0, "check-leaders must reject split-line 常务\\n副主任")

        # Migration A: remap-paths --in-place --check-exists failure must NOT mutate original draft JSON
        orig_json_text = (self.root / "leader_split_bad" / "draft_content.json").read_text(encoding="utf-8")
        p_rm = subprocess.run(
            [
                sys.executable, dt, "--root", str(self.root), "remap-paths", "leader_split_bad",
                "--in-place", "--check-exists",
                "--map", f"{self.media_dir.resolve()}=/nonexistent_target_dir_xyz",
            ],
            capture_output=True, text=True,
        )
        self.assertNotEqual(p_rm.returncode, 0)
        self.assertEqual((self.root / "leader_split_bad" / "draft_content.json").read_text(encoding="utf-8"), orig_json_text)

        # Migration B: pack-draft must rewrite & verify Timelines/** media references too
        tl_sub = self.root / "leader_split_bad" / "Timelines" / "tl-001"
        tl_sub.mkdir(parents=True)
        (tl_sub / "draft_content.json").write_text(
            json.dumps({
                "materials": {"videos": [{"id": "tv1", "path": str(self.vid_b)}]},
                "tracks": [],
            }),
            encoding="utf-8",
        )
        bundle_tl = self.td / "bundle_with_tl"
        p_tl = subprocess.run([sys.executable, dt, "--root", str(self.root), "pack-draft", "leader_split_bad", "-o", str(bundle_tl), "--json"], capture_output=True, text=True)
        self.assertEqual(p_tl.returncode, 0, p_tl.stdout + p_tl.stderr)
        tl_packed = json.loads((bundle_tl / "Timelines" / "tl-001" / "draft_content.json").read_text(encoding="utf-8"))
        packed_path = tl_packed["materials"]["videos"][0]["path"]
        self.assertTrue(packed_path.startswith(str((bundle_tl / "media").resolve())), f"Timelines ref not rewritten: {packed_path}")
        self.assertTrue(Path(packed_path).exists())

    def test_review_p1_pause_lock_export_timeout_win_similar_name_and_shared_clip_resume(self) -> None:
        lock_file = self.td / "strict_focus.lock"
        os.environ["JIANYING_FOCUS_LOCK_PATH"] = str(lock_file)
        try:
            ui.ALLOW_FOREGROUND = True
            ui.FOCUS_GUARD = True
            ui.FOCUS_RESUME_AUTHORIZED = False
            ui._FG_ACTIVATED_ONCE = False
            ui._IN_FOCUS_GUARD_CHECK = False
            ui._EMIT_SINK = None
            ui._CURSOR_HIDDEN_SESSIONS.add(ui.SESSION)

            # P1-3: Active pause lock MUST block foreground click/hotkey even when JianyingPro IS frontmost
            ui._write_focus_pause_lock(reason="user_left_foreground", frontmost="Steam", stage="prev")
            with mock.patch.object(ui, "_is_jianying_frontmost", return_value=True), \
                 mock.patch.object(ui, "_frontmost_app_info", return_value=("剪映专业版", "com.lemon.lvpro")), \
                 mock.patch.object(ui.subprocess, "run") as m_run:
                with self.assertRaises(ui.FocusYieldedError) as ctx:
                    ui.cua_call("click", {"pid": 1, "window_id": 2, "x": 10, "y": 10})
                self.assertEqual(ctx.exception.reason, "focus_paused_lock")
                with self.assertRaises(ui.FocusYieldedError) as ctx2:
                    ui.cua_call("hotkey", {"pid": 1, "window_id": 2, "keys": ["cmd", "v"]})
                self.assertEqual(ctx2.exception.reason, "focus_paused_lock")
                m_run.assert_not_called()

            # P1-5: Windows OCR must NOT claim similar-named videos like demo_v2.mp4 or demo_backup.mp4
            win_dir = self.td / "win_similar"
            win_dir.mkdir()
            snap = ui._snapshot_mp4_dirs([win_dir])
            t0 = time.time()
            shutil.copyfile(self.vid_a, win_dir / "demo_v2.mp4")
            shutil.copyfile(self.vid_a, win_dir / "demo_backup.mp4")
            self.assertIsNone(
                ui._find_new_win_export_mp4([win_dir], snap, started_at=t0, draft_stem="demo"),
                "Must not claim demo_v2.mp4 or demo_backup.mp4 for draft 'demo'",
            )
            exact = win_dir / "demo.mp4"
            shutil.copyfile(self.vid_a, exact)
            self.assertEqual(
                ui._find_new_win_export_mp4([win_dir], snap, started_at=t0, draft_stem="demo"),
                exact.resolve(),
            )

            # P1-4: Export timeout MUST leave an unrelated existing MP4 untouched even if a partial/playable file appeared on disk
            ui._clear_focus_pause_lock()
            ui.FOCUS_RESUME_AUTHORIZED = True
            out_mp4 = self.td / "existing_good.mp4"
            shutil.copy2(self.vid_a, out_mp4)
            orig_bytes = out_mp4.read_bytes()
            timed_render = self.td / "fresh_timeout.mp4"
            exp_win = {"window_id": 77, "title": "导出-demo", "bounds": {"x": 0, "y": 0, "width": 700, "height": 500}}
            exp_state_running = {
                "elements": [{"label": "ExportOkBtn", "frame": {"x": 600.0, "y": 450.0, "w": 60.0, "h": 28.0}}],
                "observations": [{"value": str(timed_render)}],
            }

            def write_partial_on_click(*_a, **_k):
                # Simulate JianYing writing a partial file while export never finishes (no automationcloseBtn)
                shutil.copy2(self.vid_b, timed_render)
                os.utime(timed_render, None)

            args_to = argparse.Namespace(
                draft=None, backend="cua", res=None, fps=None,
                output_dir=None, dry_run=False, keep_open=False, wait=5.0,
                timeout=0.05, close_after=False, quit_after=False,
            )
            with mock.patch.object(ui, "IS_WIN", False), \
                 mock.patch.object(ui, "ensure_cua_daemon"), \
                 mock.patch.object(ui, "get_main_pid", return_value=1), \
                 mock.patch.object(ui, "classify_windows", return_value={"stage": "export_dialog", "export_window": exp_win, "editor_window": None}), \
                 mock.patch.object(ui, "cua_call", return_value=exp_state_running), \
                 mock.patch.object(ui, "click_frame_center", side_effect=write_partial_on_click):
                with self.assertRaises(ui.UIError) as ctx_to:
                    ui.cmd_export(args_to)
                self.assertIn("timed out", str(ctx_to.exception).lower())
            self.assertEqual(out_mp4.read_bytes(), orig_bytes, "Timeout with partial file must not affect existing MP4")

            # P1-2: Batch resume MUST reject Draft_B even when Draft_A & Draft_B share a clip and live draft_name is None
            saved_id = {"draft_name": "Draft_A", "timeline_clips": ["MTLSVideoP:intro.mp4", "MTLSVideoP:a_only.mp4"], "total_tc": "00:00:10:00"}
            live_b = {"pid": 1, "editor_window_id": 10, "draft_name": None, "timeline_clips": ["MTLSVideoP:intro.mp4", "MTLSVideoP:b_only.mp4"], "total_tc": "00:00:10:00"}
            with mock.patch.object(ui, "_detect_editor_draft_identity", return_value=live_b):
                with self.assertRaises(ui.UIError) as ctx_id:
                    ui._verify_batch_resume_draft_identity("Draft_A", saved_id)
                self.assertIn("mismatch", str(ctx_id.exception).lower())

            # Real-hardware regression: _select_combobox_popup_option must raise parent_win and ignore layer-0 main window
            exp_win_cb = {"window_id": 200, "title": "导出-demo", "layer": 0, "is_on_screen": True, "bounds": {"x": 400, "y": 100, "width": 640, "height": 700}}
            main_win_cb = {"window_id": 100, "title": "剪映专业版", "layer": 0, "is_on_screen": False, "bounds": {"x": 0, "y": 30, "width": 1440, "height": 880}}
            popup_win_cb = {"window_id": 300, "title": "", "layer": 8, "is_on_screen": True, "bounds": {"x": 840, "y": 360, "width": 280, "height": 300}}
            win_calls = {"n": 0}

            def fake_list_wins(_pid):
                win_calls["n"] += 1
                if win_calls["n"] <= 2:
                    return [exp_win_cb, main_win_cb]
                # After clicking, main editor becomes on-screen AND layer-8 popup appears
                return [exp_win_cb, {**main_win_cb, "is_on_screen": True}, popup_win_cb]

            raised_ids: list[int | None] = []

            def fake_cua_cb(tool, payload, **_k):
                if tool == "bring_to_front":
                    raised_ids.append(payload.get("window_id"))
                    return {"ok": True}
                if tool == "get_window_state":
                    if payload.get("window_id") == 300:
                        return {"observations": [{"label": "1080P", "frame": {"x": 850.0, "y": 400.0, "w": 120.0, "h": 24.0}}]}
                    return {"observations": [{"label": "MainWindowTitleBarExportBtn", "frame": {"x": 10.0, "y": 10.0, "w": 40.0, "h": 20.0}}]}
                return {"ok": True}

            with mock.patch.object(ui, "IS_WIN", False), \
                 mock.patch.object(ui, "ensure_jianying_frontmost"), \
                 mock.patch.object(ui, "list_jianying_windows", side_effect=fake_list_wins), \
                 mock.patch.object(ui, "cua_call", side_effect=fake_cua_cb), \
                 mock.patch.object(ui, "click_frame_center"), \
                 mock.patch.object(ui.time, "sleep"):
                chosen = ui._select_combobox_popup_option(1, exp_win_cb, {"x": 830.0, "y": 340.0, "w": 176.0, "h": 22.0}, "1080P")
            self.assertEqual(chosen, "1080P")
            self.assertIn(200, raised_ids, "Must explicitly bring_to_front(parent_win) above main editor window")

            # Real-hardware regression: pre-rendered MP4 renamed on ExportOkBtn click (pre-render mtime < t0, ctime >= t0)
            pr_mp4 = self.td / "prerender_renamed.mp4"
            shutil.copyfile(self.vid_a, pr_mp4)
            now_ts = time.time()
            # Simulate pre-render finished 3s before click (t0 = now_ts + 0.5, cmd_started_at = now_ts - 8.0)
            os.utime(pr_mp4, (now_ts - 3.0, now_ts - 3.0))
            info_pr = ui._verify_exported_mp4(
                pr_mp4,
                started_at=now_ts + 0.5,
                pre_render_since=now_ts - 8.0,
            )
            self.assertTrue(info_pr.get("probe_ok"))
            # Truly stale file predating cmd_export MUST still be rejected
            os.utime(pr_mp4, (now_ts - 60.0, now_ts - 60.0))
            with self.assertRaises(ui.UIError) as ctx_stale:
                ui._verify_exported_mp4(
                    pr_mp4,
                    started_at=now_ts + 0.5,
                    pre_render_since=now_ts - 8.0,
                )
            self.assertIn("predates", str(ctx_stale.exception).lower())
        finally:
            os.environ.pop("JIANYING_FOCUS_LOCK_PATH", None)

    def test_v180_modular_jy_ui_and_win11_home_ocr_scroll(self) -> None:
        # 1. Verify modular scripts/jy_ui/ decomposition and facade sync
        from jy_ui import batch as jy_batch, core as jy_core, export as jy_export, inspector as jy_inspector, timeline as jy_timeline
        self.assertIs(ui.core, jy_core)
        self.assertIs(ui.timeline, jy_timeline)
        self.assertIs(ui.export, jy_export)
        self.assertIs(ui.inspector, jy_inspector)
        self.assertIs(ui.batch, jy_batch)

        # 2. Verify pluggable export backend registry
        called_custom: list[str] = []

        def fake_backend(args):
            called_custom.append(str(args.draft))
            return 0

        ui.register_export_backend("custom_headless", fake_backend)
        try:
            rc = ui.cmd_export(argparse.Namespace(backend="custom_headless", draft="demo_headless"))
            self.assertEqual(rc, 0)
            self.assertEqual(called_custom, ["demo_headless"])
        finally:
            ui.EXPORT_BACKENDS.pop("custom_headless", None)

        # 3. Verify Win11 Home OCR DPI-aware tall resize, valid scroll schema (no delta_y), and ellipsis/1<->l matching
        scroll_payloads: list[dict] = []
        resize_payloads: list[dict] = []
        ocr_calls = {"n": 0}
        home_win = {"window_id": 100, "title": "剪映专业版", "bounds": {"x": -100, "y": 30, "width": 2200, "height": 900}, "is_on_screen": True}
        ed_win = {"window_id": 200, "title": "剪映专业版", "bounds": {"x": 0, "y": 0, "width": 1920, "height": 1080}, "is_on_screen": True}
        clicked = {"done": False}

        def fake_cua(tool, payload, **_k):
            if tool == "get_screen_size":
                return {"width": 1920, "height": 1080, "scale_factor": 2.0}
            if tool == "set_window_frame":
                resize_payloads.append(payload)
                return {"ok": True}
            if tool == "get_window_state":
                return {"observations": []}
            if tool == "scroll":
                scroll_payloads.append(payload)
                return {"ok": True}
            if tool == "click":
                clicked["done"] = True
                return {"ok": True}
            return {"ok": True}

        def fake_win_ocr(_pid, _wid):
            ocr_calls["n"] += 1
            if ocr_calls["n"] == 1:
                return ({"screenshot_width": 2200, "screenshot_height": 1850}, [{"text": "发现更多", "x": 400, "y": 400, "w": 120, "h": 30}], "")
            return (
                {"screenshot_width": 2200, "screenshot_height": 1850},
                [
                    {"text": "本地草稿", "x": 380, "y": 1100, "w": 120, "h": 30},
                    {"text": "vl6wi...utest", "x": 420, "y": 1400, "w": 180, "h": 28},
                ],
                "",
            )

        def fake_list_wins(_pid):
            return [home_win, ed_win] if clicked["done"] else [home_win]

        with mock.patch.object(ui, "IS_WIN", True), \
             mock.patch.object(ui, "IS_MAC", False), \
             mock.patch.object(ui, "ALLOW_FOREGROUND", True), \
             mock.patch.object(ui, "ensure_cua_daemon"), \
             mock.patch.object(ui, "get_main_pid", return_value=99), \
             mock.patch.object(ui, "_dismiss_blocking_modals"), \
             mock.patch.object(ui, "_close_known_popups"), \
             mock.patch.object(ui, "activate_app"), \
             mock.patch.object(ui, "classify_windows", return_value={"home_window": home_win, "editor_window": None}), \
             mock.patch.object(ui, "list_jianying_windows", side_effect=fake_list_wins), \
             mock.patch.object(ui, "cua_call", side_effect=fake_cua), \
             mock.patch.object(ui, "_win_ocr_window", side_effect=fake_win_ocr), \
             mock.patch.object(ui.time, "sleep"):
            res = ui._open_draft_internal("v16_win11_gpu_test", wait_sec=5.0)
        self.assertTrue(res["ok"])
        self.assertEqual(res["editor_window_id"], 200)
        self.assertTrue(resize_payloads and resize_payloads[0]["height"] >= 1800, "Must resize tall on 4K 200% DPI")
        self.assertEqual(len(scroll_payloads), 1)
        self.assertEqual(scroll_payloads[0].get("direction"), "down")
        self.assertIn("amount", scroll_payloads[0])
        self.assertNotIn("delta_y", scroll_payloads[0], "Must use valid cua-driver scroll schema (direction/amount)")

    def test_v181_checkbox_fallback_export_resilience_and_portrait_trim(self) -> None:
        # 1. Inspector: 6.0pt fallback offset & JianYing 11.9 super-resolution / quality-enhance label mapping
        from PIL import Image, ImageDraw
        self.assertIn("超清画质", ui.WIN_GROUP_LABELS["automationqualityenhancegroup"])
        self.assertIn("补分辨率", ui.WIN_GROUP_LABELS["automationsuperresolutiongroup"])

        blank_png = self.td / "blank_inspector.png"
        Image.new("RGB", (400, 400), (30, 30, 30)).save(blank_png)
        cands, aligned = ui._resolve_checkbox_click_candidates(
            str(blank_png),
            {"x": 0.0, "y": 0.0, "width": 400.0, "height": 400.0},
            1.0,
            1.0,
            {"label": "automationqualityEnhanceGroup", "frame": {"x": 100.0, "y": 100.0, "w": 180.0, "h": 24.0}},
            [],
            was_checked=False,
            cyan_centroid=None,
        )
        self.assertIsNone(aligned)
        self.assertEqual(cands[0], (6.0, 0.0), "6.0pt checkbox centroid must be first fallback when no cyan peer exists")

        # 2. Export: idempotent combobox skip when Export dialog already displays target 1080P & 30fps
        exp_win = {"window_id": 88, "title": "导出-v181", "bounds": {"x": 0.0, "y": 0.0, "width": 700.0, "height": 600.0}}
        out_mp4 = self.td / "v181_out.mp4"
        exp_state_init = {
            "elements": [{"label": "ExportOkBtn", "frame": {"x": 600.0, "y": 540.0, "w": 60.0, "h": 28.0}}],
            "observations": [
                {"label": "ExportSharpnessInput", "value": "1080P", "frame": {"x": 420.0, "y": 200.0, "w": 160.0, "h": 28.0}},
                {"label": "FrameRateInput", "value": "30", "frame": {"x": 420.0, "y": 280.0, "w": 160.0, "h": 28.0}},
                {"value": str(out_mp4)},
            ],
        }
        exp_state_done = {
            "elements": [{"label": "automationcloseBtn", "frame": {"x": 600.0, "y": 540.0, "w": 60.0, "h": 28.0}}],
            "observations": [],
        }

        # 3 & 4. Export polling: survive transient cua-driver socket disconnect (os error 61) + auto-click "继续导出" modal
        self.assertTrue(ui._is_transient_cua_error(ui.UIError("connect to cua-driver.sock: Connection refused (os error 61)")))
        self.assertFalse(ui._is_transient_cua_error(ui.UIError("ExportOkBtn not found")))

        confirm_win = {
            "window_id": 99,
            "title": "",
            "layer": 8,
            "bounds": {"x": 528.0, "y": 369.0, "width": 353.0, "height": 145.0},
        }
        list_calls = {"n": 0}
        daemon_restarts = {"n": 0}
        confirm_clicks = []

        def fake_list_wins(_pid):
            list_calls["n"] += 1
            if list_calls["n"] == 1:
                raise ui.UIError("cua-driver list_windows failed (1): Connection refused (os error 61)")
            if list_calls["n"] == 2:
                return [exp_win, confirm_win]
            return [exp_win]

        def fake_ensure_daemon():
            daemon_restarts["n"] += 1

        def fake_cua(tool, payload=None, allow_fail=False):
            payload = payload or {}
            if tool == "get_window_state":
                if payload.get("window_id") == 99:
                    return {
                        "elements": [{"label": "继续导出", "frame": {"x": 790.0, "y": 470.0, "w": 72.0, "h": 28.0}}],
                        "observations": [{"label": "当前有任务执行中"}],
                    }
                if list_calls["n"] == 0:
                    return exp_state_init
                if len(confirm_clicks) >= 1:
                    shutil.copyfile(self.vid_a, out_mp4)
                    return exp_state_done
                return exp_state_init
            return {"ok": True}

        def fake_click_center(_pid, win, frame, **_k):
            if win.get("window_id") == 99:
                confirm_clicks.append(frame)

        args_exp = argparse.Namespace(
            draft=None, backend="cua", res="1080p", fps="30",
            output_dir=None, dry_run=False, keep_open=False, wait=5.0,
            timeout=15.0, close_after=False, quit_after=False,
        )
        ui._EMIT_SINK = []
        try:
            with mock.patch.object(ui, "IS_WIN", False), \
                 mock.patch.object(ui, "ensure_cua_daemon", side_effect=fake_ensure_daemon), \
                 mock.patch.object(ui, "get_main_pid", return_value=1), \
                 mock.patch.object(ui, "classify_windows", return_value={"stage": "export_dialog", "export_window": exp_win, "editor_window": None}), \
                 mock.patch.object(ui, "list_jianying_windows", side_effect=fake_list_wins), \
                 mock.patch.object(ui, "cua_call", side_effect=fake_cua), \
                 mock.patch.object(ui, "click_frame_center", side_effect=fake_click_center), \
                 mock.patch.object(ui, "_select_combobox_popup_option") as m_combo, \
                 mock.patch.object(ui, "_verify_exported_mp4", return_value={"path": str(out_mp4), "probe_ok": True}), \
                 mock.patch.object(ui.time, "sleep"):
                rc = ui.cmd_export(args_exp)
            self.assertEqual(rc, 0)
            m_combo.assert_not_called()
            self.assertGreaterEqual(daemon_restarts["n"], 2, "Must call ensure_cua_daemon on transient socket error")
            self.assertEqual(len(confirm_clicks), 1, "Must auto-click '继续导出' confirmation modal exactly once")
        finally:
            ui._EMIT_SINK = None

        # 5. Preview frames: auto-trim portrait pillarbox bars while leaving full-width 16:9 untouched
        portrait_shot = self.td / "portrait_player.png"
        im_p = Image.new("RGB", (600, 400), (20, 20, 20))
        d_p = ImageDraw.Draw(im_p)
        d_p.rectangle([210, 40, 390, 395], fill=(220, 200, 180))
        im_p.save(portrait_shot)
        nx, ny, nw, nh, did_trim = ui._detect_player_content_box(portrait_shot, 0, 0, 600, 400)
        self.assertTrue(did_trim, "Portrait video inside dark 16:9 player must be auto-trimmed")
        self.assertLess(nw, 220)
        self.assertGreater(nh, 300)

        landscape_shot = self.td / "landscape_player.png"
        im_l = Image.new("RGB", (600, 400), (140, 160, 180))
        im_l.save(landscape_shot)
        lx, ly, lw, lh, did_trim_l = ui._detect_player_content_box(landscape_shot, 0, 0, 600, 400)
        self.assertFalse(did_trim_l, "Full-width 16:9 landscape player must not be trimmed")
        self.assertEqual((lx, ly, lw, lh), (0, 0, 600, 400))

    def test_v182_visual_gray_and_cyan_checkbox_box_detector_immune_to_vip_diamond(self) -> None:
        from PIL import Image, ImageDraw
        shot = self.td / "inspector_vip_rows.png"
        im = Image.new("RGB", (400, 260), (38, 38, 38))
        d = ImageDraw.Draw(im)
        # Row 1 (checked cyan 24x24 square at x=20..43, y=30..53 -> center (31.5, 41.5))
        d.rounded_rectangle([20, 30, 43, 53], radius=5, fill=(0, 193, 205))
        d.line([(26, 42), (31, 47), (38, 36)], fill=(255, 255, 255), width=3)
        # Row 2 (unchecked gray 24x24 square at x=20..43, y=130..153 -> center (31.5, 141.5))
        # PLUS a cyan VIP diamond icon to its right (x=190..215, y=130..153) to verify diamond immunity!
        d.rounded_rectangle([20, 130, 43, 153], radius=5, fill=(81, 81, 81))
        d.polygon([(195, 132), (210, 132), (215, 140), (202, 153), (190, 140)], fill=(0, 205, 220))
        im.save(shot)

        bounds = {"x": 0.0, "y": 0.0, "width": 200.0, "height": 130.0}
        b1 = ui._detect_checkbox_box_in_png(
            str(shot), bounds, 2.0, 2.0,
            {"x": 10.0, "y": 15.0, "w": 160.0, "h": 14.0},
            pixel_box=(0, 10, 300, 75),
        )
        self.assertIsNotNone(b1)
        self.assertTrue(b1["checked"])
        self.assertAlmostEqual(b1["cx"], 31.5, delta=1.0)
        self.assertAlmostEqual(b1["cy"], 41.5, delta=1.0)

        b2 = ui._detect_checkbox_box_in_png(
            str(shot), bounds, 2.0, 2.0,
            {"x": 10.0, "y": 65.0, "w": 160.0, "h": 14.0},
            pixel_box=(0, 110, 300, 175),
        )
        self.assertIsNotNone(b2)
        self.assertFalse(b2["checked"], "Must detect unchecked gray box, NOT right-side cyan VIP diamond")
        self.assertAlmostEqual(b2["cx"], 31.5, delta=1.0)
        self.assertAlmostEqual(b2["cy"], 141.5, delta=1.0)

        # Also verify _resolve_checkbox_click_candidates puts exact visual gray box center first even with offset AX frame
        cands, aligned = ui._resolve_checkbox_click_candidates(
            str(shot), bounds, 2.0, 2.0,
            {"label": "automationqualityEnhanceGroup", "frame": {"x": 22.0, "y": 65.0, "w": 160.0, "h": 14.0}},
            [],
            was_checked=False,
            cyan_centroid=None,
        )
        # Box cx=31.5px -> 15.75pt; frame.x=22.0pt -> expected negative x_offset -6.25pt (left of text frame!)
        self.assertAlmostEqual(aligned, -6.25, delta=0.6)
        self.assertAlmostEqual(cands[0][0], -6.25, delta=0.6)

        # Windows 4K 200% DPI OCR path: label at x=1600, h=28 (dpi_scale=2.0); gray checkbox 34px to the left at x=1554..1577
        win_pre = self.td / "win4k_pre.png"
        win_post = self.td / "win4k_post.png"
        for fp, color in ((win_pre, (81, 81, 81)), (win_post, (0, 193, 205))):
            wim = Image.new("RGB", (2000, 1200), (38, 38, 38))
            wd = ImageDraw.Draw(wim)
            wd.rounded_rectangle([1554, 412, 1577, 435], radius=5, fill=color)
            wim.save(fp)

        win_clicks = []
        ocr_stage = {"n": 0}

        def fake_win_ocr(_pid, _wid):
            ocr_stage["n"] += 1
            shot_p = str(win_post if win_clicks else win_pre)
            return (
                {"screenshot_width": 2000, "screenshot_height": 1200},
                [{"text": "超清画质", "x": 1600, "y": 410, "w": 112, "h": 28}],
                shot_p,
            )

        def fake_win_cua(tool, payload=None, allow_fail=False):
            if tool == "click":
                win_clicks.append((payload["x"], payload["y"]))
            return {"ok": True}

        ed_win = {"window_id": 500, "bounds": {"x": 0.0, "y": 0.0, "width": 2000.0, "height": 1200.0}}
        with mock.patch.object(ui, "_win_ocr_window", side_effect=fake_win_ocr), \
             mock.patch.object(ui, "cua_call", side_effect=fake_win_cua), \
             mock.patch.object(ui, "_record_script_cursor"), \
             mock.patch.object(ui.time, "sleep"):
            wres = ui._toggle_right_panel_group_win_ocr(
                10, ed_win, [{"label": "WIN_OCR:clip1"}],
                panel_used="video_screen", sub_tab="base",
                group_name="automationqualityEnhanceGroup",
                option_label=None, desired_state="on",
            )
        self.assertTrue(wres["ok"])
        self.assertTrue(wres["verified_checked"])
        self.assertEqual(len(win_clicks), 1, "Must hit 4K 200% DPI gray checkbox center on first click")
        # Exact box center is (1565.5, 423.5) — far left of old broken hit['x']-18=1582!
        self.assertAlmostEqual(win_clicks[0][0], 1566, delta=2)
        self.assertAlmostEqual(win_clicks[0][1], 424, delta=2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
