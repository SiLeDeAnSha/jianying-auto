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
