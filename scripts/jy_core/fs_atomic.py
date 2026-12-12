"""Same-filesystem staging and publication shared by draft, plan, catalog, and export tools."""
from __future__ import annotations

from contextlib import contextmanager
import errno
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time
from typing import Callable, Iterator, TextIO


class DestinationExistsError(FileExistsError):
    """The final path was claimed before a no-overwrite publication could complete."""


def create_staging_dir(parent: Path, *, prefix: str) -> Path:
    """Make a private adjacent staging directory whose lifetime is managed by the caller."""
    return Path(tempfile.mkdtemp(prefix=prefix, dir=parent))


@contextmanager
def staged_text(
    target: Path,
    payload: str | Callable[[TextIO], None],
    *,
    prefix: str | None = None,
    suffix: str = ".tmp",
    newline: str | None = None,
    sync: bool = False,
) -> Iterator[Path]:
    """Stage UTF-8 text; close the handle before validating/publishing it, and always clean up."""
    fd, name = tempfile.mkstemp(prefix=prefix or f".{target.name}.", suffix=suffix, dir=target.parent)
    staging = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline=newline) as f:
            if callable(payload):
                payload(f)
            else:
                f.write(payload)
            if sync:
                f.flush()
                os.fsync(f.fileno())
        yield staging
    finally:
        staging.unlink(missing_ok=True)


def publish_staged_file(staged: Path, target: Path) -> None:
    """Replace a file only after its caller-specific checks have passed."""
    os.replace(staged, target)


_publish_files_lock = threading.Lock()


def publish_staged_files(files: list[tuple[Path, Path]]) -> None:
    """Replace sibling files individually, restoring the old set on a publish error.

    Callers must finish preparing every file before calling this function.
    The final item may be a commit marker for readers (e.g. the resume JSON).
    Multiple filesystem names cannot be swapped in a single atomic operation.
    """
    if not files:
        return
    parents = {target.parent.resolve() for _, target in files}
    if len(parents) != 1 or len({target for _, target in files}) != len(files):
        raise ValueError("Batch targets must be distinct siblings")
    with _publish_files_lock:
        backup_dir = create_staging_dir(parents.pop(), prefix=".jy-rollback-")
        originals: dict[Path, Path | None] = {}
        published: list[Path] = []
        keep_backup = False
        try:
            for i, (_staged, target) in enumerate(files):
                old = backup_dir / str(i)
                try:
                    shutil.copy2(target, old, follow_symlinks=False)
                except FileNotFoundError:
                    originals[target] = None
                else:
                    originals[target] = old
            for staged, target in files:
                publish_staged_file(staged, target)
                published.append(target)
        except BaseException as exc:
            rollback_errors = []
            for target in reversed(published):
                old = originals[target]
                try:
                    if old is None:
                        target.unlink()
                    else:
                        publish_staged_file(old, target)
                except OSError as restore_error:
                    rollback_errors.append(f"{target.name}: {restore_error}")
            if rollback_errors:
                keep_backup = True
                raise RuntimeError(
                    f"Publication failed ({exc}); incomplete rollback ({'; '.join(rollback_errors)}). "
                    f"Remaining backups: {backup_dir}"
                ) from exc
            raise
        finally:
            if not keep_backup:
                shutil.rmtree(backup_dir, ignore_errors=True)


def atomic_write_text(target: Path, payload: str, *, staging_path: Path | None = None) -> None:
    """Publish a text file; allow legacy callers to retain their established sibling temp name."""
    if staging_path is not None:
        staging_path.write_text(payload, encoding="utf-8")
        publish_staged_file(staging_path, target)
        return
    with staged_text(target, payload) as staging:
        publish_staged_file(staging, target)


# Both spellings are supported so callers may migrate without changing their seams.
write_text_atomic = atomic_write_text


def write_json_atomic(target: Path, payload: object, *, staging_path: Path | None = None,
                      **json_options) -> None:
    """Serialize JSON with caller-supplied formatting, then atomically publish."""
    write_text_atomic(target, json.dumps(payload, **json_options), staging_path=staging_path)


def _rename_exclusive(source: Path, target: Path) -> None:
    """One OS operation: never replace even an empty destination directory."""
    if os.name == "nt":
        os.rename(source, target)  # Windows rename always refuses an existing target.
        return

    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    src, dst = os.fsencode(source), os.fsencode(target)
    if b"\0" in src or b"\0" in dst:
        raise ValueError("Embedded null byte in path")
    if sys.platform == "darwin" and hasattr(libc, "renamex_np"):
        rename = libc.renamex_np
        rename.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        args = (src, dst, 0x00000004)  # RENAME_EXCL
    elif sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
        rename = libc.renameat2
        rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        args = (-100, src, -100, dst, 1)  # AT_FDCWD, RENAME_NOREPLACE
    else:
        raise OSError(errno.ENOTSUP, "Exclusive rename unavailable; refusing unsafe publication", target)
    rename.restype = ctypes.c_int
    if rename(*args) != 0:
        code = ctypes.get_errno()
        if code in (errno.EEXIST, errno.ENOTEMPTY):
            raise FileExistsError(code, os.strerror(code), target)
        raise OSError(code, os.strerror(code), target)


def publish_staged_directory(
    staged: Path,
    target: Path,
    *,
    allow_overwrite: bool,
    exists_message: str,
    backup_prefix: str = ".tmp_bak_",
    ensure_parent: bool = True,
) -> None:
    """Publish a directory while keeping the previous target available for rollback."""
    if ensure_parent:
        target.parent.mkdir(parents=True, exist_ok=True)
    if not allow_overwrite:
        try:
            _rename_exclusive(staged, target)
        except FileExistsError as exc:
            raise FileExistsError(exists_message) from exc
        return
    backup: Path | None = None
    if target.exists():
        backup = target.parent / f"{backup_prefix}{os.getpid()}_{int(time.time() * 1000)}_{target.name}"
        os.replace(target, backup)
    try:
        os.replace(staged, target)
    except Exception:
        if backup is not None and backup.exists() and not target.exists():
            try:
                os.replace(backup, target)
            except OSError:
                pass
        raise
    else:
        if backup is not None and backup.exists():
            shutil.rmtree(backup, ignore_errors=True)


def publish_new_file(source: Path, target: Path, *, staging_prefix: str = ".jy-publish-") -> Path:
    """Publish a verified file without overwriting; keep the source on any failure."""
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=staging_prefix, dir=target.parent) as tmp:
        staged = Path(tmp) / target.name
        shutil.copy2(source, staged)
        try:
            os.link(staged, target)
        except FileExistsError as exc:
            raise DestinationExistsError(str(target)) from exc
        except OSError as exc:
            if exc.errno not in (errno.EPERM, errno.ENOSYS, errno.ENOTSUP, errno.EXDEV, errno.EACCES):
                raise
            created = False
            try:
                with target.open("xb") as out:
                    created = True
                    with staged.open("rb") as data:
                        shutil.copyfileobj(data, out, length=1024 * 1024)
                    out.flush()
                    os.fsync(out.fileno())
            except FileExistsError as collision:
                raise DestinationExistsError(str(target)) from collision
            except BaseException:
                if created:
                    target.unlink(missing_ok=True)
                raise
    # A cleanup error cannot invalidate an already verified publication.
    try:
        source.unlink()
    except OSError:
        pass
    return target
