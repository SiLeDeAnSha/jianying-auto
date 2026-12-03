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
  - `scripts/draft_tools.py`: `sync-info`, `validate`, `inspect`, `search-enum`.
  - `scripts/jianying_ui.py`: zero-token local UI bridge over `cua-driver` CLI (fall back to `cua-driver` MCP only for unlisted UI surfaces).

## Guardrails

- **Native-first**: Apply stabilization, color grading, beauty, matting, denoise, transitions, filters, effects, and subtitles via JianYing native params (`pyJianYingDraft` first, then `jianying_ui.py`). Disclose any native gap explicitly before proposing manual UI work or user-approved FFmpeg preprocessing.
- **Script-first & Focus-Guard**: Author all cutting, tracks, subtitles, keyframes, and templates offline in Python; reserve `jianying_ui.py` for UI-only native features and export. Pass `--allow-foreground` only when authorized, and keep `Focus-Guard` enabled (no virtual-display workarounds): activate JianYing at most once at task start, and yield immediately on exit code `2` (`user_left_foreground`) whenever the user switches away.
- **Batch-first & native shortcuts**: When an action applies to multiple clips, multi-select all targets once (`--clips` / `--exclude`) and apply the toggle or edit in a single pass; use adjustment layers (`调节片段`) or attribute copy/paste for shared grading, and prefer native shortcuts (`Shift+Z`, `Cmd/Ctrl+E`) over toolbar hunting.
- **Direct numeric input**: For every slider parameter with an adjacent numeric box, type the exact value directly via `set-param` (double-click input field → type → Return); never step `▲/▼` buttons or drag sliders.
- **Idempotent & VIP-safe toggles**: Use `--state on|off` (default `on`, cyan checkbox pre-check) so enabled features are never toggled off. Verify the active account's VIP status before enabling `💎` paid features so free accounts are not blocked at export.
- **Licensed fonts only**: Use explicitly free-for-commercial-use fonts (e.g. 思源系列, 阿里巴巴普惠体, 站酷免费商用系列, HarmonyOS Sans, MiSans, 得意黑, 台北黑体) or built-in JianYing fonts covered by the user's active membership (`draft_tools.py search-enum <kw> --category font`). Flag any commercial font risk for explicit approval before use.
- **Immutable drafts**: JianYing may encrypt `draft_info.json` / `draft_content.json` on save. Author new drafts with `allow_replace=False`, and back up any unencrypted draft before editing or opening it in JianYing.

## Workflow

### 1. Probe & plan
- Probe every input clip with `ffprobe` (`-select_streams v:0`, `stderr=subprocess.DEVNULL`).
- Verify every transition, filter, effect, font, and animation enum via `draft_tools.py search-enum <keyword> --category <cat>`.
- Identify capabilities requiring `jianying_ui.py` and disclose any native gaps upfront.
- **Done when**: all input metadata and enum names are tool-verified, and every native gap is disclosed.

### 2. Author draft & sync `draft_info.json`
- Build drafts via `DraftFolder` + `script.append_track(draft.TrackSpec(TrackType.video))` (`pyJianYingDraft 0.3.1`), using integer microseconds `int(round(sec * 1_000_000))` for all timings.
- Call `VideoSegment.add_transition(...)` **before** `script.add_segment(seg, track)`.
- Store preprocessed media in `<task_dir>/assets/` or `<task_dir>/processed/` with absolute paths.
- Run `draft_tools.py sync-info "<draft_dir>"` after `script.save()` (safe on both platforms; skips encrypted files).
- **Done when**: script exits 0 and `sync-info` reports `OK`.

### 3. Static verify
- Run `draft_tools.py validate "<draft_dir>"`.
- **Done when**: `validate` returns `PASS` (valid JSON, non-empty tracks, duration > 0, all media paths exist, 0 same-track overlaps).

### 4. JianYing UI & export (only when UI-only native features or export are needed)
- Read [references/ui-index.md](references/ui-index.md) before invoking `scripts/jianying_ui.py`; confirm resolution, fps, and output directory with the user before exporting.
- If `jianying_ui.py` exits with code `2` (`user_left_foreground`), stop all UI calls immediately, report what completed vs. remained, and wait for user confirmation before resuming.
- For unlisted UI surfaces, run `jianying_ui.py inspect-ui` first; fall back to `cua-driver` MCP only when needed (and call `end_session` on finish).
- **Done when**: target UI commands return `"ok": true` (or cleanly pause on user focus switch), and exported MP4 metadata is verified via `ffprobe`.

### 5. Report
- Deliver: draft name, absolute path, total duration, resolution/fps, track summary, `validate` result, and any native items left manual (with cause and options). Ask whether to open JianYing or proceed to UI/export.

## Branch references

Read the matching reference only when the task enters that branch:
- **UI automation labels, batch CLI examples, shortcuts, VIP table & Focus-Guard contract**: [references/ui-index.md](references/ui-index.md).
- **Windows 10/11 paths, WinRT OCR fallback, Session 0 Focus-Guard & `JianyingController` export**: [references/windows-notes.md](references/windows-notes.md).
- **Video transcoding, stabilization handles & bundled FFmpeg fallback**: [references/macos-pitfalls.md](references/macos-pitfalls.md).
- **BGM smooth ducking, `acrossfade` & local JianYing music cache**: [references/macos-pitfalls.md](references/macos-pitfalls.md).
- **Talking-head / interview auditioning, micro-fades & B-roll cut-covering**: [references/macos-pitfalls.md](references/macos-pitfalls.md).
