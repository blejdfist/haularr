"""Deluge Source Adapter.

Talks to the Deluge web UI's JSON-RPC API (`<url>/json`), so it needs only the web password.
Read-only, apart from connecting the web UI to its daemon when it isn't connected yet.
"""

from __future__ import annotations

import logging
import posixpath
from datetime import UTC, datetime
from typing import Any

import httpx

from app.domain.models import RemoteFileDTO, SourceItemDTO, SourceStatus

logger = logging.getLogger(__name__)

# One client, so one web session and connection pool, per Deluge across scans and jobs.
# ponytail: never closed; an edited source leaves its old client idle until restart.
_clients: dict[tuple[str, str, bool], httpx.AsyncClient] = {}
_FILE_KEYS = ["files", "file_progress", "file_priorities"]
_STATUS_KEYS = [
    *_FILE_KEYS,
    "name",
    "state",
    "is_finished",
    "label",  # from the Label plugin; left out when it is disabled
    "download_location",
    "total_wanted",
    "total_done",
    "download_payload_rate",
    "completed_time",
    "message",
]


class DelugeError(Exception):
    """An error returned by the Deluge web API."""


def deluge_status(state: str, finished: bool) -> SourceStatus:
    if state == "Error":
        return SourceStatus.ERROR
    if state == "Paused":
        return SourceStatus.STOPPED
    # Anything else a finished torrent does (Moving, Checking) means its files aren't ready
    if finished and state in ("Seeding", "Queued"):
        return SourceStatus.COMPLETED
    return SourceStatus.ACTIVE


def _root_folder(paths: list[str]) -> str:
    """The folder every file is in ("" when there is none). It can differ from the name."""
    firsts = {path.split("/", 1)[0] for path in paths}
    if len(firsts) == 1 and all("/" in path for path in paths):
        return firsts.pop()
    return ""


def _remote_files(data: dict) -> list[RemoteFileDTO]:
    root = _root_folder([f["path"] for f in data["files"]])
    files = []
    rows = zip(data["files"], data["file_progress"], data["file_priorities"], strict=True)
    for entry, progress, priority in rows:
        size = entry["size"]
        # Only a finished file counts as complete, however close the fraction gets
        done = size if progress >= 1 else min(int(size * progress), max(size - 1, 0))
        if priority == 0:  # skipped: libtorrent may report progress without writing the file
            done = 0
        path = entry["path"][len(root) + 1 :] if root else entry["path"]
        files.append(RemoteFileDTO(relative_path=path, size_bytes=size, done_bytes=done))
    return files


class DelugeAdapter:
    """Deluge source adapter using the web UI's JSON-RPC API."""

    def __init__(
        self,
        source_id: str,
        url: str,
        password: str = "",
        tls_verify: bool = True,
    ) -> None:
        self.source_id = source_id
        self._url = url
        self._password = password
        self._tls_verify = tls_verify

    @classmethod
    def from_config(cls, source_id: str, config: dict) -> DelugeAdapter:
        """Build from host + port + url_path, with use_tls and tls_verify (both default True)."""
        scheme = "https" if config.get("use_tls", True) else "http"
        base = f"{scheme}://{config.get('host', '')}:{config.get('port', 443)}"
        path = (config.get("url_path") or "").strip("/")
        return cls(
            source_id=source_id,
            url="/".join(part for part in (base, path, "json") if part),
            password=config.get("password") or "",
            tls_verify=config.get("tls_verify", True),
        )

    def _client(self) -> httpx.AsyncClient:
        key = (self._url, self._password, self._tls_verify)
        if key not in _clients:
            _clients[key] = httpx.AsyncClient(verify=self._tls_verify, timeout=httpx.Timeout(30.0))
        return _clients[key]

    async def _rpc(self, client: httpx.AsyncClient, method: str, *params: Any) -> Any:
        response = await client.post(
            self._url, json={"method": method, "params": list(params), "id": 1}
        )
        response.raise_for_status()
        try:
            body = response.json()
        except ValueError as exc:
            raise DelugeError(f"No Deluge web API at {self._url}") from exc
        if error := body.get("error"):
            raise DelugeError(f"Deluge {method}: {error.get('message')}")
        return body.get("result")

    async def _login(self, client: httpx.AsyncClient) -> None:
        if not await self._rpc(client, "auth.login", self._password):
            raise DelugeError("Deluge rejected the password")
        if not await self._rpc(client, "web.connected"):
            hosts = await self._rpc(client, "web.get_hosts")
            if len(hosts or []) != 1:
                raise DelugeError(
                    "Deluge web UI is not connected to a daemon. Connect it in Deluge."
                )
            await self._rpc(client, "web.connect", hosts[0][0])

    async def _call(self, method: str, *params: Any) -> Any:
        client = self._client()
        try:
            return await self._rpc(client, method, *params)
        except DelugeError:
            # No session yet, an expired one, or the web UI lost its daemon
            await self._login(client)
            return await self._rpc(client, method, *params)

    async def test_connection(self) -> dict:
        try:
            await self._login(self._client())  # a live session would hide a wrong password
            version = await self._call("daemon.get_version")
            return {"ok": True, "version": version, "adapter": "deluge"}
        except Exception as exc:
            return {"ok": False, "error": str(exc), "adapter": "deluge"}

    async def list_items(self, ids: list[str] | None = None) -> list[SourceItemDTO]:
        """List all torrents, or only ``ids``. Errors propagate so the scan records them."""
        # ponytail: file lists on every scan; fetch them lazily if large libraries make it slow
        wanted = {} if ids is None else {"id": ids}
        torrents = await self._call("core.get_torrents_status", wanted, _STATUS_KEYS)
        return [self._to_dto(torrent_id, data) for torrent_id, data in torrents.items()]

    def _to_dto(self, torrent_id: str, data: dict) -> SourceItemDTO:
        root = _root_folder([f["path"] for f in data.get("files") or []])
        location = data.get("download_location") or ""
        completed = data.get("completed_time") or 0
        label = data.get("label")
        message = data.get("message") or ""
        finished = bool(data.get("is_finished"))
        try:
            files = _remote_files(data)
        except (KeyError, TypeError, ValueError):  # one odd torrent must not fail the listing
            files = None
        return SourceItemDTO(
            remote_id=torrent_id.lower(),
            name=data["name"],
            labels=[label] if label else [],
            status=deluge_status(data.get("state", ""), finished),
            completed_at=datetime.fromtimestamp(completed, UTC) if completed > 0 else None,
            total_bytes=data.get("total_wanted") or 0,
            remote_base_path=posixpath.normpath(posixpath.join(location, root)),
            infohash=torrent_id.lower(),
            metadata={
                "complete": finished,
                # The status can't tell: a recheck is active too
                "downloading": data.get("state") == "Downloading",
                "completed_bytes": data.get("total_done") or 0,
                "down_rate": data.get("download_payload_rate") or 0,
                "message": "" if message == "OK" else message,
            },
            files=files,
        )

    async def get_item(self, item_key: str) -> SourceItemDTO:
        data = await self._call("core.get_torrent_status", item_key, _STATUS_KEYS)
        if not data:
            raise KeyError(f"Torrent not found: {item_key}")
        return self._to_dto(item_key, data)

    async def get_files(self, item_key: str) -> list[RemoteFileDTO]:
        """Every file in the torrent with how much of it is downloaded. Errors propagate."""
        data = await self._call("core.get_torrent_status", item_key, _FILE_KEYS)
        if not data:
            raise KeyError(f"Torrent not found: {item_key}")
        return _remote_files(data)

    async def get_manifest(self, item_key: str) -> list[RemoteFileDTO]:
        """Fully downloaded files only; empty files are left out."""
        try:
            files = await self.get_files(item_key)
        except Exception as exc:
            logger.warning("get_manifest failed for %s: %s", item_key, exc)
            return []
        return [
            RemoteFileDTO(relative_path=f.relative_path, size_bytes=f.size_bytes)
            for f in files
            if f.size_bytes and f.done_bytes == f.size_bytes
        ]
