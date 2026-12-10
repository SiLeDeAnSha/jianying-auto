"""Characterize the shared score runner through both legacy adapters, offline."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from urllib.request import Request, urlopen
from unittest.mock import patch

from test_decision_screener import ds, _make_item
from screener import runner


class TestSharedScreenerRunner(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_all_failed_preserves_previous_score_files(self):
        raw = self.root / "raw_decisions.json"
        raw.write_text('{"old":true}')
        before = raw.read_bytes()
        errors = []
        def fail(*args):
            raise RuntimeError("synthetic scoring failure")
        def do_not_publish(*args):
            self.fail("all failures must not replace previous results")
        result = runner.run_screening(
            tasks=[{"clip_id": "a"}], api_key="fake", rubric={}, questions={}, preset="promo_hype",
            out_dir=self.root, source_label="sample",
            settings=runner.ScanSettings(1, "ffmpeg", "ffprobe", "low", 2, 480, False, 0, threading.Semaphore(1)),
            resume=lambda tasks, *args, **kw: (tasks, []), evaluate=fail, publish=do_not_publish,
            on_start=lambda *args: None, on_success=lambda *args: None,
            on_failure=lambda d, total, issue: errors.append((d, total, issue["clip_id"])),
            should_checkpoint=lambda *args: True,
        )
        self.assertIsNone(result.artifacts)
        self.assertEqual(result.items, [])
        self.assertEqual(errors, [(1, 1, "a")])
        self.assertEqual(raw.read_bytes(), before)

    def test_cli_and_webui_publish_the_same_results_and_remain_compatible(self):
        source = self.root / "footage"
        source.mkdir()
        tasks = []
        for n in ("good", "failed"):
            file = source / f"{n}.mp4"
            file.write_bytes(b"mocked video content")
            tasks.append({"clip_id": n, "abs_path": str(file), "rel_path": file.name,
                          "segment_label": "", "start_sec": None, "end_sec": None,
                          "seg_dur": None, "src_fps": 25, "timeline_fps": 30})

        def fake_eval(task, *_args):
            if task["clip_id"] == "failed":
                raise RuntimeError("synthetic failure")
            item = _make_item(task["clip_id"], task["rel_path"], task["abs_path"])
            return {**item, "score_input_signature": task["score_input_signature"]}

        cli_out = self.root / "cli"
        web_root = self.root / "web"
        cli_args = ds.build_parser().parse_args([
            "screen", "--dir", str(source), "--out-dir", str(cli_out), "--workers", "1",
            "--emit-catalog-updates", str(cli_out / "updates.json"),
        ])
        with patch.object(ds, "resolve_api_key", return_value="test-only"), \
             patch.object(ds, "find_binary", side_effect=lambda name: name), \
             patch.object(ds, "_load_machine_profile_tier", return_value="standard"), \
             patch.object(ds, "_expand_dir_tasks", return_value=tasks), \
             patch.object(ds, "evaluate_task", side_effect=fake_eval) as evaluate, \
             patch.object(ds, "_http_json_request", side_effect=AssertionError("No Gemini in tests")):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                self.assertEqual(ds.cmd_screen(cli_args), 2)
            self.assertIn("Succeeded: 1 | Failed: 1", out.getvalue())
            self.assertIn("ERROR failed: synthetic failure", err.getvalue())

            with ds.create_webui_server(web_root, port=0) as httpd:
                thread = threading.Thread(target=httpd.serve_forever, daemon=True)
                thread.start()
                base = f"http://127.0.0.1:{httpd.server_address[1]}"
                try:
                    req = Request(base + "/api/scan", method="POST", data=json.dumps({
                        "dir": str(source), "run_name": "test", "workers": 1,
                    }).encode(), headers={"Content-Type": "application/json"})
                    with urlopen(req, timeout=3) as resp:
                        result = json.load(resp)
                    self.assertEqual(set(result), {"ok", "job_id", "run_name"})
                    self.assertTrue(result["ok"])
                    deadline = time.monotonic() + 5
                    while True:
                        with urlopen(base + "/api/jobs", timeout=3) as resp:
                            payload = json.load(resp)
                        job = next(j for j in payload if j["id"] == result["job_id"])
                        if job["status"] != "running" or time.monotonic() >= deadline:
                            break
                        time.sleep(0.02)
                    self.assertEqual((job["status"], job["done"], job["failed"], job["total"]),
                                     ("completed", 1, 1, 2), job)
                finally:
                    httpd.shutdown()
                    thread.join(timeout=3)

            self.assertEqual(evaluate.call_count, 4)

        cli_raw = json.loads((cli_out / "raw_decisions.json").read_text())
        web_out = web_root / "test"
        web_raw = json.loads((web_out / "raw_decisions.json").read_text())
        cli_raw.pop("generated_at")
        web_raw.pop("generated_at")
        self.assertEqual(cli_raw, web_raw)
        self.assertEqual((cli_out / "ranking_promo_hype.csv").read_bytes(),
                         (web_out / "ranking_promo_hype.csv").read_bytes())
        self.assertEqual((cli_out / "updates.json").read_bytes(), (web_out / "updates.json").read_bytes())
