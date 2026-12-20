"""Entry-owned runtime dependencies for the Atmeex Cloud integration."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import logging
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .api import AtmeexApi
    from .command_executor import AtmeexCommandExecutor, RecoveryRefresh
    from .coordinator import AtmeexCoordinator
    from .state_store import AtmeexStateStore
    from .websocket import WebSocketManager

_LOGGER = logging.getLogger(__name__)


@dataclass
class AtmeexRuntimeData:
    """Dependencies and background tasks owned by one config entry."""

    # Keep these optional throughout the compatibility migration. Production
    # setup supplies them, while platform tests still use lightweight fakes.
    api: AtmeexApi | None
    coordinator: AtmeexCoordinator | None
    refresh_device: RecoveryRefresh | None
    state_store: AtmeexStateStore | None = None
    command_executor: AtmeexCommandExecutor | None = None
    websocket_manager: WebSocketManager | None = None
    websocket_start_task: asyncio.Task[Any] | None = None
    websocket_message_task: asyncio.Task[None] | None = None
    stopping: bool = False
    tasks: set[asyncio.Task[Any]] = field(default_factory=set)
    refresh_tasks: dict[str, asyncio.Task[None]] = field(default_factory=dict)
    inventory_watchdog_task: asyncio.Task[None] | None = None
    websocket_resync_task: asyncio.Task[None] | None = None
    websocket_overflow_count: int = 0

    def __post_init__(self) -> None:
        if self.command_executor is None and self.refresh_device is not None:
            from .command_executor import AtmeexCommandExecutor

            self.command_executor = AtmeexCommandExecutor(self.refresh_device)

    def track_task(self, task: asyncio.Task[Any]) -> asyncio.Task[Any]:
        """Track one entry-owned task until it reaches a terminal state."""
        self.tasks.add(task)

        def task_done(done: asyncio.Task[Any]) -> None:
            self.tasks.discard(done)
            if done.cancelled():
                return
            error = done.exception()
            if error is not None:
                _LOGGER.warning(
                    "Atmeex background task failed: %s",
                    type(error).__name__,
                )

        task.add_done_callback(task_done)
        return task
