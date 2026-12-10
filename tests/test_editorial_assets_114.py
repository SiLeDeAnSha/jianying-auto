"""Offline regressions for mobile previews, namecards and document inserts."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from PIL import Image, ImageChops, ImageDraw

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import doc_intro
import editorial_graphics as graphics


class EditorialAssetsTests(unittest.TestCase):
    def setUp(self):
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        self.root = Path(sandbox.name)

    def cli(self, *args, success=True):
        command = [sys.executable, "-B", str(SCRIPTS / "cover_tools.py"), *map(str, args)]
        result = subprocess.run(command, capture_output=True, encoding="utf-8", timeout=60)
        self.assertEqual(result.returncode == 0, success, result.stderr)
        return json.loads(result.stdout if success else result.stderr)

    def test_mobile_preview_measures_letterboxed_text_and_refuses_overwrite(self):
        frame, out = self.root / "frame.png", self.root / "phone.png"
        Image.new("RGB", (1920, 1080), (44, 114, 64)).save(frame)
        original = frame.read_bytes()
        report = self.cli("mobile-preview", frame, "--out", out, "--text-box", "Title:120,800,600,80")
        self.assertEqual(report["phone_size"], [390, 693])
        self.assertEqual(report["player_box"], [0, 237, 390, 219])
        self.assertAlmostEqual(report["text_heights"][0]["phone_height_px"], 16.22)
        with Image.open(out) as image:
            self.assertEqual(image.getpixel((0, 0)), (0, 0, 0))
            self.assertEqual(image.getpixel((195, 339)), (44, 114, 64))
        blocked = self.cli("mobile-preview", frame, "--out", out, success=False)
        self.assertIn("already exists", blocked["error"])
        self.assertEqual(frame.read_bytes(), original)
        bad = self.cli("mobile-preview", frame, "--out", self.root / "bad.png",
                       "--text-box", "Title:1800,800,600,80", success=False)
        self.assertIn("exceeds", bad["error"])

    def test_namecard_round_corners_transparency_dot_and_contrast(self):
        frame = self.root / "bright.jpg"
        Image.new("RGB", (1920, 1080), "white").save(frame)
        cards = {}
        for preset in ["navy_card", "minimal_shadow"]:
            out = self.root / f"{preset}.png"
            report = self.cli("render-namecard", "--name", "Lin Tang", "--line1", "School  ・  Media",
                              "--line2", "Awarded Team", "--out", out, "--bg-sample", frame,
                              "--preset", preset)
            self.assertEqual(report["lines"][1]["text"], "School·Media")
            self.assertEqual(report["size"], [1920, 1080])
            self.assertTrue(all(230 <= row["box"][0] < row["box"][2] <= 1689 for row in report["lines"]))
            cards[preset] = report
            with Image.open(out) as image:
                self.assertEqual(image.mode, "RGBA")
                self.assertEqual(image.getpixel((0, 0))[3], 0)
                if preset == "navy_card":
                    x, y, right, bottom = report["panel_box"]
                    for point in [(x, y), (right-1, y), (right-1, bottom-1), (x, bottom-1)]:
                        self.assertEqual(image.getpixel(point)[3], 0)
                    self.assertGreater(image.getpixel((x+20, y+31))[3], 180)
        self.assertGreater(cards["navy_card"]["contrast"]["approx_wcag"][1], 4.5)
        self.assertIn("navy_card", cards["minimal_shadow"]["warnings"][0])
        self.assertIsNone(cards["minimal_shadow"]["panel_box"])

    def test_batch_four_cards_and_rejects_case_insensitive_collision(self):
        spec = self.root / "cards.json"
        data = [{"name": name, "line1": "College", "line2": "Instructor"}
                for name in ("Lin", "Jin", "Qiu", "Fang")]
        spec.write_text(json.dumps(data))
        target = self.root / "cards"
        report = self.cli("render-namecard", "--batch", spec, "--out-dir", target)
        self.assertEqual(len(report["cards"]), 4)
        self.assertEqual(len(list(target.glob("*.png"))), 4)
        target = self.root / "bad-batch"
        data[0]["output"] = "duplicate.png"
        data[1]["output"] = "Duplicate.PNG"
        spec.write_text(json.dumps(data))
        error = self.cli("render-namecard", "--batch", spec, "--out-dir", target, success=False)
        self.assertIn("unique PNG basename", error["error"])
        self.assertFalse(target.exists())

    def test_bad_pdf_fallback_error_recommends_image(self):
        source = self.root / "bad.pdf"
        source.write_bytes(b"not a PDF")
        with mock.patch.object(doc_intro.shutil, "which", return_value=None):
            with self.assertRaisesRegex(graphics.GraphicsError, r"pdftoppm.*PNG/JPG"):
                doc_intro.raster_document(source, self.root)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg and ffprobe required")
    def test_cli_animated_document_source_and_timing(self):
        frame = self.root / "certificate.png"
        img = Image.new("RGB", (500, 360), "white")
        ImageDraw.Draw(img).rectangle((50, 30, 450, 330), outline="#711522", width=10)
        img.save(frame)
        digest = hashlib.sha256(frame.read_bytes()).hexdigest()
        out = self.root / "clip.mp4"
        report = self.cli("render-doc-intro", frame, "--title", "Awards  ·  2026",
                          "--subtitle", "Media education", "--credit", "The project team",
                          "--duration", .5, "--fps", 12, "--out", out)
        self.assertEqual(report["size"], [1920, 1080])
        self.assertEqual(report["frame_count"], 6)
        self.assertEqual(report["duration_sec"], .5)
        self.assertEqual(report["fps"], 12)
        self.assertEqual(report["text_boxes"][0]["text"], "Awards·2026")
        for line in report["text_boxes"]:
            self.assertTrue(231 <= line["box"][0] < line["box"][2] <= 1689)
        self.assertEqual(hashlib.sha256(frame.read_bytes()).hexdigest(), digest)
        first, later = graphics.read_frame(out), graphics.read_frame(out, at=.41)
        diff = ImageChops.difference(first, later).crop((240, 140, 1020, 940))
        self.assertIsNotNone(diff.getbbox(), "certificate plate must visibly push in")
        preview = self.root / "video-preview.png"
        result = self.cli("mobile-preview", out, "--at", .25, "--out", preview)
        self.assertEqual(result["source_size"], [1920, 1080])
