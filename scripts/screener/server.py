"""The local footage review HTTP server."""
from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
from functools import lru_cache
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
import json
import mimetypes
from pathlib import Path
import re
import webbrowser
import subprocess
import threading
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
from .api_proxy import (
    IS_MAC,
    _FFMPEG_SEM,
    _load_machine_profile_tier,
    _resume_tasks,
    evaluate_task,
    find_binary,
    resolve_api_key,
)
from .artifacts import (
    export_artifacts,
)
from .calibrate import (
    _collect_dir_videos,
    _expand_dir_tasks,
    build_catalog_updates,
)
from .rubric import (
    build_api_questions,
    load_rubric,
)
from .webui_template import (
    DEFAULT_REVIEW_HTML_TEMPLATE,
)

from .runner import NO_NEW_RESULTS, ScanSettings, run_screening, write_catalog_updates

@lru_cache(maxsize=12)
def _read_run(path, version):
    # Shared, read-only. A replace or rewrite changes the version key.
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    return data, {it["clip_id"]:it for it in data.get("items", []) if it.get("clip_id")}


def _snapshot(path):
    st = path.stat()
    return _read_run(path, (st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size))


@lru_cache(maxsize=12)
def _moves(path, version):
    raw = json.loads(path.read_text(encoding="utf-8-sig"))
    root = Path(raw["target_dir"])
    result = {}
    for row in raw["items"]:
        key = row["file"]
        result[key] = None if key in result else (root, Path(row["new_path"]), float(row["size_mb"]))
    return result


def resolve_original(item, run_dir):
    """Respect explicit moves within the source folder. Never guess from a basename."""
    original = Path(item["abs_path"])
    if original.is_file() or original.name != item.get("file") or not original.is_absolute():
        return original
    try:
        path = run_dir / "ab_folder_manifest.json"
        st = path.stat()
        row = _moves(path, (st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)).get(original.name)
        if row:
            root, candidate, mb = row
            if (root.parent == original.parent and root.name not in ("", ".", "..")
                    and candidate == root / original.name and candidate.is_file()
                    and not root.is_symlink() and not candidate.is_symlink()
                    and mb == float(item["size_mb"])
                    and abs(candidate.stat().st_size / 1048576 - mb) <= 0.00501):
                return candidate
    except (OSError, KeyError, ValueError, TypeError, OverflowError):
        pass
    return original


def _review_payload(path):
    raw, _ = _snapshot(path)
    items = []
    for it in raw.get("items") or []:
        if it.get("abs_path"):
            file = resolve_original(it, path.parent)
            it = dict(it, abs_path=str(file), source_missing=not file.is_file())
        items.append(it)
    return dict(raw, items=items)


def _list_runs(runs_root: Path) -> list[dict[str, Any]]:
    runs: list[dict[str, Any]] = []
    if not runs_root.exists():
        return runs
    entries = []
    for child in runs_root.iterdir():
        try:
            entries.append((child.stat().st_mtime, child))
        except OSError:
            continue
    for _, child in sorted(entries, reverse=True):
        raw_p = child / "raw_decisions.json"
        if child.is_dir() and raw_p.exists():
            try:
                d, _ = _snapshot(raw_p)
                runs.append(
                    {
                        "name": child.name,
                        "source_dir": d.get("source_dir", ""),
                        "clip_count": len(d.get("items") or []),
                        "default_preset": d.get("default_preset", "promo_hype"),
                        "generated_at": d.get("generated_at", ""),
                    }
                )
            except Exception:
                continue
    return runs

def _find_proxy_for_item(item: dict[str, Any], run_dir: Path) -> Path | None:
    """Use only the stored exact path, optionally rebased to a relocated run."""
    raw = item.get("proxy_path")
    if not raw:
        return None
    path = Path(raw)
    if path.is_file():
        return path
    if path.parent.name == ".proxy_cache" and re.search(r"_[a-f0-9]{24}\.mp4$", path.name):
        relocated = run_dir / ".proxy_cache" / path.name
        if relocated.is_file():
            return relocated
    return None


def create_webui_server(
    runs_root: Path,
    host: str = "127.0.0.1",
    port: int = 8765,
    rubric_path: Path | None = None,
) -> ThreadingHTTPServer:
    runs_root.mkdir(parents=True, exist_ok=True)
    jobs: list[dict[str, Any]] = []
    jobs_lock = threading.Lock()

    def _run_bg_scan(job: dict[str, Any], folder: Path, run_name: str, preset: str, workers: int) -> None:
        try:
            api_key = resolve_api_key(None)
            if not api_key:
                raise RuntimeError("未检测到 Gemini API Key（请配置 GEMINI_API_KEY 或运行 gemini-api configure）")
            rubric = load_rubric(rubric_path, None)
            ffmpeg_bin = find_binary("ffmpeg")
            ffprobe_bin = find_binary("ffprobe")
            files = _collect_dir_videos(folder, None, False, None)
            tasks = _expand_dir_tasks(folder, files, ffprobe_bin, 180.0, 45.0)
            if not tasks:
                raise RuntimeError(f"目录内未找到支持的视频文件：{folder}")

            out_dir = runs_root / run_name
            api_questions = build_api_questions(rubric)
            active_prof = _load_machine_profile_tier("auto")
            web_lite = active_prof == "lite"
            web_workers = 1 if web_lite else max(1, workers)
            web_fps = 0.5 if web_lite else 2.0
            web_max_h = 360 if web_lite else 480
            web_threads = 2 if web_lite else 0
            web_sem = threading.Semaphore(1) if web_lite else _FFMPEG_SEM

            def started(total: int, _pending: int, cached: int) -> None:
                with jobs_lock:
                    job["total"] = total
                    job["done"] = cached

            def scored(_done: int, _total: int, item: dict[str, Any]) -> None:
                with jobs_lock:
                    job["done"] += 1
                    job["last_file"] = item["file"]

            def failed(_done: int, _total: int, issue: dict[str, str]) -> None:
                with jobs_lock:
                    job["failed"] += 1
                    job["last_file"] = f"ERROR: {issue['clip_id']} ({issue['error']})"

            result = run_screening(
                tasks=tasks, api_key=api_key, rubric=rubric, questions=api_questions, preset=preset,
                out_dir=out_dir, source_label=str(folder), settings=ScanSettings(
                    workers=web_workers, ffmpeg_bin=ffmpeg_bin, ffprobe_bin=ffprobe_bin,
                    resolution="low", fps=web_fps, max_height=web_max_h,
                    low_spec=web_lite, ffmpeg_threads=web_threads, ffmpeg_semaphore=web_sem,
                ),
                resume=_resume_tasks, evaluate=evaluate_task, publish=export_artifacts,
                on_start=started, on_success=scored, on_failure=failed,
                should_checkpoint=lambda _done, saved: saved == 1 or saved % 3 == 0,
                executor_api=concurrent.futures,
            )
            if result.artifacts is None:
                raise RuntimeError(NO_NEW_RESULTS)
            write_catalog_updates(
                out_dir / "updates.json", result.items, rubric, preset,
                build_updates=build_catalog_updates, auto_exclude_d=True,
            )
            with jobs_lock:
                job["status"] = "completed"
        except Exception as exc:
            with jobs_lock:
                job["status"] = "failed"
                job["error"] = str(exc)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send_json(self, obj: Any, status: int = 200) -> None:
            data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _stream_file(self, file_path: Path, content_type: str | None = None) -> None:
            if not file_path.exists() or not file_path.is_file():
                self.send_error(404, "File not found")
                return
            size = file_path.stat().st_size
            ctype = content_type or mimetypes.guess_type(str(file_path))[0] or "application/octet-stream"
            range_hdr = self.headers.get("Range")
            start, end = 0, size - 1
            status = 200
            if range_hdr and range_hdr.startswith("bytes="):
                m = re.match(r"bytes=(\d*)-(\d*)", range_hdr)
                if m:
                    s_str, e_str = m.group(1), m.group(2)
                    if s_str:
                        start = int(s_str)
                        end = int(e_str) if e_str else size - 1
                    elif e_str:
                        start = max(0, size - int(e_str))
                        end = size - 1
                    start = max(0, min(start, size - 1))
                    end = max(start, min(end, size - 1))
                    status = 206

            length = end - start + 1
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(length))
            if status == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            try:
                with file_path.open("rb") as f:
                    f.seek(start)
                    remaining = length
                    while remaining > 0:
                        chunk = f.read(min(256 * 1024, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            if path == "/" or path == "/index.html":
                runs = _list_runs(runs_root)
                if runs:
                    first = runs[0]["name"]
                    payload = _review_payload(runs_root / first / "raw_decisions.json")
                    payload["run_name"] = first
                else:
                    rub = load_rubric(rubric_path, None)
                    payload = {"run_name": "", "source_dir": "", "default_preset": "promo_hype", "rubric": rub, "items": []}
                data_js = json.dumps(payload, ensure_ascii=False).replace("</script>", "<\\/script>")
                html = DEFAULT_REVIEW_HTML_TEMPLATE.replace("__EMBEDDED_DATA__", data_js).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(html)
                return

            if path == "/api/runs":
                self._send_json(_list_runs(runs_root))
                return

            if path == "/api/run":
                name = (qs.get("name") or [""])[0]
                if not name or "/" in name or "\\" in name or ".." in name:
                    self._send_json({"ok": False, "error": "Invalid run name"}, 400)
                    return
                raw_p = runs_root / name / "raw_decisions.json"
                if not raw_p.exists():
                    self._send_json({"ok": False, "error": "Run not found"}, 404)
                    return
                payload = _review_payload(raw_p)
                payload["run_name"] = name
                self._send_json(payload)
                return

            if path == "/api/jobs":
                with jobs_lock:
                    self._send_json(list(jobs))
                return

            if path.startswith("/thumbs/"):
                parts = [urllib.parse.unquote(p) for p in path.split("/")[2:]]
                if len(parts) != 2 or any(".." in x or "/" in x or "\\" in x for x in parts):
                    self.send_error(400)
                    return
                self._stream_file(runs_root / parts[0] / "thumbs" / parts[1], "image/jpeg")
                return

            if path == "/api/video":
                run_name = (qs.get("run") or [""])[0]
                clip_id = (qs.get("clip_id") or [""])[0]
                mode = (qs.get("mode") or ["orig"])[0]
                if not run_name or "/" in run_name or ".." in run_name:
                    self.send_error(400)
                    return
                run_dir = runs_root / run_name
                raw_p = run_dir / "raw_decisions.json"
                if not raw_p.exists():
                    self.send_error(404)
                    return
                _, by_id = _snapshot(raw_p)
                target = by_id.get(clip_id)
                if not target:
                    self.send_error(404, "Clip not found")
                    return
                if mode == "proxy":
                    vp = _find_proxy_for_item(target, run_dir)
                    if vp is None:
                        self.send_error(404, "Exact proxy not found; select the original clip")
                        return
                else:
                    vp = resolve_original(target, run_dir)
                self._stream_file(vp, "video/mp4")
                return

            self.send_error(404)

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}

            if path == "/api/pick-folder":
                if not IS_MAC:
                    self._send_json({"ok": False, "error": "仅 macOS 支持弹窗选文件夹，请直接粘贴路径"})
                    return
                try:
                    out = subprocess.check_output(
                        ["osascript", "-e", 'POSIX path of (choose folder with prompt "选择要审核的视频素材目录")'],
                        stderr=subprocess.DEVNULL,
                        text=True,
                        timeout=120,
                    ).strip().rstrip("/")
                    self._send_json({"ok": True, "path": out})
                except Exception:
                    self._send_json({"ok": False, "error": "已取消选择文件夹"})
                return

            if path == "/api/scan":
                dir_str = str(body.get("dir") or "").strip()
                folder = Path(dir_str).expanduser().resolve()
                if not dir_str or not folder.exists() or not folder.is_dir():
                    self._send_json({"ok": False, "error": f"目录不存在：{dir_str}"}, 400)
                    return
                run_name = re.sub(r"[/\\:*?\"<>|]", "_", str(body.get("run_name") or "").strip() or folder.name)
                preset = str(body.get("preset") or "promo_hype")
                workers = max(1, min(12, int(body.get("workers") or 6)))
                job = {
                    "id": hashlib.sha1(f"{run_name}-{time.time()}".encode()).hexdigest()[:8],
                    "run_name": run_name,
                    "dir": str(folder),
                    "preset": preset,
                    "status": "running",
                    "done": 0,
                    "total": 0,
                    "failed": 0,
                    "last_file": "",
                    "error": "",
                }
                with jobs_lock:
                    jobs.insert(0, job)
                t = threading.Thread(target=_run_bg_scan, args=(job, folder, run_name, preset, workers), daemon=True)
                t.start()
                self._send_json({"ok": True, "job_id": job["id"], "run_name": run_name})
                return

            self.send_error(404)

    return ThreadingHTTPServer((host, port), Handler)

def cmd_serve(args: argparse.Namespace) -> int:
    runs_root = Path(args.runs_root).expanduser().resolve()
    rubric_p = Path(args.rubric).expanduser().resolve() if args.rubric else None
    server = create_webui_server(runs_root, host=args.host, port=args.port, rubric_path=rubric_p)
    url = f"http://{args.host}:{args.port}"
    print(f"jianying-auto 通用选片控制台已启动：{url}", flush=True)
    print(f"项目存储根目录：{runs_root}", flush=True)
    if args.open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止服务。")
    finally:
        server.server_close()
    return 0
