import asyncio
import subprocess
import sys
import time

import pytest
from app.task_runner import pools, runner
from app.tasks import drain, run_command


def py(script: str) -> list[str]:
    return [sys.executable, "-c", script]


def collect(gen):
    """Run a run_command generator: (yielded values, result)."""
    values = []
    while True:
        try:
            values.append(next(gen))
        except StopIteration as stop:
            return values, stop.value


def test_parser_values_and_exit_code():
    script = r"import sys; sys.stdout.write('10%\b\b\b20%\r30%\n'); sys.exit(3)"
    values, result = collect(run_command(py(script), lambda s: int(s.rstrip("%"))))
    assert values == [10, 20, 30]
    assert result.returncode == 3


def test_tail_is_last_20_lines():
    result = drain(run_command(py("for i in range(30): print(i)")))
    assert result.tail == [str(i) for i in range(10, 30)]


async def test_cancel_kills_silent_process():
    script = "import time; print('up', flush=True); time.sleep(60)"
    handle = runner.run(pools.simple, run_command, py(script), str)

    async def cancel(_):
        handle.cancel()

    # the task only ends once the process is gone
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(handle.watch(cancel, every=0.01), 5)


def test_timeout_kills():
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        collect(run_command(py("import time; time.sleep(60)"), timeout=0.5))
    assert time.monotonic() - started < 5
