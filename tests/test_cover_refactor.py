"""Offline cover CLI tests using only synthesized video and stills."""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from PIL import Image, ImageDraw

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import cover_tools


class TestCoverRefactor(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def cli(self, *args, success=True):
        result = subprocess.run(
            [sys.executable, "-B", str(SCRIPTS / "cover_tools.py"), *map(str, args)],
            capture_output=True, text=True, encoding="utf-8", timeout=45,
        )
        if success:
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        return json.loads(result.stderr[-4000:])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg and ffprobe required")
    def test_cli_samples_pause_and_never_substitutes_speech(self):
        source = self.root / "pause.mp4"
        continuous = self.root / "continuous.mp4"
        for path, expression in [
            (source, r"if(between(t\,0.78\,2.22)\,0\,0.4*sin(2*PI*440*t))"),
            (continuous, "0.4*sin(2*PI*440*t)"),
        ]:
            subprocess.run([
                "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=blue:s=320x180:r=25:d=3",
                "-f", "lavfi", "-i", f"aevalsrc={expression}:d=3", "-c:v", "libx264",
                "-c:a", "aac", "-shortest", str(path),
            ], check=True, capture_output=True, timeout=20)
        out = self.root / "pauses"
        original = source.read_bytes()
        result = self.cli("extract-portraits", source, continuous, "--out-dir", out)
        self.assertGreaterEqual(result["count"], 1)
        clip, no_pause = result["sources"]
        for candidate in clip["candidates"]:
            self.assertTrue(0.81 <= candidate["seconds"] <= 2.19)
            self.assertTrue((out / candidate["file"]).is_file())
        self.assertEqual(no_pause["status"], "no_pause_found")
        self.assertEqual(no_pause["candidates"], [])
        self.assertTrue((out / "contact-sheet.jpg").is_file())
        self.assertEqual(source.read_bytes(), original)
        self.assertIn("already exists", self.cli("extract-portraits", source, "--out-dir", out, success=False)["error"])

    def test_layout_sizes_review_overlays_and_center_crop_losses(self):
        portraits = []
        for index in range(4):
            name = f"head{index}.jpg"
            im = Image.new("RGB", (1000, 1000), (65 + 28 * index, 80, 105))
            draw = ImageDraw.Draw(im)
            x, y = 480 + index * 12, 392 + 8 * index
            left, right = [x - 61, y - 2 * index], [x + 63, y + 2 * index]
            for px, py in (left, right):
                draw.ellipse((px - 6, py - 6, px + 6, py + 6), fill="white")
            im.save(self.root / name)
            portraits.append({"image": name, "left_eye": left, "right_eye": right, "nose": [x, y + 12]})
        input_spec = self.root / "cover.json"
        input_spec.write_text(json.dumps({"portraits": portraits, "title": "Four teachers",
                                          "subtitle": "An education documentary"}), encoding="utf-8")
        output = self.root / "covers"
        result = self.cli("compose-grid", "--spec", input_spec, "--out-dir", output)
        for f, size in [("cover-16x9.jpg", (1920, 1080)), ("cover-16x9-qa.jpg", (1920, 1080)),
                        ("cover-9x16.jpg", (1080, 1920)), ("cover-9x16-qa.jpg", (1080, 1920)),
                        ("cover-9x16-center-preview.jpg", (1080, 1920))]:
            with Image.open(output / f) as composed:
                self.assertEqual(composed.size, size)
        self.assertNotEqual((output / "cover-16x9.jpg").read_bytes(), (output / "cover-16x9-qa.jpg").read_bytes())
        self.assertTrue({1, 4}.issubset(result["center_crop"]["cut_subjects"]))
        self.assertFalse(result["center_crop"]["safe"])
        for key in ("landscape", "portrait_reflow"):
            for person in result[key]["portraits"]:
                self.assertLessEqual(person["max_alignment_error_px"], 5)
                self.assertAlmostEqual(person["actual_nose_x"], person["nose_axis_x"], places=1)
                self.assertAlmostEqual(person["output_eyes"][0][1], person["output_eyes"][1][1], places=1)

    def test_align_places_rendered_landmarks_at_expected_pixels(self):
        src = Image.new("RGB", (600, 600), "black")
        draw = ImageDraw.Draw(src)
        eyes = ((240, 250), (365, 272))
        for x, y in eyes:
            draw.ellipse((x - 5, y - 5, x + 5, y + 5), fill="white")
        tile, error, marks, _ = cover_tools.align(src, eyes, (301, 270), (300, 320),
                                                  150, 121, 105.0)
        self.assertLessEqual(error, 5)
        for x, y in marks:
            self.assertTrue(all(p > 220 for p in tile.getpixel((round(x), round(y)))))

    def test_invalid_landmarks_or_crop_fail_without_outputs(self):
        img = self.root / "head.jpg"
        Image.new("RGB", (400, 400), "#404040").save(img)
        input_spec = self.root / "spec.json"
        spec = {"portraits": [{"image": img.name, "left_eye": [30, 0], "right_eye": [120, 0], "nose": [75, 20]}]}
        for point, error in [([30, -1], "outside"), ([30, 0], "past source edges")]:
            with self.subTest(point=point):
                spec["portraits"][0]["left_eye"] = point
                input_spec.write_text(json.dumps(spec), encoding="utf-8")
                output = self.root / "failed"
                result = self.cli("compose-grid", "--spec", input_spec, "--out-dir", output, success=False)
                self.assertIn(error, result["error"])
                self.assertFalse(output.exists())

    def test_window_clipping_and_distributed_pause_selection(self):
        log = "silence_start: -0.8\nsilence_end: 1.4\nsilence_start: 2.1\nsilence_end: 2.2\nsilence_start: 8.3"
        windows = cover_tools.pause_windows(log, .5, 10, .3)
        self.assertEqual(windows, [(.5, 1.4), (8.3, 10)])
        times = cover_tools.pick_times(windows, 2)
        self.assertGreater(times[0][0], .5)
        self.assertGreater(times[1][0], 8.3)
