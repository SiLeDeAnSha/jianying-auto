"""CLI regressions for exact hot-swap timings and plan publication."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg required")
class TestSwapTransaction(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="jy_swap_source_")
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.source = Path(cls.tmp.name) / "original.mp4"
        cls.short_clip = Path(cls.tmp.name) / "short.mp4"
        cls.video_shorter_than_audio = Path(cls.tmp.name) / "long_audio.mp4"
        cls.music = Path(cls.tmp.name) / "music.wav"
        for path, duration in [(cls.source, 4), (cls.short_clip, .96),
                               (cls.video_shorter_than_audio, 1)]:
            cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                   f"testsrc2=s=128x72:r=25:d={duration}"]
            if path == cls.video_shorter_than_audio:
                cmd += ["-f", "lavfi", "-i", "sine=frequency=330:duration=4",
                        "-c:a", "aac"]
            cmd += ["-c:v", "libx264", str(path)]
            subprocess.run(cmd, check=True, capture_output=True)
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                        "sine=frequency=440:duration=3", str(cls.music)], check=True, capture_output=True)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="jy_swap_transaction_")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.plan_path = self.base / "plan.json"
        self.draft_root = self.base / "drafts"
        self.plan = {
            "draft_name": "Hot swap test",
            "width": 320, "height": 180,
            "leaders_file": "roster.json",
            "tracks": [
                {"name": "Picture", "type": "video", "segments": [
                    {"src": str(self.source), "start": .25, "duration": 2.000001,
                     "transition": {"name": "叠化", "duration": .1}, "clip": {"scale": 1.02}},
                    {"src": str(self.source), "end": 3.350001, "volume": .7}]},
                {"name": "Music", "type": "audio", "segments": [
                    {"src": str(self.music), "start": 0, "duration": 1, "volume": .3}]},
                {"name": "Captions", "type": "text", "segments": [
                    {"text": "Test caption", "start": 0, "duration": 1}]},
            ],
        }
        (self.base / "roster.json").write_text("[]", encoding="utf-8")
        self.write_plan()

    def write_plan(self):
        self.original = (json.dumps(self.plan, ensure_ascii=False, indent=2) + "\n").encode()
        self.plan_path.write_bytes(self.original)

    def swap(self, *options, source=None, index=0):
        target = ["--index", str(index)] if index is not None else []
        proc = subprocess.run(
            [sys.executable, "-B", str(SCRIPTS / "plan_tools.py"), "replace-shot",
             "--plan", str(self.plan_path), *target, "--new-src", str(source or self.short_clip),
             "--root", str(self.draft_root), *options],
            capture_output=True, text=True, encoding="utf-8",
        )
        self.assertTrue(proc.stdout.strip(), proc.stderr)
        return proc, json.loads(proc.stdout)

    def assert_plan_unchanged(self, out=None):
        self.assertEqual(self.plan_path.read_bytes(), self.original)
        self.assertFalse(list(self.base.rglob(".plan_swap_*")))
        if out is not None:
            self.assertEqual(out.read_bytes(), b"already present\n")

    def test_unfit_after_speed_floor_and_explicit_source_start(self):
        self.plan["tracks"][0]["segments"][0]["duration"] = 5.25
        self.plan["tracks"][0]["segments"][1]["end"] = 6.5
        self.write_plan()
        out = self.base / "prior output.json"
        out.write_bytes(b"already present\n")
        proc, payload = self.swap("--auto-fit-speed", "--src-start", ".12", "--output", str(out))
        self.assertNotEqual(proc.returncode, 0, payload)
        self.assertIn("0.25x", payload["error"])
        self.assert_plan_unchanged(out)

        self.plan["tracks"][0]["segments"][0]["duration"] = .4
        self.plan["tracks"][0]["segments"][1]["end"] = 3.350001
        self.write_plan()
        proc, payload = self.swap("--src-start", ".70", "--speed", "1", "--output", str(out))
        self.assertNotEqual(proc.returncode, 0, payload)
        self.assertIn(".700000s", payload["error"])
        self.assert_plan_unchanged(out)

    def test_replace_keeps_same_source_provenance_but_never_inherits_it_across_files(self):
        provenance = {"source_id": "clip-A", "raw_path": "raw-a.mov", "source_offset_sec": 3.5, "allow_reuse": True}
        self.plan["tracks"][0]["segments"][0].update(provenance, group="class_a")
        self.plan["media"] = {"same-source-alias": str(self.source)}
        self.plan["catalog"] = "catalog.json"
        self.write_plan()
        for key, source, keep in (("same", "same-source-alias", True), ("swapped", self.short_clip, False)):
            with self.subTest(keep=keep):
                output = self.base / "versions" / f"{key}.json"
                proc, report = self.swap("--auto-fit-speed", "--output", str(output), source=source)
                self.assertEqual(proc.returncode, 0, report)
                written = json.loads(output.read_bytes())
                segment = written["tracks"][0]["segments"][0]
                self.assertEqual({k: segment[k] for k in provenance if k in segment}, provenance if keep else {})
                self.assertEqual(segment["group"], "class_a")
                self.assertEqual(written["catalog"], str(self.base / "catalog.json"))
                self.assert_plan_unchanged()

    def test_reject_nonfinite_or_nonpositive_timing(self):
        for flag in ("--speed=nan", "--speed=inf", "--speed=0", "--speed=-1",
                     "--src-start=nan", "--src-start=-1", "--src-start=inf"):
            with self.subTest(flag=flag):
                proc, payload = self.swap(flag)
                self.assertNotEqual(proc.returncode, 0, payload)
                self.assertIn("finite", payload["error"])
                self.assert_plan_unchanged()

    def test_long_audio_cannot_masquerade_as_video_duration(self):
        proc, payload = self.swap(source=self.video_shorter_than_audio)
        self.assertNotEqual(proc.returncode, 0, payload)
        self.assertIn("1.000000s available", payload["error"])
        self.assert_plan_unchanged()

    def test_failed_build_leaves_input_and_existing_or_absent_outputs_alone(self):
        dest = self.base / "old plan.json"
        dest.write_bytes(b"already present\n")
        absent = self.base / "not created.json"
        for target in (self.plan_path, dest, absent):
            with self.subTest(target=target.name):
                proc, payload = self.swap("--auto-fit-speed", "--build", "--color-profile", "bad-profile",
                                          "--output", str(target))
                self.assertNotEqual(proc.returncode, 0, payload)
                self.assertFalse(payload["build"]["ok"])
                self.assertIsNone(payload["plan_written"])
                self.assertIn("color_profile", payload["error"])
                self.assert_plan_unchanged(dest)
                self.assertFalse(absent.exists())

    def test_build_publishes_moved_plan_with_same_sequence_and_plan_relative_reference(self):
        target = self.base / "another dir" / "plan.json"
        target.parent.mkdir()
        # Selecting this one instead of the original relative roster would fail the build.
        (target.parent / "roster.json").write_text("BROKEN", encoding="utf-8")
        proc, payload = self.swap("--auto-fit-speed", "--src-start", ".12",
                                  "--build", "--output", str(target))
        self.assertEqual(proc.returncode, 0, payload)
        self.assertTrue(payload["build"]["ok"])
        self.assertEqual(payload["build"]["transitions_count"], 1)
        self.assertEqual(payload["plan_written"], str(target))
        self.assert_plan_unchanged()
        after = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(after["leaders_file"], str(self.base / "roster.json"))
        self.assertEqual(after["tracks"][1:], self.plan["tracks"][1:])
        self.assertEqual(after["tracks"][0]["segments"][1], self.plan["tracks"][0]["segments"][1])
        first = after["tracks"][0]["segments"][0]
        self.assertEqual(first["duration"], 2.000001)
        self.assertEqual(first["src_start"], .12)
        self.assertEqual(first["transition"], self.plan["tracks"][0]["segments"][0]["transition"])
        draft = Path(payload["build"]["draft_dir"]) / "draft_content.json"
        video = json.loads(draft.read_text(encoding="utf-8"))["tracks"][0]["segments"]
        self.assertEqual(video[0]["target_timerange"], {"start": 250000, "duration": 2000001})
        self.assertEqual(video[1]["target_timerange"]["start"], 2250001)

    def test_atomic_in_place_without_build_keeps_exact_start_near_one_x(self):
        self.plan["tracks"][0]["segments"][0]["duration"] = .9
        self.write_plan()
        proc, payload = self.swap("--speed", ".99998", "--src-start", ".06")
        self.assertEqual(proc.returncode, 0, payload)
        self.assertEqual(payload["plan_written"], str(self.plan_path))
        edited = json.loads(self.plan_path.read_text(encoding="utf-8"))
        self.assertEqual(edited["tracks"][0]["segments"][0]["src_start"], .06)
        self.assertAlmostEqual(edited["tracks"][0]["segments"][0]["speed"], .99998)
        self.assertFalse(list(self.base.rglob(".plan_swap_*")))


    def test_new_build_increments_version_prefix_or_adds_v2(self):
        for i, (before, expected) in enumerate((
            ("v1_合成样片", "v2_合成样片"), ("v9_合成样片", "v10_合成样片"), ("未编号样片", "v2_未编号样片"),
        )):
            with self.subTest(name=before):
                self.plan["draft_name"] = before
                self.write_plan()
                dest = self.base / f"output_{i}.json"
                proc, report = self.swap("--build", "--auto-fit-speed", "--output", str(dest))
                self.assertEqual(proc.returncode, 0, report)
                self.assertEqual(report["draft_name"], expected)
                self.assertEqual(report["build"]["draft_name"], expected)
                self.assertEqual(json.loads(dest.read_text(encoding="utf-8"))["draft_name"], expected)
                self.assertTrue((self.draft_root / expected / "draft_content.json").is_file())
                self.assert_plan_unchanged()

    def test_plan_only_or_allow_replace_do_not_rename_and_explicit_override_wins(self):
        self.plan["draft_name"] = "v1_合成样片"
        self.write_plan()
        for i, (flags, expected) in enumerate((
            ([], "v1_合成样片"),
            (["--build", "--allow-replace"], "v1_合成样片"),
            (["--build", "--new-draft-name", "人工指定旧式名称"], "人工指定旧式名称"),
        )):
            with self.subTest(flags=flags):
                dest = self.base / f"override_{i}.json"
                proc, report = self.swap("--auto-fit-speed", "--output", str(dest), *flags)
                self.assertEqual(proc.returncode, 0, report)
                self.assertEqual(report["draft_name"], expected)
                self.assertEqual(json.loads(dest.read_text(encoding="utf-8"))["draft_name"], expected)
                self.assert_plan_unchanged()

    def test_auto_version_never_overwrites_existing_draft(self):
        self.plan["draft_name"] = "v1_合成样片"
        self.write_plan()
        existing = self.draft_root / "v2_合成样片"
        existing.mkdir(parents=True)
        marker = existing / "existing.txt"
        marker.write_text("existing", encoding="utf-8")
        dest = self.base / "not published.json"
        proc, report = self.swap("--build", "--auto-fit-speed", "--output", str(dest))
        self.assertNotEqual(proc.returncode, 0, report)
        self.assertIn("refusing to overwrite", report["error"])
        self.assertEqual(marker.read_text(encoding="utf-8"), "existing")
        self.assertFalse(dest.exists())
        self.assert_plan_unchanged()

    def test_at_an_exact_shared_boundary_picks_next_shot(self):
        proc, payload = self.swap("--at", "2.250001", "--auto-fit-speed", index=None)
        self.assertEqual(proc.returncode, 0, payload)
        self.assertEqual(payload["replaced_index"], 1)
        self.assertEqual(payload["time_range_sec"], [2.250001, 3.350001])
        after = json.loads(self.plan_path.read_text(encoding="utf-8"))
        self.assertEqual(after["tracks"][0]["segments"][0], self.plan["tracks"][0]["segments"][0])
