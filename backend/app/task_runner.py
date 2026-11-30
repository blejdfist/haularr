"""Haularr's task runner and its pools: how many tasks of each kind may run at once."""

from typing import NamedTuple

from app.tasks import Pool, TaskRunner


class Pools(NamedTuple):
    # Heavy disk work
    background: Pool
    # File downloads
    download: Pool
    # Short, light tasks
    simple: Pool


runner = TaskRunner()
pools = Pools(
    background=runner.pool("background", limit=2),
    download=runner.pool("download", limit=3),
    simple=runner.pool("simple", limit=8),
)
