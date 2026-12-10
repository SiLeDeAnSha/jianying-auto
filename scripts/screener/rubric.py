"""Question schema, scoring policy, and footage ranking."""
from __future__ import annotations

import json
import math
from pathlib import Path
import re
from typing import Any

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

def fmt_tc(sec: float) -> str:
    total = max(0, int(round(sec)))
    m, s = divmod(total, 60)
    h, m = divmod(m, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"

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
