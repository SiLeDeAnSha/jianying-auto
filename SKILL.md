---
name: jianying-auto
description: "剪映专业版（JianYing Pro）macOS 自动化剪辑：用原生 pyJianYingDraft 编写/检视草稿，或用 cua-driver 操控剪映界面执行原生效果与导出。"
---

# JianYing Pro macOS Automation

Operate **script-first** (timeline authoring in native `pyJianYingDraft`) and **native-first** (JianYing's own features over external filters). Write all task scripts in the current task workspace, keeping this skill directory read-only.

## Environment

- **Python**: `~/.gemini/antigravity/scratch/jianying-auto/.venv/bin/python` (CPython 3.12 + `pyJianYingDraft` + `pymediainfo`). Run every Python command with this interpreter.
- **App**: `/Applications/VideoFusion-macOS.app` (`bundle_id`: `com.lemon.lvpro`).
- **Draft root**: `~/Movies/JianyingPro/User Data/Projects/com.lveditor.draft` unless the user specifies another path.
- **Media CLI**: `/opt/homebrew/bin/ffmpeg` and `ffprobe` (fallback when absent: `/Applications/VideoFusion-macOS.app/Contents/Resources/ffmpeg`).
- **Helper CLIs**:
  - Draft tools: `~/.gemini/config/skills/jianying-auto/scripts/draft_tools.py` (`sync-info`, `validate`, `inspect`, `search-enum`; run `--help` for flags).
  - Zero-token UI bridge: `~/.gemini/config/skills/jianying-auto/scripts/jianying_ui.py` (`status`, `restart`, `open`, `stop`, `zoom-fit`, `seek`, `export`, `stabilize`, `auto-captions`, plus universal primitives `inspect-ui`, `add-resource` [with `--at` / `--at-clip`], `toggle-panel`, `set-param`; pass `--allow-foreground` only when the user explicitly authorizes foreground UI takeover).
- **GUI driver**: `cua-driver` MCP when mounted; otherwise `~/.local/bin/cua-driver call <tool> '<json>'` (stateless per CLI call—batch UI actions into `run_steps` targeted by `role` + `name`).

## Guardrails

- **Native-first**: Apply stabilization, color grading, beauty/body, matting, denoise, transitions, filters, effects, and subtitles through JianYing's own native capabilities (`pyJianYingDraft` native params first, then `cua-driver` UI controls). Never silently substitute FFmpeg filters for a native JianYing capability; explicitly disclose any native gap and let the user choose manual UI handling or confirmed FFmpeg preprocessing.
- **Script-first & no focus stealing**: Build all cutting, track assembly, subtitles, keyframes, and template replacement in Python via `pyJianYingDraft` (zero UI disturbance); reserve `jianying_ui.py` strictly for UI-only native features and export, and never pass `--allow-foreground` unless the user explicitly authorizes foreground UI takeover.
- **Encrypted-draft safety**: Once JianYing Pro opens and saves a draft on macOS, `draft_info.json` becomes encrypted. Author edits as a new draft name (`allow_replace=False`); back up any unencrypted existing draft directory before modifying it.

## Workflow

### 1. Probe & plan
- Inspect every input clip with `ffprobe` (`-select_streams v:0` for dimensions/fps, `stderr=subprocess.DEVNULL` when parsing duration).
- Resolve every transition, filter, effect, font, and animation enum against the installed library with `draft_tools.py search-enum <keyword> --category <cat>`.
- Identify every requested capability that lacks a `pyJianYingDraft` API and plan its `cua-driver` UI step (or flag the gap to the user before coding).
- **Done when**: every input's duration/resolution/fps and every enum name are tool-verified, and any unavailable native capability is disclosed.

### 2. Author draft & sync `draft_info.json`
- Construct drafts through `DraftFolder` using `script.append_track(draft.TrackSpec(TrackType.video))` (`pyJianYingDraft 0.3.1` API) and integer microseconds `int(round(sec * 1_000_000))` for every start time and duration.
- Call `VideoSegment.add_transition(...)` **before** `script.add_segment(seg, track)` so transitions register in `materials.transitions`.
- Store any preprocessed media under `<task_dir>/assets/` or `<task_dir>/processed/` and write absolute paths into the draft.
- After `script.save()`, sync `draft_content.json` to macOS JianYing's native file:
  ```bash
  ~/.gemini/antigravity/scratch/jianying-auto/.venv/bin/python \
    ~/.gemini/config/skills/jianying-auto/scripts/draft_tools.py sync-info "<draft_dir>"
  ```
- **Done when**: the script exits 0 and `sync-info` reports `OK` without overwriting an encrypted `draft_info.json`.

### 3. Static verify
- Run `draft_tools.py validate "<draft_dir>"`.
- **Done when**: `validate` returns `PASS` (valid JSON, non-empty tracks, duration > 0, every referenced media path exists on disk, 0 same-track overlaps).

### 4. JianYing UI & export (only when UI-only native features or export are needed)
- **Standard & universal UI actions (0-token CLI first)**: run `python3 ~/.gemini/config/skills/jianying-auto/scripts/jianying_ui.py` (`status`, `restart`, `open`, `zoom-fit`, `seek`, `export`, `stabilize`, `auto-captions`, `add-resource`, `toggle-panel`, `set-param`, `inspect-ui`). Confirm resolution/fps/output directory with the user before real export.
- **Unlisted UI surfaces**: scan live labels with `jianying_ui.py inspect-ui` first, consulting [references/ui-index.md](references/ui-index.md); fall back to direct `cua-driver` skill calls only for surfaces outside the universal primitives (and call `end_session` on finish).
- **Done when**: the CLI returns `"ok": true` (or custom UI state is verified from fresh state) and exported MP4 metadata is confirmed via `ffprobe`.

### 5. Report
- Deliver: draft name, absolute path, total duration, resolution/fps, track summary, `validate` result, and an explicit list of any native JianYing items that could not be invoked automatically (with cause and options). Ask whether to relaunch JianYing or proceed to UI/export via `cua-driver`.

## Branch references

Read the matching reference when the task hits any of these branches:
- **JianYing UI automation label dictionary (`add-resource` / `toggle-panel` / `inspect-ui`)**: [references/ui-index.md](references/ui-index.md).
- **Video transcoding / stabilization prep / bundled FFmpeg fallback**: [references/macos-pitfalls.md](references/macos-pitfalls.md) (`h264_videotoolbox`, `0.5–1.0s` stabilization handles, bundled FFmpeg missing filters).
- **BGM ducking / crossfade / local JianYing music cache**: [references/macos-pitfalls.md](references/macos-pitfalls.md) (continuous 48 kHz WAV ducking ramp, `acrossfade` dual inputs, cache confirmation).
- **Talking-head / interview cutting & subtitle sync**: [references/macos-pitfalls.md](references/macos-pitfalls.md) (`16kHz mono .wav` auditioning, RMS pause map, `30–40ms` splice micro-fades, B-roll cut-covering).
