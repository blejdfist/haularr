"""Explicit FTPS Transfer Adapter.

Uses ftplib (stdlib); each operation runs as a task in a pool (app.task_runner).
All connections use TLS for control and data channels (AUTH TLS explicit).
Never falls back to cleartext FTP.

Connection config:
    host: str
    port: int (default 21)
    username: str
    password: str
    tls_mode: "explicit" (only explicit supported in v1)
    passive: bool (default True)
    timeout: int (default 30)
    tls_verify: bool (default True) — verify cert chain
"""

from __future__ import annotations

import contextlib
import logging
import os
import queue
import ssl
from collections.abc import Generator
from datetime import UTC, datetime
from ftplib import FTP_TLS, error_perm

from app.adapters.transfers.paths import resolve_remote_path
from app.domain.models import (
    RemoteFileDTO,
    RemoteManifest,
    SourceItemDTO,
    TransferResult,
)
from app.task_runner import pools, runner

logger = logging.getLogger(__name__)


class FTPSAdapter:
    """Explicit FTPS transfer adapter using stdlib ftplib."""

    # A connection carries one file at a time, so files in parallel need a connection each.
    parallel_files = 4

    def __init__(
        self,
        transfer_id: str,
        host: str,
        port: int = 21,
        username: str = "",
        password: str = "",
        passive: bool = True,
        timeout: int = 30,
        tls_verify: bool = True,
    ) -> None:
        self.transfer_id = transfer_id
        self.host_fingerprint = ""  # FTPS verifies certificates instead
        self._host = host
        self._port = port
        self._username = username
        self._password = password
        self._passive = passive
        self._timeout = timeout
        self._tls_verify = tls_verify
        self._idle: queue.LifoQueue[FTP_TLS] = queue.LifoQueue()  # logged in, between files

    def _connect(self) -> FTP_TLS:
        """Create and authenticate an FTPS connection (blocking, call from a task)."""
        ctx = ssl.create_default_context()
        if not self._tls_verify:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE

        ftp = FTP_TLS(timeout=self._timeout, context=ctx)
        try:
            # FTP_TLS(host=...) ignores port
            ftp.connect(self._host, self._port, timeout=self._timeout)
            ftp.login(self._username, self._password)
            ftp.prot_p()  # Protect data channel (PBSZ 0, PROT P)
            ftp.set_pasv(self._passive)
            # binary; servers refuse SIZE in ASCII mode ("550 SIZE not allowed")
            ftp.voidcmd("TYPE I")
        except BaseException:
            ftp.close()
            raise
        return ftp

    @contextlib.contextmanager
    def _session(self) -> Generator[FTP_TLS]:
        """A connection that is closed again, however the block ends."""
        ftp = self._connect()
        try:
            yield ftp
        finally:
            with contextlib.suppress(Exception):
                ftp.quit()  # a server dropping on QUIT does not fail the operation
            ftp.close()  # quit() leaves the socket open when it raises

    @contextlib.contextmanager
    def _borrow(self) -> Generator[FTP_TLS]:
        """A logged-in connection, kept for the next file when the block ends well. Files
        in parallel take one each, so they are the connections in use."""
        ftp = self._idle_connection() or self._connect()
        try:
            yield ftp
        except BaseException:  # a failed or cancelled transfer leaves it mid-command
            self._drop(ftp)
            raise
        self._idle.put(ftp)

    def _idle_connection(self) -> FTP_TLS | None:
        while True:
            try:
                ftp = self._idle.get_nowait()
            except queue.Empty:
                return None
            try:
                ftp.voidcmd("NOOP")  # the server may have dropped it while idle
                return ftp
            except Exception:
                self._drop(ftp)

    @staticmethod
    def _drop(ftp: FTP_TLS) -> None:
        with contextlib.suppress(Exception):
            ftp.quit()
        ftp.close()

    def close(self) -> None:
        """Close the connections kept between files."""
        while True:
            try:
                self._drop(self._idle.get_nowait())
            except queue.Empty:
                return

    @runner.task(pool=pools.simple)
    def test_connection(self) -> dict:
        try:
            with self._session() as ftp:
                welcome = ftp.getwelcome()
            return {
                "ok": True,
                "adapter": "ftps",
                "host": self._host,
                "port": self._port,
                "welcome": welcome[:200],
                "tls": "explicit",
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc), "adapter": "ftps"}

    @runner.task(pool=pools.simple)
    def inspect(
        self,
        source_item: SourceItemDTO,
        file_manifest: list[RemoteFileDTO],
        path_mappings: list[dict[str, str]] | None = None,
    ) -> RemoteManifest:
        """Check which files are present on the remote endpoint and their sizes."""
        found = []
        with self._session() as ftp:
            for f in file_manifest:
                remote_path = resolve_remote_path(
                    source_item.remote_base_path, f.relative_path, path_mappings
                )
                try:
                    size = ftp.size(remote_path)
                    if size is not None and size == f.size_bytes:
                        found.append(f)
                    elif size is not None:
                        # Size mismatch — still include but flag
                        logger.warning(
                            "Size mismatch for %s: expected %d got %d",
                            remote_path,
                            f.size_bytes,
                            size,
                        )
                        found.append(f)
                except error_perm as exc:  # usually not found; log so other refusals show up
                    logger.info("inspect: %s: %s", remote_path, exc)
                except Exception as exc:
                    logger.debug("inspect: error checking %s: %s", remote_path, exc)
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
        """Transfer a single file via FTPS with resume support, yielding (received, total)."""
        remote_path = resolve_remote_path(
            remote_base_path, remote_file.relative_path, path_mappings
        )

        total_size = remote_file.size_bytes
        bytes_transferred = resume_offset

        try:
            with self._borrow() as ftp:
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

                with open(destination_part_path, mode) as f:
                    ftp.voidcmd("TYPE I")  # Binary mode
                    # rest (REST command) resumes; None fetches the whole file
                    with ftp.transfercmd(f"RETR {remote_path}", rest=resume_offset or None) as conn:
                        while data := conn.recv(65536):
                            f.write(data)
                            bytes_transferred += len(data)
                            yield bytes_transferred, total_size
                        if isinstance(conn, ssl.SSLSocket):
                            conn.unwrap()  # TLS shutdown, as ftplib.retrbinary does
                    ftp.voidresp()

                return TransferResult(
                    success=True,
                    bytes_transferred=bytes_transferred - resume_offset,
                    resumed_from=resume_offset,
                    endpoint_name=self._host,
                )
        except Exception as exc:
            logger.error("FTPS transfer failed for %s: %s", remote_path, exc)
            return TransferResult(
                success=False,
                bytes_transferred=bytes_transferred - resume_offset,
                resumed_from=resume_offset,
                error=str(exc),
                endpoint_name=self._host,
            )
