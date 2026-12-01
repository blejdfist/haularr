"""The source torrent identity must survive the job-to-Arr import handoff."""

import json

import httpx
import pytest
import respx
from app.adapters.libraries import create_library_adapter
from app.database.models import Job, LibraryInstance, MediaMatch, SourceItem
from app.database.session import get_engine, get_session_factory
from app.domain.models import ImportCandidate
from app.jobs.runner import JobRunner
from app.jobs.stages.base import Stage

from tests.unit.test_waiting_fetch import _job


@pytest.mark.parametrize("adapter_type", ["sonarr", "radarr"])
@pytest.mark.parametrize("infohash", ["85921a23d6a55fe2264d5b3515625205e2e954f3", None])
@pytest.mark.parametrize("skip_library", [False, True])
@respx.mock
async def test_job_import_links_every_accepted_file_to_source_torrent(
    app, settings, adapter_type, infohash, skip_library
):
    _, job_id = await _job(settings)
    async with get_session_factory(settings)() as session:
        job = await session.get_one(Job, job_id)
        item = await session.get_one(SourceItem, job.source_item_id)
        item.infohash = infohash
        # An arbitrary source ID must never be used as a torrent hash fallback.
        item.remote_id = "unrelated-source-id"
        library = LibraryInstance(
            name="Library",
            adapter_type=adapter_type,
            base_url="http://arr",
            api_key_secret_ref="key",
            options_json={"import_mode": "Move"},
        )
        session.add(library)
        await session.flush()
        session.add(
            MediaMatch(
                source_item_id=item.id,
                library_instance_id=library.id,
                media_type="series" if adapter_type == "sonarr" else "movie",
                catalog_id=42,
                episode_ids_json=[1, 2],
            )
        )
        job.stage = "import"
        job.config_snapshot_json = {
            **job.config_snapshot_json,
            "library_instance_id": library.id,
            "completed_directory": "/completed",
            "skip_library": skip_library,
        }
        await session.commit()

    candidates = [
        {
            "path": f"/completed/T/episode{n}.mkv",
            "series": {"id": 42},
            "movie": {"id": 42},
            "episodes": [{"id": n}],
            "quality": {"quality": {"name": "Bluray-1080p"}},
            "rejections": [{"reason": "Sample"}] if n == 3 else [],
        }
        for n in (1, 2, 3)
    ]
    inspect = respx.get("http://arr/api/v3/manualimport").respond(200, json=candidates)
    submit = respx.post("http://arr/api/v3/command").respond(201, json={"id": 123})
    held = []  # database connections checked out while waiting on the library

    def command_status(request):
        held.append(get_engine(settings).pool.checkedout())  # ty: ignore[missing-attribute]
        return httpx.Response(200, json={"status": "completed"})

    respx.get("http://arr/api/v3/command/123").mock(side_effect=command_status)
    respx.get("http://arr/api/v3/episode").respond(
        200, json=[{"id": n, "hasFile": True} for n in (1, 2)]
    )
    respx.get("http://arr/api/v3/movie/42").respond(200, json={"hasFile": True})

    result = await JobRunner(settings, job_id, "import", "tok").execute()

    assert result and result.status == Stage.Status.SUCCEEDED, result
    assert held == [0]  # imports have no limit: a waiting one must not hold a connection
    # Keep inspection on the published folder: downloadId would override it in Sonarr.
    assert set(inspect.calls[0].request.url.params) == {"folder"}
    payload = json.loads(submit.calls[0].request.content)
    assert payload["importMode"] == "Move"
    assert len(payload["files"]) == 2
    assert all("episode3" not in f["path"] for f in payload["files"])
    for imported_file in payload["files"]:
        if infohash:
            assert imported_file.get("downloadId") == infohash.upper()
        else:
            assert "downloadId" not in imported_file


@pytest.mark.parametrize("lookup_status", [200, 500])
@pytest.mark.parametrize("adapter_type", ["sonarr", "radarr"])
@respx.mock
async def test_unready_arr_download_is_imported_without_the_link(adapter_type, lookup_status):
    """Arr crashes on a linked import when it has no import path for the torrent."""
    lookup = respx.get("http://arr/api/v3/manualimport").respond(lookup_status, json=[])
    submit = respx.post("http://arr/api/v3/command").respond(201, json={"id": 123})
    adapter = create_library_adapter("lib", adapter_type, "http://arr", "key", None)

    await adapter.submit_import(
        [ImportCandidate(relative_path="a.mkv", absolute_path="/c/a.mkv")], download_id="ABC"
    )

    assert lookup.calls[0].request.url.params["downloadId"] == "ABC"
    assert "downloadId" not in json.loads(submit.calls[0].request.content)["files"][0]
