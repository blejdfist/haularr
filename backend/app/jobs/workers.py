"""The class that runs each stage. The order is the job's own list, see domain/pipeline.py."""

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

# No worker for source_download: discovery moves the job on
WORKERS: dict[JobStage, type[Stage]] = {
    JobStage.CHECK_LIBRARY: CheckLibraryStage,
    JobStage.TRANSFER: TransferStage,
    JobStage.VERIFY: VerifyStage,
    JobStage.EXTRACT: ExtractStage,
    JobStage.MOVE: MoveStage,
    JobStage.INSPECT_IMPORT: InspectImportStage,
    JobStage.IMPORT: ImportStage,
    JobStage.CLEANUP: CleanupStage,
}
