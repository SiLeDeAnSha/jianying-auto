"""Characterization of the historical screener entry point after modularization."""
from pathlib import Path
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
