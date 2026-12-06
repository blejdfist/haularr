"""The stages a job goes through, in order. A job gets its list when it is created."""

from __future__ import annotations

from app.domain.models import JobStage

WITH_LIBRARY = [
    JobStage.SOURCE_DOWNLOAD,
    JobStage.CHECK_LIBRARY,
    JobStage.TRANSFER,
    JobStage.VERIFY,
    JobStage.EXTRACT,
    JobStage.MOVE,
    JobStage.INSPECT_IMPORT,
    JobStage.IMPORT,
    JobStage.CLEANUP,
]

WITHOUT_LIBRARY = [
    JobStage.SOURCE_DOWNLOAD,
    JobStage.TRANSFER,
    JobStage.VERIFY,
    JobStage.EXTRACT,
    JobStage.MOVE,
    JobStage.CLEANUP,
]


def build_pipeline(library_instance_id: str | None) -> list[JobStage]:
    """Without a library there is nothing to ask or import: files just go to the tag's folder."""
    return list(WITH_LIBRARY if library_instance_id else WITHOUT_LIBRARY)
