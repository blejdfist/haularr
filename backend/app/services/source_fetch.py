"""Source-owned fetch config (FTPS or SFTP), stored as TransferInstance + TransferEndpoint."""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.transfers.sftp import load_private_key
from app.database.models import SourceInstance, TransferEndpoint, TransferInstance
from app.domain.models import JobStage, JobStatus, Reason
from app.security import decrypt_secret, encrypt_secret

log = logging.getLogger(__name__)

if TYPE_CHECKING:
    from app.api.routes_sources import FetchConfig


async def _endpoint(session: AsyncSession, transfer_id: str) -> TransferEndpoint | None:
    res = await session.execute(
        select(TransferEndpoint)
        .where(TransferEndpoint.transfer_id == transfer_id)
        .order_by(TransferEndpoint.priority)
        .limit(1)
    )
    return res.scalar_one_or_none()


async def saved_fetch(
    session: AsyncSession, transfer_id: str | None
) -> tuple[TransferInstance | None, TransferEndpoint | None]:
    """The saved transfer and its primary endpoint, where there are any."""
    transfer = await session.get(TransferInstance, transfer_id) if transfer_id else None
    if transfer is None:
        return None, None
    return transfer, await _endpoint(session, transfer.id)


def _credentials(endpoint: TransferEndpoint | None, master_key: bytes) -> dict[str, str]:
    if endpoint is None or not endpoint.credential_ref.startswith("enc:"):
        return {}
    try:
        return json.loads(decrypt_secret(endpoint.credential_ref[4:], master_key))
    except Exception:
        log.warning("Could not decrypt fetch credentials for transfer %s", endpoint.transfer_id)
        return {}


async def resolve_secrets(
    session: AsyncSession, transfer_id: str | None, fetch: FetchConfig, master_key: bytes
) -> dict[str, str]:
    """The credentials to use: the given ones, or the saved ones when blank (editing must not
    force re-entry). Saved ones only count for the same type and login."""
    transfer, endpoint = await saved_fetch(session, transfer_id)
    saved: dict[str, str] = {}
    if transfer and transfer.adapter_type == fetch.type:
        saved = _credentials(endpoint, master_key)

    if fetch.auth == "password":
        password = fetch.password or saved.get("password")
        if not password:
            raise HTTPException(status_code=422, detail="Password is required")
        return {"username": fetch.username, "password": password}

    key, passphrase = fetch.private_key, fetch.passphrase
    if not key:
        key, passphrase = saved.get("private_key", ""), saved.get("passphrase", "")
    if not key:
        raise HTTPException(status_code=422, detail="Private key is required")
    try:
        load_private_key(key, passphrase)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"username": fetch.username, "private_key": key, "passphrase": passphrase}


def effective_fingerprint(
    transfer: TransferInstance | None, endpoint: TransferEndpoint | None, fetch: FetchConfig
) -> str:
    """The SFTP server fingerprint to hold the connection to; empty trusts the first one seen.
    A saved one belongs to its host and port."""
    if fetch.type != "sftp":
        return ""
    saved, moved = "", False
    if transfer and transfer.adapter_type == "sftp":
        saved = transfer.config_json.get("host_fingerprint", "")
        moved = endpoint is not None and (endpoint.host, endpoint.port) != (fetch.host, fetch.port)
    if fetch.host_fingerprint is None:
        return "" if moved else saved
    if moved and fetch.host_fingerprint == saved:  # the editor still holds the old one
        return ""
    return fetch.host_fingerprint


async def upsert_source_fetch(
    session: AsyncSession, source: SourceInstance, fetch: FetchConfig, master_key: bytes
) -> None:
    """Create or update the source's transfer + primary endpoint. Does not commit."""
    transfer, endpoint = await saved_fetch(session, source.default_transfer_id)
    secrets = await resolve_secrets(session, source.default_transfer_id, fetch, master_key)
    if fetch.type == "sftp":
        config = {"host_fingerprint": effective_fingerprint(transfer, endpoint, fetch)}
    else:
        config = {"tls_mode": "explicit", "tls_verify": fetch.tls_verify}
    name = f"{source.name} {fetch.type.upper()}"

    if transfer is None:
        transfer = TransferInstance(name=name, adapter_type=fetch.type, config_json=config)
        session.add(transfer)
        await session.flush()
        source.default_transfer_id = transfer.id
    else:
        if transfer.adapter_type != fetch.type:
            transfer.name, transfer.adapter_type = name, fetch.type
        transfer.config_json = config

    if endpoint is None:
        endpoint = TransferEndpoint(transfer_id=transfer.id, name="primary", priority=0)
        session.add(endpoint)
    endpoint.host = fetch.host
    endpoint.port = fetch.port
    endpoint.tls_settings_json = {}
    endpoint.credential_ref = "enc:" + encrypt_secret(json.dumps(secrets), master_key)
    endpoint.path_mappings_json = [m.model_dump() for m in fetch.path_mappings]
    await resume_waiting_jobs(session, source.id, transfer.id)


async def resume_waiting_jobs(session: AsyncSession, source_id: str, transfer_id: str) -> int:
    """Requeue this source's jobs parked for lack of a fetch config. Does not commit."""
    from app.database.models import Job

    jobs = (
        (
            await session.execute(
                select(Job).where(
                    Job.status == JobStatus.BLOCKED,
                    Job.reason == Reason.NOT_CONFIGURED,
                    Job.stage == JobStage.TRANSFER,
                )
            )
        )
        .scalars()
        .all()
    )
    n = 0
    for job in jobs:
        if job.config_snapshot_json.get("source_id") != source_id:
            continue
        # JSON column: assign a new dict so the change is detected
        job.config_snapshot_json = {**job.config_snapshot_json, "transfer_id": transfer_id}
        job.set_status(JobStatus.QUEUED)
        n += 1
    return n


async def fetch_to_dict(
    session: AsyncSession, transfer_id: str | None, master_key: bytes
) -> dict | None:
    """Serialize fetch config; never includes the secrets."""
    transfer, ep = await saved_fetch(session, transfer_id)
    if transfer is None or ep is None:
        return None
    credentials = _credentials(ep, master_key)
    return {
        "type": transfer.adapter_type,
        "auth": "key" if "private_key" in credentials else "password",
        "host": ep.host,
        "port": ep.port,
        "username": credentials.get("username", ""),
        "tls_verify": transfer.config_json.get("tls_verify", True),
        "path_mappings": ep.path_mappings_json,
        "has_password": bool(credentials.get("password")),
        "has_key": bool(credentials.get("private_key")),
        "host_fingerprint": transfer.config_json.get("host_fingerprint", ""),
    }
