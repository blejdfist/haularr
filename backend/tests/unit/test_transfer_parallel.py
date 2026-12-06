import asyncio
from types import SimpleNamespace

from app.domain.models import RemoteFileDTO
from app.jobs.stages.base import Stage, StageResult
from app.jobs.stages.transfer import TransferStage


def make_stage(settings, count, download):
    stage = TransferStage(settings, None, "r")
    stage.manifest = [RemoteFileDTO(relative_path=f"f{i}", size_bytes=1) for i in range(count)]
    stage.download = download
    stage.transfer_adapter = lambda: SimpleNamespace(parallel_files=4, close=lambda: None)
    return stage


async def test_files_download_in_parallel(settings):
    running = peak = 0

    async def download(file):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1

    assert await make_stage(settings, 20, download).download_all() is None
    assert peak == 4


async def test_first_failure_stops_the_rest(settings):
    started = []

    async def download(file):
        started.append(file.relative_path)
        await asyncio.sleep(0.01)
        if file.relative_path == "f0":
            return StageResult(Stage.Status.FAILED)

    failure = await make_stage(settings, 20, download).download_all()
    assert failure and failure.status == Stage.Status.FAILED
    assert len(started) < 20
