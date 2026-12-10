"""Offline footage screening, opening ranking, and source-rate regression tests."""
from __future__ import annotations

import csv
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from test_decision_screener import SCRIPTS_DIR, _make_item
import decision_screener as ds


class TestScreenRefactor(unittest.TestCase):
    def run_cli(self, script, *args):
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPTS_DIR / script), *map(str, args)],
            capture_output=True, text=True, check=True, timeout=20,
        )

    def test_detail_protection_has_a_veto_boundary(self):
        rubric = ds.load_rubric()
        cases = [
            _make_item("book-1", "book-1.mp4", "/demo/book-1.mp4", role="object_detail",
                       aesthetics=2.56, usability=2.07, dead=.384, exposure=.127, motion="static"),
            _make_item("book-2", "book-2.mp4", "/demo/book-2.mp4", role="object_detail",
                       aesthetics=2.79, usability=1.88, dead=.505, exposure=.145, motion="static"),
            _make_item("screen", "screen.mp4", "/demo/screen.mp4", role="text_signage",
                       aesthetics=2.60, usability=1.94, blur=.351, dead=.156, exposure=.313, motion="static"),
        ]
        cases.append(_make_item("book-3", "book-3.mp4", "/demo/book-3.mp4", role="object_detail",
                                aesthetics=2.69, usability=1.76, dead=.321, shaky=.325, motion="smooth_move"))
        for item in cases:
            for preset in ("qc_cleanup", "broll_clean"):
                with self.subTest(clip=item["clip_id"], preset=preset):
                    sc = ds.compute_preset_score(item, rubric, preset)
                    self.assertNotEqual(sc["tier"], "D")
                    self.assertFalse(ds.build_catalog_updates([item], rubric, preset)[0].get("exclude"))
        self.assertTrue(ds.compute_preset_score(cases[0], rubric, "qc_cleanup")["detail_review"])

        hard = _make_item("hard", "hard.mp4", "/demo/hard.mp4", role="object_detail", blur=.85, dead=.81)
        score = ds.compute_preset_score(hard, rubric, "qc_cleanup")
        self.assertEqual(score["tier"], "D")
        self.assertTrue(score["veto_reasons"])
        static_unintentional = _make_item("dead", "dead.mp4", "/demo/dead.mp4", role="unusable_misc",
                                         motion="static", dead=.70, aesthetics=2.56, usability=2.07)
        static_unintentional["tags"] = ["教材"]
        self.assertFalse(ds.compute_preset_score(static_unintentional, rubric, "qc_cleanup")["detail_review"])
        self.assertEqual(ds.compute_preset_score(static_unintentional, rubric, "qc_cleanup")["tier"], "D")

    def test_recompute_opening_cli_offline(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw = root / "raw.json"
            moving = _make_item("people", "people.mp4", "/demo/people.mp4",
                                aesthetics=3.9, usability=3.8, energy=4.2, hook=4.1)
            moving["src_fps"] = 50
            paper = _make_item("paper", "paper.mp4", "/demo/paper.mp4", role="text_signage",
                               aesthetics=2.9, usability=3.0, energy=1.2, hook=1.3, motion="static")
            raw.write_text(json.dumps({"items": [paper, moving]}), encoding="utf-8")
            out = root / "rerank"
            result = json.loads(self.run_cli("decision_screener.py", "recompute", "--raw", raw,
                                             "--preset", "opening_hook", "--out-dir", out).stdout)
            self.assertEqual(result["est_cost_usd"], 0.0)
            self.assertEqual(result["opening_shortlist"][0]["file"], "people.mp4")
            self.assertTrue(result["opening_shortlist"][0]["can_slowmo"])
            with Path(result["ranking_csv"]).open(encoding="utf-8-sig", newline="") as f:
                first = next(csv.DictReader(f))
            self.assertEqual(first["file"], "people.mp4")
            self.assertEqual(first["suggested_slowmo_speed"], "0.6")
            self.assertIn("detailReview", Path(result["review_html"]).read_text(encoding="utf-8"))

    def test_calibration_matches_only_selected_unique_proxy_basenames(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            draft = root / "plan_v11.json"
            raw = root / "raw.json"
            data = {"media": {"opening": "proxy/scene_v10.mp4", "other": "proxy/same_v10.mp4",
                              "unused": "proxy/unused_v10.mp4"}, "media_root": str(root),
                    "tracks": [{"type": "video", "segments": [{"src": "opening"}, {"src": "other"}]}]}
            draft.write_text(json.dumps(data), encoding="utf-8")
            items = [_make_item(s, name, str(root / path)) for s,name,path in [
                ("a", "scene.mov", "source/scene.mov"), ("b", "same.mp4", "source/same.mp4"),
                ("c", "same.mov", "another/same.mov"), ("d", "unused.mov", "source/unused.mov"),
            ]]
            raw.write_text(json.dumps({"rubric": ds.load_rubric(), "items": items}), encoding="utf-8")
            result = json.loads(self.run_cli("decision_screener.py", "calibrate", "--raw", raw,
                                             "--draft", draft, "--proxy-suffix", "_v10").stdout)
            self.assertEqual(result["positive_count"], 1)
            self.assertEqual(result["negative_count"], 3)
            self.assertEqual(result["source_matches"]["proxy_suffix"], 1)
            self.assertEqual(result["source_matches"]["ambiguous"], 1)
            self.assertFalse(ds.calibrate_preset_from_draft(raw, draft)["ok"])

    def test_high_frame_rate_hint_keeps_timeline_frame_budget(self):
        self.assertEqual(ds.slowmo_hint("50/1", 30)["suggested_slowmo_speed"], .6)
        self.assertEqual(ds.slowmo_hint(48, 30)["suggested_slowmo_speed"], .625)
        self.assertTrue(ds.slowmo_hint("60000/1001", 25)["can_slowmo"])
        self.assertFalse(ds.slowmo_hint("30/1", 25)["can_slowmo"])
        self.assertFalse(ds.slowmo_hint("60/1", 60)["can_slowmo"])
        self.assertIsNone(ds.slowmo_hint("0/0", 30)["src_fps"])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg and ffprobe required")
    def test_plan_cli_suggests_slowmo_only_for_muted_shot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "fifty.mp4"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=blue:s=160x90:r=50:d=1.5",
                            "-c:v", "mpeg4", "-y", str(src)], check=True, timeout=20)
            self.assertEqual(ds.probe_video_meta(src, "ffprobe")["src_fps"], 50)
            plan = root / "plan.json"
            seg = {"src": "old.mp4", "duration": 2, "volume": 0}
            data = {"fps": 30, "tracks": [{"type": "video", "segments": [seg]}]}
            plan.write_text(json.dumps(data), encoding="utf-8")
            args = ("plan_tools.py", "suggest-alternatives", "--plan", plan, "--index", 0,
                    "--pool", src, "--prefer-slowmo")
            muted = json.loads(self.run_cli(*args).stdout)
            self.assertTrue(muted["candidates"][0]["can_slowmo"])
            self.assertEqual(muted["candidates"][0]["recommended_playback_speed"], .6)
            self.assertIn("--speed 0.6", muted["candidates"][0]["replace_cmd"])
            seg["volume"] = 1
            plan.write_text(json.dumps(data), encoding="utf-8")
            audible = json.loads(self.run_cli(*args).stdout)
            self.assertFalse(audible["candidates"])


if __name__ == "__main__":
    unittest.main()
