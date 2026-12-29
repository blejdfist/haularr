"""Sources (torrent clients) and their tag rules."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, model_validator
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.transfers import create_transfer_adapter
from app.database.models import EligibilityCheck, Job, SourceItem, TransferInstance
from app.database.repositories import JobRepository, LabelRuleRepository, SourceRepository
from app.database.session import SessionDep
from app.domain.models import FINISHED_STATUSES, JobStatus
from app.services.source_fetch import (
    effective_fingerprint,
    fetch_to_dict,
    resolve_secrets,
    saved_fetch,
    upsert_source_fetch,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["sources"])

# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class PathMapping(BaseModel):
    source_prefix: str
    remote_prefix: str


class FetchConfig(BaseModel):
    type: Literal["ftps", "sftp"] = "ftps"
    host: str
    port: int = 0  # 0 => the default: 21 for ftps, 22 for sftp
    auth: Literal["password", "key"] = "password"  # key: sftp only
    username: str
    # Empty secrets keep the saved ones (required if none saved for this type and auth)
    password: str = ""
    private_key: str = ""
    passphrase: str = ""
    host_fingerprint: str | None = None  # sftp; None keeps the saved one, "" forgets it
    tls_verify: bool = True  # ftps
    path_mappings: list[PathMapping] = []

    @model_validator(mode="after")
    def check_type(self):
        if self.auth == "key" and self.type != "sftp":
            raise ValueError("Private key login needs SFTP")
        if not self.port:
            self.port = 22 if self.type == "sftp" else 21
        return self


class FetchTest(FetchConfig):
    source_id: str | None = None  # blank password => use this source's saved one


class SourceCreate(BaseModel):
    name: str
    adapter_type: str  # "rtorrent" or "deluge"

    # Non-secret: host/url, port, username, TLS settings
    connection_config: dict[str, Any] = {}

    # Secret: plaintext password/token — will be encrypted before storage
    credential: str = ""

    default_transfer_id: str | None = None
    poll_interval: int = 30
    enabled: bool = True
    fetch: FetchConfig | None = None


class SourceUpdate(BaseModel):
    name: str | None = None
    enabled: bool | None = None
    default_transfer_id: str | None = None
    poll_interval: int | None = None
    connection_config: dict[str, Any] | None = None
    credential: str | None = None  # plaintext; encrypted on save
    fetch: FetchConfig | None = None  # absent => transfer untouched


class SourceTestRequest(BaseModel):
    """Test connection config before saving (no DB record required)."""

    adapter_type: str
    connection_config: dict[str, Any] = {}
    credential: str = ""


class LabelRuleCreate(BaseModel):
    label: str
    priority: int = 0
    enabled: bool = True
    automatic_processing: bool = False
    temporary_directory: str
    completed_directory: str
    library_instance_id: str | None = None
    transfer_override_id: str | None = None
    retention_days: int | None = None
    pipeline_options: dict[str, Any] | None = None


class LabelRuleUpdate(BaseModel):
    label: str | None = None
    priority: int | None = None
    enabled: bool | None = None
    automatic_processing: bool | None = None
    temporary_directory: str | None = None
    completed_directory: str | None = None
    library_instance_id: str | None = None
    transfer_override_id: str | None = None
    retention_days: int | None = None


class FetchResponse(BaseModel):
    """Fetch config as stored; the secrets are never returned."""

    type: Literal["ftps", "sftp"]
    auth: Literal["password", "key"]
    host: str
    port: int
    username: str
    tls_verify: bool
    path_mappings: list[PathMapping]
    has_password: bool
    has_key: bool
    host_fingerprint: str


class LabelRuleResponse(BaseModel):
    id: str
    source_id: str
    label: str
    priority: int
    enabled: bool
    automatic_processing: bool
    temporary_directory: str
    completed_directory: str
    library_instance_id: str | None
    transfer_override_id: str | None
    retention_days: int | None


class SourceResponse(BaseModel):
    id: str
    name: str
    adapter_type: Literal["rtorrent", "deluge"]
    enabled: bool
    connection_config: dict[str, Any]
    has_credential: bool
    default_transfer_id: str | None
    poll_interval: int
    onboarding_state: str
    initial_scan_at: str | None
    last_scan_at: str | None
    last_scan_error: str | None
    created_at: str | None
    fetch: FetchResponse | None
    label_rules: list[LabelRuleResponse]


class ConnectionTestResponse(BaseModel):
    """Outcome of a connection test; only the fields the adapter reports are sent."""

    ok: bool
    adapter: str
    error: str | None = None
    version: str | None = None
    host: str | None = None
    port: int | None = None
    welcome: str | None = None
    tls: str | None = None
    host_fingerprint: str | None = None


class ScanResponse(BaseModel):
    status: str
    source_id: str


# ---------------------------------------------------------------------------
# Source instances
# ---------------------------------------------------------------------------


@router.get("/sources", operation_id="sources.list", response_model=list[SourceResponse])
async def list_sources(request: Request, session: SessionDep):
    """List all sources, each with its fetch config and tag rules."""
    repo = SourceRepository(session)
    sources = await repo.list_all()
    mk = request.app.state.master_key
    return [await _source_full(session, s, mk) for s in sources]


@router.post(
    "/sources", status_code=201, operation_id="sources.create", response_model=SourceResponse
)
async def create_source(
    body: SourceCreate,
    request: Request,
    session: SessionDep,
):
    """Create a source. `credential` is encrypted at rest; `fetch` sets up its transfer."""
    master_key = request.app.state.master_key
    encrypted_cred = _encrypt_credential(body.credential, master_key) if body.credential else ""

    repo = SourceRepository(session)
    obj = await repo.create(
        name=body.name,
        adapter_type=body.adapter_type,
        connection_config_json=body.connection_config,
        credential_ref=encrypted_cred,
        default_transfer_id=body.default_transfer_id,
        poll_interval=body.poll_interval,
        enabled=body.enabled,
    )
    if body.fetch:
        await upsert_source_fetch(session, obj, body.fetch, master_key)
    await session.commit()
    return await _source_full(session, await repo.get(obj.id), master_key)


@router.get("/sources/{source_id}", operation_id="sources.get", response_model=SourceResponse)
async def get_source(
    source_id: str,
    request: Request,
    session: SessionDep,
):
    """Get one source with its fetch config and tag rules."""
    repo = SourceRepository(session)
    obj = await repo.get(source_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Source not found")
    return await _source_full(session, obj, request.app.state.master_key)


@router.patch("/sources/{source_id}", operation_id="sources.update", response_model=SourceResponse)
async def update_source(
    source_id: str,
    body: SourceUpdate,
    request: Request,
    session: SessionDep,
):
    """Update a source. Omitted fields are kept; omitting `fetch` leaves the transfer untouched."""
    repo = SourceRepository(session)
    updates: dict[str, Any] = {}

    if body.name is not None:
        updates["name"] = body.name
    if body.enabled is not None:
        updates["enabled"] = body.enabled
    if body.default_transfer_id is not None:
        updates["default_transfer_id"] = body.default_transfer_id
    if body.poll_interval is not None:
        updates["poll_interval"] = body.poll_interval
    if body.connection_config is not None:
        updates["connection_config_json"] = body.connection_config
    if body.credential is not None:
        master_key = request.app.state.master_key
        updates["credential_ref"] = _encrypt_credential(body.credential, master_key)

    obj = await repo.update(source_id, **updates)
    if not obj:
        raise HTTPException(status_code=404, detail="Source not found")
    if body.fetch:
        await upsert_source_fetch(session, obj, body.fetch, request.app.state.master_key)
    await session.commit()
    return await _source_full(session, obj, request.app.state.master_key)


@router.delete("/sources/{source_id}", status_code=204, operation_id="sources.delete")
async def delete_source(
    source_id: str,
    session: SessionDep,
):
    """Delete a source with its items, their jobs, tag rules and its own transfer.

    409 while any of its jobs is unfinished.
    """
    repo = SourceRepository(session)
    obj = await repo.get(source_id)
    transfer_id = obj.default_transfer_id if obj else None
    # Items (and their jobs) reference label rules, so they must go first
    from sqlalchemy import func

    unfinished = await session.scalar(
        select(func.count(Job.id))
        .join(SourceItem)
        .where(
            SourceItem.source_id == source_id,
            Job.status.not_in(FINISHED_STATUSES),
        )
    )
    if unfinished:
        raise HTTPException(
            status_code=409,
            detail=f"Source has {unfinished} unfinished job(s). Finish or cancel them first.",
        )
    for item in (
        await session.scalars(select(SourceItem).where(SourceItem.source_id == source_id))
    ).all():
        await session.delete(item)
    await session.flush()
    await repo.delete(source_id)
    await session.flush()
    if transfer_id:
        transfer = await session.get(TransferInstance, transfer_id)
        if transfer:
            await session.delete(transfer)  # endpoints cascade
    await session.commit()


@router.post(
    "/sources/test-config",
    operation_id="sources.testConfig",
    response_model=ConnectionTestResponse,
    response_model_exclude_unset=True,
)
async def test_source_config(
    body: SourceTestRequest,
    request: Request,
):
    """Test an unsaved source connection config (no source record needed)."""
    config = dict(body.connection_config)
    if body.credential:
        config["password"] = body.credential  # Pass plaintext directly for test

    from app.adapters.sources import create_source_adapter

    adapter = create_source_adapter("__test__", body.adapter_type, config)
    result = await adapter.test_connection()
    return result


@router.post(
    "/sources/fetch-test",
    operation_id="sources.fetchTest",
    response_model=ConnectionTestResponse,
    response_model_exclude_unset=True,
)
async def test_fetch_config(
    body: FetchTest,
    request: Request,
    session: SessionDep,
):
    """Test an unsaved fetch config. Blank secrets with `source_id` use that source's saved ones."""
    source = await SourceRepository(session).get(body.source_id) if body.source_id else None
    transfer_id = source.default_transfer_id if source else None
    secrets = await resolve_secrets(session, transfer_id, body, request.app.state.master_key)
    transfer, endpoint = await saved_fetch(session, transfer_id)

    adapter = create_transfer_adapter(
        transfer_id or "__test__",
        body.type,
        {
            **secrets,
            "host": body.host,
            "port": body.port,
            "tls_verify": body.tls_verify,
            "host_fingerprint": effective_fingerprint(transfer, endpoint, body),
        },
    )
    return await adapter.test_connection()


@router.post(
    "/sources/{source_id}/test",
    operation_id="sources.test",
    response_model=ConnectionTestResponse,
    response_model_exclude_unset=True,
)
async def test_source(
    source_id: str,
    request: Request,
    session: SessionDep,
):
    """Test the saved connection of a source."""
    repo = SourceRepository(session)
    obj = await repo.get(source_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Source not found")

    master_key = request.app.state.master_key
    config = _build_adapter_config(obj, master_key)

    from app.adapters.sources import create_source_adapter

    adapter = create_source_adapter(obj.id, obj.adapter_type, config)
    return await adapter.test_connection()


@router.post("/sources/{source_id}/scan", operation_id="sources.scan", response_model=ScanResponse)
async def scan_source(
    source_id: str,
    request: Request,
    session: SessionDep,
):
    """Start a discovery scan of a source in the background."""
    repo = SourceRepository(session)
    obj = await repo.get(source_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Source not found")

    if hasattr(request.app.state, "supervisor"):
        import asyncio

        asyncio.create_task(request.app.state.supervisor.trigger_scan(source_id))
    else:
        await repo.update(source_id, last_scan_at=datetime.now(UTC))
        await session.commit()

    return {"status": "scan_triggered", "source_id": source_id}


# ---------------------------------------------------------------------------
# Label rules
# ---------------------------------------------------------------------------


@router.post(
    "/sources/{source_id}/labels",
    status_code=201,
    operation_id="sources.labels.create",
    response_model=LabelRuleResponse,
)
async def create_label(
    source_id: str,
    body: LabelRuleCreate,
    session: SessionDep,
):
    """Add a tag rule: what to do with items carrying `label` on this source."""
    source_repo = SourceRepository(session)
    source = await source_repo.get(source_id)
    if not source:
        raise HTTPException(status_code=404, detail="Source not found")

    existing = await LabelRuleRepository(session).get_by_source_label(source_id, body.label)
    if existing:
        raise HTTPException(status_code=409, detail="Label rule already exists")

    repo = LabelRuleRepository(session)
    obj = await repo.create(
        source_id=source_id,
        label=body.label,
        priority=body.priority,
        enabled=body.enabled,
        automatic_processing=body.automatic_processing,
        temporary_directory=body.temporary_directory,
        completed_directory=body.completed_directory,
        library_instance_id=body.library_instance_id,
        transfer_override_id=body.transfer_override_id,
        retention_days=body.retention_days,
        pipeline_options_json=body.pipeline_options or {},
    )
    await session.commit()
    return _label_to_dict(obj)


@router.patch(
    "/sources/{source_id}/labels/{rule_id}",
    operation_id="sources.labels.update",
    response_model=LabelRuleResponse,
)
async def update_label(
    source_id: str,
    rule_id: str,
    body: LabelRuleUpdate,
    session: SessionDep,
):
    """Update a tag rule. Omitted fields are kept."""
    repo = LabelRuleRepository(session)
    updates = body.model_dump(exclude_none=True)
    if "label" in updates:
        other = await repo.get_by_source_label(source_id, updates["label"])
        if other and other.id != rule_id:
            raise HTTPException(status_code=409, detail="Label rule already exists")
    obj = await repo.update(rule_id, **updates)
    if not obj:
        raise HTTPException(status_code=404, detail="Label rule not found")
    await session.commit()
    return _label_to_dict(obj)


@router.delete(
    "/sources/{source_id}/labels/{rule_id}", status_code=204, operation_id="sources.labels.delete"
)
async def delete_label(
    source_id: str,
    rule_id: str,
    request: Request,
    session: SessionDep,
):
    """Delete a tag rule and cancel its unfinished jobs. All its jobs are kept as history."""
    job_repo = JobRepository(session)
    unfinished = (
        await session.scalars(
            select(Job).where(Job.rule_id == rule_id, Job.status.not_in(FINISHED_STATUSES))
        )
    ).all()
    for job in unfinished:
        job.set_status(JobStatus.CANCELLED)
        job.ended_at = datetime.now(UTC)
        await job_repo.add_event(
            job_id=job.id,
            severity="info",
            kind="job.cancelled",
            message="Job cancelled: its tag was removed",
        )
    # Keep the rows, drop the link; updated_at would change by itself otherwise
    await session.execute(
        update(Job).where(Job.rule_id == rule_id).values(rule_id=None, updated_at=Job.updated_at)
    )
    await session.execute(
        update(SourceItem)
        .where(SourceItem.eligible_rule_id == rule_id)
        .values(eligible_rule_id=None)
    )
    await session.execute(
        update(EligibilityCheck).where(EligibilityCheck.rule_id == rule_id).values(rule_id=None)
    )
    await LabelRuleRepository(session).delete(rule_id)
    await session.commit()
    if scheduler := getattr(request.app.state, "scheduler", None):
        for job in unfinished:
            scheduler.cancel_job(job.id)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _encrypt_credential(plaintext: str, master_key: bytes) -> str:
    """Encrypt a plaintext credential with the master key."""
    from app.security import encrypt_secret

    return "enc:" + encrypt_secret(plaintext, master_key)


def _build_adapter_config(obj: Any, master_key: bytes) -> dict[str, Any]:
    """Build the full adapter config dict by merging non-secret config + decrypted credential."""
    from app.security import decrypt_secret

    config = dict(obj.connection_config_json or {})

    cred_ref = obj.credential_ref or ""
    if cred_ref.startswith("enc:"):
        try:
            plaintext = decrypt_secret(cred_ref[4:], master_key)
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


async def _source_full(session: AsyncSession, obj: Any, master_key: bytes) -> dict:
    """Source as returned by the API: fields, fetch config and tag rules (``obj`` must have
    ``label_rules`` loaded, as ``SourceRepository.get``/``list_all`` do)."""
    result = _source_to_dict(obj)
    result["fetch"] = await fetch_to_dict(session, obj.default_transfer_id, master_key)
    rules = sorted(obj.label_rules, key=lambda r: (-r.priority, r.label))
    result["label_rules"] = [_label_to_dict(r) for r in rules]
    return result


def _source_to_dict(obj: Any) -> dict:
    """Serialize a SourceInstance — never expose credential_ref."""
    return {
        "id": obj.id,
        "name": obj.name,
        "adapter_type": obj.adapter_type,
        "enabled": obj.enabled,
        "connection_config": obj.connection_config_json,  # Non-secret only
        # credential_ref intentionally omitted — only indicate presence
        "has_credential": bool(obj.credential_ref),
        "default_transfer_id": obj.default_transfer_id,
        "poll_interval": obj.poll_interval,
        "onboarding_state": obj.onboarding_state,
        "initial_scan_at": obj.initial_scan_at.isoformat() if obj.initial_scan_at else None,
        "last_scan_at": obj.last_scan_at.isoformat() if obj.last_scan_at else None,
        "last_scan_error": obj.last_scan_error,
        "created_at": obj.created_at.isoformat() if obj.created_at else None,
    }


def _label_to_dict(obj: Any) -> dict:
    return {
        "id": obj.id,
        "source_id": obj.source_id,
        "label": obj.label,
        "priority": obj.priority,
        "enabled": obj.enabled,
        "automatic_processing": obj.automatic_processing,
        "temporary_directory": obj.temporary_directory,
        "completed_directory": obj.completed_directory,
        "library_instance_id": obj.library_instance_id,
        "transfer_override_id": obj.transfer_override_id,
        "retention_days": obj.retention_days,
    }
