"""Per-device atomic command execution for Atmeex entities."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, replace
import logging
import math
import time
from typing import Any

from homeassistant.exceptions import HomeAssistantError

from .api import ApiError, AtmeexProtocolError
from .const import DOMAIN
from .helpers import normalize_device_id

_LOGGER = logging.getLogger(__name__)

CommandCoroutineFactory = Callable[[], Awaitable[None]]
RecoveryRefresh = Callable[[int | str], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class PendingCommand:
    """Newest optimistic value for one state field."""

    value: Any
    generation: int
    expires_at: float


class AtmeexCommandExecutor:
    """Serialize complete logical commands per canonical device ID."""

    def __init__(
        self,
        refresh_device: RecoveryRefresh,
        *,
        pending_ttl: float = 10.0,
        on_change: Callable[[], None] | None = None,
    ) -> None:
        self._refresh_device = refresh_device
        self._pending_ttl = pending_ttl
        self._on_change = on_change
        self._generation = 0
        # One lock per device, kept for the entry's lifetime (also after
        # remove_device): dropping a lock another task may still be waiting on
        # would let two commands for one device run at once.
        self._locks: dict[str, asyncio.Lock] = {}
        self._lock_users: dict[str, int] = {}
        # Values are installed before lock acquisition. Per-field stacks let a
        # cancelled newer waiter reveal a still-live owner generation.
        self._pending: dict[str, dict[str, list[PendingCommand]]] = {}
        self._executed_generations: set[int] = set()
        self._confirmation_ready_generations: set[int] = set()
        # Generation whose operation currently holds each device lock.
        self._running: dict[str, int] = {}
        # Devices whose stored cloud targets may be stale: a write failed
        # part-way, or a write succeeded but was never confirmed.
        self._untrusted_targets: set[str] = set()

    def _notify(self) -> None:
        """Ask entities to re-render so optimistic values show (or revert) now."""
        if self._on_change is None:
            return
        try:
            self._on_change()
        except Exception:  # noqa: BLE001 - a UI refresh must never fail a command
            _LOGGER.debug("Atmeex pending-state notification failed", exc_info=True)

    @staticmethod
    def _device_key(device_id: int | str) -> str:
        return normalize_device_id(device_id)

    def _next_generation(self) -> int:
        self._generation += 1
        return self._generation

    def lock_for(self, device_id: int | str) -> asyncio.Lock:
        """Return the per-device command lock (for work that must not overlap)."""
        return self._locks.setdefault(self._device_key(device_id), asyncio.Lock())

    def _retain_lock(self, key: str) -> asyncio.Lock:
        lock = self._locks.setdefault(key, asyncio.Lock())
        self._lock_users[key] = self._lock_users.get(key, 0) + 1
        return lock

    def _release_lock(self, key: str) -> None:
        remaining = self._lock_users[key] - 1
        if remaining:
            self._lock_users[key] = remaining
        else:
            self._lock_users.pop(key, None)

    def _install_pending(
        self,
        device_id: int | str,
        generation: int,
        values: Mapping[str, Any],
        *,
        expires_at: float = math.inf,
    ) -> None:
        """Install optimistic values; by default they never expire.

        A command's values must outlive its queue wait, its write and its
        confirmation, however slow the cloud is: async_execute starts the TTL
        only when the command finishes (_start_expiry).
        """
        key = self._device_key(device_id)
        fields = self._pending.setdefault(key, {})
        for attribute, value in values.items():
            fields.setdefault(attribute, []).append(
                PendingCommand(
                    value=deepcopy(value),
                    generation=generation,
                    expires_at=expires_at,
                )
            )
        if not fields:
            self._pending.pop(key, None)

    def _start_expiry(self, device_id: int | str, generation: int) -> None:
        """Start the TTL of one generation's values (no-op once cleared)."""
        fields = self._pending.get(self._device_key(device_id), {})
        expires_at = time.monotonic() + self._pending_ttl
        for stack in fields.values():
            stack[:] = [
                replace(item, expires_at=expires_at)
                if item.generation == generation
                else item
                for item in stack
            ]

    def _generation_is_referenced(self, generation: int) -> bool:
        return any(
            item.generation == generation
            for device_fields in self._pending.values()
            for stack in device_fields.values()
            for item in stack
        )

    def _discard_generation_if_unreferenced(self, generation: int) -> None:
        if self._generation_is_referenced(generation):
            return
        self._executed_generations.discard(generation)
        self._confirmation_ready_generations.discard(generation)

    def _clear_generation(self, device_id: int | str, generation: int) -> None:
        key = self._device_key(device_id)
        fields = self._pending.get(key)
        if fields is not None:
            for attribute, stack in tuple(fields.items()):
                stack[:] = [item for item in stack if item.generation != generation]
                if not stack:
                    fields.pop(attribute)
            if not fields:
                self._pending.pop(key, None)
        self._executed_generations.discard(generation)
        self._confirmation_ready_generations.discard(generation)

    def _purge_expired(self, device_id: int | str | None = None) -> None:
        if device_id is None:
            keys = tuple(self._pending)
        else:
            keys = (self._device_key(device_id),)
        now = time.monotonic()
        expired: list[tuple[str, int]] = []
        for key in keys:
            fields = self._pending.get(key, {})
            expired.extend(
                (key, item.generation)
                for stack in fields.values()
                for item in stack
                if now >= item.expires_at
            )
        for key, generation in set(expired):
            self._clear_generation(key, generation)

    def _live_stack(
        self,
        device_id: int | str,
        attribute: str,
    ) -> list[PendingCommand]:
        key = self._device_key(device_id)
        self._purge_expired(key)
        return self._pending.get(key, {}).get(attribute, [])

    def get_pending(
        self,
        device_id: int | str,
        attribute: str,
    ) -> PendingCommand | None:
        """Return a non-expired pending value for compatibility and tests."""
        stack = self._live_stack(device_id, attribute)
        if not stack:
            return None
        pending = stack[-1]
        return PendingCommand(
            value=deepcopy(pending.value),
            generation=pending.generation,
            expires_at=pending.expires_at,
        )

    def targets_untrusted(self, device_id: int | str) -> bool:
        """Return whether the device's stored targets may be stale."""
        return self._device_key(device_id) in self._untrusted_targets

    def is_busy(self, device_id: int | str) -> bool:
        """True while a command for the device is queued, running, or awaiting confirmation."""
        key = self._device_key(device_id)
        return bool(self._lock_users.get(key)) or self.has_pending(device_id)

    def has_pending(self, device_id: int | str) -> bool:
        """Return whether any unexpired command value exists for the device."""
        key = self._device_key(device_id)
        self._purge_expired(key)
        return bool(self._pending.get(key))

    def settled_value(
        self,
        device_id: int | str,
        attribute: str,
        confirmed: Any,
    ) -> Any:
        """Return the value a write should be compared against right now.

        While an operation holds the device lock this ignores that command's
        own pending value and anything queued after it, but still counts older
        writes that succeeded without confirmation yet. Outside an operation
        it is the newest pending value, else the confirmed one.
        """
        key = self._device_key(device_id)
        running = self._running.get(key)
        older = [
            item
            for item in self._live_stack(key, attribute)
            if running is None or item.generation < running
        ]
        return deepcopy(older[-1].value) if older else confirmed

    def confirm(
        self,
        device_id: int | str,
        attribute: str,
        confirmed: Any,
    ) -> bool:
        """Retire only confirmation-safe matching generations."""
        key = self._device_key(device_id)
        stack = self._live_stack(key, attribute)
        if not stack:
            return True
        fields = self._pending[key]
        matching_ready = [
            item.generation
            for item in stack
            if item.generation in self._confirmation_ready_generations
            and item.value == confirmed
        ]
        if not matching_ready:
            return False

        # A successful refresh for N reflects writes serialized before N, but
        # must never retire a newer generation that was merely queued.
        cutoff = max(matching_ready)
        retired = {item.generation for item in stack if item.generation <= cutoff}
        stack[:] = [item for item in stack if item.generation > cutoff]
        if not stack:
            fields.pop(attribute, None)
        if not fields:
            self._pending.pop(key, None)
        for generation in retired:
            self._discard_generation_if_unreferenced(generation)
        return not stack

    def allow_recovery_confirmation(self, device_id: int | str) -> None:
        """Allow an authoritative recovery to confirm completed writes."""
        key = self._device_key(device_id)
        self._purge_expired(key)
        fields = self._pending.get(key, {})
        self._confirmation_ready_generations.update(
            item.generation
            for stack in fields.values()
            for item in stack
            if item.generation in self._executed_generations
        )

    def value_with_pending(
        self,
        device_id: int | str,
        attribute: str,
        confirmed: Any,
    ) -> Any:
        """Return the newest pending value until confirmation or expiry."""
        if self.confirm(device_id, attribute, confirmed):
            return confirmed
        pending = self.get_pending(device_id, attribute)
        return confirmed if pending is None else pending.value

    def remove_device(self, device_id: int | str) -> None:
        """Forget one device's pending values and target trust.

        The lock stays: a command still running or queued for the device keeps
        serializing against any command that arrives later.
        """
        key = self._device_key(device_id)
        self._untrusted_targets.discard(key)
        fields = self._pending.pop(key, {})
        generations = {
            item.generation for stack in fields.values() for item in stack
        }
        self._executed_generations.difference_update(generations)
        self._confirmation_ready_generations.difference_update(generations)

    async def _recover_after_write_failure(self, device_id: int | str) -> None:
        try:
            await self._refresh_device(device_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Reconciliation is best effort and must not replace the original
            # command failure or cancellation with an unrelated refresh bug.
            return

    async def async_execute(
        self,
        device_id: int | str,
        operation: CommandCoroutineFactory,
        *,
        pending: Mapping[str, Any],
        translation_key: str,
        translation_placeholders: Mapping[str, str] | None = None,
    ) -> bool:
        """Execute one logical operation and confirmation under one lock."""
        key = self._device_key(device_id)
        generation = self._next_generation()
        self._install_pending(key, generation, pending)
        # Show the optimistic value now, not after the PUT + confirmation GET.
        self._notify()
        lock = self._retain_lock(key)

        try:
            try:
                async with lock:
                    self._running[key] = generation
                    try:
                        # The factory is intentionally invoked only after the
                        # per-device lock has been acquired.
                        await operation()
                    except ApiError as err:
                        # Never log raw transport messages, URLs or response bodies.
                        detail = ""
                        if isinstance(err, AtmeexProtocolError) and err.heater_rejection:
                            detail = f" u_temp_room={err.heater_rejection}"
                        _LOGGER.warning(
                            "Atmeex write failed: operation=%s error=%s status=%s cause=%s%s",
                            err.operation,
                            type(err).__name__,
                            err.status,
                            type(err.__cause__).__name__ if err.__cause__ else "-",
                            detail,
                        )
                        try:
                            await self._recover_after_write_failure(device_id)
                        finally:
                            self._clear_generation(key, generation)
                        raise HomeAssistantError(
                            translation_domain=DOMAIN,
                            translation_key=translation_key,
                            translation_placeholders=dict(
                                translation_placeholders or {}
                            ),
                        ) from err
                    except asyncio.CancelledError:
                        try:
                            await self._recover_after_write_failure(device_id)
                        finally:
                            self._clear_generation(key, generation)
                        raise
                    except Exception:
                        try:
                            await self._recover_after_write_failure(device_id)
                        finally:
                            self._clear_generation(key, generation)
                        raise
                    finally:
                        self._running.pop(key, None)
                        # Until a confirmation refresh succeeds, the stored
                        # targets may not reflect this write (or a part-way
                        # failure of it).
                        self._untrusted_targets.add(key)

                    if self._generation_is_referenced(generation):
                        self._executed_generations.add(generation)
                    try:
                        await self._refresh_device(device_id)
                    except (ApiError, asyncio.TimeoutError):
                        # The remote write succeeded. A failed confirmation is
                        # not a failed command, and its optimistic value stays.
                        return False
                    except asyncio.CancelledError:
                        try:
                            await self._recover_after_write_failure(device_id)
                        finally:
                            self._clear_generation(key, generation)
                        raise
                    else:
                        self._untrusted_targets.discard(key)
                        if self._generation_is_referenced(generation):
                            self._confirmation_ready_generations.add(generation)
                        return True
            except asyncio.CancelledError:
                # Also handles cancellation while waiting for the lock.
                self._clear_generation(key, generation)
                raise
        finally:
            # The TTL counts from the end of the command, not from queueing.
            self._start_expiry(key, generation)
            self._release_lock(key)
            # Success, failure or cancellation may have retired pending values.
            self._notify()
