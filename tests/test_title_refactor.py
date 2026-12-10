"""CLI regressions for safe title layout and independent editable text animations."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


class TestTitleRefactor(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "drafts"
        self.base = {"draft_name": "TitleChecks", "width": 1920, "height": 1080}

    def run_plan(self, plan, *flags):
        proc = subprocess.run(
            [sys.executable, "-B", str(SCRIPTS / "build_from_plan.py"), "--plan", "-",
             "--root", str(self.root), *flags],
            input=json.dumps({**self.base, **plan}, ensure_ascii=False), encoding="utf-8",
            capture_output=True, check=False,
        )
        return proc.returncode, json.loads(proc.stdout)

    @staticmethod
    def title(body, **settings):
        return {"text": body, "start": 0, "duration": 3.0, **settings}

    @staticmethod
    def track(name, *items):
        return {"type": "text", "name": name, "segments": items}

    def published(self):
        return json.loads((self.root / self.base["draft_name"] / "draft_content.json").read_text())

    def test_v11_width_and_spaces_reported_together_v13_fits(self):
        plan = {
            "text_styles": {"film_sub": {"size": 3.4}},
            "tracks": [self.track("TeacherNames", self.title(
                "荣县职教中心  ·  2026 四川省教师人工智能应用能力大赛一等奖", style="film_sub",
            ))],
        }
        status, report = self.run_plan(plan)
        self.assertEqual(status, 1, report)
        self.assertIn("76% safe width", report["error"])
        self.assertGreater(report["title_layout"]["titles"][0]["width_fraction"], .76)
        self.assertTrue(any("middle dot" in line for line in report["warnings"]))
        self.assertFalse(self.root.exists())
        plan["text_styles"]["film_sub"]["size"] = 2.55
        plan["tracks"][0]["segments"][0]["text"] = "荣县职教中心·2026四川省教师人工智能应用能力大赛一等奖"
        status, report = self.run_plan(plan, "--dry-run")
        self.assertEqual(status, 0, report)
        self.assertLess(report["title_layout"]["titles"][0]["width_fraction"], .76)
        self.assertEqual(report["title_layout"]["spacing_warnings"], [])

    def test_displaced_small_title_blocked_but_ordinary_subtitle_not_title(self):
        seg = self.title("短标题", title_safe=True, layout_bbox=[.86, .4, .08, .1])
        status, report = self.run_plan({"tracks": [self.track("Labels", seg)]}, "--dry-run")
        self.assertEqual(status, 1, report)
        self.assertIn("76% safe width", report["error"])
        self.assertLess(report["title_layout"]["titles"][0]["width_fraction"], .76)
        caption = self.title("普通字幕并不适用标题边距硬限制" * 3, style="subtitle")
        status, report = self.run_plan({
            "text_styles": {"subtitle": {"size": 4}}, "tracks": [self.track("Subtitles", caption)],
        }, "--dry-run")
        self.assertEqual(status, 0, report)
        self.assertNotIn("title_layout", report)

    def test_optical_shift_exact_export_and_no_double_compensation(self):
        segs = [
            self.title("学生最大的变化是什么？", size=5.8, pos=[0, -.145]),
            self.title("学生最大的变化是什么？", start=3, size=5.8, pos=[.018, -.145]),
            self.title("学生最大的变化是什么？", start=6, size=5.8, pos=[0, -.145], optical_center_punct=False),
            self.title("学生最大的变化是什么？", start=9, size=5.8, pos=[0, -.145], align=0),
            self.title("老师说：", start=12, size=5.8, optical_center_punct=True),
            self.title("两行\n老师说：", start=15, size=5.8, optical_center_punct=True),
        ]
        status, report = self.run_plan({
            "editorial_preset": "documentary", "tracks": [self.track("ChapterTitles", *segs)],
        })
        self.assertEqual(status, 0, report)
        shifts = report["title_layout"]["optical_adjustments"]
        self.assertEqual(len(shifts), 2)
        self.assertAlmostEqual(shifts[0]["shift_px"], 15.66, places=2)
        exported = self.published()["tracks"][0]["segments"]
        tx = [s["clip"]["transform"]["x"] for s in exported]
        for got, expected in zip(tx, [2 * 15.66 / 1920, .018, 0, 0, 2 * 15.66 / 1920, 0], strict=True):
            self.assertAlmostEqual(got, expected)

    def test_optical_outside_interview_preset_requires_explicit_opt_in(self):
        first = self.title("为什么？", size=5.8)
        second = self.title("后来呢？", size=5.8, start=3, optical_center_punct=True)
        status, report = self.run_plan({"tracks": [self.track("FilmTitles", first, second)]}, "--dry-run")
        self.assertEqual(status, 0, report)
        self.assertEqual([x["label"] for x in report["title_layout"]["optical_adjustments"]],
                         ["track[FilmTitles].segments[1]"])

    def test_independent_anim_duration_and_native_spacing(self):
        anim_style = {"anim_in": "打字光标", "anim_out": "渐隐", "anim_dur": .6}
        first = self.title("第一行", style={"base": "q", "anim_in_dur": ".4s"}, pos=[0, .14],
                           anim_out_dur=.35, letter_spacing=2)
        second = self.title("第二行", style="q", pos=[0, -.1], start=.8, duration=2.2,
                            anim_in_dur=.95, anim_out_dur=.35)
        legacy = self.title("老版", style="q", pos=[0, .14], start=3)
        status, report = self.run_plan({
            "text_styles": {"q": anim_style},
            "tracks": [self.track("ChapterTitleA", first, legacy), self.track("ChapterTitleB", second)],
        })
        self.assertEqual(status, 0, report)
        data = self.published()
        materials = data["materials"]
        self.assertAlmostEqual(materials["texts"][0]["letter_spacing"], .1)
        anim = {o["id"]: {a["type"]: a for a in o["animations"]} for o in materials["material_animations"]}
        tracks = data["tracks"]
        rows = []
        for t in tracks:
            for seg in t["segments"]:
                group = next(anim[k] for k in seg["extra_material_refs"] if k in anim)
                rows.append((int(seg["target_timerange"]["start"]), group))
        rows.sort(key=lambda r: r[0])
        self.assertEqual([g["in"]["duration"] for _, g in rows], [400_000, 950_000, 600_000])
        self.assertEqual([g["out"]["duration"] for _, g in rows], [350_000, 350_000, 600_000])
        self.assertEqual([start + g["out"]["start"] for start, g in rows[:2]], [2_650_000, 2_650_000])

    def test_fractional_spacing_rejected_without_silent_rounding(self):
        status, report = self.run_plan({"tracks": [
            self.track("Titles", self.title("简洁排版", letter_spacing=.5)),
        ]}, "--dry-run")
        self.assertEqual(status, 1, report)
        self.assertIn("must be an integer", report["error"])


if __name__ == "__main__":
    unittest.main()
