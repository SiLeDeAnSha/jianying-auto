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
| `draft_name` | string | Yes | Target folder name under JianYing draft root (`allow_replace=False` by default); for a new draft use a short title prefixed with `v<N>_`, such as `v1_荣县职高AI`. |
| `editorial_preset` | string | No | `documentary`, `government_interview`, or `education_feature`; opts into the interview guardrails below. |
| `width`, `height`, `fps` | int | No | Defaults: `1920`, `1080`, `30`. |
| `media_root` | string | No | Base directory prepended to relative paths in `media` / `segments[].src`. |
| `media` | object | No | Alias dictionary `{"clipA": "subdir/clipA.mp4"}` referenced by segment `src`. |
| `color_profiles` | object | No | Reusable native color presets: `{brightness, contrast, saturation, filter, filter_intensity}`. |
| `text_styles` | object | No | Reusable text presets: `{font, size, bold, color, align, auto_wrapping, max_line_width, word_art, border, shadow, background, allow_background, letter_spacing, optical_center_punct, anim_in, anim_out, anim_in_dur, anim_out_dur, anim_dur, anim_loop}`. |
| `subtitles_srt` | string \| object | No | Optional `.srt` file auto-converted into a `text` track with authored cue line breaks preserved (`{"path": "sub.srt", "track": "Subtitles", "style": "subtitle", "pos": [0.0, -0.78]}`). |
| `subtitle_rules` | object | No | Automatic glossary typo fixing + single-line anti-wrap engine (see below). |
| `lower_third` | object \| array | No | Render an aligned transparent PNG card with name and role. |
| `allow_tw_punct`, `allow_text_overlap` | boolean | No | Explicit exceptions for legacy regional punctuation or intentional text overlap. |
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
  - `transition`: `"叠化"` or `{"name": "叠化", "duration": 0.25}` (outgoing from this segment; auto-registered **before** `add_segment`).
  - `hard_cut_tail`: boolean, default `false`. Set to `true` when no source frames past the cut may appear. The builder rejects an outgoing transition on that segment before writing a draft.
  - `effects` / `effect`: `VideoSceneEffectType` or `VideoCharacterEffectType` enum name(s).
  - `animations`: `{intro, outro, group}`.
  - `keyframes`: `[{"prop": "brightness", "time": 0.0, "value": 0.15}]` (any `KeyframeProperty`).
- **Audio segment**:
  - `src`, `src_start`, `speed`, `volume` (default `1.0`), `fade_in`, `fade_out`, `clamp_to_source` (default `true`), `keyframes`.
- **Text segment**:
  - `text`, `style` (preset name or inline dict), `pos` (`[tx, ty]`), `clip`, `keyframes`.
  - **Native word-art (`word_art` / `effect_id`)**: use JianYing native 花字 when the project style calls for it; do not default to it for documentary, government, or education interviews. Discover cached IDs on macOS & Windows via `python scripts/draft_tools.py list-word-arts`, then set `"word_art": "<effect_id>"` (or `{"id": "<effect_id>", "name": "..."}`) in `text_styles` or on a segment. `build_from_plan.py` automatically injects `Cache/artistEffect/<id>/<hash>/effectStyle.json` (with resolved texture paths) and `materials.effects` (`type="text_effect"`) with transparent background (`background_alpha=0.0`).
  - **Centered titles**: A measured or estimated single-line title must fit the central 76% of the frame (12% margin on each side). Mark a custom title with `"role": "title"` or `"title_safe": true`; captions are not subject to the main-title width check. Do not add spaces to spread Chinese characters or pad `·` / `・`; use the integer native `letter_spacing` field.
  - **Optical punctuation centering**: Set `"optical_center_punct": true` for a centered single line ending in `？`, `！`, `。` or `：`. It nudges right by about 0.25 em. Interview presets apply the adjustment automatically to an eligible line with no manual horizontal nudge. Set it to `false` to opt out.
  - **Independent text animations**: Set `anim_in_dur` and `anim_out_dur` independently, in seconds or duration strings. An omitted side falls back to the old `anim_dur`.
  - **No default black/dark `background` box**: omit `background` by default; setting `background` without `"allow_background": true` emits a non-blocking guardrail warning.
  - **BGM from JianYing music library**: audition fresh music for the project. Use `list-music` to identify the selected track, not to reuse an old cache file or guess by modification time.
  - Colors accept hex strings (`"#FFD54F"`), 0–1 RGB (`[1.0, 0.84, 0.31]`), or 0–255 RGB (`[255, 213, 79]`).
  - Legacy Taiwan/Hong Kong fonts that center punctuation are blocked for Simplified Chinese captions unless `--allow-tw-punct` or `"allow_tw_punct": true` is intentional.
  - Same-time overlapping text boxes block the build. For precise geometry, provide `"layout_bbox": [x, y, w, h]` in normalized top-left canvas coordinates. Use `allow_text_overlap` only for intentional overlap.
  - Non-whitelist fonts emit a commercial-license warning unless `"allow_commercial_font": true` is explicitly set.

## Pixel-aligned interview nameplates

Use a top-level `lower_third` object or an array of them:

```json
"lower_third": [
  {"name": "王老师", "title": "荣县职教中心 教师", "topic_role": "获奖团队成员", "start": 12.08,
   "duration": 4, "pos": [0.07, 0.72], "name_size": 48, "title_size": 29}
]
```

`pos` is the normalized top-left position; the font sizes are canvas pixels. Set `font_path` to a licensed Simplified Chinese font if auto-discovery cannot find a suitable local font. The card is rendered as one transparent overlay, so moving it keeps the left rule, name, and title aligned. Keep the name/title strings in the plan so the card can be regenerated. `topic_role` is the verified link to the story, not a second job title. If the official release names no lead, use the same designation on every card (optionally set plan `shared_topic_role` to guard consistency). If a person’s role genuinely differs, record the official source in that person’s `topic_role_source` and for each differing label. The validator checks the declarations; it does not verify the underlying source.

## Interview and documentary plans

Set `editorial_preset` to `documentary`, `government_interview`, or `education_feature`. Start with a full-frame 16:9 canvas, no letterbox bars, no automatic black end card, and restrained typography. Mark interview clips with `"role": "interview"` and supporting cutaways with `"role": "broll"`.

- When reframing the interview with crop, zoom, scaling or positioning, measure visible headroom **after** the transform. Supply `"headroom": 0.10` for 10% (minimum 8%); the builder checks this measurement, not a guessed face position.
- For each marked interview answer, extract and inspect frames from the final 2.5 seconds (or the whole clip when shorter). Record `"tail_review": {"posture": "clean", "sample_offsets_sec": [9.60, 10.75, 11.90]}` for a 12-second clip, with offsets relative to its placed segment (not raw source time). Supply at least two distinct sampled offsets near both ends of that window. This records a human review; validation does not detect posture in pixels.
- Prefer relevant classroom highlights over the answer tail, on a higher video track with `"role": "broll"` and `"volume": 0`; retain the interview audio (or tag its separate track segments `"role": "interview_voice"`). If you mark posture `needs_cover`, the tail must have continuous muted cover or you must trim and review again. For an intentionally on-camera clean ending, record `tail_review.keep_on_camera_reason`. For named answers, optionally set `answer_id` on the interview and matching `covers_answer` on its overlay to prevent accidentally counting the wrong shots.
- Use approximately 1.4–2.6 seconds per B-roll shot as a starting point. An outlying duration is reported, not rewritten.
- Explicit bars/cards can be represented by `"role": "letterbox"` / `"role": "black_end_card"`. The builder does not image-classify unmarked assets. Use `"allow_letterbox": true` or `"allow_black_outro": true` only for intentionally approved exceptions.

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

When a reviewer asks to replace one shot without rebuilding the whole plan manually: provide a fresh `-o` path, let the tool verify media fits the placed duration after rate adjustment, and publish the new plan only if an explicitly requested draft build succeeds.

New draft names start with `v<N>_` and use a short, natural title. Prefer `v1_荣县职高AI` → `v2_荣县职高AI`; avoid appendages such as「精修终版」「含打字音效」「电影纪录片版」.
When `replace-shot --build` makes a new draft, the default advances an existing prefix or adds `v2_` to an unversioned title. It does not append `_swap<N>`. A plan-only swap or an explicitly replacing build keeps the existing name unless `--new-draft-name` is supplied, which always wins. Existing explicit plan names remain valid; the convention does not rename saved drafts or block dry runs.
```bash
python scripts/plan_tools.py list-shots --plan plan.json
python scripts/plan_tools.py suggest-alternatives --plan plan.json --at 10.0 --pool ./footage --contact-sheet alts.png
python scripts/plan_tools.py replace-shot --plan plan.json --at 10.0 --new-src ./footage/alt.mp4 -o plan_v2.json --build
```

## Editorial preflight (v1.14)

Legacy plans keep their existing behavior unless they opt in to a new check. The
`documentary`, `government_interview` and `education_feature` presets enable
editorial B-roll and mobile text checks. Run the build with `--dry-run` before
making or publishing a draft.

- Use `source_id` or `raw_path` on derived B-roll clips to identify the original
  footage. The adjacent `graded_manifest.json` from `color_grade.py` maps its
  generated proxies back to the original; for other trimmed proxies use
  `source_offset_sec` to express the original time corresponding to proxy zero.
  A repeat needs `allow_reuse: true` on that occurrence. Without a
  preset, `check_broll_reuse: true` reports repeats as warnings.
- For deleted dialogue that creates a visible jump cut, use muted B-roll on a
  higher track across the cut; use `allow_jump_cut: true` on the incoming
  interview clip only for an intentional jump cut.
- Use the same `group` on an interview shot and its classroom coverage. When both
  are tagged, cross-group coverage is a warning; `strict_broll_groups: true` blocks it.
- `check_mobile_font: true` (or `--check-mobile-font`) warns below 1080p-equivalent
  sizes 7.5 main title, 4 secondary title and 5 interview caption. Use explicit
  text roles `main_title`, `secondary_title`, `interview_caption` for custom tracks.
  Eyebrows, chapter questions and nameplates are not treated as film titles.
- Use `--dry-run --check-visual` to sample B-roll midpoint frames offline.
  `--visual-threshold 6` is the default maximum 64-bit dHash Hamming distance.
  Review matches visually rather than treating them as proven duplicates.
