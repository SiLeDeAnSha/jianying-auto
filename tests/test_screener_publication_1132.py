"""Regression tests for all-or-rollback report publication and precise previews."""
import csv
import json
from pathlib import Path
import threading
from unittest import TestCase
from unittest.mock import patch
from tempfile import TemporaryDirectory

from test_decision_screener import ds, _make_item
from jy_core import fs_atomic
from screener import artifacts, runner, server


class TestScreeningPublication(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.rubric = ds.load_rubric(None, None)
        self.item = _make_item("one", "clip.mp4", str(self.root / "clip.mp4"))

    def _write_report(self, items, source="fixture", template=None):
        return artifacts.export_artifacts(items, self.rubric, "promo_hype", self.root, source, template)

    def test_template_read_failure_changes_no_existing_report(self):
        paths = self._write_report([self.item])
        originals = [p.read_bytes() for p in paths]
        bad_template = self.root / "not-a-file"
        bad_template.mkdir()
        with self.assertRaises(OSError):
            self._write_report([], "new fixture", bad_template)
        self.assertEqual([p.read_bytes() for p in paths], originals)

    def test_replace_failure_restores_the_whole_report_set(self):
        paths = self._write_report([self.item])
        originals = [p.read_bytes() for p in paths]
        publish = fs_atomic.publish_staged_file
        writes = []
        def fail_on_second(staged, target):
            writes.append(target)
            if len(writes) == 2:
                raise OSError("synthetic second replace failure")
            return publish(staged, target)
        with patch.object(fs_atomic, "publish_staged_file", side_effect=fail_on_second):
            with self.assertRaisesRegex(OSError, "second replace"):
                self._write_report([], "new fixture")
        self.assertEqual(writes[:2], [paths[1], paths[2]])
        self.assertEqual([p.read_bytes() for p in paths], originals)
        self.assertCountEqual(self.root.iterdir(), paths)

    def test_empty_export_replaces_stale_csv_with_header(self):
        raw, csv_path, _ = self._write_report([self.item])
        old_header = csv_path.read_bytes().splitlines()[0]
        self._write_report([])
        self.assertEqual(json.loads(raw.read_text())["items"], [])
        self.assertEqual(csv_path.read_bytes().splitlines(), [old_header])
        with csv_path.open(encoding="utf-8-sig", newline="") as file:
            self.assertEqual(list(csv.DictReader(file)), [])

    def test_checkpoint_publication_failure_is_not_a_scoring_failure(self):
        succeeded, failures = [], []
        def publish(*args):
            raise OSError("synthetic disk full")
        with self.assertRaisesRegex(RuntimeError, "checkpoint.*synthetic disk full"):
            runner.run_screening(
                tasks=[{"clip_id": "one"}], api_key="unused", rubric={}, questions={},
                preset="promo_hype", out_dir=self.root, source_label="fixture",
                settings=runner.ScanSettings(1, "unused", "unused", "low", 2, 480, False, 0,
                                             threading.Semaphore(1)),
                resume=lambda tasks, *_a, **_k: (tasks, []), evaluate=lambda *_: self.item,
                publish=publish, on_start=lambda *_: None, on_success=lambda *a: succeeded.append(a),
                on_failure=lambda *a: failures.append(a), should_checkpoint=lambda *_: True,
            )
        self.assertEqual(len(succeeded), 1)
        self.assertEqual(failures, [])

    def test_only_exact_proxy_is_used(self):
        cache = self.root / ".proxy_cache"
        cache.mkdir()
        wrong = cache / "clip_old.mp4"
        wrong.touch()
        proxy = cache / "clip_exact.mp4"
        item = {**self.item, "proxy_path": str(proxy)}
        self.assertIsNone(server._find_proxy_for_item(item, self.root))
        self.assertIsNone(server._find_proxy_for_item(self.item, self.root))
        proxy.mkdir()
        self.assertIsNone(server._find_proxy_for_item(item, self.root))
        proxy.rmdir()
        proxy.touch()
        self.assertEqual(server._find_proxy_for_item(item, self.root), proxy)

    def test_missing_proxy_route_does_not_stream_another_clip(self):
        from urllib.error import HTTPError
        from urllib.request import urlopen

        run = self.root / "run"
        cache = run / ".proxy_cache"
        cache.mkdir(parents=True)
        source = self.root / "original.mp4"
        source.write_bytes(b"original")
        (cache / "clip_older.mp4").write_bytes(b"unrelated")
        proxy_name = "clip_" + "a"*24 + ".mp4"
        (run / "raw_decisions.json").write_text(json.dumps({"items": [{
            **self.item, "abs_path": str(source),
            "proxy_path": str(self.root / "previous" / ".proxy_cache" / proxy_name),
        }]}), encoding="utf-8")
        with server.create_webui_server(self.root, port=0) as httpd:
            worker = threading.Thread(target=httpd.serve_forever, daemon=True)
            worker.start()
            url = f"http://127.0.0.1:{httpd.server_address[1]}/api/video?run=run&clip_id=one&mode="
            try:
                with self.assertRaises(HTTPError) as missing:
                    urlopen(url + "proxy", timeout=3)
                self.assertEqual(missing.exception.code, 404)
                missing.exception.close()
                with urlopen(url + "orig", timeout=3) as resp:
                    self.assertEqual(resp.read(), b"original")
                (cache / proxy_name).write_bytes(b"exact")
                with urlopen(url + "proxy", timeout=3) as resp:
                    self.assertEqual(resp.read(), b"exact")
            finally:
                httpd.shutdown()
                worker.join(timeout=3)
