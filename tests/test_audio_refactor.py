"""End-to-end tests of audio CLI using synthetic files, not editor assets."""
from __future__ import annotations

import array
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import wave


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts" / "media_tools.py"


class TestAudioRefactor(unittest.TestCase):
    rate = 12000

    @classmethod
    def setUpClass(cls):
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            raise unittest.SkipTest("FFmpeg and FFprobe are required.")

    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.root = Path(self._temp.name)

    def generate(self, name, seconds, left, right=None):
        out = self.root / name
        signal = array.array("h")
        for i in range(round(seconds * self.rate)):
            t = i / self.rate
            for channel in (left,) if right is None else (left, right):
                signal.append(round(32767 * channel(t) * math.sin(2 * math.pi * 440 * t)))
        if sys.byteorder != "little":
            signal.byteswap()
        with wave.open(str(out), "wb") as wav:
            wav.setnchannels(1 if right is None else 2)
            wav.setsampwidth(2)
            wav.setframerate(self.rate)
            wav.writeframes(signal.tobytes())
        return out

    def cli(self, *args, check=True):
        p = subprocess.run([sys.executable, "-B", str(CLI), *map(str, args)],
                           capture_output=True, text=True, timeout=60)
        result = json.loads(p.stdout)
        if check:
            self.assertEqual(p.returncode, 0, result)
        return p.returncode, result

    def test_fix_left_and_right_without_overwriting_source(self):
        constant = lambda t: 0.22
        weak = lambda t: 0.0003
        left = self.generate("left.wav", 1, constant, weak)
        right = self.generate("right.wav", 1, weak, constant)
        before = [src.read_bytes() for src in (left, right)]
        target = self.root / "fixed"
        _, report = self.cli("audio-preflight", left, right, "--fix", "--out-dir", target)
        for expected, item in zip(("left", "right"), report["files"]):
            self.assertEqual(item["status"], "mono_channel_mismatch")
            self.assertEqual(item["strong_channel"], expected)
            self.assertTrue(item["fixed"])
            self.assertAlmostEqual(item["after"]["left_rms_dbfs"], item["after"]["right_rms_dbfs"])
            self.assertTrue(Path(item["output"]).is_file())
        self.assertEqual(before, [src.read_bytes() for src in (left, right)])
        rc, _ = self.cli("audio-preflight", left, right, "--fix", "--out-dir", target, check=False)
        self.assertNotEqual(rc, 0)

    def test_stereo_silence_and_mono_do_not_trigger_fix(self):
        constant = lambda t: 0.15
        zero = lambda t: 0
        stereo = self.generate("normal.wav", 1, constant, constant)
        silent = self.generate("silent.wav", 1, zero, zero)
        mono = self.generate("mono.wav", 1, constant)
        target = self.root / "fixed"
        _, report = self.cli("audio-preflight", stereo, silent, mono, "--fix", "--out-dir", target)
        self.assertEqual([x["status"] for x in report["files"]], ["stereo", "silent", "mono"])
        self.assertFalse(target.exists())

    def test_video_packet_stream_is_copied(self):
        audio = self.generate("right.wav", 1, lambda t: 0.0, lambda t: 0.2)
        src = self.root / "sample.mkv"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi",
                        "-i", "testsrc=size=96x64:rate=12:duration=1", "-i", str(audio),
                        "-c:v", "ffv1", "-c:a", "pcm_s16le", str(src)], check=True)
        _, report = self.cli("audio-preflight", src, "--fix", "--out-dir", self.root / "fixed")
        item = report["files"][0]
        self.assertTrue(item["video_stream_copied"])
        self.assertEqual(Path(item["output"]).suffix, ".mkv")
        self.assertEqual(item["audio_codec"], "pcm_s24le")

        def video_hash(path):
            return subprocess.check_output(["ffmpeg", "-nostdin", "-v", "error", "-i", str(path),
                                            "-map", "0:v:0", "-c", "copy", "-f", "md5", "-"])

        self.assertEqual(video_hash(src), video_hash(item["output"]))

    def test_preflight_uses_editor_compatible_mp4_when_possible(self):
        audio = self.generate("left.wav", 1, lambda t: 0.24, lambda t: 0)
        src = self.root / "editor.mp4"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi",
                        "-i", "testsrc=size=96x64:rate=12:duration=1", "-i", str(audio),
                        "-c:v", "mpeg4", "-pix_fmt", "yuv420p", "-c:a", "aac", str(src)], check=True)
        _, report = self.cli("audio-preflight", src, "--fix", "--out-dir", self.root / "fixed")
        item = report["files"][0]
        self.assertTrue(item["video_stream_copied"])
        self.assertEqual(Path(item["output"]).name, "editor.mp4.centered.mp4")
        self.assertEqual(item["audio_codec"], "aac")
        self.assertAlmostEqual(item["after"]["channel_gap_db"], 0.0, delta=0.2)

    def test_output_alias_hardlink_is_not_replaced(self):
        src = self.generate("source.wav", 1, lambda t: 0.2)
        linked = self.root / "alias.wav"
        try:
            os.link(src, linked)
        except OSError as exc:
            self.skipTest(str(exc))
        before = src.read_bytes()
        rc, report = self.cli("master-bgm", src, "-o", linked, "--duration", "1", check=False)
        self.assertNotEqual(rc, 0)
        self.assertIn("Refusing to overwrite", report["error"])
        self.assertEqual(linked.read_bytes(), before)
        self.assertTrue(os.path.samefile(src, linked))

    def test_polish_voice_metrics_and_48khz_output(self):
        a = self.generate("interview.wav", 5.0, lambda t: 0.08 if int(t) % 2 == 0 else 0.13, lambda t: 0)
        _, report = self.cli("polish-voice", a, "--out-dir", self.root / "voice", "--format", "m4a")
        item = report["files"][0]
        self.assertEqual(item["preflight"]["strong_channel"], "left")
        self.assertLess(item["before"]["integrated_lufs"], item["after"]["integrated_lufs"])
        self.assertAlmostEqual(item["after"]["integrated_lufs"], -16.0, delta=1.0)
        self.assertLessEqual(item["after"]["true_peak_dbtp"], -1.45)
        _, probe = self.cli("probe", item["output"])
        self.assertEqual(probe["files"][0]["sample_rate"], 48000)
        self.assertEqual(probe["files"][0]["channels"], 2)

    def test_master_bgm_natural_ending_and_voice_level(self):
        def amplitude(t):
            if t < 0.4:
                return 0.0
            if t > 25.0:
                return 0.22 * math.exp(-(t - 25.0) * 1.4)
            return 0.21 if t < 7 else 0.38
        src = self.generate("music.wav", 31, amplitude, amplitude)
        dst = self.root / "stem.wav"
        _, report = self.cli("master-bgm", src, "-o", dst, "--duration", "18",
                             "--voice", "2-7", "--voice", "6-9", "--natural-ending")
        self.assertAlmostEqual(report["leading_silence_trim_sec"], 0.4, delta=0.03)
        self.assertAlmostEqual(report["duration_sec"], 18.0, delta=0.05)
        self.assertTrue(report["natural_ending"]["applied"])
        self.assertEqual(len(report["voice_windows"]), 1)
        self.assertAlmostEqual(report["voice_windows"][0]["rms_dbfs"], -32.0, delta=4.0)

    def test_master_bgm_does_not_call_loud_tail_a_natural_ending(self):
        src = self.generate("flat.wav", 20, lambda t: 0.2, lambda t: 0.2)
        dst = self.root / "plain.wav"
        _, report = self.cli("master-bgm", src, "-o", dst, "--duration", "17",
                             "--natural-ending")
        self.assertFalse(report["natural_ending"]["applied"])
        self.assertTrue(report["warnings"])

    def test_calibrate_sfx_trims_calibrates_and_varies(self):
        src = self.generate("sfx.wav", 1.5, lambda t: 0.12 if 0.25 < t < 0.85 else 0.0)
        original_hash = hashlib.sha256(src.read_bytes()).digest()
        out = self.root / "normalized.wav"
        _, report = self.cli("calibrate-sfx", src, "-o", out, "--variants", "3")
        self.assertEqual(len(report["variants"]), 3)
        lengths = {x["duration_sec"] for x in report["variants"]}
        self.assertEqual(len(lengths), 3)
        for x in report["variants"]:
            self.assertLess(x["duration_sec"], 0.75)
            self.assertAlmostEqual(x["rms_dbfs"], -24, delta=1.0)
        self.assertEqual(original_hash, hashlib.sha256(src.read_bytes()).digest())


if __name__ == "__main__":
    unittest.main()
