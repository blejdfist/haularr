"""Helper functions the stages share."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from app.domain.models import MediaMatch, MediaType
from app.processing.cleanup import sanitize_dirname
from app.processing.publication import long_path


def item_title_from_job(job: Any) -> str:
    """Extract title from job's config snapshot or source item ID."""
    return job.config_snapshot_json.get("title", "") or job.source_item_id


def temporary_dir(job: Any) -> str:
    """The in-progress folder, where downloads land."""
    return job.config_snapshot_json.get("temporary_directory", "/tmp")


def completed_dir(job: Any) -> str:
    """The folder finished items are moved to."""
    return job.config_snapshot_json.get("completed_directory", "/tmp")


def downloaded_item_path(job: Any) -> Path:
    """The item as downloaded into the in-progress folder: one file or one folder.
    In a form long Windows paths work with."""
    return long_path(Path(temporary_dir(job)) / sanitize_dirname(item_title_from_job(job)))


def import_match(match_row: Any, job: Any, library: Any) -> Any:
    """What the import expects the files to be. With the library check skipped (a pack the
    library can't parse as one title) the library matches each file on its own instead."""
    if job.config_snapshot_json.get("skip_library"):
        return MediaMatch(
            media_type=MediaType.MOVIE if library.adapter_type == "radarr" else MediaType.SERIES
        )
    if match_row:
        return MediaMatch(
            media_type=MediaType(match_row.media_type),
            catalog_id=match_row.catalog_id,
            episode_ids=match_row.episode_ids_json,
        )
    return None


def library_path(path: str, mappings: list[dict] | None) -> str:
    """Translate a local path into the path the library sees, e.g. Sonarr in a container:
    D:\\Temp\\downloads\\tv\\X.mkv -> /downloads/tv/X.mkv for {local_prefix: D:\\Temp\\downloads,
    library_prefix: /downloads}. Unmapped paths pass through unchanged."""
    norm = path.replace("\\", "/")
    for m in mappings or []:
        local = (m.get("local_prefix") or "").replace("\\", "/").rstrip("/")
        lib = (m.get("library_prefix") or "").rstrip("/")
        if not local:
            continue
        head, rest = norm[: len(local)], norm[len(local) :]
        if head.lower() == local.lower() and (not rest or rest.startswith("/")):
            if "/" not in lib:  # Windows-style library prefix: keep backslashes
                return lib + rest.replace("/", "\\")
            return lib + rest
    return path
