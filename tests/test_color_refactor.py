"""Verify the public color workflow solely with synthetic footage in a temporary directory."""
from __future__ import annotations

import json
import hashlib
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from PIL import Image

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
from color_grade import _measure, _recommend


class ColorGradeTests(unittest.TestCase):
    def test_percentiles_presets_and_anchored_black(self):
        black = Image.new("RGB", (12, 12), (0, 0, 0))
        almost_black = Image.new("RGB", (12, 12), (25, 25, 25))
        measured = _measure([black, almost_black])
        self.assertEqual(measured["dark_pct"], 100.0)
        self.assertEqual(measured["p10"], 0.0)
        self.assertEqual(measured["p90"], 25.0)
        presets, curve = _recommend(measured, None)
        self.assertIn("shadow_lift", presets)
        self.assertIn("m='0/0.00", curve)

        green = Image.new("RGB", (12, 12), (65, 95, 65))
        presets, curve = _recommend(_measure([green]), None)
        self.assertEqual(presets, ["green_cast_candidate"])
        self.assertIn("g='0/0.00", curve)
        self.assertNotIn(":r=", curve)

        very_bright = Image.new("RGB", (12, 12), (247, 247, 247))
        presets, curve = _recommend(_measure([very_bright]), None)
        self.assertIn("highlight_rolloff", presets)
        self.assertIn("1/0.94", curve)

        neutral_scene = Image.new("RGB", (12, 12), (95, 95, 95))
        presets, curve = _recommend(_measure([neutral_scene]), 125)
        self.assertEqual(presets, ["interview_match"])
        self.assertIn("0.45/0.5300", curve)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg required")
    def test_cli_audit_and_proxy_preserve_sources_and_timeline(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            clip = base / "green.mp4"
            png = base / "some_cover.png"
            ffmpeg = shutil.which("ffmpeg")
            subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                            "color=c=0x405f40:s=128x72:r=25:d=4", "-f", "lavfi", "-i",
                            "sine=frequency=600:sample_rate=48000:duration=4", "-c:v", "libx264",
                            "-c:a", "aac", "-shortest", str(clip)], capture_output=True, check=True)
            Image.new("RGB", (72, 128), (250, 250, 250)).save(png)
            obj = {
                "draft_name": "Color feature",
                "media_root": str(base),
                "media": {"clip": clip.name, "photo": png.name},
                "tracks": [
                    {"type": "video", "name": "Main", "segments": [
                        {"src": "clip", "src_start": 1.25, "start": 0, "duration": 0.5, "speed": 1.5},
                        {"src": "photo", "duration": 1.25},
                    ]},
                    {"type": "audio", "name": "Ignored", "segments": [{"src": "missing", "duration": 1}]},
                ],
            }
            plan = base / "plan.json"
            plan.write_text(json.dumps(obj), encoding="utf-8")
            before = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in [clip, png, plan]}

            def run(mode, out, *extra, script="color_grade.py", check=True):
                p = subprocess.run([sys.executable, "-B", str(SCRIPTS / script), mode,
                                    "--plan", str(plan), "--out-dir", str(out), "--samples", "2", *extra],
                                   capture_output=True, text=True)
                self.assertEqual(p.returncode == 0, check, f"{p.stdout}\n{p.stderr}")
                return json.loads(p.stdout)

            audit = run("audit", base / "audit")
            self.assertEqual(audit["shot_count"], 2)
            self.assertTrue(Path(audit["manifest"]).is_file())
            self.assertTrue(Path(audit["original_contact_sheet"]).is_file())
            main, still = audit["shots"]
            self.assertEqual(main["source_in"], 1.25)
            self.assertEqual(main["source_out"], 2)
            self.assertTrue(all(1.25 < t < 2 for t in main["sample_source_seconds"]))
            self.assertIn("green_cast_candidate", main["presets"])
            self.assertEqual(still["source_kind"], "still")
            self.assertEqual(still["timeline_start"], .5)
            self.assertIn("highlight_rolloff", still["presets"])

            graded = run("grade", base / "graded", "--encoder", "libx264")
            main, still = graded["shots"]
            self.assertEqual(main["proxy_source_in"], .25)
            self.assertEqual(main["proxy_source_out"], 3)
            self.assertEqual(main["proxy_src_start"], 1)
            self.assertAlmostEqual(main["proxy_duration"], 2.75, delta=.08)
            self.assertTrue(Path(main["proxy"]).is_file())
            probe = subprocess.run([shutil.which("ffprobe"), "-v", "error", "-of", "json", "-show_streams",
                                    main["proxy"]], capture_output=True, text=True, check=True)
            codecs = json.loads(probe.stdout)["streams"]
            self.assertEqual([s["codec_type"] for s in codecs], ["video", "audio"])
            self.assertEqual(codecs[0]["pix_fmt"], "yuv420p")
            self.assertLess(main["metrics_after_preview_frame"]["G_mean"], main["metrics_before_preview_frame"]["G_mean"])
            self.assertEqual(still["skipped"], "still image")
            self.assertTrue(Path(graded["before_after_contact_sheet"]).is_file())

            failure = run("grade", base / "graded", check=False)
            self.assertFalse(failure["ok"])
            self.assertIn("graded", failure["error"])
            for path, digest in before.items():
                self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), digest)


if __name__ == "__main__":
    unittest.main()
