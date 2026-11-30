"""Haularr's task runner and its pools: how many tasks of each kind may run at once."""

from typing import NamedTuple

from app.settings import Settings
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


def apply_limits(settings: Settings) -> None:
    """Set the user-configurable pool limits; running tasks are never dropped."""
    pools.background.set_limit(settings.max_concurrent_background_tasks)
    pools.download.set_limit(settings.max_concurrent_download_jobs)
    pools.simple.set_limit(settings.max_concurrent_simple_tasks)
