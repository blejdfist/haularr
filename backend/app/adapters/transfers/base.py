"""Transfer Adapter protocol contract."""

from __future__ import annotations

from collections.abc import Awaitable
from typing import Protocol

from app.domain.models import RemoteFileDTO, RemoteManifest, SourceItemDTO
from app.tasks import TaskHandle


class TransferAdapter(Protocol):
    """Narrow interface that every Transfer Adapter must satisfy."""

    transfer_id: str
    host_fingerprint: str  # SSH server identity; empty for adapters without one
    parallel_files: int  # files of a job to transfer at once

    def test_connection(self) -> Awaitable[dict]:
        """Test connectivity; return {'ok': True, ...}."""
        ...

    def inspect(
        self,
        source_item: SourceItemDTO,
        file_manifest: list[RemoteFileDTO],
        path_mappings: list[dict[str, str]] | None = None,
    ) -> Awaitable[RemoteManifest]:
        """Confirm which files are available on the remote endpoint and their sizes."""
        ...

    def transfer_file(
        self,
        remote_file: RemoteFileDTO,
        remote_base_path: str,
        destination_part_path: str,
        resume_offset: int = 0,
        path_mappings: list[dict[str, str]] | None = None,
    ) -> TaskHandle:
        """Transfer a single file, supporting resume from offset.

        The handle's progress is (received, total); its result is a TransferResult.
        """
        ...

    def close(self) -> None:
        """Close the connections kept for the transfers."""
        ...
