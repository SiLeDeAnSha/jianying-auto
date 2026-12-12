"""P1 boundaries: encrypted timelines, race-free new drafts, and failed editor setup."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
from jy_core import fs_atomic
from jy_ui import batch


class Fixtures(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)


class RemapTests(Fixtures):
    def remap(self, *options):
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPTS / "draft_tools.py"), "--root", str(self.root),
             "remap-paths", "sample", "--target-os", "posix", "--map", "/old=/new",
             "--json", *options], capture_output=True, text=True,
        )

    def setUp(self):
        super().setUp()
        self.src = self.root / "sample"
        self.src.mkdir()
        self.plain = json.dumps({"materials": {"videos": [{"path": "/old/example.mov"}]}})
        (self.src / "draft_content.json").write_text(self.plain)

    def snapshot(self):
        return {p.relative_to(self.root): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}

    def test_force_cannot_replace_ciphertext_or_partial_timeline(self):
        dest = self.root / "existing"
        dest.mkdir()
        (dest / "keep").write_text("old target")
        for parent in [self.src, self.src / "Timelines" / "one"]:
            parent.mkdir(parents=True, exist_ok=True)
            info = parent / "draft_info.json"
            for mode in [("--in-place",), ("--output", str(dest))]:
                with self.subTest(parent=parent.name, mode=mode):
                    info.write_bytes(b"opaque")
                    before = self.snapshot()
                    result = self.remap(*mode, "--force")
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertIn("draft_info.json", result.stderr)
                    self.assertEqual(self.snapshot(), before)
            info.unlink()

    def test_plain_child_is_remapped_and_source_unchanged(self):
        child = self.src / "Timelines" / "one" / "draft_info.json"
        child.parent.mkdir(parents=True)
        child.write_text(self.plain)
        dest = self.root / "copy"
        result = self.remap("--output", str(dest))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(child.read_text(), self.plain)
        for name in ["draft_content.json", "draft_info.json", "Timelines/one/draft_info.json"]:
            self.assertEqual(json.loads((dest / name).read_text())["materials"]["videos"][0]["path"],
                             "/new/example.mov")


    def test_force_refuses_existing_encrypted_destination(self):
        dest = self.root / "copy"
        dest.mkdir()
        (dest / "draft_info.json").write_bytes(b"opaque")
        before = self.snapshot()
        result = self.remap("--output", str(dest), "--force")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(self.snapshot(), before)


class DraftPublicationTests(Fixtures):
    def publish(self, stage, target):
        fs_atomic.publish_staged_directory(stage, target, allow_overwrite=False, exists_message="exists")

    def test_competitor_claims_even_empty_destination_before_publication(self):
        stage = self.root / "staged"
        stage.mkdir()
        (stage / "new").write_text("new")
        dest = self.root / "draft"
        mkdir = Path.mkdir

        def arrive_after_initial_check(directory, *args, **kwargs):
            mkdir(directory, *args, **kwargs)
            if directory == self.root:
                mkdir(dest)

        with patch.object(Path, "mkdir", arrive_after_initial_check):
            with self.assertRaisesRegex(FileExistsError, "exists"):
                self.publish(stage, dest)
        self.assertEqual(list(dest.iterdir()), [])
        self.assertTrue((stage / "new").exists())

    def test_only_one_concurrent_publisher_wins(self):
        dest = self.root / "draft"
        barrier = threading.Barrier(4)

        def compete(n):
            stage = self.root / str(n)
            stage.mkdir()
            (stage / "owner").write_text(str(n))
            barrier.wait(timeout=5)
            try:
                self.publish(stage, dest)
                return n
            except FileExistsError:
                return None

        with ThreadPoolExecutor(max_workers=4) as pool:
            wins = [v for v in pool.map(compete, range(4)) if v is not None]
        self.assertEqual(len(wins), 1)
        self.assertEqual((dest / "owner").read_text(), str(wins[0]))
        self.assertFalse(list(self.root.glob(".tmp_bak_*")))


class BatchGuardTests(Fixtures):
    def simulate(self, first, identity):
        path = self.root / "ops.json"
        path.write_text(json.dumps({"ops": [first, {"op": "set-param", "value": 7}]}))
        calls = []

        def dispatch(step, **kwargs):
            calls.append(step["op"])
            if step["op"] in ("open", "restart") and identity is None:
                raise batch.UIError("failed setup")
            return {"ok": True}

        args = argparse.Namespace(ops=str(path), dry_run=False, resume=False,
                                  checkpoint=None, continue_on_error=True)
        with patch.object(batch, "_dispatch_batch_step", side_effect=dispatch), \
             patch.object(batch, "_detect_editor_draft_identity", side_effect=identity), \
             patch.object(batch, "_emit", side_effect=lambda payload, code=0: code):
            rc = batch.cmd_batch(args)
        return rc, calls, json.loads(path.with_suffix(".checkpoint.json").read_text())

    def test_failed_setup_cannot_continue(self):
        for first in [{"op": "open", "draft": "A"}, {"op": "restart"}]:
            with self.subTest(first=first):
                rc, calls, checkpoint = self.simulate(first, None)
                self.assertEqual(calls, [first["op"]])
                self.assertEqual(rc, 1)
                self.assertEqual(checkpoint["completed_indices"], [])

    def test_unverifiable_or_switched_draft_stops_writes(self):
        for state in [[batch.UIError("unreadable")], [{"draft_name": None}], [{"draft_name": "B"}],
                      [{"draft_name": "A"}, {"draft_name": "B"}]]:
            with self.subTest(state=state):
                rc, calls, checkpoint = self.simulate({"op": "open", "draft": "A"}, state)
                self.assertEqual(calls, ["open"])
                self.assertEqual(rc, 1)
                self.assertTrue(checkpoint["timeline_safety_stop"])

    def test_verified_open_allows_edit(self):
        rc, calls, _ = self.simulate({"op": "open", "draft": "A"}, [{"draft_name": "A"}] * 3)
        self.assertEqual((rc, calls), (0, ["open", "set-param"]))

    def test_named_inline_operation_must_verify_before_edit(self):
        rc, calls, checkpoint = self.simulate({"op": "set-param", "draft": "A", "value": 8},
                                              [{"draft_name": "B"}])
        self.assertEqual((rc, calls), (1, ["open"]))
        self.assertTrue(checkpoint["timeline_safety_stop"])

    def test_guessed_draft_title_cannot_authorize_edit(self):
        rc, calls, _ = self.simulate({"op": "open", "draft": "A"},
                                     [{"draft_name": "A", "draft_name_verified": False}])
        self.assertEqual((rc, calls), (1, ["open"]))
