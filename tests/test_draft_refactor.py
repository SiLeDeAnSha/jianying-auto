import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/draft_tools.py"


class TestDraftRefactor(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.user_data = Path(temp.name) / "User Data"
        self.root = self.user_data / "Projects/com.lveditor.draft"
        self.draft = self.root / "One"
        self.draft.mkdir(parents=True)
        self.cache = self.user_data / "Cache/music"
        self.cache.mkdir(parents=True)

    def write(self, parent, name, data):
        p = parent / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf8")

    def cli(self, *args, code=0):
        proc = subprocess.run([sys.executable, "-B", str(SCRIPT), "--root", str(self.root), *args, "--json"],
                              capture_output=True, text=True, encoding="utf8", timeout=10)
        self.assertEqual(proc.returncode, code, proc.stderr + proc.stdout)
        self.assertFalse(proc.stderr, proc.stderr)
        return json.loads(proc.stdout)

    def cache_fixture(self):
        self.rows = [
            {"path": "selectedhash.mp3", "resourceId": "76543", "cacheType": 4},
            {"path": "newerwrong.mp3", "resourceId": "12345", "title": "Other track", "cacheType": 4},
            {"path": "beatonly.mp3", "resourceId": "beat#76543", "cacheType": 1},
        ]
        for row in self.rows:
            (self.cache / row["path"]).write_bytes(b"mock")
        os.utime(self.cache / self.rows[0]["path"], (1, 1))
        os.utime(self.cache / self.rows[1]["path"], (100, 100))
        self.write(self.cache, "downLoadcfg", {"list": self.rows})
        self.write(self.draft, "key_value.json", {"music": [{"materialId": "short-4", "name": "花间序曲"}]})
        self.write(self.draft, "attachment_editing.json", {"editing_draft": {"music": [
            {"materialId": "uuid-4", "resourceId": "76543"}
        ]}})
        self.write(self.draft, "common_attachment/attachment_id_mapping.json",
                   {"id_mapping": {"mapping": [{"short_id": "short-4", "uuid": "uuid-4"}]}})

    def test_music_exact_id_bridge_beats_newest_file_and_supports_title(self):
        self.cache_fixture()
        for args in (
            ("resolve-music", "One"),
            ("resolve-music", "--draft", "One", "--material-id", "short-4"),
            ("resolve-music", "One", "--name", "花间"),
        ):
            result = self.cli(*args)
            self.assertTrue(result["ok"])
            self.assertEqual(result["track"]["filename"], "selectedhash.mp3")
            self.assertIn("attachment_editing.json", result["track"]["sources"])
        self.assertEqual(self.cli("resolve-music", "--name", "Other")["track"]["filename"], "newerwrong.mp3")

    def test_missing_and_ambiguous_resolutions_refuse(self):
        self.cache_fixture()
        missing = self.cli("resolve-music", "One", "--material-id", "missing", code=1)
        self.assertIn("No deterministic match", missing["error"])
        self.assertFalse(missing["matches"])
        second = {"path": "alternate.mp3", "resourceId": "76543", "cacheType": 4}
        (self.cache / second["path"]).write_bytes(b"duplicate")
        self.write(self.cache, "downLoadcfg", {"list": [*self.rows, second]})
        ambiguous = self.cli("resolve-music", "One", "--material-id", "short-4", code=1)
        self.assertIn("Ambiguous", ambiguous["error"])
        self.assertEqual(len(ambiguous["matches"]), 2)
        self.write(self.draft, "attachment_editing.json", {"music": [
            {"materialId": "uuid-4", "resourceId": "76543", "path": "selectedhash.mp3"},
        ]})
        self.assertEqual(self.cli("resolve-music", "One")["track"]["filename"], "selectedhash.mp3")

    def test_untrusted_cache_paths_do_not_escape(self):
        self.cache_fixture()
        outside = self.cache.parent / "wrong.mp3"
        outside.write_bytes(b"not a cache track")
        entries = [{"resourceId": "76543", "path": "../wrong.mp3"}]
        if hasattr(os, "symlink"):
            try:
                (self.cache / "escape.mp3").symlink_to(outside)
                entries.append({"resourceId": "76543", "path": "escape.mp3"})
            except OSError:
                pass
        self.write(self.cache, "downLoadcfg", {"list": [*entries, *self.rows]})
        self.assertEqual(self.cli("resolve-music", "One")["track"]["path"], str((self.cache / "selectedhash.mp3").resolve()))

    def test_encrypted_inspection_uses_current_sidecars_not_stale_content(self):
        self.cache_fixture()
        opaque = "T3BhcXVlIGVuY3J5cHRlZCBkcmFmdCBwYXlsb2Fk"
        original = self.draft / "draft_info.json"
        original.write_text(opaque, encoding="utf8")
        self.write(self.draft, "draft_content.json", {"duration": 30_000_000, "materials": {"audios": [
            {"id": "stale", "resourceId": "12345", "path": "newerwrong.mp3"}
        ]}})
        self.write(self.root, "root_meta_info.json", {"all_draft_store": [
            {"draft_fold_path": str(self.root / "Other"), "tm_duration": 11},
            {"draft_fold_path": str(self.draft), "tm_duration": 117_200_000, "tm_draft_modified": 1796807475645685},
        ]})
        result = self.cli("inspect", "--draft", "One")
        self.assertEqual(result["mode"], "encrypted_draft")
        self.assertTrue(result["metadata_only"])
        self.assertFalse(result["full_validation"])
        self.assertEqual(result["duration_sec"], 117.2)
        self.assertEqual(result["draft_modified_at_us"], 1796807475645685)
        self.assertIn("uuid-4", result["bgm_material_ids"])
        self.assertNotIn("stale", result["bgm_material_ids"])
        self.assertEqual(result["attachment_id_mappings"], [{"short_id": "short-4", "uuid": "uuid-4"}])
        val = self.cli("validate", "One", code=1)
        self.assertFalse(val["ok"])
        self.assertIn("Full validation unavailable", val["errors"][0])
        self.assertEqual(original.read_text(encoding="utf8"), opaque)
        self.assertFalse(self.cli("resolve-music", "One", "--material-id", "stale", code=1)["matches"])

    def test_pack_rejects_opaque_or_corrupt_current_info_before_staging(self):
        original = self.draft / "draft_info.json"
        self.write(self.draft, "draft_content.json", {"duration": 30_000_000, "materials": {}})
        content_before = (self.draft / "draft_content.json").read_bytes()
        fresh_parent = self.user_data / "should-not-be-created"
        bundle = fresh_parent / "Bundle"
        existing = self.user_data / "Existing"
        existing.mkdir()
        keep = existing / "unchanged.txt"
        keep.write_text("previous bundle", encoding="utf8")
        for invalid in ("T3BhcXVlIGVuY3J5cHRlZCBkcmFmdCBwYXlsb2Fk", "{not-json", "[]", ""):
            with self.subTest(invalid=invalid):
                original.write_text(invalid, encoding="utf8")
                result = self.cli("pack-draft", "One", "-o", str(bundle), code=2)
                self.assertFalse(result["ok"])
                self.assertIn("may be stale", result["error"])
                self.assertIn("separate plaintext backup", result["error"])
                self.assertFalse(fresh_parent.exists())
                self.cli("pack-draft", "One", "-o", str(existing), "--force", code=2)
                self.assertEqual(keep.read_text(encoding="utf8"), "previous bundle")
                self.assertEqual(original.read_text(encoding="utf8"), invalid)
                self.assertEqual((self.draft / "draft_content.json").read_bytes(), content_before)

    def test_pack_accepts_an_explicitly_selected_plaintext_backup(self):
        (self.draft / "draft_info.json").write_text("T3BhcXVlIGVuY3J5cHRlZCBkcmFmdCBwYXlsb2Fk", encoding="utf8")
        backup = self.user_data / "Backup"
        backup.mkdir()
        expected = {"duration": 25_000_000, "materials": {}, "tracks": []}
        self.write(backup, "draft_content.json", expected)
        output = self.user_data / "Bundle"
        result = self.cli("pack-draft", str(backup), "-o", str(output))
        self.assertTrue(result["ok"])
        self.assertEqual(result["source_draft"], str(backup.resolve()))
        for name in ("draft_content.json", "draft_info.json"):
            self.assertEqual(json.loads((output / name).read_text(encoding="utf8")), expected)
        self.assertFalse((backup / "draft_info.json").exists())

    def test_malformed_json_is_not_certified_as_encrypted_metadata(self):
        (self.draft / "draft_info.json").write_text("{broken-json", encoding="utf8")
        inspect = self.cli("inspect", "--draft", "One", code=1)
        self.assertNotIn("mode", inspect)
        self.assertIn("No readable plaintext", inspect["errors"][0])


if __name__ == "__main__":
    unittest.main()
