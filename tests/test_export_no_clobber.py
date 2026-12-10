import errno
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from jy_ui import export


class TestExportNoClobber(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / "render.mp4"
        self.target = self.root / "published" / "render.mp4"

    def test_preflight_rejects_render_or_publish_collision_and_unknown_render(self):
        with self.assertRaisesRegex(export.UIError, "Could not verify"):
            export._planned_publish_path(None, str(self.target.parent))
        self.target.parent.mkdir()
        self.target.write_bytes(b"previous")
        with self.assertRaisesRegex(export.UIError, "destination"):
            export._planned_publish_path(self.source, str(self.target.parent))
        self.source.write_bytes(b"original render file")
        with self.assertRaisesRegex(export.UIError, "JianYing output"):
            export._planned_publish_path(self.source, None)
        self.assertEqual(self.target.read_bytes(), b"previous")
        self.assertEqual(self.source.read_bytes(), b"original render file")

    def test_destination_race_preserves_previous_output_and_new_render(self):
        self.source.write_bytes(b"new render")
        def racing_link(staged, target):
            target.write_bytes(b"another export")
            raise FileExistsError(str(target))
        with patch.object(export.os, "link", side_effect=racing_link):
            with self.assertRaisesRegex(export.UIError, "not overwritten"):
                export._publish_new_export(self.source, self.target)
        self.assertEqual(self.target.read_bytes(), b"another export")
        self.assertEqual(self.source.read_bytes(), b"new render")

    def test_publish_no_hardlink_fallback(self):
        self.source.write_bytes(b"new render")
        with patch.object(export.os, "link", side_effect=OSError(errno.ENOTSUP, "unsupported")):
            self.assertEqual(export._publish_new_export(self.source, self.target), self.target)
        self.assertFalse(self.source.exists())
        self.assertEqual(self.target.read_bytes(), b"new render")
