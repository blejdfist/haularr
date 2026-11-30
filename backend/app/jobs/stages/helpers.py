"""Helper functions the stages share."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from app.processing.cleanup import sanitize_dirname
from app.processing.publication import long_path


def item_title_from_job(job: Any) -> str:
    """Extract title from job's config snapshot or source item ID."""
    return job.config_snapshot_json.get("title", "") or job.source_item_id


def downloaded_item_path(job: Any) -> Path:
    """The item as downloaded into the in-progress folder: one file or one folder.
    In a form long Windows paths work with."""
    temp_dir = job.config_snapshot_json.get("temporary_directory", "/tmp")
    return long_path(Path(temp_dir) / sanitize_dirname(item_title_from_job(job)))
