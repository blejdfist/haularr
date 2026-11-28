import asyncio
import threading
import time

import pytest
from app.tasks import TaskRunner, TaskState


@pytest.fixture
async def runner():
    """A task runner of the test's own."""
    runner = TaskRunner()
    yield runner
    await runner.shutdown(timeout=2)


@pytest.fixture
def pool(runner):
    return runner.pool("test", limit=2)


def spin():
    while True:
        time.sleep(0.01)
        yield


async def test_result_progress_and_state(runner, pool):
    @runner.task(pool=pool)
    def work():
        yield (1, 2)
        yield None
        return "ok"

    h = work()
    assert await h == "ok"
    assert h.progress == (1, 2)
    assert h.state == TaskState.DONE


async def test_plain_function(runner, pool):
    @runner.task(pool=pool)
    def add(a, b):
        return a + b

    @runner.task(pool=pool)
    def boom():
        raise ValueError("bad")

    assert await add(1, 2) == 3
    with pytest.raises(ValueError, match="bad"):
        await boom()


async def test_limit_and_runtime_change(runner, pool):
    pool.set_limit(1)
    gates = [threading.Event() for _ in range(3)]

    @runner.task(pool=pool)
    def work(i):
        gates[i].wait(2)
        return i

    hs = [work(i) for i in range(3)]
    assert [h.state for h in hs] == [TaskState.RUNNING, TaskState.WAITING, TaskState.WAITING]
    pool.set_limit(2)
    assert [h.state for h in hs] == [TaskState.RUNNING, TaskState.RUNNING, TaskState.WAITING]
    pool.set_limit(1)
    gates[0].set()
    assert await hs[0] == 0
    assert hs[2].state == TaskState.WAITING
    gates[1].set()
    assert await hs[1] == 1
    assert hs[2].state == TaskState.RUNNING
    gates[2].set()
    assert await hs[2] == 2


async def test_cancel_waiting_never_runs(runner, pool):
    pool.set_limit(1)
    gate = threading.Event()
    called = []

    @runner.task(pool=pool)
    def work(i):
        called.append(i)
        if i == 0:
            gate.wait(2)
        return i

    first, second, third = work(0), work(1), work(2)
    assert second.cancel()
    assert second.cancelled()
    gate.set()
    assert await first == 0
    assert await third == 2
    assert called == [0, 2]


async def test_cancel_generator_runs_finally_and_holds_slot(runner, pool):
    pool.set_limit(1)
    entered, gate = threading.Event(), threading.Event()
    finalized = []

    @runner.task(pool=pool)
    def gen():
        try:
            yield 1
            entered.set()
            gate.wait(2)
            yield 2
        finally:
            finalized.append(True)

    @runner.task(pool=pool)
    def other():
        return "other"

    h, h2 = gen(), other()
    assert await asyncio.to_thread(entered.wait, 2)
    assert h.cancel()
    assert not h.done()
    assert h2.state == TaskState.WAITING
    assert finalized == []
    gate.set()
    with pytest.raises(asyncio.CancelledError):
        await h
    assert h.cancelled()
    assert finalized == [True]
    assert await h2 == "other"


async def test_watch_reports_progress(runner, pool):
    @runner.task(pool=pool)
    def counted():
        yield from range(1, 4)
        return "ok"

    seen = []

    async def record(value):
        seen.append(value)

    assert await counted().watch(record, every=10) == "ok"
    assert seen[-1] == 3
    assert len(seen) == len(set(seen))


async def test_shutdown_cancels_all(runner, pool):
    pool.set_limit(1)
    running, waiting = runner.run(pool, spin), runner.run(pool, spin)
    assert waiting.state == TaskState.WAITING
    await runner.shutdown(timeout=2)
    assert runner.all_tasks() == []
    assert running.cancelled()
    assert waiting.cancelled()
