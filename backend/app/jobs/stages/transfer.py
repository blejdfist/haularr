"""Transfer the item's files from the remote endpoint to the in-progress folder (Path A)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select, update

from app.adapters import sources, transfers
from app.adapters.transfers.sftp import HostKeyChanged
from app.database.models import (
    Job,
    JobFile,
    SourceInstance,
    SourceItem,
    SourceLabelRule,
    TransferInstance,
)
from app.database.repositories import (
    JobRepository,
    SourceItemRepository,
    SourceRepository,
    TransferRepository,
)
from app.database.session import get_session_factory
from app.domain.models import Reason, RemoteFileDTO, SourceItemDTO, SourceStatus, TransferStatus
from app.jobs.stages.base import Stage, StageResult
from app.jobs.stages.helpers import temporary_dir
from app.processing.cleanup import sanitize_dirname
from app.processing.publication import long_path
from app.security import decrypt_secret, get_or_create_master_key
from app.settings import Settings
from app.task_runner import pools

logger = logging.getLogger(__name__)


class TransferStage(Stage):
    pool = pools.download

    def __init__(self, *args: Any) -> None:
        super().__init__(*args)
        # Loaded by load_records
        self.item: SourceItem
        self.source: SourceInstance
        self.transfer: TransferInstance
        self.manifest: list[RemoteFileDTO] = []  # the files the source says the item has
        self.file_ids: dict[str, str] = {}  # remote path -> job_files row
        self.bytes_done = 0  # of the files finished so far
        self.adapter: Any  # the transfer adapter, while files download
        self.active: dict[str, int] = {}  # job_files row -> bytes of a file in transfer

    @property
    def total_bytes(self) -> int:
        return sum(f.size_bytes for f in self.manifest)

    async def run(self) -> StageResult:
        transfer_id = self.job.config_snapshot_json.get("transfer_id")
        if not transfer_id:
            # Snapshot may predate the fetch config; resolve it live like discovery does
            transfer_id = await self.live_transfer_id()
        if not transfer_id:
            # Saving the fetch config requeues the job.
            return StageResult(
                Stage.Status.BLOCKED, Reason.NOT_CONFIGURED, "Done on seedbox — no fetch configured"
            )
        if failure := await self.load_records(transfer_id):
            return failure
        if failure := await self.fetch_manifest():
            return failure
        # Seedbox done doesn't mean the files are reachable yet (e.g. a mover still
        # copying them); wait and retry rather than failing transfers one by one.
        if self.transfer.endpoints:
            try:
                waiting = await self.files_not_visible()
            except HostKeyChanged as exc:  # retrying won't help; saving the fetch requeues
                return StageResult(Stage.Status.BLOCKED, Reason.NOT_CONFIGURED, str(exc))
            if waiting:
                return StageResult(Stage.Status.FAILED, Reason.SOURCE_NOT_READY, waiting)
        await self.list_files()
        if failure := await self.download_all():
            return failure
        return StageResult(Stage.Status.SUCCEEDED)

    @classmethod
    async def precheck(cls, settings: Settings, job: Job) -> StageResult | None:
        """The tag doesn't download on its own and nobody has started this job yet."""
        if job.config_snapshot_json.get("approved") or not job.rule_id:
            return None
        async with get_session_factory(settings)() as session:
            rule = await session.get(SourceLabelRule, job.rule_id)
        if rule and not rule.automatic_processing:
            return StageResult(Stage.Status.BLOCKED, Reason.APPROVAL, "Waiting for you to start it")
        return None

    async def live_transfer_id(self) -> str | None:
        async with get_session_factory(self.settings)() as session:
            rule_id = self.job.rule_id
            rule = await session.get(SourceLabelRule, rule_id) if rule_id else None
            if rule and rule.transfer_override_id:
                return rule.transfer_override_id
            source_id = self.job.config_snapshot_json.get("source_id")
            source = await session.get(SourceInstance, source_id) if source_id else None
            return source.default_transfer_id if source else None

    async def load_records(self, transfer_id: str) -> StageResult | None:
        """The source item, its source and the transfer with its endpoints."""
        async with get_session_factory(self.settings)() as session:
            item = await SourceItemRepository(session).get(self.job.source_item_id)
            if not item:
                return StageResult(
                    Stage.Status.NEEDS_ATTENTION, Reason.MISSING, "Source item not found"
                )
            transfer = await TransferRepository(session).get(transfer_id)
            if not transfer:
                return StageResult(
                    Stage.Status.NEEDS_ATTENTION, Reason.MISSING, "Transfer not found"
                )
            source = await SourceRepository(session).get(item.source_id)
            if not source:
                return StageResult(Stage.Status.NEEDS_ATTENTION, Reason.MISSING, "Source not found")
        self.item, self.transfer, self.source = item, transfer, source
        return None

    async def fetch_manifest(self) -> StageResult | None:
        """Ask the source which files the item has."""
        adapter = sources.create_source_adapter(
            self.source.id, self.source.adapter_type, self.source_config()
        )
        try:
            self.manifest = await adapter.get_manifest(self.item.remote_id)
        except Exception as exc:
            logger.error("Failed to get file manifest: %s", exc)
            detail = f"Could not get the file list from the source: {exc}"
            return StageResult(Stage.Status.FAILED, Reason.UNREACHABLE, detail)
        if not self.manifest:
            detail = "No completed files found in source manifest"
            return StageResult(Stage.Status.NEEDS_ATTENTION, Reason.MISSING, detail)
        return None

    def source_config(self) -> dict[str, Any]:
        """Adapter config for the source: connection settings + decrypted credentials."""
        config = dict(self.source.connection_config_json or {})
        cred_ref = self.source.credential_ref or ""
        if cred_ref.startswith("enc:"):
            try:
                plaintext = decrypt_secret(cred_ref[4:], self.master_key())
                try:
                    creds = json.loads(plaintext)
                    if isinstance(creds, dict):
                        config.update(creds)
                    else:
                        config["password"] = plaintext
                except json.JSONDecodeError:
                    config["password"] = plaintext
            except Exception:
                logger.warning("Could not decrypt source credentials")
        elif cred_ref:
            try:
                creds = json.loads(cred_ref)
                if isinstance(creds, dict):
                    config.update(creds)
            except json.JSONDecodeError:
                config["password"] = cred_ref
        return config

    def transfer_config(self, transfer: Any, endpoint: Any) -> dict[str, Any]:
        """Adapter config for an endpoint: transfer settings + host/port + decrypted credentials."""
        config = {**transfer.config_json, "host": endpoint.host, "port": endpoint.port}
        cred_ref = endpoint.credential_ref
        if isinstance(cred_ref, str) and cred_ref.startswith("enc:"):
            try:
                config.update(json.loads(decrypt_secret(cred_ref[4:], self.master_key())))
            except Exception:
                logger.warning("Could not decrypt credentials for endpoint %s", endpoint.host)
        return config

    def master_key(self) -> bytes:
        return get_or_create_master_key(self.settings.config_dir)

    def transfer_adapter(self) -> Any:
        """Adapter for the first endpoint; for now the only one used."""
        return transfers.create_transfer_adapter(
            self.transfer.id,
            self.transfer.adapter_type,
            self.transfer_config(self.transfer, self.transfer.endpoints[0]),
        )

    async def save_fingerprint(self, adapter: Any) -> None:
        """Keep the server identity an SFTP transfer saw on its first connection."""
        seen = adapter.host_fingerprint
        if not seen:
            return
        async with get_session_factory(self.settings)() as session:
            transfer = await TransferRepository(session).get(self.transfer.id)
            # Not if the host or port changed under us: the fingerprint is the old one's
            used = self.transfer.endpoints[0]
            if (
                transfer
                and transfer.endpoints
                and (transfer.endpoints[0].host, transfer.endpoints[0].port)
                == (used.host, used.port)
                and not transfer.config_json.get("host_fingerprint")
            ):
                # JSON column: assign a new dict so the change is detected
                transfer.config_json = {**transfer.config_json, "host_fingerprint": seen}
                await session.commit()
        self.transfer.config_json = {**self.transfer.config_json, "host_fingerprint": seen}

    async def files_not_visible(self) -> str | None:
        """Why the manifest's files can't all be seen on the endpoint yet, or None when they can."""
        source_item = SourceItemDTO(
            remote_id=self.item.remote_id,
            name=self.item.title,
            labels=self.item.labels_json,
            status=SourceStatus.COMPLETED,
            remote_base_path=self.item.remote_path,
        )
        adapter = self.transfer_adapter()
        try:
            remote = await adapter.inspect(
                source_item,
                self.manifest,
                path_mappings=self.transfer.endpoints[0].path_mappings_json,
            )
        except HostKeyChanged:
            raise
        except Exception as exc:
            return f"Files not yet visible on transfer endpoint: {exc}"
        await self.save_fingerprint(adapter)
        missing = len(self.manifest) - len(remote.files)
        if missing > 0:
            return f"{missing} of {len(self.manifest)} files not yet visible on transfer endpoint"
        return None

    async def list_files(self) -> None:
        """One job_files row per manifest file up front, so every expected file shows
        (pending) before its transfer starts. Rows from earlier attempts are reused."""
        async with get_session_factory(self.settings)() as session:
            rows = {
                f.remote_relpath: f
                for f in (
                    await session.execute(select(JobFile).where(JobFile.job_id == self.job.id))
                ).scalars()
            }
            for file in self.manifest:
                row = rows.get(file.relative_path)
                if row is None:
                    row = JobFile(job_id=self.job.id, remote_relpath=file.relative_path)
                    session.add(row)
                    rows[file.relative_path] = row
                if row.transfer_status != TransferStatus.COMPLETED:
                    row.transfer_status = TransferStatus.PENDING
                    row.bytes_received = 0
                row.size_bytes = file.size_bytes
            await session.flush()
            self.file_ids = {rel: row.id for rel, row in rows.items()}
            await JobRepository(session).update(self.job.id, download_bytes_total=self.total_bytes)
            await session.commit()

    def local_path(self, file: RemoteFileDTO) -> Path:
        """Mirror the remote item: a single-file torrent is just that file in the
        in-progress folder, a multi-file one is its folder."""
        base = Path(temporary_dir(self.job)) / sanitize_dirname(self.item.title)
        single = len(self.manifest) == 1 and self.manifest[0].relative_path == self.item.title
        return base if single else base / file.relative_path

    async def download_all(self) -> StageResult | None:
        """Download every file, as many at once as the adapter allows; the first failure stops the rest."""
        self.adapter = self.transfer_adapter()  # its connections are reused file to file
        slots = asyncio.Semaphore(self.adapter.parallel_files)

        async def one(file: RemoteFileDTO) -> StageResult | None:
            async with slots:
                return await self.download(file)

        tasks = [asyncio.create_task(one(f)) for f in self.manifest]
        try:
            for finished in asyncio.as_completed(tasks):
                if failure := await finished:
                    return failure
            return None
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.to_thread(self.adapter.close)

    async def download(self, file: RemoteFileDTO) -> StageResult | None:
        """Get one file into the in-progress folder; None once it is there."""
        path = self.local_path(file)
        local_rel = path.relative_to(temporary_dir(self.job)).as_posix()
        path = long_path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Finished by an earlier attempt (e.g. one that crashed afterwards): don't fetch again.
        if path.exists() and path.stat().st_size == file.size_bytes:
            logger.info("Already downloaded: %s", file.relative_path)
        else:
            try:
                if failure := await self.fetch_file(file, path):
                    return failure
            finally:
                self.active.pop(self.file_ids[file.relative_path], None)
        await self.record_file(file, local_rel)
        return None

    async def fetch_file(self, file: RemoteFileDTO, path: Path) -> StageResult | None:
        """Fetch into a .part file, resuming an earlier one, then give it its final name."""
        part_path = str(path) + ".part"
        resume_offset = 0
        if os.path.exists(part_path):
            resume_offset = os.path.getsize(part_path)
            logger.info("Resuming %s from offset %d", file.relative_path, resume_offset)
        if not self.transfer.endpoints:
            return StageResult(
                Stage.Status.NEEDS_ATTENTION,
                Reason.NOT_CONFIGURED,
                "No transfer endpoints configured",
            )
        file_id = self.file_ids[file.relative_path]
        await self.set_file(
            file_id,
            transfer_status=TransferStatus.IN_PROGRESS,
            bytes_received=resume_offset,
        )

        async def on_progress(progress: tuple[int, int]) -> None:
            received = progress[0]
            self.active[file_id] = received
            total = self.bytes_done + sum(self.active.values())
            await self.set_download_bytes(total, file_id, received)

        try:
            result = await self.adapter.transfer_file(
                remote_file=file,
                remote_base_path=self.item.remote_path,
                destination_part_path=part_path,
                resume_offset=resume_offset,
                path_mappings=self.transfer.endpoints[0].path_mappings_json,
            ).watch(on_progress, every=2)
        except Exception:
            await self.set_file(file_id, transfer_status=TransferStatus.FAILED)
            raise

        if not result.success:
            await self.set_file(file_id, transfer_status=TransferStatus.FAILED)
            return StageResult(Stage.Status.FAILED, Reason.ERROR, result.error or "Transfer failed")
        return await self.finish_part(file, part_path, path)

    async def finish_part(
        self, file: RemoteFileDTO, part_path: str, path: Path
    ) -> StageResult | None:
        """Verify the size, then rename .part to the final name."""
        if not os.path.exists(part_path):
            return None
        actual_size = os.path.getsize(part_path)
        if actual_size != file.size_bytes:
            logger.warning(
                "Size mismatch for %s: expected %d got %d",
                file.relative_path,
                file.size_bytes,
                actual_size,
            )
            await self.set_file(
                self.file_ids[file.relative_path],
                transfer_status=TransferStatus.FAILED,
            )
            return StageResult(
                Stage.Status.FAILED, Reason.ERROR, f"File {file.relative_path} size mismatch"
            )
        # Atomic .part → final; replace (not rename) so a stale final file can't block it on Windows
        os.replace(part_path, str(path))
        return None

    async def record_file(self, file: RemoteFileDTO, local_rel: str) -> None:
        """Mark a file downloaded (one row per file across retries) and count its bytes."""
        self.bytes_done += file.size_bytes
        async with get_session_factory(self.settings)() as session:
            prev_id = self.file_ids.get(file.relative_path)
            job_file = await session.get(JobFile, prev_id) if prev_id else None
            if job_file is None:
                job_file = JobFile(job_id=self.job.id, remote_relpath=file.relative_path)
                session.add(job_file)
            job_file.size_bytes = file.size_bytes
            job_file.local_relpath = local_rel  # relative to the in-progress folder
            job_file.bytes_received = file.size_bytes
            job_file.transfer_status = TransferStatus.COMPLETED
            job_file.verified_at = datetime.now(UTC)
            await JobRepository(session).update(self.job.id, download_bytes_done=self.bytes_done)
            await session.commit()
        # Separate session after commit: a second writer inside the first one locks SQLite.
        await self.report(
            {
                "file": file.relative_path,
                "bytes_done": self.bytes_done,
                "bytes_total": self.total_bytes,
            }
        )

    async def set_download_bytes(self, n: int, file_id: str, file_bytes: int) -> None:
        """Progress of the job and of the file being transferred, in one write."""
        async with get_session_factory(self.settings)() as session:
            await JobRepository(session).update(self.job.id, download_bytes_done=n)
            await session.execute(
                update(JobFile).where(JobFile.id == file_id).values(bytes_received=file_bytes)
            )
            await session.commit()

    async def set_file(self, file_id: str, **values: Any) -> None:
        async with get_session_factory(self.settings)() as session:
            await session.execute(update(JobFile).where(JobFile.id == file_id).values(**values))
            await session.commit()
