"""A restarted job takes back the files it published, instead of downloading them again."""

import pytest
from app.database.models import Job
from app.database.session import get_session_factory
from app.jobs.runner import JobRunner
from app.jobs.stages.transfer import TransferStage
from app.processing.publication import unpublish_item

from tests.unit.test_waiting_fetch import _job


@pytest.fixture
async def job(app, settings, tmp_path):
    _, job_id = await _job(settings)
    async with get_session_factory(settings)() as session:
        job = await session.get_one(Job, job_id)
        job.config_snapshot_json = {
            **job.config_snapshot_json,
            "title": "Rel",
            "temporary_directory": str(tmp_path / "a"),
            "completed_directory": str(tmp_path / "b"),
        }
        await session.commit()
    return job_id


def _write(path, data=b"video"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


async def _move(settings, job_id):
    async with get_session_factory(settings)() as session:
        job = await session.get_one(Job, job_id)
        job.stage, job.status, job.worker_token = "move", "waiting", "w"
        await session.commit()
    result = await JobRunner(settings, job_id, "move", "w").execute()
    assert result and result.status == "succeeded", result


async def _take_back(settings, job_id):
    async with get_session_factory(settings)() as session:
        job = await session.get_one(Job, job_id)
    await TransferStage(settings, job, "r").take_back_published()


@pytest.mark.parametrize("name", ["Rel", "Rel/ep.mkv"], ids=["file", "folder"])
async def test_published_files_are_taken_back_and_moved_again(job, settings, tmp_path, name):
    a, b = tmp_path / "a", tmp_path / "b"
    _write(a / name)
    await _move(settings, job)

    await _take_back(settings, job)
    assert (a / name).read_bytes() == b"video"
    assert not (b / "Rel").exists()

    await _move(settings, job)
    assert (b / name).read_bytes() == b"video"


@pytest.mark.parametrize("drive", [{}, {"rename": lambda src, dst: False}], ids=["same", "other"])
def test_extracted_files_join_the_archives_still_in_progress(tmp_path, drive):
    a, b = tmp_path / "a" / "Rel", tmp_path / "b" / "Rel"
    _write(a / "x.rar")
    _write(b / "Subs" / "en.srt")
    _write(b / "ep.mkv")
    unpublish_item.inline(b, a, **drive)
    assert sorted(p.name for p in a.rglob("*") if p.is_file()) == ["en.srt", "ep.mkv", "x.rar"]
    assert not b.exists()


async def test_files_of_something_else_stay(job, settings, tmp_path):
    _write(tmp_path / "b" / "Rel" / "ep.mkv")
    await _take_back(settings, job)
    assert (tmp_path / "b" / "Rel" / "ep.mkv").exists()
    assert not (tmp_path / "a" / "Rel").exists()
