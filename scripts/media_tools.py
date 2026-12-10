#!/usr/bin/env python3
"""Zero-dependency audiovisual analysis & preprocessing CLI for jianying-auto (macOS & Windows).

Uses only Python stdlib + ffmpeg/ffprobe (optional Pillow for text overlays on contact sheets).
Every subcommand emits a single structured JSON object to stdout and exits 0 on success.

Subcommands:
  probe          Probe media file(s) or a directory for duration, resolution, fps, codecs.
  contact-sheet  Generate tiled PNG contact sheet(s) + cell-to-timestamp/file JSON map.
  speech-pauses  Analyze mono PCM RMS energy to detect speech segments & natural pauses.
  detect-beats   Estimate BPM, beat grid, energy drops, and recommended beat-aligned trim start.
  duck-bgm       Render a 48kHz stereo smoothly ducked BGM WAV with fades and no clicks.
  audio-preflight  Check stereo interview channel balance and optionally repair a copy.
  polish-voice   Render offline 48kHz dialogue stems and report measured loudness.
  master-bgm     Master edit-length music with adaptive dialogue ducking and optional natural ending.
  check-focus    Inspect focus within selected source ranges, not whole clips.
  check-tail-audio  Check interview out-points for audible energy crossing the cut.
  calibrate-sfx  Trim, level, limit and vary a user-supplied effect.
  audit-color    Run FFmpeg signalstats across clips to measure exposure/saturation & suggest native offsets.
"""
from __future__ import annotations

import argparse
import array
import json
import math
import os
from pathlib import Path
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
from typing import Any

if __package__:
    from .jy_core import media_env
else:
    from jy_core import media_env

IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"

VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".mkv", ".avi", ".mts", ".m2ts", ".webm", ".ts"}
AUDIO_EXTS = {".wav", ".mp3", ".m4a", ".aac", ".flac", ".ogg", ".opus"}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}
ALL_MEDIA_EXTS = VIDEO_EXTS | AUDIO_EXTS | IMAGE_EXTS


def _find_binary(name: str) -> str:
    return media_env.find_jianying_binary(name, is_win=IS_WIN, is_mac=IS_MAC)


def _emit(payload: dict[str, Any], code: int = 0) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


def _parse_fps(rate_str: str | None) -> float:
    return media_env.parse_probe_rate(rate_str)


def _collect_inputs(paths: list[str], exts: set[str], recursive: bool = True) -> list[Path]:
    result: list[Path] = []
    seen: set[Path] = set()
    for raw in paths:
        p = Path(raw).expanduser()
        if p.is_file():
            rp = media_env.source_path(p, expand_user=False)
            if rp not in seen:
                seen.add(rp)
                result.append(rp)
        elif p.is_dir():
            iterator = p.rglob("*") if recursive else p.glob("*")
            for child in sorted(iterator):
                if child.is_file() and not child.name.startswith(".") and child.suffix.lower() in exts:
                    rp = media_env.source_path(child, expand_user=False)
                    if rp not in seen:
                        seen.add(rp)
                        result.append(rp)
        else:
            raise FileNotFoundError(f"Input path not found: {raw}")
    return result


def probe_file(path: Path, ffprobe_bin: str) -> dict[str, Any]:
    return media_env.probe_media_file(path, ffprobe_bin, run=subprocess.run, parse_fps=_parse_fps)


def cmd_probe(args: argparse.Namespace) -> int:
    ffprobe_bin = _find_binary("ffprobe")
    files = _collect_inputs(args.inputs, ALL_MEDIA_EXTS, recursive=not args.no_recursive)
    if not files:
        return _emit({"ok": False, "error": "No media files found in given inputs."}, code=1)
    items = [probe_file(f, ffprobe_bin) for f in files]
    total_dur = round(sum(i.get("duration_sec", 0.0) for i in items if i.get("ok")), 3)
    return _emit({"ok": True, "count": len(items), "total_duration_sec": total_dur, "files": items})


def _overlay_labels_pillow(img_path: Path, labels: list[str], cols: int, tile_w: int, tile_h: int) -> bool:
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        return False
    try:
        im = Image.open(img_path).convert("RGBA")
        overlay = Image.new("RGBA", im.size, (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)
        font = ImageFont.load_default()
        for idx, text in enumerate(labels):
            r, c = divmod(idx, cols)
            x0, y0 = c * tile_w, r * tile_h
            bar_h = min(22, max(16, tile_h // 10))
            draw.rectangle([x0, y0, x0 + tile_w, y0 + bar_h], fill=(0, 0, 0, 175))
            safe_txt = text.encode("ascii", "replace").decode("ascii")
            draw.text((x0 + 4, y0 + 3), safe_txt[:42], fill=(255, 255, 255, 255), font=font)
        combined = Image.alpha_composite(im, overlay).convert("RGB")
        combined.save(img_path, format="PNG")
        return True
    except Exception:
        return False


def cmd_contact_sheet(args: argparse.Namespace) -> int:
    ffmpeg_bin = _find_binary("ffmpeg")
    ffprobe_bin = _find_binary("ffprobe")
    files = _collect_inputs(args.inputs, VIDEO_EXTS, recursive=not args.no_recursive)
    if not files:
        return _emit({"ok": False, "error": "No video files found."}, code=1)

    out_path = Path(args.output).expanduser().resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    cols = max(1, args.cols)
    tile_w = max(120, args.tile_width)
    tile_h = max(68, int(round(tile_w * 9 / 16)))

    cells: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="jy_cs_") as tmp_dir:
        tmp = Path(tmp_dir)
        frame_files: list[Path] = []
        frame_labels: list[str] = []

        if len(files) == 1 and args.mode != "folder":
            clip = files[0]
            meta = probe_file(clip, ffprobe_bin)
            dur = float(meta.get("duration_sec") or 0.0)
            if dur <= 0:
                return _emit({"ok": False, "error": f"Unable to determine duration of {clip}"}, code=1)
            start_s = max(0.0, args.start)
            end_s = min(dur, args.end) if args.end and args.end > 0 else dur
            span = max(0.05, end_s - start_s)

            if args.interval and args.interval > 0:
                timestamps: list[float] = []
                t = start_s
                while t < end_s - 0.01 and len(timestamps) < args.max_frames:
                    timestamps.append(round(t, 3))
                    t += args.interval
            else:
                count = max(1, min(args.frames, args.max_frames))
                if count == 1:
                    timestamps = [round(start_s + span * 0.5, 3)]
                else:
                    step = span / count
                    timestamps = [round(start_s + step * (i + 0.5), 3) for i in range(count)]

            for idx, ts in enumerate(timestamps):
                fp = tmp / f"f_{idx:04d}.png"
                cmd = [
                    ffmpeg_bin,
                    "-y",
                    "-v",
                    "error",
                    "-ss",
                    f"{ts:.3f}",
                    "-i",
                    str(clip),
                    "-frames:v",
                    "1",
                    "-vf",
                    f"scale={tile_w}:{tile_h}:force_original_aspect_ratio=decrease,"
                    f"pad={tile_w}:{tile_h}:(ow-iw)/2:(oh-ih)/2:black",
                    str(fp),
                ]
                if subprocess.run(cmd, capture_output=True).returncode == 0 and fp.exists():
                    r, c = divmod(len(frame_files), cols)
                    frame_files.append(fp)
                    frame_labels.append(f"#{idx + 1} {ts:.2f}s")
                    cells.append(
                        {
                            "index": len(frame_files) - 1,
                            "row": r,
                            "col": c,
                            "file": clip.name,
                            "path": str(clip),
                            "time_sec": ts,
                        }
                    )
        else:
            per_clip = max(1, args.per_clip)
            for clip in files[: args.max_frames]:
                meta = probe_file(clip, ffprobe_bin)
                dur = float(meta.get("duration_sec") or 0.0)
                if dur <= 0:
                    continue
                if per_clip == 1:
                    sample_ts = [round(dur * args.ratio, 3)]
                else:
                    sample_ts = [round(dur * ((i + 0.5) / per_clip), 3) for i in range(per_clip)]
                for ts in sample_ts:
                    if len(frame_files) >= args.max_frames:
                        break
                    fp = tmp / f"f_{len(frame_files):04d}.png"
                    cmd = [
                        ffmpeg_bin,
                        "-y",
                        "-v",
                        "error",
                        "-ss",
                        f"{ts:.3f}",
                        "-i",
                        str(clip),
                        "-frames:v",
                        "1",
                        "-vf",
                        f"scale={tile_w}:{tile_h}:force_original_aspect_ratio=decrease,"
                        f"pad={tile_w}:{tile_h}:(ow-iw)/2:(oh-ih)/2:black",
                        str(fp),
                    ]
                    if subprocess.run(cmd, capture_output=True).returncode == 0 and fp.exists():
                        r, c = divmod(len(frame_files), cols)
                        frame_files.append(fp)
                        stem_short = clip.stem[:20]
                        frame_labels.append(f"#{len(frame_files)} {stem_short} @{ts:.1f}s")
                        cells.append(
                            {
                                "index": len(frame_files) - 1,
                                "row": r,
                                "col": c,
                                "file": clip.name,
                                "path": str(clip),
                                "time_sec": ts,
                                "duration_sec": dur,
                                "resolution": f"{meta.get('width', 0)}x{meta.get('height', 0)}",
                                "fps": meta.get("fps", 0.0),
                            }
                        )

        if not frame_files:
            return _emit({"ok": False, "error": "Failed to extract any frames."}, code=1)

        rows = math.ceil(len(frame_files) / cols)
        tile_cmd = [
            ffmpeg_bin,
            "-y",
            "-v",
            "error",
            "-framerate",
            "1",
            "-i",
            str(tmp / "f_%04d.png"),
            "-vf",
            f"tile={cols}x{rows}:padding=2:color=black",
            "-frames:v",
            "1",
            str(out_path),
        ]
        proc = subprocess.run(tile_cmd, capture_output=True, text=True)
        if proc.returncode != 0 or not out_path.exists():
            return _emit({"ok": False, "error": f"ffmpeg tile failed: {proc.stderr.strip()}"}, code=1)

        labeled = False
        if not args.no_labels:
            labeled = _overlay_labels_pillow(out_path, frame_labels, cols, tile_w + 2, tile_h + 2)

    return _emit(
        {
            "ok": True,
            "output": str(out_path),
            "cols": cols,
            "rows": rows,
            "tile_size": [tile_w, tile_h],
            "frame_count": len(cells),
            "labels_drawn": labeled,
            "cells": cells,
        }
    )


def _decode_mono_pcm16(ffmpeg_bin: str, path: Path, sample_rate: int) -> array.array:
    cmd = [
        ffmpeg_bin,
        "-v",
        "error",
        "-i",
        str(path),
        "-vn",
        "-ac",
        "1",
        "-ar",
        str(sample_rate),
        "-f",
        "s16le",
        "pipe:1",
    ]
    proc = subprocess.run(cmd, capture_output=True)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg PCM decode failed: {proc.stderr.decode('utf-8', 'replace').strip()}")
    samples = array.array("h")
    raw = proc.stdout
    usable = len(raw) - (len(raw) % 2)
    samples.frombytes(raw[:usable])
    if sys.byteorder == "big":
        samples.byteswap()
    return samples


def _rms_db(samples: array.array, start: int, end: int) -> tuple[float, float]:
    n = max(1, end - start)
    acc = 0.0
    peak = 0
    for v in samples[start:end]:
        av = abs(v)
        if av > peak:
            peak = av
        acc += v * v
    rms = math.sqrt(acc / n) / 32768.0
    peak_f = peak / 32768.0
    rms_db = round(20.0 * math.log10(max(rms, 1e-6)), 2)
    peak_db = round(20.0 * math.log10(max(peak_f, 1e-6)), 2)
    return rms_db, peak_db


def cmd_speech_pauses(args: argparse.Namespace) -> int:
    ffmpeg_bin = _find_binary("ffmpeg")
    path = Path(args.input).expanduser().resolve()
    if not path.exists():
        return _emit({"ok": False, "error": f"File not found: {path}"}, code=1)

    sr = 16000
    samples = _decode_mono_pcm16(ffmpeg_bin, path, sr)
    if not samples:
        return _emit({"ok": False, "error": "No audio samples decoded."}, code=1)

    total_sec = round(len(samples) / sr, 3)
    win_sec = max(0.02, args.window_sec)
    win_n = max(1, int(round(sr * win_sec)))
    overall_rms_db, overall_peak_db = _rms_db(samples, 0, len(samples))

    frames: list[tuple[float, float, float]] = []
    for i in range(0, len(samples), win_n):
        t0 = i / sr
        t1 = min(len(samples), i + win_n) / sr
        rdb, _ = _rms_db(samples, i, min(len(samples), i + win_n))
        frames.append((t0, t1, rdb))

    # Auto threshold if not explicitly specified: adapt to noise floor / speech median
    if args.threshold_db is not None:
        thresh_db = float(args.threshold_db)
    else:
        sorted_dbs = sorted(f[2] for f in frames)
        p20 = sorted_dbs[int(len(sorted_dbs) * 0.20)]
        p80 = sorted_dbs[int(len(sorted_dbs) * 0.80)]
        thresh_db = round(max(-46.0, min(-22.0, p20 + (p80 - p20) * 0.35)), 2)

    pauses: list[dict[str, Any]] = []
    speech: list[dict[str, Any]] = []

    in_pause = frames[0][2] < thresh_db
    seg_start = frames[0][0]
    seg_dbs: list[float] = [frames[0][2]]

    def _flush(is_p: bool, s: float, e: float, dbs: list[float]) -> None:
        dur = round(e - s, 3)
        entry = {
            "start_sec": round(s, 3),
            "end_sec": round(e, 3),
            "duration_sec": dur,
            "avg_db": round(sum(dbs) / max(1, len(dbs)), 2),
        }
        if is_p:
            if dur >= args.min_pause_sec:
                pauses.append(entry)
        else:
            if dur >= args.min_speech_sec:
                speech.append(entry)

    for t0, t1, db in frames[1:]:
        cur_pause = db < thresh_db
        if cur_pause == in_pause:
            seg_dbs.append(db)
        else:
            _flush(in_pause, seg_start, t0, seg_dbs)
            in_pause = cur_pause
            seg_start = t0
            seg_dbs = [db]
    _flush(in_pause, seg_start, frames[-1][1], seg_dbs)

    # Merge adjacent speech regions separated by gaps shorter than min_pause_sec
    merged_speech: list[dict[str, Any]] = []
    for seg in speech:
        if merged_speech and (seg["start_sec"] - merged_speech[-1]["end_sec"]) < args.min_pause_sec:
            prev = merged_speech[-1]
            prev["end_sec"] = seg["end_sec"]
            prev["duration_sec"] = round(prev["end_sec"] - prev["start_sec"], 3)
            prev["avg_db"] = round((prev["avg_db"] + seg["avg_db"]) / 2.0, 2)
        else:
            merged_speech.append(seg)

    payload: dict[str, Any] = {
        "ok": True,
        "file": str(path),
        "duration_sec": total_sec,
        "overall_rms_db": overall_rms_db,
        "overall_peak_db": overall_peak_db,
        "threshold_db": thresh_db,
        "window_sec": win_sec,
        "speech_count": len(merged_speech),
        "pause_count": len(pauses),
        "speech_segments": merged_speech,
        "pauses": pauses,
    }
    if args.include_timeline:
        payload["rms_timeline"] = [{"t": round(t0, 2), "db": db} for t0, _, db in frames]
    return _emit(payload)


def cmd_detect_beats(args: argparse.Namespace) -> int:
    ffmpeg_bin = _find_binary("ffmpeg")
    path = Path(args.input).expanduser().resolve()
    if not path.exists():
        return _emit({"ok": False, "error": f"File not found: {path}"}, code=1)

    sr = 22050
    samples = _decode_mono_pcm16(ffmpeg_bin, path, sr)
    if not samples:
        return _emit({"ok": False, "error": "No audio samples decoded."}, code=1)

    total_sec = len(samples) / sr
    max_sec = min(total_sec, args.max_sec) if args.max_sec > 0 else total_sec
    usable_n = int(round(max_sec * sr))
    hop = int(round(sr * 0.02))  # 20ms hop (50 Hz envelope)
    hop_sec = hop / sr

    # Compute RMS energy envelope + one-pole low-pass filtered bass energy envelope
    env: list[float] = []
    bass_env: list[float] = []
    lp = 0.0
    alpha = 0.08  # ~280 Hz low-pass for kick/bass emphasis
    for i in range(0, usable_n - hop, hop):
        acc = 0.0
        bacc = 0.0
        for v in samples[i : i + hop]:
            vf = v / 32768.0
            lp += alpha * (vf - lp)
            acc += vf * vf
            bacc += lp * lp
        env.append(math.sqrt(acc / hop))
        bass_env.append(math.sqrt(bacc / hop))

    if len(env) < 20:
        return _emit({"ok": False, "error": "Audio too short for beat detection."}, code=1)

    # Positive first-difference onset strength (weighted 70% bass + 30% fullband)
    onset: list[float] = [0.0]
    for i in range(1, len(env)):
        d_full = max(0.0, env[i] - env[i - 1])
        d_bass = max(0.0, bass_env[i] - bass_env[i - 1])
        onset.append(0.7 * d_bass + 0.3 * d_full)

    # Autocorrelation over BPM range [min_bpm, max_bpm]
    min_lag = max(1, int(round((60.0 / args.max_bpm) / hop_sec)))
    max_lag = min(len(onset) // 2, int(round((60.0 / args.min_bpm) / hop_sec)))
    best_lag = min_lag
    best_score = -1.0
    for lag in range(min_lag, max_lag + 1):
        s = 0.0
        limit = len(onset) - lag
        for i in range(limit):
            s += onset[i] * onset[i + lag]
        score = s / max(1, limit)
        # Gentle prior toward 90-140 BPM to avoid half/double-time errors
        cand_bpm = 60.0 / (lag * hop_sec)
        prior = 1.0 - 0.15 * abs(cand_bpm - 118.0) / 60.0
        weighted = score * max(0.7, prior)
        if weighted > best_score:
            best_score = weighted
            best_lag = lag

    beat_interval = best_lag * hop_sec
    bpm = round(60.0 / beat_interval, 2)

    # Find best phase offset in [0, beat_interval)
    best_phase = 0.0
    best_phase_score = -1.0
    step_phase = hop_sec / 2.0
    p = 0.0
    while p < beat_interval:
        s = 0.0
        t = p
        while t < max_sec:
            idx = min(len(onset) - 1, int(round(t / hop_sec)))
            # Sum small +/-1 frame window
            lo = max(0, idx - 1)
            hi = min(len(onset), idx + 2)
            s += max(onset[lo:hi])
            t += beat_interval
        if s > best_phase_score:
            best_phase_score = s
            best_phase = p
        p += step_phase

    # Detect local strong onset peaks
    mean_on = statistics.mean(onset)
    std_on = statistics.stdev(onset) if len(onset) > 1 else 0.0
    peak_thresh = mean_on + 1.5 * std_on
    min_peak_dist = max(1, int(round(0.20 / hop_sec)))
    strong_peaks: list[dict[str, Any]] = []
    last_peak_i = -min_peak_dist
    for i in range(1, len(onset) - 1):
        if onset[i] >= peak_thresh and onset[i] >= onset[i - 1] and onset[i] >= onset[i + 1]:
            if i - last_peak_i >= min_peak_dist:
                strong_peaks.append({"time_sec": round(i * hop_sec, 3), "strength": round(onset[i], 4)})
                last_peak_i = i

    # Detect energy surges / drum drops (2s rolling energy jump)
    win_2s = max(1, int(round(2.0 / hop_sec)))
    energy_drops: list[dict[str, Any]] = []
    last_drop = -win_2s
    for i in range(win_2s, len(env) - win_2s, max(1, int(round(0.5 / hop_sec)))):
        prev_e = sum(env[i - win_2s : i]) / win_2s
        next_e = sum(env[i : i + win_2s]) / win_2s
        ratio = next_e / max(prev_e, 1e-4)
        if ratio >= 1.35 and next_e > statistics.mean(env) * 0.9 and (i - last_drop) >= win_2s * 2:
            energy_drops.append({"time_sec": round(i * hop_sec, 3), "energy_ratio": round(ratio, 2)})
            last_drop = i

    # Build beat grid timestamps
    beats: list[float] = []
    t = best_phase
    while t <= max_sec and len(beats) < args.max_beats:
        beats.append(round(t, 3))
        t += beat_interval

    return _emit(
        {
            "ok": True,
            "file": str(path),
            "duration_sec": round(total_sec, 3),
            "analyzed_sec": round(max_sec, 3),
            "bpm": bpm,
            "beat_interval_sec": round(beat_interval, 4),
            "first_beat_sec": round(best_phase, 3),
            "recommended_trim_start_sec": round(best_phase, 3),
            "energy_drops": energy_drops[:10],
            "strong_peaks_count": len(strong_peaks),
            "strong_peaks": strong_peaks[:40],
            "beats": beats,
        }
    )


def _parse_duck_spec(spec: str) -> tuple[float, float, float]:
    # Format: "start-end:db" e.g. "11.5-24.0:-14"
    m = re.match(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*-\s*([0-9]+(?:\.[0-9]+)?)\s*:\s*(-?[0-9]+(?:\.[0-9]+)?)\s*$", spec)
    if not m:
        raise ValueError(f"Invalid --duck format {spec!r}; expected 'start-end:db' (e.g. '11.5-24.0:-14').")
    s, e, db = float(m.group(1)), float(m.group(2)), float(m.group(3))
    if e <= s:
        raise ValueError(f"Duck end ({e}) must be greater than start ({s}).")
    return s, e, db


def _db_to_lin(db: float) -> float:
    return round(10.0 ** (db / 20.0), 6)


def cmd_duck_bgm(args: argparse.Namespace) -> int:
    ffmpeg_bin = _find_binary("ffmpeg")
    ffprobe_bin = _find_binary("ffprobe")
    in_path = Path(args.input).expanduser().resolve()
    if not in_path.exists():
        return _emit({"ok": False, "error": f"Input BGM not found: {in_path}"}, code=1)

    out_path = Path(args.output).expanduser().resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)

    base_gain = _db_to_lin(args.base_db)
    ramp = max(0.05, float(args.ramp))
    ducks = sorted([_parse_duck_spec(d) for d in (args.duck or [])], key=lambda x: x[0])

    # Build smooth linear-ramp FFmpeg volume expression
    expr = f"{base_gain}"
    for s, e, duck_db in ducks:
        dg = _db_to_lin(duck_db)
        s_in = max(0.0, s - ramp)
        e_out = e + ramp
        # Smoothly interpolate base_gain -> dg across [s_in, s], hold dg across [s, e], return across [e, e_out]
        term = (
            f"if(between(t,{s_in:.3f},{s:.3f}),"
            f"{base_gain}+({dg}-{base_gain})*(t-{s_in:.3f})/{max(0.01, s - s_in):.3f},"
            f"if(between(t,{s:.3f},{e:.3f}),{dg},"
            f"if(between(t,{e:.3f},{e_out:.3f}),"
            f"{dg}+({base_gain}-{dg})*(t-{e:.3f})/{ramp:.3f},{expr})))"
        )
        expr = term

    filters: list[str] = [f"volume='{expr}':eval=frame"]
    if args.fade_in > 0:
        filters.append(f"afade=t=in:st=0:d={args.fade_in:.3f}:curve=tri")
    if args.fade_out > 0 and args.duration > args.fade_out:
        st_out = max(0.0, args.duration - args.fade_out)
        filters.append(f"afade=t=out:st={st_out:.3f}:d={args.fade_out:.3f}:curve=tri")

    cmd = [ffmpeg_bin, "-y", "-v", "error"]
    if args.loop:
        cmd += ["-stream_loop", "-1"]
    if args.start > 0:
        cmd += ["-ss", f"{args.start:.3f}"]
    cmd += ["-i", str(in_path)]
    if args.duration > 0:
        cmd += ["-t", f"{args.duration:.3f}"]
    cmd += [
        "-vn",
        "-af",
        ",".join(filters),
        "-ar",
        str(args.sample_rate),
        "-ac",
        "2",
        "-c:a",
        "pcm_s16le",
        str(out_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0 or not out_path.exists():
        return _emit({"ok": False, "error": f"ffmpeg duck-bgm failed: {proc.stderr.strip()}"}, code=1)

    out_meta = probe_file(out_path, ffprobe_bin)
    return _emit(
        {
            "ok": True,
            "input": str(in_path),
            "output": str(out_path),
            "start_sec": args.start,
            "duration_sec": out_meta.get("duration_sec"),
            "sample_rate": out_meta.get("sample_rate"),
            "channels": out_meta.get("channels"),
            "base_db": args.base_db,
            "ramp_sec": ramp,
            "ducks": [{"start_sec": s, "end_sec": e, "duck_db": db} for s, e, db in ducks],
            "fade_in_sec": args.fade_in,
            "fade_out_sec": args.fade_out,
        }
    )



def _ffmpeg(ffmpeg: str, args: list[str], *, loglevel: str = "error") -> str:
    p = subprocess.run(
        [ffmpeg, "-nostdin", "-hide_banner", "-v", loglevel, *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if p.returncode:
        raise RuntimeError(f"FFmpeg failed: {p.stderr.strip()[-1400:]}")
    return p.stderr


def _finite_float(raw: str | float | None) -> float | None:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _audio_meta(path: Path, ffprobe: str) -> dict[str, Any]:
    meta = probe_file(path, ffprobe)
    if not meta["ok"]:
        raise ValueError(f"Could not probe {path.name}: {meta.get('error')}.")
    if not meta["has_audio"] or meta["duration_sec"] <= 0:
        raise ValueError(f"No usable audio stream in {path.name}.")
    return meta


def _channel_levels(ffmpeg: str, path: Path) -> list[float | None]:
    log = _ffmpeg(ffmpeg, [
        "-i", str(path), "-map", "0:a:0",
        "-af", "astats=measure_perchannel=RMS_level:measure_overall=none",
        "-f", "null", "-",
    ], loglevel="info")
    return [
        _finite_float(value)
        for value in re.findall(r"RMS level dB:\s*([-\w.]+)", log)
    ]


def _left_right(levels: list[float | None]) -> dict[str, Any]:
    left, right = levels
    # Exact digital silence is -infinity; report it as null, never NaN/Inf in JSON.
    l_val = left if left is not None else -math.inf
    r_val = right if right is not None else -math.inf
    both_silent = left is None and right is None
    difference = 0.0 if both_silent else abs(l_val - r_val)
    suspect = difference >= 12.0 and min(l_val, r_val) < -50.0 and not both_silent
    return {
        "left_rms_dbfs": left, "right_rms_dbfs": right,
        "channel_gap_db": difference if math.isfinite(difference) else None,
        "strong_channel": ("left" if l_val > r_val else "right") if suspect else None,
        "status": "mono_channel_mismatch" if suspect else "silent" if both_silent else "stereo",
    }


def _inspect_channels(ffmpeg: str, path: Path, meta: dict[str, Any]) -> dict[str, Any]:
    count = meta["channels"]
    if count == 1:
        return {"status": "mono", "strong_channel": None}
    if count != 2:
        return {"status": "unsupported_channel_layout", "strong_channel": None}
    levels = _channel_levels(ffmpeg, path)
    if len(levels) != 2:
        raise RuntimeError(f"Could not measure both audio channels of {path.name}.")
    return _left_right(levels)


def _duplicate_channel(label: str) -> str:
    idx = 0 if label == "left" else 1
    return f"pan=stereo|c0=c{idx}|c1=c{idx}"


def _output_path(raw: str | Path, *, extension: str | None = None) -> Path:
    p = Path(raw).expanduser().absolute()
    if extension is not None and p.suffix.lower() != extension:
        raise ValueError(f"Expected a {extension} output path: {p}")
    if not p.suffix:
        raise ValueError(f"Output needs a file extension: {p}")
    if p.exists() or p.is_symlink():
        raise FileExistsError(f"Refusing to overwrite: {p}")
    return p


def _publish_new_audio(staged: Path, target: Path) -> None:
    """Publish finished bytes without replacing even a concurrently created path."""
    try:
        os.link(staged, target)
        return
    except FileExistsError:
        raise
    except OSError:
        # External FAT/exFAT drives may support neither hardlinks nor POSIX link replacement.
        pass
    with staged.open("rb") as source:
        fd = target.open("xb")
        try:
            with fd:
                shutil.copyfileobj(source, fd)
        except BaseException:
            target.unlink(missing_ok=True)
            raise


def _batch_audio(args: argparse.Namespace, operation) -> int:
    output_root = Path(args.out_dir).expanduser().resolve() if args.out_dir else None
    if output_root:
        for raw in args.inputs:
            entry = Path(raw).expanduser().resolve()
            if entry.is_dir() and entry == output_root:
                raise ValueError("Use an output directory separate from input directories.")
    files = _collect_inputs(args.inputs, VIDEO_EXTS | AUDIO_EXTS, recursive=not args.no_recursive)
    if output_root:
        files = [path for path in files if output_root not in path.parents]
    if not files:
        raise ValueError("No audio/video inputs found outside the output directory.")
    items = []
    ffmpeg, ffprobe = _find_binary("ffmpeg"), _find_binary("ffprobe")
    for path in files:
        try:
            items.append({"input": str(path), "ok": True, **operation(ffmpeg, ffprobe, path, output_root)})
        except (ValueError, OSError, RuntimeError) as exc:
            items.append({"input": str(path), "ok": False, "error": str(exc)})
    ok = all(i["ok"] for i in items)
    return _emit({"ok": ok, "count": len(items), "files": items}, code=0 if ok else 1)


def cmd_audio_preflight(args: argparse.Namespace) -> int:
    if args.fix and not args.out_dir:
        raise ValueError("--fix requires a separate --out-dir.")

    def check(ffmpeg: str, ffprobe: str, path: Path, out_dir: Path | None) -> dict[str, Any]:
        meta = _audio_meta(path, ffprobe)
        inspected = _inspect_channels(ffmpeg, path, meta)
        result = {"channels": meta["channels"], **inspected, "fixed": False}
        channel = inspected["strong_channel"]
        if not (args.fix and channel and out_dir):
            return result
        has_video = meta["has_video"]
        # Prefer MP4 for editing if the video is suitable. Fall back to Matroska/PCM
        # rather than re-encode video to satisfy the MP4 muxer.
        compatible = meta.get("video_codec") in {"h264", "hevc", "mpeg4", "av1"}
        ext = (".mp4" if compatible else ".mkv") if has_video else ".wav"
        out = _output_path(out_dir / f"{path.name}.centered{ext}")
        out.parent.mkdir(parents=True, exist_ok=True)
        fallback_reason = None
        with tempfile.TemporaryDirectory(prefix=".jy-audio-", dir=out.parent) as work:
            stream_map = ["-map", "0:v:0", "-c:v", "copy"] if has_video else ["-vn"]
            common = ["-i", str(path), *stream_map, "-map", "0:a:0", "-af", _duplicate_channel(channel)]
            staged = Path(work) / out.name
            if ext == ".mp4":
                try:
                    _ffmpeg(ffmpeg, [*common, "-c:a", "aac", "-b:a", "256k", "-ar", "48000", "-movflags", "+faststart", str(staged)])
                except RuntimeError as exc:
                    fallback_reason = str(exc)
                    ext = ".mkv"
                    out = _output_path(out_dir / f"{path.name}.centered{ext}")
                    staged = Path(work) / out.name
            if ext != ".mp4":
                _ffmpeg(ffmpeg, [*common, "-c:a", "pcm_s24le", str(staged)])
            verified = _audio_meta(staged, ffprobe)
            after = _inspect_channels(ffmpeg, staged, verified)
            if (after["status"] != "stereo" or after["channel_gap_db"] is None
                    or after["channel_gap_db"] > 0.2
                    or (has_video and verified.get("video_codec") != meta.get("video_codec"))):
                raise RuntimeError(f"Channel mirror did not verify for {path.name}.")
            _publish_new_audio(staged, out)
        return {**result, "fixed": True, "output": str(out), "video_stream_copied": has_video,
                "audio_codec": verified["audio_codec"], "fallback_reason": fallback_reason, "after": after}

    return _batch_audio(args, check)


_VOICE_FILTER = (
    "highpass=f=85,afftdn=nr=9,equalizer=f=220:t=q:w=1:g=-2,"
    "equalizer=f=3200:t=q:w=1:g=2,"
    "acompressor=threshold=0.125:ratio=2.4:attack=12:release=180"
)
_VOICE_TARGET = "loudnorm=I=-16:TP=-1.5:LRA=7"


def _loudness_scan(ffmpeg: str, path: Path, prefilter: str = "") -> dict[str, Any]:
    chain = f"{prefilter}," if prefilter else ""
    log = _ffmpeg(ffmpeg, [
        "-i", str(path), "-map", "0:a:0",
        "-af", f"{chain}{_VOICE_TARGET}:dual_mono=true:print_format=json", "-f", "null", "-",
    ], loglevel="info")
    for match in reversed(list(re.finditer(r"\{[^{}]+\}", log, re.DOTALL))):
        if '"input_i"' in match[0]:
            raw = json.loads(match[0])
            return {key: _finite_float(raw.get(key)) for key in
                    ("input_i", "input_lra", "input_tp", "input_thresh", "target_offset")}
    raise RuntimeError(f"FFmpeg did not return loudness metrics for {path.name}.")


def _loudness_metrics(stats: dict[str, Any]) -> dict[str, Any]:
    return {
        "integrated_lufs": stats["input_i"],
        "lra_lu": stats["input_lra"],
        "true_peak_dbtp": stats["input_tp"],
    }


def cmd_polish_voice(args: argparse.Namespace) -> int:
    def polish(ffmpeg: str, ffprobe: str, path: Path, out_dir: Path | None) -> dict[str, Any]:
        assert out_dir is not None
        meta = _audio_meta(path, ffprobe)
        preflight = _inspect_channels(ffmpeg, path, meta)
        if preflight["status"] == "unsupported_channel_layout":
            raise ValueError("Polish voice expects mono or stereo input; select/downmix other layouts explicitly.")
        prefix = _duplicate_channel(preflight["strong_channel"] or "left") if (
            preflight["status"] in ("mono", "mono_channel_mismatch")) else "aformat=channel_layouts=stereo"
        pre = f"{prefix},{_VOICE_FILTER}"
        before = _loudness_scan(ffmpeg, path)
        measured = _loudness_scan(ffmpeg, path, pre)
        if any(value is None for value in measured.values()):
            raise ValueError("Audio is silent or too short for reliable integrated loudness.")
        loudnorm = (
            f"{_VOICE_TARGET}:linear=true:measured_I={measured['input_i']}:"
            f"measured_LRA={measured['input_lra']}:measured_TP={measured['input_tp']}:"
            f"measured_thresh={measured['input_thresh']}:offset={measured['target_offset']}"
        )
        # AAC can introduce reconstruction peaks; leave an extra half-dB of headroom.
        codec = ["-c:a", "pcm_s24le"] if args.format == "wav" else ["-c:a", "aac", "-b:a", "256k"]
        if args.format == "m4a":
            loudnorm += ",volume=-0.5dB"
        out = _output_path(out_dir / f"{path.name}.voice.{args.format}")
        out.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".jy-audio-", dir=out.parent) as work:
            staged = Path(work) / out.name
            _ffmpeg(ffmpeg, [
                "-i", str(path), "-map", "0:a:0", "-vn", "-af", f"{pre},{loudnorm}",
                "-ar", "48000", "-ac", "2", *codec, str(staged),
            ])
            after = _loudness_scan(ffmpeg, staged)
            if after["input_i"] is None or after["input_tp"] is None:
                raise RuntimeError("Rendered voice has no measurable audio.")
            _publish_new_audio(staged, out)
        warnings = []
        if abs(after["input_i"] + 16.0) > 1.0:
            warnings.append("Measured voice did not land within 1 LU of -16 LUFS.")
        if after["input_tp"] > -1.45:
            warnings.append("Measured true peak exceeds -1.5 dBTP; inspect before using.")
        return {
            "output": str(out), "preflight": preflight,
            "before": _loudness_metrics(before), "after": _loudness_metrics(after),
            "target": {"integrated_lufs": -16.0, "lra_lu": 7.0, "true_peak_dbtp": -1.5},
            "warnings": warnings,
        }

    return _batch_audio(args, polish)


def _silence_spans(ffmpeg: str, path: Path, *, threshold: float, analysis_sec: float = 0.0) -> list[tuple[float, float]]:
    cmd = ["-t", f"{analysis_sec:.3f}"] if analysis_sec > 0 else []
    cmd += ["-i", str(path), "-map", "0:a:0"]
    audio_filter = "asetpts=PTS-STARTPTS,"
    cmd += ["-af", f"{audio_filter}silencedetect=n={threshold}dB:d=0.12", "-f", "null", "-"]
    log = _ffmpeg(ffmpeg, cmd, loglevel="info")
    start = None
    spans = []
    for edge, value in re.findall(r"silence_(start|end):\s*([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)", log):
        if edge == "start":
            start = float(value)
        elif start is not None:
            spans.append((max(0.0, start), max(0.0, float(value))))
            start = None
    return spans


def _active_audio_bounds(ffmpeg: str, path: Path, duration: float, threshold: float) -> tuple[float, float]:
    spans = _silence_spans(ffmpeg, path, threshold=threshold)
    head = spans[0][1] if spans and spans[0][0] <= 0.02 else 0.0
    tail = spans[-1][0] if spans and spans[-1][1] >= duration - 0.05 else duration
    if tail - head < 0.001:
        raise ValueError(f"No audible material above {threshold} dBFS in {path.name}.")
    return max(0.0, head - 0.012), min(duration, tail + 0.03)


def _decode_audio_slice(
    ffmpeg: str, path: Path, start: float, seconds: float, rate: int = 8000, *, local_only: bool = False,
) -> array.array:
    local = ["-protocol_whitelist", "file,pipe"] if local_only else []
    cmd = [ffmpeg, "-nostdin", "-v", "error", "-ss", f"{start:.6f}", *local, "-i", str(path),
           "-t", f"{seconds:.6f}", "-map", "0:a:0",
           "-ac", "2", "-ar", str(rate), "-f", "s16le", "-"]
    p = subprocess.run(cmd, capture_output=True, timeout=30 if local_only else None)
    if p.returncode:
        raise RuntimeError(f"Could not analyze audio energy: {p.stderr.decode('utf-8', errors='replace')[-700:]}")
    samples = array.array("h")
    samples.frombytes(p.stdout)
    if sys.byteorder != "little":
        samples.byteswap()
    return samples


def _energy_db(samples: array.array, start: int = 0, end: int | None = None) -> float | None:
    end = min(len(samples), len(samples) if end is None else end)
    if end <= start:
        return None
    squared = sum(s * s for s in samples[start:end])
    return 10.0 * math.log10(squared / (end - start) / (32768 ** 2)) if squared else None


def _audit_sources(args: argparse.Namespace, *, voice_only: bool):
    if __package__:
        from . import media_audits as audit
    else:
        import media_audits as audit

    if args.plan:
        if args.input is not None or args.src_end is not None or getattr(args, "src_start", None) is not None:
            raise ValueError("Use --plan by itself, or a single input with source times.")
        plan = audit.load_plan(args.plan)
        for item in audit.iter_plan_segments(plan):
            if (voice_only and not audit.is_interview_voice(item)) or (not voice_only and item.kind != "video"):
                continue
            source = audit.resolve_plan_media(plan, item.segment.get("src"))
            if source.suffix.lower() in audit.STILL_EXTS:
                continue
            start, end = audit.source_bounds(item)
            details = {"track": item.track, "segment_index": item.index, "segment": item.label,
                       "timeline_start_sec": item.start_us / 1e6, "timeline_end_sec": item.end_us / 1e6}
            yield source, start, end, details
    else:
        if not args.input:
            raise ValueError("Provide an input media file or --plan.")
        if voice_only and args.src_end is None:
            raise ValueError("A single input needs --cut (source time in seconds).")
        source = Path(args.input).expanduser().resolve(strict=True)
        start = getattr(args, "src_start", None)
        yield source, start if start is not None else 0.0, args.src_end, {}


def _local_audit_probe(path: Path, ffprobe: str) -> dict[str, Any]:
    def run(argv: list[str], **kwargs):
        return subprocess.run([argv[0], "-protocol_whitelist", "file,pipe", *argv[1:]],
                              timeout=30, **kwargs)

    return media_env.probe_media_file(path, ffprobe, run=run, parse_fps=_parse_fps)


def _run_source_audit(args: argparse.Namespace, *, voice_only: bool) -> int:
    if __package__:
        from . import media_audits as audit
    else:
        import media_audits as audit

    ffmpeg, ffprobe = _find_binary("ffmpeg"), _find_binary("ffprobe")
    rows = []
    metadata: dict[Path, dict[str, Any]] = {}
    for path, start, end, details in _audit_sources(args, voice_only=voice_only):
        row = {"path": str(path), "file": path.name, **details}
        try:
            if path not in metadata:
                metadata[path] = _local_audit_probe(path, ffprobe)
            meta = metadata[path]
            required = "audio" if voice_only else "video"
            if not meta.get("ok"):
                raise ValueError(f"Media could not be probed: {meta.get('error', 'unknown error')}")
            if not meta.get(f"has_{required}"):
                raise ValueError(f"Source has no {required} stream.")
            source_duration = float(meta.get("duration_sec") or 0.0)
            if end is None:
                end = source_duration
            if not all(math.isfinite(v) for v in (start, end)) or not 0 <= start < end:
                raise ValueError("Source range must have finite 0 <= src_start < src_end.")
            if source_duration > 0 and end > source_duration:
                if end - source_duration > .020:
                    raise ValueError(f"Requested source out-point {end:.3f}s exceeds the {source_duration:.3f}s source.")
                end = source_duration
                if start >= end:
                    raise ValueError("Source range starts at or after end of media.")
            if voice_only:
                rate = 8000
                decode_start = max(start, end - .08)
                samples = _decode_audio_slice(ffmpeg, path, decode_start, end - decode_start + 3.1, rate, local_only=True)
                findings = audit.tail_energy_report(samples, decode_start, end, rate, _energy_db, args.threshold_db)
            else:
                findings = audit.focus_report(path, start, end, ffmpeg, threshold=args.threshold, ratio=args.hunt_ratio)
            rows.append({**row, **findings})
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            rows.append({**row, "status": "ERROR", "error": str(exc), "src_start": start, "src_end": end})
    failed = sum(row["status"] == "ERROR" for row in rows)
    warnings = sum(row["status"] == "WARN" for row in rows)
    summary = None
    if not rows:
        summary = "No audible interview voice segments found." if voice_only else "No moving-video segments found."
    return _emit({"ok": not failed, "count": len(rows), "warning_count": warnings, "error_count": failed,
                  "clips": rows, **({"note": summary} if summary else {})}, code=1 if failed else 0)


def cmd_check_focus(args: argparse.Namespace) -> int:
    if not math.isfinite(args.threshold) or args.threshold <= 0 or not 0 < args.hunt_ratio < 1:
        raise ValueError("Choose a positive finite focus threshold and 0 < --hunt-ratio < 1.")
    return _run_source_audit(args, voice_only=False)


def cmd_check_tail_audio(args: argparse.Namespace) -> int:
    if args.threshold_db is not None and not -100 <= args.threshold_db < 0:
        raise ValueError("--threshold-db must be in [-100, 0) dBFS.")
    return _run_source_audit(args, voice_only=True)


def _natural_music_tail(
    ffmpeg: str, path: Path, source_sec: float, output_sec: float, fade: float, leading: float
) -> tuple[float, float] | None:
    """Choose a trailing phrase only if the final audible part actually has a measurable decay."""
    available = min(20.0, source_sec - leading)
    min_len = 10.0
    max_len = min(available - 0.1, output_sec * 0.67, output_sec - fade - 0.2)
    if max_len < min_len:
        return None
    start = source_sec - available
    rate = 8000
    samples = _decode_audio_slice(ffmpeg, path, start, available, rate)
    # Measure both channels without summing: a wide stereo mix can cancel in mono.
    sample_clock = rate * 2
    step = sample_clock // 4
    times = [(i / sample_clock, _energy_db(samples, i, i + step)) for i in range(0, len(samples), step)]
    peak = max((db for _, db in times if db is not None), default=-math.inf)
    if not math.isfinite(peak):
        return None
    active = [i for i, (_, db) in enumerate(times) if db is not None and db >= max(-50.0, peak - 30)]
    if len(active) < 4:
        return None
    end_index = active[-1]
    end = min(source_sec, start + times[end_index][0] + 0.33)
    recent = [db for _, db in times[max(0, end_index - 2):end_index + 1] if db is not None]
    if not recent or statistics.median(recent) > peak - 6.0:
        return None  # Loud endings are not safe to represent as a natural resolution.
    starts = []
    for offset, level in times[:end_index]:
        t = start + offset
        if not min_len <= end - t <= max_len or level is None:
            continue
        future = [db for ts, db in times if offset <= ts <= offset + 0.75 and db is not None]
        if future and level > peak - 27:
            starts.append((statistics.mean(future), t))
    return (min(starts)[1], end) if starts else None


def _voice_ranges(specs: list[str], length: float) -> list[tuple[float, float]]:
    bounds: list[tuple[float, float]] = []
    for spec in specs:
        m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*-\s*(\d+(?:\.\d+)?)\s*", spec)
        if not m:
            raise ValueError(f"Unrecognized --voice range {spec!r}; use start-end seconds.")
        a, b = map(float, m.groups())
        if not 0 <= a < b <= length:
            raise ValueError(f"Voice range {spec!r} must fit within --duration.")
        bounds.append((a, b))
    merged: list[tuple[float, float]] = []
    for a, b in sorted(bounds):
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(b, merged[-1][1]))
        else:
            merged.append((a, b))
    return merged


def _music_envelope(
    ffmpeg: str, stem: Path, duration: float, windows: list[tuple[float, float]],
    base_db: float, under_db: float, ramp: float, preserve_decay_after: float | None = None,
) -> str:
    """Build a smooth local, not fixed-attenuation, gain using measured program energy."""
    # Decimation keeps memory and CPU bounded. Both channels contribute to energy.
    rate = 4000
    samples = _decode_audio_slice(ffmpeg, stem, 0.0, duration, rate)
    # Avoid a huge parser expression on long programs and Windows argv-length limits.
    # 48 knots is the maximum; short edits use roughly 2-second knots.
    stride = max(2.0, duration / 46.0)
    bins = max(1, math.ceil(duration / stride))
    gains: list[float] = []
    for i in range(bins):
        t = min(duration, (i + 0.5) * stride)
        level = _energy_db(samples, 2 * round(max(0.0, t - stride / 2) * rate),
                           2 * round(min(duration, t + stride / 2) * rate))
        gain = 0.0 if level is None else max(-50.0, min(14.0, base_db - level))
        # Keep a genuine decrescendo; the gain should not counteract the source tail's fade.
        if preserve_decay_after is not None and t >= preserve_decay_after and gains:
            gain = min(gain, gains[-1])
        gains.append(gain)

    # Linear ramps between centers. FFmpeg uses regular expression evaluation per packet.
    # The energy compensation is separate from timeline-exact duck windows.
    adapt = f"{gains[-1]:.4f}"
    for i in range(len(gains) - 2, -1, -1):
        t0, t1 = (i + 0.5) * stride, (i + 1.5) * stride
        adapt = (f"if(lt(t,{t1:.4f}),{gains[i]:.4f}+"
                 f"({gains[i+1]-gains[i]:.4f})*clip((t-{t0:.4f})/{stride:.4f},0,1),{adapt})")
    # Windows user-facing input is bounded only to keep FFmpeg argv portable.
    if len(windows) > 30:
        raise ValueError("At most 30 distinct voice windows are supported; merge nearby ranges.")
    ducks = [
        f"clip(min((t-{a-ramp:.4f})/{ramp:.4f},({b+ramp:.4f}-t)/{ramp:.4f}),0,1)"
        for a, b in windows
    ]
    duck = "0"
    for term in ducks:
        duck = f"max({duck},{term})"
    return f"volume='pow(10,({adapt}+({under_db-base_db:.4f})*{duck})/20)':eval=frame"


def _master_bgm_geometry(args: argparse.Namespace, ffprobe: str) -> tuple[float, list[tuple[float, float]]]:
    length = args.duration
    from_plan = getattr(args, "from_plan", None)
    explicit_voice = args.voice
    auto_windows: list[tuple[float, float]] = []
    if from_plan:
        if __package__:
            from .media_audits import load_plan, plan_audio_geometry
        else:
            from media_audits import load_plan, plan_audio_geometry

        plan = load_plan(from_plan)
        if length is None or explicit_voice is None:
            measured_audio: dict[Path, float | None] = {}

            def source_duration(path: Path) -> float | None:
                if path not in measured_audio:
                    # A plan can reference the follow-up BGM WAV before it exists.
                    # Use declared plan duration for unresolved assets in that case.
                    meta = _local_audit_probe(path, ffprobe) if path.is_file() else {}
                    measured_audio[path] = (meta.get("duration_sec") or None) if meta.get("ok") else None
                return measured_audio[path]

            plan_end, auto_windows = plan_audio_geometry(plan, duration_for_audio=source_duration)
            if length is None:
                length = plan_end
    if length is None or not math.isfinite(length) or not 0.1 <= length <= 7200:
        raise ValueError("Supply --duration or --from-plan with an edit between 0.1 and 7200 seconds.")
    if explicit_voice is not None:
        return length, _voice_ranges(explicit_voice, length)
    return length, [(a, min(length, b)) for a, b in auto_windows if a < length]


def cmd_master_bgm(args: argparse.Namespace) -> int:
    ffmpeg, ffprobe = _find_binary("ffmpeg"), _find_binary("ffprobe")
    src = Path(args.input).expanduser().resolve(strict=True)
    out = _output_path(args.output, extension=".wav")
    length, windows = _master_bgm_geometry(args, ffprobe)
    start, ramp = args.start, args.ramp
    if not math.isfinite(start) or start < 0 or not math.isfinite(ramp) or ramp < 0.05:
        raise ValueError("--start must be nonnegative and --ramp at least 0.05.")
    if not -55 <= args.under_db <= args.intro_db <= -8:
        raise ValueError("Choose -55 <= --under-db <= --intro-db <= -8 (dBFS RMS).")
    meta = _audio_meta(src, ffprobe)
    source_sec = meta["duration_sec"]
    spans = _silence_spans(ffmpeg, src, threshold=-52.0, analysis_sec=min(35.0, source_sec))
    lead = spans[0][1] if spans and spans[0][0] <= 0.02 else 0.0
    if lead >= min(35.0, source_sec) - 0.03:
        raise ValueError("No audible BGM found in the first 35 seconds.")
    src_start = max(start, lead)
    if src_start >= source_sec:
        raise ValueError("BGM trim start is past source end.")
    out.parent.mkdir(parents=True, exist_ok=True)
    crossfade = 3.25
    tail = _natural_music_tail(ffmpeg, src, source_sec, length, crossfade, src_start) if args.natural_ending else None
    if tail:
        prefix_len = length - (tail[1] - tail[0]) + crossfade
        # Avoid repeated phrases in the prefix unless looping was requested.
        if not args.loop and src_start + prefix_len > tail[0]:
            tail = None
    if not tail and not args.loop and length > source_sec - src_start + 0.025:
        raise ValueError("BGM is shorter than the requested duration; shorten it or explicitly pass --loop.")
    warnings = []
    if args.natural_ending and not tail:
        warnings.append("No verified low-energy source tail fits this cut. Used a smooth fade, not a claimed natural ending.")
    common = "aformat=sample_rates=48000:channel_layouts=stereo,asetpts=PTS-STARTPTS"
    with tempfile.TemporaryDirectory(prefix=".jy-audio-", dir=out.parent) as work:
        stem = Path(work) / "stem.wav"
        staged = Path(work) / "publish" / out.name
        staged.parent.mkdir()
        cmd = ["-stream_loop", "-1"] if args.loop else []
        cmd += ["-i", str(src)]
        eq = (
            "equalizer=f=900:t=q:w=1:g=-1.5,equalizer=f=2000:t=q:w=1:g=-3,"
            "acompressor=threshold=0.125:ratio=2.1:attack=20:release=300"
        )
        if tail:
            graph = (
                f"[0:a:0]{common},asplit=2[p][t];"
                f"[p]atrim=start={src_start:.6f}:duration={prefix_len:.6f},asetpts=PTS-STARTPTS[intro];"
                f"[t]atrim=start={tail[0]:.6f}:end={tail[1]:.6f},asetpts=PTS-STARTPTS[tail];"
                f"[intro][tail]acrossfade=d={crossfade}:c1=qsin:c2=qsin,{eq}[music]"
            )
            cmd += ["-filter_complex", graph, "-map", "[music]"]
        else:
            cmd += ["-map", "0:a:0", "-af", f"{common},atrim=start={src_start:.6f}:duration={length:.6f},asetpts=PTS-STARTPTS,{eq}"]
        _ffmpeg(ffmpeg, [*cmd, "-t", f"{length:.6f}", "-vn", "-c:a", "pcm_s24le", str(stem)])
        envelope = _music_envelope(
            ffmpeg, stem, length, windows, args.intro_db, args.under_db, ramp,
            preserve_decay_after=prefix_len if tail else None,
        )
        final_fade = min(length / 3, 0.22 if tail else 1.5)
        fade_in = min(0.22, length / 4)
        filters = (
            f"{envelope},afade=t=in:d={fade_in:.6f},"
            f"afade=t=out:st={length-final_fade:.6f}:d={final_fade:.6f},"
            "alimiter=limit=0.501187:level=false:latency=true"
        )
        _ffmpeg(ffmpeg, ["-i", str(stem), "-af", filters, "-ar", "48000", "-ac", "2", "-c:a", "pcm_s24le", str(staged)])
        measured = _audio_meta(staged, ffprobe)
        if abs(measured["duration_sec"] - length) > 0.05:
            raise RuntimeError(f"Output has duration {measured['duration_sec']}s, expected {length}s.")
        span_levels = [
            {"start_sec": a, "end_sec": b, "rms_dbfs": _energy_db(
                _decode_audio_slice(ffmpeg, staged, a, b-a, rate=4000))}
            for a, b in windows
        ]
        if any(span["end_sec"] - span["start_sec"] > 1 and (
            span["rms_dbfs"] is None or abs(span["rms_dbfs"] - args.under_db) > 3
        ) for span in span_levels):
            warnings.append("Some voice windows differ from the target by more than 3 dB; review the rendered mix.")
        _publish_new_audio(staged, out)
    return _emit({
        "ok": True, "input": str(src), "output": str(out),
        "duration_sec": length if getattr(args, "from_plan", None) else measured["duration_sec"],
        **({"rendered_duration_sec": measured["duration_sec"]} if getattr(args, "from_plan", None) else {}),
        "source_start_sec": round(src_start, 4),
        "leading_silence_trim_sec": round(lead, 4),
        "natural_ending": {"applied": bool(tail), "source_start_sec": tail[0] if tail else None,
                           "source_end_sec": tail[1] if tail else None, "crossfade_sec": crossfade if tail else None},
        "targets_rms_dbfs": {"intro": args.intro_db, "under_voice": args.under_db},
        "voice_windows": span_levels, "warnings": warnings,
    })


def cmd_calibrate_sfx(args: argparse.Namespace) -> int:
    if not 1 <= args.variants <= 8 or not -40 <= args.target_db <= -10:
        raise ValueError("Use 1–8 variants and --target-db between -40 and -10 dBFS RMS.")
    ffmpeg, ffprobe = _find_binary("ffmpeg"), _find_binary("ffprobe")
    src = Path(args.input).expanduser().resolve(strict=True)
    out = _output_path(args.output, extension=".wav")
    duration = _audio_meta(src, ffprobe)["duration_sec"]
    if duration > 600:
        raise ValueError("An SFX input must be at most 10 minutes.")
    start, end = _active_audio_bounds(ffmpeg, src, duration, -56.0)
    out.parent.mkdir(parents=True, exist_ok=True)
    outputs = [out] + [_output_path(out.with_name(f"{out.stem}.v{i:02d}.wav")) for i in range(2, args.variants+1)]
    results = []
    with tempfile.TemporaryDirectory(prefix=".jy-audio-", dir=out.parent) as work:
        stem = Path(work) / "normalized.wav"
        publish_dir = Path(work) / "publish"
        publish_dir.mkdir()
        stage = []
        _ffmpeg(ffmpeg, ["-i", str(src), "-map", "0:a:0", "-vn", "-af",
                         f"asetpts=PTS-STARTPTS,atrim=start={start:.6f}:end={end:.6f},"
                         "asetpts=PTS-STARTPTS,highpass=f=95,equalizer=f=250:t=q:w=1:g=-2",
                         "-ar", "48000", "-ac", "2", "-c:a", "pcm_s24le", str(stem)])
        level = _energy_db(_decode_audio_slice(ffmpeg, stem, 0.0, end-start))
        if level is None:
            raise ValueError("Cannot calibrate silent SFX.")
        gain = max(-45.0, min(24.0, args.target_db - level))
        for i, dst in enumerate(outputs):
            factor = 1.0 if i == 0 else 1.0 + (0.009 + i * 0.003) * (-1 if i % 2 else 1)
            staged = publish_dir / dst.name
            filters = (
                f"asetrate={round(48000*factor)},aresample=48000,volume={gain:.4f}dB,"
                "afade=t=in:d=0.006,areverse,afade=t=in:d=0.009,areverse,"
                "alimiter=limit=0.562341:level=false:latency=true"
            )
            _ffmpeg(ffmpeg, ["-i", str(stem), "-af", filters, "-c:a", "pcm_s24le", str(staged)])
            length = _audio_meta(staged, ffprobe)["duration_sec"]
            measured = _energy_db(_decode_audio_slice(ffmpeg, staged, 0.0, length))
            if measured is None:
                raise RuntimeError("Rendered SFX is silent.")
            results.append({"output": str(dst), "speed_ratio": factor, "duration_sec": length,
                            "rms_dbfs": round(measured, 2)})
            stage.append((staged, dst))
        for staged, dst in stage:
            _publish_new_audio(staged, dst)
    return _emit({"ok": True, "input": str(src), "source_trim_sec": [start, end],
                  "target_rms_dbfs": args.target_db, "variants": results})


def _measure_signalstats(ffmpeg_bin: str, path: Path, samples_n: int, duration_sec: float) -> dict[str, Any]:
    fps_filter = f"fps={max(0.2, samples_n / max(duration_sec, 1.0)):.3f}" if duration_sec > 0 else "fps=1"
    cmd = [
        ffmpeg_bin,
        "-v",
        "info",
        "-i",
        str(path),
        "-an",
        "-vf",
        f"{fps_filter},scale=320:-2,signalstats,metadata=print:file=-",
        "-frames:v",
        str(max(1, samples_n)),
        "-f",
        "null",
        "-",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    text = (proc.stdout or "") + "\n" + (proc.stderr or "")
    metrics: dict[str, list[float]] = {k: [] for k in ("YAVG", "YMIN", "YMAX", "SATAVG", "UAVG", "VAVG")}
    for line in text.splitlines():
        for key in metrics:
            token = f"lavfi.signalstats.{key}="
            if token in line:
                try:
                    val = float(line.split(token, 1)[1].strip())
                    metrics[key].append(val)
                except ValueError:
                    pass
    if not metrics["YAVG"]:
        return {"ok": False, "error": "signalstats returned no frames"}
    return {
        "ok": True,
        "frames_sampled": len(metrics["YAVG"]),
        "y_avg": round(statistics.mean(metrics["YAVG"]), 2),
        "y_min": round(min(metrics["YMIN"]), 2) if metrics["YMIN"] else 0.0,
        "y_max": round(max(metrics["YMAX"]), 2) if metrics["YMAX"] else 0.0,
        "sat_avg": round(statistics.mean(metrics["SATAVG"]), 2) if metrics["SATAVG"] else 0.0,
        "u_avg": round(statistics.mean(metrics["UAVG"]), 2) if metrics["UAVG"] else 128.0,
        "v_avg": round(statistics.mean(metrics["VAVG"]), 2) if metrics["VAVG"] else 128.0,
    }


def cmd_audit_color(args: argparse.Namespace) -> int:
    if getattr(args, "plan", None):
        if args.inputs:
            raise ValueError("Use either --plan or positional video inputs, not both.")
        if not args.out_dir:
            raise ValueError("--plan requires --out-dir for contact sheet and audit files.")
        if __package__:
            from .color_grade import cmd_plan_audit
        else:
            from color_grade import cmd_plan_audit
        return cmd_plan_audit(args)
    if not args.inputs:
        raise ValueError("Provide video files or use --plan with --out-dir.")
    ffmpeg_bin = _find_binary("ffmpeg")
    ffprobe_bin = _find_binary("ffprobe")
    files = _collect_inputs(args.inputs, VIDEO_EXTS, recursive=not args.no_recursive)
    if not files:
        return _emit({"ok": False, "error": "No video files found."}, code=1)

    rows: list[dict[str, Any]] = []
    for f in files:
        meta = probe_file(f, ffprobe_bin)
        dur = float(meta.get("duration_sec") or 0.0)
        stats = _measure_signalstats(ffmpeg_bin, f, args.samples, dur)
        rows.append(
            {
                "file": f.name,
                "path": str(f),
                "duration_sec": dur,
                "resolution": f"{meta.get('width', 0)}x{meta.get('height', 0)}",
                **stats,
            }
        )

    valid = [r for r in rows if r.get("ok")]
    if not valid:
        return _emit({"ok": False, "error": "All clips failed signalstats.", "clips": rows}, code=1)

    ref_y = float(args.target_y) if args.target_y > 0 else round(statistics.median(r["y_avg"] for r in valid), 2)
    ref_sat = round(statistics.median(r["sat_avg"] for r in valid), 2)

    outliers: list[str] = []
    for r in valid:
        dy = round(r["y_avg"] - ref_y, 2)
        dsat = round(r["sat_avg"] - ref_sat, 2)
        # Heuristic mapping to JianYing native KeyframeProperty ranges (-0.5..+0.5)
        rec_bright = round(max(-0.35, min(0.35, (-dy) / 180.0)), 2)
        rec_sat = round(max(-0.25, min(0.30, (-dsat) / 140.0 + 0.08)), 2)
        flags: list[str] = []
        if dy <= -18.0:
            flags.append("underexposed")
        elif dy >= 22.0:
            flags.append("overexposed")
        if r["sat_avg"] < 18.0:
            flags.append("low_saturation_or_log")
        if flags:
            outliers.append(f"{r['file']} ({', '.join(flags)}: YAVG={r['y_avg']})")
        r["delta_y"] = dy
        r["delta_sat"] = dsat
        r["flags"] = flags
        r["suggested_native"] = {
            "brightness": rec_bright,
            "contrast": 0.08,
            "saturation": rec_sat,
        }

    return _emit(
        {
            "ok": True,
            "count": len(rows),
            "reference_y_avg": ref_y,
            "reference_sat_avg": ref_sat,
            "outliers": outliers,
            "clips": rows,
        }
    )


def _find_cjk_font_path() -> str | None:
    cands = (
        [
            "C:/Windows/Fonts/msyhbd.ttc",
            "C:/Windows/Fonts/msyh.ttc",
            "C:/Windows/Fonts/simhei.ttf",
        ]
        if IS_WIN
        else [
            "/System/Library/Fonts/PingFang.ttc",
            "/System/Library/Fonts/STHeiti Medium.ttc",
            "/System/Library/Fonts/Hiragino Sans GB.ttc",
            "/Library/Fonts/Arial Unicode.ttf",
        ]
    )
    for c in cands:
        if Path(c).exists():
            return c
    return None


def cmd_dissect_ref(args: argparse.Namespace) -> int:
    """Dissect a reference video into a reusable pacing & shot-structure blueprint (scenedetect + beats + contact sheet)."""
    ffmpeg_bin = _find_binary("ffmpeg")
    ffprobe_bin = _find_binary("ffprobe")
    ref_path = Path(args.input).expanduser().resolve()
    if not ref_path.exists():
        return _emit({"ok": False, "error": f"Reference video not found: {ref_path}"}, code=1)

    meta = probe_file(ref_path, ffprobe_bin)
    dur = float(meta.get("duration_sec") or 0.0)
    if dur <= 0:
        return _emit({"ok": False, "error": f"Cannot probe duration of {ref_path}"}, code=1)

    # 1. FFmpeg scene-cut detection
    sc_cmd = [
        ffmpeg_bin,
        "-v",
        "info",
        "-i",
        str(ref_path),
        "-an",
        "-vf",
        f"scale=320:-2,select='gt(scene,{args.scene_threshold:.3f})',showinfo",
        "-f",
        "null",
        "-",
    ]
    sc_proc = subprocess.run(sc_cmd, capture_output=True, text=True)
    raw_cuts: list[float] = []
    for m in re.finditer(r"pts_time:([0-9.]+)", sc_proc.stderr or ""):
        t = float(m.group(1))
        if 0.05 < t < dur - 0.05:
            raw_cuts.append(round(t, 3))

    # Merge cuts closer than min_shot_sec
    cuts: list[float] = [0.0]
    for t in sorted(raw_cuts):
        if t - cuts[-1] >= args.min_shot_sec and (dur - t) >= args.min_shot_sec:
            cuts.append(t)
    cuts.append(round(dur, 3))

    shots: list[dict[str, Any]] = []
    for idx, (s, e) in enumerate(zip(cuts, cuts[1:])):
        sd = round(e - s, 3)
        mid_ratio = ((s + e) / 2.0) / max(dur, 0.01)
        role = "hook" if mid_ratio < 0.20 else ("outro" if mid_ratio > 0.80 else "body")
        shots.append(
            {
                "index": idx,
                "start_sec": round(s, 3),
                "end_sec": round(e, 3),
                "duration_sec": sd,
                "mid_sec": round((s + e) / 2.0, 3),
                "role": role,
            }
        )

    durs = [sh["duration_sec"] for sh in shots]
    avg_shot = round(statistics.mean(durs), 2)
    med_shot = round(statistics.median(durs), 2)
    cpm = round(len(shots) / (dur / 60.0), 1)
    pacing_profile = (
        "fast_montage" if avg_shot <= 1.8 else ("medium_dynamic" if avg_shot <= 3.6 else "narrative_steady")
    )

    def _avg_role(rname: str) -> float:
        vals = [sh["duration_sec"] for sh in shots if sh["role"] == rname]
        return round(statistics.mean(vals), 2) if vals else avg_shot

    # 2. Optional reference audio beat analysis
    audio_rhythm: dict[str, Any] = {}
    if meta.get("has_audio") and not args.skip_beats:
        try:
            bt_proc = subprocess.run(
                [sys.executable, str(Path(__file__).resolve()), "detect-beats", str(ref_path), "--max-sec", str(min(90.0, dur))],
                capture_output=True,
                text=True,
            )
            if bt_proc.returncode == 0:
                bt = json.loads(bt_proc.stdout)
                audio_rhythm = {
                    "bpm": bt.get("bpm"),
                    "beat_interval_sec": bt.get("beat_interval_sec"),
                    "first_beat_sec": bt.get("first_beat_sec"),
                    "energy_drops": bt.get("energy_drops", [])[:6],
                }
        except Exception:
            pass

    # 3. Optional shot-progression contact sheet (midpoint frame of each detected shot)
    cs_out = None
    if args.contact_sheet:
        cs_path = Path(args.contact_sheet).expanduser().resolve()
        cs_path.parent.mkdir(parents=True, exist_ok=True)
        cols = max(1, args.cols)
        tile_w = 320
        tile_h = 180 if (meta.get("width", 16) >= meta.get("height", 9)) else 568
        chosen_shots = shots[: args.max_shots]
        with tempfile.TemporaryDirectory(prefix="jy_ref_") as tmp_dir:
            tmp = Path(tmp_dir)
            labels: list[str] = []
            extracted = 0
            for sh in chosen_shots:
                fp = tmp / f"s_{extracted:04d}.png"
                cmd = [
                    ffmpeg_bin,
                    "-y",
                    "-v",
                    "error",
                    "-ss",
                    f"{sh['mid_sec']:.3f}",
                    "-i",
                    str(ref_path),
                    "-frames:v",
                    "1",
                    "-vf",
                    f"scale={tile_w}:{tile_h}:force_original_aspect_ratio=decrease,"
                    f"pad={tile_w}:{tile_h}:(ow-iw)/2:(oh-ih)/2:black",
                    str(fp),
                ]
                if subprocess.run(cmd, capture_output=True).returncode == 0 and fp.exists():
                    extracted += 1
                    labels.append(f"#{sh['index'] + 1} {sh['duration_sec']:.1f}s ({sh['role']})")
            if extracted > 0:
                rows = math.ceil(extracted / cols)
                t_proc = subprocess.run(
                    [
                        ffmpeg_bin,
                        "-y",
                        "-v",
                        "error",
                        "-framerate",
                        "1",
                        "-i",
                        str(tmp / "s_%04d.png"),
                        "-vf",
                        f"tile={cols}x{rows}:padding=2:color=black",
                        "-frames:v",
                        "1",
                        str(cs_path),
                    ],
                    capture_output=True,
                    text=True,
                )
                if t_proc.returncode == 0 and cs_path.exists():
                    _overlay_labels_pillow(cs_path, labels, cols, tile_w + 2, tile_h + 2)
                    cs_out = str(cs_path)

    template = {
        "ok": True,
        "reference_file": str(ref_path),
        "duration_sec": dur,
        "resolution": f"{meta.get('width', 0)}x{meta.get('height', 0)}",
        "orientation": "landscape" if (meta.get("width", 0) >= meta.get("height", 0)) else "portrait",
        "fps": meta.get("fps", 0.0),
        "scene_threshold": args.scene_threshold,
        "shot_count": len(shots),
        "cuts_per_minute": cpm,
        "pacing_profile": pacing_profile,
        "shot_duration_stats": {
            "avg_sec": avg_shot,
            "median_sec": med_shot,
            "min_sec": min(durs),
            "max_sec": max(durs),
        },
        "act_pacing": {
            "hook_avg_sec": _avg_role("hook"),
            "body_avg_sec": _avg_role("body"),
            "outro_avg_sec": _avg_role("outro"),
        },
        "audio_rhythm": audio_rhythm,
        "contact_sheet": cs_out,
        "shots": shots,
    }
    if args.output:
        op = Path(args.output).expanduser().resolve()
        op.parent.mkdir(parents=True, exist_ok=True)
        op.write_text(json.dumps(template, ensure_ascii=False, indent=2), encoding="utf-8")
        template["template_file"] = str(op)

    return _emit(template)


def _score_frame_pil(img_path: Path) -> dict[str, float]:
    from PIL import Image

    im = Image.open(img_path).convert("RGB")
    small = im.resize((240, max(120, int(240 * im.height / max(1, im.width)))))
    w, h = small.size
    px = list(small.get_flattened_data()) if hasattr(small, "get_flattened_data") else list(small.getdata())

    luma = [0.299 * r + 0.587 * g + 0.114 * b for r, g, b in px]
    mean_y = sum(luma) / max(1, len(luma))
    sat = [(max(r, g, b) - min(r, g, b)) for r, g, b in px]
    mean_sat = sum(sat) / max(1, len(sat))

    # Edge-gradient sharpness (horizontal + vertical finite difference)
    grad_acc = 0.0
    count = 0
    for y in range(h - 1):
        row_off = y * w
        next_off = (y + 1) * w
        for x in range(w - 1):
            c = luma[row_off + x]
            gx = abs(luma[row_off + x + 1] - c)
            gy = abs(luma[next_off + x] - c)
            grad_acc += gx + gy
            count += 1
    sharpness = grad_acc / max(1, count)

    # Exposure score peaks around luma 128; heavily penalizes near-black (<45) or blown-out (>225)
    exp_score = max(0.0, 1.0 - abs(mean_y - 128.0) / 110.0)
    if mean_y < 45.0 or mean_y > 225.0:
        exp_score *= 0.2
    sat_score = min(1.0, mean_sat / 90.0)
    sharp_score = min(1.0, sharpness / 32.0)

    total = round((0.55 * sharp_score + 0.30 * exp_score + 0.15 * sat_score) * 100.0, 2)
    return {
        "score": total,
        "sharpness": round(sharpness, 2),
        "luma_avg": round(mean_y, 1),
        "sat_avg": round(mean_sat, 1),
    }


def _render_douyin_cover_sheet(
    picks: list[dict[str, Any]],
    out_path: Path,
    *,
    aspect: str,
    title: str | None,
    subtitle: str | None,
) -> bool:
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        return False

    if aspect == "9:16":
        cw, ch = 360, 640
    elif aspect == "3:4":
        cw, ch = 360, 480
    else:
        cw, ch = 480, 270

    gap = 18
    pad = 24
    cols = len(picks)
    sheet_w = pad * 2 + cols * cw + max(0, cols - 1) * gap
    sheet_h = pad * 2 + ch + 46
    canvas = Image.new("RGB", (sheet_w, sheet_h), (24, 26, 32))
    draw_root = ImageDraw.Draw(canvas)

    font_path = _find_cjk_font_path()
    try:
        f_title = ImageFont.truetype(font_path, 34 if aspect != "16:9" else 30) if font_path else ImageFont.load_default()
        f_sub = ImageFont.truetype(font_path, 20) if font_path else ImageFont.load_default()
        f_meta = ImageFont.truetype(font_path, 16) if font_path else ImageFont.load_default()
    except Exception:
        f_title = f_sub = f_meta = ImageFont.load_default()

    for idx, pk in enumerate(picks):
        im = Image.open(pk["_tmp_path"]).convert("RGB")
        # Center-crop to target aspect ratio
        target_ratio = cw / ch
        src_ratio = im.width / max(1, im.height)
        if src_ratio > target_ratio:
            new_w = int(round(im.height * target_ratio))
            x0 = (im.width - new_w) // 2
            cropped = im.crop((x0, 0, x0 + new_w, im.height))
        else:
            new_h = int(round(im.width / target_ratio))
            y0 = (im.height - new_h) // 2
            cropped = im.crop((0, y0, im.width, y0 + new_h))
        tile = cropped.resize((cw, ch), Image.Resampling.LANCZOS).convert("RGBA")
        ov = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
        d = ImageDraw.Draw(ov)

        if aspect == "9:16":
            # Douyin 9:16 UI danger zones (top search, right buttons, bottom caption)
            top_h = int(ch * 0.12)
            bot_h = int(ch * 0.22)
            right_w = int(cw * 0.16)
            d.rectangle([0, 0, cw, top_h], fill=(220, 38, 38, 65))
            d.rectangle([0, ch - bot_h, cw, ch], fill=(220, 38, 38, 75))
            d.rectangle([cw - right_w, top_h, cw, ch - bot_h], fill=(220, 38, 38, 55))
            # 3:4 profile grid crop box centered vertically
            box_h = int(cw * 4 / 3)
            box_y0 = (ch - box_h) // 2
            d.rectangle([2, box_y0, cw - 3, box_y0 + box_h], outline=(251, 191, 36, 235), width=3)
            d.text((8, box_y0 + 6), "3:4 主页封面区", fill=(251, 191, 36, 245), font=f_meta)
        elif aspect == "3:4":
            # Safe title padding frame
            d.rectangle([16, int(ch * 0.12), cw - 16, int(ch * 0.86)], outline=(251, 191, 36, 235), width=3)

        # Optional live title preview inside unobstructed upper-center title safe zone
        if title:
            ty = int(ch * (0.20 if aspect == "9:16" else 0.18))
            tb = d.textbbox((0, 0), title, font=f_title)
            tw = tb[2] - tb[0]
            th = tb[3] - tb[1]
            tx = max(14, (cw - tw) // 2)
            # Subtle dark pill behind title for legibility check
            d.rounded_rectangle([tx - 12, ty - 8, tx + tw + 12, ty + th + 12], radius=10, fill=(0, 0, 0, 145))
            d.text((tx, ty), title, fill=(255, 224, 71, 255), font=f_title, stroke_width=2, stroke_fill=(0, 0, 0, 240))
            if subtitle:
                sb = d.textbbox((0, 0), subtitle, font=f_sub)
                sw = sb[2] - sb[0]
                sx = max(14, (cw - sw) // 2)
                sy = ty + th + 20
                d.rounded_rectangle([sx - 10, sy - 5, sx + sw + 10, sy + (sb[3] - sb[1]) + 8], radius=8, fill=(0, 0, 0, 140))
                d.text((sx, sy), subtitle, fill=(255, 255, 255, 255), font=f_sub)

        merged = Image.alpha_composite(tile, ov).convert("RGB")
        px_x = pad + idx * (cw + gap)
        canvas.paste(merged, (px_x, pad))
        caption = f"#{idx + 1}  @{pk['time_sec']:.2f}s  得分 {pk['score']}"
        draw_root.text((px_x + 4, pad + ch + 10), caption, fill=(230, 234, 242), font=f_meta)

    canvas.save(out_path, format="PNG", optimize=True)
    return True


def cmd_pick_cover(args: argparse.Namespace) -> int:
    """Rank sharpest, best-exposed distinct cover frames and render a Douyin safe-zone preview sheet."""
    ffmpeg_bin = _find_binary("ffmpeg")
    ffprobe_bin = _find_binary("ffprobe")
    vid_path = Path(args.input).expanduser().resolve()
    if not vid_path.exists():
        return _emit({"ok": False, "error": f"Video not found: {vid_path}"}, code=1)

    meta = probe_file(vid_path, ffprobe_bin)
    dur = float(meta.get("duration_sec") or 0.0)
    if dur <= 0:
        return _emit({"ok": False, "error": f"Unable to probe duration of {vid_path}"}, code=1)

    out_path = Path(args.output).expanduser().resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    frames_dir = Path(args.frames_dir).expanduser().resolve() if args.frames_dir else None
    if frames_dir:
        frames_dir.mkdir(parents=True, exist_ok=True)

    cand_n = max(args.top, min(40, args.candidates))
    edge = min(0.4, dur * 0.08)
    span = max(0.2, dur - 2 * edge)
    timestamps = [round(edge + span * ((i + 0.5) / cand_n), 3) for i in range(cand_n)]

    scored: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="jy_cov_") as tmp_dir:
        tmp = Path(tmp_dir)
        use_pil = True
        try:
            import PIL  # noqa: F401
        except ImportError:
            use_pil = False

        for idx, ts in enumerate(timestamps):
            fp = tmp / f"c_{idx:03d}.png"
            cmd = [
                ffmpeg_bin,
                "-y",
                "-v",
                "error",
                "-ss",
                f"{ts:.3f}",
                "-i",
                str(vid_path),
                "-frames:v",
                "1",
                str(fp),
            ]
            if subprocess.run(cmd, capture_output=True).returncode != 0 or not fp.exists():
                continue
            if use_pil:
                metrics = _score_frame_pil(fp)
            else:
                metrics = {"score": 50.0, "sharpness": 0.0, "luma_avg": 128.0, "sat_avg": 0.0}
            scored.append({"time_sec": ts, "_tmp_path": fp, **metrics})

        if not scored:
            return _emit({"ok": False, "error": "Failed to extract any candidate cover frames."}, code=1)

        # Pick Top-N with minimum time separation so candidates represent distinct moments
        scored.sort(key=lambda x: -x["score"])
        min_gap = max(0.8, dur / (max(1, args.top) * 2.4))
        picks: list[dict[str, Any]] = []
        for item in scored:
            if all(abs(item["time_sec"] - p["time_sec"]) >= min_gap for p in picks):
                picks.append(item)
                if len(picks) >= args.top:
                    break
        if len(picks) < args.top:
            for item in scored:
                if item not in picks:
                    picks.append(item)
                    if len(picks) >= args.top:
                        break

        picks.sort(key=lambda x: -x["score"])
        saved_frames: list[dict[str, Any]] = []
        for rank, pk in enumerate(picks, 1):
            saved_p = None
            if frames_dir:
                saved_p = frames_dir / f"cover_{rank:02d}_{pk['time_sec']:.2f}s.png"
                shutil.copy2(pk["_tmp_path"], saved_p)
            saved_frames.append(
                {
                    "rank": rank,
                    "time_sec": pk["time_sec"],
                    "score": pk["score"],
                    "sharpness": pk["sharpness"],
                    "luma_avg": pk["luma_avg"],
                    "sat_avg": pk["sat_avg"],
                    "saved_frame": str(saved_p) if saved_p else None,
                }
            )

        preview_ok = _render_douyin_cover_sheet(
            picks, out_path, aspect=args.aspect, title=args.title, subtitle=args.subtitle
        )
        if not preview_ok:
            # Pure FFmpeg fallback tile if Pillow unavailable
            for i, pk in enumerate(picks):
                shutil.copy2(pk["_tmp_path"], tmp / f"top_{i:02d}.png")
            subprocess.run(
                [
                    ffmpeg_bin,
                    "-y",
                    "-v",
                    "error",
                    "-framerate",
                    "1",
                    "-i",
                    str(tmp / "top_%02d.png"),
                    "-vf",
                    f"scale=360:-2,tile={len(picks)}x1:padding=4:color=black",
                    "-frames:v",
                    "1",
                    str(out_path),
                ],
                capture_output=True,
            )

    return _emit(
        {
            "ok": True,
            "input": str(vid_path),
            "aspect": args.aspect,
            "preview_sheet": str(out_path),
            "safe_zone_rendered": preview_ok,
            "title_preview": args.title,
            "candidates_evaluated": len(scored),
            "top_picks": saved_frames,
        }
    )


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Zero-dependency audiovisual analysis CLI for jianying-auto.")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_pr = sub.add_parser("probe", help="Probe media file(s) or directory for resolution, fps, duration, codecs.")
    p_pr.add_argument("inputs", nargs="+", help="One or more media files or directories.")
    p_pr.add_argument("--no-recursive", action="store_true", help="Do not recurse into subdirectories.")
    p_pr.set_defaults(func=cmd_probe)

    p_cs = sub.add_parser("contact-sheet", help="Generate tiled PNG contact sheet + JSON index.")
    p_cs.add_argument("inputs", nargs="+", help="Single video file (frame strip) or multiple files/dir (overview).")
    p_cs.add_argument("-o", "--output", required=True, help="Output PNG path.")
    p_cs.add_argument("--mode", choices=["auto", "single", "folder"], default="auto")
    p_cs.add_argument("--cols", type=int, default=4, help="Grid columns (default: 4).")
    p_cs.add_argument("--tile-width", type=int, default=320, help="Width of each tile in pixels (default: 320).")
    p_cs.add_argument("--frames", type=int, default=12, help="Single-clip frame count when --interval omitted.")
    p_cs.add_argument("--interval", type=float, default=0.0, help="Single-clip frame interval in seconds.")
    p_cs.add_argument("--start", type=float, default=0.0, help="Single-clip start time in seconds.")
    p_cs.add_argument("--end", type=float, default=0.0, help="Single-clip end time in seconds (0 = full).")
    p_cs.add_argument("--per-clip", type=int, default=1, help="Multi-clip frames per video (default: 1).")
    p_cs.add_argument("--ratio", type=float, default=0.35, help="Single-frame sample position ratio (default: 0.35).")
    p_cs.add_argument("--max-frames", type=int, default=64, help="Maximum total tiles (default: 64).")
    p_cs.add_argument("--no-labels", action="store_true", help="Skip Pillow text overlay labels.")
    p_cs.add_argument("--no-recursive", action="store_true")
    p_cs.set_defaults(func=cmd_contact_sheet)

    p_sp = sub.add_parser("speech-pauses", help="Analyze interview/talking-head RMS energy and detect pauses.")
    p_sp.add_argument("input", help="Input video or audio file.")
    p_sp.add_argument("--window-sec", type=float, default=0.10, help="RMS analysis window in seconds (default: 0.10).")
    p_sp.add_argument("--threshold-db", type=float, default=None, help="Silence threshold dB (default: adaptive).")
    p_sp.add_argument("--min-pause-sec", type=float, default=0.30, help="Minimum pause duration to report (default: 0.30s).")
    p_sp.add_argument("--min-speech-sec", type=float, default=0.20, help="Minimum speech segment duration (default: 0.20s).")
    p_sp.add_argument("--include-timeline", action="store_true", help="Include raw per-window RMS dB timeline.")
    p_sp.set_defaults(func=cmd_speech_pauses)

    p_focus = sub.add_parser("check-focus", help="Detect soft frames and focus hunting in selected source ranges.")
    p_focus.add_argument("input", nargs="?", help="Single local video file.")
    p_focus.add_argument("--plan", help="Audit moving-video segments used in this plan.")
    p_focus.add_argument("--src-start", "--src_start", type=float, help="Source in-point in seconds (default: 0).")
    p_focus.add_argument("--src-end", "--src_end", type=float, help="Source out-point in seconds (default: source end).")
    p_focus.add_argument("--threshold", type=float, default=65.0, help="Minimum Laplacian variance (default: 65).")
    p_focus.add_argument("--hunt-ratio", type=float, default=.50, help="Threshold for head/mid-tail focus ratio (default: .5).")
    p_focus.set_defaults(func=cmd_check_focus)

    p_tail = sub.add_parser("check-tail-audio", help="Check whether energy persists through an interview audio cut.")
    p_tail.add_argument("input", nargs="?", help="Single local audio or video source.")
    p_tail.add_argument("--plan", help="Check audible interview voice source out-points used in this plan.")
    p_tail.add_argument("--cut", "--src-end", "--src_end", dest="src_end", type=float, help="Single source out-point in seconds.")
    p_tail.add_argument("--threshold-db", type=float, help="Override the adaptive RMS threshold in dBFS.")
    p_tail.set_defaults(func=cmd_check_tail_audio)

    p_bt = sub.add_parser("detect-beats", help="Detect BPM, beat grid, energy drops, and recommended beat-align trim.")
    p_bt.add_argument("input", help="Input music/audio file.")
    p_bt.add_argument("--min-bpm", type=float, default=75.0, help="Minimum BPM search bound (default: 75).")
    p_bt.add_argument("--max-bpm", type=float, default=175.0, help="Maximum BPM search bound (default: 175).")
    p_bt.add_argument("--max-sec", type=float, default=90.0, help="Max seconds to analyze (default: 90; 0 = full).")
    p_bt.add_argument("--max-beats", type=int, default=160, help="Max beat timestamps to emit (default: 160).")
    p_bt.set_defaults(func=cmd_detect_beats)

    p_dk = sub.add_parser("duck-bgm", help="Render smoothly ducked 48kHz stereo BGM WAV.")
    p_dk.add_argument("input", help="Input BGM audio/video file.")
    p_dk.add_argument("-o", "--output", required=True, help="Output WAV path.")
    p_dk.add_argument("--start", type=float, default=0.0, help="Source trim start seconds (e.g. beat offset).")
    p_dk.add_argument("--duration", type=float, default=30.0, help="Target output duration seconds.")
    p_dk.add_argument("--base-db", type=float, default=-10.0, help="Base music level in dB (default: -10).")
    p_dk.add_argument("--duck", action="append", default=[], help="Duck window 'start-end:db', repeatable (e.g. '8.0-20.0:-22').")
    p_dk.add_argument("--ramp", type=float, default=0.45, help="Smooth duck ramp seconds (default: 0.45).")
    p_dk.add_argument("--fade-in", type=float, default=0.4, help="Fade-in seconds (default: 0.4).")
    p_dk.add_argument("--fade-out", type=float, default=1.0, help="Fade-out seconds (default: 1.0).")
    p_dk.add_argument("--sample-rate", type=int, default=48000, help="Output sample rate (default: 48000).")
    p_dk.add_argument("--loop", action="store_true", help="Loop source BGM if shorter than --duration.")
    p_dk.set_defaults(func=cmd_duck_bgm)


    p_af = sub.add_parser("audio-preflight", help="Measure interview channel imbalance and optionally write a centered copy.")
    p_af.add_argument("inputs", nargs="+", help="Audio/video files or directories; only the first audio stream is analyzed.")
    p_af.add_argument("--fix", action="store_true", help="Mirror a strong channel when mismatch is flagged; never replace originals.")
    p_af.add_argument("--out-dir", help="Required when fixing; video stream-copy to MP4/AAC when compatible, else MKV/PCM.")
    p_af.add_argument("--no-recursive", action="store_true")
    p_af.set_defaults(func=cmd_audio_preflight)

    p_pv = sub.add_parser("polish-voice", help="Offline channel repair, mild denoise, EQ, compression and -16 LUFS normalization.")
    p_pv.add_argument("inputs", nargs="+", help="One or more interview audio/video files or directories.")
    p_pv.add_argument("--out-dir", required=True, help="Write 48 kHz stereo audio stems here; originals are never replaced.")
    p_pv.add_argument("--format", choices=["wav", "m4a"], default="wav", help="24-bit PCM WAV or 256 kbps AAC in M4A.")
    p_pv.add_argument("--no-recursive", action="store_true")
    p_pv.set_defaults(func=cmd_polish_voice)

    p_mb = sub.add_parser("master-bgm", help="Trim and master fresh BGM, adapt loudness under voice, optionally splice a quieter ending.")
    p_mb.add_argument("input", help="Already selected source music.")
    p_mb.add_argument("-o", "--output", required=True, help="New output WAV.")
    p_mb.add_argument("--from-plan", help="Read the target duration and interview voice windows from a JSON plan.")
    p_mb.add_argument("--duration", type=float, help="Target edit duration seconds; overrides plan timing.")
    p_mb.add_argument("--start", type=float, default=0.0, help="Optional source position; leading silence is always skipped.")
    p_mb.add_argument("--voice", action="append", help="Override plan voice windows with timeline START-END. Repeat for multiple windows.")
    p_mb.add_argument("--voice-windows", nargs="+", action="extend", dest="voice",
                      help="Override plan voice windows with one or more timeline START-END ranges.")
    p_mb.add_argument("--intro-db", type=float, default=-19.0, help="Non-voice target (dBFS RMS).")
    p_mb.add_argument("--under-db", type=float, default=-32.0, help="Voice-window target (dBFS RMS).")
    p_mb.add_argument("--ramp", type=float, default=0.45, help="Seconds of duck ramp before and after voice.")
    p_mb.add_argument("--natural-ending", action="store_true", help="Crossfade a detected quieter source ending; report fallback if none fits.")
    p_mb.add_argument("--loop", action="store_true", help="Explicitly allow repeated music if source is shorter than the edit.")
    p_mb.set_defaults(func=cmd_master_bgm)

    p_sf = sub.add_parser("calibrate-sfx", help="Trim, EQ, level and limit a supplied sound effect offline.")
    p_sf.add_argument("input", help="Licensed SFX file; no provider/API or download is used.")
    p_sf.add_argument("-o", "--output", required=True, help="New WAV destination.")
    p_sf.add_argument("--target-db", type=float, default=-24.0, help="Target dBFS RMS across both channels.")
    p_sf.add_argument("--variants", type=int, default=1, help="Produce 1–8 subtly different versions for repeated cuts.")
    p_sf.set_defaults(func=cmd_calibrate_sfx)

    p_ac = sub.add_parser("audit-color", help="Audit luma/saturation across clips and suggest native color offsets.")
    p_ac.add_argument("inputs", nargs="*", help="Video file(s) or directory; omit with --plan.")
    p_ac.add_argument("--plan", help="Instead audit only the source ranges used by this JSON edit plan.")
    p_ac.add_argument("--out-dir", help="Required with --plan; a separate output directory for the audit artifacts.")
    p_ac.add_argument("--samples", type=int, default=6, help="Frames sampled per clip (default: 6).")
    p_ac.add_argument("--target-y", type=float, default=0.0, help="Target YAVG reference (0 = auto median across clips).")
    p_ac.add_argument("--no-recursive", action="store_true")
    p_ac.set_defaults(func=cmd_audit_color)

    p_dr = sub.add_parser("dissect-ref", help="Dissect a reference video into a reusable shot-pacing & rhythm template.")
    p_dr.add_argument("input", help="Reference video path.")
    p_dr.add_argument("-o", "--output", help="Optional output style_template.json path.")
    p_dr.add_argument("--scene-threshold", type=float, default=0.28, help="FFmpeg scene cut sensitivity 0.1–0.6 (default: 0.28).")
    p_dr.add_argument("--min-shot-sec", type=float, default=0.45, help="Minimum shot duration in seconds (default: 0.45).")
    p_dr.add_argument("--skip-beats", action="store_true", help="Skip audio BPM/beat detection.")
    p_dr.add_argument("--contact-sheet", help="Optional PNG path to render midpoint frames of all detected shots.")
    p_dr.add_argument("--cols", type=int, default=4, help="Contact sheet grid columns (default: 4).")
    p_dr.add_argument("--max-shots", type=int, default=36, help="Max shots in contact sheet (default: 36).")
    p_dr.set_defaults(func=cmd_dissect_ref)

    p_pc = sub.add_parser("pick-cover", help="Select sharpest, best-exposed cover frames & render Douyin safe-zone preview sheet.")
    p_pc.add_argument("input", help="Input video path.")
    p_pc.add_argument("-o", "--output", required=True, help="Output Douyin safe-zone preview sheet PNG path.")
    p_pc.add_argument("--frames-dir", help="Optional directory to also save full-res clean Top-N cover PNGs.")
    p_pc.add_argument("--top", type=int, default=5, help="Number of distinct cover candidates to select (default: 5).")
    p_pc.add_argument("--candidates", type=int, default=20, help="Total frames sampled across video (default: 20).")
    p_pc.add_argument("--aspect", choices=["9:16", "3:4", "16:9"], default="9:16", help="Cover preview aspect & safe-zone template (default: 9:16).")
    p_pc.add_argument("--title", help="Optional main cover title to preview live inside safe zone.")
    p_pc.add_argument("--subtitle", help="Optional subtitle line to preview below main title.")
    p_pc.set_defaults(func=cmd_pick_cover)

    return p


def main() -> int:
    if IS_WIN and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    parser = build_parser()
    args = parser.parse_args()
    try:
        return args.func(args)
    except Exception as exc:
        return _emit({"ok": False, "error": str(exc)}, code=1)


if __name__ == "__main__":
    raise SystemExit(main())
