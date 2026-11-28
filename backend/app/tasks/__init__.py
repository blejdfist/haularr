"""Background tasks: declare pools on a TaskRunner, then mark long work with runner.task."""

from app.tasks.command import CommandResult, run_command
from app.tasks.runner import (
    Pool,
    TaskCancelled,
    TaskFunction,
    TaskHandle,
    TaskRunner,
    TaskState,
    current_task,
    drain,
)

__all__ = [
    "CommandResult",
    "Pool",
    "TaskCancelled",
    "TaskFunction",
    "TaskHandle",
    "TaskRunner",
    "TaskState",
    "current_task",
    "drain",
    "run_command",
]
