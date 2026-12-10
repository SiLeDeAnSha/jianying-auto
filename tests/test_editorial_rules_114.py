import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from interview_rules import is_broll, validate_interview_plan


def shot(start, duration=2, **metadata):
    return {"_start_us": int(start * 1e6), "_dur_us": int(duration * 1e6), **metadata}


def interview(start, src_start, **metadata):
    return shot(start, role="interview", volume=1, src=start_path,
                src_start=src_start,
                tail_review={"posture": "clean", "sample_offsets_sec": [0.1, 1.9],
                             "keep_on_camera_reason": "reaction"},
                **metadata)


start_path = "interview_camera_a.mp4"
PRESET = {"editorial_preset": "documentary"}


class EditorialRules114Test(unittest.TestCase):
    def validate(self, plan, tracks):
        return validate_interview_plan(plan, 1920, 1080, tracks)

    def test_source_aliases_and_grade_versions_cross_tracks(self):
        plan = {**PRESET, "media": {
            "first": "assets/graded_v10/C0417_v10.mp4",
            "next": "assets/graded_v19/C0417_proxy_graded_v19.mp4",
        }}
        tracks = [("video", "BrollOverlay", [shot(0, src="first")]),
                  ("video", "Other", [shot(5, role="b-roll", src="next")])]
        with self.assertRaisesRegex(ValueError, "source reuse.*0.000s.*5.000s"):
            self.validate(plan, tracks)
        self.assertIsNone(self.validate({"media": plan["media"]}, tracks))
        report = self.validate({"media": plan["media"], "check_broll_reuse": True}, tracks)
        self.assertIn("WARN B-roll source reuse", report["warnings"][0])
        tracks[1][2][0]["allow_reuse"] = True
        self.assertFalse(self.validate(plan, tracks)["warnings"])

    def test_different_camera_numbers_and_unrelated_folders_are_not_merged(self):
        tracks = [("video", "B-roll", [
            shot(0, src="course-a/graded_v10/C0417_v10.mp4"),
            shot(2, src="course-a/graded_v10/C0418_v10.mp4"),
            shot(4, src="course-b/graded_v19/C0417_v19.mp4"),
            shot(6, src="course-b/DSC_0177.mov"),
            shot(8, src="course-b/DSC_0177.mp4"),
        ])]
        self.assertFalse(self.validate(PRESET, tracks)["warnings"])

    def test_explicit_raw_path_or_id_unifies_unrelated_proxy_names(self):
        p = shot(0, src="assets/graded_v10/first.mp4", raw_path="originals/class.mov")
        q = shot(2, src="assets/graded_v10/second.mp4", raw_path="originals/class.mov")
        for a, b in ((p, q), (p, shot(2, src="originals/class.mov")),
                     (dict(p, source_id="same"), dict(q, raw_path="elsewhere", source_id="same"))):
            with self.subTest(a=a, b=b), self.assertRaisesRegex(ValueError, "source reuse"):
                self.validate(PRESET, [("video", "Broll", [a, b])])
        self.assertFalse(self.validate(
            PRESET, [("video", "Broll", [dict(p, source_id="camera-A"), dict(q, source_id="camera-B")])]
        )["warnings"])

    def test_generated_grade_manifest_maps_exact_proxy_and_raw_timecode(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp).resolve()
            first, second, raw = [str(folder / name) for name in ("t01_s01.mp4", "t01_s02.mp4", "raw.mov")]
            rows = [{"source": raw, "proxy": first, "proxy_source_in": 10},
                    {"source": raw, "proxy": second, "proxy_source_in": 12}]
            (folder / "graded_manifest.json").write_text(json.dumps({"shots": rows}), encoding="utf-8")
            clips = [shot(0, src=first), shot(4, src=second)]
            with self.assertRaisesRegex(ValueError, "source reuse"):
                self.validate(PRESET, [("video", "Broll", clips)])
            interviews = [dict(interview(0, 0), src=first), dict(interview(2, 0), src=second)]
            self.validate(PRESET, [("video", "Main", interviews)])  # 10–12 then 12–14; proxy starts both 0.
            interviews[1]["source_offset_sec"] = 15
            with self.assertRaisesRegex(ValueError, "jump cut.*3.000s"):
                self.validate(PRESET, [("video", "Main", interviews)])

    def test_no_role_fallback_for_explicit_non_broll_or_interview(self):
        self.assertTrue(is_broll({}, "B-roll Overlay"))
        for seg in ({"role": "title"}, {"role": "interview"}, {"interview": True}):
            self.assertFalse(is_broll(seg, "BrollOverlay"))

    def test_jump_uses_edit_playback_speed_and_timecode(self):
        a = interview(0, 1, speed=2)
        b = interview(2, 5)
        self.assertFalse(self.validate(PRESET, [("video", "Main", [a, b])])["warnings"])
        b["src_start"] = 6
        with self.assertRaisesRegex(ValueError, "Uncovered interview jump cut at 2.000s.*1.000s"):
            self.validate(PRESET, [("video", "Main", [a, b])])
        b["allow_jump_cut"] = True
        self.assertFalse(self.validate(PRESET, [("video", "Main", [a, b])])["warnings"])

    def test_jump_requires_muted_visible_upper_coverage_on_both_sides(self):
        previous, incoming = interview(0, 1), interview(2, 7)
        left, right = shot(1.75, .25, role="broll"), shot(2, .25, role="broll")
        base = ("video", "Main", [incoming, previous])  # Deliberately out of order.
        above = ("video", "Overlay", [left, right])
        self.validate(PRESET, [base, above])
        for segments, forward in (
            ([left], True),
            ([left, dict(right, volume=.1)], True),
            ([left, dict(right, clip={"alpha": 0})], True),
            ([left, dict(right, clip={"alpha": .2})], True),
            ([left, dict(right, _start_us=2_001_000)], True),
            ([left, right], False),
        ):
            overlay = ("video", "Overlay", segments)
            with self.subTest(segments=segments, forward=forward), self.assertRaisesRegex(ValueError, "Uncovered interview jump cut"):
                self.validate(PRESET, [base, overlay] if forward else [overlay, base])

    def test_unrelated_source_timecodes_not_compared(self):
        a = interview(0, 1, speaker="same person")
        b = dict(interview(2, 17, speaker="same person"), src="second_recording.mp4")
        self.assertFalse(self.validate(PRESET, [("video", "Main", [a, b])])["warnings"])

    def test_group_mismatch_requires_actual_overlap_and_explicit_metadata(self):
        talking = ("video", "Main", [interview(0, 5, group="茶文化")])
        other = shot(1, group="PS")
        same = shot(1, group="茶文化")
        under = ("video", "Broll", [other])
        above = ("video", "Broll", [other])
        report = self.validate({}, [talking, above])
        self.assertIn("WARN B-roll group mismatch at 1.000s", report["warnings"][0])
        with self.assertRaisesRegex(ValueError, "group mismatch"):
            self.validate({"strict_broll_groups": True}, [talking, above])
        self.assertIsNone(self.validate({}, [under, talking]))
        for overlay in (same, shot(1), shot(2, group="PS")):
            self.assertIsNone(self.validate({}, [talking, ("video", "Broll", [overlay])]))


if __name__ == "__main__":
    unittest.main()
