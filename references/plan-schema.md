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
| `text_styles` | object | No | Reusable text presets: `{font, size, bold, color, align, auto_wrapping, max_line_width, border, shadow, background, anim_in, anim_out, anim_dur}`. |
| `subtitles_srt` | string \| object | No | Optional `.srt` file auto-converted into a `text` track (`{"path": "sub.srt", "track": "Subtitles", "style": "subtitle", "pos": [0.0, -0.78]}`). |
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
  - Colors accept hex strings (`"#FFD54F"`), 0–1 RGB (`[1.0, 0.84, 0.31]`), or 0–255 RGB (`[255, 213, 79]`).
  - Non-whitelist fonts emit a commercial-license warning unless `"allow_commercial_font": true` is explicitly set.
