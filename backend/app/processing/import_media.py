"""Library import: inspect, submit, reconcile.

Uses the Library Adapter protocol:
1. inspect_import — GET ManualImport candidates from Arr
2. submit_import — POST ManualImport command to Arr
3. reconcile_import — check command status + library inventory

Never submit rejected candidates automatically.
Track per-file outcomes.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class ImportProcessResult:
    success: bool
    imported_paths: list[str] = field(default_factory=list)
    rejected_paths: list[str] = field(default_factory=list)
    skipped_paths: list[str] = field(default_factory=list)
    pending: bool = False  # Import still running
    partial: bool = False  # Some files imported, others rejected and left in place
    error: str = ""


async def run_import_stage(
    library_adapter: Any,
    ready_path: str,
    match: Any,
    timeout: float = 300,
    *,
    download_id: str | None = None,
) -> ImportProcessResult:
    """Inspect and submit import for accepted candidates.

    Args:
        library_adapter: LibraryAdapter instance
        ready_path: Path B directory with prepared files
        match: MediaMatch from classification
        timeout: Seconds to wait once the command has left the library's queue
        download_id: Source torrent infohash, when known

    Returns ImportProcessResult.
    """
    result = ImportProcessResult(success=False)

    # Step 1: Inspect candidates
    try:
        inspection = await library_adapter.inspect_import(ready_path, match)
    except Exception as e:
        result.error = f"Inspect failed: {str(e) or type(e).__name__}"
        return result

    # Separate accepted and rejected candidates
    accepted = []
    left_behind = []  # rejected files worth keeping: cleanup would delete them
    for candidate in inspection.candidates:
        if candidate.rejection_reasons:
            result.rejected_paths.append(candidate.relative_path)
            # Samples are meant to be thrown away; anything else is a file the user wants.
            if not all("sample" in r.lower() for r in candidate.rejection_reasons):
                left_behind.append(
                    f"{candidate.relative_path} ({'; '.join(candidate.rejection_reasons)})"
                )
        else:
            accepted.append(candidate)

    if not accepted:
        if result.rejected_paths:
            result.error = f"All {len(result.rejected_paths)} candidates rejected"
        else:
            result.error = "No import candidates found"
        return result

    # Step 2: Submit import for accepted candidates only
    try:
        operation = await library_adapter.submit_import(accepted, download_id=download_id)
    except Exception as e:
        result.error = f"Submit failed: {str(e) or type(e).__name__}"
        return result

    # Step 3: Reconcile. The Arr command is queued at first; wait for it here, since a
    # retry of this stage would re-inspect a folder the Arr has already moved files out of.
    # The Arr runs imports one at a time, so time spent queued doesn't count.
    deadline = None
    failures = 0  # status requests that failed in a row
    while True:
        try:
            outcome = await library_adapter.reconcile_import(operation, match)
            # The adapters report a failed status request as an error without a status.
            failed = "error" in outcome.details and "command_status" not in outcome.details
            error = outcome.details.get("error")
        except Exception as e:
            failed, error = True, e
        if failed:
            # One blip must not end a long wait: a retry would submit the import again.
            failures += 1
            if failures == 5:
                result.error = f"Reconcile failed: {error}"
                return result
        else:
            failures = 0
            if not outcome.details.get("pending"):
                break
            if outcome.details.get("command_status") != "queued":
                now = asyncio.get_running_loop().time()
                if deadline is None:
                    deadline = now + timeout
                if now >= deadline:
                    break
        await asyncio.sleep(2)

    if outcome.success:
        result.imported_paths = outcome.imported_paths
        result.skipped_paths = outcome.skipped_paths
        if left_behind:
            # Partial import: stop here so cleanup doesn't delete what the library refused.
            result.partial = True
            result.error = (
                f"Imported {len(accepted)}, library rejected {len(left_behind)}: "
                + ", ".join(left_behind[:5])
            )
        else:
            result.success = True
    else:
        # Check if still pending
        if outcome.details.get("pending"):
            result.pending = True
            result.error = "Import still in progress"
        else:
            result.error = f"Import failed: {outcome.details}"

    return result
