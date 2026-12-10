import contextlib
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import catalog_tools
import media_tools


class TestPackCatalog1132(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def file(self, relpath, content):
        path = self.root / relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def test_pack_reserves_case_insensitive_names_and_retries_generated_collisions(self):
        src1 = self.file("sources/a/Clip.mp4", b"first")
        src2 = self.file("sources/b/clip.MP4", b"second")
        digest = hashlib.md5(str(src2).encode("utf-8")).hexdigest()[:6]
        src3 = self.file(f"sources/c/CLIP_{digest}.MP4", b"real hash-like name")
        src4 = self.file(f"sources/d/clip_{digest}_2.MP4", b"real increment-like name")
        sources = {src: src.read_bytes() for src in (src1, src2, src3, src4)}
        doc = {"materials": {"videos": [{"path": str(item)} for item in sources]}}
        source_draft = self.file("draft/draft_content.json", json.dumps(doc).encode("utf-8")).parent
        # A portable draft can already have a media tree. Do not overwrite a
        # staged file on either a case-sensitive or insensitive filesystem.
        staged = self.file("draft/media/CLIP.MP4", b"already present")
        out = self.root / "packed"
        run = subprocess.run(
            [sys.executable, "-B", str(SCRIPTS / "draft_tools.py"), "pack-draft", str(source_draft),
             "-o", str(out), "--target-os", "windows", "--target-root", r"D:\portable", "--json"],
            capture_output=True, text=True, encoding="utf-8", timeout=20,
            check=False,
        )
        self.assertEqual(run.returncode, 0, run.stderr + run.stdout)
        packed = json.loads(run.stdout)
        self.assertEqual(packed["media_count"], len(sources))
        found = {Path(entry["source"]): entry["bundle_rel"] for entry in packed["media"]}
        self.assertEqual(len({v.casefold() for v in found.values()}), len(sources))
        self.assertEqual(Path(found[src2]).name, f"clip_{digest}_3.MP4")
        self.assertEqual(Path(found[src3]).name, src3.name)
        self.assertEqual(Path(found[src4]).name, src4.name)
        self.assertEqual((out / "media/CLIP.MP4").read_bytes(), staged.read_bytes())
        for src, expected in sources.items():
            self.assertEqual((out / found[src]).read_bytes(), expected)
            self.assertEqual(src.read_bytes(), expected)
        self.assertEqual(json.loads((source_draft / "draft_content.json").read_text(encoding="utf-8")), doc)
        self.assertFalse((source_draft / "draft_info.json").exists())

    def test_catalog_merge_allocates_in_order_above_legacy_max_and_repairs_duplicate(self):
        new1 = self.file("a.mp4", b"new1")
        retained1 = self.file("b.mp4", b"old1")
        duplicate = self.file("c.mp4", b"duplicate")
        new2 = self.file("d.mp4", b"new2")
        high = self.file("e.mp4", b"old max")
        catalog = self.root / "catalog.json"
        old = {"clips": [
            {"id": "clip_005", "path": str(retained1), "description": "keep description"},
            {"id": "CLIP_005", "path": str(duplicate), "tags": ["keep tag"]},
            {"id": "clip_077", "path": str(high), "exclude": True},
            {"id": "clip_103", "path": str(self.root / "not-in-this-scan.mp4")},
        ]}
        catalog.write_text(json.dumps(old), encoding="utf-8")
        args = catalog_tools.build_parser().parse_args(["init", str(self.root), "-o", str(catalog), "--merge-existing"])
        buf = io.StringIO()
        with (
            contextlib.redirect_stdout(buf),
            patch.object(media_tools, "_find_binary", return_value="ffprobe"),
            patch.object(media_tools, "_collect_inputs", return_value=[new1, retained1, duplicate, new2, high]),
            patch.object(media_tools, "probe_file", return_value={"ok": True, "duration_sec": 1.0}),
        ):
            self.assertEqual(args.func(args), 0)
        self.assertTrue(json.loads(buf.getvalue())["ok"])
        result = {Path(row["path"]): row for row in json.loads(catalog.read_text(encoding="utf-8"))["clips"]}
        self.assertEqual([result[x]["id"] for x in (new1, retained1, duplicate, new2, high)],
                         ["clip_104", "clip_005", "clip_105", "clip_106", "clip_077"])
        self.assertEqual(result[retained1]["description"], "keep description")
        self.assertEqual(result[duplicate]["tags"], ["keep tag"])
        self.assertTrue(result[high]["exclude"])
