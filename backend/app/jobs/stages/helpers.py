"""Helper functions the stages share."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.libraries import create_library_adapter
from app.adapters.libraries.base import LibraryAdapter
from app.database.models import LibraryInstance, MediaMatch
from app.domain.models import MediaMatch as ExpectedMatch
from app.domain.models import MediaType
from app.processing.cleanup import sanitize_dirname
from app.processing.publication import long_path
from app.security import decrypt_secret, get_or_create_master_key
from app.settings import Settings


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


async def expected_match(
    session: AsyncSession, job: Any, library: LibraryInstance
) -> ExpectedMatch | None:
    """What the import expects the files to be. With the library check skipped (a pack the
    library can't parse as one title) the library matches each file on its own instead."""
    rows = await session.execute(
        select(MediaMatch).where(MediaMatch.source_item_id == job.source_item_id)
    )
    match_row = rows.scalar_one_or_none()
    if job.config_snapshot_json.get("skip_library"):
        return ExpectedMatch(
            media_type=MediaType.MOVIE if library.adapter_type == "radarr" else MediaType.SERIES
        )
    if match_row:
        return ExpectedMatch(
            media_type=MediaType(match_row.media_type),
            catalog_id=match_row.catalog_id,
            episode_ids=match_row.episode_ids_json,
        )
    return None


def library_adapter(settings: Settings, library: LibraryInstance) -> LibraryAdapter:
    api_key = library.api_key_secret_ref
    if api_key.startswith("enc:"):
        master_key = get_or_create_master_key(settings.config_dir)
        api_key = decrypt_secret(api_key[4:], master_key)
    return create_library_adapter(
        library.id,
        library.adapter_type,
        library.base_url,
        api_key,
        library.options_json,
    )


def library_ready_path(job: Any, library: LibraryInstance) -> str:
    """The published directory in Path B, as the library sees it."""
    sanitized_title = sanitize_dirname(item_title_from_job(job))
    return library_path(
        str(Path(completed_dir(job)) / sanitized_title),
        (library.options_json or {}).get("path_mappings"),
    )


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
