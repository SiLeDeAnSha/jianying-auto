"""Direct regression tests for the shared low-level JianYing contracts."""
import errno
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from jy_core import draft_io, fs_atomic, media_env


class DraftIOTests(unittest.TestCase):
    def test_missing_empty_ciphertext_and_bom_conventions(self):
        with tempfile.TemporaryDirectory() as d:
            doc = Path(d) / "draft_info.json"
            self.assertEqual(draft_io.read_plaintext_json(doc), (False, None, "missing"))
            doc.write_bytes(b" \n")
            self.assertEqual(draft_io.read_plaintext_json(doc), (False, None, "empty"))
            doc.write_bytes(b"c2FtcGxlIG9wYXF1ZSBkcmFmdCBlbnZlbG9wZQo=")
            self.assertTrue(draft_io.is_opaque_draft_file(doc))
            doc.write_text('{"tracks":[]}', encoding="utf-8-sig")
            self.assertEqual(draft_io.read_json(doc), {"tracks": []})
            self.assertEqual(draft_io.read_plaintext_json(doc), (False, None, "encrypted-or-binary"))

    def test_known_shared_reference_and_nested_opaque_timeline(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            sample = root / "other" / "shared.mov"
            sample.parent.mkdir(); sample.touch()
            draft = root / "draft"
            nested = draft / "Timelines" / "one"
            nested.mkdir(parents=True)
            (draft / "draft_content.json").write_text(json.dumps({"media": [str(sample)]}))
            (nested / "draft_info.json").write_bytes(b"opaque")
            refs, complete = draft_io.collect_draft_referenced_paths(draft, scope_root=root)
            self.assertFalse(complete)
            self.assertEqual(refs, {sample.resolve()})


class AtomicTests(unittest.TestCase):
    def test_text_and_json_are_published_without_temporary_residue(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            target = root / "data.json"
            fs_atomic.write_text_atomic(target, "old")
            fs_atomic.write_json_atomic(target, {"好": 1}, ensure_ascii=False)
            self.assertEqual(target.read_text(), '{"好": 1}')
            self.assertEqual(list(root.iterdir()), [target])

    def test_no_clobber_guarantee_and_unsupported_link_fallback(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            source, final = root / "render", root / "final"
            source.write_text("new"); final.write_text("old")
            with self.assertRaises(FileExistsError):
                fs_atomic.publish_new_file(source, final)
            self.assertEqual(source.read_text(), "new")
            self.assertEqual(final.read_text(), "old")
            final.unlink()
            with patch.object(fs_atomic.os, "link", side_effect=OSError(errno.ENOTSUP, "no links")):
                fs_atomic.publish_new_file(source, final)
            self.assertEqual(final.read_text(), "new")


class MediaEnvTests(unittest.TestCase):
    def test_source_identity_changes_when_same_path_is_replaced(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            source = root / "source.mp4"
            source.write_bytes(b"a")
            before = media_env.source_version(source)
            replacement = root / "replacement.mp4"
            replacement.write_bytes(b"a")
            replacement.replace(source)
            self.assertNotEqual(before, media_env.source_version(source))

    def test_probe_command_preserves_reports_and_explicit_format_flag(self):
        path = Path("sample with spaces.mp4")
        command = media_env.ffprobe_command("ffprobe", path, json_before_reports=True)
        self.assertEqual(command, ["ffprobe", "-v", "error", "-print_format", "json",
                                   "-show_format", "-show_streams", str(path)])

    def test_ffmpeg_hwaccels_preserves_case_policy(self):
        reply = subprocess.CompletedProcess([], 0, stdout="Header\nHardware acceleration methods:\nVideoToolbox\ncuda\n")
        with patch.object(media_env.subprocess, "run", return_value=reply):
            self.assertEqual(media_env.probe_ffmpeg_hwaccels("ffmpeg"), ["VideoToolbox", "cuda"])
            self.assertEqual(media_env.probe_ffmpeg_hwaccels("ffmpeg", lowercase=True), ["videotoolbox", "cuda"])
