"""Runs long work as tasks: pools cap how many run at once.

A plain function runs in a thread of its own; an async function runs on the event loop.
"""

import asyncio
import inspect
import logging
import threading
import types
from collections import deque
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

logger = logging.getLogger(__name__)

_UNSET: Any = object()
_local = threading.local()
# The pool whose slot the running async task holds.
_held: "ContextVar[Pool | None]" = ContextVar("held_pool", default=None)


class TaskCancelled(BaseException):
    """Raised inside a task thread when its task was cancelled."""


class TaskState(StrEnum):
    WAITING = "waiting"
    RUNNING = "running"
    DONE = "done"


class Pool:
    """A named cap on how many tasks run at once; the rest wait in call order.

    No threads are kept: each running plain function has its own.
    """

    def __init__(self, name: str, limit: int) -> None:
        self.name = name
        self.running: set[TaskHandle] = set()
        self.waiting: deque[TaskHandle] = deque()
        self.set_limit(limit)

    def set_limit(self, limit: int) -> None:
        """Change the limit; running tasks are never dropped. 0 starts nothing."""
        self.limit = limit
        self._pump()

    def _pump(self) -> None:
        while self.waiting and len(self.running) < self.limit:
            self.waiting.popleft()._start()


def current_task() -> "TaskHandle | None":
    return getattr(_local, "task", None)


def drain(value: Any) -> Any:
    """Run a generator to its return value; pass anything else through."""
    if not inspect.isgenerator(value):
        return value
    try:
        while True:
            next(value)
    except StopIteration as stop:
        return stop.value


class TaskHandle(asyncio.Future):
    def __init__(self, fn: Callable, args: tuple, kwargs: dict, pool: Pool) -> None:
        super().__init__(loop=asyncio.get_running_loop())
        self._fn, self._args, self._kwargs = fn, args, kwargs
        self.name: str = getattr(fn, "__name__", repr(fn))
        self.pool = pool
        self.progress: Any = None
        self.queued_at = datetime.now(UTC)
        self.started_at: datetime | None = None
        self._phase = TaskState.WAITING
        self._cancel_event = threading.Event()
        self._cancel_msg: Any = None
        self._cancel_lock = threading.Lock()
        self._cancel_callbacks: list[Callable[[], object]] = []

    @property
    def state(self) -> TaskState:
        return TaskState.DONE if self.done() else self._phase

    @property
    def cancel_requested(self) -> bool:
        """True once a running task was told to stop, while its thread may still run."""
        return self._cancel_event.is_set()

    def cancel(self, msg: Any = None) -> bool:
        if self.done():
            return False
        if self._phase is TaskState.WAITING:
            self.pool.waiting.remove(self)
            super().cancel(msg)
            self.pool._pump()
            return True
        # Running: the future completes (cancelled) in _finish, once the thread has ended.
        with self._cancel_lock:
            if not self._cancel_event.is_set():
                self._cancel_msg = msg
                self._cancel_event.set()
            callbacks, self._cancel_callbacks = self._cancel_callbacks, []
        for callback in callbacks:
            try:
                callback()
            except Exception:
                logger.exception("Cancel callback of task %s failed", self.name)
        return True

    def on_cancel(self, callback: Callable[[], object]) -> None:
        """Run callback once on cancel; at once if the task was already cancelled."""
        with self._cancel_lock:
            if not self._cancel_event.is_set():
                self._cancel_callbacks.append(callback)
                return
        callback()

    async def watch(self, on_progress: Callable[[Any], Awaitable[None]], every: float) -> Any:
        """Await the task, reporting changed progress at most every `every` seconds."""
        last = _UNSET

        async def report() -> None:
            nonlocal last
            value = self.progress
            if value is None or value == last:
                return
            try:
                await on_progress(value)
            except Exception:
                logger.debug("Progress callback of task %s failed", self.name, exc_info=True)
            last = value  # not reached when cancelled mid-write, so the final report repeats it

        async def reporter() -> None:
            while True:
                await report()
                await asyncio.sleep(every)

        reporting = asyncio.create_task(reporter())
        try:
            result = await self
        finally:
            reporting.cancel()
            await asyncio.wait([reporting])
        await report()
        return result

    def _start(self, counted: bool = True) -> None:
        if counted:
            self.pool.running.add(self)
        self._phase = TaskState.RUNNING
        self.started_at = datetime.now(UTC)
        if inspect.iscoroutinefunction(self._fn):
            task = self.get_loop().create_task(self._run_async())
            self.on_cancel(task.cancel)
            # Not in the coroutine: a task cancelled before its first step never runs it.
            task.add_done_callback(self._finish_async)
        else:
            threading.Thread(target=self._run, name=f"task-{self.name}", daemon=True).start()

    async def _run_async(self) -> Any:
        _held.set(self.pool)
        return await self._fn(*self._args, **self._kwargs)

    def _finish_async(self, task: asyncio.Task) -> None:
        if task.cancelled():
            self._cancel_event.set()
            self._finish(None, None)
        elif error := task.exception():
            self._finish(None, error)
        else:
            self._finish(task.result(), None)

    def _run(self) -> None:
        _local.task = self
        value, error = None, None
        try:
            value = self._fn(*self._args, **self._kwargs)
            if inspect.isgenerator(value):
                value = self._drive(value)
        except BaseException as exc:
            error = exc
        finally:
            _local.task = None
        try:
            self.get_loop().call_soon_threadsafe(self._finish, value, error)
        except RuntimeError:
            pass  # the loop is closed; nobody is left to tell

    def _drive(self, gen: Any) -> Any:
        while True:
            if self._cancel_event.is_set():
                gen.close()
                raise TaskCancelled
            try:
                item = next(gen)
            except StopIteration as stop:
                return stop.value
            if item is not None:
                self.progress = item

    def _finish(self, value: Any, error: BaseException | None) -> None:
        self.pool.running.discard(self)
        self.pool._pump()
        if self.done():
            return
        if self._cancel_event.is_set():
            if error is not None and not isinstance(error, TaskCancelled):
                logger.debug("Cancelled task %s raised", self.name, exc_info=error)
            super().cancel(self._cancel_msg)
        elif error is not None:
            if isinstance(error, StopIteration):  # a Future refuses StopIteration
                error = RuntimeError(f"task {self.name} raised StopIteration")
            self.set_exception(error)
        else:
            self.set_result(value)


class TaskFunction:
    """A function (plain or async) whose calls run as tasks in one pool."""

    def __init__(self, fn: Callable, pool: Pool) -> None:
        self.fn = fn
        self.pool = pool

    def __get__(self, obj: Any, owner: type | None = None) -> "TaskFunction":
        return self if obj is None else TaskFunction(types.MethodType(self.fn, obj), self.pool)

    def __call__(self, *args: Any, **kwargs: Any) -> TaskHandle:
        handle = TaskHandle(self.fn, args, kwargs, self.pool)
        if _held.get() is self.pool:
            # Called by the task holding a slot: queueing for a second one could deadlock.
            handle._start(counted=False)
        else:
            self.pool.waiting.append(handle)
            self.pool._pump()
        return handle

    def inline(self, *args: Any, **kwargs: Any) -> Any:
        return drain(self.fn(*args, **kwargs))


class TaskRunner:
    """Owns pools and their tasks: declare pools with pool(), mark long work with task()."""

    def __init__(self) -> None:
        self.pools: list[Pool] = []

    def pool(self, name: str, *, limit: int) -> Pool:
        pool = Pool(name, limit)
        self.pools.append(pool)
        return pool

    def task(self, *, pool: Pool) -> Any:
        """Mark a function (plain, generator or async) to run as a task in `pool` when called."""
        return lambda fn: TaskFunction(fn, pool)

    def run(self, pool: Pool, fn: Callable, /, *args: Any, **kwargs: Any) -> TaskHandle:
        """Run an undecorated function as a task in `pool`."""
        return self.task(pool=pool)(fn)(*args, **kwargs)

    def all_tasks(self) -> list[TaskHandle]:
        return [h for pool in self.pools for h in (*pool.running, *pool.waiting)]

    async def shutdown(self, timeout: float = 10.0) -> None:
        """Cancel every task and wait up to `timeout` seconds for running threads to end."""
        handles = self.all_tasks()
        for handle in handles:
            handle.cancel()
        pending = [h for h in handles if not h.done()]
        if pending:
            await asyncio.wait(pending, timeout=timeout)
