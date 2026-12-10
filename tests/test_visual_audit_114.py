"""Deterministic visual audit regressions: synthetic frames and one real decoder path."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from jy_core import media_env
from visual_audit import audit_visual_broll, difference_hash


def gradient(reverse=False):
    image = Image.new("L", (72, 64))
    image.putdata([((71 - x) if reverse else x) * 3 for _ in range(64) for x in range(72)])
    return image


def clip(src, time, *, dur=2.0, **kwargs):
    return {"src": src, "_start_us": int(time * 1e6), "_dur_us": int(dur * 1e6), **kwargs}


class VisualAuditTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_dhash_keeps_sixty_four_direction_bits(self):
        with gradient() as ascending, gradient(reverse=True) as descending:
            self.assertEqual(difference_hash(ascending), 2**64 - 1)
            self.assertEqual(difference_hash(descending), 0)
        with Image.new("L", (9, 8), 0) as single_bit:
            single_bit.putpixel((8, 7), 200)
            self.assertEqual(difference_hash(single_bit), 1)

    def test_timeline_order_adjacent_and_full_pairs_do_not_include_non_broll(self):
        with gradient() as same, gradient(reverse=True) as different:
            for name in ("a.png", "b.png", "c.png"):
                same.save(self.root / name)
            different.save(self.root / "distinct.png")
        report = audit_visual_broll(
            [
                ("text", "Captions", [clip("caption.png", 1, role="broll")]),
                ("video", "BrollOverlay", [clip("c.png", 8), clip("b.png", 2), clip("a.png", 0),
                                              clip("hidden.png", 1, clip={"alpha": 0})]),
                ("video", "Other", [clip("distinct.png", 5, role="cutaway"), clip("speaker.mp4", 2, role="interview")]),
            ],
            resolve_media=lambda name: self.root / name,
            threshold=0,
        )
        self.assertEqual((report["eligible"], report["checked"]), (4, 4))
        self.assertEqual(report["errors"], [])
        pairs = [(m["first"]["name"], m["second"]["name"], m["adjacent"], m["distance"]) for m in report["matches"]]
        self.assertEqual(pairs, [("a.png", "b.png", True, 0), ("a.png", "c.png", False, 0), ("b.png", "c.png", False, 0)])
        self.assertIn("a.png @ 0.000s and b.png @ 2.000s (dHash distance 0/64)", report["warnings"][0])

    def test_failed_sample_does_not_make_surrounding_clips_adjacent(self):
        with gradient() as image:
            image.save(self.root / "before.png")
            image.save(self.root / "after.png")
        report = audit_visual_broll(
            [("video", "B-roll", [clip("before.png", 0), clip("lost.mp4", 2), clip("after.png", 4)])],
            resolve_media=lambda name: self.root / name,
        )
        self.assertEqual((report["eligible"], report["checked"]), (3, 2))
        self.assertEqual(report["errors"][0]["name"], "lost.mp4")
        self.assertIn("could not sample", report["warnings"][0])
        self.assertFalse(report["matches"][0]["adjacent"])

    def test_resolved_video_uses_source_midpoint_at_playback_speed(self):
        video = self.root / "graded.mov"
        video.touch()
        resolve = Mock(return_value=video)
        with patch("visual_audit.read_video_frame", side_effect=lambda *args: gradient()) as decode:
            report = audit_visual_broll(
                [("video", "BrollOverlay", [clip("proxy-token", 10, dur=2, src_start=3, speed=2, src_end=99)])],
                resolve_media=resolve, ffmpeg="test-ffmpeg",
            )
        resolve.assert_called_once_with("proxy-token")
        decode.assert_called_once_with(video, 5.0, "test-ffmpeg")
        self.assertEqual(report["checked"], 1)

    def test_synthetic_video_matches_still_at_midpoint_not_video_head(self):
        try:
            ffmpeg = media_env.find_jianying_binary("ffmpeg", is_mac=sys.platform == "darwin", is_win=sys.platform == "win32")
        except FileNotFoundError:
            self.skipTest("ffmpeg unavailable")
        with gradient(reverse=True) as head, gradient() as selected:
            head.save(self.root / "frame0.png")
            selected.save(self.root / "frame1.png")
            selected.save(self.root / "match.png")
        movie = self.root / "two_frames.mkv"
        p = subprocess.run(
            [ffmpeg, "-nostdin", "-loglevel", "error", "-framerate", "2", "-i",
             str(self.root / "frame%d.png"), "-c:v", "ffv1", str(movie)],
            capture_output=True, timeout=20,
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        report = audit_visual_broll(
            [("video", "BrollOverlay", [clip(movie.name, 0, dur=1), clip("match.png", 1, dur=1)])],
            resolve_media=lambda name: self.root / name, ffmpeg=ffmpeg,
        )
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["checked"], 2)
        self.assertEqual(len(report["matches"]), 1)
        self.assertEqual(report["matches"][0]["first"]["source_sample_sec"], 0.5)
        self.assertEqual(report["matches"][0]["distance"], 0)

    def test_threshold_rejects_values_outside_bit_count(self):
        for value in (-1, 65, 0.5, True):
            with self.subTest(value=value), self.assertRaises(ValueError):
                audit_visual_broll([], resolve_media=Path, threshold=value)


if __name__ == "__main__":
    unittest.main()
