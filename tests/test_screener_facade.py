"""Characterization of the historical screener entry point after modularization."""
import inspect
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import decision_screener
from screener import api_proxy, calibrate, cli, rubric, server, webui_template


class TestScreenerFacade(unittest.TestCase):
    def test_historical_exports_are_original_functions_not_wrappers(self):
        self.assertIs(decision_screener.slowmo_hint, rubric.slowmo_hint)
        self.assertIs(decision_screener.calibrate_preset_from_draft, calibrate.calibrate_preset_from_draft)
        self.assertIs(decision_screener.create_webui_server, server.create_webui_server)
        self.assertIs(decision_screener.DEFAULT_REVIEW_HTML_TEMPLATE, webui_template.DEFAULT_REVIEW_HTML_TEMPLATE)
        self.assertIn("slowmo_hint", decision_screener.__all__)

    def test_legacy_mock_patch_reaches_current_shared_call_sites_and_restores(self):
        original = api_proxy.evaluate_task
        with patch.object(decision_screener, "evaluate_task", return_value={}) as mock:
            self.assertIs(api_proxy.evaluate_task, mock)
            self.assertIs(cli.evaluate_task, mock)
            self.assertIs(calibrate.evaluate_task, mock)
            self.assertIs(server.evaluate_task, mock)
        self.assertIs(decision_screener.evaluate_task, original)
        self.assertIs(server.evaluate_task, original)

    def test_stable_inventory_and_legacy_wildcard_exports_are_separate(self):
        stable = (
            "load_rubric", "compute_preset_score", "slowmo_hint", "probe_video_meta",
            "build_catalog_updates", "apply_decisions_to_catalog", "expand_catalog_tasks",
            "screen_catalog_clips", "calibrate_preset_from_draft", "export_artifacts",
            "create_webui_server", "build_parser", "main",
        )
        historical_star = """
            IS_WIN IS_MAC DECISIONS_ENDPOINT FILES_UPLOAD_ENDPOINT FILES_BASE_ENDPOINT VIDEO_EXTS
            TIER_TO_QUALITY DEFAULT_RUBRIC_JSON DEFAULT_REVIEW_HTML_TEMPLATE find_binary
            slowmo_hint probe_video_meta build_catalog_updates fmt_tc resolve_api_key load_rubric
            build_api_questions stretch_score_1_5 normalize_rest_answers DETAIL_TAG_PATTERN
            compute_preset_score map_to_catalog_shot_type extract_decision_tags build_proxy_and_thumb
            evaluate_task expand_catalog_tasks export_artifacts apply_decisions_to_catalog screen_catalog_clips
            calibrate_preset_from_draft cmd_screen cmd_recompute cmd_calibrate cmd_dump_rubric
            create_webui_server cmd_serve build_parser main argparse base64 concurrent csv hashlib
            BaseHTTPRequestHandler ThreadingHTTPServer json math mimetypes os Path re shutil webbrowser
            subprocess sys threading time Any urllib media_env draft_io
        """.split()
        historical_private = """
            _FFMPEG_SEM _HWACCELS_CACHE _HWACCELS_LOCK _load_machine_profile_tier _detect_win_hwaccels
            _ffmpeg_subprocess_kwargs _fps_value _intentional_detail _detail_needs_review
            _http_json_request _upload_via_files_api _delete_uploaded_file _source_version _resume_tasks
            _path_token _extract_selected_paths_from_draft _resolve_calibration_sources _collect_dir_videos
            _expand_dir_tasks _list_runs _find_proxy_for_item
        """.split()
        self.assertEqual(decision_screener.STABLE_API_NAMES, stable)
        self.assertEqual(decision_screener.__all__, historical_star)
        self.assertEqual(set(decision_screener.LEGACY_ONLY_NAMES), set(historical_star + historical_private) - set(stable))
        star = {}
        exec("from decision_screener import *", star)
        self.assertEqual(set(star) - {"__builtins__"}, set(historical_star))
        for name in historical_star:
            self.assertIs(star[name], getattr(decision_screener, name))
        for name in historical_private:
            self.assertTrue(hasattr(decision_screener, name), name)

    def test_stable_callable_parameters_and_parser_routes(self):
        expected_parameters = {
            "load_rubric": ("rubric_path", "addon_path"),
            "compute_preset_score": ("item", "rubric", "preset_name"),
            "slowmo_hint": ("src_fps", "timeline_fps"),
            "probe_video_meta": ("path", "ffprobe_bin"),
            "screen_catalog_clips": (
                "catalog", "rubric", "preset_name", "out_dir", "api_key", "ffmpeg_bin", "ffprobe_bin",
                "workers", "limit", "segment_over", "segment_sec", "resolution", "fps", "resume",
                "auto_exclude_d", "overwrite_manual",
            ),
            "calibrate_preset_from_draft": (
                "raw_decisions_path", "draft_or_plan_path", "preset_key", "preset_name_zh", "proxy_suffix",
            ),
            "create_webui_server": ("runs_root", "host", "port", "rubric_path"),
            "main": (),
        }
        for name, parameters in expected_parameters.items():
            with self.subTest(name=name):
                self.assertEqual(tuple(inspect.signature(getattr(decision_screener, name)).parameters), parameters)
        parser = decision_screener.build_parser()
        for argv, handler in (
            (["screen", "--dir", "synthetic", "--profile", "lite", "--no-resume"], cli.cmd_screen),
            (["recompute", "--raw", "synthetic.json", "--probe-source-fps"], cli.cmd_recompute),
            (["calibrate", "--raw", "synthetic.json", "--draft", "plan.json", "--proxy-suffix", "_v10"], cli.cmd_calibrate),
            (["dump-rubric", "-o", "generated.json"], cli.cmd_dump_rubric),
            (["serve", "--host", "127.0.0.1", "--port", "0"], server.cmd_serve),
        ):
            with self.subTest(command=argv[0]):
                args = parser.parse_args(argv)
                self.assertEqual(args.cmd, argv[0])
                self.assertIs(args.func, handler)

    def test_legacy_private_resume_and_library_import_still_patch(self):
        original = api_proxy._resume_tasks
        with patch.object(decision_screener, "_resume_tasks", return_value=([], [])) as mock:
            self.assertIs(api_proxy._resume_tasks, mock)
            self.assertIs(cli._resume_tasks, mock)
            self.assertIs(server._resume_tasks, mock)
        self.assertIs(decision_screener._resume_tasks, original)
        self.assertIs(server._resume_tasks, original)

        original_path = api_proxy.Path
        dummy = object()
        with patch.object(decision_screener, "Path", new=dummy):
            self.assertIs(decision_screener.Path, dummy)
            self.assertIs(api_proxy.Path, dummy)
            self.assertIs(calibrate.Path, dummy)
        self.assertIs(decision_screener.Path, original_path)
        self.assertIs(calibrate.Path, original_path)

    def test_package_import_and_cli_entry_points(self):
        root = Path(__file__).resolve().parents[1]
        proc = subprocess.run(
            [sys.executable, "-B", "-c",
             "from scripts import decision_screener as ds; from scripts.screener import rubric; "
             "assert ds.load_rubric is rubric.load_rubric; "
             "assert ds.STABLE_API_NAMES and 'evaluate_task' in ds.LEGACY_ONLY_NAMES"],
            cwd=root, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for launch in (["scripts/decision_screener.py"], ["-m", "scripts.decision_screener"]):
            proc = subprocess.run(
                [sys.executable, "-B", *launch, "--help"],
                cwd=root, capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            for command in ("screen", "recompute", "calibrate", "dump-rubric", "serve"):
                self.assertIn(command, proc.stdout)
