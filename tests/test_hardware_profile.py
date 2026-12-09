#!/usr/bin/env python3
"""Unit tests for first-run hardware wizard, 3-tier classification, and screener lite auto-load."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import check_env  # noqa: E402
import decision_screener  # noqa: E402


class TestHardwareProfileAndLowSpec(unittest.TestCase):
    def test_tier_recommendations(self) -> None:
        # Weak Windows laptop: 8GB RAM, 4 cores, integrated UHD GPU -> lite
        tier_weak, reasons_weak = check_env.recommend_profile(
            {
                "cpu_cores_logical": 4,
                "ram_gb": 8.0,
                "apple_silicon": False,
                "has_discrete_gpu": False,
            }
        )
        self.assertEqual(tier_weak, "lite")
        self.assertTrue(len(reasons_weak) >= 2)

        # Mid-range 16GB integrated GPU laptop -> lite (no discrete GPU / Apple Silicon)
        tier_igpu, _ = check_env.recommend_profile(
            {
                "cpu_cores_logical": 8,
                "ram_gb": 16.0,
                "apple_silicon": False,
                "has_discrete_gpu": False,
            }
        )
        self.assertEqual(tier_igpu, "lite")

        # 8GB Apple Silicon (A18 Pro / M1 8GB) with VideoToolbox -> standard
        tier_mac8, _ = check_env.recommend_profile(
            {
                "cpu_cores_logical": 6,
                "ram_gb": 8.0,
                "apple_silicon": True,
                "has_discrete_gpu": False,
                "ffmpeg_hwaccels": ["videotoolbox"],
            }
        )
        self.assertEqual(tier_mac8, "standard")

        # 16GB Apple Silicon laptop -> standard
        tier_std, _ = check_env.recommend_profile(
            {
                "cpu_cores_logical": 8,
                "ram_gb": 16.0,
                "apple_silicon": True,
                "has_discrete_gpu": False,
                "ffmpeg_hwaccels": ["videotoolbox"],
            }
        )
        self.assertEqual(tier_std, "standard")

        # High-spec 32GB RTX workstation -> performance
        tier_perf, _ = check_env.recommend_profile(
            {
                "cpu_cores_logical": 16,
                "ram_gb": 32.0,
                "apple_silicon": False,
                "has_discrete_gpu": True,
            }
        )
        self.assertEqual(tier_perf, "performance")

    def test_cli_probe_wizard_and_screener_auto_profile(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            prof_path = Path(td) / "profile.json"
            env = {**os.environ, "JIANYING_AUTO_PROFILE_PATH": str(prof_path)}
            env.pop("JIANYING_AUTO_PROFILE", None)

            # 1. Before init: profile_initialized must be False
            p1 = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "check_env.py"), "--probe-hardware", "--profile-path", str(prof_path), "--json"],
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )
            d1 = json.loads(p1.stdout)
            self.assertTrue(d1["ok"])
            self.assertFalse(d1["profile_initialized"])
            self.assertIn(d1["recommended_profile"], ("lite", "standard", "performance"))

            # 2. Run --init-wizard --set-profile lite
            p2 = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "check_env.py"),
                    "--init-wizard",
                    "--set-profile",
                    "lite",
                    "--profile-path",
                    str(prof_path),
                    "--json",
                ],
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )
            d2 = json.loads(p2.stdout)
            self.assertTrue(d2["profile_initialized"])
            self.assertEqual(d2["active_profile"], "lite")
            self.assertFalse(d2["settings"]["allow_ui_automation"])
            self.assertTrue(prof_path.is_file())

            # 3. Verify decision_screener auto-loads 'lite' from profile.json
            old_p = os.environ.get("JIANYING_AUTO_PROFILE_PATH")
            old_ov = os.environ.pop("JIANYING_AUTO_PROFILE", None)
            os.environ["JIANYING_AUTO_PROFILE_PATH"] = str(prof_path)
            try:
                self.assertEqual(decision_screener._load_machine_profile_tier("auto"), "lite")
                self.assertEqual(decision_screener._load_machine_profile_tier("performance"), "performance")
            finally:
                if old_p is not None:
                    os.environ["JIANYING_AUTO_PROFILE_PATH"] = old_p
                else:
                    os.environ.pop("JIANYING_AUTO_PROFILE_PATH", None)
                if old_ov is not None:
                    os.environ["JIANYING_AUTO_PROFILE"] = old_ov


if __name__ == "__main__":
    unittest.main()
