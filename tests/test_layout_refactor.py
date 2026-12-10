"""CLI coverage for layout validation and transparent lower-third output."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from PIL import Image

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


class TestLayoutRefactor(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "drafts"
        self.base = {"draft_name": "LayoutTest", "width": 640, "height": 360}

    def run_plan(self, overrides=None, *flags):
        plan = {**self.base, **(overrides or {})}
        p = subprocess.run(
            [sys.executable, "-B", str(SCRIPTS / "build_from_plan.py"), "--plan", "-",
             "--root", str(self.root), *flags],
            input=json.dumps(plan, ensure_ascii=False), encoding="utf-8",
            capture_output=True, check=False,
        )
        return p.returncode, json.loads(p.stdout)

    @staticmethod
    def title(text, pos=(0, 0), **fields):
        return {"text": text, "start": 0, "duration": 2, "pos": pos, **fields}

    @staticmethod
    def tracks(*segments):
        return [{"type": "text", "name": f"Text #{i + 1}", "segments": [s]} for i, s in enumerate(segments)]

    def test_fonts_preset_inline_and_override(self):
        for font in ("台北黑体_Bold", "FontType.台北黑体_Bold", "HarmonyOS_Sans_TC_Bold", "思源黑體TW"):
            with self.subTest(font=font):
                overlay = self.title("教育故事、精彩一课", style={"base": "bad"})
                status, report = self.run_plan({"text_styles": {"bad": {"font": font}}, "tracks": self.tracks(overlay)}, "--dry-run")
                self.assertEqual(status, 1, report)
                self.assertIn("centered punctuation", report["error"])
        acceptable = self.title("教育故事、精彩一课", font="HarmonyOS_Sans_SC_Bold")
        self.assertEqual(self.run_plan({"tracks": self.tracks(acceptable)}, "--dry-run")[0], 0)
        known_legacy = {"tracks": self.tracks(self.title("教育故事、精彩一课", font="台北黑体_Bold"))}
        self.assertEqual(self.run_plan(known_legacy, "--allow-tw-punct", "--dry-run")[0], 0)
        self.assertEqual(self.run_plan({**known_legacy, "allow_tw_punct": True}, "--dry-run")[0], 0)
        self.assertFalse(self.root.exists())

    def test_temporal_and_spatial_overlap(self):
        collided = {"tracks": self.tracks(self.title("人物姓名"), self.title("工作岗位", (0, .02)))}
        status, report = self.run_plan(collided)
        self.assertEqual(status, 1, report)
        self.assertIn("text layout overlap", report["error"])
        self.assertIn("Text #2", report["error"])
        self.assertFalse(self.root.exists())
        for seg in (self.title("工作岗位", (.7, 0)), self.title("工作岗位", (0, -.7)),
                    self.title("工作岗位", start=2), self.title("工作岗位", allow_text_overlap=True)):
            code, passed = self.run_plan({"tracks": self.tracks(self.title("人物姓名"), seg)}, "--dry-run")
            self.assertEqual(code, 0, passed)

    def test_measured_animated_geometry_participates(self):
        segs = self.tracks(
            self.title("A", layout_bbox=[.10, .20, .32, .10]),
            self.title("B", (0, -.8), layout_bbox=[.11, .21, .32, .10], clip={"rotation": 20}),
        )
        code, report = self.run_plan({"tracks": segs}, "--dry-run")
        self.assertEqual(code, 1, report)
        self.assertIn("text layout overlap", report["error"])

    def test_lower_third_exact_ink_bounds_participate_in_collision_check(self):
        plan = {
            "lower_third": {"name": "Name", "title": "Role", "start": 0, "duration": 2},
            "tracks": self.tracks(self.title("Caption", layout_bbox=[.07, .72, .20, .20])),
        }
        status, report = self.run_plan(plan, "--dry-run")
        self.assertEqual(status, 1, report)
        self.assertIn("text layout overlap", report["error"])
        self.assertIn("lower_third[0]", report["error"])

    @unittest.skipUnless(sys.platform in ("darwin", "win32"), "requires a default CJK system font")
    def test_transparent_lower_third_and_published_paths(self):
        plan = {"lower_third": {"name": "林老师", "title": "教育技术工作室", "start": .4, "duration": 2.4}}
        dry_code, dry = self.run_plan(plan, "--dry-run")
        self.assertEqual(dry_code, 0, dry)
        self.assertFalse(self.root.exists())
        self.assertEqual(dry["duration_sec"], 2.8)
        code, report = self.run_plan(plan)
        self.assertEqual(code, 0, report)
        self.assertEqual(report["duration_sec"], 2.8)
        final = self.root.resolve() / self.base["draft_name"]
        card = Path(report["lower_thirds"][0]["path"])
        self.assertEqual(card, final / "generated" / "lower_third_001.png")
        with Image.open(card) as image:
            self.assertEqual(image.mode, "RGBA")
            self.assertEqual(image.size, (640, 360))
            self.assertEqual(image.getpixel((0, 0))[3], 0)
            self.assertEqual(image.getpixel((45, 259)), (187, 148, 91, 255))
            self.assertEqual(image.getpixel((50, 259))[3], 0)
        data = json.loads((final / "draft_content.json").read_text(encoding="utf-8"))
        self.assertEqual(data["materials"]["videos"][0]["path"], str(card))
        saved_report = subprocess.run(
            [sys.executable, "-B", str(SCRIPTS / "draft_tools.py"), "--root", str(self.root),
             "validate", str(final), "--json"],
            encoding="utf-8", capture_output=True, check=False,
        )
        self.assertEqual(saved_report.returncode, 0, saved_report.stdout or saved_report.stderr)


if __name__ == "__main__":
    unittest.main()
