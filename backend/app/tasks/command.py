"""Run an external program from a task: parsed progress, output tail, cancel and timeout."""

import os
import re
import subprocess
import threading
from collections import deque
from collections.abc import Callable, Generator
from dataclasses import dataclass
from typing import IO, Any

from app.tasks.runner import TaskCancelled, current_task

# Progress bars redraw with \r or backspaces instead of printing new lines.
_BREAKS = re.compile(rb"[\n\r\x08]")


@dataclass
class CommandResult:
    returncode: int
    tail: list[str]  # last 20 output lines


def _pieces(fd: int) -> Generator[str]:
    pending = b""
    while chunk := os.read(fd, 4096):
        *complete, pending = _BREAKS.split(pending + chunk)
        yield from (piece.decode(errors="replace") for piece in complete if piece)
    if pending:
        yield pending.decode(errors="replace")


def run_command(
    argv: list[str],
    parser: Callable[[str], Any] | None = None,
    *,
    timeout: float | None = None,
    stderr: IO[bytes] | int = subprocess.STDOUT,
) -> Generator[Any, None, CommandResult]:
    """Run argv, yielding what `parser` makes of each output piece (None is dropped).

    stderr is merged into stdout unless a file is given for it. Raises TaskCancelled
    if the surrounding task was cancelled and subprocess.TimeoutExpired after
    `timeout` seconds.
    """
    task = current_task()
    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=stderr)
    assert proc.stdout is not None
    timed_out = threading.Event()

    def expire() -> None:
        if proc.poll() is None:
            timed_out.set()
            proc.kill()

    timer = None if timeout is None else threading.Timer(timeout, expire)
    tail: deque[str] = deque(maxlen=20)
    try:
        if timer is not None:
            timer.start()
        if task is not None:
            task.on_cancel(proc.kill)
        for piece in _pieces(proc.stdout.fileno()):
            tail.append(piece)
            if parser is not None and (value := parser(piece)) is not None:
                yield value
        returncode = proc.wait()
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        if timer is not None:
            timer.cancel()
        proc.stdout.close()
    if task is not None and task.cancel_requested:
        raise TaskCancelled
    if timeout is not None and timed_out.is_set():
        raise subprocess.TimeoutExpired(argv, timeout)
    return CommandResult(returncode, list(tail))
