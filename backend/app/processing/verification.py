"""SFV verification and file integrity checking.

SFV files contain CRC32 checksums for files. Parse them and verify
each referenced file. Also check expected sizes against the Source manifest.

SFV format: one file per line, filename followed by CRC32 in hex.
  filename.ext 1A2B3C4D
  another.ext  E5F6A7B8
Lines starting with ; are comments.
"""

from __future__ import annotations

import binascii
import logging
import re
from collections.abc import Generator
from dataclasses import dataclass, field
from pathlib import Path

from app.task_runner import pools, runner

logger = logging.getLogger(__name__)

# SFV line: filename (with optional spaces) + 8-char hex CRC32
_SVF_LINE_RE = re.compile(r"^(.+?)\s+([0-9A-Fa-f]{8})\s*$")


@dataclass
class SFVEntry:
    filename: str
    crc32: str  # 8-char hex


@dataclass
class VerificationResult:
    verified: list[str] = field(default_factory=list)  # Files that passed all checks
    failed: list[tuple[str, str]] = field(default_factory=list)  # (filename, reason)
    missing: list[str] = field(default_factory=list)
    size_only: list[str] = field(default_factory=list)
    verification_unavailable: list[str] = field(default_factory=list)
    checks_performed: list[str] = field(default_factory=list)


def parse_sfv(sfv_path: Path) -> list[SFVEntry]:
    """Parse an SFV file and return list of entries."""
    entries = []
    try:
        content = sfv_path.read_text(encoding="utf-8", errors="replace")
    except Exception as exc:
        logger.warning("Failed to read SFV %s: %s", sfv_path, exc)
        return entries

    for line in content.splitlines():
        line = line.strip()
        if not line or line.startswith(";"):
            continue
        match = _SVF_LINE_RE.match(line)
        if match:
            filename = match.group(1).strip()
            crc32 = match.group(2).upper()
            entries.append(SFVEntry(filename=filename, crc32=crc32))

    return entries


def compute_crc32(file_path: Path) -> Generator[None, None, str | None]:
    """Compute CRC32 of a file, return as 8-char hex string. Yields after each chunk."""
    try:
        crc = 0
        with open(file_path, "rb") as f:
            while chunk := f.read(8 << 20):  # 8 MiB chunks: release files can be tens of GB
                crc = binascii.crc32(chunk, crc)
                yield
        return f"{crc:08X}"
    except Exception as exc:
        logger.warning("CRC32 computation failed for %s: %s", file_path, exc)
        return None


@runner.task(pool=pools.background)
def verify_files(
    local_dir: Path,
    job_files: list[dict],
    sfv_entries: list[SFVEntry] | None = None,
) -> Generator[tuple[int, int] | None, None, VerificationResult]:
    """Verify files in local_dir.

    Args:
        local_dir: Directory containing transferred files
        job_files: List of dicts with remote_relpath, size_bytes, local_relpath
        sfv_entries: Parsed SFV entries (or None if no SFV file exists)

    Yields (files_done, files_total) after each file, None while reading one.
    Returns VerificationResult with per-file outcomes.
    """
    result = VerificationResult()

    # Build map of expected files
    expected_files = {f["remote_relpath"]: f for f in job_files}

    # Build map of SFV entries by filename
    sfv_map: dict[str, str] = {}
    if sfv_entries:
        for entry in sfv_entries:
            # Match by basename — SFV typically uses relative paths
            sfv_map[entry.filename] = entry.crc32
        result.checks_performed.append("sfv_crc32")

    result.checks_performed.append("size_check")

    for done, (relpath, file_info) in enumerate(expected_files.items(), 1):
        local_path = local_dir / (file_info.get("local_relpath") or relpath)
        expected_size = file_info.get("size_bytes", 0)

        if not local_path.exists():
            result.missing.append(relpath)
        elif (actual_size := local_path.stat().st_size) != expected_size:
            result.failed.append(
                (relpath, f"size mismatch: expected {expected_size}, got {actual_size}")
            )
        # SFV CRC32 check, matched by full relative path or basename
        elif crc_expected := sfv_map.get(relpath) or sfv_map.get(local_path.name):
            actual_crc = yield from compute_crc32(local_path)
            if actual_crc is None:
                result.failed.append((relpath, "CRC32 computation failed"))
            elif actual_crc != crc_expected:
                result.failed.append(
                    (relpath, f"CRC32 mismatch: expected {crc_expected}, got {actual_crc}")
                )
            else:
                result.verified.append(relpath)
        else:
            # No SFV file, or no entry for this file: size check only
            result.size_only.append(relpath)

        yield done, len(expected_files)

    # Check SFV entries that have no corresponding job file
    if sfv_map:
        for sfv_name in sfv_map:
            if sfv_name not in expected_files and Path(sfv_name).name not in [
                Path(f).name for f in expected_files
            ]:
                result.missing.append(sfv_name)

    return result


def find_sfv_files(local_dir: Path) -> list[Path]:
    """Find .sfv files in the given directory."""
    return list(local_dir.rglob("*.sfv"))


@runner.task(pool=pools.simple)
def load_sfv(item: Path) -> list[SFVEntry]:
    """Entries of every .sfv in the item; [] when the item is a single file."""
    if item.is_file():
        return []
    return [entry for sfv in find_sfv_files(item) for entry in parse_sfv(sfv)]
