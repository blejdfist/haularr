"""Tagged items become jobs, tracked by discovery while the source downloads them."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from app.database.models import Job, JobFile, LibraryInstance, SourceItem, StageRun
from app.database.repositories import LabelRuleRepository, SourceRepository
from app.database.session import get_session_factory
from app.domain.models import JobStatus, Reason, RemoteFileDTO, SourceItemDTO, SourceStatus
from sqlalchemy import select

KEY = b"k" * 32


class FakeSource:
    """What rTorrent reports: ``items`` per scan, ``files`` per torrent; ``fail`` breaks the listing."""

    def __init__(self):
        self.items: list[SourceItemDTO] = []
        self.files: list[RemoteFileDTO] = []
        self.fail = False
        self.asked: list[str] | None = None  # the ids the last scan asked for

    async def test_connection(self):
        return {"ok": True}

    async def list_items(self, ids=None):
        self.asked = ids
        if self.fail:
            raise ConnectionError("seedbox down")
        return self.items

    async def get_files(self, key):
        return self.files


def _dto(done=400, total=1000, status=SourceStatus.ACTIVE, complete=False, label="tv", rate=1234):
    return SourceItemDTO(
        remote_id="h1",
        name="Show.S01E01",
        labels=[label],
        status=status,
        total_bytes=total,
        remote_base_path="/dl",
        metadata={
            "complete": complete,
            "completed_bytes": done,
            "down_rate": rate,
            "message": "",
            "state": 1,
        },
    )


@pytest.fixture
async def seedbox(app, settings, monkeypatch):
    """Source with an automatic 'tv' rule and a fake rTorrent; returns (source, scan, rule_id)."""
    from app.adapters import sources
    from app.services.discovery import DiscoveryService

    fake = FakeSource()
    monkeypatch.setattr(sources, "create_source_adapter", lambda *a, **k: fake)
    async with get_session_factory(settings)() as session:
        src = await SourceRepository(session).create(
            name="S", adapter_type="rtorrent", connection_config_json={}, credential_ref=""
        )
        rule = await LabelRuleRepository(session).create(
            source_id=src.id,
            label="tv",
            temporary_directory="/t",
            completed_directory="/c",
            automatic_processing=True,
        )
        library = LibraryInstance(
            name="L", adapter_type="sonarr", base_url="http://l", api_key_secret_ref="k"
        )
        session.add(library)
        await session.flush()
        rule.library_instance_id = library.id
        await session.commit()
        source_id, rule_id = src.id, rule.id

    async def scan():
        return await DiscoveryService(settings, KEY).run_discovery_for_source(source_id)

    return fake, scan, rule_id


async def _jobs(settings) -> list[Job]:
    async with get_session_factory(settings)() as session:
        return list((await session.execute(select(Job))).scalars())


async def _download_run(settings, job_id) -> StageRun:
    async with get_session_factory(settings)() as session:
        return (
            await session.execute(
                select(StageRun).where(
                    StageRun.job_id == job_id, StageRun.stage == "source_download"
                )
            )
        ).scalar_one()


async def test_incomplete_tagged_item_creates_downloading_job(seedbox, settings, monkeypatch):
    from app.services import classification

    fake, scan, _ = seedbox
    called = []
    monkeypatch.setattr(classification, "classify_item", lambda *a, **k: called.append(1))
    fake.items = [_dto()]
    await scan()

    [job] = await _jobs(settings)
    assert (job.stage, job.status) == ("source_download", "blocked")
    assert (await _download_run(settings, job.id)).status == "running"
    assert called == []


async def test_tags_match_whatever_their_case(seedbox, settings):
    fake, scan, rule_id = seedbox
    fake.items = [_dto(label="TV")]
    await scan()
    [job] = await _jobs(settings)
    assert job.rule_id == rule_id


async def test_incomplete_item_on_manual_rule_still_gets_job(seedbox, settings):
    from app.database.models import SourceLabelRule

    fake, scan, rule_id = seedbox
    async with get_session_factory(settings)() as session:
        (await session.get_one(SourceLabelRule, rule_id)).automatic_processing = False
        await session.commit()
    fake.items = [_dto()]
    await scan()
    [job] = await _jobs(settings)
    assert job.stage == "source_download"


async def test_scan_updates_download_progress(seedbox, settings):
    fake, scan, _ = seedbox
    fake.items = [_dto(done=0)]
    await scan()
    fake.items = [_dto(done=400)]
    fake.files = [RemoteFileDTO(relative_path="a.mkv", size_bytes=1000, done_bytes=400)]
    await scan()

    [job] = await _jobs(settings)
    p = (await _download_run(settings, job.id)).progress_json
    assert (p["bytes_done"], p["bytes_total"], p["bps"]) == (400, 1000, 1234)
    assert p["files"] == [{"path": "a.mkv", "size_bytes": 1000, "done_bytes": 400}]


async def test_completion_moves_job_to_check_library(seedbox, settings):
    fake, scan, _ = seedbox
    fake.items = [_dto()]
    await scan()
    fake.items = [_dto(done=1000, status=SourceStatus.COMPLETED, complete=True)]
    await scan()

    [job] = await _jobs(settings)
    assert (job.stage, job.status) == ("check_library", "queued")
    run = await _download_run(settings, job.id)
    assert run.status == "succeeded" and run.ended_at is not None


async def test_paused_incomplete_torrent_shows_as_paused(seedbox, settings):
    fake, scan, _ = seedbox
    fake.items = [_dto()]
    await scan()
    fake.items = [_dto(status=SourceStatus.STOPPED, complete=False)]
    await scan()

    [job] = await _jobs(settings)
    assert (job.stage, job.status, job.reason) == ("source_download", "blocked", "source_paused")
    assert (await _download_run(settings, job.id)).progress_json["bps"] == 0

    fake.items = [_dto()]
    await scan()
    [job] = await _jobs(settings)
    assert job.downloading


async def test_failed_scan_leaves_downloading_jobs_alone(seedbox, settings):
    fake, scan, _ = seedbox
    fake.items = [_dto()]
    await scan()
    fake.fail = True
    await scan()

    [job] = await _jobs(settings)
    assert (job.stage, job.status, job.reason) == ("source_download", "blocked", "source_not_ready")


async def test_cancelled_download_not_recreated(seedbox, settings, auth_client):
    fake, scan, _ = seedbox
    fake.items = [_dto()]
    await scan()
    [job] = await _jobs(settings)
    assert (await auth_client.post(f"/api/v1/jobs/{job.id}/cancel")).status_code == 200
    await scan()

    [job] = await _jobs(settings)
    assert job.status == "cancelled"


async def test_waiting_library_job_requeued_on_scan(seedbox, settings):
    fake, scan, _ = seedbox
    fake.items = [_dto()]
    await scan()
    async with get_session_factory(settings)() as session:
        job = (await session.execute(select(Job))).scalar_one()
        job.stage, job.status, job.reason = "check_library", "blocked", "not_in_library"
        await session.commit()
    fake.items = [_dto(done=1000, status=SourceStatus.COMPLETED, complete=True)]
    await scan()

    [job] = await _jobs(settings)
    assert (job.stage, job.status) == ("check_library", "queued")


async def test_restart_complete_item_goes_to_check_library(seedbox, settings, auth_client):
    fake, scan, _ = seedbox
    fake.items = [_dto()]
    await scan()
    async with get_session_factory(settings)() as session:
        job = (await session.execute(select(Job))).scalar_one()
        job.stage, job.status = "move", "needs_attention"
        item = await session.get_one(SourceItem, job.source_item_id)
        item.source_status = "completed"
        item.remote_metadata_json = {**item.remote_metadata_json, "complete": True}
        await session.commit()

    assert (await auth_client.post(f"/api/v1/jobs/{job.id}/restart")).status_code == 200
    [job] = await _jobs(settings)
    assert (job.stage, job.status) == ("check_library", "queued")


async def test_restart_incomplete_item_goes_back_to_downloading(seedbox, settings, auth_client):
    fake, scan, _ = seedbox
    fake.items = [_dto()]
    await scan()
    [job] = await _jobs(settings)

    assert (await auth_client.post(f"/api/v1/jobs/{job.id}/restart")).status_code == 200
    [job] = await _jobs(settings)
    assert (job.stage, job.status) == ("source_download", "blocked")
    async with get_session_factory(settings)() as session:
        runs = (
            (
                await session.execute(
                    select(StageRun).where(StageRun.job_id == job.id, StageRun.status == "running")
                )
            )
            .scalars()
            .all()
        )
    assert [r.stage for r in runs] == ["source_download"]


async def _completed_job(fake, scan, settings) -> None:
    """A job that fetched the torrent's only selected file."""
    fake.items = [_dto(status=SourceStatus.COMPLETED, complete=True)]
    await scan()
    async with get_session_factory(settings)() as session:
        job = (await session.execute(select(Job))).scalar_one()
        job.set_status(JobStatus.COMPLETED)
        job.ended_at = datetime.now(UTC)
        session.add(JobFile(job_id=job.id, remote_relpath="E01.mkv", size_bytes=400))
        await session.commit()


async def test_completed_job_reopens_when_its_torrent_downloads_again(seedbox, settings):
    fake, scan, _ = seedbox
    await _completed_job(fake, scan, settings)

    fake.items = [_dto()]  # a recheck: active, but not downloading
    await scan()
    [job] = await _jobs(settings)
    assert job.status == "completed"

    fake.items[0].metadata["downloading"] = True
    await scan()
    [job] = await _jobs(settings)
    assert (job.stage, job.status) == ("source_download", "blocked")
    assert job.ended_at is None


async def test_completed_job_reopens_when_more_files_finished_between_scans(seedbox, settings):
    fake, scan, _ = seedbox
    await _completed_job(fake, scan, settings)

    first = RemoteFileDTO(relative_path="E01.mkv", size_bytes=400, done_bytes=400)
    second = RemoteFileDTO(relative_path="E02.mkv", size_bytes=500, done_bytes=0)
    fake.items[0].files = [first, second]
    await scan()
    [job] = await _jobs(settings)
    assert job.status == "completed"

    second.done_bytes = 500
    await scan()
    [job] = await _jobs(settings)
    assert (job.stage, job.status) == ("check_library", "queued")


async def test_complete_on_first_sight_queues_at_check_library(seedbox, settings):
    fake, scan, _ = seedbox
    fake.items = [_dto(done=1000, status=SourceStatus.COMPLETED, complete=True)]
    await scan()
    [job] = await _jobs(settings)
    assert (job.stage, job.status) == ("check_library", "queued")


async def test_complete_item_on_manual_rule_waits_for_the_user(seedbox, settings):
    from app.database.models import SourceLabelRule

    fake, scan, rule_id = seedbox
    async with get_session_factory(settings)() as session:
        (await session.get_one(SourceLabelRule, rule_id)).automatic_processing = False
        await session.commit()
    fake.items = [_dto(done=1000, status=SourceStatus.COMPLETED, complete=True)]
    await scan()
    [job] = await _jobs(settings)
    assert (job.stage, job.config_snapshot_json["approved"]) == ("check_library", False)


async def test_complete_item_without_a_library_skips_the_library_check(seedbox, settings):
    from app.database.models import SourceLabelRule

    fake, scan, rule_id = seedbox
    async with get_session_factory(settings)() as session:
        (await session.get_one(SourceLabelRule, rule_id)).library_instance_id = None
        await session.commit()
    fake.items = [_dto(done=1000, status=SourceStatus.COMPLETED, complete=True)]
    await scan()
    [job] = await _jobs(settings)
    assert (job.stage, job.status) == ("transfer", "queued")


@pytest.mark.parametrize("action", ["retry", "resume"])
async def test_retry_or_resume_during_download_goes_back_to_waiting(
    seedbox, settings, auth_client, action
):
    """No worker runs source_download, so 'queued' there would never move."""
    fake, scan, _ = seedbox
    fake.items = [_dto()]
    await scan()
    async with get_session_factory(settings)() as session:
        job = (await session.execute(select(Job))).scalar_one()
        if action == "resume":
            job.set_status(JobStatus.PAUSED)
        else:
            job.set_status(JobStatus.NEEDS_ATTENTION, Reason.ERROR, "boom")
        await session.commit()

    r = await auth_client.post(f"/api/v1/jobs/{job.id}/{action}")
    assert r.status_code == 200
    assert r.json()["status"] == "blocked"
    [job] = await _jobs(settings)
    assert (job.stage, job.status, job.reason) == (
        "source_download",
        "blocked",
        "source_not_ready",
    )
    assert (await auth_client.get(f"/api/v1/jobs/{job.id}")).json()["downloading"] is True


async def test_progress_scan_skips_library(seedbox, settings, monkeypatch):
    """5-second ticks refresh downloads only: no library lookups, no requeues."""
    from app.services import classification
    from app.services.discovery import DiscoveryService

    fake, scan, _ = seedbox
    fake.items = [_dto()]
    await scan()
    [job] = await _jobs(settings)
    async with get_session_factory(settings)() as session:
        source_id = (await session.get_one(SourceItem, job.source_item_id)).source_id

    calls = []

    async def counting(*a, **k):
        calls.append(1)
        return "missing"

    monkeypatch.setattr(classification, "classify_item", counting)
    done = _dto(done=1000, status=SourceStatus.COMPLETED, complete=True)
    complete_other = done.model_copy(update={"remote_id": "h2", "name": "Other"})
    fake.items = [_dto(done=700), complete_other]
    await DiscoveryService(settings, KEY).run_discovery_for_source(source_id, progress_only=True)

    assert calls == []  # the complete, never-classified item waits for a full scan
    p = (await _download_run(settings, job.id)).progress_json
    assert p["bytes_done"] == 700
    assert len(await _jobs(settings)) == 1


async def test_progress_scan_asks_only_for_downloading_items(seedbox, settings):
    from app.services.discovery import DiscoveryService

    fake, scan, _ = seedbox
    untagged = _dto(label="untagged").model_copy(update={"remote_id": "h2"})
    fake.items = [_dto(), untagged]
    await scan()
    assert fake.asked is None
    [job] = await _jobs(settings)
    async with get_session_factory(settings)() as session:
        source_id = (await session.get_one(SourceItem, job.source_item_id)).source_id

    fake.items = [_dto(done=700)]
    await DiscoveryService(settings, KEY).run_discovery_for_source(source_id, progress_only=True)

    assert fake.asked == ["h1"]
    async with get_session_factory(settings)() as session:  # h2 was not listed, not removed
        assert set(await session.scalars(select(SourceItem.remote_id))) == {"h1", "h2"}


async def test_progress_scan_leaves_waiting_library_alone(seedbox, settings):
    from app.services.discovery import DiscoveryService

    fake, scan, _ = seedbox
    fake.items = [_dto()]
    await scan()
    async with get_session_factory(settings)() as session:
        job = (await session.execute(select(Job))).scalar_one()
        job.stage, job.status, job.reason = "check_library", "blocked", "not_in_library"
        source_id = (await session.get_one(SourceItem, job.source_item_id)).source_id
        await session.commit()
    fake.items = [_dto(done=1000, status=SourceStatus.COMPLETED, complete=True)]
    await DiscoveryService(settings, KEY).run_discovery_for_source(source_id, progress_only=True)

    [job] = await _jobs(settings)
    assert (job.status, job.reason) == ("blocked", "not_in_library")


async def test_progress_scan_still_creates_downloading_jobs(seedbox, settings):
    from app.services.discovery import DiscoveryService

    fake, scan, _ = seedbox
    await scan()  # empty seedbox
    async with get_session_factory(settings)() as session:
        from app.database.models import SourceInstance

        source_id = (await session.execute(select(SourceInstance.id))).scalar_one()
    fake.items = [_dto()]
    await DiscoveryService(settings, KEY).run_discovery_for_source(source_id, progress_only=True)

    [job] = await _jobs(settings)
    assert job.stage == "source_download"


async def test_removed_item_is_flagged_and_its_job_left_alone(seedbox, settings):
    fake, scan, _ = seedbox
    fake.items = [_dto()]
    await scan()
    [before] = await _jobs(settings)
    fake.items = []
    await scan()

    [job] = await _jobs(settings)
    assert (job.status, job.stage, job.reason) == (before.status, before.stage, before.reason)
    async with get_session_factory(settings)() as session:
        assert (await session.execute(select(SourceItem.removed_at))).scalar_one() is not None


async def test_removed_item_without_job_is_dropped(seedbox, settings):
    fake, scan, _ = seedbox
    fake.items = [_dto(label="untagged")]
    await scan()  # inventoried: no rule, so no job
    fake.items = []
    await scan()
    async with get_session_factory(settings)() as session:
        assert (await session.execute(select(SourceItem))).scalars().all() == []


async def test_removed_item_keeps_finished_job_history(seedbox, settings):
    fake, scan, _ = seedbox
    fake.items = [_dto()]
    await scan()
    async with get_session_factory(settings)() as session:
        job = (await session.execute(select(Job))).scalar_one()
        job.stage, job.status = "cleanup", "completed"
        from datetime import datetime

        job.ended_at = datetime.now(UTC)
        await session.commit()
    fake.items = []
    await scan()

    [job] = await _jobs(settings)
    assert job.status == "completed"


async def test_item_back_on_its_source_is_no_longer_removed(seedbox, settings):
    fake, scan, _ = seedbox
    fake.items = [_dto()]
    await scan()
    fake.items = []
    await scan()
    fake.items = [_dto()]
    await scan()
    async with get_session_factory(settings)() as session:
        assert (await session.execute(select(SourceItem.removed_at))).scalar_one() is None


async def test_actions_on_a_job_gone_from_its_source_are_refused(seedbox, settings, auth_client):
    fake, scan, _ = seedbox
    fake.items = [_dto()]
    await scan()
    fake.items = []
    await scan()
    [job] = await _jobs(settings)
    assert (await auth_client.get(f"/api/v1/jobs/{job.id}")).json()["source_removed"] is True
    for action in ("retry", "restart", "resume", "approve", "skip-library", "retry-import"):
        r = await auth_client.post(f"/api/v1/jobs/{job.id}/{action}")
        assert r.status_code == 409, action


async def test_scan_skips_connection_test(seedbox, settings, monkeypatch):
    """The listing itself proves the connection; a separate test call per tick is wasted."""
    fake, scan, _ = seedbox
    tested = []

    async def test_connection():
        tested.append(1)
        return {"ok": True}

    monkeypatch.setattr(fake, "test_connection", test_connection)
    fake.items = [_dto()]
    await scan()
    assert tested == []


async def test_failed_listing_records_scan_error(seedbox, settings):
    from app.database.models import SourceInstance

    fake, scan, _ = seedbox
    fake.fail = True
    await scan()
    async with get_session_factory(settings)() as session:
        src = (await session.execute(select(SourceInstance))).scalar_one()
    assert src.last_scan_error == "seedbox down"


@pytest.mark.parametrize("action", ["pause", "cancel"])
async def test_finished_job_cannot_be_paused_or_cancelled(seedbox, settings, auth_client, action):
    fake, scan, _ = seedbox
    fake.items = [_dto()]
    await scan()
    async with get_session_factory(settings)() as session:
        job = (await session.execute(select(Job))).scalar_one()
        job.stage, job.status = "cleanup", "completed"
        await session.commit()
    assert (await auth_client.post(f"/api/v1/jobs/{job.id}/{action}")).status_code == 409
