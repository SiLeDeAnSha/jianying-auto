# Interview and documentary workflow

Work from the Git checkout. Keep camera originals and existing drafts read-only. Build a new draft from a plaintext plan and write processed media to a dedicated LocalAssets directory. None of these local commands uploads media.

## Read the source and audition music

```bash
python scripts/media_tools.py audio-preflight camera_A.mp4 camera_B.mp4
python scripts/media_tools.py audio-preflight camera_A.mp4 --fix --out-dir LocalAssets/channel-fix
python scripts/media_tools.py polish-voice camera_B.mp4 --out-dir LocalAssets/voice
python scripts/draft_tools.py resolve-music "/path/to/a/draft" --name "song title" --json
python scripts/media_tools.py master-bgm "/path/to/the/matched/audio" -o LocalAssets/music.wav --duration 109 --voice 14-24 --voice 40-58 --natural-ending
python scripts/media_tools.py calibrate-sfx typing.wav -o LocalAssets/typing.wav
```

Channel repair writes a new `<original-name>.centered.mp4` when stream copy fits MP4 (AAC audio), and falls back to MKV with PCM when it does not. For an editor that cannot open the fallback container, use a polished WAV with the original video. Use the fixed clip or polished voice at the same source time so the edit stays in sync. Review the audio report and listen for noise, clipping, and uneven voices. Select a fresh track in JianYing's music library or from a licensed source for the project. Resolve that track through draft metadata and the cache identifier; if there is no exact match, stop rather than taking the newest cache file. For effects, keep the license and provenance with the recording.

## Color and footage selects

```bash
python scripts/color_grade.py audit --plan plan.json --out-dir LocalAssets/color-audit
python scripts/color_grade.py grade --plan plan.json --out-dir LocalAssets/graded --handle 1
python scripts/decision_screener.py recompute --raw screening/raw_decisions.json --preset opening_hook --out-dir LocalAssets/opening-review
python scripts/decision_screener.py calibrate --raw screening/raw_decisions.json --draft plan_v11.json --proxy-suffix _v10 --out LocalAssets/calibrated-rubric.json
```

The grade manifest maps trimmed proxy times to original source times; the tool does not rewrite a plan. For HDR sources and stills, review grouping before grading. Treatment is based on measured exposure and color, not skin or emotion recognition. Compare the original and graded sheets before selecting proxies.

`opening_hook` reranks existing scores offline. Static details that qualify for review are not promoted into automatic selects. `can_slowmo` marks sufficiently high native frame rate; choose the final speed and check cadence on the target timeline. Set `--proxy-suffix` only if the production naming convention is known, and review calibration match coverage before adopting learned weights.

## Build and validate safely

1. Set `editorial_preset` and mark roles in a new plan. Check [the plan schema](plan-schema.md) for nameplates, headroom and protected cut tails. Centered titles need the central 76% safe area; set native `letter_spacing`, not manual spaces. Keep an opening and closing duration independently if adjacent text lines animate differently.
2. Extract at least two frames near the beginning and end of the final 2.5 seconds of each answer (for shorter clips, review the whole clip); record checked segment-relative offsets in `tail_review`. Check for looking at the lens, bowing, or lowering the head after the final line. Prefer related classroom highlights as muted overlays and keep the speaker’s actual audio. If posture needs cover, continuous B-roll or a re-trim and new review is required. A documented clean reaction may stay on camera.
3. Include the unit and actual job, plus the verified relationship to the story on each nameplate: for example “荣县职教中心 教师 · 获奖团队成员”. If the official release does not say who led the team, use the same member designation for everyone. Never infer responsibility or rank from speaking order or shot size.
4. Write a full-frame preview. Compare bright/dark and green-cast shots side by side before using proxies. Keep the source filename, in/out points, and proxy timing map with any grade.
5. Run `build_from_plan.py --plan plan.json --dry-run`, then build a **new** draft. If there is a layout overlap, adjust timing/position or set an exact bounding box rather than globally disabling the guard.
6. `draft_tools.py inspect --draft "/path/to/a/draft" --json` may show `encrypted_draft` for a saved JianYing 12 draft, using only readable metadata. It is not a complete timeline inspection and `validate` must not pass in this case. Do not rewrite, decode, or mark an opaque draft as validated.
7. When preview seeking detects a timeline safety stop, inspect the draft before any further UI action. Do not resume the stopped checkpoint. Confirm a real cut/export using a separate disposable draft before relying on the UI automation in production.

### Extract a review strip for an answer

```bash
python scripts/media_tools.py contact-sheet interview.mp4 --mode single --start 21.50 --end 24.00 --frames 5 -o LocalAssets/answer-tail-review.png
```

Use the answer's actual source in/out points, not the end of the camera file. For retimed footage, convert a placed offset to source time with `src_start + offset × speed`. Enter the inspected frame offsets back in placed-segment seconds. The validator checks the declaration and overlay timing; it does not infer posture or verify that the pixels hide it.

## Prepare the cover without cloud uploads

```bash
python scripts/cover_tools.py extract-portraits interview_A.mp4 interview_B.mp4 --out-dir LocalAssets/portraits
python scripts/cover_tools.py compose-grid --spec cover.json --out-dir LocalAssets/cover-review
```

Pause-based extraction finds candidate frames, not verified expressions. Review the contact sheet and pick a natural, open-eyed expression. For each chosen portrait, enter eye-center and nose landmark coordinates in source pixels (origin top-left) in `cover.json`:

```json
{
  "title": "人物专题",
  "subtitle": "一份看得见的实践课",
  "portraits": [
    {"image": "portrait-a.jpg", "left_eye": [121, 188], "right_eye": [184, 188], "nose": [156, 216]},
    {"image": "portrait-b.jpg", "left_eye": [128, 179], "right_eye": [193, 181], "nose": [161, 213]}
  ]
}
```

Review the eye/nose overlays, clean horizontal cover, portrait cover, and the centered portrait crop of the landscape cover. Export only the ratios needed by the destination.

## Editorial preflight before final review

- Run `media_tools.py check-focus --plan plan.json` on actual used source
  intervals. Head/mid/tail edge energy is a review signal, not autofocus
  metadata. Inspect suggested later in-points before changing any edit.
- Run `media_tools.py check-tail-audio --plan plan.json` before mixing.
  RMS may respond to background music or noise, so listen before extending
  an answer to the suggested gap. After a dialogue edit, regenerate ducking
  with `media_tools.py master-bgm music.wav -o LocalAssets/music.wav --from-plan plan.json --natural-ending`.
  Give an explicit duration or voice windows only to override plan values.
- At a visible same-speaker/source jump caused by an internal trim, cover
  both sides with muted upper-track B-roll and keep the original speech.
  Label the interview and its cutaways with the same course/person `group`.
- To annotate a course, for example:
  `catalog_tools.py annotate --catalog catalog.json --range C0417-C0420 --group 江娟_PS`.
  The alternatives command limits labelled shots to their group by default;
  use `--allow-cross-group` only when footage is actually interchangeable.
- Run `build_from_plan.py --plan plan.json --dry-run --check-visual --check-mobile-font`
  for repeat-looking shots and mobile font warnings. A dHash match is a cue
  to compare clips, not an assertion they reuse source footage.
- Generate the phone mock-up and clean graphics using [editorial assets](editorial-assets.md).
  Use `subtitle_tools.py export-script plan.json -o review.txt` for dialogue-only
  review. If a plan stores nameplates only as images, supply a speaker map
  instead of guessing a name from the image filename. Use `--speaker-map speakers.json`
  (for example, {"iv_a": "王老师"}); marked SRT and JSON cues can supply speaker names directly.
  For one known speaker, `--default-speaker` fills otherwise unlabeled lines.
