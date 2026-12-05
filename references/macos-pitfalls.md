# Branch Reference: Media, Audio & Interview Prep (macOS)

Consult only the branch that applies to the current task. General draft rules live in [SKILL.md](../SKILL.md).

## Video transcoding, stabilization handles & bundled FFmpeg fallback

- **Hardware transcode**: use `h264_videotoolbox -pix_fmt yuv420p` for JianYing Pro and QuickTime compatibility.
- **Stabilization handle**: when pre-trimming or transcoding handheld clips destined for JianYing's native AI stabilization, keep `0.5–1.0s` head/tail margin. Leave stabilization itself to JianYing Pro—FFmpeg `deshake` introduces rolling-shutter wobble and heavy crop distortion.
- **Bundled FFmpeg fallback** (`/Applications/VideoFusion-macOS.app/Contents/Resources/ffmpeg`, only when Homebrew `ffmpeg` is unavailable): omits `eq`, `libmp3lame`, `rawvideo`, and `bmp` muxer; if user-approved FFmpeg tonal adjustment is needed on that fallback binary, use `curves` + `colorbalance` + `hue=s=` + `vibrance`.

## BGM ducking, crossfade & local JianYing music cache

- **Smooth ducking**: pre-render a single continuous **48 kHz stereo WAV** with FFmpeg `volume='if(...)':eval=frame` linear ramps rather than splitting BGM into multiple `AudioSegment`s with `add_fade()` (which creates audible volume-dip holes at boundaries).
- **Clean `acrossfade`**: pass two independent `-ss ... -t ... -i <file>` inputs; single-input `asplit` triggers timestamp truncation bugs.
- **Local JianYing music cache**: when sourcing from JianYing's local cache (`Cache/music/downLoadcfg` and `.beat` files), confirm the track choice with the user first—never silently substitute an unconfirmed cached track.

## Talking-head / interview cutting & subtitle sync

- **Auditioning workflow**: export `16kHz mono .wav` (`read_file` cannot decode `audio/mp4a-latm` `.m4a`) → compute a `0.05s` RMS pause map → inspect 3–6s `.wav` slices via `read_file` to lock real pause timestamps before cutting and aligning subtitles.
- **Clean splices**: apply `30–40ms` micro fade-in/out on both sides of mid-speech audio cuts to eliminate clicks, and cover visual jump cuts with upper-track B-roll.

## LED stage PWM de-flickering & multi-camera grading

- **LED wall rolling-shutter scan bands**: JianYing's native `视频去频闪 (荧光灯)` targets mains-frequency global luma flicker and does not remove horizontal green/magenta PWM rolling-shutter scan bands from stage LED walls. Disclose the native gap and pre-process affected slices with motion-adaptive temporal denoising + `h264_videotoolbox`:
  ```bash
  ffmpeg -y -ss <trim_start> -t <trim_dur> -i "<src>" \
    -vf "atadenoise=0a=0.09:0b=0.22:1a=0.10:1b=0.24:2a=0.10:2b=0.24:s=13,hqdn3d=0:0:3:5,deflicker=mode=pm:size=5" \
    -c:v h264_videotoolbox -b:v 20M -pix_fmt yuv420p -an "<out.mp4>"
  ```
  Keep `±0.8s` head/tail handle per slice so the `s=13` temporal window and transitions never hit clip boundaries.
- **Draft size drop after slicing is expected**: JianYing's home-screen draft size sums the file sizes of all referenced local media. Switching from multi-minute raw camera files (several GB) to `2–4s` pre-processed slices (~20 Mbps) shrinks displayed draft size dramatically without quality loss.
- **Per-camera native resolution & tiered spotlight grading**: Run `media_tools.py probe` across all cameras before choosing canvas specs (e.g. 4K drone vs 1080p ground cameras—match the primary camera's native resolution). For stage spotlights with localized blown-out whites/faces, audit highlight ratios per clip and assign tiered `color_profiles` in `plan.json` instead of a single global exposure offset.

## Persistent generated assets & local macOS CLI gaps

- **Decouple generated assets from raw footage folders**: Store `plan.json`, pre-trimmed BGM WAVs, PNG scrims, de-flickered slices, and plaintext `draft_content.json`/`draft_info.json` backups under `~/Movies/JianyingPro/User Data/LocalAssets/<project>/` (outside `com.lveditor.draft/` so JianYing's draft scanner ignores it, and off Desktop so user folder reorganization never causes missing media).
- **Python & FFmpeg binary gaps**: System `python3` lacks `Pillow`/`NumPy`—run imaging/analysis helpers via `uv run --with pillow --with numpy python` and draft scripts via `~/.gemini/antigravity/scratch/jianying-auto/.venv/bin/python`. Homebrew `ffmpeg` on this host may lack `libfreetype` (`drawtext` filter unavailable); render contact-sheet labels and cover typography with `Pillow` instead.
- **JianYing GUI vs. offline draft engine**: Never patch 2+ subtitle/font/position/TTS/BGM edits inside JianYing GUI—rebuild offline from `plan.json` via `build_from_plan.py` (2s, zero overlap). For 2+ UI-only native actions, always run a single `jianying_ui.py --allow-foreground batch --ops ops.json` rather than ad-hoc inline `cua_call` scripts.
