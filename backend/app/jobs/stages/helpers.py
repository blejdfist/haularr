"""Helper functions the stages share."""

from __future__ import annotations

from pathlib import Path
from typing import Any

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
