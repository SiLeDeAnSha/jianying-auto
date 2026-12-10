import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
from check_env import run_disk_audit


class ReviewCacheRepair(unittest.TestCase):
    def test_opaque_authoritative_saved_timeline_protects_all_caches(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            opaque = root / "opaque"
            sibling = root / "plain"
            for path in (opaque / "Resources", sibling / "Cache"):
                path.mkdir(parents=True)
            for draft in (opaque, sibling):
                (draft / "draft_content.json").write_text('{"tracks":[]}')
            (opaque / "draft_info.json").write_text("opaque saved timeline")
            a = opaque / "Resources" / "possibly-used-by-current-timeline"
            b = sibling / "Cache" / "possibly-shared-with-opaque-draft"
            for f in (a, b):
                f.write_bytes(b"synthetic")
            for confirm in (False, True):
                result = run_disk_audit(root, prune_target="all", confirm=confirm)
                self.assertEqual(result["drafts_with_unknown_references"], ["opaque"])
                self.assertEqual(result["freed_mb"], 0)
                self.assertEqual(len(result["pruned_items"]), 2)
                self.assertTrue(all(x["action"] == "skipped_encrypted_draft_refs_unknown" for x in result["pruned_items"]))
            self.assertTrue(a.exists() and b.exists())
            self.assertEqual((opaque / "draft_info.json").read_text(), "opaque saved timeline")

    def test_opaque_nested_timeline_is_not_ignored(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); draft = root / "plain"
            a = draft / "Resources" / "might-be-in-nested-timeline"
            a.parent.mkdir(parents=True); a.write_bytes(b"sample")
            (draft / "draft_info.json").write_text('{"tracks":[]}')
            sub = draft / "Timelines" / "nested" / "draft_info.json"
            sub.parent.mkdir(parents=True); sub.write_text("opaque")
            self.assertEqual(run_disk_audit(root, prune_target="all", confirm=True)["drafts_with_unknown_references"], ["plain"])
            self.assertTrue(a.exists())


class ReviewCatalogRepair(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.path = self.root / "catalog.json"
        self.path.write_text(json.dumps({"clips": [
            {"id": "partial", "file": "a/alternate_clip001.mp4"},
            {"id": "clip001.mp4", "file": "b/clip001.mp4"},
            {"id": "three", "file": "c/clip001.mp4"},
        ]}))

    def run_cli(self, *args):
        p = subprocess.run([sys.executable, "-B", str(SCRIPTS / "catalog_tools.py"), "annotate",
                            "--catalog", str(self.path), *args], capture_output=True, text=True, check=False)
        return p.returncode, json.loads(p.stdout)

    def test_exact_id_beats_partials_and_duplicate_basenames(self):
        code, result = self.run_cli("--id", "clip001.mp4", "--exclude")
        self.assertEqual(code, 0, result)
        self.assertEqual(result["updated"], ["clip001.mp4"])
        self.assertEqual([c["id"] for c in json.loads(self.path.read_text())["clips"] if c.get("exclude")], ["clip001.mp4"])

    def test_exact_filename_path_disambiguates_duplicate_basenames(self):
        catalog = json.loads(self.path.read_text())
        for idx, clip in enumerate(catalog["clips"][1:]):
            clip["file"] = "clip001.mp4"
            clip["path"] = str(self.root / str(idx) / clip["file"])
        self.path.write_text(json.dumps(catalog))
        code, result = self.run_cli("--id", catalog["clips"][2]["path"], "--exclude")
        self.assertEqual(code, 0, result)
        self.assertEqual(result["updated"], ["three"])

    def test_mixed_batch_error_changes_no_rows_nor_bytes(self):
        updates = self.root / "update.json"
        updates.write_text(json.dumps([{"id":"three","exclude":True},{"id":"001","exclude":True}, {"exclude":True}]))
        before = self.path.read_bytes()
        code, result = self.run_cli("--updates", str(updates))
        self.assertEqual(code, 1, result)
        self.assertEqual(len(result["ambiguous"]["001"]), 3)
        self.assertEqual(result["invalid_update_indices"], [2])
        self.assertEqual(self.path.read_bytes(), before)
