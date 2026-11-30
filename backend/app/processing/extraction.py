"""Archive extraction for ZIP and RAR (including multipart).

Security:
- Reject zip-slip (../ paths), absolute paths, null bytes
- Reject symlinks/hardlinks that escape the extraction directory
- Enforce max expansion ratio, file count, filename length
- Run in isolated directory under Path A
"""

from __future__ import annotations

import logging
import re
import secrets
import shutil
import subprocess
import tempfile
import zipfile
from collections.abc import Callable, Generator
from dataclasses import dataclass, field
from pathlib import Path

from app.task_runner import pools, runner
from app.tasks import CommandResult, run_command

logger = logging.getLogger(__name__)

# Limits
MAX_EXPANSION_RATIO = 100  # Max output / input size ratio
MAX_FILE_COUNT = 10000
MAX_FILENAME_LENGTH = 255
MAX_TOTAL_EXPANDED_BYTES = 500 * 1024 * 1024 * 1024  # 500 GB


@dataclass
class ExtractionResult:
    success: bool
    extracted_files: list[str] = field(default_factory=list)
    error: str = ""
    skipped: bool = False  # No archives found
    warnings: list[str] = field(default_factory=list)


STAGING_PREFIX = ".haularr-extract-"


def in_staging(path: Path) -> bool:
    """True if any part of ``path`` is an extraction staging folder."""
    return any(part.startswith(STAGING_PREFIX) for part in path.parts)


@runner.task(pool=pools.background)
def remove_stale_staging(local_dir: Path) -> None:
    """Delete staging folders a crashed extraction left behind (partial, unvalidated data)."""
    for d in sorted(local_dir.rglob(STAGING_PREFIX + "*")):
        if d.is_dir() and not d.is_symlink():
            shutil.rmtree(d, ignore_errors=True)


def detect_archives(local_dir: Path) -> list[Path]:
    """Find archive files that should be extracted."""
    archives = []

    for f in sorted(local_dir.rglob("*")):
        if not f.is_file() or in_staging(f.relative_to(local_dir)):
            continue
        ext = f.suffix.lower()

        if ext == ".zip":
            archives.append(f)
        elif ext == ".r00":
            # Old-style multipart whose first volume is missing its .rar: start from .r00
            if not f.with_suffix(".rar").exists():
                archives.append(f)
        elif ext == ".rar":
            # Only the first volume of a multipart RAR: file.part01.rar, or file.rar
            name_base = f.stem
            if ".part" not in name_base or name_base.endswith((".part01", ".part1")):
                archives.append(f)
    return archives


@runner.task(pool=pools.simple)
def find_archives(local_dir: Path) -> list[Path]:
    return detect_archives(local_dir)


@runner.task(pool=pools.simple)
def snapshot_files(local_dir: Path) -> dict[Path, int]:
    """Every file under ``local_dir`` with its size."""
    return {f: f.stat().st_size for f in local_dir.rglob("*") if f.is_file()}


def archive_set_size(archive: Path, sizes: dict[Path, int]) -> int:
    """Bytes of all volumes of ``archive`` found in ``sizes``."""
    if part := re.fullmatch(r"(.*)\.part\d+\.rar", archive.name, re.IGNORECASE):
        volumes = re.escape(part[1]) + r"\.part\d+\.rar"
    elif archive.suffix.lower() in (".rar", ".r00"):
        volumes = re.escape(archive.stem) + r"\.(rar|r\d\d)"
    else:
        return sizes.get(archive, 0)
    return sum(
        size
        for f, size in sizes.items()
        if f.parent == archive.parent and re.fullmatch(volumes, f.name, re.IGNORECASE)
    )


def parse_percent(piece: str) -> int | None:
    """unrar's progress. Only a piece that is nothing else: the archive path may hold a "%"."""
    found = re.fullmatch(r"\s*(\d{1,3})%\s*", piece)
    return min(int(found[1]), 100) if found else None


def _validate_archive_path(path: str, base_dir: Path) -> Path:
    """Validate an extraction path is safe (no traversal, no absolute, no symlinks).

    Raises ValueError if the path is unsafe.
    """
    if not path:
        raise ValueError("Empty path in archive")

    if "\x00" in path:
        raise ValueError("Null byte in archive path")

    # Normalize and resolve
    target = base_dir / path

    # Check for absolute paths
    if Path(path).is_absolute():
        raise ValueError(f"Absolute path in archive: {path}")

    # Check for path traversal
    try:
        target_resolved = target.resolve()
        base_resolved = base_dir.resolve()
        if not target_resolved.is_relative_to(base_resolved):
            raise ValueError(f"Path traversal detected: {path}")
    except Exception:
        raise ValueError(f"Unsafe path in archive: {path}")

    if len(path) > MAX_FILENAME_LENGTH:
        raise ValueError(f"Filename too long: {path}")

    return target


def extract_zip(archive_path: Path, dest_dir: Path) -> Generator[int, None, ExtractionResult]:
    """Extract a ZIP archive safely, yielding the percent of uncompressed bytes written."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    result = ExtractionResult(success=True)

    try:
        with zipfile.ZipFile(archive_path, "r") as zf:
            total_input_size = archive_path.stat().st_size
            total_output_size = 0
            file_count = 0
            expected = sum(i.file_size for i in zf.infolist() if not i.is_dir()) or 1
            written = 0

            for info in zf.infolist():
                # Skip directories
                if info.is_dir():
                    continue

                # Validate path
                try:
                    target = _validate_archive_path(info.filename, dest_dir)
                except ValueError as e:
                    result.success = False
                    result.error = str(e)
                    return result

                # Check for symlinks (zip external_attr can indicate symlinks)
                if info.external_attr >> 16 == 0xA1ED:
                    result.success = False
                    result.error = f"Symlink in archive: {info.filename}"
                    return result

                # Check limits
                file_count += 1
                if file_count > MAX_FILE_COUNT:
                    result.success = False
                    result.error = f"Too many files in archive (limit: {MAX_FILE_COUNT})"
                    return result

                total_output_size += info.file_size
                if (
                    total_input_size > 0
                    and total_output_size / total_input_size > MAX_EXPANSION_RATIO
                ):
                    result.success = False
                    result.error = f"Expansion ratio too high (limit: {MAX_EXPANSION_RATIO}x)"
                    return result

                if total_output_size > MAX_TOTAL_EXPANDED_BYTES:
                    result.success = False
                    result.error = "Total expanded size exceeds limit"
                    return result

                # Extract
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, open(target, "wb") as dst:
                    while True:
                        chunk = src.read(65536)
                        if not chunk:
                            break
                        dst.write(chunk)
                        written += len(chunk)
                        yield min(100, written * 100 // expected)

                result.extracted_files.append(str(target.relative_to(dest_dir)))

    except zipfile.BadZipFile as e:
        result.success = False
        result.error = f"Bad ZIP file: {e}"
    except Exception as e:
        result.success = False
        result.error = f"Extraction failed: {e}"

    return result


def _check_extracted_tree(staging: Path) -> str:
    """Return an error if an external extractor left links, escapes or too much in ``staging``."""
    base = staging.resolve()
    count = 0
    total = 0
    for f in staging.rglob("*"):
        if f.is_symlink() or not f.resolve().is_relative_to(base):
            return f"Link or path escape in extracted data: {f.name}"
        if f.is_file():
            count += 1
            total += f.stat().st_size
            if count > MAX_FILE_COUNT:
                return f"Too many files in archive (limit: {MAX_FILE_COUNT})"
            if total > MAX_TOTAL_EXPANDED_BYTES:
                return "Total expanded size exceeds limit"
    return ""


def _merge_staged(staging: Path, dest_dir: Path, result: ExtractionResult) -> None:
    """Move validated staged files into ``dest_dir`` and record them."""
    for f in sorted(staging.rglob("*")):
        if f.is_file():
            rel = f.relative_to(staging)
            (dest_dir / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(f), str(dest_dir / rel))
            result.extracted_files.append(str(rel))


def extract_rar(
    archive_path: Path,
    dest_dir: Path,
    run: Callable[..., Generator[int, None, CommandResult]] = run_command,
) -> Generator[int, None, ExtractionResult]:
    """Extract a RAR archive using the unrar command, started through `run`."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    result = ExtractionResult(success=True)

    # Extract into a fresh staging dir, validate it, then merge: a bad archive never
    # touches (or gets cleaned out of) the release folder itself.
    # Not mkdtemp: it makes an owner-only folder, and on Windows moved files keep that ACL.
    staging = dest_dir / f"{STAGING_PREFIX}{secrets.token_hex(8)}"
    staging.mkdir()
    # -idcdn leaves little but the percentages on stdout; errors go to stderr
    cmd = ["unrar", "x", "-y", "-o+", "-p-", "-idcdn", str(archive_path), str(staging) + "/"]
    try:
        with tempfile.TemporaryFile() as stderr:
            # a 80 GB remux to a slow disk takes well over 10 minutes
            proc = yield from run(cmd, parse_percent, timeout=4 * 3600, stderr=stderr)
            stderr.seek(0)
            errors = stderr.read().decode(errors="replace").strip()
        if proc.returncode == 0:
            if error := _check_extracted_tree(staging):
                result.success = False
                result.error = error
            else:
                _merge_staged(staging, dest_dir, result)
            return result
        result.success = False
        if proc.returncode == 11:
            result.error = "Archive is password-protected"
        else:
            result.error = f"unrar exited {proc.returncode}"
            if errors:  # the first one is the cause, later ones follow from it
                result.error += f": {errors.splitlines()[0].strip()}"
        return result
    except FileNotFoundError:
        result.success = False
        result.error = "unrar is not installed"
        return result
    except subprocess.TimeoutExpired:
        result.success = False
        result.error = "Extraction timed out"
        return result
    finally:
        shutil.rmtree(staging, ignore_errors=True)


@runner.task(pool=pools.background)
def extract_archive(archive_path: Path, dest_dir: Path) -> Generator[int, None, ExtractionResult]:
    """Extract any archive type based on extension, yielding its percent done."""
    ext = archive_path.suffix.lower()

    if ext == ".zip":
        return (yield from extract_zip(archive_path, dest_dir))
    elif ext in (".rar", ".r00"):
        return (yield from extract_rar(archive_path, dest_dir))
    else:
        return ExtractionResult(success=False, error=f"Unknown archive type: {ext}")
