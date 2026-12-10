# Gemini Decision 1 Footage QC & Type-Based Screening

`scripts/decision_screener.py` is a standalone, zero-dependency (Python 3.10+ stdlib) pre-screening module inside `jianying-auto`. It uses the Gemini Decisions API (`gemini-decision-1`, 0 output tokens, `$0.10 / 1M` input tokens) to evaluate every raw clip once across 18 universal atomic dimensions, then re-ranks clips locally at zero API cost for any target video genre.

## Cross-Machine Prerequisites

1. **Python & FFmpeg**: Python 3.10+ and `ffmpeg` / `ffprobe` on `PATH` (macOS auto-enables `-hwaccel videotoolbox` when available; Windows/Linux fall back cleanly to software encoding).
2. **Gemini API Key** (resolved in order, never logged):
   - `--api-key <key>` CLI flag
   - `GEMINI_API_KEY` environment variable (recommended on Windows / Linux / CI)
   - macOS Keychain entry saved by `gemini-api configure` (service `gemini-api`, account `api-key`)

## Default 3-Stage Workflow

Whenever given a raw footage folder (> 3 clips, unless the user explicitly skips screening):

### Stage 1: Full-Pool Waste-Clip QC (`screen --preset qc_cleanup`)

Run one pass over the raw directory BEFORE generating contact sheets or inspecting all clips with multimodal vision:

```bash
python3 scripts/decision_screener.py screen \
  --dir "<raw_footage_dir>" \
  --preset qc_cleanup \
  --out-dir "<runs_root>/<project_name>" \
  --emit-catalog-updates "<runs_root>/<project_name>/updates.json"
```

- On Windows PowerShell, use `python scripts\decision_screener.py ...`.
- Key outputs in `<runs_root>/<project_name>/`:
  - `raw_decisions.json`: cached 18-dimension atomic scores (reused by `recompute` at zero API cost; automatic resume requires a matching source version, segment range, and scoring inputs; legacy unsigned scores are still usable for offline recompute).
  - `ranking_qc_cleanup.csv`: ranked clips with tier (`S`/`A`/`B`/`C`/`D`) and hard-veto flags.
  - `updates.json`: ready to merge into `catalog_tools.py annotate --catalog catalog.json --updates updates.json`.
  - `review.html` + `thumbs/` + `.proxy_cache/`: offline review sheet and preview cache.
- **Default exclusion rule**: Drop all `D`-tier clips and hard-vetoed waste clips (`is_accidental_dead >= 0.75`, `is_out_of_focus >= 0.80`, `is_shaky >= 0.85`). Do not spend multimodal vision tokens inspecting excluded waste clips.

### Stage 2: Zero-Cost Rerank by Video Type (`recompute`)

Map the user's target video genre to the matching built-in weight preset and rerank locally from `raw_decisions.json` (0 API calls, finishes in < 1s):

| Video Type / Goal | `--preset` | Ranking Focus |
|---|---|---|
| Pure waste removal / initial QC | `qc_cleanup` | Rejects out-of-focus, severe shake, black/blown exposure, accidental recordings |
| Hype montage / sports / promo | `promo_hype` | Peak action, visual tension, opening hook, energy/atmosphere |
| Event recap / ceremony / Vlog | `event_recap` | Clear subject, stable framing, shot variety, narrative readability |
| Talking head / interview / tutorial | `talking_head` | Face/eye focus, skin exposure, locked framing, speaker expression |
| Scenery / B-roll / slow-mo cutaways | `broll_clean` | High stability, clean composition, lighting/color aesthetics |

```bash
python3 scripts/decision_screener.py recompute \
  --raw "<runs_root>/<project_name>/raw_decisions.json" \
  --preset "<target_preset>" \
  --emit-catalog-updates "<runs_root>/<project_name>/updates.json"
```

- Optional topic-specific questions or custom preset weights can be supplied via `--addon <addon.json>` or `--rubric <rubric.json>` (inspect defaults with `scripts/decision_screener.py dump-rubric`).

### Stage 3: Head-Clip Editing, WebUI Review & Calibration

1. **Downstream editing**: Only send `S` / `A` clips (plus top `B` clips if needed to hit target duration) to `scripts/media_tools.py contact-sheet` / keyframe inspection for exact in/out points, beat sync, and `plan.json` -> `scripts/build_from_plan.py`.
2. **Optional local WebUI with multi-project switcher & in-browser video preview** (HTTP `206 Range` seeking + auto H.264 proxy fallback):
   ```bash
   python3 scripts/decision_screener.py serve \
     --host 127.0.0.1 --port 18765 \
     --runs-root "<runs_root>"
   ```
3. **Optional personal weight calibration** once you have a finished timeline/draft:
   ```bash
   python3 scripts/decision_screener.py calibrate \
     --raw "<runs_root>/<project_name>/raw_decisions.json" \
     --picked "<picked_list_or_plan_or_draft_content.json>" \
     --out "<project_dir>/calibrated_rubric.json"
   ```
