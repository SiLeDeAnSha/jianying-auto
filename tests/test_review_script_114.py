"""Review script exports the spoken text rather than editing notes or timecodes."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from review_script import export_script


class TestReviewScript(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def write(self, filename, data):
        path = self.root / filename
        path.write_text(data if isinstance(data, str) else json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return path

    def cli(self, *args):
        return subprocess.run([sys.executable, "-B", str(ROOT / "scripts/subtitle_tools.py"), "export-script", *map(str, args)],
                              cwd=ROOT, check=False, capture_output=True, encoding="utf-8")

    def test_srt_clean_output_uses_labels_across_fragments_but_keeps_turns(self):
        path = self.write("dialogue.srt", (
            "\ufeff1\n00:00:00,100 --> 00:00:01,000\n<i>王老师：</i>第一句\n\n"
            "2\n00:00:01,000 --> 00:00:02,000\n[王老师]还没说完\n是下一行。\n \t\n"
            "3\n00:00:02,000 --> 00:00:03,000\n[音乐]\n\n"
            "4\n00:00:03,000 --> 00:00:04,000\n<v Li>Good.</v>\n\n"
            "5\n00:00:04,000 --> 00:00:05,000\nThanks for coming.\n\n"
            "6\n00:00:05,000 --> 00:00:06,000\n【王老师】现在请体验。\n"
        ))
        result = self.cli(path)
        self.assertEqual(result.returncode, 0, result.stdout or result.stderr)
        self.assertEqual(result.stdout, "王老师：\n第一句还没说完是下一行。\n\nLi：\nGood. Thanks for coming.\n\n王老师：\n现在请体验。\n")

    def test_named_json_orders_cues_protects_literal_colon_and_spoken_numbers(self):
        path = self.write("cue.json", {"segments": [
            {"speaker": "乙", "text": "2026", "start": 3},
            {"speaker": "甲", "text": "核心理念：把传统融进设计。", "start": 0},
            {"role": "sfx", "speaker": "编导", "text": "切画面", "start": 1},
            {"text": "再让学生试试。", "start": 2},
        ]})
        text, counts = export_script(path)
        self.assertEqual(text, "甲：\n核心理念：把传统融进设计。再让学生试试。\n\n乙：\n2026\n")
        self.assertEqual(counts, {"cue_count": 3, "speaker_blocks": 2, "unlabeled_cues": 0})

    def test_plan_learns_timed_nameplates_only_for_same_source_and_skips_titles(self):
        path = self.write("plan.json", {
            "draft_name": "v1_smoke",
            "media": {"iv_first": "teachers/a.mp4", "iv_first_alias": "teachers/a.mp4",
                      "iv_other": "teachers/b.mp4"},
            "lower_third": {"name": "王老师", "start": 0, "duration": .5},
            "tracks": [
                {"type": "video", "segments": [
                    {"src": "iv_first", "role": "interview", "duration": 2},
                    {"src": "iv_first_alias", "role": "interview", "duration": 2},
                    {"src": "iv_other", "role": "interview", "duration": 2},
                ]},
                {"type": "text", "name": "Subtitles", "segments": [
                    {"start": .1, "end": 1.0, "text": "第一段"},
                    {"start": 2.1, "duration": 1, "text": "同一个老师。"},
                    {"start": 4.1, "duration": 1, "text": "另一位老师。"},
                ]},
                {"type": "text", "name": "FilmTitles", "segments": [
                    {"text": "片头文字", "start": 0, "duration": 2},
                ]},
            ],
        })
        text, counts = export_script(path, speaker_map={"iv_other": "李老师"})
        self.assertEqual(text, "王老师：\n第一段同一个老师。\n\n李老师：\n另一位老师。\n")
        self.assertEqual(counts["unlabeled_cues"], 0)
        self.assertIn("\n\n未标注说话人：\n另一位老师。", export_script(path)[0])

    def test_plan_imports_relative_srt_without_touching_it(self):
        path = self.write("plan.json", {"subtitles_srt": {"path": "placed.srt", "track": "口播"}})
        source = self.write("placed.srt", "1\n00:00:00,000 --> 00:00:01,000\n李老师：第一段\n\n"
                                            "2\n00:00:01,000 --> 00:00:02,000\n接下来的话。\n")
        original = source.read_bytes()
        text, _ = export_script(path, tracks=["口播"])
        self.assertEqual(text, "李老师：\n第一段接下来的话。\n")
        self.assertEqual(source.read_bytes(), original)

    def test_distinct_unknown_interview_sources_do_not_merge_or_invent_names(self):
        path = self.write("plan.json", {"tracks": [
            {"type": "video", "segments": [
                {"src": "iv_a", "volume": 1, "duration": 2},
                {"src": "iv_b", "volume": 1, "duration": 2},
            ]},
            {"type": "text", "name": "Subtitles", "segments": [
                {"text": "第一位", "duration": 2}, {"text": "第二位", "duration": 2},
            ]},
        ]})
        text, counts = export_script(path)
        self.assertEqual(text, "未标注说话人：\n第一位\n\n未标注说话人：\n第二位\n")
        self.assertEqual(counts["speaker_blocks"], 2)
        self.assertEqual(counts["unlabeled_cues"], 2)

    def test_markdown_file_does_not_overwrite_existing_or_keep_temporary_files(self):
        path = self.write("dialogue.json", [{"speaker": "甲", "text": "你好。"}])
        target = self.root / "review.md"
        first = self.cli(path, "-o", target)
        self.assertEqual(first.returncode, 0, first.stdout or first.stderr)
        self.assertEqual(target.read_text(encoding="utf-8"), "甲：\n你好。\n")
        self.assertEqual(json.loads(first.stdout)["cue_count"], 1)
        target.write_text("keep existing", encoding="utf-8")
        second = self.cli(path, "-o", target)
        self.assertNotEqual(second.returncode, 0)
        self.assertIn("refusing to overwrite", second.stdout)
        self.assertEqual(target.read_text(encoding="utf-8"), "keep existing")
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["dialogue.json", "review.md"])
