---
name: jianying-auto
description: "剪映专业版（JianYing Pro）macOS / Windows 自动化剪辑：默认先用 decision_screener.py 做废片质检与按片型选片，再用 pyJianYingDraft 离线编写与校验草稿，或用 jianying_ui.py 操控剪映界面完成原生效果与导出（不用于 Premiere 或纯 FFmpeg 批量转码）。"
---

# JianYing Pro Automation (macOS & Windows)

Operate **script-first** (timeline authoring in native `pyJianYingDraft`) and **native-first** (JianYing's own capabilities over external filters). Write all task scripts in the current task workspace, keeping this skill directory read-only.

## Environment

- **Python & pinned deps**: macOS `~/.gemini/antigravity/scratch/jianying-auto/.venv/bin/python` (pinned in `requirements.lock.txt`, `pyJianYingDraft 0.3.1` @ `1e228479`); Windows see [references/windows-notes.md](references/windows-notes.md). Run `scripts/check_env.py` to inspect the resolved `skill_dir`, `loaded_script`, active `python` executable, and `pyJianYingDraft_version`.
- **App & Draft root**: macOS `/Applications/VideoFusion-macOS.app` (`com.lemon.lvpro`) and `~/Movies/JianyingPro/User Data/Projects/com.lveditor.draft` (override via `JIANYING_APP` / `JIANYING_DRAFT_ROOT`); Windows paths in [references/windows-notes.md](references/windows-notes.md). Keep client skill symlinks pointing to the tracked repository (`install.sh` / `install.ps1`) so loaded scripts never diverge from the working repo.
- **Media CLI**: `ffmpeg` / `ffprobe` (macOS fallback: `/Applications/VideoFusion-macOS.app/Contents/Resources/ffmpeg`).
- **Helper CLIs** (run `<script> --help` for full flags):
  - `scripts/decision_screener.py`: standalone Gemini Decision 1 footage QC screener, zero-cost video-type preset reranker, calibrator & local WebUI (`screen`, `recompute`, `calibrate`, `dump-rubric`, `serve`).
  - `scripts/media_tools.py`: zero-dependency audiovisual analysis (`probe`, `contact-sheet`, `speech-pauses`, `detect-beats`, `duck-bgm`, `audit-color`, `dissect-ref`, `pick-cover`).
  - `scripts/catalog_tools.py`: semantic footage catalog, narration-to-shot matching & Markdown Footage Gap Report (`init`, `annotate`, `match`).
  - `scripts/subtitle_tools.py`: local-glossary ASR typo proofreader & single-line anti-wrap splitter/shrinker (`process`, `fix`, `single-line`).
  - `scripts/build_from_plan.py`: declarative JSON-to-draft builder (`--schema`, `--dry-run`, `--glossary`, `--leaders`, auto `sync-info` + `validate`).
  - `scripts/plan_tools.py`: single-shot hot-swap & unused alternative clip recommender (`list-shots`, `replace-shot`, `suggest-alternatives`).
  - `scripts/draft_tools.py`: `sync-info`, `validate`, `inspect`, `search-enum`, `list-word-arts`, `list-music`, `remap-paths`, `pack-draft`, `qc-mp4`, `check-leaders`.
  - `scripts/jianying_ui.py`: zero-token local UI bridge over `cua-driver` CLI (including `preview-frames`; fall back to `cua-driver` MCP only for unlisted UI surfaces).

## Guardrails

- **Native-first**: Apply stabilization, color grading, beauty, matting, denoise, transitions, filters, effects, and subtitles via JianYing native params (`pyJianYingDraft` first, then `jianying_ui.py`). Disclose any native gap explicitly before proposing manual UI work or user-approved FFmpeg preprocessing.
- **Native word-art (花字) first & NO default black-box text**: Titles, chapter cards, callout tags, and stylized captions MUST default to **JianYing native word-art (`花字`)** — first inspect locally cached native word-arts via `draft_tools.py list-word-arts` and pass `"word_art": "<effect_id>"` in `plan.json` `text_styles`, or pick/apply native 花字 in JianYing (`jianying_ui.py add-resource --tab 文本` → `花字`) when none are cached locally yet. **Hard prohibition on default dark/black text background boxes**: NEVER attach `background` (`TextBackground` black/dark rectangle) to titles or subtitles by default; only use `background` when the user explicitly asks for a news ticker, nameplate card, or dark pill box (with `"allow_background": true`).
- **JianYing music library first for BGM**: Whenever the user does not supply a custom BGM file, source BGM from **JianYing's native music library** first — inspect locally cached tracks via `draft_tools.py list-music --probe` (`Cache/music`) or browse/import from JianYing UI `音频 → 音乐库` (`jianying_ui.py add-resource --tab 音频 --category 音乐库`). Confirm the selected track (and surface any `不可商用` notice) with the user; NEVER synthesize placeholder FFmpeg/synth music or pull random untrusted web audio unless the user explicitly asks for it.
- **Script-first & Focus-Guard**: Author all cutting, tracks, subtitles, fonts, positions, voiceover alignment, BGM, keyframes, and templates offline in Python (`plan.json` + `build_from_plan.py`). **Hard redline**: if an opened draft needs **2 or more edits** to subtitles, fonts, text positions, voiceover sync, or BGM, **immediately rebuild a fresh draft offline from `plan.json`**—NEVER patch them one-by-one in JianYing GUI. Reserve `jianying_ui.py` strictly for UI-only native features and export.
- **No ad-hoc `cua_call` scripts & single-shot `batch` UI execution**: NEVER write ad-hoc inline Python scripts calling `cua_call("bring_to_front" / "click" / "hotkey")` directly (which bypass Focus-Guard and burn context tokens on step-by-step screenshots). Whenever **2 or more UI actions** are required, author one declarative `ops.json` and execute them in a single process via `jianying_ui.py --allow-foreground batch --ops ops.json` (with `--dry-run`, atomic checkpoints, and `--resume`). Inspect at most **one** tiled `preview-frames` QC sheet after the batch finishes.
- **Cross-process Focus-Guard lock**: Focus-Guard is enforced directly inside `cua_call()` before every foreground pointer/keyboard action and persists a cross-process pause lock on exit code `2` (`user_left_foreground` / `user_moved_mouse` / `focus_paused_lock`). Once paused, subsequent commands refuse to steal focus back; stop immediately, report `completed`/`remaining` and `checkpoint_file`, and only pass `--resume-focus` (with `batch --resume`) after explicit user confirmation.
- **Batch-first & native shortcuts**: When an action applies to multiple clips, multi-select all targets once (`--clips` / `--exclude` — automatically disabling `Cmd/Ctrl+A` whenever non-video tracks exist so text/audio tracks are never mixed into video selection) and apply the toggle or edit in a single pass; use adjustment layers (`调节片段`) or attribute copy/paste for shared grading, and prefer native shortcuts (`Shift+Z`, `Cmd/Ctrl+E`) over toolbar hunting.
- **Direct numeric input (clipboard paste only)**: For every slider parameter with an adjacent numeric box, use `set-param` (mandatory clipboard sentinel focus-probe → `Cmd/Ctrl+A` → clipboard `Cmd/Ctrl+V` → `Return`; never sends `Backspace`, raw `-`, or `▲/▼` steps).
- **Offline-first for transforms**: Author deterministic crop/scale/position edits (`clip.ty`, `zoom`) in `plan.json` rather than UI SpinBoxes; use `set-param --verify` only when UI input is unavoidable.
- **Idempotent toggles & default VIP**: Use `--state on|off` (default `on`, cyan checkbox centroid + post-click verification) so enabled features are never toggled off. Assume the user's JianYing account has active VIP membership by default—never probe, check, or block VIP features unless the user explicitly states they do not have VIP.
- **Copyright & commercial-use reminders (all assets, remind don't hard-block)**: Applies across **all asset types**—fonts, BGM/music, SFX, stickers, text/word-art templates, effects/filters/transitions, templates, and stock/online images or video. Prefer explicitly free-for-commercial-use or commercial-licensed assets by default (e.g. 思源系列, 阿里巴巴普惠体, 站酷免费商用系列, HarmonyOS Sans, MiSans, 得意黑, 台北黑体; JianYing `可商用` music/SFX/templates). **Do not hard-block or apply a one-size-fits-all ban**: whenever a selected asset is marked `不可商用` (e.g. JianYing preview bar `正在预览 — … 不可商用 ⓘ` or `add-resource` returning `"commercial_status": "non_commercial"`) or has uncertain commercial licensing, proactively remind the user (`⚠️ 版权提醒`) and offer commercial-safe alternatives so the user decides whether to keep or swap.
- **Immutable drafts & persistent generated assets**: JianYing encrypts `draft_info.json` / `draft_meta_info.json` on save, making post-open path patching impossible. Author new drafts with `allow_replace=False`, store generated/preprocessed assets (`assets/`, `processed/`, `plan.json`, plaintext backups) in a persistent directory decoupled from raw Desktop footage (e.g. `~/Movies/JianyingPro/User Data/LocalAssets/<project>/`), and back up plaintext `draft_content.json` + `draft_info.json` before opening in JianYing.

## Workflow

### 0. First-run hardware wizard (once per machine)
- On a new machine (or whenever `~/.jianying-auto/profile.json` does not exist yet), run `scripts/check_env.py --probe-hardware --json` BEFORE heavy screening, FFmpeg batching, or UI automation.
- If `profile_initialized` is `false`, review the detected hardware (`CPU`, `RAM`, `GPU`, `FFmpeg hwaccels`, `cua-driver`) and `recommended_profile` (`lite` / `standard` / `performance`), briefly present the hardware summary + recommended tier to the user (or confirm if borderline), and persist it via `scripts/check_env.py --init-wizard --set-profile <tier>`.
- If the active profile is **`lite`** (low-spec machine), read [references/low-spec.md](references/low-spec.md) and operate in low-spec mode: `decision_screener.py` auto-uses `--low-spec` (`1` worker, low-priority FFmpeg, `360p@0.5fps`, Windows hwaccel probe), use static `review.html` instead of daemon `serve`, default drafts to `1080p@30fps`, stay offline-only (skip `jianying_ui.py` / `cua-driver`), and offer `pack-draft` / JianYing cloud draft handoff if local export struggles.

### 1. Probe & analyze
- **Default first pass — Waste-clip QC, then rank by video type**: whenever given a raw footage folder (> 3 clips, unless the user explicitly skips screening), run `scripts/decision_screener.py screen --dir "<raw_dir>" --preset qc_cleanup --out-dir "<out_dir>" --emit-catalog-updates "<out_dir>/updates.json"` FIRST to filter out `D`-tier and hard-vetoed waste clips before generating contact sheets or spending multimodal vision tokens. Then run `scripts/decision_screener.py recompute --raw "<out_dir>/raw_decisions.json" --preset <preset>` at zero API cost using the target video type (`promo_hype`, `event_recap`, `talking_head`, `broll_clean`, or `qc_cleanup`), and pass only `S`/`A` (and needed top `B`) clips downstream; see [references/decision-screening.md](references/decision-screening.md).
- Run `scripts/media_tools.py` instead of writing ad-hoc FFmpeg scripts: `probe` for metadata, `contact-sheet` for visual culling, `speech-pauses` for talking-head cut points, `detect-beats` + `duck-bgm` for beat-synced BGM, `audit-color` for multi-camera exposure/saturation offsets, and `dissect-ref` when replicating an exemplar reference video's pacing.
- For large footage pools or script-driven B-roll assembly, run `scripts/catalog_tools.py init` → `annotate` → `match --gap-report gaps.md` to match shots semantically and immediately surface any missing footage requirements instead of stuffing unrelated clips.
- Verify every transition, filter, effect, font, and animation enum via `draft_tools.py search-enum <keyword> --category <cat>`; inspect locally cached JianYing native word-arts via `draft_tools.py list-word-arts` and cached JianYing music library tracks via `draft_tools.py list-music --probe` before authoring `plan.json`.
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
- For 2+ UI actions (e.g. `open` → `zoom-fit` → `toggle-panel` → `set-param` → `preview-frames`), write one `ops.json` and run `jianying_ui.py --allow-foreground batch --ops ops.json` in a single invocation instead of chaining step-by-step commands and screenshots.
- If `jianying_ui.py` exits with code `2` (`user_left_foreground`, `user_moved_mouse`, or `focus_paused_lock`), stop all UI calls immediately, report `completed`, `remaining`, and `checkpoint_file`, and wait for user confirmation before resuming with `--resume-focus` + `batch --resume`.
- Use `jianying_ui.py preview-frames -o preview.png` to inspect rendered canvas frames before export, and run `draft_tools.py qc-mp4 "<exported.mp4>" --json` after export to verify duration, resolution, fps, black/frozen frames, silence gaps, and EBU R128 loudness/true-peak.
- For unlisted UI surfaces, run `jianying_ui.py inspect-ui` first; fall back to `cua-driver` MCP only when needed (and call `end_session` on finish).
- **Done when**: target UI commands return `"ok": true` (or cleanly pause on user focus switch), and `qc-mp4` reports `PASS` (or disclosed `WARN`).

### 5. Report
- Deliver: draft name, absolute path, total duration, resolution/fps, track summary, `validate` / `qc-mp4` result, any footage gaps (`gaps.md`), native items left manual, any `不可商用` / uncertain-license asset reminders (fonts, BGM, SFX, stickers, templates, stock media), and (for social publishing) optional cover picks (`media_tools.py pick-cover`) + 3–5 cover title options per [references/title-examples.md](references/title-examples.md). Ask whether to open JianYing or proceed to UI/export.

## Branch references

Read the matching reference only when the task enters that branch:
- **First-run hardware wizard & low-spec (`lite`) mode (`check_env.py`, `--low-spec`, offline-only drafts)**: [references/low-spec.md](references/low-spec.md).
- **Gemini Decision 1 waste-clip QC, video-type presets, cross-machine API setup & local WebUI (`decision_screener.py`)**: [references/decision-screening.md](references/decision-screening.md).
- **Declarative `plan.json` schema, subtitle rules & leader protocol redline (`build_from_plan.py`)**: [references/plan-schema.md](references/plan-schema.md).
- **Cover title archetypes, Douyin safe-zone guidelines & team hit examples**: [references/title-examples.md](references/title-examples.md).
- **UI automation labels, batch CLI examples, shortcuts & Focus-Guard contract**: [references/ui-index.md](references/ui-index.md).
- **Windows 10/11 paths, Mac→Win11 render handoff, WinRT OCR fallback & Session 0 Focus-Guard**: [references/windows-notes.md](references/windows-notes.md).
- **Video transcoding, LED PWM de-flickering, stabilization handles, persistent assets & macOS CLI gaps**: [references/macos-pitfalls.md](references/macos-pitfalls.md).
- **BGM smooth ducking, `acrossfade` & local JianYing music cache**: [references/macos-pitfalls.md](references/macos-pitfalls.md).
- **Talking-head / interview auditioning, micro-fades & B-roll cut-covering**: [references/macos-pitfalls.md](references/macos-pitfalls.md).
