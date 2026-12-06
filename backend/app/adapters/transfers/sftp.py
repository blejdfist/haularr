"""SFTP Transfer Adapter.

Uses asyncssh. Each operation runs as a task in a pool (app.task_runner) and drives its own
event loop in the task's thread, so encryption and file writes stay off the web server's loop.

Only the configured credentials are used (no agent, local keys or SSH config), and they are
sent only after the server's host key fingerprint is accepted: the saved one, or on first
connection whatever the server presents.

Connection config:
    host: str
    port: int (default 22)
    username: str
    password: str            # password login
    private_key: str         # key login (wins over password)
    passphrase: str          # for an encrypted private_key
    host_fingerprint: str    # "SHA256:..."; empty until the first connection
    timeout: int (default 30)
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections.abc import Callable, Generator
from datetime import UTC, datetime
from typing import Any

import asyncssh

from app.adapters.transfers.paths import resolve_remote_path
from app.domain.models import (
    RemoteFileDTO,
    RemoteManifest,
    SourceItemDTO,
    TransferResult,
)
from app.task_runner import pools, runner

logger = logging.getLogger(__name__)

# ponytail: fixed window of reads per round, progress and cancel checked between rounds; a
# sliding window would avoid the stall at each round's end.
READ_CHUNK = 2 * 1024 * 1024
PARALLEL_READS = 16
# The default 2 MB SSH window caps throughput; measured best at 16 MB against a seedbox.
SSH_WINDOW = 16 * 1024 * 1024
READ_TIMEOUT = 300  # seconds for one chunk; keepalives catch a dead connection sooner


async def gather(*reads: Any) -> list[bytes]:
    return await asyncio.gather(*reads)


def load_private_key(private_key: str, passphrase: str = "") -> asyncssh.SSHKey:
    """Parse a pasted private key; ValueError says why it can't be used."""
    try:
        return asyncssh.import_private_key(private_key.strip() + "\n", passphrase or None)
    except ValueError as exc:  # KeyImportError and KeyEncryptionError
        raise ValueError(f"Could not read the private key: {exc}") from exc


class HostKeyChanged(ConnectionError):
    """The server presented another key than the saved one; the user has to accept it."""


class SFTPAdapter:
    """SFTP transfer adapter using asyncssh."""

    parallel_files = 1  # the files share one connection, driven by one task thread at a time

    def __init__(
        self,
        transfer_id: str,
        host: str,
        port: int = 22,
        username: str = "",
        password: str = "",
        private_key: str = "",
        passphrase: str = "",
        host_fingerprint: str = "",
        timeout: int = 30,
    ) -> None:
        self.transfer_id = transfer_id
        self._host = host
        self._port = port
        self._username = username
        self._password = password
        self._private_key = private_key
        self._passphrase = passphrase
        self._timeout = timeout
        self._saved_fingerprint = host_fingerprint
        # The server's fingerprint; after a connect, what it actually presented
        self.host_fingerprint = host_fingerprint
        self._loop: asyncio.AbstractEventLoop | None = None  # of the shared connection
        self._conn: asyncssh.SSHClientConnection | None = None
        self._sftp: asyncssh.SFTPClient | None = None

    async def _connect(self) -> asyncssh.SSHClientConnection:
        adapter = self
        saved = self._saved_fingerprint

        class Client(asyncssh.SSHClient):
            def validate_host_public_key(self, host, addr, port, key) -> bool:
                adapter.host_fingerprint = key.get_fingerprint()
                return not saved or adapter.host_fingerprint == saved

        key = None
        if self._private_key:
            key = load_private_key(self._private_key, self._passphrase)
        try:
            return await asyncssh.connect(
                self._host,
                self._port,
                username=self._username,
                password=None if key else self._password,
                client_keys=[key] if key else None,
                client_factory=Client,
                # Empty, not None: None would skip host key validation altogether
                known_hosts=([], [], []),
                x509_trusted_certs=None,
                agent_path=None,
                config=None,
                gss_host=None,
                connect_timeout=self._timeout,
                login_timeout=self._timeout,
                keepalive_interval=15,
                window=SSH_WINDOW,
            )
        except asyncssh.HostKeyNotVerifiable as exc:
            if not saved or self.host_fingerprint == saved:
                raise
            raise HostKeyChanged(
                f"Server fingerprint changed to {self.host_fingerprint} (saved: {saved}). "
                "If this is expected, use Test connection in the source's Fetch tab, "
                "accept the new fingerprint and save."
            ) from exc

    @contextlib.contextmanager
    def _session(self) -> Generator[tuple[Callable[..., Any], asyncssh.SFTPClient]]:
        """A connection on a private event loop, as (run a coroutine, SFTP client)."""
        loop = asyncio.new_event_loop()
        run = loop.run_until_complete
        try:
            conn = run(self._connect())
            try:
                yield run, run(conn.start_sftp_client())
            finally:
                conn.close()
                with contextlib.suppress(Exception):
                    run(conn.wait_closed())
        finally:
            loop.close()

    def _shared(self) -> tuple[Callable[..., Any], asyncssh.SFTPClient]:
        """The connection the files of a job share, made on first use. Its loop is driven by
        whichever task thread transfers, one at a time (parallel_files = 1)."""
        if self._loop is None:
            self._loop = asyncio.new_event_loop()
        run = self._loop.run_until_complete
        if self._conn is None or self._sftp is None:
            self._conn = run(self._connect())
            self._sftp = run(self._conn.start_sftp_client())
        return run, self._sftp

    def close(self) -> None:
        """Close the shared connection; not from a thread whose loop is running."""
        if self._loop is None:
            return
        if self._conn:
            self._conn.close()
            with contextlib.suppress(Exception):
                self._loop.run_until_complete(self._conn.wait_closed())
        self._loop.close()
        self._loop = self._conn = self._sftp = None

    @runner.task(pool=pools.simple)
    def test_connection(self) -> dict:
        try:
            with self._session():
                pass
            return {
                "ok": True,
                "adapter": "sftp",
                "host": self._host,
                "port": self._port,
                "host_fingerprint": self.host_fingerprint,
            }
        except Exception as exc:
            result = {"ok": False, "adapter": "sftp", "error": str(exc)}
            if self.host_fingerprint != self._saved_fingerprint:
                result["host_fingerprint"] = self.host_fingerprint
            return result

    @runner.task(pool=pools.simple)
    def inspect(
        self,
        source_item: SourceItemDTO,
        file_manifest: list[RemoteFileDTO],
        path_mappings: list[dict[str, str]] | None = None,
    ) -> RemoteManifest:
        """Check which files are present on the remote endpoint and their sizes."""
        found = []
        with self._session() as (run, sftp):
            for f in file_manifest:
                remote_path = resolve_remote_path(
                    source_item.remote_base_path, f.relative_path, path_mappings
                )
                try:
                    size = run(sftp.stat(remote_path)).size
                except (asyncssh.SFTPConnectionLost, asyncssh.SFTPNoConnection):
                    raise
                except asyncssh.SFTPError as exc:  # usually not found
                    logger.info("inspect: %s: %s", remote_path, exc)
                    continue
                if size != f.size_bytes:
                    # Size mismatch — still include but flag
                    logger.warning(
                        "Size mismatch for %s: expected %d got %s",
                        remote_path,
                        f.size_bytes,
                        size,
                    )
                found.append(f)
        return RemoteManifest(
            endpoint_name=self._host,
            files=found,
            checked_at=datetime.now(UTC),
        )

    @runner.task(pool=pools.download)
    def transfer_file(
        self,
        remote_file: RemoteFileDTO,
        remote_base_path: str,
        destination_part_path: str,
        resume_offset: int = 0,
        path_mappings: list[dict[str, str]] | None = None,
    ) -> Generator[tuple[int, int], None, TransferResult]:
        """Transfer a single file via SFTP with resume support, yielding (received, total)."""
        remote_path = resolve_remote_path(
            remote_base_path, remote_file.relative_path, path_mappings
        )
        total_size = remote_file.size_bytes
        bytes_transferred = resume_offset

        try:
            run, sftp = self._shared()
            # Ensure parent dir exists locally
            os.makedirs(os.path.dirname(destination_part_path), exist_ok=True)

            # Check resume: validate local .part size
            if resume_offset > 0 and os.path.exists(destination_part_path):
                local_size = os.path.getsize(destination_part_path)
                if local_size != resume_offset:
                    logger.warning(
                        "Resume offset mismatch: expected %d, local %d — restarting",
                        resume_offset,
                        local_size,
                    )
                    resume_offset = 0
                    bytes_transferred = 0

            mode = "ab" if resume_offset > 0 else "wb"

            remote = run(sftp.open(remote_path, "rb"))
            try:
                with open(destination_part_path, mode) as f:
                    while bytes_transferred < total_size:
                        # One read waits a round trip per packet; several at once keep the
                        # link full.
                        reads = []
                        for i in range(PARALLEL_READS):
                            offset = bytes_transferred + i * READ_CHUNK
                            if offset >= total_size:
                                break
                            reads.append(remote.read(min(READ_CHUNK, total_size - offset), offset))
                        chunks = run(asyncio.wait_for(gather(*reads), READ_TIMEOUT))
                        for data in chunks:
                            f.write(data)
                            bytes_transferred += len(data)
                            if len(data) < READ_CHUNK and bytes_transferred < total_size:
                                raise OSError(
                                    f"Remote file ended at {bytes_transferred} of "
                                    f"{total_size} bytes"
                                )
                        yield bytes_transferred, total_size
            finally:
                # The connection outlives the file; a dead one fails here, and the error
                # that got us here is the one to report.
                with contextlib.suppress(Exception):
                    run(remote.close())

            return TransferResult(
                success=True,
                bytes_transferred=bytes_transferred - resume_offset,
                resumed_from=resume_offset,
                endpoint_name=self._host,
            )
        except Exception as exc:
            error = str(exc) or type(exc).__name__  # a TimeoutError has no message
            logger.error("SFTP transfer failed for %s: %s", remote_path, error)
            return TransferResult(
                success=False,
                bytes_transferred=bytes_transferred - resume_offset,
                resumed_from=resume_offset,
                error=error,
                endpoint_name=self._host,
            )
