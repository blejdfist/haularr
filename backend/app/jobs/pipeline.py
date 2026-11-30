"""Every stage, in the order a job goes through them, and the class that runs it."""

from __future__ import annotations

from app.domain.models import JobStage
from app.jobs.stages.base import Stage
from app.jobs.stages.check_library import CheckLibraryStage
from app.jobs.stages.cleanup import CleanupStage
from app.jobs.stages.extract import ExtractStage
from app.jobs.stages.import_library import ImportStage
from app.jobs.stages.inspect_import import InspectImportStage
from app.jobs.stages.move import MoveStage
from app.jobs.stages.transfer import TransferStage
from app.jobs.stages.verify import VerifyStage

PIPELINE: dict[JobStage, type[Stage] | None] = {
    JobStage.SOURCE_DOWNLOAD: None,  # no worker: discovery moves the job on
    JobStage.CHECK_LIBRARY: CheckLibraryStage,
    JobStage.TRANSFER: TransferStage,
    JobStage.VERIFY: VerifyStage,
    JobStage.EXTRACT: ExtractStage,
    JobStage.MOVE: MoveStage,
    JobStage.INSPECT_IMPORT: InspectImportStage,
    JobStage.IMPORT: ImportStage,
    JobStage.CLEANUP: CleanupStage,
}

# The stages the scheduler claims jobs for
WORKERS: dict[JobStage, type[Stage]] = {stage: cls for stage, cls in PIPELINE.items() if cls}


def next_stage(stage: JobStage) -> JobStage | None:
    """The stage after this one, or None if it is the last."""
    order = list(PIPELINE)
    following = order.index(stage) + 1
    return order[following] if following < len(order) else None
