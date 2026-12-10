"""Deterministic coverage for optional mobile legibility checks."""
import json
import subprocess
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

from title_rules import prepare_title_layout


def _item(label, role=None, size=3, style=None, clip=None):
    return {"_label": label, "text": "短句", "role": role, "style": style,
            "settings": {"size": size}, "clip": clip}


def test_mobile_roles_thresholds_and_vertical_scaling():
    main = _item("main", "main_title", 7.5)
    subtitle = _item("secondary", "secondary_title", 3.8)
    captions = _item("caption", size=5.5, style={"base": "subtitle"}, clip={"scale_y": .8})
    eyebrow = _item("eyebrow", "eyebrow", 2)
    tracks = [("text", "Labels", [main, subtitle, captions, eyebrow])]
    result = prepare_title_layout(tracks, {}, 1080, 1920, lambda s, _: s["settings"], check_mobile=True)
    warnings = result["mobile_warnings"]
    assert len(warnings) == 2
    assert "eyebrow + main title + subtitle" in warnings[0]
    assert "interview_caption size 4.4" in warnings[1]
    legacy = prepare_title_layout(tracks, {}, 1080, 1920, lambda s, _: s["settings"])
    assert not legacy or "mobile_warnings" not in legacy


def test_builder_mobile_cli_and_plan_opt_in(tmp_path):
    plan = {"draft_name": "v1_demo", "tracks": [{"type": "text", "name": "Subtitles",
            "segments": [{"text": "口播字幕", "start": 0, "duration": 1, "size": 4}]}]}
    def run(*flags):
        result = subprocess.run([sys.executable, "-B", str(SCRIPTS / "build_from_plan.py"),
                                 "--plan", "-", "--root", str(tmp_path), "--dry-run", *flags],
                                input=json.dumps(plan), text=True, capture_output=True, check=True)
        return json.loads(result.stdout)["warnings"]
    assert run() == []
    assert any("mobile minimum 5" in w for w in run("--check-mobile-font"))
    plan["check_mobile_font"] = True
    assert any("mobile minimum 5" in w for w in run())
    plan.pop("check_mobile_font")
    plan["editorial_preset"] = "education_feature"
    assert any("mobile minimum 5" in w for w in run())
