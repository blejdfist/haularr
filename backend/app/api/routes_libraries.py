"""Libraries: Sonarr/Radarr instances that completed downloads are imported into."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import AfterValidator, BaseModel

from app.database.repositories import LibraryRepository
from app.database.session import SessionDep

router = APIRouter(tags=["libraries"])


def _validate_options(options: dict[str, Any]) -> dict[str, Any]:
    if options.get("import_mode", "Copy") not in ("Copy", "Move"):
        raise ValueError("import_mode must be Copy or Move")
    return options


LibraryOptions = Annotated[dict[str, Any], AfterValidator(_validate_options)]


class LibraryCreate(BaseModel):
    name: str
    adapter_type: str  # "sonarr" | "radarr"
    base_url: str
    api_key_secret_ref: str
    enabled: bool = True
    options: LibraryOptions = {}


class LibraryUpdate(BaseModel):
    name: str | None = None
    base_url: str | None = None
    api_key_secret_ref: str | None = None
    enabled: bool | None = None
    options: LibraryOptions | None = None


class LibraryTestConfig(BaseModel):
    """Test unsaved settings; empty api_key with library_id reuses the stored key."""

    adapter_type: Literal["sonarr", "radarr"]
    base_url: str
    api_key: str = ""
    library_id: str | None = None


class LibraryResponse(BaseModel):
    id: str
    name: str
    adapter_type: Literal["sonarr", "radarr"]
    base_url: str
    api_key_secret_ref: str | None
    enabled: bool
    options: dict[str, Any]


class LibraryTestResponse(BaseModel):
    """Outcome of a connection test; only the fields the adapter reports are sent."""

    ok: bool
    adapter: str | None = None
    error: str | None = None
    version: str | None = None
    app_name: str | None = None


def _api_key(obj: Any, master_key: bytes) -> str:
    from app.security import decrypt_secret

    key = obj.api_key_secret_ref
    return decrypt_secret(key[4:], master_key) if key.startswith("enc:") else key


@router.post(
    "/libraries/test-config",
    operation_id="libraries.testConfig",
    response_model=LibraryTestResponse,
    response_model_exclude_unset=True,
)
async def test_library_config(
    body: LibraryTestConfig,
    request: Request,
    session: SessionDep,
):
    """Test unsaved library settings. A blank `api_key` with `library_id` uses the saved key."""
    from app.adapters.libraries import create_library_adapter

    api_key = body.api_key
    if not api_key and body.library_id:
        obj = await LibraryRepository(session).get(body.library_id)
        if not obj:
            raise HTTPException(status_code=404, detail="Library not found")
        api_key = _api_key(obj, request.app.state.master_key)
    if not api_key:
        raise HTTPException(status_code=422, detail="API key required")
    adapter = create_library_adapter(
        body.library_id or "test", body.adapter_type, body.base_url, api_key, {}
    )
    return await adapter.test_connection()


@router.get("/libraries", operation_id="libraries.list", response_model=list[LibraryResponse])
async def list_libraries(session: SessionDep):
    """List libraries. API keys are never returned."""
    repo = LibraryRepository(session)
    items = await repo.list_all()
    return [_library_to_dict(l) for l in items]


@router.post(
    "/libraries", status_code=201, operation_id="libraries.create", response_model=LibraryResponse
)
async def create_library(body: LibraryCreate, session: SessionDep):
    """Create a library. `api_key_secret_ref` carries the API key."""
    repo = LibraryRepository(session)
    obj = await repo.create(
        name=body.name,
        adapter_type=body.adapter_type,
        base_url=body.base_url,
        api_key_secret_ref=body.api_key_secret_ref,
        enabled=body.enabled,
        options_json=body.options,
    )
    await session.commit()
    return _library_to_dict(obj)


@router.get("/libraries/{library_id}", operation_id="libraries.get", response_model=LibraryResponse)
async def get_library(library_id: str, session: SessionDep):
    """Get one library."""
    repo = LibraryRepository(session)
    obj = await repo.get(library_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Library not found")
    return _library_to_dict(obj)


@router.patch(
    "/libraries/{library_id}", operation_id="libraries.update", response_model=LibraryResponse
)
async def update_library(library_id: str, body: LibraryUpdate, session: SessionDep):
    """Update a library. Omitted fields (including the API key) are kept."""
    repo = LibraryRepository(session)
    updates = body.model_dump(exclude_none=True)
    if "options" in updates:
        updates["options_json"] = updates.pop("options")
    obj = await repo.update(library_id, **updates)
    if not obj:
        raise HTTPException(status_code=404, detail="Library not found")
    await session.commit()
    return _library_to_dict(obj)


@router.delete("/libraries/{library_id}", status_code=204, operation_id="libraries.delete")
async def delete_library(library_id: str, session: SessionDep):
    """Delete a library. 409 while a tag rule still imports into it."""
    repo = LibraryRepository(session)
    obj = await repo.get(library_id)
    if obj:
        from sqlalchemy import func, select, update

        from app.database.models import FileImport, MediaMatch, SourceLabelRule

        used = await session.scalar(
            select(func.count())
            .select_from(SourceLabelRule)
            .where(SourceLabelRule.library_instance_id == library_id)
        )
        if used:
            raise HTTPException(status_code=409, detail=f"Library is used by {used} tag mapping(s)")
        # History refs are nullable; keep the rows, drop the link
        for model in (MediaMatch, FileImport):
            await session.execute(
                update(model)
                .where(model.library_instance_id == library_id)
                .values(library_instance_id=None)
            )
        await session.delete(obj)
        await session.commit()


@router.post(
    "/libraries/{library_id}/test",
    operation_id="libraries.test",
    response_model=LibraryTestResponse,
    response_model_exclude_unset=True,
)
async def test_library(library_id: str, request: Request, session: SessionDep):
    """Test the saved connection of a library."""
    repo = LibraryRepository(session)
    obj = await repo.get(library_id)
    if not obj:
        raise HTTPException(status_code=404, detail="Library not found")

    from app.adapters.libraries import create_library_adapter

    api_key = _api_key(obj, request.app.state.master_key)
    adapter = create_library_adapter(
        obj.id, obj.adapter_type, obj.base_url, api_key, obj.options_json
    )
    result = await adapter.test_connection()
    return result


def _library_to_dict(obj: Any) -> dict:
    return {
        "id": obj.id,
        "name": obj.name,
        "adapter_type": obj.adapter_type,
        "base_url": obj.base_url,
        "api_key_secret_ref": "***" if obj.api_key_secret_ref else None,
        "enabled": obj.enabled,
        "options": obj.options_json,
    }
