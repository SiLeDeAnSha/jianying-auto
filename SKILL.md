---
name: jianying-auto
description: "剪映专业版（JianYing Pro）macOS / Windows 自动化剪辑：用 pyJianYingDraft 离线编写与校验草稿，或用 jianying_ui.py 操控剪映界面完成原生效果与导出（不用于 Premiere 或纯 FFmpeg 批量转码）。"
---

# JianYing Pro Automation (macOS & Windows)

Operate **script-first** (timeline authoring in native `pyJianYingDraft`) and **native-first** (JianYing's own capabilities over external filters). Write all task scripts in the current task workspace, keeping this skill directory read-only.

## Environment

- **Python**: macOS `~/.gemini/antigravity/scratch/jianying-auto/.venv/bin/python` (use for all probe/contact-sheet/draft scripts); Windows see [references/windows-notes.md](references/windows-notes.md).
- **App & Draft root**: macOS `/Applications/VideoFusion-macOS.app` (`com.lemon.lvpro`) and `~/Movies/JianyingPro/User Data/Projects/com.lveditor.draft` (override via `JIANYING_APP` / `JIANYING_DRAFT_ROOT`); Windows paths in [references/windows-notes.md](references/windows-notes.md).
- **Media CLI**: `ffmpeg` / `ffprobe` (macOS fallback: `/Applications/VideoFusion-macOS.app/Contents/Resources/ffmpeg`).
- **Helper CLIs** (run `<script> --help` for full flags):
  - `scripts/media_tools.py`: zero-dependency audiovisual analysis (`probe`, `contact-sheet`, `speech-pauses`, `detect-beats`, `duck-bgm`, `audit-color`, `dissect-ref`, `pick-cover`).
  - `scripts/catalog_tools.py`: semantic footage catalog, narration-to-shot matching & Markdown Footage Gap Report (`init`, `annotate`, `match`).
  - `scripts/subtitle_tools.py`: local-glossary ASR typo proofreader & single-line anti-wrap splitter/shrinker (`process`, `fix`, `single-line`).
  - `scripts/build_from_plan.py`: declarative JSON-to-draft builder (`--schema`, `--dry-run`, `--glossary`, `--leaders`, auto `sync-info` + `validate`).
  - `scripts/plan_tools.py`: single-shot hot-swap & unused alternative clip recommender (`list-shots`, `replace-shot`, `suggest-alternatives`).
  - `scripts/draft_tools.py`: `sync-info`, `validate`, `inspect`, `search-enum`, `remap-paths`, `pack-draft`, `qc-mp4`, `check-leaders`.
  - `scripts/jianying_ui.py`: zero-token local UI bridge over `cua-driver` CLI (including `preview-frames`; fall back to `cua-driver` MCP only for unlisted UI surfaces).

## Guardrails

- **Native-first**: Apply stabilization, color grading, beauty, matting, denoise, transitions, filters, effects, and subtitles via JianYing native params (`pyJianYingDraft` first, then `jianying_ui.py`). Disclose any native gap explicitly before proposing manual UI work or user-approved FFmpeg preprocessing.
- **Script-first & Focus-Guard**: Author all cutting, tracks, subtitles, keyframes, and templates offline in Python; reserve `jianying_ui.py` for UI-only native features and export. Pass `--allow-foreground` only when authorized, and keep `Focus-Guard` enabled (no virtual-display workarounds): activate JianYing at most once at task start, and yield immediately on exit code `2` (`user_left_foreground` or `user_moved_mouse`, with `completed`/`remaining` progress) whenever the user switches away or moves the mouse.
- **Batch-first & native shortcuts**: When an action applies to multiple clips, multi-select all targets once (`--clips` / `--exclude` — auto-optimizing with `Cmd/Ctrl+A` invert-deselect and `Shift+click` runs on long timelines) and apply the toggle or edit in a single pass; use adjustment layers (`调节片段`) or attribute copy/paste for shared grading, and prefer native shortcuts (`Shift+Z`, `Cmd/Ctrl+E`) over toolbar hunting.
- **Direct numeric input**: For every slider parameter with an adjacent numeric box, type the exact value directly via `set-param` (double-click input field → type → Return); never step `▲/▼` buttons or drag sliders.
- **Offline-first for transforms**: Author deterministic crop/scale/position edits (`clip.ty`, `zoom`) in `plan.json` rather than UI SpinBoxes; use `set-param --verify` only when UI input is unavoidable.
- **Idempotent toggles & default VIP**: Use `--state on|off` (default `on`, cyan checkbox centroid + post-click verification) so enabled features are never toggled off. Assume the user's JianYing account has active VIP membership by default—never probe, check, or block VIP features unless the user explicitly states they do not have VIP.
- **Licensed fonts only**: Use explicitly free-for-commercial-use fonts (e.g. 思源系列, 阿里巴巴普惠体, 站酷免费商用系列, HarmonyOS Sans, MiSans, 得意黑, 台北黑体) or built-in JianYing fonts covered by the user's active membership (`draft_tools.py search-enum <kw> --category font`). Flag any commercial font risk for explicit approval before use.
- **Immutable drafts & persistent generated assets**: JianYing encrypts `draft_info.json` / `draft_meta_info.json` on save, making post-open path patching impossible. Author new drafts with `allow_replace=False`, store generated/preprocessed assets (`assets/`, `processed/`, `plan.json`, plaintext backups) in a persistent directory decoupled from raw Desktop footage (e.g. `~/Movies/JianyingPro/User Data/LocalAssets/<project>/`), and back up plaintext `draft_content.json` + `draft_info.json` before opening in JianYing.

## Workflow

### 1. Probe & analyze
- Run `scripts/media_tools.py` instead of writing ad-hoc FFmpeg scripts: `probe` for metadata, `contact-sheet` for visual culling, `speech-pauses` for talking-head cut points, `detect-beats` + `duck-bgm` for beat-synced BGM, `audit-color` for multi-camera exposure/saturation offsets, and `dissect-ref` when replicating an exemplar reference video's pacing.
- For large footage pools or script-driven B-roll assembly, run `scripts/catalog_tools.py init` → `annotate` → `match --gap-report gaps.md` to match shots semantically and immediately surface any missing footage requirements instead of stuffing unrelated clips.
- Verify every transition, filter, effect, font, and animation enum via `draft_tools.py search-enum <keyword> --category <cat>`.
- Identify capabilities requiring `jianying_ui.py` and disclose any native gaps upfront.
- **Done when**: all input metadata, cut/beat/color measurements, footage gaps, and enum names are tool-verified, and every native gap is disclosed.

### 2. Author draft & sync `draft_info.json`
- **Preferred (declarative)**: write a structured `plan.json` (see [references/plan-schema.md](references/plan-schema.md) or run `build_from_plan.py --schema`) and run `build_from_plan.py --plan plan.json` (deterministic `pyJianYingDraft 0.3.1` generation, auto `add_transition` ordering, auto `sync-info` + `validate`).
- **Editorial guardrails in `plan.json`**: configure `subtitle_rules` (or pass `--glossary`) for local-glossary typo correction & single-line anti-wrap (auto-split/shrink), and `leaders` / `--leaders` for government/conference videos so official protocol ordering and verbatim titles are hard-verified before writing files.
- **Single-shot revision**: when asked to swap one clip, use `scripts/plan_tools.py suggest-alternatives` + `replace-shot --at <sec> --build` instead of rewriting the whole script.
- **Custom Python fallback**: only when custom programmatic generation is required, use `DraftFolder` + `script.append_track(draft.TrackSpec(TrackType.video))`, integer microseconds `int(round(sec * 1_000_000))`, `add_transition(...)` **before** `add_segment(...)`, and run `draft_tools.py sync-info "<draft_dir>"` after `script.save()`.
- Store preprocessed media in a persistent non-Desktop asset root (e.g. `~/Movies/JianyingPro/User Data/LocalAssets/<project>/`) with absolute paths so reorganizing raw footage folders never breaks generated clips, BGM, or overlays.
- **Done when**: builder exits 0 with `sync-info` `OK` and `validate` `PASS`.

### 3. Static verify & optional cross-machine handoff
- Confirm `draft_tools.py validate "<draft_dir>"` returns `PASS` (valid JSON, non-empty tracks, duration > 0, all media paths exist, 0 same-track overlaps).
- **Mac → Windows 11 GPU render (optional)**: use `draft_tools.py remap-paths` (shared NAS/SMB prefix swap) or `draft_tools.py pack-draft --target-root "D:\Render\<name>"` (self-contained portable bundle) so Windows JianYing opens with zero broken media links.

### 4. JianYing UI, visual preview & export (only when UI-only native features or export are needed)
- Read [references/ui-index.md](references/ui-index.md) before invoking `scripts/jianying_ui.py`; confirm resolution, fps, and output directory with the user before exporting.
- If `jianying_ui.py` exits with code `2` (`user_left_foreground`), stop all UI calls immediately, report what completed vs. remained, and wait for user confirmation before resuming.
- Use `jianying_ui.py preview-frames -o preview.png` to inspect rendered canvas frames before export, and run `draft_tools.py qc-mp4 "<exported.mp4>" --json` after export to verify duration, resolution, fps, black/frozen frames, silence gaps, and EBU R128 loudness/true-peak.
- For unlisted UI surfaces, run `jianying_ui.py inspect-ui` first; fall back to `cua-driver` MCP only when needed (and call `end_session` on finish).
- **Done when**: target UI commands return `"ok": true` (or cleanly pause on user focus switch), and `qc-mp4` reports `PASS` (or disclosed `WARN`).

### 5. Report
- Deliver: draft name, absolute path, total duration, resolution/fps, track summary, `validate` / `qc-mp4` result, any footage gaps (`gaps.md`) or native items left manual, and (for social publishing) optional cover picks (`media_tools.py pick-cover`) + 3–5 cover title options per [references/title-examples.md](references/title-examples.md). Ask whether to open JianYing or proceed to UI/export.

## Branch references

Read the matching reference only when the task enters that branch:
- **Declarative `plan.json` schema, subtitle rules & leader protocol redline (`build_from_plan.py`)**: [references/plan-schema.md](references/plan-schema.md).
- **Cover title archetypes, Douyin safe-zone guidelines & team hit examples**: [references/title-examples.md](references/title-examples.md).
- **UI automation labels, batch CLI examples, shortcuts & Focus-Guard contract**: [references/ui-index.md](references/ui-index.md).
- **Windows 10/11 paths, Mac→Win11 render handoff, WinRT OCR fallback & Session 0 Focus-Guard**: [references/windows-notes.md](references/windows-notes.md).
- **Video transcoding, LED PWM de-flickering, stabilization handles, persistent assets & macOS CLI gaps**: [references/macos-pitfalls.md](references/macos-pitfalls.md).
- **BGM smooth ducking, `acrossfade` & local JianYing music cache**: [references/macos-pitfalls.md](references/macos-pitfalls.md).
- **Talking-head / interview auditioning, micro-fades & B-roll cut-covering**: [references/macos-pitfalls.md](references/macos-pitfalls.md).
