"""Gemini scoring, media proxies, and exact-input resume."""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
if '.' in __package__:
    from ..jy_core import media_env
else:
    from jy_core import media_env
from .rubric import (
    _fps_value,
    normalize_rest_answers,
    slowmo_hint,
)

IS_WIN = sys.platform == "win32"

IS_MAC = sys.platform == "darwin"

DECISIONS_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/decisions"

FILES_UPLOAD_ENDPOINT = "https://generativelanguage.googleapis.com/upload/v1beta/files"

FILES_BASE_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta"

VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".mkv", ".avi", ".mts", ".m2ts", ".webm"}

_FFMPEG_SEM = threading.Semaphore(2)

_HWACCELS_CACHE: list[str] | None = None

_HWACCELS_LOCK = threading.Lock()

def _load_machine_profile_tier(explicit_profile: str = "auto") -> str:
    if explicit_profile and explicit_profile != "auto":
        return explicit_profile
    env_p = os.environ.get("JIANYING_AUTO_PROFILE", "").strip().lower()
    if env_p in ("lite", "standard", "performance"):
        return env_p
    prof_path = media_env.profile_path()
    if prof_path.is_file():
        try:
            data = json.loads(prof_path.read_text(encoding="utf-8"))
            tier = str(data.get("profile") or "").strip().lower()
            if tier in ("lite", "standard", "performance"):
                return tier
        except Exception:
            pass
    return "standard"

def _detect_win_hwaccels(ffmpeg_bin: str) -> list[str]:
    global _HWACCELS_CACHE
    with _HWACCELS_LOCK:
        if _HWACCELS_CACHE is None:
            _HWACCELS_CACHE = media_env.probe_ffmpeg_hwaccels(ffmpeg_bin, lowercase=True, run=subprocess.run)
        return _HWACCELS_CACHE

def _ffmpeg_subprocess_kwargs(low_priority: bool) -> dict[str, Any]:
    if not low_priority:
        return {}
    if IS_WIN:
        return {"creationflags": 0x00004000}  # BELOW_NORMAL_PRIORITY_CLASS
    def _lower_nice() -> None:
        try:
            os.nice(10)
        except OSError:
            pass
    return {"preexec_fn": _lower_nice}

def find_binary(name: str) -> str:
    found = media_env.find_path_binary(name, is_mac=IS_MAC, mac_fallbacks=media_env.mac_jianying_binary_paths(name)[-1:])
    if found:
        return found
    raise RuntimeError(f"Required media binary '{name}' not found in PATH.")

def probe_video_meta(path: Path, ffprobe_bin: str) -> dict[str, Any]:
    try:
        out = subprocess.check_output(
            media_env.ffprobe_command(
                ffprobe_bin, path, input_options=("-select_streams", "v:0"),
                reports=("-show_entries", "stream=width,height,avg_frame_rate,r_frame_rate:format=duration"),
                json_option="-of",
            ),
            stderr=subprocess.DEVNULL,
            timeout=10,
        )
        info = json.loads(out)
        dur = float(info.get("format", {}).get("duration", 0.0))
        st = info.get("streams", [{}])[0]
        return {
            "duration_sec": round(dur, 2),
            "width": int(st.get("width", 0) or 0),
            "height": int(st.get("height", 0) or 0),
            "src_fps": _fps_value(st.get("avg_frame_rate")) or _fps_value(st.get("r_frame_rate")),
            "size_mb": round(path.stat().st_size / (1024 * 1024), 2),
        }
    except Exception:
        return {
            "duration_sec": 0.0,
            "width": 0,
            "height": 0,
            "src_fps": 0.0,
            "size_mb": round(path.stat().st_size / (1024 * 1024), 2),
        }

def resolve_api_key(explicit_key: str | None = None) -> str | None:
    """Resolve Gemini API key without logging or exposing secrets. Returns None if unavailable."""
    if explicit_key and explicit_key.strip():
        return explicit_key.strip()
    for env_name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        val = os.environ.get(env_name, "").strip()
        if val:
            return val
    if IS_MAC:
        try:
            out = subprocess.check_output(
                ["security", "find-generic-password", "-s", "gemini-api", "-a", "api-key", "-w"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=5,
            ).strip()
            if out.startswith("go-keyring-base64:"):
                out = base64.b64decode(out.split(":", 1)[1]).decode("utf-8").strip()
            if out:
                return out
        except Exception:
            pass
    # Fallback: ~/.config/gemini-api/config.yaml if key stored in plain yaml
    cfg = Path.home() / ".config" / "gemini-api" / "config.yaml"
    if cfg.exists():
        try:
            for line in cfg.read_text(encoding="utf-8", errors="ignore").splitlines():
                s = line.strip()
                if s.startswith("api_key:") or s.startswith("api-key:"):
                    val = s.split(":", 1)[1].strip().strip("\"'")
                    if val and not val.startswith("["):
                        return val
        except Exception:
            pass
    return None

def _http_json_request(
    url: str,
    api_key: str,
    payload: dict[str, Any] | None = None,
    method: str = "POST",
    timeout: int = 120,
    max_retries: int = 4,
) -> dict[str, Any]:
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"x-goog-api-key": api_key}
    if body is not None:
        headers["Content-Type"] = "application/json"

    last_err: Exception | None = None
    for attempt in range(max_retries):
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="ignore")[:500]
            except Exception:
                pass
            if exc.code in (408, 429, 500, 502, 503, 504) and attempt < max_retries - 1:
                time.sleep(min(15.0, 1.5 * (2 ** attempt)))
                last_err = RuntimeError(f"HTTP {exc.code}: {err_body}")
                continue
            raise RuntimeError(f"Gemini Decisions API HTTP {exc.code}: {err_body}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            last_err = exc
            if attempt < max_retries - 1:
                time.sleep(min(15.0, 1.5 * (2 ** attempt)))
                continue
            raise RuntimeError(f"Gemini Decisions API network error: {exc}") from exc
    raise RuntimeError(f"Gemini Decisions API failed after retries: {last_err}")

def _upload_via_files_api(file_path: Path, api_key: str, mime_type: str = "video/mp4") -> tuple[str, str]:
    """Zero-dep resumable upload to Gemini Files API; returns (file_name, file_uri)."""
    file_bytes = file_path.read_bytes()
    start_meta = json.dumps({"file": {"display_name": file_path.name}}).encode("utf-8")
    start_req = urllib.request.Request(
        FILES_UPLOAD_ENDPOINT,
        data=start_meta,
        headers={
            "x-goog-api-key": api_key,
            "X-Goog-Upload-Protocol": "resumable",
            "X-Goog-Upload-Command": "start",
            "X-Goog-Upload-Header-Content-Length": str(len(file_bytes)),
            "X-Goog-Upload-Header-Content-Type": mime_type,
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(start_req, timeout=60) as resp:
        upload_url = resp.headers.get("X-Goog-Upload-URL") or resp.headers.get("x-goog-upload-url")
    if not upload_url:
        raise RuntimeError("Files API did not return X-Goog-Upload-URL")

    up_req = urllib.request.Request(
        upload_url,
        data=file_bytes,
        headers={
            "Content-Length": str(len(file_bytes)),
            "X-Goog-Upload-Offset": "0",
            "X-Goog-Upload-Command": "upload, finalize",
        },
        method="POST",
    )
    with urllib.request.urlopen(up_req, timeout=300) as resp:
        info = json.loads(resp.read().decode("utf-8"))
    file_obj = info.get("file", info)
    fname = file_obj["name"]
    furi = file_obj["uri"]
    state = str(file_obj.get("state", ""))
    for _ in range(90):
        if state == "ACTIVE":
            return fname, furi
        if state == "FAILED":
            raise RuntimeError(f"Uploaded file processing failed: {fname}")
        time.sleep(1.5)
        st = _http_json_request(f"{FILES_BASE_ENDPOINT}/{fname}", api_key=api_key, payload=None, method="GET")
        state = str(st.get("state", ""))
        furi = st.get("uri", furi)
    raise RuntimeError(f"Timed out waiting for file ACTIVE state: {fname}")

def _delete_uploaded_file(file_name: str, api_key: str) -> None:
    try:
        _http_json_request(f"{FILES_BASE_ENDPOINT}/{file_name}", api_key=api_key, payload=None, method="DELETE", max_retries=1)
    except Exception:
        pass

def build_proxy_and_thumb(
    src: Path,
    cache_dir: Path,
    thumb_dir: Path,
    clip_id: str,
    ffmpeg_bin: str,
    ffprobe_bin: str,
    start_sec: float | None = None,
    seg_dur: float | None = None,
    max_height: int = 480,
    fps: float = 2.0,
    low_spec: bool = False,
    ffmpeg_threads: int = 0,
    ffmpeg_sem: threading.Semaphore | None = None,
) -> tuple[Path, Path, float]:
    cache_dir.mkdir(parents=True, exist_ok=True)
    thumb_dir.mkdir(parents=True, exist_ok=True)
    seg_tag = (start_sec, seg_dur)
    mode_tag = "lite" if low_spec else "std"
    key = hashlib.sha256(json.dumps(
        (_source_version(src), seg_tag, max_height, fps, mode_tag),
        ensure_ascii=False, allow_nan=False,
    ).encode("utf-8")).hexdigest()[:24]
    proxy_path = cache_dir / f"{src.stem}_{key}.mp4"
    thumb_name = f"{key}_{src.stem}.jpg"
    thumb_path = thumb_dir / thumb_name

    t0 = time.perf_counter()
    if not (proxy_path.exists() and proxy_path.stat().st_size > 0):
        vf = f"fps={fps},scale=-2:'min({max_height},ih)'"
        base_cmd = [ffmpeg_bin, "-y", "-v", "error"]
        if start_sec is not None:
            base_cmd += ["-ss", f"{start_sec:.2f}"]
        base_cmd += ["-i", str(src)]
        if seg_dur is not None:
            base_cmd += ["-t", f"{seg_dur:.2f}"]

        tmp_proxy = proxy_path.with_suffix(".tmp.mp4")
        thr_args = ["-threads", str(ffmpeg_threads)] if ffmpeg_threads > 0 else []
        audio_tail = thr_args + ["-c:a", "aac", "-ac", "1", "-ar", "16000", "-b:a", "32k", "-movflags", "+faststart", str(tmp_proxy)]
        x264_preset = "ultrafast" if low_spec else "veryfast"
        x264_crf = "32" if low_spec else "28"
        enc_attempts: list[list[str]] = []
        if IS_MAC:
            hw_base = [ffmpeg_bin, "-y", "-v", "error", "-hwaccel", "videotoolbox"]
            if start_sec is not None:
                hw_base += ["-ss", f"{start_sec:.2f}"]
            hw_base += ["-i", str(src)]
            if seg_dur is not None:
                hw_base += ["-t", f"{seg_dur:.2f}"]
            vt_bitrate = "380k" if low_spec else "550k"
            enc_attempts.append(hw_base + ["-vf", vf, "-c:v", "h264_videotoolbox", "-b:v", vt_bitrate, "-pix_fmt", "yuv420p"] + audio_tail)
            enc_attempts.append(base_cmd + ["-vf", vf, "-c:v", "h264_videotoolbox", "-b:v", vt_bitrate, "-pix_fmt", "yuv420p"] + audio_tail)
        elif IS_WIN:
            win_accels = _detect_win_hwaccels(ffmpeg_bin)
            for accel in ("d3d11va", "dxva2", "qsv", "cuda"):
                if accel in win_accels:
                    hw_base = [ffmpeg_bin, "-y", "-v", "error", "-hwaccel", accel]
                    if start_sec is not None:
                        hw_base += ["-ss", f"{start_sec:.2f}"]
                    hw_base += ["-i", str(src)]
                    if seg_dur is not None:
                        hw_base += ["-t", f"{seg_dur:.2f}"]
                    enc_attempts.append(
                        hw_base + ["-vf", vf, "-c:v", "libx264", "-preset", x264_preset, "-crf", x264_crf, "-pix_fmt", "yuv420p"] + audio_tail
                    )
                    break
        enc_attempts.append(base_cmd + ["-vf", vf, "-c:v", "libx264", "-preset", x264_preset, "-crf", x264_crf, "-pix_fmt", "yuv420p"] + audio_tail)

        last_err = ""
        ok = False
        sem = ffmpeg_sem or _FFMPEG_SEM
        sub_kwargs = _ffmpeg_subprocess_kwargs(low_spec)
        with sem:
            for cmd in enc_attempts:
                if tmp_proxy.exists():
                    try:
                        tmp_proxy.unlink()
                    except OSError:
                        pass
                proc = subprocess.run(cmd, capture_output=True, text=True, **sub_kwargs)
                if proc.returncode == 0 and tmp_proxy.exists() and tmp_proxy.stat().st_size > 0:
                    os.replace(tmp_proxy, proxy_path)
                    ok = True
                    break
                last_err = proc.stderr.strip()[:300]
            if not ok and tmp_proxy.exists():
                try:
                    tmp_proxy.unlink()
                except OSError:
                    pass
        if not ok:
            raise RuntimeError(f"ffmpeg proxy failed for {src.name}: {last_err}")

    if not (thumb_path.exists() and thumb_path.stat().st_size > 0):
        mid = 0.5
        try:
            out = subprocess.check_output(
                [ffprobe_bin, "-v", "error", "-show_entries", "format=duration", "-of", "json", str(proxy_path)],
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
            dur = float(json.loads(out).get("format", {}).get("duration", 1.0))
            mid = max(0.2, dur * 0.5)
        except Exception:
            pass
        subprocess.run(
            [
                ffmpeg_bin,
                "-y",
                "-v",
                "error",
                "-ss",
                f"{mid:.2f}",
                "-i",
                str(proxy_path),
                "-frames:v",
                "1",
                "-vf",
                "scale=480:-2",
                "-q:v",
                "4",
                str(thumb_path),
            ],
            capture_output=True,
            text=True,
        )

    return proxy_path, thumb_path, round(time.perf_counter() - t0, 2)

def _source_version(src: Path) -> tuple:
    """Identify this exact local file version, including replace-in-place."""
    return media_env.source_version(src)

def _resume_tasks(
    tasks: list[dict[str, Any]], raw_path: Path, rubric: dict[str, Any],
    api_questions: dict[str, Any], *, resolution: str, fps: float, max_height: int,
    low_spec: bool, allow_resume: bool = True,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Share the same cache rule between the CLI and the WebUI, fail closed for old unsigned rows."""
    existing = {}
    if allow_resume and raw_path.is_file():
        try:
            payload = json.loads(raw_path.read_text(encoding="utf-8-sig"))
            existing = {row["score_input_signature"]: row for row in payload.get("items", [])
                        if isinstance(row, dict) and isinstance(row.get("score_input_signature"), str)
                        and isinstance(row.get("answers"), dict) and row["answers"]}
        except (OSError, ValueError, AttributeError, TypeError):
            existing = {}
    query = {
        "version": 1, "endpoint": DECISIONS_ENDPOINT, "model": rubric.get("model", "gemini-decision-1"),
        "questions": api_questions, "question_schema": rubric.get("questions", {}),
        "resolution": resolution, "proxy_fps": fps, "height": max_height, "lite": low_spec,
    }
    pending, cached = [], []
    versions = {}
    for task in tasks:
        key = task["abs_path"]
        if key not in versions:
            versions[key] = _source_version(Path(key))
        source = versions[key]
        payload = {
            "source": source, "start": task.get("start_sec"), "end": task.get("end_sec"),
            "segment_duration": task.get("seg_dur"), "query": query,
        }
        signature = hashlib.sha256(json.dumps(
            payload, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"),
        ).encode("utf-8")).hexdigest()
        candidate = existing.get(signature)
        if candidate is None:
            pending.append({**task, "score_input_signature": signature, "_source_version": source})
            continue
        cached.append({
            **candidate,
            "clip_id": task["clip_id"],
            "catalog_id": task.get("catalog_id", ""),
            "file": task["rel_path"],
            "abs_path": task["abs_path"],
            "segment_label": task["segment_label"],
            "tags": task.get("tags") or [],
            **slowmo_hint(task.get("src_fps"), task.get("timeline_fps", 30)),
        })
    return pending, cached

def evaluate_task(
    task: dict[str, Any],
    api_key: str,
    api_questions: dict[str, dict[str, Any]],
    rubric: dict[str, Any],
    cache_dir: Path,
    thumb_dir: Path,
    ffmpeg_bin: str,
    ffprobe_bin: str,
    resolution: str = "low",
    fps: float = 2.0,
    max_height: int = 480,
    low_spec: bool = False,
    ffmpeg_threads: int = 0,
    ffmpeg_sem: threading.Semaphore | None = None,
) -> dict[str, Any]:
    src = Path(task["abs_path"])
    version = task.get("_source_version")
    if version is not None and _source_version(src) != version:
        raise RuntimeError(f"Source changed after scoring was planned; retry: {src.name}")
    proxy_path, thumb_path, proxy_sec = build_proxy_and_thumb(
        src=src,
        cache_dir=cache_dir,
        thumb_dir=thumb_dir,
        clip_id=task["clip_id"],
        ffmpeg_bin=ffmpeg_bin,
        ffprobe_bin=ffprobe_bin,
        start_sec=task["start_sec"],
        seg_dur=task["seg_dur"],
        max_height=max_height,
        fps=fps,
        low_spec=low_spec,
        ffmpeg_threads=ffmpeg_threads,
        ffmpeg_sem=ffmpeg_sem,
    )
    if version is not None and _source_version(src) != version:
        raise RuntimeError(f"Source changed while generating the proxy; retry: {src.name}")
    proxy_mb = round(proxy_path.stat().st_size / (1024 * 1024), 2)
    t0 = time.perf_counter()
    uploaded_name: str | None = None
    try:
        if proxy_mb <= 40.0:
            b64 = base64.b64encode(proxy_path.read_bytes()).decode("ascii")
            video_block: dict[str, Any] = {
                "type": "video",
                "data": b64,
                "mime_type": "video/mp4",
                "resolution": resolution,
            }
            transport = "inline"
        else:
            uploaded_name, file_uri = _upload_via_files_api(proxy_path, api_key=api_key)
            video_block = {
                "type": "video",
                "uri": file_uri,
                "mime_type": "video/mp4",
                "resolution": resolution,
            }
            transport = "files_api"

        resp = _http_json_request(
            DECISIONS_ENDPOINT,
            api_key=api_key,
            payload={
                "model": rubric.get("model", "gemini-decision-1"),
                "input": [video_block],
                "questions": api_questions,
            },
            method="POST",
        )
        api_sec = round(time.perf_counter() - t0, 2)
    finally:
        if uploaded_name:
            _delete_uploaded_file(uploaded_name, api_key=api_key)

    usage = resp.get("usage") or {}
    input_tokens = int(usage.get("total_input_tokens", 0) or 0)
    output_tokens = int(usage.get("total_output_tokens", 0) or 0)
    price_per_m = float(rubric.get("price_per_million_input_usd", 0.10))
    est_cost = round((input_tokens / 1_000_000) * price_per_m, 6)

    return {
        "clip_id": task["clip_id"],
        "score_input_signature": task.get("score_input_signature"),
        "catalog_id": task.get("catalog_id", ""),
        "file": task["rel_path"],
        "abs_path": task["abs_path"],
        "segment_label": task["segment_label"],
        "start_sec": task["start_sec"],
        "end_sec": task["end_sec"],
        "duration_sec": task["eval_duration_sec"],
        "orig_duration_sec": task["orig_duration_sec"],
        "size_mb": task["size_mb"],
        "proxy_mb": proxy_mb,
        "proxy_path": str(proxy_path),
        "thumb_rel": f"thumbs/{thumb_path.name}",
        "proxy_sec": proxy_sec,
        "api_sec": api_sec,
        "transport": transport,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "est_cost_usd": est_cost,
        **slowmo_hint(task.get("src_fps"), task.get("timeline_fps", 30)),
        "tags": task.get("tags") or [],
        "answers": normalize_rest_answers(resp.get("answers") or {}, rubric["questions"]),
    }
