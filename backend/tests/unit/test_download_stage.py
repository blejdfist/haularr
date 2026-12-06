"""Download stage: re-runs must not re-fetch finished files, crash on them, or duplicate file rows."""

from __future__ import annotations

import io
import time
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import pytest
from app.database.models import Job, JobFile, TransferEndpoint, TransferInstance
from app.database.session import get_session_factory
from app.domain.models import Reason, RemoteFileDTO, RemoteManifest, TransferResult
from app.jobs.stages.base import Stage
from app.task_runner import pools, runner
from sqlalchemy import select

from tests.unit.test_waiting_fetch import _job

DATA = b"0123456789"


@pytest.fixture
def hidden():
    """Remote files the transfer endpoint can't see yet; "*" makes inspect raise."""
    return []


def _zip(files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buffer.getvalue()


@pytest.fixture
def stage(app, settings, tmp_path, monkeypatch, hidden):
    """A download job for item 'T'; ``files`` are the remote files (default one 10-byte a.mkv).

    Downloads land in tmp/in, publish moves to tmp/done."""
    from app.adapters import sources
    from app.adapters.transfers.ftps import FTPSAdapter
    from app.jobs.runner import JobRunner

    class FakeSource:
        async def get_manifest(self, key):
            return [
                RemoteFileDTO(relative_path=n, size_bytes=len(data)) for n, data in files.items()
            ]

    monkeypatch.setattr(sources, "create_source_adapter", lambda *a, **k: FakeSource())
    calls = []
    files = {"a.mkv": DATA}  # name -> contents

    @runner.task(pool=pools.download)
    def fake_transfer(self, remote_file, remote_base_path, destination_part_path, **kw):
        calls.append(remote_file.relative_path)
        data = files[remote_file.relative_path]
        Path(destination_part_path).write_bytes(data)
        return TransferResult(success=True, bytes_transferred=len(data), endpoint_name="h")

    monkeypatch.setattr(FTPSAdapter, "transfer_file", fake_transfer)

    async def fake_inspect(self, source_item, manifest, **kw):
        if "*" in hidden:
            raise ConnectionError("550 no such directory")
        files = [f for f in manifest if f.relative_path not in hidden]
        return RemoteManifest(endpoint_name="h", files=files, checked_at=datetime.now(UTC))

    monkeypatch.setattr(FTPSAdapter, "inspect", fake_inspect)

    async def run(stage="transfer"):
        async with get_session_factory(settings)() as session:  # as a new claim would
            (await session.get_one(Job, job_id)).status = "waiting"
            await session.commit()
        return await JobRunner(settings, job_id, stage, "tok").execute()

    async def setup():
        nonlocal job_id
        _, job_id = await _job(settings)
        async with get_session_factory(settings)() as session:
            t = TransferInstance(name="ftp", adapter_type="ftps", config_json={})
            session.add(t)
            await session.flush()
            session.add(
                TransferEndpoint(transfer_id=t.id, name="p", host="h", port=21, credential_ref="")
            )
            job = await session.get_one(Job, job_id)
            job.config_snapshot_json = {
                **job.config_snapshot_json,
                "transfer_id": t.id,
                "title": "T",
                "temporary_directory": str(tmp_path / "in"),
                "completed_directory": str(tmp_path / "done"),
            }
            await session.commit()
        return job_id

    job_id = ""
    return setup, run, calls, tmp_path / "in" / "T" / "a.mkv", files


async def _files(settings, job_id):
    async with get_session_factory(settings)() as session:
        return (
            (await session.execute(select(JobFile).where(JobFile.job_id == job_id))).scalars().all()
        )


@pytest.mark.asyncio
async def test_rerun_skips_finished_file_and_keeps_one_row(stage, settings):
    setup, run, calls, final, _ = stage
    job_id = await setup()

    assert (await run()).status == Stage.Status.SUCCEEDED
    assert final.read_bytes() == DATA and calls == ["a.mkv"]

    assert (await run()).status == Stage.Status.SUCCEEDED  # e.g. a retry after a later crash
    assert calls == ["a.mkv"]  # not fetched again
    assert len(await _files(settings, job_id)) == 1


@pytest.mark.asyncio
async def test_stale_final_file_is_replaced(stage, settings):
    setup, run, calls, final, _ = stage
    await setup()
    final.parent.mkdir(parents=True)
    final.write_bytes(b"short")  # wrong size: must be re-fetched and overwrite it

    assert (await run()).status == Stage.Status.SUCCEEDED
    assert calls == ["a.mkv"]
    assert final.read_bytes() == DATA


async def _pipeline(run):
    for st in ("transfer", "verify", "extract", "move"):
        r = await run(st)
        assert r.status in (Stage.Status.SUCCEEDED, Stage.Status.SKIPPED), (st, r)


@pytest.mark.asyncio
async def test_single_file_release_downloads_flat_and_moves(stage, tmp_path):
    setup, run, _calls, _, files = stage
    files.clear()
    files["T"] = DATA  # single-file torrent: the file is named like the item
    await setup()
    await _pipeline(run)
    assert (tmp_path / "done" / "T").read_bytes() == DATA  # a file, no extra folder
    assert not (tmp_path / "in" / "T").exists()


@pytest.mark.asyncio
async def test_folder_release_moves_whole_folder(stage, tmp_path):
    setup, run, _calls, _, files = stage
    files["Subs/en.srt"] = DATA
    await setup()
    await _pipeline(run)
    assert (tmp_path / "done" / "T" / "a.mkv").read_bytes() == DATA
    assert (tmp_path / "done" / "T" / "Subs" / "en.srt").exists()
    assert not (tmp_path / "in" / "T").exists()


@pytest.mark.asyncio
async def test_archive_release_extracts_in_place_and_moves_only_extracted(stage, tmp_path):
    setup, run, _calls, _, files = stage
    files.clear()
    files.update({"t.zip": _zip({"ep.mkv": "video"}), "t.nfo": DATA})
    await setup()
    await _pipeline(run)
    assert sorted(p.name for p in (tmp_path / "done" / "T").iterdir()) == ["ep.mkv"]
    assert (tmp_path / "in" / "T" / "t.zip").exists()  # left for cleanup


@pytest.mark.asyncio
async def test_pack_extracts_per_release_and_nested_archives(stage, tmp_path):
    """A pack keeps one folder per release; an archive inside an archive is unpacked too."""
    setup, run, _calls, _, files = stage
    files.clear()
    files["A/a.zip"] = _zip({"a.mkv": "video"})
    files["B/b.zip"] = _zip({"b.mkv": "video"})
    vobsub = _zip({"vob.sub": "sub"})
    files["B/Subs/subs.zip"] = _zip({"vob.idx": "idx", "vob.zip": vobsub})
    await setup()
    await _pipeline(run)
    done = tmp_path / "done" / "T"
    assert (done / "A" / "a.mkv").exists() and (done / "B" / "b.mkv").exists()
    assert (done / "B" / "Subs" / "vob.idx").exists() and (done / "B" / "Subs" / "vob.sub").exists()


@pytest.mark.asyncio
async def test_extract_records_byte_progress(stage, settings):
    from app.database.models import StageRun

    setup, run, _, _, files = stage
    files.clear()
    files["t.zip"] = _zip({"ep.mkv": "video"})
    job_id = await setup()
    for st in ("transfer", "verify", "extract"):
        await run(st)
    async with get_session_factory(settings)() as session:
        run_row = (
            (
                await session.execute(
                    select(StageRun).where(StageRun.job_id == job_id, StageRun.stage == "extract")
                )
            )
            .scalars()
            .one()
        )
    assert run_row.progress_json["bytes_total"] == len(files["t.zip"])
    assert run_row.progress_json["bytes_done"] == run_row.progress_json["bytes_total"]
    assert run_row.progress_json["archives"] == [{"archive": "t.zip", "files": ["ep.mkv"]}]


@pytest.mark.asyncio
async def test_every_expected_file_is_listed_with_its_own_status(stage, settings, monkeypatch):
    from app.adapters.transfers.ftps import FTPSAdapter

    setup, run, _, _, files = stage
    files["b.mkv"] = DATA
    job_id = await setup()

    @runner.task(pool=pools.download)
    def transfer(self, remote_file, remote_base_path, destination_part_path, **kw):
        if remote_file.relative_path == "a.mkv":
            Path(destination_part_path).write_bytes(DATA)
            return TransferResult(success=True, bytes_transferred=len(DATA), endpoint_name="h")
        yield 5, len(DATA)
        time.sleep(0.3)  # a finishes first
        return TransferResult(success=False, bytes_transferred=5, endpoint_name="h", error="boom")

    monkeypatch.setattr(FTPSAdapter, "transfer_file", transfer)
    assert (await run()).status == Stage.Status.FAILED

    # Yielded progress reaches the job (finished files plus this one) and the file row.
    async with get_session_factory(settings)() as session:
        assert (await session.get_one(Job, job_id)).download_bytes_done == len(DATA) + 5
    assert {f.remote_relpath: f.bytes_received for f in await _files(settings, job_id)}[
        "b.mkv"
    ] == 5

    after = {f.remote_relpath: f.transfer_status for f in await _files(settings, job_id)}
    assert after == {"a.mkv": "completed", "b.mkv": "failed"}


@pytest.mark.asyncio
async def test_transfer_waits_when_files_not_visible(stage, hidden, settings):
    setup, run, calls, _, files = stage
    files["b.mkv"] = DATA
    hidden.append("b.mkv")
    await setup()

    result = await run()
    assert result.status == Stage.Status.FAILED
    assert result.reason == Reason.SOURCE_NOT_READY
    assert result.detail == "1 of 2 files not yet visible on transfer endpoint"
    assert calls == []


@pytest.mark.asyncio
async def test_transfer_waits_when_inspect_raises(stage, hidden):
    setup, run, calls, _, _ = stage
    hidden.append("*")
    await setup()

    result = await run()
    assert (result.status, result.reason) == (Stage.Status.FAILED, Reason.SOURCE_NOT_READY)
    assert "550 no such directory" in result.detail
    assert calls == []


async def _run_sftp(stage, settings, monkeypatch, inspect):
    """Run the stage on an SFTP fetch with this inspect; return the result and saved config."""
    from app.adapters.transfers.ftps import FTPSAdapter
    from app.adapters.transfers.sftp import SFTPAdapter

    setup, run, *_ = stage
    await setup()
    monkeypatch.setattr(SFTPAdapter, "inspect", inspect)
    monkeypatch.setattr(SFTPAdapter, "transfer_file", FTPSAdapter.transfer_file)  # the fake
    async with get_session_factory(settings)() as session:
        (await session.execute(select(TransferInstance))).scalars().one().adapter_type = "sftp"
        await session.commit()
    result = await run()
    async with get_session_factory(settings)() as session:
        transfer = (await session.execute(select(TransferInstance))).scalars().one()
    return result, transfer.config_json


@pytest.mark.asyncio
async def test_first_connection_saves_host_fingerprint(stage, settings, monkeypatch):
    async def inspect(self, source_item, manifest, **kw):
        self.host_fingerprint = "SHA256:new"
        return RemoteManifest(endpoint_name="h", files=manifest, checked_at=datetime.now(UTC))

    result, config = await _run_sftp(stage, settings, monkeypatch, inspect)
    assert result.status == Stage.Status.SUCCEEDED
    assert config["host_fingerprint"] == "SHA256:new"


@pytest.mark.asyncio
async def test_fingerprint_is_not_saved_when_the_port_changed_meanwhile(
    stage, settings, monkeypatch
):
    async def inspect(self, source_item, manifest, **kw):
        self.host_fingerprint = "SHA256:new"
        async with get_session_factory(settings)() as session:  # the user saves a new port
            (await session.execute(select(TransferEndpoint))).scalars().one().port = 2222
            await session.commit()
        return RemoteManifest(endpoint_name="h", files=manifest, checked_at=datetime.now(UTC))

    _, config = await _run_sftp(stage, settings, monkeypatch, inspect)
    assert "host_fingerprint" not in config


@pytest.mark.asyncio
async def test_changed_fingerprint_blocks_the_job(stage, settings, monkeypatch):
    from app.adapters.transfers.sftp import HostKeyChanged

    async def inspect(self, *args, **kw):
        raise HostKeyChanged("Server fingerprint changed")

    result, _ = await _run_sftp(stage, settings, monkeypatch, inspect)
    assert (result.status, result.reason) == (Stage.Status.BLOCKED, Reason.NOT_CONFIGURED)
    assert result.detail == "Server fingerprint changed"
