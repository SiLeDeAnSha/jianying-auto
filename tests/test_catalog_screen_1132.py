"""The public Python catalog API uses the same signed resume as CLI/WebUI."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from test_decision_screener import ds, _make_item


class TestCatalogScreening(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "clip.mp4"
        self.source.write_bytes(b"old fixture")
        self.out = self.root / "output"
        self.rubric = ds.load_rubric(None, None)

    def _catalog(self):
        return {"clips": [{"id": "clip_001", "path": str(self.source), "file": self.source.name,
                           "duration_sec": 12, "fps": 25}]}

    def _call(self, *, resume=True, catalog=None):
        return ds.screen_catalog_clips(self._catalog() if catalog is None else catalog,
                                       self.rubric, "promo_hype", self.out, "unused", "unused", "unused",
                                       resume=resume)

    def _score(self, task, *_):
        return {
            **_make_item(task["clip_id"], self.source.name, str(self.source)),
            "score_input_signature": task.get("score_input_signature"),
        }

    def test_only_exact_signed_and_unchanged_inputs_resume(self):
        with patch.object(ds, "evaluate_task", side_effect=self._score) as score:
            first = self._call()
            self.assertEqual(first["evaluated_now"], 1)
            raw = Path(first["raw_decisions"])
            self.assertTrue(json.loads(raw.read_text())["items"][0]["score_input_signature"])
            self.assertEqual(self._call()["reused_cache"], 1)
            self.source.write_bytes(b"replacement fixture")
            self.assertEqual(self._call()["evaluated_now"], 1)
            payload = json.loads(raw.read_text())
            payload["items"][0].pop("score_input_signature")
            raw.write_text(json.dumps(payload))
            self.assertEqual(self._call()["evaluated_now"], 1)
            self.assertEqual(score.call_count, 3)

    def test_forced_all_failed_keeps_every_previous_artifact_and_catalog(self):
        with patch.object(ds, "evaluate_task", side_effect=self._score):
            before = self._call()
        files = {Path(before[k]): Path(before[k]).read_bytes()
                 for k in ("raw_decisions", "ranking_csv", "review_html")}
        original = self._catalog()
        catalog = self._catalog()
        with patch.object(ds, "evaluate_task", side_effect=RuntimeError("fixture failed")) as score:
            result = self._call(resume=False, catalog=catalog)
            self.assertEqual(score.call_count, 1)
        self.assertFalse(result["ok"])
        self.assertEqual((result["failed_count"], result["reused_cache"], result["updated_clips"]), (1, 0, 0))
        self.assertEqual(catalog, original)
        self.assertEqual({p: p.read_bytes() for p in files}, files)
