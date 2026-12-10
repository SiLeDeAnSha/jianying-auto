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


def snapshot(duration="00:01:49:00", name="Copy"):
    return {"pid": 12, "editor_window_id": 9, "draft_name": name,
            "total_tc": duration, "timeline_clips": ["MTLSVideoP:a.mp4"]}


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
