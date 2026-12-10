import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import decision_screener as screen


class TestScreenCache(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.raw = self.root / "raw.json"
        self.source = self.root / "original" / "one.mp4"
        self.source.parent.mkdir()
        self.source.write_bytes(b"synthetic clip bytes")
        self.task = {"clip_id": "one.mp4", "catalog_id": "clip1", "abs_path": str(self.source),
                     "rel_path": "one.mp4", "segment_label": "full", "start_sec": 0, "end_sec": 1,
                     "seg_dur": None, "tags": ["old"]}
        self.config = {"resolution": "low", "fps": 2.0, "max_height": 480, "low_spec": False}

    def check(self, task=None, questions=None, model="test-model", **config):
        return screen._resume_tasks([self.task if task is None else task], self.raw, {"model": model},
                                    {"q": {"label": "test"}} if questions is None else questions,
                                    **{**self.config, **config})

    def seed(self, *, use_signature=True):
        pending, rejected = self.check()
        self.assertEqual(len(pending), 1)
        self.assertFalse(rejected)
        row = {"clip_id": "one.mp4", "answers": {"q": {"choice": "good"}}, "abs_path": str(self.source)}
        if use_signature:
            row["score_input_signature"] = pending[0]["score_input_signature"]
        self.raw.write_text(json.dumps({"items": [row]}))

    def test_matching_sources_resume_and_metadata_refreshes(self):
        self.seed()
        pending, cached = self.check({**self.task, "clip_id": "renamed", "tags": ["updated"]})
        self.assertFalse(pending)
        self.assertEqual((cached[0]["clip_id"], cached[0]["tags"]), ("renamed", ["updated"]))

    def test_different_sources_ranges_or_queries_do_not_resume(self):
        self.seed()
        other = self.root / "other" / "one.mp4"
        other.parent.mkdir()
        other.write_bytes(self.source.read_bytes())
        cases = [
            self.check({**self.task, "abs_path": str(other)}),
            self.check({**self.task, "start_sec": 0.01, "seg_dur": 0.99}),
            self.check(fps=0.5),
            self.check(model="different"),
            self.check(questions={"q": {"label": "changed"}}),
            self.check(allow_resume=False),
        ]
        self.source.write_bytes(b"replacement bytes")
        cases.append(self.check())
        for pending, cached in cases:
            self.assertEqual(len(pending), 1)
            self.assertFalse(cached)

    def test_unsigned_legacy_scores_remain_readable_but_are_not_resumed(self):
        self.seed(use_signature=False)
        original = self.raw.read_bytes()
        pending, cached = self.check()
        self.assertEqual(len(pending), 1)
        self.assertFalse(cached)
        self.assertEqual(self.raw.read_bytes(), original)
