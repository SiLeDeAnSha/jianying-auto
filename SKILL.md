---
name: jianying-auto
description: "剪映专业版（JianYing Pro）macOS / Windows 自动化剪辑：用原生 pyJianYingDraft 离线编写/检视草稿，或用零 Token 本地桥接 CLI（jianying_ui.py / cua-driver）操控剪映界面执行原生效果与导出。"
---

# JianYing Pro Automation (macOS & Windows)

Operate **script-first** (timeline authoring in native `pyJianYingDraft`) and **native-first** (JianYing's own features over external filters). Write all task scripts in the current task workspace, keeping this skill directory read-only.

## Environment

- **Python**:
  - macOS: `~/.gemini/antigravity/scratch/jianying-auto/.venv/bin/python` (CPython 3.12 + `pyJianYingDraft` + `pymediainfo` + `Pillow`; use this `.venv` for all probe/contact-sheet helper scripts instead of system `python3`).
  - Windows: `<repo>\.venv\Scripts\python.exe` (installed via `install.ps1`, includes `pyJianYingDraft` + `uiautomation`).
- **App**:
  - macOS: `/Applications/VideoFusion-macOS.app` (`bundle_id`: `com.lemon.lvpro`).
  - Windows: `%LOCALAPPDATA%\JianyingPro\Apps\JianyingPro.exe` (override with `JIANYING_APP`).
- **Draft root** (override with `JIANYING_DRAFT_ROOT`):
  - macOS: `~/Movies/JianyingPro/User Data/Projects/com.lveditor.draft`
  - Windows: `%LOCALAPPDATA%\JianyingPro\User Data\Projects\com.lveditor.draft`
- **Media CLI**: `ffmpeg` and `ffprobe` (macOS fallback when Homebrew is absent: `/Applications/VideoFusion-macOS.app/Contents/Resources/ffmpeg`).
- **Helper CLIs**:
  - Draft tools: `scripts/draft_tools.py` (`sync-info`, `validate`, `inspect`, `search-enum`; cross-platform auto-detect).
  - Zero-token UI bridge: `scripts/jianying_ui.py` (`status`, `restart`, `open`, `stop`, `zoom-fit`, `seek`, `export` [supports `--backend auto|cua|pyjianying`], `stabilize` [supports `--clips`/`--exclude`/`--state`], `auto-captions`, plus universal primitives `inspect-ui`, `add-resource` [with `--at` / `--at-clip`], `toggle-panel` [supports `--panel`/`--clips`/`--exclude`/`--state`], `set-param` [supports `--clips`/`--exclude` direct SpinBox typing]; pass `--allow-foreground` only when foreground UI interaction is authorized—Focus-Guard is ON by default).
- **GUI driver**: `cua-driver` CLI (via `jianying_ui.py`) first; fall back to `cua-driver` MCP only for unlisted UI surfaces.

## Guardrails

- **Native-first**: Apply stabilization, color grading, beauty/body, matting, denoise, transitions, filters, effects, and subtitles through JianYing's own native capabilities (`pyJianYingDraft` native params first, then `jianying_ui.py` / `cua-driver` UI controls). Never silently substitute FFmpeg filters for a native JianYing capability; explicitly disclose any native gap and let the user choose manual UI handling or confirmed FFmpeg preprocessing.
- **Script-first & Foreground Focus-Guard (no virtual-display workaround)**: Build all cutting, track assembly, subtitles, keyframes, and template replacement in Python via `pyJianYingDraft`; reserve `jianying_ui.py` strictly for UI-only native features and export. Never propose or use virtual-display (`hide`) workarounds. When `--allow-foreground` is authorized, activate JianYing Pro at most **once** at task start; before every foreground step, `Focus-Guard` verifies JianYing Pro is still the frontmost app—the instant the user switches away (e.g. back to chat), pause immediately (exit code `2`, `reason: "user_left_foreground"`) and report; **never** yank focus back.
- **Batch-first & native shortcuts over clip-by-clip clicking**: Never loop clip-by-clip when the same action applies to multiple clips. Multi-select all target clips first (`--clips "A,B,C"` or `--clips all --exclude ...` via `Cmd/Ctrl+click`, `Shift+click`, or `Cmd+A`) and apply stabilization / toggles / numeric edits **once**. Prefer adjustment layers (`调节片段`) or copy/paste attributes (`⌥⌘C` / `⌥⌘V`) for shared grading/effects, and prefer native shortcuts (`Shift+Z` zoom-fit, `Cmd+E` export, `Cmd+B` split, `Cmd+Z` undo) over hunting toolbar icons.
- **Direct numeric input only (never click `▲/▼` or drag sliders)**: For every slider-backed parameter with an adjacent numeric box (volume, fade-in/out, scale, position, rotation, speed, color, beauty), **always** type the exact value directly into the input box via `set-param` (double-click input field 22pt left of `upButton` → select all → type exact value → Return). Never step repeatedly with `automationupButton`/`automationdownButton` or drag sliders.
- **Idempotent toggles & VIP pre-check**: Always use idempotent state control (`--state on|off`, default `on`, backed by cyan checkbox pixel verification) so already-enabled switches are never accidentally toggled off. Before enabling any UI feature marked with the blue diamond VIP icon (`💎`, e.g. `音频降噪`, `响度统一`, `人声美化`, `一键画质提升`, `超清画质`, `画面降噪`), check whether the active account holds a valid VIP subscription (top-bar promo vs export dialog) so free accounts are not blocked at export.
- **Font licensing iron rule**: Only use **explicitly free-for-commercial-use fonts** (e.g. Source Han / 思源系列, 阿里巴巴普惠体, 站酷免费商用系列, HarmonyOS Sans, MiSans, 得意黑, 台北黑体) or **built-in JianYing Pro fonts covered by the user's active JianYing membership** (verified via `draft_tools.py search-enum <kw> --category font` or JianYing's built-in font library). Never pull unlicensed commercial system/third-party fonts (e.g. 方正/汉仪/华康/unlicensed commercial fonts) without flagging the copyright risk and getting explicit user approval.
- **Encrypted-draft safety**: Once JianYing Pro opens and saves a draft, `draft_info.json` (and newer `draft_content.json`) can become encrypted. Author edits as a new draft name (`allow_replace=False`); back up any unencrypted existing draft directory before modifying it.

## Workflow

### 1. Probe & plan
- Inspect every input clip with `ffprobe` (`-select_streams v:0` for dimensions/fps, `stderr=subprocess.DEVNULL` when parsing duration).
- Resolve every transition, filter, effect, font, and animation enum against the installed library with `draft_tools.py search-enum <keyword> --category <cat>`.
- Identify every requested capability that lacks a `pyJianYingDraft` API and plan its `jianying_ui.py` step (or flag the gap to the user before coding).
- **Done when**: every input's duration/resolution/fps and every enum name are tool-verified, and any unavailable native capability is disclosed.

### 2. Author draft & sync `draft_info.json`
- Construct drafts through `DraftFolder` using `script.append_track(draft.TrackSpec(TrackType.video))` (`pyJianYingDraft 0.3.1` API) and integer microseconds `int(round(sec * 1_000_000))` for every start time and duration.
- Call `VideoSegment.add_transition(...)` **before** `script.add_segment(seg, track)` so transitions register in `materials.transitions`.
- Store any preprocessed media under `<task_dir>/assets/` or `<task_dir>/processed/` and write absolute paths into the draft.
- After `script.save()`, run `draft_tools.py sync-info "<draft_dir>"` (required on macOS; also safe on Windows newer versions, automatically refuses to overwrite encrypted files).
- **Done when**: the script exits 0 and `sync-info` reports `OK`.

### 3. Static verify
- Run `draft_tools.py validate "<draft_dir>"`.
- **Done when**: `validate` returns `PASS` (valid JSON, non-empty tracks, duration > 0, every referenced media path exists on disk, 0 same-track overlaps).

### 4. JianYing UI & export (only when UI-only native features or export are needed)
- **Standard & universal UI actions (0-token CLI first)**: run `scripts/jianying_ui.py` (`status`, `restart`, `open`, `zoom-fit`, `seek`, `export`, `stabilize`, `auto-captions`, `add-resource`, `toggle-panel`, `set-param`, `inspect-ui`). Confirm resolution/fps/output directory with the user before real export.
- **Unlisted UI surfaces**: scan live labels with `jianying_ui.py inspect-ui` first, consulting [references/ui-index.md](references/ui-index.md); fall back to direct `cua-driver` MCP calls only for surfaces outside the universal primitives (and call `end_session` on finish).
- **Done when**: the CLI returns `"ok": true` and exported MP4 metadata is confirmed via `ffprobe`.

### 5. Report
- Deliver: draft name, absolute path, total duration, resolution/fps, track summary, `validate` result, and an explicit list of any native JianYing items that could not be invoked automatically (with cause and options). Ask whether to relaunch JianYing or proceed to UI/export.

## Branch references

Read the matching reference when the task hits any of these branches:
- **JianYing UI automation label dictionary (`add-resource` / `toggle-panel` / `set-param` / `seek`)**: [references/ui-index.md](references/ui-index.md).
- **Windows 10/11 paths, `JianyingController` export backend & remote Win11 render node**: [references/windows-notes.md](references/windows-notes.md).
- **Video transcoding / stabilization prep / bundled FFmpeg fallback**: [references/macos-pitfalls.md](references/macos-pitfalls.md) (`h264_videotoolbox`, `0.5–1.0s` stabilization handles, bundled FFmpeg missing filters).
- **BGM ducking / crossfade / local JianYing music cache**: [references/macos-pitfalls.md](references/macos-pitfalls.md) (continuous 48 kHz WAV ducking ramp, `acrossfade` dual inputs, cache confirmation).
- **Talking-head / interview cutting & subtitle sync**: [references/macos-pitfalls.md](references/macos-pitfalls.md) (`16kHz mono .wav` auditioning, RMS pause map, `30–40ms` splice micro-fades, B-roll cut-covering).
