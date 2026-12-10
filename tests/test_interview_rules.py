import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from interview_rules import validate_interview_plan


class TestInterviewRules(unittest.TestCase):
    def setUp(self):
        self.plan = {"editorial_preset": "documentary"}

    def validate(self, segment=None, plan=None, size=(1920, 1080)):
        tracks = [("video", "video", [] if segment is None else [segment])]
        return validate_interview_plan(self.plan if plan is None else plan, *size, tracks)

    def test_legacy_is_not_changed_and_explicit_alternate_format(self):
        self.assertIsNone(self.validate(plan={}, size=(1080, 1920)))
        with self.assertRaisesRegex(ValueError, "16:9"):
            self.validate(size=(1080, 1920))
        self.assertEqual(self.validate(plan={**self.plan, "allow_letterbox": True}, size=(1080, 1920))["preset"], "documentary")
        with self.assertRaisesRegex(ValueError, "letterbox"):
            self.validate({"role": "letterbox"})

    def test_black_end_card_requires_explicit_override(self):
        with self.assertRaisesRegex(ValueError, "end card"):
            self.validate({"role": "black_end_card"})
        self.validate({"role": "black_end_card"}, {**self.plan, "allow_black_outro": True})

    def test_headroom_checked_after_reframe(self):
        base = {"role": "interview", "_dur_us": 4_000_000, "tail_review": {
            "posture": "clean", "sample_offsets_sec": [1.6, 3.9], "keep_on_camera_reason": "reaction"}}
        self.validate(base)
        for headroom in (None, True, 0.079, 1.01, float("nan")):
            with self.subTest(headroom=headroom), self.assertRaisesRegex(ValueError, "headroom"):
                self.validate({**base, "clip": {"scale": 1.2}, "headroom": headroom})
        self.assertEqual(self.validate({**base, "zoom": [1, 1.08], "headroom": .08})["headroom_checked"], 1)

    def test_broll_timing_is_advisory(self):
        self.assertFalse(self.validate({"role": "b-roll", "_dur_us": 2_000_000})["warnings"])
        self.assertIn("1.4–2.6s", self.validate({"role": "broll", "_dur_us": 5_000_000})["warnings"][0])

    def test_tail_review_requires_frames_near_both_ends(self):
        segment = {"role": "interview", "_start_us": 10_000_000, "_dur_us": 6_000_000}
        with self.assertRaisesRegex(ValueError, "last 2.50s"):
            self.validate(segment)
        for offsets in ([3.9, 4.1], [3.4, 5.9], [3.6, 6], [float("nan"), 5.9], [5.8, 5.8]):
            with self.subTest(offsets=offsets), self.assertRaises(ValueError):
                self.validate({**segment, "tail_review": {"posture": "clean", "sample_offsets_sec": offsets}})
        result = self.validate({**segment, "tail_review": {"posture": "clean", "sample_offsets_sec": [3.6, 4.8, 5.9]}})
        self.assertEqual(result["tail_reviews"][0]["start"], 13.5)
        self.assertIn("classroom B-roll", result["warnings"][0])
        quiet = self.validate({**segment, "tail_review": {"posture": "clean", "sample_offsets_sec": [3.6, 5.9],
                                                        "keep_on_camera_reason": "Hold on the reaction"} })
        self.assertFalse(quiet["warnings"])

    def test_bad_posture_needs_gapless_muted_cover_on_higher_track(self):
        interview = {"role": "interview", "_start_us": 10_000_000, "_dur_us": 6_000_000,
                     "volume": 1, "answer_id": "a", "tail_review": {
                         "posture": "needs_cover", "sample_offsets_sec": [3.6, 5.9]}}
        first = {"role": "classroom_highlight", "_start_us": 13_500_000, "_dur_us": 1_000_000, "covers_answer": "a"}
        last = {"role": "broll", "_start_us": 14_500_000, "_dur_us": 1_500_000, "covers_answer": "a"}
        base = ("video", "interview", [interview])
        def check(shots):
            return validate_interview_plan(self.plan, 1920, 1080, [base, ("video", "overlay", shots)])
        for shots in ([], [first, {**last, "volume": 1}], [first, {**last, "_start_us": 14_550_000}],
                      [first, {**last, "covers_answer": "b"}]):
            with self.subTest(shots=shots), self.assertRaisesRegex(ValueError, "muted classroom B-roll"):
                check(shots)
        result = check([first, last])
        self.assertTrue(result["tail_reviews"][0]["broll_covered"])
        self.assertTrue(result["tail_reviews"][0]["voice_marked"])

    def test_short_answer_and_voice_on_separate_track(self):
        seg = {"role": "interview", "_start_us": 0, "_dur_us": 800_000,
               "tail_review": {"posture": "needs_cover", "sample_offsets_sec": [0.08, 0.71]}}
        cover = {"role": "broll", "_start_us": 0, "_dur_us": 800_000}
        tracks = [("video", "main", [seg]), ("video", "over", [cover])]
        with self.assertRaisesRegex(ValueError, "interview voice is not marked"):
            validate_interview_plan(self.plan, 1920, 1080, tracks)
        tracks.append(("audio", "voice", [{"role": "interview_voice", "_start_us": 0, "_dur_us": 800_000}]))
        self.assertTrue(validate_interview_plan(self.plan, 1920, 1080, tracks)["tail_reviews"][0]["voice_marked"])

    def test_nameplate_topic_role_reminder_and_equal_members(self):
        bare = {"title": "职教中心 · 教师"}
        one = {**bare, "topic_role": "获奖团队成员"}
        flagged = {**bare, "topic_role": "获奖团队负责人"}
        self.assertIn("verified topic_role", self.validate(plan={**self.plan, "lower_third": bare})["warnings"][0])
        self.assertFalse(self.validate(plan={**self.plan, "shared_topic_role": "获奖团队成员", "lower_third": [one, one]})["warnings"])
        with self.assertRaisesRegex(ValueError, "shared_topic_role"):
            self.validate(plan={**self.plan, "shared_topic_role": "获奖团队成员", "lower_third": [one, flagged]})
        with self.assertRaisesRegex(ValueError, "official topic_role_source"):
            self.validate(plan={**self.plan, "lower_third": flagged})
        cited = [{**x, "topic_role_source": "Official release, named role"} for x in [one, flagged]]
        self.assertFalse(self.validate(plan={**self.plan, "lower_third": cited})["warnings"])
