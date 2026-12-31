"""Move a downloaded item from the in-progress folder (A) to the completed folder (B).

The item is whatever the source holds under its name, downloaded as-is into A:
- a single file   A/X.mkv  -> B/X.mkv
- a folder        A/Rel/   -> B/Rel/
- a folder with archives: extraction ran in place, so only the files that were
  not downloaded (the extracted ones) move, to B/Rel/. Archives stay in A for cleanup.

Moves are renames on the same drive. Across drives the data is copied into
<target>.haularr.part, renamed into place, and only then is the source deleted.
"""

from __future__ import annotations

import errno
import logging
import os
import shutil
import stat
from collections.abc import Callable, Generator
from dataclasses import dataclass, field
from pathlib import Path

from app.task_runner import pools, runner

logger = logging.getLogger(__name__)

CHUNK = 8 * 1024 * 1024
PART_SUFFIX = ".haularr.part"  # ours alone: a plain .part may be a real published file

_EXT = "\\\\?\\"  # the 4 chars \\?\ : Windows extended-length path prefix


def long_path(p: Path | str) -> Path:
    """Extended-length form on Windows, so paths past MAX_PATH (260) work instead of
    failing (WinError 3) or being silently skipped by rglob."""
    p = Path(p)
    if os.name != "nt" or str(p).startswith(_EXT):
        return p
    return Path(_EXT + str(p.resolve()))


def plain_path(p: Path | str) -> str:
    return str(p).removeprefix(_EXT)


@dataclass
class PublicationResult:
    success: bool
    published_path: str = ""
    published_files: list[str] = field(default_factory=list)
    error: str = ""


def _rename(src: Path, dst: Path) -> bool:
    """Rename src to dst; False when dst is on another drive."""
    try:
        os.rename(src, dst)
    except OSError as e:
        if e.errno == errno.EXDEV:  # not same device
            return False
        raise
    return True


def _is_folder(path: Path) -> bool:
    return path.is_dir() and not path.is_symlink()


def _size(path: Path) -> int:
    """Bytes of the regular files at or under path (links count as nothing)."""
    infos = (f.lstat() for f in (path.rglob("*") if _is_folder(path) else [path]))
    return sum(i.st_size for i in infos if stat.S_ISREG(i.st_mode))


def _discard(path: Path) -> None:
    """Remove a file, folder or link, if there is one."""
    if _is_folder(path):
        shutil.rmtree(path)
    elif os.path.lexists(path):
        path.unlink()


def _copy(src: Path, dst: Path, done: int, total: int) -> Generator[tuple[int, int], None, int]:
    """Copy a file, folder or link to the new path dst; returns the new bytes done.

    Contents and modification times only: a read-only copy could not be removed again.
    """
    info = src.lstat()
    mode = info.st_mode
    if stat.S_ISLNK(mode):
        os.symlink(os.readlink(src), dst, target_is_directory=src.is_dir())
        return done
    if stat.S_ISDIR(mode):
        dst.mkdir()
        # iterdir raises on an unreadable folder. rglob would skip it, and deleting the
        # source afterwards would lose it.
        for child in sorted(src.iterdir()):
            done = yield from _copy(child, dst / child.name, done, total)
    elif stat.S_ISREG(mode):
        with open(src, "rb") as reader, open(dst, "xb") as writer:
            while chunk := reader.read(CHUNK):
                writer.write(chunk)
                done += len(chunk)
                yield done, total
    else:  # opening a pipe would block forever
        raise OSError(f"Not a file or folder: {plain_path(src)}")
    # after the contents, which change a folder's mtime
    os.utime(dst, ns=(info.st_atime_ns, info.st_mtime_ns))
    return done


def _move(
    src: Path, dst: Path, done: int, total: int, rename: Callable[[Path, Path], bool]
) -> Generator[tuple[int, int], None, int]:
    """Move src to dst, which must not exist; returns the new bytes done.

    dst only ever appears complete, and src is deleted only after that. Cancelling or
    failing before then leaves src as it was.
    """
    size = _size(src)
    if not rename(src, dst):
        part = dst.with_name(dst.name + PART_SUFFIX)
        try:
            _discard(part)  # left by a hard kill
            yield from _copy(src, part, done, total)
            if os.path.lexists(dst):  # appeared while copying; POSIX rename would overwrite it
                raise FileExistsError(f"{plain_path(dst)} already exists")
            os.rename(part, dst)  # not replace: on Windows this refuses an existing file
        finally:
            try:
                _discard(part)  # already gone if it was renamed
            except OSError:  # keep the original error; the next attempt removes it
                logger.warning("Could not remove %s", plain_path(part), exc_info=True)
        # No yield between publishing and deleting, so a cancel cannot split the two.
        _discard(src)
    done += size
    yield done, total
    return done


@runner.task(pool=pools.background)
def publish_item(
    item: Path,
    completed_dir: str,
    downloaded: set[str],
    rename: Callable[[Path, Path], bool] = _rename,
) -> Generator[tuple[int, int], None, PublicationResult]:
    """Move ``item`` (file or folder in A) into ``completed_dir``.

    ``downloaded``: paths of the downloaded files relative to A, '/'-separated
    (e.g. ``"Rel/rel.rar"``); used to tell extracted files from downloaded ones.
    ``rename``: returns False when it cannot rename because of another drive.

    Yields (bytes_done, bytes_total).
    """
    from app.processing.extraction import detect_archives, in_staging

    src, dest_root = long_path(item), long_path(completed_dir)
    target = dest_root / src.name
    result = PublicationResult(success=True, published_path=plain_path(target))

    try:
        if src.is_dir() and detect_archives(src):
            extracted = [
                f
                for f in sorted(src.rglob("*"))
                if f.is_file()
                and not in_staging(f.relative_to(src))
                and f.relative_to(src.parent).as_posix() not in downloaded
            ]
            if not extracted:
                if target.exists():  # already moved by an earlier attempt
                    return result
                return PublicationResult(False, error=f"No extracted files in {plain_path(src)}")
            done, total = 0, sum(_size(f) for f in extracted)
            for f in extracted:
                rel = f.relative_to(src)
                dest = target / rel
                if dest.exists():
                    return PublicationResult(False, error=f"{plain_path(dest)} already exists")
                dest.parent.mkdir(parents=True, exist_ok=True)
                done = yield from _move(f, dest, done, total, rename)
                result.published_files.append(rel.as_posix())
        elif src.exists():
            if target.exists():
                return PublicationResult(False, error=f"{plain_path(target)} already exists")
            dest_root.mkdir(parents=True, exist_ok=True)
            yield from _move(src, target, 0, _size(src), rename)
            result.published_files.append(src.name)
        elif not target.exists():
            return PublicationResult(False, error=f"Not found: {plain_path(src)}")
        # else: src gone, target present -> moved by an earlier attempt
    except OSError as e:
        return PublicationResult(False, error=str(e))

    logger.info("Published %s", result.published_path)
    return result


@runner.task(pool=pools.background)
def unpublish_item(
    published: Path, item: Path, rename: Callable[[Path, Path], bool] = _rename
) -> Generator[tuple[int, int]]:
    """Move a published item back to the in-progress folder. Files still there are kept."""
    if not published.exists() or (item.exists() and published.samefile(item)):
        return
    files = sorted(published.rglob("*")) if _is_folder(published) else [published]
    files = [f for f in files if not _is_folder(f)]
    done, total = 0, _size(published)
    for f in files:
        dest = item / f.relative_to(published)
        if not os.path.lexists(dest):
            dest.parent.mkdir(parents=True, exist_ok=True)
            done = yield from _move(f, dest, done, total, rename)
    _discard(published)
