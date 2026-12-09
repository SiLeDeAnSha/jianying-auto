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
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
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
      "instructions": "How effective would this clip be in the first 3 seconds of a video to immediately grab viewer attention?",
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
<title>jianying-auto 通用选片评分台 · Gemini Decision 1</title>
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
    margin: 0;
    background: var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang SC", "Segoe UI", sans-serif;
    font-size: 13px;
    line-height: 1.45;
  }
  header {
    position: sticky;
    top: 0;
    z-index: 20;
    background: rgba(15, 17, 21, 0.94);
    backdrop-filter: blur(10px);
    border-bottom: 1px solid var(--border);
    padding: 12px 20px;
    display: flex;
    flex-wrap: wrap;
    gap: 12px;
    align-items: center;
    justify-content: space-between;
  }
  .brand { display: flex; align-items: center; gap: 10px; }
  .brand h1 { margin: 0; font-size: 16px; font-weight: 700; }
  .brand .meta { color: var(--muted); font-size: 12px; }
  .preset-bar { display: flex; flex-wrap: wrap; gap: 6px; }
  .preset-btn {
    border: 1px solid var(--border);
    background: var(--panel);
    color: var(--text);
    padding: 6px 11px;
    border-radius: 7px;
    cursor: pointer;
    font-size: 12px;
    transition: all .15s;
  }
  .preset-btn:hover { border-color: var(--accent); }
  .preset-btn.active { background: var(--accent); color: #111; border-color: var(--accent); font-weight: 600; }
  .layout { display: grid; grid-template-columns: 290px 1fr; min-height: calc(100vh - 60px); }
  aside {
    background: var(--panel);
    border-right: 1px solid var(--border);
    padding: 16px;
    overflow-y: auto;
    max-height: calc(100vh - 60px);
    position: sticky;
    top: 60px;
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
    border: 1px solid var(--border);
    background: var(--card);
    color: var(--text);
    padding: 6px 10px;
    border-radius: 6px;
    cursor: pointer;
    font-size: 12px;
  }
  .btn:hover { border-color: var(--accent); }
  .btn.primary { background: var(--accent); color: #111; border-color: var(--accent); font-weight: 600; }
  main { padding: 16px 20px 96px; }
  .stats-row { display: flex; flex-wrap: wrap; gap: 10px; margin-bottom: 14px; align-items: center; }
  .stat-pill {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 6px 12px;
    font-size: 12px;
    display: flex;
    align-items: center;
    gap: 6px;
  }
  .dot { width: 8px; height: 8px; border-radius: 50%; display: inline-block; }
  .toolbar { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 16px; align-items: center; }
  .toolbar select, .toolbar input[type=text] {
    background: var(--panel);
    border: 1px solid var(--border);
    color: var(--text);
    padding: 6px 9px;
    border-radius: 6px;
    font-size: 12px;
  }
  .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(290px, 1fr)); gap: 14px; }
  .card {
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 10px;
    overflow: hidden;
    display: flex;
    flex-direction: column;
  }
  .card:hover { border-color: #465066; }
  .card.selected { border-color: var(--accent); box-shadow: 0 0 0 1px var(--accent); }
  .thumb-wrap { position: relative; background: #08090c; aspect-ratio: 16 / 9; overflow: hidden; cursor: pointer; }
  .thumb-wrap img { width: 100%; height: 100%; object-fit: cover; display: block; }
  .tier-badge {
    position: absolute; top: 8px; left: 8px;
    padding: 3px 8px; border-radius: 6px; font-weight: 700; font-size: 12px; color: #111;
    font-variant-numeric: tabular-nums;
  }
  .tier-S { background: var(--tier-s); }
  .tier-A { background: var(--tier-a); }
  .tier-B { background: var(--tier-b); color: #fff; }
  .tier-C { background: var(--tier-c); }
  .tier-D { background: var(--tier-d); color: #fff; }
  .dur-badge {
    position: absolute; bottom: 8px; right: 8px;
    background: rgba(0,0,0,0.75); color: #fff; padding: 2px 6px; border-radius: 4px;
    font-size: 11px; font-variant-numeric: tabular-nums;
  }
  .pick-box { position: absolute; top: 8px; right: 8px; width: 20px; height: 20px; accent-color: var(--accent); cursor: pointer; }
  .card-body { padding: 10px 12px 12px; display: flex; flex-direction: column; gap: 7px; flex: 1; }
  .filename { font-weight: 600; font-size: 13px; word-break: break-all; display: flex; justify-content: space-between; gap: 6px; }
  .tags { display: flex; flex-wrap: wrap; gap: 5px; }
  .tag { font-size: 11px; padding: 2px 6px; border-radius: 4px; background: #252b38; color: #cbd5e1; }
  .tag.warn { background: rgba(239, 68, 68, 0.2); color: #fca5a5; border: 1px solid rgba(239, 68, 68, 0.4); }
  .tag.good { background: rgba(16, 185, 129, 0.16); color: #6ee7b7; border: 1px solid rgba(16, 185, 129, 0.35); }
  .mini-bars { display: grid; grid-template-columns: repeat(4, 1fr); gap: 6px; font-size: 11px; color: var(--muted); }
  .mini-metric { background: #141820; border-radius: 5px; padding: 4px 6px; text-align: center; }
  .mini-metric b { display: block; color: var(--text); font-size: 12px; font-variant-numeric: tabular-nums; }
  .details-toggle { font-size: 11px; color: var(--muted); cursor: pointer; margin-top: auto; user-select: none; }
  .details-toggle:hover { color: var(--accent); }
  .detail-panel { display: none; border-top: 1px solid var(--border); padding-top: 8px; font-size: 11px; }
  .detail-panel.open { display: block; }
  .prob-row { display: grid; grid-template-columns: 115px 1fr 48px; align-items: center; gap: 6px; margin-bottom: 4px; }
  .prob-bar-bg { background: #101319; height: 6px; border-radius: 3px; overflow: hidden; }
  .prob-bar-fill { height: 100%; background: var(--accent); }
  .prob-bar-fill.danger { background: var(--tier-d); }
  .floating-bar {
    position: fixed; bottom: 16px; right: 20px; left: 310px;
    background: rgba(22, 25, 32, 0.96); border: 1px solid var(--accent);
    border-radius: 10px; padding: 10px 14px; display: flex; flex-wrap: wrap;
    gap: 10px; align-items: center; justify-content: space-between;
    box-shadow: 0 10px 30px rgba(0,0,0,0.5); z-index: 30;
  }
  .toast {
    position: fixed; top: 72px; right: 20px; background: #10b981; color: #06281e;
    padding: 8px 14px; border-radius: 7px; font-weight: 600; display: none; z-index: 40;
  }
  @media (max-width: 900px) {
    .layout { grid-template-columns: 1fr; }
    aside { position: static; max-height: none; border-right: none; border-bottom: 1px solid var(--border); }
    .floating-bar { left: 16px; right: 16px; }
  }
</style>
</head>
<body>
<header>
  <div class="brand">
    <h1>jianying-auto 通用选片评分台</h1>
    <span class="meta" id="headerMeta"></span>
  </div>
  <div class="preset-bar" id="presetBar"></div>
</header>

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
<div class="toast" id="toast"></div>

<script>
const DATA = __EMBEDDED_DATA__;
const RUBRIC = DATA.rubric;
const QMETA = RUBRIC.questions;

let activePreset = DATA.default_preset || Object.keys(RUBRIC.presets)[0];
let workingWeights = {};
let workingPenalties = {};
let workingBonuses = {};
const selectedIds = new Set();

function deepClone(obj) { return JSON.parse(JSON.stringify(obj)); }

function loadPreset(name) {
  activePreset = name;
  const p = RUBRIC.presets[name];
  workingWeights = deepClone(p.weights || {});
  workingPenalties = deepClone(p.penalties || {});
  workingBonuses = deepClone(p.bonuses || {});
  renderPresetBar();
  renderSliders();
  renderAll();
}

function showToast(msg) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.style.display = 'block';
  clearTimeout(el._t);
  el._t = setTimeout(() => { el.style.display = 'none'; }, 2400);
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
    if (a && a.type === 'choice' && cmap[a.choice] !== undefined) {
      bonusTotal += Number(cmap[a.choice]);
    }
  }

  let penaltyTotal = 0;
  for (const [qid, pw] of Object.entries(workingPenalties)) {
    const pwf = Number(pw);
    if (pwf <= 0 || !ans[qid]) continue;
    const prob = Number(ans[qid].noul || 0);
    if (prob >= 0.25) {
      penaltyTotal += pwf * ((prob - 0.25) / 0.75);
    }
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
  let tier = 'D';
  if (vetoReasons.length) {
    tier = 'D';
    finalScore = Math.min(finalScore, 24.0);
  } else if (finalScore >= th.S) tier = 'S';
  else if (finalScore >= th.A) tier = 'A';
  else if (finalScore >= th.B) tier = 'B';
  else if (finalScore >= th.C) tier = 'C';

  return { score_100: finalScore, tier, baseScore, bonusTotal, penaltyTotal, vetoReasons };
}

function choiceLabel(item, qid) {
  const a = (item.answers || {})[qid];
  if (!a) return '-';
  const map = (QMETA[qid] && QMETA[qid].labels_zh) || {};
  return map[a.choice] || a.choice;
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
  document.getElementById('presetDesc').textContent = RUBRIC.presets[activePreset].description || '';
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
    input.oninput = () => {
      obj[qid] = Number(input.value);
      valSpan.textContent = input.value;
      renderAll();
    };
    container.appendChild(row);
  };
  for (const qid of Object.keys(workingWeights)) makeSlider(posWrap, workingWeights, qid, 60);
  for (const qid of Object.keys(workingPenalties)) makeSlider(penWrap, workingPenalties, qid, 60);
}

function populateFilters() {
  const fill = (selId, qid) => {
    const sel = document.getElementById(selId);
    const map = (QMETA[qid] && QMETA[qid].labels_zh) || {};
    for (const [k, v] of Object.entries(map)) {
      const opt = document.createElement('option');
      opt.value = k;
      opt.textContent = v;
      sel.appendChild(opt);
    }
  };
  fill('roleFilter', 'subject_role');
  fill('scaleFilter', 'shot_scale');
  fill('motionFilter', 'camera_motion');
}

function getFilteredScored() {
  const tierF = document.getElementById('tierFilter').value;
  const roleF = document.getElementById('roleFilter').value;
  const scaleF = document.getElementById('scaleFilter').value;
  const motionF = document.getElementById('motionFilter').value;
  const q = document.getElementById('searchInput').value.trim().toLowerCase();
  const onlySel = document.getElementById('onlySelected').checked;
  const sortBy = document.getElementById('sortBy').value;

  const list = DATA.items.map(item => ({ item, sc: scoreItem(item) }));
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

function renderAll() {
  const { all, filtered } = getFilteredScored();
  const counts = { S: 0, A: 0, B: 0, C: 0, D: 0 };
  let totalCost = 0;
  for (const { item, sc } of all) {
    counts[sc.tier] = (counts[sc.tier] || 0) + 1;
    totalCost += Number(item.est_cost_usd || 0);
  }
  document.getElementById('headerMeta').textContent =
    `${DATA.source_dir || ''} · 共 ${all.length} 条片段 · API 成本 $${totalCost.toFixed(5)}`;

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

  for (const { item, sc } of filtered) {
    const ans = item.answers || {};
    const card = document.createElement('div');
    card.className = 'card' + (selectedIds.has(item.clip_id) ? ' selected' : '');

    const warns = [];
    for (const [k, label] of [['is_out_of_focus','虚焦'],['is_shaky','抖动'],['bad_exposure','曝光差'],['has_obstruction_flaw','遮挡/穿帮'],['speech_has_ng','口播NG'],['has_privacy_leak','隐私露出']]) {
      const p = (ans[k] || {}).noul || 0;
      if (p >= 0.45) warns.push(`${label} ${Math.round(p*100)}%`);
    }
    const goods = [];
    for (const [k, label] of [['has_usable_speech','有效人声'],['has_establishing_info','背景交代'],['has_atmosphere_audio','现场氛围']]) {
      const p = (ans[k] || {}).noul || 0;
      if (p >= 0.60) goods.push(`${label} ${Math.round(p*100)}%`);
    }

    const detailRows = Object.entries(QMETA).map(([qid, meta]) => {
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

    card.innerHTML = `
      <div class="thumb-wrap">
        <img src="${item.thumb_rel}" loading="lazy" alt="${item.file}" />
        <span class="tier-badge tier-${sc.tier}">${sc.tier} · ${sc.score_100.toFixed(1)}</span>
        <span class="dur-badge">${item.segment_label ? item.segment_label + ' · ' : ''}${item.duration_sec}s</span>
        <input class="pick-box" type="checkbox" ${selectedIds.has(item.clip_id) ? 'checked' : ''} />
      </div>
      <div class="card-body">
        <div class="filename">
          <span>${item.file}</span>
          <span style="color:var(--muted);font-weight:400;font-size:11px;white-space:nowrap;">${item.size_mb}MB</span>
        </div>
        <div class="tags">
          <span class="tag">${choiceLabel(item, 'subject_role')}</span>
          <span class="tag">${choiceLabel(item, 'shot_scale')}</span>
          <span class="tag">${choiceLabel(item, 'camera_motion')}</span>
          <span class="tag">${choiceLabel(item, 'lighting_env')}</span>
          ${goods.map(g => `<span class="tag good">${g}</span>`).join('')}
          ${warns.map(w => `<span class="tag warn">${w}</span>`).join('')}
        </div>
        <div class="mini-bars">
          <div class="mini-metric">质感<b>${(ans.visual_aesthetics||{}).score_1_5||'-'}</b></div>
          <div class="mini-metric">张力<b>${(ans.action_energy||{}).score_1_5||'-'}</b></div>
          <div class="mini-metric">钩子<b>${(ans.hook_potential||{}).score_1_5||'-'}</b></div>
          <div class="mini-metric">可用<b>${(ans.overall_usability||{}).score_1_5||'-'}</b></div>
        </div>
        <div class="details-toggle">▸ 展开全部 18 项原始概率（基础 ${sc.baseScore.toFixed(1)} + 奖励 ${sc.bonusTotal.toFixed(1)} - 扣分 ${sc.penaltyTotal.toFixed(1)}）</div>
        <div class="detail-panel">${detailRows}</div>
      </div>
    `;

    const chk = card.querySelector('.pick-box');
    const toggleSel = () => {
      if (selectedIds.has(item.clip_id)) selectedIds.delete(item.clip_id);
      else selectedIds.add(item.clip_id);
      renderAll();
    };
    chk.onclick = (e) => { e.stopPropagation(); toggleSel(); };
    card.querySelector('.thumb-wrap').onclick = toggleSel;
    const tog = card.querySelector('.details-toggle');
    const dp = card.querySelector('.detail-panel');
    tog.onclick = () => {
      const open = dp.classList.toggle('open');
      tog.textContent = (open ? '▾ 收起' : '▸ 展开') + `全部 18 项原始概率（基础 ${sc.baseScore.toFixed(1)} + 奖励 ${sc.bonusTotal.toFixed(1)} - 扣分 ${sc.penaltyTotal.toFixed(1)}）`;
    };
    grid.appendChild(card);
  }
  document.getElementById('selectionInfo').innerHTML = `已勾选 <b>${selectedIds.size}</b> 条素材`;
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
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = `catalog_updates_${activePreset}.json`;
  a.click();
  showToast('已导出 catalog_updates.json，可用 catalog_tools.py annotate --updates 回写');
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
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = `selected_${activePreset}.csv`;
  a.click();
};

for (const id of ['tierFilter','roleFilter','scaleFilter','motionFilter','sortBy','onlySelected']) {
  document.getElementById(id).onchange = renderAll;
}
document.getElementById('searchInput').oninput = renderAll;

populateFilters();
loadPreset(activePreset);
</script>
</body>
</html>
"""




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
                "stream=width,height:format=duration",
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
            "size_mb": round(path.stat().st_size / (1024 * 1024), 2),
        }
    except Exception:
        return {
            "duration_sec": 0.0,
            "width": 0,
            "height": 0,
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

    penalty_total = 0.0
    for qid, pw in penalties.items():
        pwf = float(pw)
        if pwf <= 0 or qid not in answers:
            continue
        prob = float(answers[qid].get("noul", 0.0))
        if prob >= 0.25:
            penalty_total += pwf * ((prob - 0.25) / 0.75)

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
    fps: int = 2,
) -> tuple[Path, Path, float]:
    cache_dir.mkdir(parents=True, exist_ok=True)
    thumb_dir.mkdir(parents=True, exist_ok=True)
    stat = src.stat()
    seg_tag = f"{start_sec or 0:.1f}-{seg_dur or 0:.1f}"
    key = hashlib.sha1(
        f"{src.resolve()}|{stat.st_size}|{stat.st_mtime_ns}|{seg_tag}|{max_height}|{fps}".encode()
    ).hexdigest()[:16]
    proxy_path = cache_dir / f"{src.stem}_{key}.mp4"
    thumb_name = f"{hashlib.sha1(clip_id.encode()).hexdigest()[:12]}_{src.stem}.jpg"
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

        audio_tail = ["-c:a", "aac", "-ac", "1", "-ar", "16000", "-b:a", "32k", "-movflags", "+faststart", str(proxy_path)]
        enc_attempts: list[list[str]] = []
        if IS_MAC:
            enc_attempts.append(base_cmd + ["-vf", vf, "-c:v", "h264_videotoolbox", "-b:v", "550k", "-pix_fmt", "yuv420p"] + audio_tail)
        enc_attempts.append(base_cmd + ["-vf", vf, "-c:v", "libx264", "-preset", "veryfast", "-crf", "28", "-pix_fmt", "yuv420p"] + audio_tail)

        last_err = ""
        ok = False
        for cmd in enc_attempts:
            proc = subprocess.run(cmd, capture_output=True, text=True)
            if proc.returncode == 0 and proxy_path.exists() and proxy_path.stat().st_size > 0:
                ok = True
                break
            last_err = proc.stderr.strip()[:300]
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
    fps: int = 2,
) -> dict[str, Any]:
    src = Path(task["abs_path"])
    proxy_path, thumb_path, proxy_sec = build_proxy_and_thumb(
        src=src,
        cache_dir=cache_dir,
        thumb_dir=thumb_dir,
        clip_id=task["clip_id"],
        ffmpeg_bin=ffmpeg_bin,
        ffprobe_bin=ffprobe_bin,
        start_sec=task["start_sec"],
        seg_dur=task["seg_dur"],
        max_height=480,
        fps=fps,
    )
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
        "thumb_rel": f"thumbs/{thumb_path.name}",
        "proxy_sec": proxy_sec,
        "api_sec": api_sec,
        "transport": transport,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "est_cost_usd": est_cost,
        "answers": normalize_rest_answers(resp.get("answers") or {}, rubric["questions"]),
    }


def expand_catalog_tasks(
    clips: list[dict[str, Any]],
    segment_over: float = 180.0,
    segment_sec: float = 45.0,
) -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []
    for c in clips:
        p = Path(c["path"])
        if not p.exists():
            continue
        dur = float(c.get("duration_sec") or 0.0)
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
        elif overwrite_manual and tier != "D" and str(c.get("exclude_reason", "")).startswith("decision_tier_D"):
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
    tasks = expand_catalog_tasks(clips, segment_over=segment_over, segment_sec=segment_sec)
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
    items: list[dict[str, Any]] = [existing[t["clip_id"]] for t in tasks if t["clip_id"] in existing]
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


def _extract_selected_paths_from_draft(draft_or_plan: Path) -> set[str]:
    """Extract normalized file paths & basenames actually used on timeline in plan.json or draft_content.json."""
    data = json.loads(draft_or_plan.read_text(encoding="utf-8-sig"))
    picked: set[str] = set()

    def _add(p_str: str) -> None:
        if not p_str or p_str == "TODO_FILL_GAP":
            return
        picked.add(Path(p_str).name.lower())
        try:
            picked.add(str(Path(p_str).expanduser().resolve()).lower())
        except Exception:
            picked.add(p_str.lower())

    # Case 1: jianying-auto declarative plan.json
    if isinstance(data.get("tracks"), list) and "materials" not in data:
        for tr in data["tracks"]:
            if tr.get("type") == "video":
                for seg in tr.get("segments") or []:
                    _add(str(seg.get("src") or ""))
        return picked

    # Case 2: JianYing draft_content.json (only count materials actually referenced by video track segments)
    used_mids: set[str] = set()
    for tr in data.get("tracks") or []:
        if tr.get("type") == "video":
            for seg in tr.get("segments") or []:
                mid = seg.get("material_id")
                if mid:
                    used_mids.add(str(mid))
    videos = (data.get("materials") or {}).get("videos") or []
    for v in videos:
        vid = str(v.get("id") or "")
        if not used_mids or vid in used_mids:
            _add(str(v.get("path") or ""))
            if v.get("material_name"):
                picked.add(str(v["material_name"]).lower())
    return picked


def calibrate_preset_from_draft(
    raw_decisions_path: Path,
    draft_or_plan_path: Path,
    preset_key: str = "personal_calibrated",
    preset_name_zh: str = "个人历史成片校准预设",
) -> dict[str, Any]:
    """Derive personalized rubric weights by comparing clips used in a finished draft vs unused pool."""
    raw = json.loads(raw_decisions_path.read_text(encoding="utf-8-sig"))
    rubric = raw["rubric"]
    items: list[dict[str, Any]] = raw.get("items") or []
    picked_keys = _extract_selected_paths_from_draft(draft_or_plan_path)

    pos_items: list[dict[str, Any]] = []
    neg_items: list[dict[str, Any]] = []
    for it in items:
        abs_l = str(Path(it["abs_path"]).resolve()).lower() if it.get("abs_path") else ""
        base_l = Path(it.get("file", "")).name.lower()
        if (abs_l and abs_l in picked_keys) or (base_l and base_l in picked_keys):
            pos_items.append(it)
        else:
            neg_items.append(it)

    if not pos_items or not neg_items:
        return {
            "ok": False,
            "error": f"Need both selected ({len(pos_items)}) and unselected ({len(neg_items)}) clips to calibrate.",
            "positive_count": len(pos_items),
            "negative_count": len(neg_items),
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
) -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []
    for p in files:
        rel = str(p.relative_to(root))
        meta = probe_video_meta(p, ffprobe_bin)
        dur = meta["duration_sec"]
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

    if args.catalog:
        cat_path = Path(args.catalog).expanduser().resolve()
        catalog = json.loads(cat_path.read_text(encoding="utf-8-sig"))
        clips = list(catalog.get("clips") or [])
        if args.limit and args.limit > 0:
            clips = clips[: args.limit]
        tasks = expand_catalog_tasks(clips, segment_over=args.segment_over, segment_sec=args.segment_sec)
        source_label = ", ".join(catalog.get("sources") or [str(cat_path)])
        out_dir = Path(args.out_dir).expanduser().resolve() if args.out_dir else (cat_path.parent / "decision_screen")
    elif args.dir:
        root = Path(args.dir).expanduser().resolve()
        if not root.exists():
            print(f"Directory not found: {root}", file=sys.stderr)
            return 2
        limit = None if not args.limit else args.limit
        files = _collect_dir_videos(root, limit, args.sample_balanced, args.files)
        tasks = _expand_dir_tasks(root, files, ffprobe_bin, args.segment_over, args.segment_sec)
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

    existing: dict[str, dict[str, Any]] = {}
    if not args.no_resume and raw_json_path.exists():
        try:
            old = json.loads(raw_json_path.read_text(encoding="utf-8-sig"))
            for it in old.get("items") or []:
                existing[it["clip_id"]] = it
        except Exception:
            pass

    to_run = [t for t in tasks if t["clip_id"] not in existing]
    items: list[dict[str, Any]] = [existing[t["clip_id"]] for t in tasks if t["clip_id"] in existing]
    errors: list[dict[str, str]] = []
    api_questions = build_api_questions(rubric)

    t0 = time.perf_counter()
    if to_run:
        print(
            f"Screening {len(to_run)} clips ({len(api_questions)} dims/clip, cached={len(items)}, workers={args.workers})...",
            flush=True,
        )
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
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
                    args.fps,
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
                except Exception as exc:
                    errors.append({"clip_id": t["clip_id"], "error": str(exc)})
                    print(f"[{done}/{len(to_run)}] ERROR {t['clip_id']}: {exc}", file=sys.stderr, flush=True)

    wall = round(time.perf_counter() - t0, 2)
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
    ps.add_argument("--limit", type=int, default=0, help="Max clips (0 = all).")
    ps.add_argument("--sample-balanced", action="store_true", help="Interleave across subdirectories.")
    ps.add_argument("--segment-over", type=float, default=180.0, help="Auto-split clips > N sec (0 = disable).")
    ps.add_argument("--segment-sec", type=float, default=45.0, help="Segment duration for long clips.")
    ps.add_argument("--resolution", choices=["low", "medium", "high"], default="low")
    ps.add_argument("--fps", type=int, default=2)
    ps.add_argument("--workers", type=int, default=4)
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
    pr.add_argument("--out-dir", help="Optional output directory.")
    pr.add_argument("--no-auto-exclude-d", action="store_true")
    pr.add_argument("--emit-catalog-updates", help="Optional path to write updates.json for jianying-auto annotate.")
    pr.set_defaults(func=cmd_recompute)

    pc = sub.add_parser("calibrate", help="Calibrate personal rubric weights from a finished draft_content.json or plan.json.")
    pc.add_argument("--raw", required=True, help="Path to raw_decisions.json.")
    pc.add_argument("--draft", required=True, help="Path to JianYing draft_content.json or plan.json.")
    pc.add_argument("--preset-key", default="personal_calibrated")
    pc.add_argument("--preset-name", default="个人历史成片校准预设")
    pc.add_argument("-o", "--output", help="Optional standalone addon preset JSON path.")
    pc.add_argument("--merge-into", help="Optional rubric.json path to merge into.")
    pc.set_defaults(func=cmd_calibrate)

    pd = sub.add_parser("dump-rubric", help="Print or save the built-in default rubric.json for editing.")
    pd.add_argument("-o", "--output", help="Optional output file path.")
    pd.set_defaults(func=cmd_dump_rubric)

    return p


def main() -> int:
    if sys.platform == "win32" and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
