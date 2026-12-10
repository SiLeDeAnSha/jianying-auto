"""Regression tests that never open or write an actual JianYing draft."""
import argparse
import json
import sys
from pathlib import Path
from unittest.mock import Mock, patch

import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import build_from_plan as builder
from jy_ui import batch, core, inspector, timeline


def clip(label, x=100, y=500, w=80, h=20, **extra):
    return {"label": label, "frame": {"x": x, "y": y, "w": w, "h": h}, **extra}


def snapshot(duration="00:01:49:00", name="Copy", *, clips=None, verified=True, viewport=None, window=9):
    observations = [clip("MTLSVideoP:a.mp4")] if clips is None else clips
    return {"pid": 12, "editor_window_id": window, "draft_name": name,
            "draft_name_verified": verified, "total_tc": duration,
            "timeline_fingerprint": timeline._timeline_fingerprint(observations),
            "timeline_viewport": viewport if viewport is not None else (0, 0, 1200, 800)}


class TestTimelineSafety(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_outgoing_transition_on_protected_cut_is_rejected(self):
        good = {"_label": "outgoing", "hard_cut_tail": True}
        later = {"_label": "later", "transition": "叠化"}
        builder._validate_hard_cut_tails([good, later])
        with self.assertRaisesRegex(ValueError, "hard_cut_tail conflicts"):
            builder._validate_hard_cut_tails([{**good, "transition": {"name": "叠化", "duration": .35}}])
        with self.assertRaisesRegex(ValueError, "must be true or false"):
            builder._validate_hard_cut_tails([{**good, "hard_cut_tail": "false"}])


    def test_build_blocks_protected_tail_before_writing(self):
        tmp_path = Path(self.tmp.name)
        plan = {"draft_name": "must-not-exist", "tracks": [{"type": "video", "segments": [
            {"src": "not-needed.mp4", "duration": 1, "hard_cut_tail": True, "transition": "叠化"},
            {"src": "also-not-needed.mp4", "duration": 1},
        ]}]}
        with self.assertRaisesRegex(ValueError, "hard_cut_tail conflicts"):
            builder.build_draft(plan, argparse.Namespace(root=str(tmp_path), dry_run=False, allow_replace=False))
        assert list(tmp_path.iterdir()) == []


    def test_escape_after_inspector_even_when_it_errors(self):
        with patch.object(inspector, "_clear_clip_selection") as clear:
            with inspector._inspector_selection(12, {"window_id": 9}):
                pass
            clear.assert_called_once()
            clear.reset_mock()
            with self.assertRaisesRegex(core.UIError, "side panel"):
                with inspector._inspector_selection(12, {"window_id": 9}):
                    raise core.UIError("side panel")
            clear.assert_called_once()
            clear.reset_mock()
            with self.assertRaises(core.FocusYieldedError):
                with inspector._inspector_selection(12, {"window_id": 9}):
                    raise core.FocusYieldedError(frontmost="Other", stage="panel", reason="user_left_foreground")
            clear.assert_not_called()


    def test_seek_rolls_back_at_most_once_then_stops(self):
        before, lost = snapshot(), snapshot("00:00:18:00")
        with patch.object(core, "FOCUS_GUARD", True), \
             patch.object(timeline, "_is_jianying_frontmost", return_value=True), \
             patch.object(timeline, "check_focus_guard"), \
             patch.object(timeline, "_detect_editor_draft_identity", side_effect=[lost, before]), \
             patch.object(timeline, "cua_call", return_value={}) as cua, \
             patch.object(timeline.time, "sleep"):
            with self.assertRaisesRegex(timeline.TimelineSafetyError, "Undo restored"):
                timeline._verify_timeline_length(before, lost, undo_once=True)
            cua.assert_called_once()
            assert cua.call_args.args[1]["keys"] == [core.PRIMARY_MOD, "z"]


    def test_no_blind_undo(self):
        for other in (snapshot("00:00:18:00", "Different"), snapshot(None), snapshot("00:02:00:00")):
            with self.subTest(other=other), patch.object(timeline, "cua_call") as cua:
                with self.assertRaisesRegex(timeline.TimelineSafetyError, "without sending Undo"):
                    timeline._verify_timeline_length(snapshot(), other, undo_once=True)
                cua.assert_not_called()


    def test_same_duration_replacement_in_any_track_stops_without_undo(self):
        for category in ("Video", "Audio", "Text", "Effect", "Filter", "Sticker", "Transition"):
            with self.subTest(category=category), patch.object(timeline, "cua_call") as cua:
                other = clip("MTLSVideoP:anchor.mp4", x=400)
                before = snapshot(clips=[clip(f"MTLS{category}P:Original", y=540), other])
                after = snapshot(clips=[clip(f"MTLS{category}P:Replacement", y=540), other])
                with self.assertRaisesRegex(timeline.TimelineSafetyError, "clips or their positions changed"):
                    timeline._verify_timeline_length(before, after, undo_once=True)
                cua.assert_not_called()

    def test_same_label_repeated_clips_distinguished_by_position(self):
        before = snapshot(clips=[
            clip("MTLSVideoP:a.mp4"), clip("MTLSVideoP:a.mp4", x=300), clip("MTLSAudioP:music", y=545),
        ])
        after = snapshot(clips=[
            clip("MTLSVideoP:a.mp4"), clip("MTLSVideoP:a.mp4", x=380), clip("MTLSAudioP:music", y=545),
        ])
        with patch.object(timeline, "cua_call") as cua:
            with self.assertRaisesRegex(timeline.TimelineSafetyError, "clips or their positions changed"):
                timeline._verify_timeline_length(before, after, undo_once=True)
            cua.assert_not_called()

    def test_selection_tokens_reordering_and_small_frame_jitter_are_ignored(self):
        before = snapshot(clips=[
            clip("MTLSVideoP:a.mp4", selected=True, ax_id="transient-A"),
            clip("MTLSAudioP:voice", y=545),
            {"label": "currentProgress|00:00:00:00"},
        ])
        after = snapshot(clips=[
            {"label": "currentProgress|00:00:03:00"},
            clip("MTLSAudioP:voice", x=101, y=545),
            clip("MTLSVideoP:a.mp4", selected=False, ax_id="transient-B"),
        ])
        timeline._verify_timeline_length(before, after, undo_once=True)

    def test_incomplete_or_displaced_view_does_not_cause_undo(self):
        for alternative in (
            snapshot(clips=[]),
            snapshot(clips=[{"label": "MTLSAudioP:loading"}]),
            snapshot(clips=[clip("MTLSVideoP:a.mp4", x=150)]),
            snapshot(viewport=(0, 0, 1160, 800)),
            snapshot(window=8),
            snapshot("00:00:18:00", clips=[]),
            snapshot("00:00:18:00", verified=False),
        ):
            with self.subTest(alternative=alternative), patch.object(timeline, "cua_call") as cua:
                with self.assertRaisesRegex(timeline.TimelineSafetyError, "without sending Undo"):
                    timeline._verify_timeline_length(snapshot(), alternative, undo_once=True)
                cua.assert_not_called()

    def test_undo_not_attempted_if_active_window_changes_at_recheck(self):
        before, lost = snapshot(), snapshot("00:00:18:00")
        with patch.object(core, "FOCUS_GUARD", True), \
             patch.object(timeline, "_is_jianying_frontmost", return_value=True), \
             patch.object(timeline, "check_focus_guard"), \
             patch.object(timeline, "_detect_editor_draft_identity", return_value=snapshot("00:00:18:00", window=8)), \
             patch.object(timeline, "cua_call") as cua:
            with self.assertRaisesRegex(timeline.TimelineSafetyError, "no Undo sent"):
                timeline._verify_timeline_length(before, lost, undo_once=True)
            cua.assert_not_called()

    def test_undo_requires_restored_clips_not_only_restored_duration(self):
        before, lost = snapshot(), snapshot("00:00:18:00")
        restored_wrong = snapshot(clips=[clip("MTLSVideoP:different.mp4")])
        with patch.object(core, "FOCUS_GUARD", True), \
             patch.object(timeline, "_is_jianying_frontmost", return_value=True), \
             patch.object(timeline, "check_focus_guard"), \
             patch.object(timeline, "_detect_editor_draft_identity", side_effect=[lost, restored_wrong]), \
             patch.object(timeline, "cua_call", return_value={}) as cua, \
             patch.object(timeline.time, "sleep"):
            with self.assertRaisesRegex(timeline.TimelineSafetyError, "Undo did not verify restoration"):
                timeline._verify_timeline_length(before, lost, undo_once=True)
            cua.assert_called_once()

    def test_ruler_refuses_stale_window_or_changed_clips_during_seek(self):
        obs = [clip("MTLSVideoP:a.mp4", y=600, w=800, h=40), clip("MTLSTextP:Text", y=566)]
        progress = {"obs": obs, "total_tc": "00:01:49:00", "current_tc": "00:00:00:00",
                    "total_sec": 109.0, "current_sec": 0.0}
        window = {"window_id": 9, "bounds": {"x": 0, "y": 0, "width": 1200, "height": 800}}
        baseline = snapshot(clips=obs)
        before_wrong_window = {**baseline, "editor_window_id": 8}
        changed_after = snapshot(clips=[obs[0], clip("MTLSTextP:Unexpected", y=566)])
        for identity, clicks in (([before_wrong_window], 0), ([baseline, changed_after], 1)):
            with self.subTest(clicks=clicks), patch.object(timeline, "_zoom_timeline_fit", return_value=True), \
                 patch.object(timeline, "_read_timeline_progress", return_value=progress), \
                 patch.object(timeline, "_clear_clip_selection"), \
                 patch.object(timeline, "_detect_editor_draft_identity", side_effect=identity), \
                 patch.object(timeline, "click_frame_center") as click, patch.object(timeline, "cua_call") as cua, \
                 patch.object(timeline.time, "sleep"):
                with self.assertRaises(timeline.TimelineSafetyError):
                    timeline._seek_timeline(12, window, target_sec=5.0)
                self.assertEqual(click.call_count, clicks)
                cua.assert_not_called()

    def test_timeline_safety_stops_batch_even_with_continue_on_error(self):
        tmp_path = Path(self.tmp.name)
        path = tmp_path / "ops.json"
        path.write_text(json.dumps({"ops": [{"op": "seek", "to": "1"}, {"op": "sleep", "seconds": 0}]}))
        dispatch = Mock(side_effect=timeline.TimelineSafetyError("unsafe"))
        with patch.object(batch, "_dispatch_batch_step", dispatch), patch.object(batch, "_emit", return_value=1):
            assert batch.cmd_batch(argparse.Namespace(ops=str(path), dry_run=False, resume=False,
                                                      checkpoint=None, continue_on_error=True)) == 1
        dispatch.assert_called_once()
        checkpoint = json.loads(path.with_suffix(".checkpoint.json").read_text())
        assert checkpoint["completed_indices"] == []
        self.assertTrue(checkpoint["timeline_safety_stop"])
        with self.assertRaisesRegex(timeline.TimelineSafetyError, "fresh batch"):
            batch.cmd_batch(argparse.Namespace(ops=str(path), dry_run=False, resume=True,
                                               checkpoint=None, continue_on_error=True))
