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


async def test_async_task_runs_on_the_loop_within_the_limit(runner, pool):
    pool.set_limit(1)
    gate = asyncio.Event()

    @runner.task(pool=pool)
    async def work():
        await gate.wait()
        return threading.current_thread()

    first, second = work(), work()
    await asyncio.sleep(0)
    assert (first.state, second.state) == (TaskState.RUNNING, TaskState.WAITING)
    gate.set()
    assert await first is await second is threading.main_thread()


async def test_same_pool_call_inside_async_task_does_not_queue(runner, pool):
    pool.set_limit(1)

    @runner.task(pool=pool)
    def inner():
        return threading.current_thread()

    @runner.task(pool=pool)
    async def outer():
        return await inner()

    thread = await asyncio.wait_for(outer(), 2)
    assert isinstance(thread, threading.Thread) and thread is not threading.main_thread()


@pytest.mark.parametrize("started_for", [0, 0.05])  # before the first step, and mid-run
async def test_cancel_async_task_frees_the_slot(runner, pool, started_for):
    @runner.task(pool=pool)
    async def outer():
        await runner.run(pool, spin)

    handle = outer()
    if started_for:
        await asyncio.sleep(started_for)
    handle.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(handle, 2)
    assert not pool.running
