#!/usr/bin/env python3
"""Standalone unit tests for scripts/decision_screener.py (zero external deps)."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SKILL_DIR = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = SKILL_DIR / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import decision_screener as ds  # noqa: E402


def _make_item(
    clip_id: str,
    file_name: str,
    abs_path: str,
    *,
    aesthetics: float = 3.5,
    energy: float = 3.4,
    hook: float = 3.3,
    usability: float = 3.6,
    speech: float = 0.2,
    speech_ng: float = 0.05,
    atmo: float = 0.7,
    establishing: float = 0.6,
    blur: float = 0.1,
    shaky: float = 0.1,
    exposure: float = 0.1,
    dead: float = 0.05,
    obstruction: float = 0.1,
    privacy: float = 0.05,
    scale: str = "wide",
    motion: str = "smooth_move",
    role: str = "group_people",
    lighting: str = "stage_event",
    duration_sec: float = 12.0,
) -> dict:
    def _sc(v: float) -> dict:
        norm = (v - 1.0) / 4.0
        return {"type": "score", "score": round(norm * 4.0, 4), "score_1_5": v, "norm": round(norm, 4), "confidence": 0.6}

    def _nl(v: float) -> dict:
        return {"type": "noul", "noul": v, "confidence": max(v, 1.0 - v)}

    def _ch(v: str) -> dict:
        return {"type": "choice", "choice": v, "confidence": 0.88, "probabilities": {v: 0.88}}

    return {
        "clip_id": clip_id,
        "catalog_id": clip_id,
        "file": file_name,
        "abs_path": abs_path,
        "segment_label": "",
        "start_sec": None,
        "end_sec": None,
        "duration_sec": duration_sec,
        "orig_duration_sec": duration_sec,
        "size_mb": 50.0,
        "proxy_mb": 0.8,
        "thumb_rel": "thumbs/demo.jpg",
        "proxy_sec": 0.5,
        "api_sec": 1.2,
        "transport": "inline",
        "input_tokens": 2500,
        "output_tokens": 0,
        "est_cost_usd": 0.00025,
        "answers": {
            "visual_aesthetics": _sc(aesthetics),
            "action_energy": _sc(energy),
            "hook_potential": _sc(hook),
            "overall_usability": _sc(usability),
            "has_usable_speech": _nl(speech),
            "speech_has_ng": _nl(speech_ng),
            "has_atmosphere_audio": _nl(atmo),
            "has_establishing_info": _nl(establishing),
            "is_out_of_focus": _nl(blur),
            "is_shaky": _nl(shaky),
            "bad_exposure": _nl(exposure),
            "is_accidental_dead": _nl(dead),
            "has_obstruction_flaw": _nl(obstruction),
            "has_privacy_leak": _nl(privacy),
            "shot_scale": _ch(scale),
            "camera_motion": _ch(motion),
            "subject_role": _ch(role),
            "lighting_env": _ch(lighting),
        },
    }


class TestDecisionScreenerStandalone(unittest.TestCase):
    def setUp(self) -> None:
        self.rubric = ds.load_rubric()

    def test_builtin_rubric_and_scoring(self) -> None:
        self.assertEqual(len(self.rubric["questions"]), 18)
        hero = _make_item("clip_001", "hero.mp4", "/tmp/hero.mp4", aesthetics=3.8, energy=3.9, hook=3.8, usability=3.8)
        sc_hero = ds.compute_preset_score(hero, self.rubric, "promo_hype")
        self.assertEqual(sc_hero["tier"], "S")
        self.assertGreaterEqual(sc_hero["score_100"], 74.0)

        short_clip = _make_item("clip_002", "short.mp4", "/tmp/short.mp4", duration_sec=1.0)
        normal_clip = _make_item("clip_003", "norm.mp4", "/tmp/norm.mp4", duration_sec=8.0)
        self.assertLess(
            ds.compute_preset_score(short_clip, self.rubric, "promo_hype")["score_100"],
            ds.compute_preset_score(normal_clip, self.rubric, "promo_hype")["score_100"] - 10.0,
        )

        dead = _make_item("clip_004", "dead.mp4", "/tmp/dead.mp4", dead=0.9)
        sc_dead = ds.compute_preset_score(dead, self.rubric, "promo_hype")
        self.assertEqual(sc_dead["tier"], "D")
        self.assertLessEqual(sc_dead["score_100"], 24.0)

    def test_cli_recompute_calibrate_and_dump_rubric(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            raw_path = root / "raw_decisions.json"
            updates_path = root / "updates.json"
            plan_path = root / "plan.json"
            cal_path = root / "calibrated.json"
            rub_dump = root / "dumped_rubric.json"

            items = [
                _make_item("clip_001", "a.mp4", str(root / "a.mp4"), aesthetics=3.8, energy=3.8, hook=3.7, usability=3.8, speech=0.9, role="talking_head", scale="medium"),
                _make_item("clip_002", "b.mp4", str(root / "b.mp4"), aesthetics=3.5, energy=3.6, hook=3.5, usability=3.5, speech=0.85, role="talking_head", scale="closeup"),
                _make_item("clip_003", "c.mp4", str(root / "c.mp4"), aesthetics=1.8, energy=1.6, hook=1.5, usability=1.6, speech=0.05, dead=0.9, role="unusable_misc", scale="wide"),
            ]
            raw_path.write_text(json.dumps({"rubric": self.rubric, "items": items}, ensure_ascii=False), encoding="utf-8")
            plan_path.write_text(
                json.dumps({"tracks": [{"type": "video", "segments": [{"src": str(root / "a.mp4")}, {"src": str(root / "b.mp4")}]}]}),
                encoding="utf-8",
            )

            script = str(SCRIPTS_DIR / "decision_screener.py")
            p0 = subprocess.run([sys.executable, script, "dump-rubric", "-o", str(rub_dump)], capture_output=True, text=True, check=True)
            self.assertTrue(json.loads(p0.stdout)["ok"])
            self.assertEqual(len(json.loads(rub_dump.read_text(encoding="utf-8"))["questions"]), 18)

            p1 = subprocess.run(
                [sys.executable, script, "recompute", "--raw", str(raw_path), "--preset", "talking_head", "--emit-catalog-updates", str(updates_path)],
                capture_output=True,
                text=True,
                check=True,
            )
            res1 = json.loads(p1.stdout)
            self.assertTrue(res1["ok"])
            self.assertTrue(Path(res1["review_html"]).exists())
            ups = json.loads(updates_path.read_text(encoding="utf-8"))
            by_file = {u["file"]: u for u in ups}
            self.assertEqual(by_file["a.mp4"]["shot_type"], "采访")
            self.assertTrue(by_file["c.mp4"]["exclude"])

            p2 = subprocess.run(
                [sys.executable, script, "calibrate", "--raw", str(raw_path), "--draft", str(plan_path), "-o", str(cal_path)],
                capture_output=True,
                text=True,
                check=True,
            )
            res2 = json.loads(p2.stdout)
            self.assertTrue(res2["ok"])
            self.assertEqual(res2["positive_count"], 2)
            self.assertEqual(res2["negative_count"], 1)
            self.assertTrue(cal_path.exists())

    def test_webui_server_and_video_range_streaming(self) -> None:
        import threading
        import urllib.request

        with tempfile.TemporaryDirectory() as td:
            runs_root = Path(td)
            run_dir = runs_root / "demo_run"
            run_dir.mkdir()
            fake_vid = run_dir / "sample.mp4"
            fake_vid.write_bytes(b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ")
            item = _make_item("clip_001", "sample.mp4", str(fake_vid))
            (run_dir / "raw_decisions.json").write_text(
                json.dumps({"source_dir": str(run_dir), "default_preset": "promo_hype", "rubric": self.rubric, "items": [item]}, ensure_ascii=False),
                encoding="utf-8",
            )

            srv = ds.create_webui_server(runs_root, host="127.0.0.1", port=0)
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                base = f"http://127.0.0.1:{port}"
                with urllib.request.urlopen(f"{base}/api/runs", timeout=5) as r:
                    runs = json.loads(r.read().decode("utf-8"))
                    self.assertEqual(len(runs), 1)
                    self.assertEqual(runs[0]["name"], "demo_run")

                req = urllib.request.Request(
                    f"{base}/api/video?run=demo_run&clip_id=clip_001&mode=orig",
                    headers={"Range": "bytes=10-19"},
                )
                with urllib.request.urlopen(req, timeout=5) as r:
                    self.assertEqual(r.status, 206)
                    self.assertEqual(r.read(), b"ABCDEFGHIJ")
                    self.assertEqual(r.headers.get("Accept-Ranges"), "bytes")
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
