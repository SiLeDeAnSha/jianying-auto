# Branch Reference: Declarative Plan Schema (`build_from_plan.py`)

Use `scripts/build_from_plan.py` instead of hand-writing multi-hundred-line `pyJianYingDraft` scripts whenever building standard cuts, montages, talking-head edits, or multi-track timelines. It eliminates microsecond overlap bugs, enforces `add_transition()` before `add_segment()`, checks source durations and enum spellings with fuzzy suggestions, and automatically runs `draft_tools.py sync-info` + `validate`.

## Quick Commands

```bash
# Print full copy-pasteable example schema
python scripts/build_from_plan.py --schema

# Validate paths, enums, timings, and overlaps without writing files
python scripts/build_from_plan.py --plan plan.json --dry-run

# Build draft + sync draft_info.json + validate (returns single JSON report)
python scripts/build_from_plan.py --plan plan.json
```

## Top-Level Fields

| Field | Type | Required | Notes |
|---|---|---|---|
| `draft_name` | string | Yes | Target folder name under JianYing draft root (`allow_replace=False` by default). |
| `width`, `height`, `fps` | int | No | Defaults: `1920`, `1080`, `30`. |
| `media_root` | string | No | Base directory prepended to relative paths in `media` / `segments[].src`. |
| `media` | object | No | Alias dictionary `{"clipA": "subdir/clipA.mp4"}` referenced by segment `src`. |
| `color_profiles` | object | No | Reusable native color presets: `{brightness, contrast, saturation, filter, filter_intensity}`. |
| `text_styles` | object | No | Reusable text presets: `{font, size, bold, color, align, auto_wrapping, max_line_width, word_art, border, shadow, background, allow_background, anim_in, anim_out, anim_dur, anim_loop}`. |
| `subtitles_srt` | string \| object | No | Optional `.srt` file auto-converted into a `text` track (`{"path": "sub.srt", "track": "Subtitles", "style": "subtitle", "pos": [0.0, -0.78]}`). |
| `subtitle_rules` | object | No | Automatic glossary typo fixing + single-line anti-wrap engine (see below). |
| `leaders` / `leaders_file` | object \| string | No | Government/conference strict leader protocol order & verbatim title lock + auto lower-thirds (see below). |
| `tracks` | array | Yes | Ordered tracks: `{"type": "video"\|"audio"\|"text", "name": "...", "segments": [...]}`. |

## Segment Fields by Track Type

- **Timing (all track types)**:
  - `start` (float, seconds): optional — **if omitted, auto-appends immediately after the previous segment on the same track** (eliminating overlap math errors).
  - `duration` OR `end` (float, seconds): one is required (`duration = end - start`).
- **Video segment**:
  - `src`: alias from `media` or file path (supports both video and photo/image).
  - `src_start` (default `0.0`), `speed` (default `1.0`), `volume` (default `0.0`), `fade_in`, `fade_out`.
  - `clip`: `{scale, scale_x, scale_y, tx, ty, rotation, alpha, flip_h, flip_v}`.
  - `color_profile`: key from `color_profiles`; inline `brightness` / `contrast` / `saturation` / `filter` / `filter_intensity` override the profile.
  - `zoom`: `[z0, z1]` shorthand for smooth start-to-end `uniform_scale` Ken Burns keyframes.
  - `transition`: `"叠化"` or `{"name": "叠化", "duration": 0.25}` (auto-registered **before** `add_segment`).
  - `effects` / `effect`: `VideoSceneEffectType` or `VideoCharacterEffectType` enum name(s).
  - `animations`: `{intro, outro, group}`.
  - `keyframes`: `[{"prop": "brightness", "time": 0.0, "value": 0.15}]` (any `KeyframeProperty`).
- **Audio segment**:
  - `src`, `src_start`, `speed`, `volume` (default `1.0`), `fade_in`, `fade_out`, `clamp_to_source` (default `true`), `keyframes`.
- **Text segment**:
  - `text`, `style` (preset name or inline dict), `pos` (`[tx, ty]`), `clip`, `keyframes`.
  - **Native word-art (`word_art` / `effect_id`)**: prefer JianYing native 花字 over hand-assembled boxes. Discover cached IDs on macOS & Windows via `python scripts/draft_tools.py list-word-arts`, then set `"word_art": "<effect_id>"` (or `{"id": "<effect_id>", "name": "..."}`) in `text_styles` or on a segment. `build_from_plan.py` automatically injects `Cache/artistEffect/<id>/<hash>/effectStyle.json` (with resolved texture paths) and `materials.effects` (`type="text_effect"`) with transparent background (`background_alpha=0.0`).
  - **No default black/dark `background` box**: omit `background` by default; setting `background` without `"allow_background": true` emits a non-blocking guardrail warning.
  - **BGM from JianYing music library**: inspect cached tracks across macOS & Windows via `python scripts/draft_tools.py list-music --probe` (or use `jianying_ui.py add-resource --tab 音频 --category 音乐库`).
  - Colors accept hex strings (`"#FFD54F"`), 0–1 RGB (`[1.0, 0.84, 0.31]`), or 0–255 RGB (`[255, 213, 79]`).
  - Non-whitelist fonts emit a commercial-license warning unless `"allow_commercial_font": true` is explicitly set.

## `subtitle_rules` (Glossary Proofreading + Single-Line Anti-Wrap)

Automatically fixes ASR typos using a local glossary (template: `references/glossary-example.txt`) and prevents captions from wrapping onto 2 lines (auto-defaults to `18` CJK visual chars for landscape, `13` for portrait):

```json
"subtitle_rules": {
  "glossary": "glossary.txt",
  "replacements": {"容县": "荣县"},
  "terms": ["荣县麻辣鸡", "酸汤鱼"],
  "auto_fix_near_terms": false,
  "single_line_mode": "auto",
  "max_chars": 18,
  "min_seg_dur": 0.65,
  "min_font_size": 3.6,
  "strip_trailing_punct": true,
  "apply_tracks": ["Subtitles"]
}
```
- `single_line_mode`: `"auto"` (splits long cues at Chinese punctuation/conjunction midpoint when `duration >= min_seg_dur * 2`, otherwise shrinks font `size` proportionally), `"split"`, `"shrink"`, or `"off"`.
- Can also be run standalone on `.srt` files via `scripts/subtitle_tools.py process input.srt --glossary glossary.txt`.

## `leaders` / `leaders_file` (Government & Conference Protocol Redline)

Enforces strict official protocol ordering and verbatim name/title accuracy (template: `references/leaders-example.json`). Any out-of-order appearance, missing required leader, or altered official title **blocks draft creation** when `"strict": true`:

```json
"leaders": {
  "strict": true,
  "require_all_leaders": true,
  "auto_lower_thirds": true,
  "lower_third_track": "LeaderTitles",
  "lower_third_format": "{name}\n{title}",
  "lower_third_duration": 4.0,
  "lower_third_offset": 0.3,
  "lower_third_pos": [-0.52, -0.68],
  "roster": [
    {"order": 1, "name": "张三", "title": "XX县委书记", "clip": "leader_01"},
    {"order": 2, "name": "李四", "title": "XX县委副书记、县长", "clip": "leader_02"}
  ]
}
```
- Segments match a leader via `"leader"`, `"leader_order"`, or matching `"clip"` / `"clips"` filename/alias. Set `"allow_reappear": true` on closing montage shots if a leader intentionally reappears in a recap.
- Existing plaintext drafts can also be audited anytime via `scripts/draft_tools.py check-leaders "<draft>" --roster leaders.json`.

## Single-Shot Hot-Swap (`scripts/plan_tools.py`)

When a reviewer asks to replace one shot without rebuilding the whole plan manually:
```bash
python scripts/plan_tools.py list-shots --plan plan.json
python scripts/plan_tools.py suggest-alternatives --plan plan.json --at 10.0 --pool ./footage --contact-sheet alts.png
python scripts/plan_tools.py replace-shot --plan plan.json --at 10.0 --new-src ./footage/alt.mp4 -o plan_v2.json --build
```
