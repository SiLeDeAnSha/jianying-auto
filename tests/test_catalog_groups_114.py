"""Offline regressions for per-course footage group metadata and recommendations."""
from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import catalog_tools
import media_tools
import plan_tools


class CatalogGroupsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.catalog = self.root / "catalog.json"
        self.plan = self.root / "plan.json"
        self.rows = [
            self.clip("clip_001", "class-a/C0417.mp4", "夏梦楠_AI茶文化"),
            self.clip("clip_002", "class-a/C0418.mp4", "夏梦楠_AI茶文化"),
            self.clip("clip_003", "class-b/C0418.mp4", "江娟_PS"),
            self.clip("clip_004", "class-a/B0419.mp4"),
            self.clip("clip_005", "class-a/C0420.mp4", "夏梦楠_AI茶文化"),
        ]
        self.write_catalog()

    def clip(self, ident, relative, group=None):
        path = self.root / relative
        path.parent.mkdir(exist_ok=True)
        path.touch()
        row = {"id": ident, "file": path.name, "path": relative}
        if group is not None:
            row["group"] = group
        return row

    def write_catalog(self):
        self.catalog.write_text(json.dumps({"clips": self.rows}, ensure_ascii=False), encoding="utf-8")

    @staticmethod
    def invoke(module, *argv):
        args = module.build_parser().parse_args([str(a) for a in argv])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = args.func(args)
        return code, json.loads(output.getvalue())

    def groups_in_catalog(self):
        return {row["id"]: row.get("group") for row in json.loads(self.catalog.read_bytes())["clips"]}

    def test_annotate_exact_id_and_exact_relative_path(self):
        code, result = self.invoke(catalog_tools, "annotate", "--catalog", self.catalog,
                                   "--id", "clip_001", "--path", "class-b/C0418.mp4", "--group", " 新组 ")
        self.assertEqual(code, 0, result)
        self.assertEqual(result["updated"], ["clip_001", "clip_003"])
        groups = self.groups_in_catalog()
        self.assertEqual(groups["clip_001"], "新组")
        self.assertEqual(groups["clip_003"], "新组")
        self.assertEqual(groups["clip_002"], "夏梦楠_AI茶文化")

    def test_ranges_are_inclusive_prefix_exact_and_ambiguous_range_is_atomic(self):
        original = self.catalog.read_bytes()
        code, result = self.invoke(catalog_tools, "annotate", "--catalog", self.catalog,
                                   "--range", "C0417-C0420", "--group", "new")
        self.assertEqual(code, 1)
        self.assertIn("C0417-C0420 (418)", result["ambiguous"])
        self.assertEqual(self.catalog.read_bytes(), original)

        self.rows.pop(2)
        self.write_catalog()
        code, result = self.invoke(catalog_tools, "annotate", "--catalog", self.catalog,
                                   "--range", "C0417-C0420", "--group", "new")
        self.assertEqual(code, 0, result)
        self.assertEqual(result["updated"], ["clip_001", "clip_002", "clip_005"])
        self.assertIsNone(self.groups_in_catalog()["clip_004"])
        code, result = self.invoke(catalog_tools, "annotate", "--catalog", self.catalog,
                                   "--range", "clip_002-clip_004", "--group", "range-by-id")
        self.assertEqual(code, 0, result)
        self.assertEqual(result["updated"], ["clip_002", "clip_004"])

    def test_batch_group_selectors_do_not_guess_by_substring(self):
        updates = self.root / "updates.json"
        updates.write_text(json.dumps([{"path": "class-a/C0417.mp4", "group": "exact"},
                                       {"id": "0419", "group": "guessed"}]), encoding="utf-8")
        original = self.catalog.read_bytes()
        code, result = self.invoke(catalog_tools, "annotate", "--catalog", self.catalog, "--updates", updates)
        self.assertEqual(code, 1)
        self.assertEqual(result["not_found"], ["0419"])
        self.assertEqual(self.catalog.read_bytes(), original)

    def test_group_survives_incremental_scan(self):
        meta = {"ok": True, "width": 1920, "height": 1080, "fps": 25, "duration_sec": 4, "has_video": True}
        with patch.object(media_tools, "_find_binary", return_value="ffprobe"), \
                patch.object(media_tools, "probe_file", return_value=meta):
            code, result = self.invoke(catalog_tools, "init", self.root, "-o", self.catalog, "--merge-existing")
        self.assertEqual(code, 0, result)
        self.assertEqual(self.groups_in_catalog()["clip_002"], "夏梦楠_AI茶文化")
        self.assertEqual(self.groups_in_catalog()["clip_003"], "江娟_PS")

    def suggestions(self, *extra):
        meta = {"ok": True, "has_video": True, "width": 1920, "height": 1080, "fps": 25, "duration_sec": 4}
        with patch.object(media_tools, "_find_binary", return_value="ffprobe"), \
                patch.object(media_tools, "probe_file", return_value=meta):
            code, result = self.invoke(plan_tools, "suggest-alternatives", "--plan", self.plan, "--index", "0", *extra)
        self.assertEqual(code, 0, result)
        return result

    def test_suggestions_use_catalog_groups_by_full_path_and_prefer_same_group(self):
        plan = {"tracks": [{"type": "video", "segments": [{"src": str(self.root / self.rows[0]["path"]), "duration": 2}]}]}
        self.plan.write_text(json.dumps(plan), encoding="utf-8")
        result = self.suggestions()
        self.assertEqual(result["target_shot"]["group"], "夏梦楠_AI茶文化")
        self.assertEqual([c["path"] for c in result["candidates"]], [
            str(self.root / self.rows[1]["path"]), str(self.root / self.rows[4]["path"]),
        ])
        cross = self.suggestions("--allow-cross-group")
        self.assertEqual([c["group"] for c in cross["candidates"][:2]], ["夏梦楠_AI茶文化"] * 2)
        self.assertEqual({c["group"] for c in cross["candidates"][2:]}, {"江娟_PS", None})
        override = self.suggestions("--group", "江娟_PS")
        self.assertEqual([c["path"] for c in override["candidates"]], [str(self.root / self.rows[2]["path"])])

        plan["tracks"][0]["segments"][0]["group"] = "江娟_PS"
        self.plan.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
        self.assertEqual([c["path"] for c in self.suggestions()["candidates"]], [str(self.root / self.rows[2]["path"])])


if __name__ == "__main__":
    unittest.main()
