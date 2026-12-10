"""Shared execution for a CLI or WebUI footage screening run.

Adapters own request validation, profile defaults, and how progress is represented.
The same runner owns resume, scoring, checkpoint/final publication, and the
all-failed rule that preserves the last usable artifacts.
"""
from __future__ import annotations

import concurrent.futures
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
import threading
import time

if '.' in __package__:
    from ..jy_core import fs_atomic
else:
    from jy_core import fs_atomic


NO_NEW_RESULTS = "No new results; previous score artifacts were left unchanged."


class ReportPublicationError(RuntimeError):
    """Run-level report failure, not a failure to score an individual clip."""


@dataclass(frozen=True)
class ScanSettings:
    workers: int
    ffmpeg_bin: str
    ffprobe_bin: str
    resolution: str
    fps: float
    max_height: int
    low_spec: bool
    ffmpeg_threads: int
    ffmpeg_semaphore: threading.Semaphore
    allow_resume: bool = True


@dataclass
class ScanResult:
    items: list[dict[str, Any]]
    errors: list[dict[str, str]]
    artifacts: tuple[Path, Path, Path] | None
    wall_seconds: float


def run_screening(
    *,
    tasks: list[dict[str, Any]],
    api_key: str,
    rubric: dict[str, Any],
    questions: dict[str, Any],
    preset: str,
    out_dir: Path,
    source_label: str,
    settings: ScanSettings,
    resume: Callable[..., tuple[list, list]],
    evaluate: Callable[..., dict[str, Any]],
    publish: Callable[..., tuple[Path, Path, Path]],
    on_start: Callable[[int, int, int], None],
    on_success: Callable[[int, int, dict[str, Any]], None],
    on_failure: Callable[[int, int, dict[str, str]], None],
    should_checkpoint: Callable[[int, int], bool],
    executor_api=concurrent.futures,
    clock: Callable[[], float] = time.perf_counter,
) -> ScanResult:
    """Run one scan with the caller's existing callbacks and publication cadence."""
    out_dir.mkdir(parents=True, exist_ok=True)
    pending, items = resume(
        tasks, out_dir / "raw_decisions.json", rubric, questions,
        resolution=settings.resolution, fps=settings.fps, max_height=settings.max_height,
        low_spec=settings.low_spec, allow_resume=settings.allow_resume,
    )
    errors: list[dict[str, str]] = []
    t0 = clock()
    def publish_report(phase: str) -> tuple[Path, Path, Path]:
        try:
            return publish(items, rubric, preset, out_dir, source_label)
        except Exception as exc:
            raise ReportPublicationError(f"Could not publish {phase} screening report: {exc}") from exc

    on_start(len(tasks), len(pending), len(items))
    if pending:
        with executor_api.ThreadPoolExecutor(max_workers=max(1, settings.workers)) as pool:
            futures = {
                pool.submit(
                    evaluate, task, api_key, questions, rubric, out_dir / ".proxy_cache",
                    out_dir / "thumbs", settings.ffmpeg_bin, settings.ffprobe_bin,
                    settings.resolution, settings.fps, settings.max_height, settings.low_spec,
                    settings.ffmpeg_threads, settings.ffmpeg_semaphore,
                ): task
                for task in pending
            }
            for done, future in enumerate(executor_api.as_completed(futures), 1):
                task = futures[future]
                try:
                    item = future.result()
                except Exception as exc:
                    issue = {"clip_id": task["clip_id"], "error": str(exc)}
                    errors.append(issue)
                    on_failure(done, len(pending), issue)
                    continue
                items.append(item)
                on_success(done, len(pending), item)
                if should_checkpoint(done, len(items)):
                    publish_report("checkpoint")

    wall_seconds = round(clock() - t0, 2)
    artifacts = None if errors and not items else publish_report("final")
    return ScanResult(items, errors, artifacts, wall_seconds)


def write_catalog_updates(
    path: Path,
    items: list[dict[str, Any]],
    rubric: dict[str, Any],
    preset: str,
    *,
    build_updates: Callable[..., Any],
    auto_exclude_d: bool,
) -> None:
    updates = build_updates(items, rubric, preset, auto_exclude_d=auto_exclude_d)
    path.parent.mkdir(parents=True, exist_ok=True)
    fs_atomic.write_json_atomic(path, updates, ensure_ascii=False, indent=2)
