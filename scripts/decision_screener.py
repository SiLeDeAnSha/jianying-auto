#!/usr/bin/env python3
"""Standalone, zero-dependency Gemini Decision 1 video screener & weight calibrator.

Drop-in single-file module for jianying-auto (zero edits to existing scripts).
Requires only Python 3.10+ stdlib + ffmpeg/ffprobe. Works on macOS and Windows.

Subcommands:
  screen     Screen a footage folder or catalog.json -> raw_decisions.json, ranking CSV,
             interactive review.html, and optional updates.json for `catalog_tools.py annotate`.
  recompute  Zero-cost offline preset switching & re-ranking from raw_decisions.json.
  calibrate  Derive personalized rubric weights from a finished draft_content.json or plan.json.
  dump-rubric  Print or save the built-in v1.1 18-dim universal rubric JSON for customization.
"""
from __future__ import annotations

import argparse
import base64
import concurrent.futures
import csv
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import mimetypes
import os
from pathlib import Path
import re
import shutil
import webbrowser
import subprocess
import sys
import threading
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"
DECISIONS_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/decisions"
FILES_UPLOAD_ENDPOINT = "https://generativelanguage.googleapis.com/upload/v1beta/files"
FILES_BASE_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta"

VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".mkv", ".avi", ".mts", ".m2ts", ".webm"}
TIER_TO_QUALITY = {"S": 5, "A": 4, "B": 3, "C": 2, "D": 1}
_FFMPEG_SEM = threading.Semaphore(2)
_HWACCELS_CACHE: list[str] | None = None
_HWACCELS_LOCK = threading.Lock()


def _load_machine_profile_tier(explicit_profile: str = "auto") -> str:
    if explicit_profile and explicit_profile != "auto":
        return explicit_profile
    env_p = os.environ.get("JIANYING_AUTO_PROFILE", "").strip().lower()
    if env_p in ("lite", "standard", "performance"):
        return env_p
    prof_path = Path(
        os.environ.get("JIANYING_AUTO_PROFILE_PATH") or (Path.home() / ".jianying-auto/profile.json")
    ).expanduser()
    if prof_path.is_file():
        try:
            data = json.loads(prof_path.read_text(encoding="utf-8"))
            tier = str(data.get("profile") or "").strip().lower()
            if tier in ("lite", "standard", "performance"):
                return tier
        except Exception:
            pass
    return "standard"


def _detect_win_hwaccels(ffmpeg_bin: str) -> list[str]:
    global _HWACCELS_CACHE
    with _HWACCELS_LOCK:
        if _HWACCELS_CACHE is not None:
            return _HWACCELS_CACHE
        found: list[str] = []
        try:
            proc = subprocess.run(
                [ffmpeg_bin, "-hide_banner", "-hwaccels"],
                capture_output=True,
                text=True,
                timeout=4,
            )
            if proc.returncode == 0:
                started = False
                for line in proc.stdout.splitlines():
                    s = line.strip().lower()
                    if not s:
                        continue
                    if s.startswith("hardware acceleration"):
                        started = True
                        continue
                    if started:
                        found.append(s)
        except Exception:
            pass
        _HWACCELS_CACHE = found
        return found


def _ffmpeg_subprocess_kwargs(low_priority: bool) -> dict[str, Any]:
    if not low_priority:
        return {}
    if IS_WIN:
        return {"creationflags": 0x00004000}  # BELOW_NORMAL_PRIORITY_CLASS
    def _lower_nice() -> None:
        try:
            os.nice(10)
        except OSError:
            pass
    return {"preexec_fn": _lower_nice}

DEFAULT_RUBRIC_JSON = r"""{
  "schema_version": "1.1.0",
  "name": "Universal Footage Grading Rubric (jianying-auto)",
  "model": "gemini-decision-1",
  "price_per_million_input_usd": 0.10,
  "score_stretch": {
    "min_1_5": 1.6,
    "max_1_5": 4.0
  },
  "duration_rules": {
    "very_short_sec": 1.5,
    "very_short_penalty": 12.0,
    "short_sec": 2.5,
    "short_penalty": 4.0
  },
  "questions": {
    "is_out_of_focus": {
      "group": "technical_gate",
      "label_zh": "主体虚焦/失焦",
      "type": "noul",
      "instructions": "Is the main subject noticeably out of focus, soft, or hunting focus for a significant portion of this video clip?",
      "criteria": {
        "true_description": "Main subject is clearly blurry, soft, or heavily focus-hunting.",
        "false_description": "Main subject is acceptably sharp and focused (natural shallow depth-of-field background blur is fine)."
      }
    },
    "is_shaky": {
      "group": "technical_gate",
      "label_zh": "剧烈抖动/失稳",
      "type": "noul",
      "instructions": "Does the video suffer from distracting camera shake, abrupt jolts, or severe instability that degrades viewing quality?",
      "criteria": {
        "true_description": "Severe handheld jitter, jarring bumps, or unstable framing difficult to use without heavy stabilization.",
        "false_description": "Tripod-steady, smooth gimbal/pan movement, or mild natural handheld feel."
      }
    },
    "bad_exposure": {
      "group": "technical_gate",
      "label_zh": "过曝/死黑/频闪",
      "type": "noul",
      "instructions": "Does the clip have severe exposure, lighting, or color flaws (blown-out highlights on the subject, crushed dark shadows, harsh flicker, or extreme color cast)?",
      "criteria": {
        "true_description": "Main subject detail is lost due to overexposure, severe underexposure, or disruptive light banding/flicker.",
        "false_description": "Exposure and lighting are balanced and usable, including intentional dramatic or stage lighting."
      }
    },
    "is_accidental_dead": {
      "group": "technical_gate",
      "label_zh": "误录/死镜头",
      "type": "noul",
      "instructions": "Is this clip an accidental recording, dead filler, lens-blocked shot, or camera pointed at the floor/ceiling while walking?",
      "criteria": {
        "true_description": "Accidental pocket/ground recording, covered lens, test shot, or motionless empty wait with no visual purpose.",
        "false_description": "Intentional shot capturing a recognizable scene, subject, or action."
      }
    },
    "has_obstruction_flaw": {
      "group": "technical_gate",
      "label_zh": "遮挡/穿帮/构图失误",
      "type": "noul",
      "instructions": "Is the shot spoiled by foreground obstructions (passersby or crew blocking the subject), awkward cut-off heads/faces, or obvious framing mistakes?",
      "criteria": {
        "true_description": "Disruptive foreground blocker crossing or covering the main subject, cut-off heads, or glaringly poor framing.",
        "false_description": "Clean sightline to the main subject without distracting obstructions or framing errors."
      }
    },
    "shot_scale": {
      "group": "cinematography",
      "label_zh": "景别",
      "type": "choice",
      "instructions": "Classify the predominant camera shot scale in this video clip.",
      "criteria": {
        "extreme_closeup": "Macro or extreme close-up of tiny detail, eye, hand, texture, or product detail.",
        "closeup": "Close-up of a face, upper shoulders, trophy, food, or tight single object.",
        "medium": "Medium shot showing waist-up or knee-up framing of people or mid-sized subject.",
        "wide": "Full-body or wide shot showing the full subject and surrounding environment.",
        "extreme_wide_aerial": "Establishing ultra-wide landscape, drone aerial, or grand full-venue overview.",
        "mixed_zoom": "Clearly zooms or moves significantly between wide and close-up scales within the clip."
      },
      "labels_zh": {
        "extreme_closeup": "大特写",
        "closeup": "特写",
        "medium": "中景",
        "wide": "全景",
        "extreme_wide_aerial": "大全景/航拍",
        "mixed_zoom": "复合变焦"
      }
    },
    "camera_motion": {
      "group": "cinematography",
      "label_zh": "运镜方式",
      "type": "choice",
      "instructions": "Classify the primary camera movement style in this clip.",
      "criteria": {
        "static": "Locked-off tripod or steady stationary framing with minimal camera movement.",
        "smooth_move": "Intentional smooth pan, tilt, dolly push-in/pull-out, gimbal orbit, or controlled zoom.",
        "handheld_natural": "Noticeable handheld motion that remains controlled and watchable for documentary/vlog use.",
        "handheld_rough": "Uncontrolled, jerky, or wandering handheld camera movement."
      },
      "labels_zh": {
        "static": "固定机位",
        "smooth_move": "稳定运镜",
        "handheld_natural": "自然手持",
        "handheld_rough": "粗糙手持"
      }
    },
    "subject_role": {
      "group": "cinematography",
      "label_zh": "画面主体",
      "type": "choice",
      "instructions": "Classify the primary subject or narrative role of this video clip.",
      "criteria": {
        "single_person": "Focuses on a single person in action, posing, walking, or working (not speaking directly to camera).",
        "group_people": "Multiple people interacting, performing, lining up, competing, celebrating, or crowd scene.",
        "talking_head": "Person speaking directly to camera, being interviewed, giving a speech, or hosting.",
        "environment_broll": "Architecture, landscape, venue overview, street scenery, or atmospheric environment B-roll.",
        "object_detail": "Product, food, trophy, equipment, hands working, or physical object detail.",
        "text_signage": "Title banner, sign, backdrop logo, screen display, or text-dominant establishing frame.",
        "unusable_misc": "No clear subject, obscured frame, or unrecognizable accidental footage."
      },
      "labels_zh": {
        "single_person": "单人主体",
        "group_people": "多人群像",
        "talking_head": "口播/采访/致辞",
        "environment_broll": "环境空镜",
        "object_detail": "静物/细节特写",
        "text_signage": "标识/横幅/屏幕",
        "unusable_misc": "无明确主体"
      }
    },
    "lighting_env": {
      "group": "cinematography",
      "label_zh": "光线环境",
      "type": "choice",
      "instructions": "Classify the primary lighting environment of this clip.",
      "criteria": {
        "outdoor_day": "Outdoor natural daylight or overcast daytime.",
        "indoor_bright": "Well-lit indoor room, office, gym, hall, or commercial interior.",
        "stage_event": "Stage lighting, spotlights, LED backdrop, concert/competition/conference lighting.",
        "low_light_night": "Nighttime outdoor, dim moody indoor, or challenging low-light setting."
      },
      "labels_zh": {
        "outdoor_day": "室外自然光",
        "indoor_bright": "室内明亮",
        "stage_event": "舞台/活动灯光",
        "low_light_night": "夜景/弱光"
      }
    },
    "visual_aesthetics": {
      "group": "aesthetics",
      "label_zh": "构图与画面质感",
      "type": "score",
      "instructions": "Rate the visual aesthetics, composition balance, lighting appeal, and image polish of this clip.",
      "criteria": [
        "1 - Very poor: messy, ugly, severely flawed composition or lighting",
        "2 - Below average: plain, awkward framing, or flat unappealing look",
        "3 - Average: clean and functional documentation look",
        "4 - Good: pleasing composition, clean depth, appealing lighting and framing",
        "5 - Cinematic: striking composition, crisp detail, rich lighting, and standout visual polish"
      ]
    },
    "action_energy": {
      "group": "aesthetics",
      "label_zh": "动态张力/情绪感染力",
      "type": "score",
      "instructions": "Rate the visual energy, decisive action, emotional expression, or dynamic momentum captured in this clip.",
      "criteria": [
        "1 - Static/dull: lifeless, waiting, or zero meaningful motion or emotion",
        "2 - Low: calm routine movement with minimal emotional or visual energy",
        "3 - Moderate: clear activity, steady engagement, or normal presentation",
        "4 - High: expressive emotion, strong physical action, applause, or energetic interaction",
        "5 - Peak climax: unforgettable peak action, explosive energy, celebration, or high-impact visual moment"
      ]
    },
    "hook_potential": {
      "group": "aesthetics",
      "label_zh": "片头钩子潜力",
      "type": "score",
      "instructions": "How effective would this clip be in the first 3 seconds of a video to immediately grab viewer attention? Consider expressive positive human moments, clean composition, and whether legible opening text could be placed in an uncluttered area with stable contrast.",
      "criteria": [
        "1 - None: confusing, boring, or technically flawed; never use as opening",
        "2 - Weak: ordinary filler shot with low stopping power",
        "3 - Decent: clean establishing or contextual shot suitable for a gentle intro",
        "4 - Strong: eye-catching visual, scale, or compelling subject that holds attention",
        "5 - Scroll-stopper: instant visual punch, dramatic motion, or iconic frame ideal for opening hook"
      ]
    },
    "overall_usability": {
      "group": "aesthetics",
      "label_zh": "综合剪辑可用度",
      "type": "score",
      "instructions": "Rate the overall editing readiness and practical value of this clip in a finished video edit.",
      "criteria": [
        "1 - Reject: unusable raw waste footage",
        "2 - Weak: only keep if nothing else exists",
        "3 - Usable: solid supporting or transitional footage",
        "4 - Strong: high-quality clip ready to go straight into the main timeline",
        "5 - Hero shot: top-tier footage that elevates the entire video"
      ]
    },
    "has_usable_speech": {
      "group": "audio_info",
      "label_zh": "清晰有效人声",
      "type": "noul",
      "instructions": "Does the audio contain clear, intelligible human speech (interview, voiceover, speech, or host announcement) usable in an edit?",
      "criteria": {
        "true_description": "Clear, intelligible spoken words from a speaker, interviewee, or announcer.",
        "false_description": "Only music, ambient crowd noise, muffled unintelligible chatter, or silence."
      }
    },
    "speech_has_ng": {
      "group": "audio_info",
      "label_zh": "口播卡壳/重说NG",
      "type": "noul",
      "instructions": "If someone is speaking on camera or in an interview, are there noticeable stutters, forgotten lines, awkward long pauses, or repeated retakes?",
      "criteria": {
        "true_description": "Speaker clearly fumbles words, restarts a sentence, forgets lines, or has obvious NG retake.",
        "false_description": "Speech is fluent, or clip does not feature a speaking-to-camera delivery."
      }
    },
    "has_atmosphere_audio": {
      "group": "audio_info",
      "label_zh": "优质现场氛围音",
      "type": "noul",
      "instructions": "Does the clip include engaging natural atmosphere audio (applause, cheering, crisp ambient sound effects, or live music) that enhances editing?",
      "criteria": {
        "true_description": "Clear applause, cheering, crisp environmental SFX, or clean live soundscape.",
        "false_description": "Flat dull room tone, wind/handling noise, distorted audio, or silence."
      }
    },
    "has_establishing_info": {
      "group": "audio_info",
      "label_zh": "含背景交代信息",
      "type": "noul",
      "instructions": "Does the frame clearly show contextual establishing information such as an event title banner, venue sign, brand logo, landmark, or full-location overview?",
      "criteria": {
        "true_description": "Readable title banner, logo, signage, landmark, or clear location-establishing wide view.",
        "false_description": "Tight or generic framing that does not tell the viewer where or what the event/place is."
      }
    },
    "has_privacy_leak": {
      "group": "audio_info",
      "label_zh": "隐私/敏感信息露出",
      "type": "noul",
      "instructions": "Does the clip accidentally expose sensitive personal info (phone numbers, personal IDs, chat screens, API keys, passwords, or private documents) that may need blurring?",
      "criteria": {
        "true_description": "Readable phone number, personal ID card, private chat/screen, password, or sensitive personal data.",
        "false_description": "No accidental private/sensitive information exposed (public event banners or athlete bib numbers are fine)."
      }
    }
  },
  "hard_veto": {
    "is_accidental_dead": 0.75,
    "is_out_of_focus": 0.80,
    "is_shaky": 0.85
  },
  "tier_thresholds": {
    "S": 74,
    "A": 58,
    "B": 42,
    "C": 26
  },
  "presets": {
    "promo_hype": {
      "name_zh": "燃向快剪 / 宣传片",
      "description": "重高光张力、开场钩子、画面质感与动态运镜，严扣虚焦抖动与遮挡。",
      "weights": {
        "visual_aesthetics": 22,
        "action_energy": 28,
        "hook_potential": 24,
        "overall_usability": 14,
        "has_atmosphere_audio": 6,
        "has_establishing_info": 4,
        "has_usable_speech": 2
      },
      "bonuses": {
        "camera_motion": { "smooth_move": 6, "static": 1, "handheld_natural": 0, "handheld_rough": -8 },
        "shot_scale": { "closeup": 4, "extreme_closeup": 4, "extreme_wide_aerial": 4, "mixed_zoom": 3, "medium": 1, "wide": 1 },
        "subject_role": { "single_person": 3, "group_people": 3, "object_detail": 2, "environment_broll": 1, "talking_head": -2, "text_signage": 0, "unusable_misc": -15 }
      },
      "penalties": {
        "is_out_of_focus": 35,
        "is_shaky": 30,
        "bad_exposure": 25,
        "is_accidental_dead": 50,
        "has_obstruction_flaw": 22,
        "speech_has_ng": 0,
        "has_privacy_leak": 10
      }
    },
    "opening_hook": {
      "name_zh": "开场钩子 / 前三镜",
      "description": "优先动态、正向人物情绪与干净构图；兼顾片头标题留白及对比度。",
      "weights": {
        "action_energy": 38, "hook_potential": 33, "visual_aesthetics": 19, "overall_usability": 10
      },
      "bonuses": {
        "camera_motion": { "smooth_move": 5, "static": 0, "handheld_rough": -7 },
        "subject_role": { "single_person": 5, "group_people": 5, "object_detail": -3, "text_signage": -5, "unusable_misc": -15 }
      },
      "penalties": {
        "is_out_of_focus": 35, "is_shaky": 30, "bad_exposure": 30,
        "is_accidental_dead": 50, "has_obstruction_flaw": 28, "has_privacy_leak": 20
      }
    },
    "event_recap": {
      "name_zh": "活动回顾 / 赛事新闻 / 官方汇报",
      "description": "重全景交代、标识横幅、群像仪式感、有效人声与稳定机位。",
      "weights": {
        "visual_aesthetics": 18,
        "action_energy": 14,
        "hook_potential": 10,
        "overall_usability": 26,
        "has_establishing_info": 14,
        "has_usable_speech": 12,
        "has_atmosphere_audio": 6
      },
      "bonuses": {
        "camera_motion": { "static": 5, "smooth_move": 5, "handheld_natural": 0, "handheld_rough": -8 },
        "shot_scale": { "wide": 4, "extreme_wide_aerial": 5, "medium": 3, "mixed_zoom": 2, "closeup": 2, "extreme_closeup": 0 },
        "subject_role": { "group_people": 5, "talking_head": 4, "text_signage": 4, "single_person": 2, "environment_broll": 3, "object_detail": 1, "unusable_misc": -15 }
      },
      "penalties": {
        "is_out_of_focus": 30,
        "is_shaky": 25,
        "bad_exposure": 22,
        "is_accidental_dead": 50,
        "has_obstruction_flaw": 20,
        "speech_has_ng": 8,
        "has_privacy_leak": 15
      }
    },
    "talking_head": {
      "name_zh": "口播 / 采访 / 人物纪实",
      "description": "重清晰有效人声、对焦曝光稳定，严扣忘词卡壳 NG 与隐私泄露。",
      "weights": {
        "visual_aesthetics": 14,
        "action_energy": 6,
        "hook_potential": 8,
        "overall_usability": 24,
        "has_usable_speech": 38,
        "has_establishing_info": 6,
        "has_atmosphere_audio": 4
      },
      "bonuses": {
        "camera_motion": { "static": 6, "smooth_move": 2, "handheld_natural": 0, "handheld_rough": -8 },
        "shot_scale": { "medium": 6, "closeup": 5, "wide": 0, "mixed_zoom": 0, "extreme_closeup": -2, "extreme_wide_aerial": -4 },
        "subject_role": { "talking_head": 10, "single_person": 3, "group_people": 1, "environment_broll": -6, "object_detail": -6, "text_signage": -4, "unusable_misc": -15 }
      },
      "penalties": {
        "is_out_of_focus": 35,
        "is_shaky": 25,
        "bad_exposure": 25,
        "is_accidental_dead": 50,
        "has_obstruction_flaw": 20,
        "speech_has_ng": 32,
        "has_privacy_leak": 25
      }
    },
    "broll_clean": {
      "name_zh": "纯净空镜 / 氛围垫镜库",
      "description": "专挑构图精致、运镜平稳、无遮挡的环境空镜与细节特写。",
      "weights": {
        "visual_aesthetics": 34,
        "action_energy": 10,
        "hook_potential": 18,
        "overall_usability": 22,
        "has_establishing_info": 10,
        "has_atmosphere_audio": 6,
        "has_usable_speech": 0
      },
      "bonuses": {
        "camera_motion": { "smooth_move": 8, "static": 5, "handheld_natural": -2, "handheld_rough": -12 },
        "shot_scale": { "extreme_wide_aerial": 6, "closeup": 5, "extreme_closeup": 5, "wide": 4, "medium": 0, "mixed_zoom": 1 },
        "subject_role": { "environment_broll": 10, "object_detail": 8, "text_signage": 4, "group_people": 1, "single_person": 0, "talking_head": -10, "unusable_misc": -15 }
      },
      "penalties": {
        "is_out_of_focus": 38,
        "is_shaky": 35,
        "bad_exposure": 28,
        "is_accidental_dead": 50,
        "has_obstruction_flaw": 28,
        "speech_has_ng": 0,
        "has_privacy_leak": 12
      }
    },
    "qc_cleanup": {
      "name_zh": "纯废片质检 / 清盘模式",
      "description": "忽略创意与题材，仅按技术硬伤和综合可用度找出最差素材。",
      "weights": {
        "visual_aesthetics": 25,
        "action_energy": 0,
        "hook_potential": 0,
        "overall_usability": 75,
        "has_usable_speech": 0,
        "has_establishing_info": 0,
        "has_atmosphere_audio": 0
      },
      "bonuses": {
        "camera_motion": { "static": 2, "smooth_move": 2, "handheld_natural": 0, "handheld_rough": -6 },
        "shot_scale": {},
        "subject_role": { "unusable_misc": -20 }
      },
      "penalties": {
        "is_out_of_focus": 40,
        "is_shaky": 35,
        "bad_exposure": 30,
        "is_accidental_dead": 60,
        "has_obstruction_flaw": 25,
        "speech_has_ng": 0,
        "has_privacy_leak": 0
      }
    }
  }
}"""

DEFAULT_REVIEW_HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>jianying-auto 通用选片评分控制台 · Gemini Decision 1</title>
<style>
  :root {
    --bg: #0f1115;
    --panel: #161920;
    --card: #1c2029;
    --border: #2a303f;
    --text: #e7ebf3;
    --muted: #8b95a7;
    --accent: #f59e0b;
    --tier-s: #f59e0b;
    --tier-a: #10b981;
    --tier-b: #3b82f6;
    --tier-c: #9ca3af;
    --tier-d: #ef4444;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; background: var(--bg); color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang SC", "Segoe UI", sans-serif;
    font-size: 13px; line-height: 1.45;
  }
  header {
    position: sticky; top: 0; z-index: 20;
    background: rgba(15, 17, 21, 0.95); backdrop-filter: blur(10px);
    border-bottom: 1px solid var(--border); padding: 10px 18px;
    display: flex; flex-wrap: wrap; gap: 10px; align-items: center; justify-content: space-between;
  }
  .brand { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  .brand h1 { margin: 0; font-size: 15px; font-weight: 700; }
  .brand .meta { color: var(--muted); font-size: 12px; }
  .server-controls { display: none; align-items: center; gap: 8px; flex-wrap: wrap; }
  .server-controls.active { display: flex; }
  .server-controls select {
    background: var(--card); border: 1px solid var(--border); color: var(--text);
    padding: 5px 10px; border-radius: 6px; font-size: 12px; max-width: 240px;
  }
  .preset-bar { display: flex; flex-wrap: wrap; gap: 6px; }
  .preset-btn {
    border: 1px solid var(--border); background: var(--panel); color: var(--text);
    padding: 5px 10px; border-radius: 7px; cursor: pointer; font-size: 12px; transition: all .15s;
  }
  .preset-btn:hover { border-color: var(--accent); }
  .preset-btn.active { background: var(--accent); color: #111; border-color: var(--accent); font-weight: 600; }
  .job-banner {
    display: none; background: #182030; border-bottom: 1px solid #2c3f63;
    padding: 8px 18px; font-size: 12px; color: #bfdbfe;
    align-items: center; justify-content: space-between; gap: 12px;
  }
  .job-banner.active { display: flex; }
  .job-progress-wrap { flex: 1; max-width: 360px; background: #0d121d; height: 8px; border-radius: 4px; overflow: hidden; }
  .job-progress-bar { height: 100%; background: var(--accent); transition: width .3s; }
  .layout { display: grid; grid-template-columns: 280px 1fr; min-height: calc(100vh - 56px); }
  aside {
    background: var(--panel); border-right: 1px solid var(--border);
    padding: 15px; overflow-y: auto; max-height: calc(100vh - 56px);
    position: sticky; top: 56px;
  }
  aside h2 { margin: 0 0 8px 0; font-size: 13px; color: var(--accent); letter-spacing: 0.4px; }
  .preset-desc { color: var(--muted); font-size: 12px; margin-bottom: 14px; }
  .slider-group { margin-bottom: 16px; }
  .slider-group h3 { margin: 0 0 8px 0; font-size: 12px; color: var(--muted); border-bottom: 1px solid var(--border); padding-bottom: 4px; }
  .slider-row { margin-bottom: 8px; }
  .slider-head { display: flex; justify-content: space-between; font-size: 12px; margin-bottom: 2px; }
  .slider-head span:last-child { font-variant-numeric: tabular-nums; color: var(--accent); }
  input[type=range] { width: 100%; accent-color: var(--accent); cursor: pointer; }
  .aside-actions { display: flex; gap: 8px; margin-top: 10px; flex-wrap: wrap; }
  .btn {
    border: 1px solid var(--border); background: var(--card); color: var(--text);
    padding: 6px 10px; border-radius: 6px; cursor: pointer; font-size: 12px;
  }
  .btn:hover { border-color: var(--accent); }
  .btn.primary { background: var(--accent); color: #111; border-color: var(--accent); font-weight: 600; }
  main { padding: 16px 20px 96px; }
  .stats-row { display: flex; flex-wrap: wrap; gap: 10px; margin-bottom: 14px; align-items: center; }
  .stat-pill {
    background: var(--panel); border: 1px solid var(--border); border-radius: 8px;
    padding: 6px 12px; font-size: 12px; display: flex; align-items: center; gap: 6px;
  }
  .dot { width: 8px; height: 8px; border-radius: 50%; display: inline-block; }
  .toolbar { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 16px; align-items: center; }
  .toolbar select, .toolbar input[type=text] {
    background: var(--panel); border: 1px solid var(--border); color: var(--text);
    padding: 6px 9px; border-radius: 6px; font-size: 12px;
  }
  .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(290px, 1fr)); gap: 14px; }
  .card {
    background: var(--card); border: 1px solid var(--border); border-radius: 10px;
    overflow: hidden; display: flex; flex-direction: column;
  }
  .card:hover { border-color: #465066; }
  .card.selected { border-color: var(--accent); box-shadow: 0 0 0 1px var(--accent); }
  .thumb-wrap { position: relative; background: #08090c; aspect-ratio: 16 / 9; overflow: hidden; cursor: pointer; }
  .thumb-wrap img { width: 100%; height: 100%; object-fit: cover; display: block; }
  .play-overlay {
    position: absolute; inset: 0; display: flex; align-items: center; justify-content: center;
    background: rgba(0,0,0,0.18); opacity: 0; transition: opacity .15s;
  }
  .thumb-wrap:hover .play-overlay { opacity: 1; }
  .play-circle {
    width: 46px; height: 46px; border-radius: 50%; background: rgba(15,17,21,0.82);
    border: 2px solid var(--accent); color: #fff; font-size: 18px;
    display: flex; align-items: center; justify-content: center; padding-left: 3px;
  }
  .tier-badge {
    position: absolute; top: 8px; left: 8px; z-index: 2;
    padding: 3px 8px; border-radius: 6px; font-weight: 700; font-size: 12px; color: #111;
    font-variant-numeric: tabular-nums;
  }
  .tier-S { background: var(--tier-s); }
  .tier-A { background: var(--tier-a); }
  .tier-B { background: var(--tier-b); color: #fff; }
  .tier-C { background: var(--tier-c); }
  .tier-D { background: var(--tier-d); color: #fff; }
  .dur-badge {
    position: absolute; bottom: 8px; right: 8px; z-index: 2;
    background: rgba(0,0,0,0.75); color: #fff; padding: 2px 6px; border-radius: 4px;
    font-size: 11px; font-variant-numeric: tabular-nums;
  }
  .pick-box { position: absolute; top: 8px; right: 8px; z-index: 3; width: 20px; height: 20px; accent-color: var(--accent); cursor: pointer; }
  .card-body { padding: 10px 12px 12px; display: flex; flex-direction: column; gap: 7px; flex: 1; }
  .filename { font-weight: 600; font-size: 13px; word-break: break-all; display: flex; justify-content: space-between; gap: 6px; }
  .tags { display: flex; flex-wrap: wrap; gap: 5px; }
  .tag { font-size: 11px; padding: 2px 6px; border-radius: 4px; background: #252b38; color: #cbd5e1; }
  .tag.warn { background: rgba(239, 68, 68, 0.2); color: #fca5a5; border: 1px solid rgba(239, 68, 68, 0.4); }
  .tag.good { background: rgba(16, 185, 129, 0.16); color: #6ee7b7; border: 1px solid rgba(16, 185, 129, 0.35); }
  .mini-bars { display: grid; grid-template-columns: repeat(4, 1fr); gap: 6px; font-size: 11px; color: var(--muted); }
  .mini-metric { background: #141820; border-radius: 5px; padding: 4px 6px; text-align: center; }
  .mini-metric b { display: block; color: var(--text); font-size: 12px; font-variant-numeric: tabular-nums; }
  .card-footer-row { display: flex; justify-content: space-between; align-items: center; gap: 8px; margin-top: auto; }
  .details-toggle { font-size: 11px; color: var(--muted); cursor: pointer; user-select: none; }
  .details-toggle:hover { color: var(--accent); }
  .detail-panel { display: none; border-top: 1px solid var(--border); padding-top: 8px; font-size: 11px; }
  .detail-panel.open { display: block; }
  .prob-row { display: grid; grid-template-columns: 115px 1fr 48px; align-items: center; gap: 6px; margin-bottom: 4px; }
  .prob-bar-bg { background: #101319; height: 6px; border-radius: 3px; overflow: hidden; }
  .prob-bar-fill { height: 100%; background: var(--accent); }
  .prob-bar-fill.danger { background: var(--tier-d); }
  .floating-bar {
    position: fixed; bottom: 16px; right: 20px; left: 300px;
    background: rgba(22, 25, 32, 0.96); border: 1px solid var(--accent);
    border-radius: 10px; padding: 10px 14px; display: flex; flex-wrap: wrap;
    gap: 10px; align-items: center; justify-content: space-between;
    box-shadow: 0 10px 30px rgba(0,0,0,0.5); z-index: 30;
  }
  .modal-backdrop {
    display: none; position: fixed; inset: 0; z-index: 60;
    background: rgba(5, 7, 10, 0.86); backdrop-filter: blur(6px);
    align-items: center; justify-content: center; padding: 20px;
  }
  .modal-backdrop.open { display: flex; }
  .player-dialog {
    background: var(--panel); border: 1px solid var(--border); border-radius: 12px;
    width: min(1140px, 96vw); max-height: 92vh; overflow: hidden;
    display: grid; grid-template-columns: 1fr 320px;
    box-shadow: 0 24px 60px rgba(0,0,0,0.7);
  }
  .player-left { background: #050608; display: flex; flex-direction: column; }
  .player-topbar {
    display: flex; align-items: center; justify-content: space-between; gap: 8px;
    padding: 10px 14px; background: #11141b; border-bottom: 1px solid var(--border);
  }
  .player-video-wrap { flex: 1; display: flex; align-items: center; justify-content: center; background: #000; min-height: 360px; }
  .player-video-wrap video { width: 100%; max-height: 70vh; background: #000; outline: none; }
  .player-controls-bar {
    display: flex; align-items: center; justify-content: space-between; gap: 8px;
    padding: 10px 14px; background: #11141b; border-top: 1px solid var(--border); flex-wrap: wrap;
  }
  .player-right {
    padding: 14px; overflow-y: auto; max-height: 92vh; border-left: 1px solid var(--border);
    display: flex; flex-direction: column; gap: 10px;
  }
  .scan-dialog {
    background: var(--panel); border: 1px solid var(--border); border-radius: 12px;
    width: min(520px, 94vw); padding: 18px; display: flex; flex-direction: column; gap: 12px;
  }
  .form-row { display: flex; flex-direction: column; gap: 5px; }
  .form-row label { font-size: 12px; color: var(--muted); }
  .form-row input, .form-row select {
    background: var(--bg); border: 1px solid var(--border); color: var(--text);
    padding: 8px 10px; border-radius: 6px; font-size: 13px;
  }
  .toast {
    position: fixed; top: 68px; right: 20px; background: #10b981; color: #06281e;
    padding: 8px 14px; border-radius: 7px; font-weight: 600; display: none; z-index: 80;
  }
  @media (max-width: 960px) {
    .layout { grid-template-columns: 1fr; }
    aside { position: static; max-height: none; border-right: none; border-bottom: 1px solid var(--border); }
    .floating-bar { left: 16px; right: 16px; }
    .player-dialog { grid-template-columns: 1fr; max-height: 95vh; overflow-y: auto; }
    .player-right { border-left: none; border-top: 1px solid var(--border); max-height: none; }
  }
</style>
</head>
<body>
<header>
  <div class="brand">
    <h1>jianying-auto 选片控制台</h1>
    <div class="server-controls" id="serverControls">
      <select id="runSelect" title="切换已审核项目"></select>
      <button class="btn primary" id="openScanModalBtn">+ 扫描新目录</button>
      <button class="btn" id="refreshRunBtn">刷新</button>
    </div>
    <span class="meta" id="headerMeta"></span>
  </div>
  <div class="preset-bar" id="presetBar"></div>
</header>

<div class="job-banner" id="jobBanner">
  <span id="jobText">正在扫描...</span>
  <div class="job-progress-wrap"><div class="job-progress-bar" id="jobBar" style="width:0%"></div></div>
</div>

<div class="layout">
  <aside>
    <h2>权重调音台（0 成本实时重排）</h2>
    <div class="preset-desc" id="presetDesc"></div>
    <div class="slider-group">
      <h3>正向权重（决定偏好）</h3>
      <div id="posSliders"></div>
    </div>
    <div class="slider-group">
      <h3>缺陷扣分（决定容忍度）</h3>
      <div id="penSliders"></div>
    </div>
    <div class="aside-actions">
      <button class="btn" id="resetPresetBtn">重置当前预设</button>
      <button class="btn" id="exportPresetBtn">复制预设 JSON</button>
    </div>
  </aside>

  <main>
    <div class="stats-row" id="statsRow"></div>
    <div class="toolbar">
      <select id="tierFilter">
        <option value="">全部评级</option>
        <option value="S">仅 S 级</option>
        <option value="A">仅 A 级</option>
        <option value="B">仅 B 级</option>
        <option value="C">仅 C 级</option>
        <option value="D">仅 D 级（废片）</option>
      </select>
      <select id="roleFilter"><option value="">全部主体</option></select>
      <select id="scaleFilter"><option value="">全部景别</option></select>
      <select id="motionFilter"><option value="">全部运镜</option></select>
      <select id="sortBy">
        <option value="score">按综合分降序</option>
        <option value="energy">按动态张力降序</option>
        <option value="aesthetics">按构图质感降序</option>
        <option value="hook">按片头钩子降序</option>
        <option value="duration">按时长降序</option>
        <option value="file">按文件名</option>
      </select>
      <input type="text" id="searchInput" placeholder="搜索文件名/标签..." />
      <label style="display:flex;align-items:center;gap:4px;cursor:pointer;">
        <input type="checkbox" id="onlySelected" /> 只看已勾选
      </label>
      <button class="btn" id="selectTopBtn">勾选全部 S/A 级</button>
      <button class="btn" id="clearSelectBtn">清空勾选</button>
    </div>
    <div class="grid" id="grid"></div>
  </main>
</div>

<div class="floating-bar">
  <div id="selectionInfo">已勾选 <b>0</b> 条素材</div>
  <div style="display:flex;gap:8px;flex-wrap:wrap;">
    <button class="btn" id="exportUpdatesBtn">导出 catalog updates.json</button>
    <button class="btn" id="copyPathsBtn">复制路径列表</button>
    <button class="btn" id="exportCsvBtn">导出筛选 CSV</button>
    <button class="btn primary" id="copySymlinkBtn">复制一键软链命令（导入剪映）</button>
  </div>
</div>

<div class="modal-backdrop" id="playerModal">
  <div class="player-dialog">
    <div class="player-left">
      <div class="player-topbar">
        <div style="display:flex;align-items:center;gap:8px;min-width:0;">
          <span class="tier-badge" id="modalTier" style="position:static;"></span>
          <b id="modalTitle" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;"></b>
        </div>
        <div style="display:flex;gap:6px;align-items:center;">
          <button class="btn" id="modeOrigBtn">高清原片</button>
          <button class="btn" id="modeProxyBtn">轻量代理(H.264)</button>
          <button class="btn" id="closePlayerBtn">关闭 (Esc)</button>
        </div>
      </div>
      <div class="player-video-wrap">
        <video id="modalVideo" controls playsinline preload="metadata"></video>
      </div>
      <div class="player-controls-bar">
        <div style="display:flex;gap:8px;">
          <button class="btn" id="prevClipBtn">← 上一条</button>
          <button class="btn" id="nextClipBtn">下一条 →</button>
        </div>
        <span id="modalHint" style="color:var(--muted);font-size:12px;">快捷键：Space 播放/暂停 · ←/→ 切镜头 · P 勾选 · Esc 关闭</span>
        <button class="btn primary" id="modalPickBtn">勾选素材 (P)</button>
      </div>
    </div>
    <div class="player-right">
      <div id="modalTags" class="tags"></div>
      <div id="modalMiniBars" class="mini-bars"></div>
      <div id="modalScoreFormula" style="font-size:12px;color:var(--muted);"></div>
      <div id="modalDetails"></div>
    </div>
  </div>
</div>

<div class="modal-backdrop" id="scanModal">
  <div class="scan-dialog">
    <h2 style="margin:0;font-size:15px;color:var(--accent);">扫描新素材目录（Gemini Decision 1）</h2>
    <div class="form-row">
      <label>本地视频文件夹路径</label>
      <div style="display:flex;gap:8px;">
        <input type="text" id="scanDirInput" placeholder="/Users/你的用户名/Desktop/素材目录" style="flex:1;" />
        <button class="btn" id="pickFolderBtn">选择文件夹…</button>
      </div>
    </div>
    <div class="form-row">
      <label>项目名称（留空则使用文件夹名）</label>
      <input type="text" id="scanNameInput" placeholder="可选，例如：飞盘_1209" />
    </div>
    <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px;">
      <div class="form-row">
        <label>默认权重预设</label>
        <select id="scanPresetSelect"></select>
      </div>
      <div class="form-row">
        <label>并发线程数</label>
        <select id="scanWorkersSelect">
          <option value="4">4 并发</option>
          <option value="6" selected>6 并发（推荐）</option>
          <option value="8">8 并发</option>
        </select>
      </div>
    </div>
    <div style="display:flex;justify-content:flex-end;gap:8px;margin-top:6px;">
      <button class="btn" id="cancelScanBtn">取消</button>
      <button class="btn primary" id="startScanBtn">开始审核</button>
    </div>
  </div>
</div>

<div class="toast" id="toast"></div>

<script>
let DATA = __EMBEDDED_DATA__;
let RUBRIC = DATA.rubric;
let QMETA = RUBRIC.questions;
const IS_SERVER = location.protocol === 'http:' || location.protocol === 'https:';

let currentRunName = DATA.run_name || '';
let activePreset = DATA.default_preset || Object.keys(RUBRIC.presets)[0];
let workingWeights = {};
let workingPenalties = {};
let workingBonuses = {};
const selectedIds = new Set();

let modalFilteredList = [];
let modalIndex = -1;
let modalVideoMode = 'orig';

function deepClone(obj) { return JSON.parse(JSON.stringify(obj)); }

function showToast(msg) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.style.display = 'block';
  clearTimeout(el._t);
  el._t = setTimeout(() => { el.style.display = 'none'; }, 2600);
}

function loadPreset(name) {
  activePreset = RUBRIC.presets[name] ? name : Object.keys(RUBRIC.presets)[0];
  const p = RUBRIC.presets[activePreset];
  workingWeights = deepClone(p.weights || {});
  workingPenalties = deepClone(p.penalties || {});
  workingBonuses = deepClone(p.bonuses || {});
  renderPresetBar();
  renderSliders();
  renderAll();
}

function stretchScore(score15) {
  const st = RUBRIC.score_stretch || { min_1_5: 1.6, max_1_5: 4.0 };
  const lo = Number(st.min_1_5 || 1.6);
  const hi = Number(st.max_1_5 || 4.0);
  if (hi <= lo) return Math.max(0, Math.min(1, (score15 - 1) / 4));
  return Math.max(0, Math.min(1, (score15 - lo) / (hi - lo)));
}

function scoreItem(item) {
  const ans = item.answers || {};
  const wSum = Object.values(workingWeights).reduce((s, v) => s + Math.max(0, Number(v)), 0);
  let posRaw = 0;
  for (const [qid, w] of Object.entries(workingWeights)) {
    const wf = Math.max(0, Number(w));
    if (!wf || !ans[qid]) continue;
    const a = ans[qid];
    const val = a.type === 'score' ? stretchScore(Number(a.score_1_5 || 1.0)) : (a.type === 'noul' ? Number(a.noul || 0) : 0);
    posRaw += wf * val;
  }
  const baseScore = wSum > 0 ? (posRaw / wSum) * 100 : 50;

  let bonusTotal = 0;
  for (const [qid, cmap] of Object.entries(workingBonuses)) {
    const a = ans[qid];
    if (a && a.type === 'choice' && cmap[a.choice] !== undefined) bonusTotal += Number(cmap[a.choice]);
  }

  const role = (ans.subject_role || {}).choice || '';
  const tags = (item.tags || []).join(' ');
  const detailPreset = ['qc_cleanup', 'broll_clean'].includes(activePreset) && role !== 'unusable_misc';
  const screen = detailPreset && (role === 'text_signage' || /屏幕|screen/i.test(tags));
  const detail = detailPreset && (screen || role === 'object_detail' || /静物|细节特写|教材|书本|手作|屏幕|book|textbook|handcraft|screen/i.test(tags));
  let penaltyTotal = 0;
  for (const [qid, pw] of Object.entries(workingPenalties)) {
    const pwf = Number(pw) * (detail && qid === 'is_accidental_dead' ? 0.2 : 1);
    if (pwf <= 0 || !ans[qid]) continue;
    const prob = Number(ans[qid].noul || 0);
    const onset = screen && qid === 'bad_exposure' ? 0.40 : 0.25;
    if (prob > onset) penaltyTotal += pwf * ((prob - onset) / (1 - onset));
  }

  const durRules = RUBRIC.duration_rules || {};
  const dur = Number(item.duration_sec || 0);
  if (dur > 0 && durRules.very_short_sec && dur < Number(durRules.very_short_sec)) {
    penaltyTotal += Number(durRules.very_short_penalty || 0);
  } else if (dur > 0 && durRules.short_sec && dur < Number(durRules.short_sec)) {
    penaltyTotal += Number(durRules.short_penalty || 0);
  }

  let finalScore = Math.max(0, Math.min(100, Math.round((baseScore + bonusTotal - penaltyTotal) * 10) / 10));
  const vetoReasons = [];
  for (const [qid, thresh] of Object.entries(RUBRIC.hard_veto || {})) {
    const a = ans[qid];
    if (a && a.type === 'noul' && Number(a.noul) >= Number(thresh)) {
      vetoReasons.push(`${(QMETA[qid] && QMETA[qid].label_zh) || qid}(${a.noul.toFixed(2)})`);
    }
  }

  const th = RUBRIC.tier_thresholds || { S: 74, A: 58, B: 42, C: 26 };
  const limits = {is_accidental_dead: .66, is_out_of_focus: .60, is_shaky: .65,
                  bad_exposure: .70, has_obstruction_flaw: .65, has_privacy_leak: .55};
  const detailReview = !vetoReasons.length && detail && finalScore < th.C && dur >= 2 &&
    Number((ans.visual_aesthetics || {}).score_1_5 || 0) >= 2.4 &&
    Object.entries(limits).every(([q, limit]) => ans[q] && Number(ans[q].noul ?? 1) < limit);
  if (detailReview) finalScore = th.C;
  let tier = 'D';
  if (vetoReasons.length) { tier = 'D'; finalScore = Math.min(finalScore, 24.0); }
  else if (finalScore >= th.S) tier = 'S';
  else if (finalScore >= th.A) tier = 'A';
  else if (finalScore >= th.B) tier = 'B';
  else if (finalScore >= th.C) tier = 'C';

  return { score_100: finalScore, tier, baseScore, bonusTotal, penaltyTotal, vetoReasons, detailReview };
}

function choiceLabel(item, qid) {
  const a = (item.answers || {})[qid];
  if (!a) return '-';
  const map = (QMETA[qid] && QMETA[qid].labels_zh) || {};
  return map[a.choice] || a.choice;
}

function thumbSrc(item) {
  if (IS_SERVER && currentRunName) {
    const base = (item.thumb_rel || '').split('/').pop();
    return `/thumbs/${encodeURIComponent(currentRunName)}/${encodeURIComponent(base)}`;
  }
  return item.thumb_rel;
}

function videoUrl(item, mode) {
  if (IS_SERVER && currentRunName) {
    return `/api/video?run=${encodeURIComponent(currentRunName)}&clip_id=${encodeURIComponent(item.clip_id)}&mode=${mode}`;
  }
  const p = (mode === 'proxy' && item.proxy_path) ? item.proxy_path : item.abs_path;
  return 'file://' + encodeURI(p);
}

function renderPresetBar() {
  const bar = document.getElementById('presetBar');
  bar.innerHTML = '';
  for (const [k, p] of Object.entries(RUBRIC.presets)) {
    const btn = document.createElement('button');
    btn.className = 'preset-btn' + (k === activePreset ? ' active' : '');
    btn.textContent = p.name_zh;
    btn.onclick = () => loadPreset(k);
    bar.appendChild(btn);
  }
  document.getElementById('presetDesc').textContent = (RUBRIC.presets[activePreset] || {}).description || '';
}

function renderSliders() {
  const posWrap = document.getElementById('posSliders');
  const penWrap = document.getElementById('penSliders');
  posWrap.innerHTML = '';
  penWrap.innerHTML = '';
  const makeSlider = (container, obj, qid, maxVal) => {
    const row = document.createElement('div');
    row.className = 'slider-row';
    const label = (QMETA[qid] && QMETA[qid].label_zh) || qid;
    row.innerHTML = `<div class="slider-head"><span>${label}</span><span class="val">${obj[qid]}</span></div>
      <input type="range" min="0" max="${maxVal}" step="1" value="${obj[qid]}" />`;
    const input = row.querySelector('input');
    const valSpan = row.querySelector('.val');
    input.oninput = () => { obj[qid] = Number(input.value); valSpan.textContent = input.value; renderAll(); };
    container.appendChild(row);
  };
  for (const qid of Object.keys(workingWeights)) makeSlider(posWrap, workingWeights, qid, 60);
  for (const qid of Object.keys(workingPenalties)) makeSlider(penWrap, workingPenalties, qid, 60);
}

function populateFilters() {
  const fill = (selId, qid, firstLabel) => {
    const sel = document.getElementById(selId);
    sel.innerHTML = `<option value="">${firstLabel}</option>`;
    const map = (QMETA[qid] && QMETA[qid].labels_zh) || {};
    for (const [k, v] of Object.entries(map)) {
      const opt = document.createElement('option');
      opt.value = k; opt.textContent = v; sel.appendChild(opt);
    }
  };
  fill('roleFilter', 'subject_role', '全部主体');
  fill('scaleFilter', 'shot_scale', '全部景别');
  fill('motionFilter', 'camera_motion', '全部运镜');
  const sp = document.getElementById('scanPresetSelect');
  sp.innerHTML = '';
  for (const [k, p] of Object.entries(RUBRIC.presets)) {
    const opt = document.createElement('option');
    opt.value = k; opt.textContent = p.name_zh;
    if (k === activePreset) opt.selected = true;
    sp.appendChild(opt);
  }
}

function getFilteredScored() {
  const tierF = document.getElementById('tierFilter').value;
  const roleF = document.getElementById('roleFilter').value;
  const scaleF = document.getElementById('scaleFilter').value;
  const motionF = document.getElementById('motionFilter').value;
  const q = document.getElementById('searchInput').value.trim().toLowerCase();
  const onlySel = document.getElementById('onlySelected').checked;
  const sortBy = document.getElementById('sortBy').value;

  const list = (DATA.items || []).map(item => ({ item, sc: scoreItem(item) }));
  const filtered = list.filter(({ item, sc }) => {
    if (tierF && sc.tier !== tierF) return false;
    if (roleF && (item.answers.subject_role || {}).choice !== roleF) return false;
    if (scaleF && (item.answers.shot_scale || {}).choice !== scaleF) return false;
    if (motionF && (item.answers.camera_motion || {}).choice !== motionF) return false;
    if (onlySel && !selectedIds.has(item.clip_id)) return false;
    if (q) {
      const hay = `${item.file} ${item.segment_label} ${choiceLabel(item,'subject_role')} ${choiceLabel(item,'shot_scale')} ${choiceLabel(item,'camera_motion')}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });

  filtered.sort((a, b) => {
    if (sortBy === 'energy') return ((b.item.answers.action_energy||{}).score_1_5||0) - ((a.item.answers.action_energy||{}).score_1_5||0);
    if (sortBy === 'aesthetics') return ((b.item.answers.visual_aesthetics||{}).score_1_5||0) - ((a.item.answers.visual_aesthetics||{}).score_1_5||0);
    if (sortBy === 'hook') return ((b.item.answers.hook_potential||{}).score_1_5||0) - ((a.item.answers.hook_potential||{}).score_1_5||0);
    if (sortBy === 'duration') return b.item.duration_sec - a.item.duration_sec;
    if (sortBy === 'file') return a.item.clip_id.localeCompare(b.item.clip_id);
    return b.sc.score_100 - a.sc.score_100;
  });
  return { all: list, filtered };
}

function buildDetailRowsHtml(item) {
  const ans = item.answers || {};
  return Object.entries(QMETA).map(([qid, meta]) => {
    const a = ans[qid];
    if (!a) return '';
    let pct = 0, valText = '', danger = false;
    if (a.type === 'noul') {
      pct = Math.round(a.noul * 100);
      valText = `${pct}%`;
      danger = meta.group === 'technical_gate' || qid === 'speech_has_ng' || qid === 'has_privacy_leak';
    } else if (a.type === 'score') {
      pct = Math.round(stretchScore(a.score_1_5) * 100);
      valText = `${a.score_1_5}/5`;
    } else {
      pct = Math.round(a.confidence * 100);
      valText = (meta.labels_zh && meta.labels_zh[a.choice]) || a.choice;
    }
    return `<div class="prob-row"><span>${meta.label_zh || qid}</span><div class="prob-bar-bg"><div class="prob-bar-fill ${danger ? 'danger' : ''}" style="width:${pct}%"></div></div><span style="text-align:right">${valText}</span></div>`;
  }).join('');
}

function buildBadgesHtml(item, sc) {
  const ans = item.answers || {};
  const warns = [], goods = [];
  for (const [k, label] of [['is_out_of_focus','虚焦'],['is_shaky','抖动'],['bad_exposure','曝光差'],['has_obstruction_flaw','遮挡/穿帮'],['speech_has_ng','口播NG'],['has_privacy_leak','隐私露出']]) {
    const p = (ans[k] || {}).noul || 0;
    if (p >= 0.45) warns.push(`${label} ${Math.round(p*100)}%`);
  }
  for (const [k, label] of [['has_usable_speech','有效人声'],['has_establishing_info','背景交代'],['has_atmosphere_audio','现场氛围']]) {
    const p = (ans[k] || {}).noul || 0;
    if (p >= 0.60) goods.push(`${label} ${Math.round(p*100)}%`);
  }
  return `
    <span class="tag">${choiceLabel(item, 'subject_role')}</span>
    ${sc.detailReview ? '<span class="tag">静物保留复看</span>' : ''}
    ${item.can_slowmo ? '<span class="tag">可升格</span>' : ''}
    <span class="tag">${choiceLabel(item, 'shot_scale')}</span>
    <span class="tag">${choiceLabel(item, 'camera_motion')}</span>
    <span class="tag">${choiceLabel(item, 'lighting_env')}</span>
    ${goods.map(g => `<span class="tag good">${g}</span>`).join('')}
    ${warns.map(w => `<span class="tag warn">${w}</span>`).join('')}
  `;
}

function openPlayerAt(idx, list) {
  modalFilteredList = list;
  if (idx < 0 || idx >= modalFilteredList.length) return;
  modalIndex = idx;
  const { item, sc } = modalFilteredList[idx];
  const ans = item.answers || {};
  document.getElementById('playerModal').classList.add('open');

  const tierEl = document.getElementById('modalTier');
  tierEl.className = `tier-badge tier-${sc.tier}`;
  tierEl.textContent = `${sc.tier} · ${sc.score_100.toFixed(1)}`;
  document.getElementById('modalTitle').textContent = `${item.file}${item.segment_label ? ' [' + item.segment_label + ']' : ''} (${item.duration_sec}s · ${item.size_mb}MB)`;
  document.getElementById('modalTags').innerHTML = buildBadgesHtml(item, sc);
  document.getElementById('modalMiniBars').innerHTML = `
    <div class="mini-metric">质感<b>${(ans.visual_aesthetics||{}).score_1_5||'-'}</b></div>
    <div class="mini-metric">张力<b>${(ans.action_energy||{}).score_1_5||'-'}</b></div>
    <div class="mini-metric">钩子<b>${(ans.hook_potential||{}).score_1_5||'-'}</b></div>
    <div class="mini-metric">可用<b>${(ans.overall_usability||{}).score_1_5||'-'}</b></div>
  `;
  document.getElementById('modalScoreFormula').textContent =
    `基础分 ${sc.baseScore.toFixed(1)} + 奖励 ${sc.bonusTotal.toFixed(1)} - 扣分 ${sc.penaltyTotal.toFixed(1)} · 序号 ${idx + 1}/${modalFilteredList.length}`;
  document.getElementById('modalDetails').innerHTML = buildDetailRowsHtml(item);
  updateModalPickBtn();
  loadModalVideo(item, modalVideoMode);
}

function updateModalPickBtn() {
  if (modalIndex < 0 || !modalFilteredList[modalIndex]) return;
  const cid = modalFilteredList[modalIndex].item.clip_id;
  const btn = document.getElementById('modalPickBtn');
  const picked = selectedIds.has(cid);
  btn.textContent = picked ? '✓ 已勾选（点击取消）' : '勾选素材 (P)';
  btn.className = picked ? 'btn' : 'btn primary';
}

function loadModalVideo(item, mode) {
  modalVideoMode = mode;
  document.getElementById('modeOrigBtn').className = mode === 'orig' ? 'btn primary' : 'btn';
  document.getElementById('modeProxyBtn').className = mode === 'proxy' ? 'btn primary' : 'btn';
  const vid = document.getElementById('modalVideo');
  vid.onerror = () => {
    if (modalVideoMode === 'orig') {
      showToast('原片编码（如 10-bit HEVC）当前浏览器无法直解，已自动切换为 H.264 轻量代理播放');
      loadModalVideo(item, 'proxy');
    }
  };
  vid.src = videoUrl(item, mode);
  if (item.start_sec && mode === 'orig') {
    vid.onloadedmetadata = () => { vid.currentTime = Number(item.start_sec); vid.play().catch(()=>{}); };
  } else {
    vid.onloadedmetadata = () => { vid.play().catch(()=>{}); };
  }
}

function closePlayer() {
  const vid = document.getElementById('modalVideo');
  vid.pause();
  vid.removeAttribute('src');
  vid.load();
  document.getElementById('playerModal').classList.remove('open');
  modalIndex = -1;
}

function renderAll() {
  const { all, filtered } = getFilteredScored();
  const counts = { S: 0, A: 0, B: 0, C: 0, D: 0 };
  let totalCost = 0;
  for (const { item, sc } of all) {
    counts[sc.tier] = (counts[sc.tier] || 0) + 1;
    totalCost += Number(item.est_cost_usd || 0);
  }
  document.getElementById('headerMeta').textContent =
    `${DATA.source_dir || '暂无项目'} · 共 ${all.length} 条片段 · API 成本 $${totalCost.toFixed(5)}`;

  document.getElementById('statsRow').innerHTML = `
    <div class="stat-pill"><span class="dot" style="background:var(--tier-s)"></span>S 高光: <b>${counts.S}</b></div>
    <div class="stat-pill"><span class="dot" style="background:var(--tier-a)"></span>A 优质: <b>${counts.A}</b></div>
    <div class="stat-pill"><span class="dot" style="background:var(--tier-b)"></span>B 可用: <b>${counts.B}</b></div>
    <div class="stat-pill"><span class="dot" style="background:var(--tier-c)"></span>C 备选: <b>${counts.C}</b></div>
    <div class="stat-pill"><span class="dot" style="background:var(--tier-d)"></span>D 废片: <b>${counts.D}</b></div>
    <div class="stat-pill">当前展示: <b>${filtered.length}</b> / ${all.length}</div>
  `;

  const grid = document.getElementById('grid');
  grid.innerHTML = '';
  if (!filtered.length) {
    grid.innerHTML = `<div style="grid-column:1/-1;color:var(--muted);padding:40px;text-align:center;">暂无匹配素材。${IS_SERVER ? '点击顶部「+ 扫描新目录」开始审核。' : ''}</div>`;
  }

  filtered.forEach(({ item, sc }, idx) => {
    const ans = item.answers || {};
    const card = document.createElement('div');
    card.className = 'card' + (selectedIds.has(item.clip_id) ? ' selected' : '');
    card.innerHTML = `
      <div class="thumb-wrap" title="点击预览播放视频">
        <img src="${thumbSrc(item)}" loading="lazy" alt="${item.file}" />
        <div class="play-overlay"><div class="play-circle">▶</div></div>
        <span class="tier-badge tier-${sc.tier}">${sc.tier} · ${sc.score_100.toFixed(1)}</span>
        <span class="dur-badge">${item.segment_label ? item.segment_label + ' · ' : ''}${item.duration_sec}s</span>
        <input class="pick-box" type="checkbox" ${selectedIds.has(item.clip_id) ? 'checked' : ''} title="勾选素材" />
      </div>
      <div class="card-body">
        <div class="filename">
          <span>${item.file}</span>
          <span style="color:var(--muted);font-weight:400;font-size:11px;white-space:nowrap;">${item.size_mb}MB</span>
        </div>
        <div class="tags">${buildBadgesHtml(item, sc)}</div>
        <div class="mini-bars">
          <div class="mini-metric">质感<b>${(ans.visual_aesthetics||{}).score_1_5||'-'}</b></div>
          <div class="mini-metric">张力<b>${(ans.action_energy||{}).score_1_5||'-'}</b></div>
          <div class="mini-metric">钩子<b>${(ans.hook_potential||{}).score_1_5||'-'}</b></div>
          <div class="mini-metric">可用<b>${(ans.overall_usability||{}).score_1_5||'-'}</b></div>
        </div>
        <div class="card-footer-row">
          <span class="details-toggle">▸ 18 项明细（基础 ${sc.baseScore.toFixed(0)} + 奖 ${sc.bonusTotal.toFixed(0)} - 扣 ${sc.penaltyTotal.toFixed(0)}）</span>
          <button class="btn play-btn-sm" style="padding:3px 8px;font-size:11px;">▶ 预览</button>
        </div>
        <div class="detail-panel">${buildDetailRowsHtml(item)}</div>
      </div>
    `;
    const chk = card.querySelector('.pick-box');
    chk.onclick = (e) => {
      e.stopPropagation();
      if (selectedIds.has(item.clip_id)) selectedIds.delete(item.clip_id);
      else selectedIds.add(item.clip_id);
      renderAll();
    };
    card.querySelector('.thumb-wrap').onclick = () => openPlayerAt(idx, filtered);
    card.querySelector('.play-btn-sm').onclick = () => openPlayerAt(idx, filtered);
    const tog = card.querySelector('.details-toggle');
    const dp = card.querySelector('.detail-panel');
    tog.onclick = () => {
      const open = dp.classList.toggle('open');
      tog.textContent = (open ? '▾ 收起' : '▸ 18 项明细') + `（基础 ${sc.baseScore.toFixed(0)} + 奖 ${sc.bonusTotal.toFixed(0)} - 扣 ${sc.penaltyTotal.toFixed(0)}）`;
    };
    grid.appendChild(card);
  });
  document.getElementById('selectionInfo').innerHTML = `已勾选 <b>${selectedIds.size}</b> 条素材`;
}

document.getElementById('closePlayerBtn').onclick = closePlayer;
document.getElementById('playerModal').onclick = (e) => { if (e.target.id === 'playerModal') closePlayer(); };
document.getElementById('prevClipBtn').onclick = () => { if (modalIndex > 0) openPlayerAt(modalIndex - 1, modalFilteredList); };
document.getElementById('nextClipBtn').onclick = () => { if (modalIndex < modalFilteredList.length - 1) openPlayerAt(modalIndex + 1, modalFilteredList); };
document.getElementById('modeOrigBtn').onclick = () => { if (modalIndex >= 0) loadModalVideo(modalFilteredList[modalIndex].item, 'orig'); };
document.getElementById('modeProxyBtn').onclick = () => { if (modalIndex >= 0) loadModalVideo(modalFilteredList[modalIndex].item, 'proxy'); };
document.getElementById('modalPickBtn').onclick = () => {
  if (modalIndex < 0) return;
  const cid = modalFilteredList[modalIndex].item.clip_id;
  if (selectedIds.has(cid)) selectedIds.delete(cid); else selectedIds.add(cid);
  updateModalPickBtn();
  renderAll();
};
document.addEventListener('keydown', (e) => {
  if (!document.getElementById('playerModal').classList.contains('open')) return;
  if (e.key === 'Escape') closePlayer();
  else if (e.key === 'ArrowLeft' && modalIndex > 0) { e.preventDefault(); openPlayerAt(modalIndex - 1, modalFilteredList); }
  else if (e.key === 'ArrowRight' && modalIndex < modalFilteredList.length - 1) { e.preventDefault(); openPlayerAt(modalIndex + 1, modalFilteredList); }
  else if (e.key === ' ' && e.target.tagName !== 'BUTTON') {
    e.preventDefault();
    const v = document.getElementById('modalVideo');
    if (v.paused) v.play().catch(()=>{}); else v.pause();
  } else if (e.key.toLowerCase() === 'p') {
    document.getElementById('modalPickBtn').click();
  }
});

async function refreshRunsList(autoSelect) {
  if (!IS_SERVER) return;
  const resp = await fetch('/api/runs');
  const list = await resp.json();
  const sel = document.getElementById('runSelect');
  sel.innerHTML = '';
  if (!list.length) {
    sel.innerHTML = '<option value="">（尚无已扫描项目）</option>';
    return;
  }
  for (const r of list) {
    const opt = document.createElement('option');
    opt.value = r.name;
    opt.textContent = `${r.name} (${r.clip_count}条)`;
    if (r.name === (autoSelect || currentRunName)) opt.selected = true;
    sel.appendChild(opt);
  }
  if (!currentRunName && list.length) await switchRun(list[0].name);
}

async function switchRun(name) {
  if (!IS_SERVER || !name) return;
  const resp = await fetch(`/api/run?name=${encodeURIComponent(name)}`);
  if (!resp.ok) return showToast('加载项目失败');
  DATA = await resp.json();
  currentRunName = name;
  RUBRIC = DATA.rubric;
  QMETA = RUBRIC.questions;
  selectedIds.clear();
  populateFilters();
  loadPreset(DATA.default_preset || activePreset);
  const sel = document.getElementById('runSelect');
  if (sel.value !== name) sel.value = name;
}

let lastJobDoneCount = -1;
async function pollJobs() {
  if (!IS_SERVER) return;
  try {
    const resp = await fetch('/api/jobs');
    const jobs = await resp.json();
    const active = jobs.find(j => j.status === 'running') || jobs[0];
    const banner = document.getElementById('jobBanner');
    if (active && active.status === 'running') {
      banner.classList.add('active');
      const pct = active.total > 0 ? Math.round((active.done / active.total) * 100) : 0;
      document.getElementById('jobText').textContent =
        `正在审核 [${active.run_name}]：${active.done}/${active.total} (${pct}%) · 失败 ${active.failed} · ${active.last_file || '准备中...'}`;
      document.getElementById('jobBar').style.width = pct + '%';
      if (active.done !== lastJobDoneCount && active.done > 0) {
        lastJobDoneCount = active.done;
        await refreshRunsList(active.run_name);
        if (currentRunName === active.run_name || !currentRunName) await switchRun(active.run_name);
      }
    } else if (banner.classList.contains('active') && active) {
      banner.classList.remove('active');
      showToast(`项目 [${active.run_name}] 审核完成 (${active.done} 条)`);
      await refreshRunsList(active.run_name);
      await switchRun(active.run_name);
    }
  } catch (_) {}
}

if (IS_SERVER) {
  document.getElementById('serverControls').classList.add('active');
  document.getElementById('runSelect').onchange = (e) => switchRun(e.target.value);
  document.getElementById('refreshRunBtn').onclick = async () => { await refreshRunsList(currentRunName); if (currentRunName) await switchRun(currentRunName); showToast('已刷新'); };
  document.getElementById('openScanModalBtn').onclick = () => document.getElementById('scanModal').classList.add('open');
  document.getElementById('cancelScanBtn').onclick = () => document.getElementById('scanModal').classList.remove('open');
  document.getElementById('scanModal').onclick = (e) => { if (e.target.id === 'scanModal') document.getElementById('scanModal').classList.remove('open'); };
  document.getElementById('pickFolderBtn').onclick = async () => {
    const r = await fetch('/api/pick-folder', { method: 'POST' });
    const d = await r.json();
    if (d.ok && d.path) document.getElementById('scanDirInput').value = d.path;
    else if (d.error) showToast(d.error);
  };
  document.getElementById('startScanBtn').onclick = async () => {
    const dir = document.getElementById('scanDirInput').value.trim();
    if (!dir) return showToast('请先填写或选择本地文件夹路径');
    const body = {
      dir,
      run_name: document.getElementById('scanNameInput').value.trim(),
      preset: document.getElementById('scanPresetSelect').value,
      workers: Number(document.getElementById('scanWorkersSelect').value || 6),
    };
    const r = await fetch('/api/scan', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify(body) });
    const d = await r.json();
    if (!d.ok) return showToast(d.error || '启动失败');
    document.getElementById('scanModal').classList.remove('open');
    currentRunName = d.run_name;
    lastJobDoneCount = -1;
    showToast(`已启动审核任务：${d.run_name}`);
    pollJobs();
  };
  refreshRunsList(currentRunName);
  setInterval(pollJobs, 2000);
}

function getSelectedItems() {
  const { all } = getFilteredScored();
  return all.filter(({ item }) => selectedIds.has(item.clip_id));
}
document.getElementById('resetPresetBtn').onclick = () => { loadPreset(activePreset); showToast('已重置当前预设权重'); };
document.getElementById('exportPresetBtn').onclick = async () => {
  const obj = { [activePreset + '_custom']: { name_zh: RUBRIC.presets[activePreset].name_zh + '（自定义）', weights: workingWeights, bonuses: workingBonuses, penalties: workingPenalties } };
  await navigator.clipboard.writeText(JSON.stringify(obj, null, 2));
  showToast('已复制自定义预设 JSON 到剪贴板');
};
document.getElementById('selectTopBtn').onclick = () => {
  const { filtered } = getFilteredScored();
  for (const { item, sc } of filtered) if (sc.tier === 'S' || sc.tier === 'A') selectedIds.add(item.clip_id);
  renderAll();
};
document.getElementById('clearSelectBtn').onclick = () => { selectedIds.clear(); renderAll(); };
document.getElementById('exportUpdatesBtn').onclick = () => {
  const { all } = getFilteredScored();
  const updates = all.map(({ item, sc }) => {
    const picked = selectedIds.size > 0 ? selectedIds.has(item.clip_id) : (sc.tier !== 'D');
    const qMap = { S: 5, A: 4, B: 3, C: 2, D: 1 };
    return {
      id: item.catalog_id || item.file,
      file: item.file,
      quality: qMap[sc.tier] || 3,
      exclude: !picked,
      exclude_reason: picked ? '' : (sc.vetoReasons.length ? sc.vetoReasons.join('; ') : `tier_${sc.tier}_unselected`)
    };
  });
  const blob = new Blob([JSON.stringify(updates, null, 2)], { type: 'application/json;charset=utf-8;' });
  const a = document.createElement('a'); a.href = URL.createObjectURL(blob); a.download = `catalog_updates_${activePreset}.json`; a.click();
  showToast('已导出 catalog_updates.json');
};
document.getElementById('copyPathsBtn').onclick = async () => {
  const list = getSelectedItems();
  if (!list.length) return showToast('请先勾选素材');
  const uniquePaths = [...new Set(list.map(x => x.item.abs_path))];
  await navigator.clipboard.writeText(uniquePaths.join('\n'));
  showToast(`已复制 ${uniquePaths.length} 个原片绝对路径`);
};
document.getElementById('copySymlinkBtn').onclick = async () => {
  const list = getSelectedItems();
  if (!list.length) return showToast('请先勾选素材');
  const uniquePaths = [...new Set(list.map(x => x.item.abs_path))];
  const targetDir = '~/Desktop/精选素材_导入剪映';
  const lines = [`mkdir -p ${targetDir}`];
  uniquePaths.forEach((p, idx) => {
    const safeName = `${String(idx + 1).padStart(3, '0')}_` + p.split('/').slice(-2).join('_');
    lines.push(`ln -sf "${p}" "${targetDir}/${safeName}"`);
  });
  await navigator.clipboard.writeText(lines.join('\n'));
  showToast(`已复制 ${uniquePaths.length} 条软链命令`);
};
document.getElementById('exportCsvBtn').onclick = () => {
  const { filtered } = getFilteredScored();
  const header = ['tier','score_100','file','segment','duration_sec','subject_role','shot_scale','camera_motion','abs_path'];
  const rows = [header.join(',')];
  for (const { item, sc } of filtered) {
    rows.push([
      sc.tier, sc.score_100, `"${item.file}"`, `"${item.segment_label}"`, item.duration_sec,
      `"${choiceLabel(item,'subject_role')}"`, `"${choiceLabel(item,'shot_scale')}"`, `"${choiceLabel(item,'camera_motion')}"`,
      `"${item.abs_path}"`
    ].join(','));
  }
  const blob = new Blob(['\ufeff' + rows.join('\n')], { type: 'text/csv;charset=utf-8;' });
  const a = document.createElement('a'); a.href = URL.createObjectURL(blob); a.download = `selected_${activePreset}.csv`; a.click();
};

for (const id of ['tierFilter','roleFilter','scaleFilter','motionFilter','sortBy','onlySelected']) {
  document.getElementById(id).onchange = renderAll;
}
document.getElementById('searchInput').oninput = renderAll;

populateFilters();
loadPreset(activePreset);
</script>
</body>
</html>"""

def find_binary(name: str) -> str:
    import shutil

    found = shutil.which(name)
    if found:
        return found
    if IS_MAC:
        fallback = Path(f"/Applications/VideoFusion-macOS.app/Contents/Resources/{name}")
        if fallback.exists():
            return str(fallback)
    raise RuntimeError(f"Required media binary '{name}' not found in PATH.")


def _fps_value(value: Any) -> float:
    try:
        parts = str(value).split("/", 1)
        rate = float(parts[0]) / float(parts[1]) if len(parts) == 2 else float(parts[0])
        return rate if math.isfinite(rate) and rate > 0 else 0.0
    except (ValueError, ZeroDivisionError):
        return 0.0


def slowmo_hint(src_fps: Any, timeline_fps: Any = 30) -> dict[str, Any]:
    rate = _fps_value(src_fps)
    target = _fps_value(timeline_fps)
    # 29.97 is the NTSC equivalent of a 30fps timeline.
    eligible = rate >= 48 and (abs(target - 25) < 0.05 or abs(target - 30) < 0.05)
    return {
        "src_fps": round(rate, 3) or None,
        "timeline_fps": target,
        "can_slowmo": eligible,
        # Leave enough source frames to avoid frame repeats at 30fps.
        "suggested_slowmo_speed": math.ceil(max(0.60, target / rate) * 1000) / 1000 if eligible else None,
    }


def probe_video_meta(path: Path, ffprobe_bin: str) -> dict[str, Any]:
    try:
        out = subprocess.check_output(
            [
                ffprobe_bin,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height,avg_frame_rate,r_frame_rate:format=duration",
                "-of",
                "json",
                str(path),
            ],
            stderr=subprocess.DEVNULL,
            timeout=10,
        )
        info = json.loads(out)
        dur = float(info.get("format", {}).get("duration", 0.0))
        st = info.get("streams", [{}])[0]
        return {
            "duration_sec": round(dur, 2),
            "width": int(st.get("width", 0) or 0),
            "height": int(st.get("height", 0) or 0),
            "src_fps": _fps_value(st.get("avg_frame_rate")) or _fps_value(st.get("r_frame_rate")),
            "size_mb": round(path.stat().st_size / (1024 * 1024), 2),
        }
    except Exception:
        return {
            "duration_sec": 0.0,
            "width": 0,
            "height": 0,
            "src_fps": 0.0,
            "size_mb": round(path.stat().st_size / (1024 * 1024), 2),
        }


def build_catalog_updates(
    items: list[dict[str, Any]],
    rubric: dict[str, Any],
    preset_name: str,
    auto_exclude_d: bool = True,
) -> list[dict[str, Any]]:
    """Build standard updates.json compatible with jianying-auto `catalog_tools.py annotate --updates`."""
    grouped: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = {}
    for it in items:
        sc = compute_preset_score(it, rubric, preset_name)
        key = it.get("catalog_id") or it["abs_path"]
        grouped.setdefault(key, []).append((it, sc))

    updates: list[dict[str, Any]] = []
    for _, pairs in grouped.items():
        pairs.sort(key=lambda pair: -pair[1]["score_100"])
        best_it, best_sc = pairs[0]
        ans = best_it.get("answers") or {}
        tier = best_sc["tier"]
        u: dict[str, Any] = {
            "id": best_it.get("catalog_id") or Path(best_it["file"]).name,
            "file": Path(best_it["file"]).name,
            "shot_type": map_to_catalog_shot_type(ans),
            "quality": TIER_TO_QUALITY.get(tier, 3),
            "tags": extract_decision_tags(ans, rubric, tier),
        }
        if auto_exclude_d and tier == "D":
            u["exclude"] = True
            u["exclude_reason"] = "; ".join(best_sc["veto_reasons"] or [f"decision_tier_D({best_sc['score_100']})"])
        if best_it.get("can_slowmo"):
            u["tags"].append("可升格")
        if best_sc["detail_review"]:
            u["tags"].append("静物保留复看")
        updates.append(u)
    return updates


def fmt_tc(sec: float) -> str:
    total = max(0, int(round(sec)))
    m, s = divmod(total, 60)
    h, m = divmod(m, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def resolve_api_key(explicit_key: str | None = None) -> str | None:
    """Resolve Gemini API key without logging or exposing secrets. Returns None if unavailable."""
    if explicit_key and explicit_key.strip():
        return explicit_key.strip()
    for env_name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        val = os.environ.get(env_name, "").strip()
        if val:
            return val
    if IS_MAC:
        try:
            out = subprocess.check_output(
                ["security", "find-generic-password", "-s", "gemini-api", "-a", "api-key", "-w"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=5,
            ).strip()
            if out.startswith("go-keyring-base64:"):
                out = base64.b64decode(out.split(":", 1)[1]).decode("utf-8").strip()
            if out:
                return out
        except Exception:
            pass
    # Fallback: ~/.config/gemini-api/config.yaml if key stored in plain yaml
    cfg = Path.home() / ".config" / "gemini-api" / "config.yaml"
    if cfg.exists():
        try:
            for line in cfg.read_text(encoding="utf-8", errors="ignore").splitlines():
                s = line.strip()
                if s.startswith("api_key:") or s.startswith("api-key:"):
                    val = s.split(":", 1)[1].strip().strip("\"'")
                    if val and not val.startswith("["):
                        return val
        except Exception:
            pass
    return None


def load_rubric(rubric_path: Path | str | None = None, addon_path: Path | str | None = None) -> dict[str, Any]:
    rubric = json.loads(Path(rubric_path).expanduser().resolve().read_text(encoding="utf-8-sig")) if rubric_path else json.loads(DEFAULT_RUBRIC_JSON)
    if addon_path:
        ap = Path(addon_path).expanduser().resolve()
        addon = json.loads(ap.read_text(encoding="utf-8-sig"))
        if isinstance(addon.get("questions"), dict):
            rubric["questions"].update(addon["questions"])
        if isinstance(addon.get("presets"), dict):
            rubric["presets"].update(addon["presets"])
    return rubric


def build_api_questions(rubric: dict[str, Any]) -> dict[str, dict[str, Any]]:
    api_qs: dict[str, dict[str, Any]] = {}
    for qid, spec in rubric["questions"].items():
        q: dict[str, Any] = {
            "type": spec["type"],
            "instructions": spec["instructions"],
        }
        if "criteria" in spec:
            q["criteria"] = spec["criteria"]
        api_qs[qid] = q
    return api_qs


def stretch_score_1_5(score_1_5: float, rubric: dict[str, Any]) -> float:
    st = rubric.get("score_stretch") or {"min_1_5": 1.6, "max_1_5": 4.0}
    lo = float(st.get("min_1_5", 1.6))
    hi = float(st.get("max_1_5", 4.0))
    if hi <= lo:
        return max(0.0, min(1.0, (score_1_5 - 1.0) / 4.0))
    return max(0.0, min(1.0, (score_1_5 - lo) / (hi - lo)))


def normalize_rest_answers(raw_answers: dict[str, Any], questions_meta: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for qid, spec in questions_meta.items():
        ans = raw_answers.get(qid)
        if not isinstance(ans, dict):
            continue
        qtype = spec["type"]
        if qtype == "noul":
            out[qid] = {
                "type": "noul",
                "noul": round(float(ans.get("noul", 0.0) or 0.0), 4),
                "confidence": round(float(ans.get("confidence", 0.0) or 0.0), 4),
            }
        elif qtype == "choice":
            probs = ans.get("probabilities") or {}
            out[qid] = {
                "type": "choice",
                "choice": str(ans.get("choice", "") or ""),
                "confidence": round(float(ans.get("confidence", 0.0) or 0.0), 4),
                "probabilities": {str(k): round(float(v), 4) for k, v in probs.items()},
            }
        elif qtype == "score":
            probs = ans.get("probabilities") or {}
            raw_score = float(ans.get("score", 0.0) or 0.0)
            n_levels = max(2, len(spec.get("criteria", [])) or 5)
            norm = raw_score / (n_levels - 1)
            out[qid] = {
                "type": "score",
                "score": round(raw_score, 4),
                "score_1_5": round(1.0 + norm * 4.0, 2),
                "norm": round(norm, 4),
                "confidence": round(float(ans.get("confidence", 0.0) or 0.0), 4),
                "probabilities": {str(k): round(float(v), 4) for k, v in probs.items()},
            }
    return out


DETAIL_TAG_PATTERN = r"静物|细节特写|教材|书本|手作|屏幕|book|textbook|handcraft|screen"


def _intentional_detail(item: dict[str, Any], answers: dict[str, Any], preset_name: str) -> tuple[bool, bool]:
    if preset_name not in ("qc_cleanup", "broll_clean"):
        return False, False
    role = (answers.get("subject_role") or {}).get("choice", "")
    tags = " ".join(str(t) for t in (item.get("tags") or []))
    screen = role == "text_signage" or bool(re.search(r"屏幕|screen", tags, re.I))
    detail = role == "object_detail" or screen or bool(re.search(DETAIL_TAG_PATTERN, tags, re.I))
    return detail and role != "unusable_misc", screen and role != "unusable_misc"


def _detail_needs_review(answers: dict[str, Any], duration: float) -> bool:
    # Retain plausible low-motion inserts as C/manual review, but never rescue serious technical defects.
    limits = {"is_accidental_dead": .66, "is_out_of_focus": .60, "is_shaky": .65,
              "bad_exposure": .70, "has_obstruction_flaw": .65, "has_privacy_leak": .55}
    return (duration >= 2 and float((answers.get("visual_aesthetics") or {}).get("score_1_5", 0)) >= 2.4
            and all(q in answers and float(answers[q].get("noul", 1)) < limit for q, limit in limits.items()))


def compute_preset_score(item: dict[str, Any], rubric: dict[str, Any], preset_name: str) -> dict[str, Any]:
    """Deterministic v1.1 local scoring (stretched score range + duration rules + hard veto)."""
    preset = rubric["presets"][preset_name]
    answers = item.get("answers") or {}
    weights: dict[str, float] = preset.get("weights", {})
    bonuses: dict[str, dict[str, float]] = preset.get("bonuses", {})
    penalties: dict[str, float] = preset.get("penalties", {})
    hard_veto: dict[str, float] = rubric.get("hard_veto", {})
    thresholds: dict[str, float] = rubric.get("tier_thresholds", {"S": 74, "A": 58, "B": 42, "C": 26})

    w_sum = sum(max(0.0, float(w)) for w in weights.values())
    pos_raw = 0.0
    for qid, w in weights.items():
        wf = max(0.0, float(w))
        if wf == 0 or qid not in answers:
            continue
        ans = answers[qid]
        if ans["type"] == "score":
            val = stretch_score_1_5(float(ans.get("score_1_5", 1.0)), rubric)
        elif ans["type"] == "noul":
            val = float(ans.get("noul", 0.0))
        else:
            val = 0.0
        pos_raw += wf * val
    base_score = (pos_raw / w_sum * 100.0) if w_sum > 0 else 50.0

    bonus_total = 0.0
    for qid, cmap in bonuses.items():
        ans = answers.get(qid)
        if ans and ans["type"] == "choice":
            bonus_total += float(cmap.get(ans["choice"], 0.0))

    detail, screen = _intentional_detail(item, answers, preset_name)
    penalty_total = 0.0
    for qid, pw in penalties.items():
        pwf = float(pw)
        if pwf <= 0 or qid not in answers:
            continue
        prob = float(answers[qid].get("noul", 0.0))
        onset = 0.40 if screen and qid == "bad_exposure" else 0.25
        if detail and qid == "is_accidental_dead":
            pwf *= 0.2
        if prob > onset:
            penalty_total += pwf * ((prob - onset) / (1 - onset))

    dur_rules = rubric.get("duration_rules") or {}
    dur = float(item.get("duration_sec") or 0.0)
    if dur > 0 and dur_rules.get("very_short_sec") and dur < float(dur_rules["very_short_sec"]):
        penalty_total += float(dur_rules.get("very_short_penalty", 0.0))
    elif dur > 0 and dur_rules.get("short_sec") and dur < float(dur_rules["short_sec"]):
        penalty_total += float(dur_rules.get("short_penalty", 0.0))

    final_score = max(0.0, min(100.0, round(base_score + bonus_total - penalty_total, 1)))

    veto_reasons: list[str] = []
    for qid, thresh in hard_veto.items():
        ans = answers.get(qid)
        if ans and ans["type"] == "noul" and float(ans["noul"]) >= float(thresh):
            label = rubric["questions"].get(qid, {}).get("label_zh", qid)
            veto_reasons.append(f"{label}({ans['noul']:.2f})")

    review_detail = not veto_reasons and detail and final_score < thresholds["C"] and _detail_needs_review(answers, dur)
    if review_detail:
        final_score = thresholds["C"]
    if veto_reasons:
        tier = "D"
        final_score = min(final_score, 24.0)
    elif final_score >= thresholds["S"]:
        tier = "S"
    elif final_score >= thresholds["A"]:
        tier = "A"
    elif final_score >= thresholds["B"]:
        tier = "B"
    elif final_score >= thresholds["C"]:
        tier = "C"
    else:
        tier = "D"

    return {
        "preset": preset_name,
        "score_100": final_score,
        "tier": tier,
        "base_score": round(base_score, 1),
        "bonus": round(bonus_total, 1),
        "penalty": round(penalty_total, 1),
        "veto_reasons": veto_reasons,
        "detail_review": review_detail,
    }


def map_to_catalog_shot_type(answers: dict[str, Any]) -> str:
    role = (answers.get("subject_role") or {}).get("choice", "")
    scale = (answers.get("shot_scale") or {}).get("choice", "")
    if role == "talking_head":
        return "采访"
    if scale == "extreme_wide_aerial":
        return "航拍"
    if scale in ("extreme_closeup", "closeup"):
        return "特写"
    if role == "environment_broll":
        return "空镜"
    if scale == "medium":
        return "中景"
    if scale == "wide":
        return "全景"
    if scale == "mixed_zoom":
        return "变焦"
    return "未分类"


def extract_decision_tags(answers: dict[str, Any], rubric: dict[str, Any], tier: str) -> list[str]:
    qmeta = rubric["questions"]
    tags: list[str] = [f"tier:{tier}"]
    for qid in ("shot_scale", "camera_motion", "subject_role", "lighting_env"):
        a = answers.get(qid)
        if a and a.get("type") == "choice":
            zh = (qmeta.get(qid, {}).get("labels_zh") or {}).get(a["choice"], a["choice"])
            if zh and zh not in tags:
                tags.append(zh)
    signal_map = (
        ("has_usable_speech", 0.60, "有效人声"),
        ("has_establishing_info", 0.60, "背景交代"),
        ("has_atmosphere_audio", 0.60, "现场氛围音"),
        ("speech_has_ng", 0.55, "口播NG"),
        ("has_privacy_leak", 0.55, "隐私注意"),
    )
    for qid, thresh, label in signal_map:
        a = answers.get(qid)
        if a and float(a.get("noul", 0.0)) >= thresh and label not in tags:
            tags.append(label)
    return tags


def _http_json_request(
    url: str,
    api_key: str,
    payload: dict[str, Any] | None = None,
    method: str = "POST",
    timeout: int = 120,
    max_retries: int = 4,
) -> dict[str, Any]:
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"x-goog-api-key": api_key}
    if body is not None:
        headers["Content-Type"] = "application/json"

    last_err: Exception | None = None
    for attempt in range(max_retries):
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="ignore")[:500]
            except Exception:
                pass
            if exc.code in (408, 429, 500, 502, 503, 504) and attempt < max_retries - 1:
                time.sleep(min(15.0, 1.5 * (2 ** attempt)))
                last_err = RuntimeError(f"HTTP {exc.code}: {err_body}")
                continue
            raise RuntimeError(f"Gemini Decisions API HTTP {exc.code}: {err_body}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            last_err = exc
            if attempt < max_retries - 1:
                time.sleep(min(15.0, 1.5 * (2 ** attempt)))
                continue
            raise RuntimeError(f"Gemini Decisions API network error: {exc}") from exc
    raise RuntimeError(f"Gemini Decisions API failed after retries: {last_err}")


def _upload_via_files_api(file_path: Path, api_key: str, mime_type: str = "video/mp4") -> tuple[str, str]:
    """Zero-dep resumable upload to Gemini Files API; returns (file_name, file_uri)."""
    file_bytes = file_path.read_bytes()
    start_meta = json.dumps({"file": {"display_name": file_path.name}}).encode("utf-8")
    start_req = urllib.request.Request(
        FILES_UPLOAD_ENDPOINT,
        data=start_meta,
        headers={
            "x-goog-api-key": api_key,
            "X-Goog-Upload-Protocol": "resumable",
            "X-Goog-Upload-Command": "start",
            "X-Goog-Upload-Header-Content-Length": str(len(file_bytes)),
            "X-Goog-Upload-Header-Content-Type": mime_type,
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(start_req, timeout=60) as resp:
        upload_url = resp.headers.get("X-Goog-Upload-URL") or resp.headers.get("x-goog-upload-url")
    if not upload_url:
        raise RuntimeError("Files API did not return X-Goog-Upload-URL")

    up_req = urllib.request.Request(
        upload_url,
        data=file_bytes,
        headers={
            "Content-Length": str(len(file_bytes)),
            "X-Goog-Upload-Offset": "0",
            "X-Goog-Upload-Command": "upload, finalize",
        },
        method="POST",
    )
    with urllib.request.urlopen(up_req, timeout=300) as resp:
        info = json.loads(resp.read().decode("utf-8"))
    file_obj = info.get("file", info)
    fname = file_obj["name"]
    furi = file_obj["uri"]
    state = str(file_obj.get("state", ""))
    for _ in range(90):
        if state == "ACTIVE":
            return fname, furi
        if state == "FAILED":
            raise RuntimeError(f"Uploaded file processing failed: {fname}")
        time.sleep(1.5)
        st = _http_json_request(f"{FILES_BASE_ENDPOINT}/{fname}", api_key=api_key, payload=None, method="GET")
        state = str(st.get("state", ""))
        furi = st.get("uri", furi)
    raise RuntimeError(f"Timed out waiting for file ACTIVE state: {fname}")


def _delete_uploaded_file(file_name: str, api_key: str) -> None:
    try:
        _http_json_request(f"{FILES_BASE_ENDPOINT}/{file_name}", api_key=api_key, payload=None, method="DELETE", max_retries=1)
    except Exception:
        pass


def build_proxy_and_thumb(
    src: Path,
    cache_dir: Path,
    thumb_dir: Path,
    clip_id: str,
    ffmpeg_bin: str,
    ffprobe_bin: str,
    start_sec: float | None = None,
    seg_dur: float | None = None,
    max_height: int = 480,
    fps: float = 2.0,
    low_spec: bool = False,
    ffmpeg_threads: int = 0,
    ffmpeg_sem: threading.Semaphore | None = None,
) -> tuple[Path, Path, float]:
    cache_dir.mkdir(parents=True, exist_ok=True)
    thumb_dir.mkdir(parents=True, exist_ok=True)
    seg_tag = (start_sec, seg_dur)
    mode_tag = "lite" if low_spec else "std"
    key = hashlib.sha256(json.dumps(
        (_source_version(src), seg_tag, max_height, fps, mode_tag),
        ensure_ascii=False, allow_nan=False,
    ).encode("utf-8")).hexdigest()[:24]
    proxy_path = cache_dir / f"{src.stem}_{key}.mp4"
    thumb_name = f"{key}_{src.stem}.jpg"
    thumb_path = thumb_dir / thumb_name

    t0 = time.perf_counter()
    if not (proxy_path.exists() and proxy_path.stat().st_size > 0):
        vf = f"fps={fps},scale=-2:'min({max_height},ih)'"
        base_cmd = [ffmpeg_bin, "-y", "-v", "error"]
        if start_sec is not None:
            base_cmd += ["-ss", f"{start_sec:.2f}"]
        base_cmd += ["-i", str(src)]
        if seg_dur is not None:
            base_cmd += ["-t", f"{seg_dur:.2f}"]

        tmp_proxy = proxy_path.with_suffix(".tmp.mp4")
        thr_args = ["-threads", str(ffmpeg_threads)] if ffmpeg_threads > 0 else []
        audio_tail = thr_args + ["-c:a", "aac", "-ac", "1", "-ar", "16000", "-b:a", "32k", "-movflags", "+faststart", str(tmp_proxy)]
        x264_preset = "ultrafast" if low_spec else "veryfast"
        x264_crf = "32" if low_spec else "28"
        enc_attempts: list[list[str]] = []
        if IS_MAC:
            hw_base = [ffmpeg_bin, "-y", "-v", "error", "-hwaccel", "videotoolbox"]
            if start_sec is not None:
                hw_base += ["-ss", f"{start_sec:.2f}"]
            hw_base += ["-i", str(src)]
            if seg_dur is not None:
                hw_base += ["-t", f"{seg_dur:.2f}"]
            vt_bitrate = "380k" if low_spec else "550k"
            enc_attempts.append(hw_base + ["-vf", vf, "-c:v", "h264_videotoolbox", "-b:v", vt_bitrate, "-pix_fmt", "yuv420p"] + audio_tail)
            enc_attempts.append(base_cmd + ["-vf", vf, "-c:v", "h264_videotoolbox", "-b:v", vt_bitrate, "-pix_fmt", "yuv420p"] + audio_tail)
        elif IS_WIN:
            win_accels = _detect_win_hwaccels(ffmpeg_bin)
            for accel in ("d3d11va", "dxva2", "qsv", "cuda"):
                if accel in win_accels:
                    hw_base = [ffmpeg_bin, "-y", "-v", "error", "-hwaccel", accel]
                    if start_sec is not None:
                        hw_base += ["-ss", f"{start_sec:.2f}"]
                    hw_base += ["-i", str(src)]
                    if seg_dur is not None:
                        hw_base += ["-t", f"{seg_dur:.2f}"]
                    enc_attempts.append(
                        hw_base + ["-vf", vf, "-c:v", "libx264", "-preset", x264_preset, "-crf", x264_crf, "-pix_fmt", "yuv420p"] + audio_tail
                    )
                    break
        enc_attempts.append(base_cmd + ["-vf", vf, "-c:v", "libx264", "-preset", x264_preset, "-crf", x264_crf, "-pix_fmt", "yuv420p"] + audio_tail)

        last_err = ""
        ok = False
        sem = ffmpeg_sem or _FFMPEG_SEM
        sub_kwargs = _ffmpeg_subprocess_kwargs(low_spec)
        with sem:
            for cmd in enc_attempts:
                if tmp_proxy.exists():
                    try:
                        tmp_proxy.unlink()
                    except OSError:
                        pass
                proc = subprocess.run(cmd, capture_output=True, text=True, **sub_kwargs)
                if proc.returncode == 0 and tmp_proxy.exists() and tmp_proxy.stat().st_size > 0:
                    os.replace(tmp_proxy, proxy_path)
                    ok = True
                    break
                last_err = proc.stderr.strip()[:300]
            if not ok and tmp_proxy.exists():
                try:
                    tmp_proxy.unlink()
                except OSError:
                    pass
        if not ok:
            raise RuntimeError(f"ffmpeg proxy failed for {src.name}: {last_err}")

    if not (thumb_path.exists() and thumb_path.stat().st_size > 0):
        mid = 0.5
        try:
            out = subprocess.check_output(
                [ffprobe_bin, "-v", "error", "-show_entries", "format=duration", "-of", "json", str(proxy_path)],
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
            dur = float(json.loads(out).get("format", {}).get("duration", 1.0))
            mid = max(0.2, dur * 0.5)
        except Exception:
            pass
        subprocess.run(
            [
                ffmpeg_bin,
                "-y",
                "-v",
                "error",
                "-ss",
                f"{mid:.2f}",
                "-i",
                str(proxy_path),
                "-frames:v",
                "1",
                "-vf",
                "scale=480:-2",
                "-q:v",
                "4",
                str(thumb_path),
            ],
            capture_output=True,
            text=True,
        )

    return proxy_path, thumb_path, round(time.perf_counter() - t0, 2)


def _source_version(src: Path) -> tuple:
    """Identify this exact local file version, including replace-in-place."""
    real = src.resolve(strict=True)
    st = real.stat()
    return str(real), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _resume_tasks(
    tasks: list[dict[str, Any]], raw_path: Path, rubric: dict[str, Any],
    api_questions: dict[str, Any], *, resolution: str, fps: float, max_height: int,
    low_spec: bool, allow_resume: bool = True,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Share the same cache rule between the CLI and the WebUI, fail closed for old unsigned rows."""
    existing = {}
    if allow_resume and raw_path.is_file():
        try:
            payload = json.loads(raw_path.read_text(encoding="utf-8-sig"))
            existing = {row["score_input_signature"]: row for row in payload.get("items", [])
                        if isinstance(row, dict) and isinstance(row.get("score_input_signature"), str)
                        and isinstance(row.get("answers"), dict) and row["answers"]}
        except (OSError, ValueError, AttributeError, TypeError):
            existing = {}
    query = {
        "version": 1, "endpoint": DECISIONS_ENDPOINT, "model": rubric.get("model", "gemini-decision-1"),
        "questions": api_questions, "question_schema": rubric.get("questions", {}),
        "resolution": resolution, "proxy_fps": fps, "height": max_height, "lite": low_spec,
    }
    pending, cached = [], []
    versions = {}
    for task in tasks:
        key = task["abs_path"]
        if key not in versions:
            versions[key] = _source_version(Path(key))
        source = versions[key]
        payload = {
            "source": source, "start": task.get("start_sec"), "end": task.get("end_sec"),
            "segment_duration": task.get("seg_dur"), "query": query,
        }
        signature = hashlib.sha256(json.dumps(
            payload, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"),
        ).encode("utf-8")).hexdigest()
        candidate = existing.get(signature)
        if candidate is None:
            pending.append({**task, "score_input_signature": signature, "_source_version": source})
            continue
        cached.append({
            **candidate,
            "clip_id": task["clip_id"],
            "catalog_id": task.get("catalog_id", ""),
            "file": task["rel_path"],
            "abs_path": task["abs_path"],
            "segment_label": task["segment_label"],
            "tags": task.get("tags") or [],
            **slowmo_hint(task.get("src_fps"), task.get("timeline_fps", 30)),
        })
    return pending, cached


def evaluate_task(
    task: dict[str, Any],
    api_key: str,
    api_questions: dict[str, dict[str, Any]],
    rubric: dict[str, Any],
    cache_dir: Path,
    thumb_dir: Path,
    ffmpeg_bin: str,
    ffprobe_bin: str,
    resolution: str = "low",
    fps: float = 2.0,
    max_height: int = 480,
    low_spec: bool = False,
    ffmpeg_threads: int = 0,
    ffmpeg_sem: threading.Semaphore | None = None,
) -> dict[str, Any]:
    src = Path(task["abs_path"])
    version = task.get("_source_version")
    if version is not None and _source_version(src) != version:
        raise RuntimeError(f"Source changed after scoring was planned; retry: {src.name}")
    proxy_path, thumb_path, proxy_sec = build_proxy_and_thumb(
        src=src,
        cache_dir=cache_dir,
        thumb_dir=thumb_dir,
        clip_id=task["clip_id"],
        ffmpeg_bin=ffmpeg_bin,
        ffprobe_bin=ffprobe_bin,
        start_sec=task["start_sec"],
        seg_dur=task["seg_dur"],
        max_height=max_height,
        fps=fps,
        low_spec=low_spec,
        ffmpeg_threads=ffmpeg_threads,
        ffmpeg_sem=ffmpeg_sem,
    )
    if version is not None and _source_version(src) != version:
        raise RuntimeError(f"Source changed while generating the proxy; retry: {src.name}")
    proxy_mb = round(proxy_path.stat().st_size / (1024 * 1024), 2)
    t0 = time.perf_counter()
    uploaded_name: str | None = None
    try:
        if proxy_mb <= 40.0:
            b64 = base64.b64encode(proxy_path.read_bytes()).decode("ascii")
            video_block: dict[str, Any] = {
                "type": "video",
                "data": b64,
                "mime_type": "video/mp4",
                "resolution": resolution,
            }
            transport = "inline"
        else:
            uploaded_name, file_uri = _upload_via_files_api(proxy_path, api_key=api_key)
            video_block = {
                "type": "video",
                "uri": file_uri,
                "mime_type": "video/mp4",
                "resolution": resolution,
            }
            transport = "files_api"

        resp = _http_json_request(
            DECISIONS_ENDPOINT,
            api_key=api_key,
            payload={
                "model": rubric.get("model", "gemini-decision-1"),
                "input": [video_block],
                "questions": api_questions,
            },
            method="POST",
        )
        api_sec = round(time.perf_counter() - t0, 2)
    finally:
        if uploaded_name:
            _delete_uploaded_file(uploaded_name, api_key=api_key)

    usage = resp.get("usage") or {}
    input_tokens = int(usage.get("total_input_tokens", 0) or 0)
    output_tokens = int(usage.get("total_output_tokens", 0) or 0)
    price_per_m = float(rubric.get("price_per_million_input_usd", 0.10))
    est_cost = round((input_tokens / 1_000_000) * price_per_m, 6)

    return {
        "clip_id": task["clip_id"],
        "score_input_signature": task.get("score_input_signature"),
        "catalog_id": task.get("catalog_id", ""),
        "file": task["rel_path"],
        "abs_path": task["abs_path"],
        "segment_label": task["segment_label"],
        "start_sec": task["start_sec"],
        "end_sec": task["end_sec"],
        "duration_sec": task["eval_duration_sec"],
        "orig_duration_sec": task["orig_duration_sec"],
        "size_mb": task["size_mb"],
        "proxy_mb": proxy_mb,
        "proxy_path": str(proxy_path),
        "thumb_rel": f"thumbs/{thumb_path.name}",
        "proxy_sec": proxy_sec,
        "api_sec": api_sec,
        "transport": transport,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "est_cost_usd": est_cost,
        **slowmo_hint(task.get("src_fps"), task.get("timeline_fps", 30)),
        "tags": task.get("tags") or [],
        "answers": normalize_rest_answers(resp.get("answers") or {}, rubric["questions"]),
    }


def expand_catalog_tasks(
    clips: list[dict[str, Any]],
    segment_over: float = 180.0,
    segment_sec: float = 45.0,
    timeline_fps: float = 30,
    ffprobe_bin: str | None = None,
) -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []
    for c in clips:
        p = Path(c["path"])
        if not p.exists():
            continue
        dur = float(c.get("duration_sec") or 0.0)
        src_fps = _fps_value(c.get("fps")) or _fps_value(c.get("src_fps"))
        if not src_fps and ffprobe_bin:
            src_fps = probe_video_meta(p, ffprobe_bin)["src_fps"]
        extra = {"src_fps": src_fps, "timeline_fps": timeline_fps, "tags": c.get("tags") or []}
        size_mb = round(p.stat().st_size / (1024 * 1024), 2)
        rel = f"{c.get('folder')}/{c.get('file')}" if c.get("folder") else c.get("file", p.name)
        cid = c.get("id", "")
        if segment_over > 0 and dur > segment_over:
            n_segs = max(1, math.ceil(dur / segment_sec))
            for i in range(n_segs):
                s = i * segment_sec
                e = min(dur, (i + 1) * segment_sec)
                if e - s < 2.0:
                    continue
                seg_label = f"{fmt_tc(s)}-{fmt_tc(e)}"
                tasks.append(
                    {
                        "clip_id": f"{cid}#{seg_label}" if cid else f"{rel}#{seg_label}",
                        "catalog_id": cid,
                        **extra,
                        "rel_path": rel,
                        "abs_path": str(p),
                        "segment_label": seg_label,
                        "start_sec": round(s, 2),
                        "end_sec": round(e, 2),
                        "seg_dur": round(e - s, 2),
                        "eval_duration_sec": round(e - s, 2),
                        "orig_duration_sec": dur,
                        "size_mb": size_mb,
                    }
                )
        else:
            tasks.append(
                {
                    "clip_id": cid or rel,
                    "catalog_id": cid,
                    **extra,
                    "rel_path": rel,
                    "abs_path": str(p),
                    "segment_label": "",
                    "start_sec": None,
                    "end_sec": None,
                    "seg_dur": None,
                    "eval_duration_sec": dur,
                    "orig_duration_sec": dur,
                    "size_mb": size_mb,
                }
            )
    return tasks


def export_artifacts(
    items: list[dict[str, Any]],
    rubric: dict[str, Any],
    preset_name: str,
    out_dir: Path,
    source_dir: str,
    template_path: Path | None = None,
) -> tuple[Path, Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    raw_json = out_dir / "raw_decisions.json"
    csv_path = out_dir / f"ranking_{preset_name}.csv"
    html_path = out_dir / "review.html"

    scored = [(it, compute_preset_score(it, rubric, preset_name)) for it in items]
    scored.sort(key=lambda pair: (-pair[1]["score_100"], pair[0]["clip_id"]))

    payload = {
        "schema_version": rubric.get("schema_version", "1.1.0"),
        "source_dir": source_dir,
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "default_preset": preset_name,
        "rubric": rubric,
        "items": [it for it, _ in scored],
    }
    raw_json.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    qmeta = rubric["questions"]
    rows = []
    for it, sc in scored:
        ans = it.get("answers") or {}
        def ch_zh(qid: str) -> str:
            a = ans.get(qid)
            return (qmeta.get(qid, {}).get("labels_zh") or {}).get(a["choice"], a["choice"]) if a else ""
        def sc_15(qid: str) -> float:
            return ans[qid]["score_1_5"] if qid in ans else 0.0
        def noul_p(qid: str) -> float:
            return round(ans[qid]["noul"], 3) if qid in ans else 0.0
        rows.append(
            {
                "tier": sc["tier"],
                "score_100": sc["score_100"],
                "catalog_id": it.get("catalog_id", ""),
                "file": it["file"],
                "segment": it["segment_label"],
                "duration_sec": it["duration_sec"],
                "size_mb": it["size_mb"],
                "shot_scale": ch_zh("shot_scale"),
                "camera_motion": ch_zh("camera_motion"),
                "subject_role": ch_zh("subject_role"),
                "lighting_env": ch_zh("lighting_env"),
                "visual_aesthetics_1_5": sc_15("visual_aesthetics"),
                "action_energy_1_5": sc_15("action_energy"),
                "hook_potential_1_5": sc_15("hook_potential"),
                "overall_usability_1_5": sc_15("overall_usability"),
                "p_blur": noul_p("is_out_of_focus"),
                "p_shaky": noul_p("is_shaky"),
                "p_bad_exposure": noul_p("bad_exposure"),
                "p_dead": noul_p("is_accidental_dead"),
                "p_obstruction": noul_p("has_obstruction_flaw"),
                "p_speech": noul_p("has_usable_speech"),
                "p_speech_ng": noul_p("speech_has_ng"),
                "p_atmosphere": noul_p("has_atmosphere_audio"),
                "p_establishing": noul_p("has_establishing_info"),
                "p_privacy": noul_p("has_privacy_leak"),
                "veto_reasons": " | ".join(sc["veto_reasons"]),
                "detail_review": sc["detail_review"],
                "src_fps": it.get("src_fps"),
                "can_slowmo": it.get("can_slowmo", False),
                "suggested_slowmo_speed": it.get("suggested_slowmo_speed"),
                "input_tokens": it["input_tokens"],
                "est_cost_usd": it["est_cost_usd"],
                "abs_path": it["abs_path"],
            }
        )
    if rows:
        with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            writer.writeheader()
            writer.writerows(rows)

    tpl = template_path.read_text(encoding="utf-8") if (template_path and template_path.exists()) else DEFAULT_REVIEW_HTML_TEMPLATE
    data_js = json.dumps(payload, ensure_ascii=False).replace("</script>", "<\\/script>")
    html_path.write_text(tpl.replace("__EMBEDDED_DATA__", data_js), encoding="utf-8")

    return raw_json, csv_path, html_path


def apply_decisions_to_catalog(
    catalog: dict[str, Any],
    items: list[dict[str, Any]],
    rubric: dict[str, Any],
    preset_name: str,
    auto_exclude_d: bool = True,
    overwrite_manual: bool = False,
) -> dict[str, Any]:
    """Merge Gemini Decision 1 scores/tags/exclusions back into catalog.json clips."""
    by_clip_path: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = {}
    by_cat_id: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = {}

    for it in items:
        sc = compute_preset_score(it, rubric, preset_name)
        if it.get("catalog_id"):
            by_cat_id.setdefault(it["catalog_id"], []).append((it, sc))
        by_clip_path.setdefault(str(Path(it["abs_path"]).resolve()), []).append((it, sc))

    tier_counts = {"S": 0, "A": 0, "B": 0, "C": 0, "D": 0}
    updated_clips = 0
    auto_excluded = 0

    for c in catalog.get("clips") or []:
        c_path = str(Path(c["path"]).resolve()) if c.get("path") else ""
        matches = by_cat_id.get(c.get("id", "")) or by_clip_path.get(c_path)
        if not matches:
            continue

        matches.sort(key=lambda pair: -pair[1]["score_100"])
        best_item, best_sc = matches[0]
        ans = best_item.get("answers") or {}
        tier = best_sc["tier"]
        tier_counts[tier] = tier_counts.get(tier, 0) + 1
        updated_clips += 1

        # Update shot_type if previously unclassified or overwrite requested
        mapped_shot = map_to_catalog_shot_type(ans)
        if mapped_shot != "未分类" and (overwrite_manual or not c.get("shot_type") or c.get("shot_type") == "未分类"):
            c["shot_type"] = mapped_shot

        # Update quality (1-5)
        c["quality"] = TIER_TO_QUALITY.get(tier, 3)

        # Merge tags (strip old tier:* tags before appending current tier)
        old_tags = [t for t in (c.get("tags") or []) if not str(t).startswith("tier:")]
        new_tags = extract_decision_tags(ans, rubric, tier)
        c["tags"] = sorted(set(old_tags) | set(new_tags))

        # Auto-exclude D-tier waste clips unless manual flag exists
        if auto_exclude_d and tier == "D":
            if overwrite_manual or not c.get("exclude"):
                c["exclude"] = True
                reasons = best_sc["veto_reasons"] or [f"decision_tier_D({best_sc['score_100']})"]
                c["exclude_reason"] = "; ".join(reasons)
                auto_excluded += 1
        elif ((overwrite_manual or (auto_exclude_d and best_sc["detail_review"])) and tier != "D"
              and str(c.get("exclude_reason", "")).startswith("decision_tier_D(")):
            c["exclude"] = False
            c["exclude_reason"] = ""

        # Attach structured decision summary + top segments for long recordings
        best_segments = [
            {
                "segment": it["segment_label"],
                "start_sec": it["start_sec"],
                "end_sec": it["end_sec"],
                "score_100": sc["score_100"],
                "tier": sc["tier"],
            }
            for it, sc in matches[:3]
            if it.get("segment_label")
        ]
        c["decision"] = {
            "preset": preset_name,
            "score_100": best_sc["score_100"],
            "tier": tier,
            "veto_reasons": best_sc["veto_reasons"],
            "aesthetics_1_5": (ans.get("visual_aesthetics") or {}).get("score_1_5"),
            "energy_1_5": (ans.get("action_energy") or {}).get("score_1_5"),
            "hook_1_5": (ans.get("hook_potential") or {}).get("score_1_5"),
            "usability_1_5": (ans.get("overall_usability") or {}).get("score_1_5"),
            "best_segments": best_segments,
            "detail_review": best_sc["detail_review"],
            **slowmo_hint(best_item.get("src_fps") or c.get("fps"), best_item.get("timeline_fps", 30)),
        }

    return {
        "updated_clips": updated_clips,
        "auto_excluded": auto_excluded,
        "tier_breakdown": tier_counts,
    }


def screen_catalog_clips(
    catalog: dict[str, Any],
    rubric: dict[str, Any],
    preset_name: str,
    out_dir: Path,
    api_key: str,
    ffmpeg_bin: str,
    ffprobe_bin: str,
    workers: int = 4,
    limit: int = 0,
    segment_over: float = 180.0,
    segment_sec: float = 45.0,
    resolution: str = "low",
    fps: int = 2,
    resume: bool = True,
    auto_exclude_d: bool = True,
    overwrite_manual: bool = False,
) -> dict[str, Any]:
    clips = list(catalog.get("clips") or [])
    if limit > 0:
        clips = clips[:limit]
    tasks = expand_catalog_tasks(clips, segment_over=segment_over, segment_sec=segment_sec,
                                 timeline_fps=catalog.get("timeline_fps", 30), ffprobe_bin=ffprobe_bin)
    if not tasks:
        return {"ok": False, "error": "No existing video clips to screen."}

    out_dir.mkdir(parents=True, exist_ok=True)
    raw_json_path = out_dir / "raw_decisions.json"
    cache_dir = out_dir / ".proxy_cache"
    thumb_dir = out_dir / "thumbs"

    existing: dict[str, dict[str, Any]] = {}
    if resume and raw_json_path.exists():
        try:
            old = json.loads(raw_json_path.read_text(encoding="utf-8-sig"))
            for it in old.get("items") or []:
                existing[it["clip_id"]] = it
        except Exception:
            pass

    to_run = [t for t in tasks if t["clip_id"] not in existing]
    items: list[dict[str, Any]] = [
        {**existing[t["clip_id"]], **slowmo_hint(t.get("src_fps"), t.get("timeline_fps", 30)),
         "tags": t.get("tags") or existing[t["clip_id"]].get("tags") or []}
        for t in tasks if t["clip_id"] in existing
    ]
    errors: list[dict[str, str]] = []
    api_questions = build_api_questions(rubric)

    t0 = time.perf_counter()
    if to_run:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            fmap = {
                pool.submit(
                    evaluate_task,
                    t,
                    api_key,
                    api_questions,
                    rubric,
                    cache_dir,
                    thumb_dir,
                    ffmpeg_bin,
                    ffprobe_bin,
                    resolution,
                    fps,
                ): t
                for t in to_run
            }
            for fut in concurrent.futures.as_completed(fmap):
                t = fmap[fut]
                try:
                    items.append(fut.result())
                except Exception as exc:
                    errors.append({"clip_id": t["clip_id"], "error": str(exc)})

    wall_sec = round(time.perf_counter() - t0, 2)
    source_dir = ", ".join(catalog.get("sources") or [])
    raw_p, csv_p, html_p = export_artifacts(items, rubric, preset_name, out_dir, source_dir)
    merge_stats = apply_decisions_to_catalog(
        catalog, items, rubric, preset_name, auto_exclude_d=auto_exclude_d, overwrite_manual=overwrite_manual
    )
    tot_tokens = sum(int(i.get("input_tokens") or 0) for i in items)
    tot_cost = round(sum(float(i.get("est_cost_usd") or 0.0) for i in items), 6)

    return {
        "ok": len(errors) == 0,
        "preset": preset_name,
        "evaluated_now": len(to_run) - len(errors),
        "reused_cache": len(tasks) - len(to_run),
        "failed_count": len(errors),
        "errors": errors[:10],
        "wall_sec": wall_sec,
        "total_input_tokens": tot_tokens,
        "total_output_tokens": 0,
        "est_cost_usd": tot_cost,
        "raw_decisions": str(raw_p),
        "ranking_csv": str(csv_p),
        "review_html": str(html_p),
        **merge_stats,
    }


def _path_token(path: str) -> str:
    return os.path.normpath(path.replace("\\", "/")).replace("\\", "/").casefold()


def _extract_selected_paths_from_draft(draft_or_plan: Path) -> set[str]:
    """Resolve only timeline-selected video paths, including declarative plan aliases."""
    data = json.loads(draft_or_plan.read_text(encoding="utf-8-sig"))
    picked: set[str] = set()

    def _add(p_str: str, root: Path | None = None) -> None:
        if not p_str or p_str == "TODO_FILL_GAP":
            return
        if root is not None and not (Path(p_str).expanduser().is_absolute() or re.match(r"^[A-Za-z]:[/\\\\]", p_str)):
            p_str = str(root / p_str)
        picked.add(_path_token(p_str))

    if isinstance(data.get("tracks"), list) and "materials" not in data:
        media = data.get("media") or {}
        root = Path(data["media_root"]).expanduser() if data.get("media_root") else None
        if root is not None and not root.is_absolute():
            root = draft_or_plan.parent / root
        for tr in data["tracks"]:
            if str(tr.get("type") or "").lower() == "video":
                for seg in tr.get("segments") or []:
                    src = str(seg.get("src") or "")
                    _add(str(media.get(src, src)), root)
        return picked

    used_mids = {str(seg["material_id"]) for tr in (data.get("tracks") or [])
                 if tr.get("type") == "video" for seg in (tr.get("segments") or []) if seg.get("material_id")}
    for v in (data.get("materials") or {}).get("videos") or []:
        if str(v.get("id") or "") in used_mids:
            _add(str(v.get("path") or v.get("material_name") or ""))
    return picked


def _resolve_calibration_sources(
    selected: set[str], items: list[dict[str, Any]], proxy_suffix: str | None = None
) -> tuple[set[str], dict[str, int]]:
    paths = {_path_token(str(it.get("abs_path") or it.get("file") or "")) for it in items}
    by_name: dict[str, set[str]] = {}
    by_stem: dict[str, set[str]] = {}
    for path in paths:
        base = Path(path)
        by_name.setdefault(base.name, set()).add(path)
        by_stem.setdefault(base.stem, set()).add(path)
    used: set[str] = set()
    counts = {"exact": 0, "unique_name": 0, "proxy_suffix": 0, "unmatched": 0, "ambiguous": 0}
    for target in sorted(selected):
        if target in paths:
            used.add(target)
            counts["exact"] += 1
            continue
        base = Path(target)
        # A bare name (or a relative plan path) can use a unique basename; never mix
        # two same-named sources. Absolute mismatches require proxy provenance.
        windows_absolute = bool(re.match(r"^[a-z]:/", target))
        candidates = by_name.get(base.name, set()) if not base.is_absolute() and not windows_absolute else set()
        kind = "unique_name"
        if not candidates and proxy_suffix and base.stem.endswith(proxy_suffix):
            candidates = by_stem.get(base.stem[:-len(proxy_suffix)], set())
            kind = "proxy_suffix"
        if len(candidates) == 1:
            used.update(candidates)
            counts[kind] += 1
        else:
            counts["ambiguous" if candidates else "unmatched"] += 1
    return used, counts


def calibrate_preset_from_draft(
    raw_decisions_path: Path,
    draft_or_plan_path: Path,
    preset_key: str = "personal_calibrated",
    preset_name_zh: str = "个人历史成片校准预设",
    proxy_suffix: str | None = None,
) -> dict[str, Any]:
    """Derive personalized rubric weights by comparing clips used in a finished draft vs unused pool."""
    raw = json.loads(raw_decisions_path.read_text(encoding="utf-8-sig"))
    rubric = raw["rubric"]
    items: list[dict[str, Any]] = raw.get("items") or []
    picked_keys, source_matches = _resolve_calibration_sources(
        _extract_selected_paths_from_draft(draft_or_plan_path), items,
        proxy_suffix.casefold() if proxy_suffix else None,
    )

    pos_items: list[dict[str, Any]] = []
    neg_items: list[dict[str, Any]] = []
    for it in items:
        source = _path_token(str(it.get("abs_path") or it.get("file") or ""))
        if source in picked_keys:
            pos_items.append(it)
        else:
            neg_items.append(it)

    if not pos_items or not neg_items:
        return {
            "ok": False,
            "error": f"Need both selected ({len(pos_items)}) and unselected ({len(neg_items)}) clips to calibrate.",
            "positive_count": len(pos_items),
            "negative_count": len(neg_items),
            "source_matches": source_matches,
        }

    pos_dims = [
        "visual_aesthetics",
        "action_energy",
        "hook_potential",
        "overall_usability",
        "has_usable_speech",
        "has_atmosphere_audio",
        "has_establishing_info",
    ]
    pen_dims = [
        "is_out_of_focus",
        "is_shaky",
        "bad_exposure",
        "is_accidental_dead",
        "has_obstruction_flaw",
        "speech_has_ng",
        "has_privacy_leak",
    ]

    def _dim_val(it: dict[str, Any], qid: str) -> float:
        a = (it.get("answers") or {}).get(qid)
        if not a:
            return 0.0
        if a["type"] == "score":
            return stretch_score_1_5(float(a.get("score_1_5", 1.0)), rubric)
        if a["type"] == "noul":
            return float(a.get("noul", 0.0))
        return 0.0

    def _mean(group: list[dict[str, Any]], qid: str) -> float:
        return sum(_dim_val(x, qid) for x in group) / max(1, len(group))

    # Positive weights proportional to positive lift (with smooth floor so no core visual dimension collapses to 0)
    pos_lifts: dict[str, float] = {}
    diagnostics: list[dict[str, Any]] = []
    for qid in pos_dims:
        mp, mn = _mean(pos_items, qid), _mean(neg_items, qid)
        lift = mp - mn
        pos_lifts[qid] = max(0.02, lift + 0.08)
        diagnostics.append(
            {
                "dimension": qid,
                "label_zh": rubric["questions"].get(qid, {}).get("label_zh", qid),
                "kind": "positive",
                "selected_mean": round(mp, 3),
                "unselected_mean": round(mn, 3),
                "lift": round(lift, 3),
            }
        )

    lift_sum = sum(pos_lifts.values()) or 1.0
    learned_weights = {qid: int(round((v / lift_sum) * 100)) for qid, v in pos_lifts.items()}

    # Defect penalties proportional to avoidance delta (unselected_mean - selected_mean)
    learned_penalties: dict[str, int] = {}
    for qid in pen_dims:
        mp, mn = _mean(pos_items, qid), _mean(neg_items, qid)
        avoidance = mn - mp
        base_p = 25 if qid in ("is_out_of_focus", "is_shaky", "bad_exposure", "is_accidental_dead") else 12
        learned_penalties[qid] = int(max(0, min(60, round(base_p + avoidance * 60))))
        diagnostics.append(
            {
                "dimension": qid,
                "label_zh": rubric["questions"].get(qid, {}).get("label_zh", qid),
                "kind": "penalty",
                "selected_mean": round(mp, 3),
                "unselected_mean": round(mn, 3),
                "avoidance_delta": round(avoidance, 3),
            }
        )

    # Choice bonuses from log-lift of choice frequencies
    learned_bonuses: dict[str, dict[str, int]] = {}
    for qid in ("camera_motion", "shot_scale", "subject_role"):
        cmap: dict[str, int] = {}
        choices = list((rubric["questions"].get(qid, {}).get("criteria") or {}).keys())
        for ch in choices:
            p_rate = sum(1 for x in pos_items if (x.get("answers", {}).get(qid) or {}).get("choice") == ch) / len(pos_items)
            n_rate = sum(1 for x in neg_items if (x.get("answers", {}).get(qid) or {}).get("choice") == ch) / len(neg_items)
            diff = p_rate - n_rate
            if abs(diff) >= 0.08:
                cmap[ch] = int(max(-10, min(10, round(diff * 18))))
        if cmap:
            learned_bonuses[qid] = cmap

    diagnostics.sort(key=lambda d: -abs(d.get("lift", d.get("avoidance_delta", 0.0))))

    preset_obj = {
        preset_key: {
            "name_zh": preset_name_zh,
            "description": f"基于 {draft_or_plan_path.name} 自动校准（正样本 {len(pos_items)} 条 / 未选 {len(neg_items)} 条）。",
            "weights": learned_weights,
            "bonuses": learned_bonuses,
            "penalties": learned_penalties,
        }
    }
    return {
        "ok": True,
        "positive_count": len(pos_items),
        "negative_count": len(neg_items),
        "preset_key": preset_key,
        "source_matches": source_matches,
        "preset": preset_obj,
        "diagnostics": diagnostics,
    }




def _collect_dir_videos(
    root: Path,
    limit: int | None,
    sample_balanced: bool,
    explicit_files: list[str] | None,
) -> list[Path]:
    if explicit_files:
        return [Path(f) if Path(f).is_absolute() else root / f for f in explicit_files]
    all_files = sorted([p for p in root.rglob("*") if p.is_file() and p.suffix.lower() in VIDEO_EXTS])
    if limit is None or limit >= len(all_files):
        return all_files
    if not sample_balanced:
        return all_files[:limit]

    groups: dict[str, list[Path]] = {}
    for p in all_files:
        parts = p.relative_to(root).parts
        top = parts[0] if len(parts) > 1 else "."
        groups.setdefault(top, []).append(p)
    picked: list[Path] = []
    keys = sorted(groups.keys())
    idx = 0
    while len(picked) < limit:
        added = False
        for k in keys:
            if idx < len(groups[k]) and len(picked) < limit:
                picked.append(groups[k][idx])
                added = True
        if not added:
            break
        idx += 1
    return picked


def _expand_dir_tasks(
    root: Path,
    files: list[Path],
    ffprobe_bin: str,
    segment_over: float,
    segment_sec: float,
    timeline_fps: float = 30,
) -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []
    for p in files:
        rel = str(p.relative_to(root))
        meta = probe_video_meta(p, ffprobe_bin)
        dur = meta["duration_sec"]
        extra = {"src_fps": meta["src_fps"], "timeline_fps": timeline_fps}
        if segment_over > 0 and dur > segment_over:
            n_segs = max(1, math.ceil(dur / segment_sec))
            for i in range(n_segs):
                s = i * segment_sec
                e = min(dur, (i + 1) * segment_sec)
                if e - s < 2.0:
                    continue
                seg_label = f"{fmt_tc(s)}-{fmt_tc(e)}"
                tasks.append(
                    {
                        "clip_id": f"{rel}#{seg_label}",
                        "catalog_id": "",
                        **extra,
                        "rel_path": rel,
                        "abs_path": str(p),
                        "segment_label": seg_label,
                        "start_sec": round(s, 2),
                        "end_sec": round(e, 2),
                        "seg_dur": round(e - s, 2),
                        "eval_duration_sec": round(e - s, 2),
                        "orig_duration_sec": dur,
                        "size_mb": meta["size_mb"],
                    }
                )
        else:
            tasks.append(
                {
                    "clip_id": rel,
                    "catalog_id": "",
                    **extra,
                    "rel_path": rel,
                    "abs_path": str(p),
                    "segment_label": "",
                    "start_sec": None,
                    "end_sec": None,
                    "seg_dur": None,
                    "eval_duration_sec": dur,
                    "orig_duration_sec": dur,
                    "size_mb": meta["size_mb"],
                }
            )
    return tasks


def cmd_screen(args: argparse.Namespace) -> int:
    rubric = load_rubric(args.rubric, args.addon)
    if args.preset not in rubric.get("presets", {}):
        print(f"Unknown preset '{args.preset}'. Available: {', '.join(rubric['presets'].keys())}", file=sys.stderr)
        return 2

    api_key = resolve_api_key(args.api_key)
    if not api_key:
        print(
            "No Gemini API key found (checked GEMINI_API_KEY, GOOGLE_API_KEY, macOS Keychain 'gemini-api').",
            file=sys.stderr,
        )
        return 1

    ffmpeg_bin = find_binary("ffmpeg")
    ffprobe_bin = find_binary("ffprobe")

    active_profile = "lite" if getattr(args, "low_spec", False) else _load_machine_profile_tier(getattr(args, "profile", "auto"))
    is_lite = active_profile == "lite"
    eff_workers = args.workers if args.workers is not None else (1 if is_lite else (6 if active_profile == "performance" else 4))
    eff_fps = args.fps if args.fps is not None else (0.5 if is_lite else 2.0)
    eff_max_height = 360 if is_lite else 480
    eff_ff_threads = args.ffmpeg_threads if getattr(args, "ffmpeg_threads", None) is not None else (2 if is_lite else 0)
    eff_ff_conc = args.ffmpeg_concurrency if getattr(args, "ffmpeg_concurrency", None) is not None else (1 if is_lite else 2)
    eff_sem = threading.Semaphore(max(1, eff_ff_conc))
    eff_seg_over = args.segment_over if args.segment_over is not None else (90.0 if is_lite else 180.0)
    eff_seg_sec = args.segment_sec if args.segment_sec is not None else (25.0 if is_lite else 45.0)

    if args.catalog:
        cat_path = Path(args.catalog).expanduser().resolve()
        catalog = json.loads(cat_path.read_text(encoding="utf-8-sig"))
        clips = list(catalog.get("clips") or [])
        if args.limit and args.limit > 0:
            clips = clips[: args.limit]
        tasks = expand_catalog_tasks(clips, segment_over=eff_seg_over, segment_sec=eff_seg_sec,
                                     timeline_fps=args.timeline_fps, ffprobe_bin=ffprobe_bin)
        source_label = ", ".join(catalog.get("sources") or [str(cat_path)])
        out_dir = Path(args.out_dir).expanduser().resolve() if args.out_dir else (cat_path.parent / "decision_screen")
    elif args.dir:
        root = Path(args.dir).expanduser().resolve()
        if not root.exists():
            print(f"Directory not found: {root}", file=sys.stderr)
            return 2
        limit = None if not args.limit else args.limit
        files = _collect_dir_videos(root, limit, args.sample_balanced, args.files)
        tasks = _expand_dir_tasks(root, files, ffprobe_bin, eff_seg_over, eff_seg_sec, args.timeline_fps)
        source_label = str(root)
        out_dir = Path(args.out_dir).expanduser().resolve() if args.out_dir else (Path.cwd() / "decision_screen" / root.name)
    else:
        print("Provide --dir <folder> or --catalog <catalog.json>.", file=sys.stderr)
        return 2

    if not tasks:
        print("No matching video clips found.", file=sys.stderr)
        return 1

    out_dir.mkdir(parents=True, exist_ok=True)
    raw_json_path = out_dir / "raw_decisions.json"
    cache_dir = out_dir / ".proxy_cache"
    thumb_dir = out_dir / "thumbs"

    api_questions = build_api_questions(rubric)
    to_run, items = _resume_tasks(
        tasks, raw_json_path, rubric, api_questions, resolution=args.resolution, fps=eff_fps,
        max_height=eff_max_height, low_spec=is_lite, allow_resume=not args.no_resume,
    )
    errors: list[dict[str, str]] = []

    t0 = time.perf_counter()
    if to_run:
        print(
            f"Screening {len(to_run)} clips ({len(api_questions)} dims/clip, cached={len(items)}, "
            f"profile={active_profile}, workers={eff_workers}, fps={eff_fps}, max_h={eff_max_height}, ff_conc={eff_ff_conc})...",
            flush=True,
        )
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, eff_workers)) as pool:
            fmap = {
                pool.submit(
                    evaluate_task,
                    t,
                    api_key,
                    api_questions,
                    rubric,
                    cache_dir,
                    thumb_dir,
                    ffmpeg_bin,
                    ffprobe_bin,
                    args.resolution,
                    eff_fps,
                    eff_max_height,
                    is_lite,
                    eff_ff_threads,
                    eff_sem,
                ): t
                for t in to_run
            }
            done = 0
            for fut in concurrent.futures.as_completed(fmap):
                t = fmap[fut]
                done += 1
                try:
                    it = fut.result()
                    items.append(it)
                    sc = compute_preset_score(it, rubric, args.preset)
                    shot_zh = map_to_catalog_shot_type(it["answers"])
                    print(
                        f"[{done}/{len(to_run)}] {it['clip_id']} | {it['duration_sec']}s "
                        f"({it['size_mb']}MB->{it['proxy_mb']}MB) | proxy={it['proxy_sec']}s api={it['api_sec']}s | "
                        f"[{sc['tier']} {sc['score_100']:5.1f}] {shot_zh} | tok={it['input_tokens']} (${it['est_cost_usd']:.5f})",
                        flush=True,
                    )
                    if done == 1 or done % 5 == 0:
                        export_artifacts(items, rubric, args.preset, out_dir, source_label)
                except Exception as exc:
                    errors.append({"clip_id": t["clip_id"], "error": str(exc)})
                    print(f"[{done}/{len(to_run)}] ERROR {t['clip_id']}: {exc}", file=sys.stderr, flush=True)

    wall = round(time.perf_counter() - t0, 2)
    if errors and not items:
        print("No new results; previous score artifacts were left unchanged.", file=sys.stderr)
        return 2
    raw_p, csv_p, html_p = export_artifacts(items, rubric, args.preset, out_dir, source_label)

    updates_p = None
    if args.emit_catalog_updates:
        updates = build_catalog_updates(items, rubric, args.preset, auto_exclude_d=not args.no_auto_exclude_d)
        updates_p = Path(args.emit_catalog_updates).expanduser().resolve()
        updates_p.parent.mkdir(parents=True, exist_ok=True)
        updates_p.write_text(json.dumps(updates, ensure_ascii=False, indent=2), encoding="utf-8")

    tot_tokens = sum(int(i.get("input_tokens") or 0) for i in items)
    tot_cost = sum(float(i.get("est_cost_usd") or 0.0) for i in items)
    print("\n=== SUMMARY ===")
    print(f"Succeeded: {len(items)} | Failed: {len(errors)} | Wall: {wall}s")
    print(f"Tokens: {tot_tokens:,} input / 0 output | Est. cost: ${tot_cost:.5f}")
    print(f"RAW    : {raw_p}")
    print(f"CSV    : {csv_p}")
    print(f"HTML   : {html_p}")
    if updates_p:
        print(f"UPDATES: {updates_p}")
    return 0 if not errors else 2


def cmd_recompute(args: argparse.Namespace) -> int:
    raw_path = Path(args.raw).expanduser().resolve()
    if not raw_path.exists():
        print(f"raw_decisions.json not found: {raw_path}", file=sys.stderr)
        return 1

    rubric = load_rubric(args.rubric, args.addon)
    if args.preset not in rubric.get("presets", {}):
        print(f"Unknown preset '{args.preset}'. Available: {', '.join(rubric['presets'].keys())}", file=sys.stderr)
        return 2

    raw_data = json.loads(raw_path.read_text(encoding="utf-8-sig"))
    items = raw_data.get("items") or []
    out_dir = Path(args.out_dir).expanduser().resolve() if args.out_dir else raw_path.parent
    ffprobe_bin = find_binary("ffprobe") if args.probe_source_fps else None
    probe_cache: dict[str, float] = {}
    for item in items:
        rate = item.get("src_fps")
        src = str(item.get("abs_path") or "")
        if not _fps_value(rate) and ffprobe_bin and src and Path(src).is_file():
            if src not in probe_cache:
                probe_cache[src] = probe_video_meta(Path(src), ffprobe_bin)["src_fps"]
            rate = probe_cache[src]
        item.update(slowmo_hint(rate, args.timeline_fps if args.timeline_fps is not None else item.get("timeline_fps", 30)))
    raw_p, csv_p, html_p = export_artifacts(items, rubric, args.preset, out_dir, raw_data.get("source_dir", ""))

    out_info: dict[str, Any] = {
        "ok": True,
        "mode": "recompute_offline",
        "preset": args.preset,
        "clip_count": len(items),
        "est_cost_usd": 0.0,
        "raw_decisions": str(raw_p),
        "ranking_csv": str(csv_p),
        "review_html": str(html_p),
    }
    if args.preset == "opening_hook":
        shortlist = []
        seen = set()
        ranked = sorted(((it, compute_preset_score(it, rubric, args.preset)) for it in items),
                        key=lambda pair: (-pair[1]["score_100"], pair[0]["clip_id"]))
        for it, sc in ranked:
            key = it.get("abs_path") or it["file"]
            if key in seen or sc["tier"] in ("C", "D"):
                continue
            shortlist.append({
                **{key: it.get(key) for key in ("file", "start_sec", "end_sec", "duration_sec", "can_slowmo")},
                "score_100": sc["score_100"],
            })
            seen.add(key)
            if len(shortlist) == 3:
                break
        out_info["opening_shortlist"] = shortlist
    if args.emit_catalog_updates:
        updates = build_catalog_updates(items, rubric, args.preset, auto_exclude_d=not args.no_auto_exclude_d)
        up = Path(args.emit_catalog_updates).expanduser().resolve()
        up.parent.mkdir(parents=True, exist_ok=True)
        up.write_text(json.dumps(updates, ensure_ascii=False, indent=2), encoding="utf-8")
        out_info["catalog_updates"] = str(up)

    print(json.dumps(out_info, ensure_ascii=False, indent=2))
    return 0


def cmd_calibrate(args: argparse.Namespace) -> int:
    raw_path = Path(args.raw).expanduser().resolve()
    draft_path = Path(args.draft).expanduser().resolve()
    if not raw_path.exists():
        print(f"raw_decisions.json not found: {raw_path}", file=sys.stderr)
        return 1
    if not draft_path.exists():
        print(f"Draft/plan file not found: {draft_path}", file=sys.stderr)
        return 1

    res = calibrate_preset_from_draft(
        raw_decisions_path=raw_path,
        draft_or_plan_path=draft_path,
        preset_key=args.preset_key,
        preset_name_zh=args.preset_name,
        proxy_suffix=args.proxy_suffix,
    )
    if not res.get("ok"):
        print(json.dumps(res, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1

    if args.output:
        op = Path(args.output).expanduser().resolve()
        op.parent.mkdir(parents=True, exist_ok=True)
        op.write_text(json.dumps({"presets": res["preset"]}, ensure_ascii=False, indent=2), encoding="utf-8")
        res["output_file"] = str(op)

    if args.merge_into:
        mp = Path(args.merge_into).expanduser().resolve()
        rub = json.loads(mp.read_text(encoding="utf-8-sig"))
        rub.setdefault("presets", {}).update(res["preset"])
        mp.write_text(json.dumps(rub, ensure_ascii=False, indent=2), encoding="utf-8")
        res["merged_into"] = str(mp)

    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0



def cmd_dump_rubric(args: argparse.Namespace) -> int:
    if args.output:
        op = Path(args.output).expanduser().resolve()
        op.parent.mkdir(parents=True, exist_ok=True)
        op.write_text(DEFAULT_RUBRIC_JSON + "\n", encoding="utf-8")
        print(json.dumps({"ok": True, "rubric_file": str(op)}, ensure_ascii=False))
    else:
        print(DEFAULT_RUBRIC_JSON)
    return 0




def _list_runs(runs_root: Path) -> list[dict[str, Any]]:
    runs: list[dict[str, Any]] = []
    if not runs_root.exists():
        return runs
    for child in sorted(runs_root.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
        raw_p = child / "raw_decisions.json"
        if child.is_dir() and raw_p.exists():
            try:
                d = json.loads(raw_p.read_text(encoding="utf-8-sig"))
                runs.append(
                    {
                        "name": child.name,
                        "source_dir": d.get("source_dir", ""),
                        "clip_count": len(d.get("items") or []),
                        "default_preset": d.get("default_preset", "promo_hype"),
                        "generated_at": d.get("generated_at", ""),
                    }
                )
            except Exception:
                continue
    return runs


def _find_proxy_for_item(item: dict[str, Any], run_dir: Path) -> Path | None:
    pp = item.get("proxy_path")
    if pp and Path(pp).exists():
        return Path(pp)
    cache_dir = run_dir / ".proxy_cache"
    if cache_dir.exists() and item.get("abs_path"):
        stem = Path(item["abs_path"]).stem
        matches = sorted(cache_dir.glob(f"{stem}_*.mp4"))
        if matches:
            return matches[0]
    return None


def create_webui_server(
    runs_root: Path,
    host: str = "127.0.0.1",
    port: int = 8765,
    rubric_path: Path | None = None,
) -> ThreadingHTTPServer:
    runs_root.mkdir(parents=True, exist_ok=True)
    jobs: list[dict[str, Any]] = []
    jobs_lock = threading.Lock()

    def _run_bg_scan(job: dict[str, Any], folder: Path, run_name: str, preset: str, workers: int) -> None:
        try:
            api_key = resolve_api_key(None)
            if not api_key:
                raise RuntimeError("未检测到 Gemini API Key（请配置 GEMINI_API_KEY 或运行 gemini-api configure）")
            rubric = load_rubric(rubric_path, None)
            ffmpeg_bin = find_binary("ffmpeg")
            ffprobe_bin = find_binary("ffprobe")
            files = _collect_dir_videos(folder, None, False, None)
            tasks = _expand_dir_tasks(folder, files, ffprobe_bin, 180.0, 45.0)
            if not tasks:
                raise RuntimeError(f"目录内未找到支持的视频文件：{folder}")

            out_dir = runs_root / run_name
            out_dir.mkdir(parents=True, exist_ok=True)
            raw_json_path = out_dir / "raw_decisions.json"
            cache_dir = out_dir / ".proxy_cache"
            thumb_dir = out_dir / "thumbs"

            api_questions = build_api_questions(rubric)
            active_prof = _load_machine_profile_tier("auto")
            web_lite = active_prof == "lite"
            web_workers = 1 if web_lite else max(1, workers)
            web_fps = 0.5 if web_lite else 2.0
            web_max_h = 360 if web_lite else 480
            web_threads = 2 if web_lite else 0
            web_sem = threading.Semaphore(1) if web_lite else _FFMPEG_SEM
            to_run, items = _resume_tasks(
                tasks, raw_json_path, rubric, api_questions, resolution="low", fps=web_fps,
                max_height=web_max_h, low_spec=web_lite,
            )
            with jobs_lock:
                job["total"] = len(tasks)
                job["done"] = len(items)
            if to_run:
                with concurrent.futures.ThreadPoolExecutor(max_workers=web_workers) as pool:
                    fmap = {
                        pool.submit(
                            evaluate_task,
                            t,
                            api_key,
                            api_questions,
                            rubric,
                            cache_dir,
                            thumb_dir,
                            ffmpeg_bin,
                            ffprobe_bin,
                            "low",
                            web_fps,
                            web_max_h,
                            web_lite,
                            web_threads,
                            web_sem,
                        ): t
                        for t in to_run
                    }
                    for fut in concurrent.futures.as_completed(fmap):
                        t = fmap[fut]
                        try:
                            it = fut.result()
                            items.append(it)
                            with jobs_lock:
                                job["done"] += 1
                                job["last_file"] = it["file"]
                            if job["done"] == 1 or job["done"] % 3 == 0:
                                export_artifacts(items, rubric, preset, out_dir, str(folder))
                        except Exception as exc:
                            with jobs_lock:
                                job["failed"] += 1
                                job["last_file"] = f"ERROR: {t['clip_id']} ({exc})"
            if job["failed"] and not items:
                raise RuntimeError("No new results; previous score artifacts were left unchanged.")
            export_artifacts(items, rubric, preset, out_dir, str(folder))
            updates = build_catalog_updates(items, rubric, preset, auto_exclude_d=True)
            (out_dir / "updates.json").write_text(json.dumps(updates, ensure_ascii=False, indent=2), encoding="utf-8")
            with jobs_lock:
                job["status"] = "completed"
        except Exception as exc:
            with jobs_lock:
                job["status"] = "failed"
                job["error"] = str(exc)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send_json(self, obj: Any, status: int = 200) -> None:
            data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _stream_file(self, file_path: Path, content_type: str | None = None) -> None:
            if not file_path.exists() or not file_path.is_file():
                self.send_error(404, "File not found")
                return
            size = file_path.stat().st_size
            ctype = content_type or mimetypes.guess_type(str(file_path))[0] or "application/octet-stream"
            range_hdr = self.headers.get("Range")
            start, end = 0, size - 1
            status = 200
            if range_hdr and range_hdr.startswith("bytes="):
                m = re.match(r"bytes=(\d*)-(\d*)", range_hdr)
                if m:
                    s_str, e_str = m.group(1), m.group(2)
                    if s_str:
                        start = int(s_str)
                        end = int(e_str) if e_str else size - 1
                    elif e_str:
                        start = max(0, size - int(e_str))
                        end = size - 1
                    start = max(0, min(start, size - 1))
                    end = max(start, min(end, size - 1))
                    status = 206

            length = end - start + 1
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(length))
            if status == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            try:
                with file_path.open("rb") as f:
                    f.seek(start)
                    remaining = length
                    while remaining > 0:
                        chunk = f.read(min(256 * 1024, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            if path == "/" or path == "/index.html":
                runs = _list_runs(runs_root)
                if runs:
                    first = runs[0]["name"]
                    payload = json.loads((runs_root / first / "raw_decisions.json").read_text(encoding="utf-8-sig"))
                    payload["run_name"] = first
                else:
                    rub = load_rubric(rubric_path, None)
                    payload = {"run_name": "", "source_dir": "", "default_preset": "promo_hype", "rubric": rub, "items": []}
                data_js = json.dumps(payload, ensure_ascii=False).replace("</script>", "<\\/script>")
                html = DEFAULT_REVIEW_HTML_TEMPLATE.replace("__EMBEDDED_DATA__", data_js).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(html)
                return

            if path == "/api/runs":
                self._send_json(_list_runs(runs_root))
                return

            if path == "/api/run":
                name = (qs.get("name") or [""])[0]
                if not name or "/" in name or "\\" in name or ".." in name:
                    self._send_json({"ok": False, "error": "Invalid run name"}, 400)
                    return
                raw_p = runs_root / name / "raw_decisions.json"
                if not raw_p.exists():
                    self._send_json({"ok": False, "error": "Run not found"}, 404)
                    return
                payload = json.loads(raw_p.read_text(encoding="utf-8-sig"))
                payload["run_name"] = name
                self._send_json(payload)
                return

            if path == "/api/jobs":
                with jobs_lock:
                    self._send_json(list(jobs))
                return

            if path.startswith("/thumbs/"):
                parts = [urllib.parse.unquote(p) for p in path.split("/")[2:]]
                if len(parts) != 2 or any(".." in x or "/" in x or "\\" in x for x in parts):
                    self.send_error(400)
                    return
                self._stream_file(runs_root / parts[0] / "thumbs" / parts[1], "image/jpeg")
                return

            if path == "/api/video":
                run_name = (qs.get("run") or [""])[0]
                clip_id = (qs.get("clip_id") or [""])[0]
                mode = (qs.get("mode") or ["orig"])[0]
                if not run_name or "/" in run_name or ".." in run_name:
                    self.send_error(400)
                    return
                run_dir = runs_root / run_name
                raw_p = run_dir / "raw_decisions.json"
                if not raw_p.exists():
                    self.send_error(404)
                    return
                items = json.loads(raw_p.read_text(encoding="utf-8-sig")).get("items") or []
                target = next((it for it in items if it.get("clip_id") == clip_id), None)
                if not target:
                    self.send_error(404, "Clip not found")
                    return
                if mode == "proxy":
                    vp = _find_proxy_for_item(target, run_dir) or Path(target["abs_path"])
                else:
                    vp = Path(target["abs_path"])
                self._stream_file(vp, "video/mp4")
                return

            self.send_error(404)

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}

            if path == "/api/pick-folder":
                if not IS_MAC:
                    self._send_json({"ok": False, "error": "仅 macOS 支持弹窗选文件夹，请直接粘贴路径"})
                    return
                try:
                    out = subprocess.check_output(
                        ["osascript", "-e", 'POSIX path of (choose folder with prompt "选择要审核的视频素材目录")'],
                        stderr=subprocess.DEVNULL,
                        text=True,
                        timeout=120,
                    ).strip().rstrip("/")
                    self._send_json({"ok": True, "path": out})
                except Exception:
                    self._send_json({"ok": False, "error": "已取消选择文件夹"})
                return

            if path == "/api/scan":
                dir_str = str(body.get("dir") or "").strip()
                folder = Path(dir_str).expanduser().resolve()
                if not dir_str or not folder.exists() or not folder.is_dir():
                    self._send_json({"ok": False, "error": f"目录不存在：{dir_str}"}, 400)
                    return
                run_name = re.sub(r"[/\\:*?\"<>|]", "_", str(body.get("run_name") or "").strip() or folder.name)
                preset = str(body.get("preset") or "promo_hype")
                workers = max(1, min(12, int(body.get("workers") or 6)))
                job = {
                    "id": hashlib.sha1(f"{run_name}-{time.time()}".encode()).hexdigest()[:8],
                    "run_name": run_name,
                    "dir": str(folder),
                    "preset": preset,
                    "status": "running",
                    "done": 0,
                    "total": 0,
                    "failed": 0,
                    "last_file": "",
                    "error": "",
                }
                with jobs_lock:
                    jobs.insert(0, job)
                t = threading.Thread(target=_run_bg_scan, args=(job, folder, run_name, preset, workers), daemon=True)
                t.start()
                self._send_json({"ok": True, "job_id": job["id"], "run_name": run_name})
                return

            self.send_error(404)

    return ThreadingHTTPServer((host, port), Handler)


def cmd_serve(args: argparse.Namespace) -> int:
    runs_root = Path(args.runs_root).expanduser().resolve()
    rubric_p = Path(args.rubric).expanduser().resolve() if args.rubric else None
    server = create_webui_server(runs_root, host=args.host, port=args.port, rubric_path=rubric_p)
    url = f"http://{args.host}:{args.port}"
    print(f"jianying-auto 通用选片控制台已启动：{url}", flush=True)
    print(f"项目存储根目录：{runs_root}", flush=True)
    if args.open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止服务。")
    finally:
        server.server_close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Standalone Universal Video Footage Screener (Gemini Decision 1).")
    sub = p.add_subparsers(dest="cmd", required=True)

    ps = sub.add_parser("screen", help="Screen a video folder or catalog.json with Gemini Decision 1.")
    ps.add_argument("--dir", help="Video folder to scan.")
    ps.add_argument("--catalog", help="Optional jianying-auto catalog.json (read-only input).")
    ps.add_argument("--files", nargs="*", help="Optional explicit relative/absolute files inside --dir.")
    ps.add_argument("--rubric", help="Custom rubric.json path.")
    ps.add_argument("--addon", help="Optional topic add-on questions/presets JSON.")
    ps.add_argument("--preset", default="promo_hype", help="Weight preset name.")
    ps.add_argument("--timeline-fps", type=float, default=30, help="Output timeline rate for source slow-motion hints (default 30).")
    ps.add_argument("--limit", type=int, default=0, help="Max clips (0 = all).")
    ps.add_argument("--sample-balanced", action="store_true", help="Interleave across subdirectories.")
    ps.add_argument("--segment-over", type=float, default=None, help="Auto-split clips > N sec (0 = disable; default 90 in lite, 180 otherwise).")
    ps.add_argument("--segment-sec", type=float, default=None, help="Segment duration for long clips (default 25 in lite, 45 otherwise).")
    ps.add_argument("--resolution", choices=["low", "medium", "high"], default="low")
    ps.add_argument("--fps", type=float, default=None, help="Proxy sampling fps (default 0.5 in lite, 2.0 otherwise).")
    ps.add_argument("--workers", type=int, default=None, help="Parallel worker count (default 1 in lite, 4 in standard, 6 in performance).")
    ps.add_argument("--profile", choices=["auto", "lite", "standard", "performance"], default="auto", help="Hardware tier override (default: auto from ~/.jianying-auto/profile.json).")
    ps.add_argument("--low-spec", action="store_true", help="Force low-spec mode (1 worker, 1 FFmpeg at low priority, 2 threads, 360p@0.5fps ultrafast).")
    ps.add_argument("--ffmpeg-threads", type=int, default=None, help="Optional FFmpeg -threads cap.")
    ps.add_argument("--ffmpeg-concurrency", type=int, default=None, help="Max concurrent FFmpeg processes (default 1 in lite, 2 otherwise).")
    ps.add_argument("--out-dir", help="Output directory.")
    ps.add_argument("--no-resume", action="store_true")
    ps.add_argument("--no-auto-exclude-d", action="store_true")
    ps.add_argument("--emit-catalog-updates", help="Optional path to write updates.json for jianying-auto annotate.")
    ps.add_argument("--api-key", help="Optional explicit API key.")
    ps.set_defaults(func=cmd_screen)

    pr = sub.add_parser("recompute", help="Zero-cost offline re-ranking from raw_decisions.json.")
    pr.add_argument("--raw", required=True, help="Path to raw_decisions.json.")
    pr.add_argument("--preset", default="promo_hype", help="Target preset name.")
    pr.add_argument("--rubric", help="Custom rubric.json path.")
    pr.add_argument("--addon", help="Optional addon preset JSON.")
    pr.add_argument("--timeline-fps", type=float, help="Override output timeline rate for slow-motion hints.")
    pr.add_argument("--probe-source-fps", action="store_true", help="Read source headers locally to fill FPS missing from older caches.")
    pr.add_argument("--out-dir", help="Optional output directory.")
    pr.add_argument("--no-auto-exclude-d", action="store_true")
    pr.add_argument("--emit-catalog-updates", help="Optional path to write updates.json for jianying-auto annotate.")
    pr.set_defaults(func=cmd_recompute)

    pc = sub.add_parser("calibrate", help="Calibrate personal rubric weights from a finished draft_content.json or plan.json.")
    pc.add_argument("--raw", required=True, help="Path to raw_decisions.json.")
    pc.add_argument("--draft", required=True, help="Path to JianYing draft_content.json or plan.json.")
    pc.add_argument("--proxy-suffix", help="Explicit source provenance convention for renamed graded proxies, e.g. _v10. Match only a unique original clip stem.")
    pc.add_argument("--preset-key", default="personal_calibrated")
    pc.add_argument("--preset-name", default="个人历史成片校准预设")
    pc.add_argument("-o", "--output", help="Optional standalone addon preset JSON path.")
    pc.add_argument("--merge-into", help="Optional rubric.json path to merge into.")
    pc.set_defaults(func=cmd_calibrate)

    pd = sub.add_parser("dump-rubric", help="Print or save the built-in default rubric.json for editing.")
    pd.add_argument("-o", "--output", help="Optional output file path.")
    pd.set_defaults(func=cmd_dump_rubric)

    pv = sub.add_parser("serve", help="Start fixed local WebUI server with project switcher & in-browser video preview.")
    pv.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1).")
    pv.add_argument("--port", type=int, default=8765, help="Bind port (default: 8765).")
    pv.add_argument(
        "--runs-root",
        default=str(Path.home() / ".gemini" / "antigravity" / "scratch" / "decision_runs"),
        help="Root directory holding screened project folders.",
    )
    pv.add_argument("--rubric", help="Optional custom rubric.json path.")
    pv.add_argument("--open", dest="open_browser", action="store_true", help="Open browser automatically on start.")
    pv.set_defaults(func=cmd_serve)

    return p


def main() -> int:
    if sys.platform == "win32" and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
