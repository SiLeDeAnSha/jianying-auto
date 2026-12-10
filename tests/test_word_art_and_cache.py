#!/usr/bin/env python3
"""Unit tests for native word-art (artistEffect) injection, background-box warning,
and cross-platform JianYing cache discovery (list-word-arts / list-music).
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
DRAFT_TOOLS = SCRIPTS_DIR / "draft_tools.py"
BUILD_PLAN = SCRIPTS_DIR / "build_from_plan.py"


class TestWordArtAndCacheDiscovery(unittest.TestCase):
    def _make_fake_user_data(self, root: Path) -> tuple[Path, Path]:
        user_data = root / "User Data"
        draft_root = user_data / "Projects/com.lveditor.draft"
        draft_root.mkdir(parents=True)

        # Fake cached artistEffect with effectStyle.json + texture file + cover_icon.png
        wa_dir = user_data / "Cache/artistEffect/7405917902894927114/deadbeefhash"
        wa_dir.mkdir(parents=True)
        (wa_dir / "tex_sample.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        (wa_dir / "cover_icon.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        effect_style = {
            "fill": {
                "alpha": 1.0,
                "content": {
                    "render_type": "solid",
                    "solid": {"alpha": 1.0, "color": [1.0, 0.9, 0.2]},
                    "texture": {"path": "tex_sample.png"},
                },
            },
            "strokes": [{"alpha": 1.0, "width": 0.1}],
            "shadows": [{"alpha": 1.0, "distance": 4.0}],
            "inner_shadows": [],
        }
        (wa_dir / "effectStyle.json").write_text(
            json.dumps(effect_style, ensure_ascii=False), encoding="utf-8"
        )

        # Fake cached music library entry
        music_dir = user_data / "Cache/music"
        music_dir.mkdir(parents=True)
        (music_dir / "track_demo.mp3").write_bytes(b"ID3" + b"\x00" * 128)
        (music_dir / "track_demo.beat").write_text("{}", encoding="utf-8")
        (music_dir / "downLoadcfg").write_text(
            json.dumps(
                {
                    "list": [
                        {
                            "cacheType": 4,
                            "path": "track_demo.mp3",
                            "resourceId": "7674949525614839858",
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        return user_data, draft_root

    def test_list_word_arts_and_list_music(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            user_data, draft_root = self._make_fake_user_data(Path(td))

            wa_proc = subprocess.run(
                [
                    sys.executable,
                    str(DRAFT_TOOLS),
                    "--root",
                    str(draft_root),
                    "list-word-arts",
                    "--user-data",
                    str(user_data),
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            wa_data = json.loads(wa_proc.stdout)
            self.assertTrue(wa_data["ok"])
            self.assertEqual(wa_data["count"], 1)
            item = wa_data["word_arts"][0]
            self.assertEqual(item["effect_id"], "7405917902894927114")
            self.assertEqual(item["fill_color"], "#FFE633")
            self.assertEqual(item["strokes"], 1)
            self.assertEqual(item["shadows"], 1)
            self.assertTrue(item["has_cover_icon"])

            mu_proc = subprocess.run(
                [
                    sys.executable,
                    str(DRAFT_TOOLS),
                    "--root",
                    str(draft_root),
                    "list-music",
                    "--user-data",
                    str(user_data),
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            mu_data = json.loads(mu_proc.stdout)
            self.assertTrue(mu_data["ok"])
            self.assertEqual(mu_data["count"], 1)
            tr = mu_data["tracks"][0]
            self.assertEqual(tr["filename"], "track_demo.mp3")
            self.assertEqual(tr["resource_id"], "7674949525614839858")
            self.assertTrue(tr["has_beat_file"])

    def test_build_from_plan_injects_native_word_art_and_warns_on_bg_box(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            user_data, draft_root = self._make_fake_user_data(root)
            plan_path = root / "plan.json"
            plan = {
                "draft_name": "test_word_art_draft",
                "width": 1080,
                "height": 1920,
                "fps": 30,
                "text_styles": {
                    "hero": {
                        "font": "HarmonyOS_Sans_SC_Bold",
                        "size": 8.0,  # Hold the unrelated word-art fixture inside the title-safe area.
                        "bold": True,
                        "word_art": {
                            "id": "7405917902894927114",
                            "name": "深蓝白色立体花字",
                        },
                    },
                    "box_warn": {
                        "font": "HarmonyOS_Sans_SC_Bold",
                        "size": 8.0,
                        "background": {"color": "#000000", "alpha": 0.8},
                    },
                },
                "tracks": [
                    {
                        "type": "text",
                        "name": "Titles",
                        "segments": [
                            {"text": "原生花字测试", "start": 0.0, "duration": 2.0, "style": "hero"},
                            {"text": "黑底警告测试", "start": 2.0, "duration": 2.0, "style": "box_warn"},
                        ],
                    }
                ],
            }
            plan_path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")

            proc = subprocess.run(
                [
                    sys.executable,
                    str(BUILD_PLAN),
                    "--plan",
                    str(plan_path),
                    "--root",
                    str(draft_root),
                    "--user-data",
                    str(user_data),
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
            res = json.loads(proc.stdout)
            self.assertTrue(res["ok"])
            self.assertEqual(res["word_arts_count"], 1)
            self.assertTrue(
                any("TextBackground" in w for w in res.get("warnings", [])),
                msg=f"Expected TextBackground warning, got {res.get('warnings')}",
            )

            dc_path = draft_root / "test_word_art_draft/draft_content.json"
            dc = json.loads(dc_path.read_text(encoding="utf-8"))
            text_effects = [e for e in dc["materials"].get("effects", []) if e.get("type") == "text_effect"]
            self.assertEqual(len(text_effects), 1)
            self.assertEqual(text_effects[0]["effect_id"], "7405917902894927114")
            self.assertEqual(text_effects[0]["name"], "深蓝白色立体花字")
            self.assertTrue(text_effects[0]["path"].endswith("deadbeefhash"))

            hero_tm = next(
                t for t in dc["materials"]["texts"]
                if "原生花字测试" in t.get("content", "")
            )
            self.assertEqual(hero_tm.get("background_alpha"), 0.0)
            content = json.loads(hero_tm["content"])
            s0 = content["styles"][0]
            self.assertEqual(s0["effectStyle"]["id"], "7405917902894927114")
            tex_resolved = s0["fill"]["content"]["texture"]["path"]
            self.assertTrue(Path(tex_resolved).is_absolute() and tex_resolved.endswith("tex_sample.png"))


if __name__ == "__main__":
    unittest.main()
