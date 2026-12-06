"""check_library: the library verdict and the rule decide whether the job goes on, waits or ends."""

from __future__ import annotations

from datetime import UTC

import httpx
import pytest
import respx
from app.database.models import Job, LibraryInstance, SourceLabelRule, StageRun
from app.database.session import get_engine, get_session_factory
from app.domain.pipeline import build_pipeline
from app.jobs.stages.base import Stage
from sqlalchemy import select

from tests.unit.test_waiting_fetch import _get, _job


@pytest.fixture
def verdict(monkeypatch):
    """Set ``verdict[0]`` to the eligibility classify_item should return."""
    from app.services import classification

    box = ["missing"]

    async def fake_classify(session, item, rule, library, master_key):
        return box[0]

    monkeypatch.setattr(classification, "classify_item", fake_classify)
    return box


async def _gated_job(settings, automatic=True) -> str:
    _, job_id = await _job(settings)
    async with get_session_factory(settings)() as session:
        job = await session.get_one(Job, job_id)
        job.stage = "check_library"
        job.config_snapshot_json = {**job.config_snapshot_json, "stages": build_pipeline("lib")}
        (await session.get_one(SourceLabelRule, job.rule_id)).automatic_processing = automatic
        await session.commit()
    return job_id


async def _run(settings, job_id):
    from app.jobs.scheduler import JobScheduler

    await JobScheduler(settings)._run_job(job_id, "check_library", "tok")
    return await _get(settings, job_id)


async def test_check_library_missing_continues(app, settings, verdict):
    from app.jobs.runner import JobRunner

    job_id = await _gated_job(settings)
    result = await JobRunner(settings, job_id, "check_library", "tok").execute()
    assert result and result.status == Stage.Status.SUCCEEDED


async def test_check_library_not_registered_parks(app, settings, verdict):
    verdict[0] = "not_registered"
    job = await _run(settings, await _gated_job(settings))
    assert (job.status, job.stage) == ("blocked", "check_library")
    assert job.reason == "not_in_library"
    assert job.ended_at is None


async def test_check_library_already_available_skips(app, settings, verdict):
    verdict[0] = "already_available"
    job = await _run(settings, await _gated_job(settings))
    assert (job.status, job.reason) == ("skipped", "already_in_library")
    assert job.ended_at is not None


async def test_check_library_needs_review_needs_attention(app, settings, verdict):
    verdict[0] = "needs_review"
    job = await _run(settings, await _gated_job(settings))
    assert (job.status, job.reason) == ("needs_attention", "rejected")


async def test_check_library_unreachable_retries(app, settings, verdict):
    verdict[0] = "waiting_library"
    job = await _run(settings, await _gated_job(settings))
    assert (job.status, job.reason) == ("blocked", "unreachable")
    assert job.next_run_at is not None


async def test_check_library_ignores_the_manual_rule(app, settings, verdict):
    job = await _run(settings, await _gated_job(settings, automatic=False))
    assert (job.status, job.stage) == ("queued", "transfer")


async def test_transfer_waits_for_the_user_before_it_runs(app, settings):
    from app.jobs.scheduler import JobScheduler

    job_id = await _gated_job(settings, automatic=False)
    async with get_session_factory(settings)() as session:
        (await session.get_one(Job, job_id)).stage = "transfer"
        await session.commit()
    await JobScheduler(settings)._run_job(job_id, "transfer", "tok")
    job = await _get(settings, job_id)
    assert (job.status, job.stage, job.reason) == ("blocked", "transfer", "approval")
    async with get_session_factory(settings)() as session:
        runs = (await session.scalars(select(StageRun).where(StageRun.job_id == job_id))).all()
    assert runs == []  # it never took a slot


async def test_approve_requeues_waiting_job(auth_client, settings):
    _, job_id = await _job(settings, "blocked", reason="approval")
    r = await auth_client.post(f"/api/v1/jobs/{job_id}/approve")
    assert r.status_code == 200, r.text
    job = await _get(settings, job_id)
    assert job.status == "queued"
    assert job.reason is None
    assert job.config_snapshot_json["approved"] is True


@pytest.mark.parametrize("status,reason", [("running", None), ("blocked", "not_in_library")])
async def test_approve_rejects_other_status(auth_client, settings, status, reason):
    _, job_id = await _job(settings, status, reason=reason)
    r = await auth_client.post(f"/api/v1/jobs/{job_id}/approve")
    assert r.status_code == 409


@pytest.mark.parametrize("v", ["not_registered", "needs_review", "already_available"])
async def test_skip_library_check_continues_whatever_the_verdict(app, settings, verdict, v):
    """A pack ("Lukewarm Soup Trilogy") never parses as one movie; the user can wave it through."""
    verdict[0] = v
    job_id = await _gated_job(settings, automatic=False)
    async with get_session_factory(settings)() as session:
        job = await session.get_one(Job, job_id)
        job.config_snapshot_json = {**job.config_snapshot_json, "skip_library": True}
        await session.commit()
    job = await _run(settings, job_id)
    assert (job.status, job.stage) == ("queued", "transfer")


async def _staged(settings, stage, status, reason=None):
    _, job_id = await _job(settings, status, reason=reason)
    async with get_session_factory(settings)() as session:
        (await session.get_one(Job, job_id)).stage = stage
        await session.commit()
    return job_id


@pytest.mark.parametrize(
    "status,reason",
    [("blocked", "not_in_library"), ("blocked", "approval"), ("needs_attention", "rejected")],
)
async def test_skip_library_requeues_parked_job(auth_client, settings, status, reason):
    job_id = await _staged(settings, "check_library", status, reason)
    r = await auth_client.post(f"/api/v1/jobs/{job_id}/skip-library")
    assert r.status_code == 200, r.text
    job = await _get(settings, job_id)
    assert (job.status, job.reason) == ("queued", None)
    assert job.config_snapshot_json["skip_library"] is True


async def test_skip_library_while_downloading_is_remembered(auth_client, settings):
    job_id = await _staged(settings, "source_download", "blocked", "source_not_ready")
    r = await auth_client.post(f"/api/v1/jobs/{job_id}/skip-library")
    assert r.status_code == 200, r.text
    job = await _get(settings, job_id)
    assert (job.status, job.reason) == ("blocked", "source_not_ready")
    assert job.config_snapshot_json["skip_library"] is True


@pytest.mark.parametrize("stage,status", [("check_library", "running"), ("transfer", "queued")])
async def test_skip_library_rejected_once_past_or_running(auth_client, settings, stage, status):
    job_id = await _staged(settings, stage, status)
    r = await auth_client.post(f"/api/v1/jobs/{job_id}/skip-library")
    assert r.status_code == 409


async def test_skip_library_reopens_job_ended_as_already_in_library(auth_client, settings):
    """A pack can parse as one of its movies ("Lukewarm Soup" 2021) and look already available."""
    from datetime import datetime

    job_id = await _staged(settings, "check_library", "skipped")
    async with get_session_factory(settings)() as session:
        job = await session.get_one(Job, job_id)
        job.reason, job.ended_at = "already_in_library", datetime.now(UTC)
        await session.commit()
    r = await auth_client.post(f"/api/v1/jobs/{job_id}/skip-library")
    assert r.status_code == 200, r.text
    job = await _get(settings, job_id)
    assert (job.status, job.ended_at) == ("queued", None)


async def test_skip_library_rejects_cancelled_job(auth_client, settings):
    job_id = await _staged(settings, "check_library", "cancelled")
    r = await auth_client.post(f"/api/v1/jobs/{job_id}/skip-library")
    assert r.status_code == 409


async def test_check_library_records_how_the_library_parsed_it(app, settings, monkeypatch):
    """The stage keeps the verdict's reason and the parsed name, to show in the job drawer."""
    from app.database.models import StageRun
    from app.jobs.runner import JobRunner
    from app.services import classification
    from sqlalchemy import select

    async def fake_classify(session, item, rule, library, master_key):
        await classification._persist_match(
            session,
            item.id,
            None,
            classification.MediaMatch(
                media_type=classification.MediaType.MOVIE,
                catalog_id=5,
                parse_data={
                    "movieTitles": ["Lukewarm Soup"],
                    "year": 2021,
                    "quality": {"quality": {"name": "Bluray-480p"}},
                },
            ),
        )
        await classification._persist_check(
            session,
            item.id,
            rule.id,
            "missing",
            "Classification complete: missing",
            evidence={"has_file": False},
        )
        return "missing"

    monkeypatch.setattr(classification, "classify_item", fake_classify)
    job_id = await _gated_job(settings)
    await JobRunner(settings, job_id, "check_library", "tok").execute()
    async with get_session_factory(settings)() as session:
        p = (
            (await session.execute(select(StageRun).where(StageRun.job_id == job_id)))
            .scalars()
            .one()
            .progress_json
        )
    assert p["reason"] == "Classification complete: missing" and p["evidence"] == {
        "has_file": False
    }
    assert p["match"]["catalog_id"] == 5
    assert p["match"]["parsed"] == {
        "title": "Lukewarm Soup",
        "year": 2021,
        "quality": "Bluray-480p",
    }


@pytest.mark.parametrize("stage", ["check_library", "inspect_import"])
@respx.mock
async def test_no_database_connection_is_held_during_library_calls(app, settings, stage):
    """Any number of these stages run at once, so a waiting one must not hold a connection."""
    from app.jobs.runner import JobRunner

    job_id = await _gated_job(settings)
    async with get_session_factory(settings)() as session:
        library = LibraryInstance(
            name="Library", adapter_type="radarr", base_url="http://arr", api_key_secret_ref="key"
        )
        session.add(library)
        await session.flush()
        job = await session.get_one(Job, job_id)
        job.stage = stage
        job.config_snapshot_json = {
            **job.config_snapshot_json,
            "library_instance_id": library.id,
            "skip_library": stage == "inspect_import",  # no stored match needed
        }
        (await session.get_one(SourceLabelRule, job.rule_id)).library_instance_id = library.id
        await session.commit()
    held = []

    def answer(request):
        held.append(get_engine(settings).pool.checkedout())  # ty: ignore[missing-attribute]
        return httpx.Response(200, json=[])

    respx.route(host="arr").mock(side_effect=answer)

    await JobRunner(settings, job_id, stage, "tok").execute()

    assert held and set(held) == {0}
