"""Offline local fixtures for selected-range focus, interview cut energy, and from-plan BGM."""
from __future__ import annotations

import array
import json
import math
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import wave

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from media_audits import focus_report, is_interview_voice, iter_plan_segments, plan_audio_geometry, source_bounds

CLI = ROOT / "scripts" / "media_tools.py"


class PlanTimingTests(unittest.TestCase):
    def test_relative_focus_checks_require_same_content_but_absolute_blur_still_warns(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow required")
        width, height = 96, 64

        def graphic(low, high):
            return Image.frombytes("L", (width, height),
                                   bytes(high if (x // 4 + y // 4) % 2 else low
                                         for y in range(height) for x in range(width)))

        opening, final = graphic(65, 115), graphic(120, 240)
        with patch("media_audits.read_video_frame", side_effect=lambda p, t, f: opening if t < .4 else final):
            changed = focus_report(Path("animated-title.mp4"), 0, 2, "ffmpeg")
        self.assertLess(changed["samples"][0]["laplacian_variance"],
                        changed["samples"][1]["laplacian_variance"] / 2)
        self.assertEqual(changed["status"], "PASS", changed)
        opening = Image.new("L", (width, height), 90)
        with patch("media_audits.read_video_frame", side_effect=lambda p, t, f: opening if t < .4 else final):
            genuinely_soft = focus_report(Path("animated-title.mp4"), 0, 2, "ffmpeg")
        self.assertEqual(genuinely_soft["flags"], ["soft_frames"])
        self.assertEqual(genuinely_soft["suggested_src_start"], .5)

    def test_duration_includes_all_tracks_and_srt_and_card_times(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            (directory / "dialogue.srt").write_text("1\n00:00:04,000 --> 00:00:05,100\nHello.\n", encoding="utf-8")
            plan = {
                "media_root": temp, "subtitles_srt": "dialogue.srt",
                "lower_third": {"start": 5.1, "duration": 0.000012},
                "tracks": [
                    {"type": "video", "segments": [
                        {"start": .5, "end": 1.25, "src": "iv_teacher", "volume": 1, "src_start": 2.5, "speed": 2},
                        {"start": 1.3, "duration": 1.1, "src": "teacher", "role": "talking-head", "volume": .8},
                        {"duration": .4, "src": "ambient", "role": "cutaway", "volume": 1},
                        {"duration": .2, "src": "muted", "role": "interview"},
                    ]},
                    {"type": "audio", "segments": [
                        {"start": 2.45, "end": 3.5, "role": "interview_voice", "src": "voice.wav", "src_start": .5},
                        {"start": 20, "duration": 10, "role": "bgm", "src": "missing.wav"},
                    ]},
                ],
            }
            # Only existing audio may have a known source duration, and its overflow is clamped.
            duration, windows = plan_audio_geometry(plan, duration_for_audio=lambda p: {
                "voice.wav": 1.25, "missing.wav": 10.0,
            }[p.name])
            self.assertEqual(duration, 30)
            self.assertEqual(windows, [(0.5, 3.2)])
            items = list(iter_plan_segments(plan))
            self.assertEqual(source_bounds(items[0]), (2.5, 4.0))
            self.assertTrue(is_interview_voice(items[0]))
            self.assertFalse(is_interview_voice(items[2]))
            self.assertFalse(is_interview_voice(items[3]))
            # With the long BGM removed, the microsecond card overhang defines the end.
            plan["tracks"][1]["segments"].pop()
            self.assertEqual(plan_audio_geometry(plan)[0], 5.100012)
            del plan["lower_third"]
            self.assertEqual(plan_audio_geometry(plan)[0], 5.1)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg and FFprobe required")
class MediaCommandTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def cli(self, *args, expected_code=0):
        result = subprocess.run([sys.executable, "-B", str(CLI), *map(str, args)], capture_output=True,
                                text=True, timeout=55)
        self.assertEqual(result.returncode, expected_code, result.stderr + result.stdout)
        return json.loads(result.stdout)

    def make_plan(self, tracks):
        plan = self.dir / "test-plan.json"
        plan.write_text(json.dumps({"media_root": str(self.dir), "tracks": tracks}), encoding="utf-8")
        return plan

    def wav(self, name, sec, amplitude):
        target = self.dir / name
        rate = 8000
        pcm = array.array("h", (int(32767 * amplitude(i / rate) * math.sin(2 * math.pi * 440 * i / rate))
                                for i in range(round(sec * rate))))
        if sys.byteorder != "little":
            pcm.byteswap()
        with wave.open(str(target), "wb") as output:
            output.setparams((1, pcm.itemsize, rate, 0, "NONE", "not compressed"))
            output.writeframes(pcm.tobytes())
        return target

    def test_check_focus_samples_real_source_range_and_suggests_later_in_point(self):
        try:
            import PIL  # noqa: F401
        except ImportError:
            self.skipTest("Pillow required")
        video = self.dir / "focus.mkv"
        width, height = 128, 80
        blur = bytes([128] * width * height)
        sharp = bytes(235 if (x // 4 + y // 4) % 2 else 20 for y in range(height) for x in range(width))
        frames = blur * 12 + sharp * 28
        subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "rawvideo", "-pixel_format", "gray", "-video_size", f"{width}x{height}",
             "-framerate", "10", "-i", "pipe:0", "-c:v", "ffv1", str(video)],
            input=frames, capture_output=True, timeout=25, check=True,
        )
        row = self.cli("check-focus", video, "--src_start", .4, "--src_end", 3.4)["clips"][0]
        self.assertEqual(row["status"], "WARN", row)
        self.assertIn("head_focus_hunt", row["flags"])
        self.assertEqual(row["low_focus_positions"], ["head"])
        self.assertEqual(len(row["samples"]), 3)
        self.assertTrue(1.15 <= row["suggested_src_start"] <= 1.4, row)
        clean = self.cli("check-focus", video, "--src-start", 1.3, "--src-end", 3.5)["clips"][0]
        self.assertEqual(clean["status"], "PASS", clean)
        plan = self.make_plan([{"type": "video", "name": "Main", "segments": [
            {"src": video.name, "start": 7.0, "src_start": .4, "duration": 1.5, "speed": 2.0},
            {"src": "still.png", "duration": 2.0},
        ]}])
        focused = self.cli("check-focus", "--plan", plan)["clips"]
        self.assertEqual(len(focused), 1)
        self.assertEqual(focused[0]["timeline_start_sec"], 7)
        self.assertEqual(focused[0]["src_end"], 3.4)

    def test_tail_audio_warns_and_finds_quiet_boundary_in_source_clock(self):
        wav = self.wav("voice.wav", 2, lambda t: .20 if t < 1.33 else 0)
        cutting = self.cli("check-tail-audio", wav, "--cut", 1.0)["clips"][0]
        self.assertEqual(cutting["status"], "WARN", cutting)
        self.assertGreater(cutting["pre_cut_rms_dbfs"], cutting["threshold_dbfs"])
        self.assertAlmostEqual(cutting["suggested_extension_sec"], .33, delta=.04)
        natural = self.cli("check-tail-audio", wav, "--cut", 1.5)["clips"][0]
        self.assertEqual(natural["status"], "PASS", natural)
        self.assertIsNone(natural["suggested_src_end"])
        plan = self.make_plan([{"type": "audio", "name": "Dialogue", "segments": [
            {"src": wav.name, "role": "interview_voice", "start": 6, "src_start": .2, "duration": .8},
            {"src": wav.name, "role": "bgm", "duration": 1},
        ]}])
        report = self.cli("check-tail-audio", "--plan", plan)
        self.assertEqual(report["warning_count"], 1)
        self.assertEqual(report["count"], 1)
        self.assertEqual(report["clips"][0]["timeline_end_sec"], 6.8)

    def test_master_bgm_from_plan_and_explicit_overrides(self):
        source = self.wav("music.wav", 5, lambda t: .3)
        plan = self.make_plan([
            {"type": "audio", "segments": [{"src": "future.wav", "role": "interview_voice", "start": .1, "end": .6}]},
            {"type": "video", "segments": [{"src": "iv_teacher", "volume": 1, "start": .7, "end": 1.3}]},
            {"type": "text", "segments": [{"duration": 2.123456}]},
        ])
        auto = self.cli("master-bgm", source, "-o", self.dir / "auto.wav", "--from-plan", plan, "--natural-ending")
        self.assertEqual(auto["duration_sec"], 2.123456)
        self.assertAlmostEqual(auto["rendered_duration_sec"], 2.123456, delta=.005)
        self.assertEqual([(x["start_sec"], x["end_sec"]) for x in auto["voice_windows"]], [(.1, 1.3)])
        self.assertFalse(auto["natural_ending"]["applied"])
        override = self.cli("master-bgm", source, "-o", self.dir / "explicit.wav", "--from-plan", plan,
                            "--duration", 1, "--voice-windows", "0.5-0.75", "0.8-0.9")
        self.assertEqual(override["duration_sec"], 1.0)
        self.assertEqual([(x["start_sec"], x["end_sec"]) for x in override["voice_windows"]], [(.5, .75), (.8, .9)])
        missing = self.cli("master-bgm", source, "-o", self.dir / "missing.wav", expected_code=1)
        self.assertIn("--duration", missing["error"])
        self.assertFalse((self.dir / "missing.wav").exists())
