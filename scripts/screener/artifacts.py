"""CSV, JSON, and HTML outputs for footage ranking."""
from __future__ import annotations

import csv
import json
from pathlib import Path
import tempfile
import time
from typing import Any

if '.' in __package__:
    from ..jy_core import fs_atomic
else:
    from jy_core import fs_atomic
from .rubric import (
    compute_preset_score,
)
from .webui_template import (
    DEFAULT_REVIEW_HTML_TEMPLATE,
)

_CSV_FIELDS = (
    'tier', 'score_100', 'catalog_id', 'file', 'segment', 'duration_sec', 'size_mb',
    'shot_scale', 'camera_motion', 'subject_role', 'lighting_env', 'visual_aesthetics_1_5',
    'action_energy_1_5', 'hook_potential_1_5', 'overall_usability_1_5', 'p_blur', 'p_shaky',
    'p_bad_exposure', 'p_dead', 'p_obstruction', 'p_speech', 'p_speech_ng', 'p_atmosphere',
    'p_establishing', 'p_privacy', 'veto_reasons', 'detail_review', 'src_fps', 'can_slowmo',
    'suggested_slowmo_speed', 'input_tokens', 'est_cost_usd', 'abs_path', 'review_conflict',
)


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
                "review_conflict": bool(preset_name == "qc_cleanup" and sc["tier"] == "D"
                    and any(k in rubric["presets"] and compute_preset_score(it, rubric, k)["tier"] in ("S","A","B")
                            for k in ("event_recap", "promo_hype"))),
            }
        )
    tpl = template_path.read_text(encoding="utf-8") if (template_path and template_path.exists()) else DEFAULT_REVIEW_HTML_TEMPLATE
    data_js = json.dumps(payload, ensure_ascii=False).replace("</script>", "<\\/script>")
    with tempfile.TemporaryDirectory(prefix=".jy-reports-", dir=out_dir) as tmp:
        stage = Path(tmp)
        raw_stage, csv_stage, html_stage = (stage / p.name for p in (raw_json, csv_path, html_path))
        raw_stage.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        with csv_stage.open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=_CSV_FIELDS)
            writer.writeheader()
            writer.writerows(rows)
        html_stage.write_text(tpl.replace("__EMBEDDED_DATA__", data_js), encoding="utf-8")
        fs_atomic.publish_staged_files([(csv_stage, csv_path), (html_stage, html_path), (raw_stage, raw_json)])

    return raw_json, csv_path, html_path
