"""WebSocket lifecycle manager for UniFi Presence."""

import asyncio
import logging
import random
from collections.abc import Callable, Coroutine, Iterator
from contextlib import contextmanager, suppress
from datetime import timedelta
from typing import TYPE_CHECKING, Any, cast

import aiohttp
import aiounifi
from aiounifi.models.message import Message, MessageKey
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later

if TYPE_CHECKING:
    from aiounifi.controller import Controller

_LOGGER = logging.getLogger(__name__)

RETRY_TIMER = 15
RETRY_MAX = 300
RETRY_JITTER = 0.2
STALE_WEBSOCKET_INTERVAL = timedelta(minutes=5)


class UnifiPresenceWebsocket:
    """Manage the WebSocket connection to the UniFi controller."""

    def __init__(
        self,
        hass: HomeAssistant,
        get_api: Callable[[], Controller | None],
        on_message: Callable[[Message], None],
        on_availability_changed: CALLBACK_TYPE | None = None,
    ) -> None:
        """Initialize the WebSocket manager."""
        self.hass = hass
        self._get_api = get_api
        self._on_message = on_message
        self._on_availability_changed = on_availability_changed

        self.ws_task: asyncio.Task[None] | None = None
        self._cancel_retry: CALLBACK_TYPE | None = None
        self._cancel_watchdog: CALLBACK_TYPE | None = None
        self._reconnect_task: asyncio.Task[None] | None = None
        self._retiring_reconnect_tasks: set[asyncio.Task[None]] = set()
        self._unsub_messages: Callable[[], None] | None = None
        self.available = False
        self._stopped = False
        self._retry_delay = RETRY_TIMER

    @callback
    def _set_available(self, available: bool) -> None:
        """Report the first frame and loss of a live connection."""
        if self.available == available:
            return
        self.available = available
        if self._on_availability_changed is not None:
            self._on_availability_changed()

    @callback
    def start(self) -> None:
        """Start WebSocket connection."""
        self._stopped = False
        self._replace_message_subscription()
        self._start_websocket_runner()

    @callback
    def _clear_watchdog(self) -> None:
        """Cancel the active watchdog timer, if any."""
        if self._cancel_watchdog is not None:
            self._cancel_watchdog()
            self._cancel_watchdog = None

    @callback
    def _arm_watchdog(self) -> None:
        """Arm the stale-connection watchdog from now."""
        if self._stopped:
            return

        self._clear_watchdog()
        self._cancel_watchdog = async_call_later(
            self.hass,
            STALE_WEBSOCKET_INTERVAL.total_seconds(),
            self._handle_watchdog_expiry,
        )

    @callback
    def _replace_message_subscription(self) -> None:
        """Subscribe to controller messages, replacing any prior subscription."""
        self._clear_message_subscription()

        api = self._get_api()
        if api is None:
            return

        def _message_handler(message: Message) -> None:
            _LOGGER.debug("WebSocket message received")
            self._on_message(message)

        self._unsub_messages = api.messages.subscribe(_message_handler, MessageKey.CLIENT)

    @callback
    def _clear_message_subscription(self) -> None:
        """Clear any current controller message subscription."""
        if self._unsub_messages is not None:
            self._unsub_messages()
            self._unsub_messages = None

    @callback
    def stop(self, *_: object) -> None:
        """Stop WebSocket connection."""
        self._stopped = True
        self._set_available(False)

        self._clear_retry()
        self._clear_watchdog()

        self._clear_message_subscription()

        for task in (self.ws_task, self._reconnect_task, *self._retiring_reconnect_tasks):
            if task is not None:
                self._cancel_task(task)

    @staticmethod
    def _cancel_task(task: asyncio.Task[None]) -> None:
        """Request cancellation once, preserving cancellation cleanup awaits."""
        if not task.done() and not task.cancelling():
            task.cancel()

    async def stop_and_wait(self) -> None:
        """Stop WebSocket and await task completion."""
        self.stop()
        tasks = {
            task for task in (self.ws_task, self._reconnect_task, *self._retiring_reconnect_tasks) if task is not None
        }

        if tasks:
            await asyncio.wait(tasks)
            for task in tasks:
                with suppress(asyncio.CancelledError):
                    task.result()
        self.ws_task = None
        self._reconnect_task = None

    @callback
    def _start_websocket_runner(self) -> None:
        """Create the WebSocket runner task."""
        if self._stopped:
            return
        if self.ws_task is not None and not self.ws_task.done():
            return

        self.ws_task = self.hass.async_create_background_task(
            self._async_run_websocket(),
            name="unifi_presence_websocket",
        )

    async def _async_run_websocket(self) -> None:
        """Run the WebSocket connection."""
        api = self._get_api()
        if api is None:
            _LOGGER.warning("No controller available for WebSocket")
            return

        with self._patched_new_data_for_health(api):
            websocket_task = asyncio.create_task(api.start_websocket())
            self._arm_watchdog()

            try:
                await websocket_task
            except aiohttp.ClientConnectorError as err:
                _LOGGER.error("WebSocket connector failed: %s", err)
            except aiohttp.WSServerHandshakeError as err:
                _LOGGER.error("WebSocket handshake failed with status %s: %s", err.status, err)
            except aiounifi.WebsocketError:
                _LOGGER.error("WebSocket disconnected")
            except asyncio.CancelledError:
                self._cancel_task(websocket_task)
                with suppress(asyncio.CancelledError):
                    await websocket_task
                raise
            except Exception:
                _LOGGER.exception("Unexpected WebSocket error")
            finally:
                is_active_runner = self.ws_task is asyncio.current_task()
                if is_active_runner:
                    self.ws_task = None

        if not is_active_runner:
            return
        if self._stopped:
            return

        self._clear_watchdog()
        self._set_available(False)
        self._schedule_retry()

    @contextmanager
    def _patched_new_data_for_health(self, api: Controller) -> Iterator[None]:
        """Temporarily mark WebSocket health from any inbound frame."""
        # messages.subscribe() filters by MessageKey before calling subscribers.
        # The first frame may use any key, so wrap new_data inline and restore it
        # for every runner exit path.
        message_handler = api.messages
        original_new_data = cast(Any, message_handler).new_data

        def _handle_message(message: bytes) -> None:
            self._mark_connected()
            self._arm_watchdog()
            original_new_data(message)

        cast(Any, message_handler).new_data = _handle_message
        try:
            yield
        finally:
            cast(Any, message_handler).new_data = original_new_data

    @callback
    def _schedule_retry(self) -> None:
        """Schedule a reconnect with exponential backoff."""
        if self._stopped or self._cancel_retry is not None:
            return

        delay = max(1.0, self._retry_delay * random.uniform(1 - RETRY_JITTER, 1 + RETRY_JITTER))
        self._retry_delay = min(self._retry_delay * 2, RETRY_MAX)
        _LOGGER.info("Will try to reconnect to UniFi controller in %s seconds", delay)

        @callback
        def _run_retry(_now: object) -> None:
            self._cancel_retry = None
            self._schedule_reauth_and_restart()

        self._cancel_retry = async_call_later(self.hass, delay, _run_retry)

    @callback
    def _clear_retry(self) -> None:
        """Cancel any pending reconnect timer."""
        if self._cancel_retry is not None:
            self._cancel_retry()
            self._cancel_retry = None

    @callback
    def _mark_connected(self) -> None:
        """Mark the WebSocket as healthy after the first inbound frame."""
        if self._stopped or self.available:
            return

        self._set_available(True)
        self._retry_delay = RETRY_TIMER
        self._clear_retry()

    async def _async_restart_runner(self) -> None:
        """Cancel the current runner and start a replacement after it settles."""
        previous_task = self.ws_task
        if previous_task is not None:
            self._cancel_task(previous_task)
            with suppress(asyncio.CancelledError):
                # Cancelling a reconnect must not cancel runner cleanup again.
                await asyncio.shield(previous_task)
        if self._stopped:
            return

        self._clear_watchdog()
        self._replace_message_subscription()
        self._start_websocket_runner()

    @callback
    def _start_reconnect_task(self, coro_factory: Callable[[], Coroutine[Any, Any, None]]) -> None:
        """Replace any existing reconnect task with a new one."""
        if self._stopped:
            return
        if self._reconnect_task is not None:
            retiring = self._reconnect_task
            self._retiring_reconnect_tasks.add(retiring)
            retiring.add_done_callback(self._retiring_reconnect_tasks.discard)
            self._cancel_task(retiring)

        async def _run() -> None:
            await asyncio.sleep(0)
            current_task = asyncio.current_task()
            try:
                await coro_factory()
            finally:
                if self._reconnect_task is current_task:
                    self._reconnect_task = None

        self._reconnect_task = self.hass.async_create_background_task(_run(), name="unifi_presence_reconnect")

    @callback
    def restart_with_current_controller(self) -> None:
        """Restart the WebSocket using the already-authenticated controller."""
        if self._stopped:
            return

        self._clear_retry()
        self._set_available(False)

        self._start_reconnect_task(self._async_restart_runner)

    @callback
    def _schedule_reauth_and_restart(self) -> None:
        """Reauthenticate the controller and restart the WebSocket."""
        if self._stopped:
            return

        self._clear_retry()
        self._set_available(False)

        async def _do_reconnect() -> None:
            api = self._get_api()
            if api is None:
                _LOGGER.debug("No controller available, scheduling retry")
                self._schedule_retry()
                return

            try:
                async with asyncio.timeout(5):
                    await api.login()
            except (
                TimeoutError,
                aiounifi.AiounifiException,
                aiohttp.ClientError,
            ) as exc:
                _LOGGER.debug("Schedule reconnect to UniFi controller: %s", exc)
                self._schedule_retry()
            else:
                await self._async_restart_runner()

        self._start_reconnect_task(_do_reconnect)

    @callback
    def _handle_watchdog_expiry(self, _now: object) -> None:
        """Reconnect when the WebSocket goes stale or never produces traffic."""
        self._cancel_watchdog = None
        if self._stopped:
            return

        if self.ws_task is None or self.ws_task.done():
            _LOGGER.warning("WebSocket task ended unexpectedly, reconnecting")
            self._schedule_reauth_and_restart()
            return

        if self.available:
            _LOGGER.warning("WebSocket stale, reconnecting")
            self._schedule_reauth_and_restart()
            return

        _LOGGER.warning("WebSocket never received a message since startup, reconnecting")
        self._schedule_reauth_and_restart()
