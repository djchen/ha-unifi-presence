"""DataUpdateCoordinator for UniFi Presence."""

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

import aiohttp
import aiounifi
from aiounifi.models.message import Message
from aiounifi.models.site import Site
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    CONF_AWAY_SECONDS,
    CONF_FALLBACK_POLL_INTERVAL,
    CONF_TRACKED_DEVICES,
    DEFAULT_AWAY_SECONDS,
    DEFAULT_FALLBACK_POLL_INTERVAL,
    DOMAIN,
)
from .helpers import (
    UNIFI_AUTH_EXCEPTIONS,
    UNIFI_COMMUNICATION_EXCEPTIONS,
    ControllerConnectionParams,
    async_close_controller,
    async_fetch_all_clients,
    async_fetch_site_snapshot,
    async_refresh_client_stores,
    config_entry_site_id,
    create_controller_for_params,
    normalize_mac,
    normalize_macs,
    resolve_client_display_name,
)

if TYPE_CHECKING:
    from aiounifi.controller import Controller

    from .websocket import UnifiPresenceWebsocket

_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class TrackedClientState:
    """Unified runtime state for a tracked UniFi client."""

    is_home: bool
    name: str
    last_seen_ts: int | None
    expiry_ts: int | None


type UnifiPresenceData = dict[str, tuple[bool, str]]


class UnifiPresenceCoordinator(DataUpdateCoordinator[UnifiPresenceData]):
    """Coordinator for UniFi client presence via WebSocket + fallback poll."""

    config_entry: ConfigEntry
    _client_states: dict[str, TrackedClientState]
    _cancel_heartbeat_check: CALLBACK_TYPE | None
    _scheduled_heartbeat_ts: int | None

    def __init__(self, hass: HomeAssistant, config_entry: ConfigEntry) -> None:
        """Initialize the coordinator."""
        self._controller: Controller | None = None
        self._client_store_lock = asyncio.Lock()
        self.websocket: UnifiPresenceWebsocket | None = None
        self._rest_unreachable = False

        self._tracked_macs = normalize_macs(config_entry.options.get(CONF_TRACKED_DEVICES, []))
        self._tracked_set: frozenset[str] = frozenset(self._tracked_macs)
        self._away_seconds: int = config_entry.options.get(CONF_AWAY_SECONDS, DEFAULT_AWAY_SECONDS)
        self._client_states = {}
        self._cancel_heartbeat_check = None
        self._scheduled_heartbeat_ts = None
        self._stopping = False
        self._shutdown_task: asyncio.Task[None] | None = None

        fallback_interval = config_entry.options.get(CONF_FALLBACK_POLL_INTERVAL, DEFAULT_FALLBACK_POLL_INTERVAL)

        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=fallback_interval),
            config_entry=config_entry,
            # Suppress entity writes when the snapshot is identical to the
            # previous one.  State transitions come from WebSocket pushes and
            # heartbeat expiry; the fallback poll only needs to write when
            # something actually changed.
            always_update=False,
        )

    @property
    def tracked_devices(self) -> tuple[str, ...]:
        """Return the tuple of tracked MAC addresses."""
        return self._tracked_macs

    @property
    def site_id(self) -> str:
        """Return the config entry site identifier used for tracker IDs."""
        return config_entry_site_id(self.config_entry)

    @property
    def away_seconds(self) -> int:
        """Return the away threshold in seconds."""
        return self._away_seconds

    @property
    def controller(self) -> Controller | None:
        """Return the cached controller, if available."""
        return self._controller

    @callback
    def async_set_connection_error(self, error: Exception | None) -> None:
        """Record the result of a required request, excluding permission and login failures."""
        self._rest_unreachable = isinstance(error, (TimeoutError, aiohttp.ClientError, aiounifi.RequestError))
        self.async_sync_connection_issue()

    @callback
    def async_sync_connection_issue(self) -> None:
        """Show a controller warning only while neither connection works."""
        entry = self.config_entry
        issue_id = f"controller_unreachable_{entry.entry_id}"
        if self._stopping or not self._rest_unreachable or (self.websocket is not None and self.websocket.available):
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            config_entry_id=entry.entry_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="controller_unreachable",
            translation_placeholders={"title": entry.title, "host": entry.data[CONF_HOST]},
        )

    @callback
    def _clear_heartbeat_check(self, *_: object) -> None:
        """Cancel pending local heartbeat expiry callbacks."""
        if self._cancel_heartbeat_check is not None:
            self._cancel_heartbeat_check()
            self._cancel_heartbeat_check = None
        self._scheduled_heartbeat_ts = None

    async def async_shutdown(self) -> None:
        """Join shared cleanup without letting a cancelled waiter interrupt it."""
        if self._shutdown_task is None:
            self._stopping = True
            self.update_interval = None
            self._clear_heartbeat_check()
            self._shutdown_task = self.hass.async_create_task(
                self._async_shutdown_runtime(), name="unifi_presence_shutdown"
            )

        await asyncio.shield(self._shutdown_task)

    async def _async_shutdown_runtime(self) -> None:
        """Stop producers, drain store operations, then release their controller."""
        await super().async_shutdown()
        if self.websocket is not None:
            # Failed setup has no socket and keeps its warning across retries.
            self.async_set_connection_error(None)
            await self.websocket.stop_and_wait()

        async with self._client_store_lock:
            await self._async_close_runtime_controller()
            self._client_states.clear()

    @callback
    def async_update_listeners(self) -> None:
        """Do not publish outstanding refresh results after shutdown begins."""
        if not self._stopping:
            super().async_update_listeners()

    def _raise_if_stopping(self) -> None:
        """Discard stopped work without cancelling its caller task."""
        if self._stopping:
            raise asyncio.CancelledError

    async def async_fetch_identity_sites(self) -> tuple[Site, ...]:
        """Verify identity using the authenticated controller under its lifetime lock."""
        self._raise_if_stopping()
        if self.hass.is_stopping:
            raise asyncio.CancelledError
        async with self._client_store_lock:
            self._raise_if_stopping()
            if self.hass.is_stopping:
                raise asyncio.CancelledError
            assert self._controller is not None
            sites = await async_fetch_site_snapshot(self._controller)
            self._raise_if_stopping()
            if self.hass.is_stopping:
                raise asyncio.CancelledError
            return sites

    async def _async_close_runtime_controller(self) -> None:
        """Release the current controller session without stopping heartbeat tracking."""
        controller = self._controller
        self._controller = None
        if controller is not None:
            await async_close_controller(controller)

    @property
    def heartbeat_expiry_count(self) -> int:
        """Return the number of tracked heartbeat expiries."""
        return sum(1 for state in self._client_states.values() if state.expiry_ts is not None)

    @callback
    def _set_last_seen(self, mac: str, last_seen: int | float) -> int:
        """Store the newest known last_seen for a client and return it.

        Only stores the value when it is newer than any previously recorded
        timestamp. This ensures a stale fallback-poll value cannot overwrite a
        more recent WebSocket observation.
        """
        normalized = int(last_seen)
        existing = self._client_states.get(mac)
        if existing is not None and existing.last_seen_ts is not None and existing.last_seen_ts >= normalized:
            return existing.last_seen_ts

        if existing is None:
            self._client_states[mac] = TrackedClientState(
                is_home=False,
                name=mac,
                last_seen_ts=normalized,
                expiry_ts=None,
            )
        else:
            existing.last_seen_ts = normalized

        return normalized

    @callback
    def _get_known_last_seen(self, mac: str) -> int | None:
        """Return the newest known last_seen for a client."""
        state = self._client_states.get(mac)
        return state.last_seen_ts if state is not None else None

    @callback
    def _reschedule_heartbeat_check(self) -> None:
        """Schedule the next heartbeat check at the earliest pending expiry.

        By scheduling a point-in-time callback the event loop is woken
        precisely when the first device should transition to ``not_home``,
        avoiding unnecessary periodic polling.
        """
        if self._stopping:
            return

        earliest: int | None = None
        for state in self._client_states.values():
            expiry_ts = state.expiry_ts
            if expiry_ts is None:
                continue
            if earliest is None or expiry_ts < earliest:
                earliest = expiry_ts

        if earliest is None:
            if self._cancel_heartbeat_check is not None:
                self._cancel_heartbeat_check()
                self._cancel_heartbeat_check = None
            self._scheduled_heartbeat_ts = None
            return

        if self._scheduled_heartbeat_ts == earliest and self._cancel_heartbeat_check is not None:
            return

        if self._cancel_heartbeat_check is not None:
            self._cancel_heartbeat_check()

        self._scheduled_heartbeat_ts = earliest
        self._cancel_heartbeat_check = async_track_point_in_utc_time(
            self.hass,
            self._async_check_heartbeat_expiry,
            dt_util.utc_from_timestamp(earliest),
        )

    @callback
    def _compute_presence_from_last_seen(self, last_seen: int | float) -> tuple[bool, int | None]:
        """Return current presence and optional expiry from a last_seen timestamp."""
        normalized_last_seen = int(last_seen)
        now_ts = int(dt_util.utcnow().timestamp())
        expiry_ts = normalized_last_seen + self._away_seconds
        if now_ts >= expiry_ts:
            return False, None

        return True, expiry_ts

    @callback
    def _apply_presence_observation(
        self,
        mac: str,
        *,
        last_seen: int | float | None,
    ) -> tuple[bool, int | None, int | None]:
        """Apply an observed presence update and maintain heartbeat expiry.

        Args:
            mac: Normalized MAC address of the client.
            last_seen: Unix timestamp from a WebSocket message or REST poll,
                or ``None`` when no fresh timestamp is available (offline
                client during a poll).

        Returns:
            Presence, effective last_seen, and optional expiry timestamp.
        """
        effective_last_seen = (
            self._set_last_seen(mac, last_seen) if last_seen is not None else self._get_known_last_seen(mac)
        )
        if effective_last_seen is None:
            return False, None, None

        is_home, expiry_ts = self._compute_presence_from_last_seen(effective_last_seen)
        return is_home, effective_last_seen, expiry_ts if is_home else None

    @callback
    def _update_single_device_state(
        self,
        mac: str,
        *,
        is_home: bool,
        name: str,
        last_seen_ts: int | None,
        expiry_ts: int | None,
    ) -> None:
        """Publish a single-device state update when state or metadata changes."""
        previous = self._client_states.get(mac)
        recovered = not self.last_update_success
        updated_state = TrackedClientState(
            is_home=is_home,
            name=name,
            last_seen_ts=last_seen_ts,
            expiry_ts=expiry_ts,
        )
        public_value = (is_home, name)
        public_changed = self.data is None or self.data.get(mac) != public_value
        self._client_states[mac] = updated_state
        if public_changed:
            self.data = {**(self.data or {}), mac: public_value}
        self.last_update_success = True
        if not public_changed and not recovered:
            return

        _LOGGER.debug(
            "Device %s (%s) %s: %s",
            name,
            mac,
            "initial state" if previous is None else "state changed",
            "home" if is_home else "away",
        )

        self.async_update_listeners()

    @callback
    def _publish_local_state_change(self) -> None:
        """Publish local state changes without altering refresh success bookkeeping.

        Unlike ``async_set_updated_data()``, this does not reset the refresh
        timer or flip ``last_update_success`` to ``True``. That distinction
        matters for heartbeat-only transitions: a device going ``not_home``
        due to expiry should not look like a successful REST poll.
        """
        self.data = {mac: (state.is_home, state.name) for mac, state in self._client_states.items()}
        self.async_update_listeners()

    @callback
    def _async_check_heartbeat_expiry(self, *_: datetime) -> None:
        """Expire tracked clients whose away deadline has elapsed."""
        if self._stopping:
            return

        self._clear_heartbeat_check()
        if not self._client_states:
            return

        now_ts = int(dt_util.utcnow().timestamp())
        changed_macs: list[str] = []

        for mac, state in self._client_states.items():
            expiry_ts = state.expiry_ts
            if expiry_ts is None or now_ts < expiry_ts:
                continue

            if state.last_seen_ts is not None:
                is_home, refreshed_expiry_ts = self._compute_presence_from_last_seen(state.last_seen_ts)
                if is_home and refreshed_expiry_ts is not None:
                    state.expiry_ts = refreshed_expiry_ts
                    continue

            state.expiry_ts = None
            if state.is_home:
                state.is_home = False
                changed_macs.append(mac)

        if not changed_macs:
            self._reschedule_heartbeat_check()
            return

        self._publish_local_state_change()
        self._reschedule_heartbeat_check()

    async def _ensure_controller(self) -> Controller:
        """Create or re-authenticate the controller connection."""
        self._raise_if_stopping()
        if self._controller is not None:
            return self._controller

        data = self.config_entry.data
        controller = await create_controller_for_params(
            self.hass,
            ControllerConnectionParams.from_mapping(data),
            unique_id=self.config_entry.unique_id,
            resolve_legacy_site=True,
        )
        if self._stopping:
            await async_close_controller(controller)
            raise asyncio.CancelledError

        self._controller = controller
        return controller

    def process_message(self, message: Message) -> None:
        """Handle a sta:sync WebSocket message for a tracked client."""
        if self._stopping:
            return

        raw: object = message.data
        if not isinstance(raw, dict):
            return

        mac_raw = raw.get("mac")
        if not isinstance(mac_raw, str):
            return

        mac = normalize_mac(mac_raw)
        if mac not in self._tracked_set:
            return

        last_seen_raw = raw.get("last_seen")
        if last_seen_raw is None:
            last_seen: int | float | None = None
        elif isinstance(last_seen_raw, bool) or not isinstance(last_seen_raw, (int, float)):
            return
        else:
            last_seen = last_seen_raw

        previous_state = self._client_states.get(mac)
        name_raw = raw.get("name")
        hostname_raw = raw.get("hostname")
        name = resolve_client_display_name(
            mac,
            previous_name=previous_state.name if previous_state is not None else None,
            websocket_name=name_raw if isinstance(name_raw, str) else None,
            websocket_hostname=hostname_raw if isinstance(hostname_raw, str) else None,
        )

        is_home, effective_last_seen, expiry_ts = self._apply_presence_observation(mac, last_seen=last_seen)
        self._update_single_device_state(
            mac,
            is_home=is_home,
            name=name,
            last_seen_ts=effective_last_seen,
            expiry_ts=expiry_ts,
        )
        self._reschedule_heartbeat_check()

    async def _async_refresh_with_reauth(self) -> Controller:
        """Refresh stores with one auth retry; caller must hold the store lock."""
        reauth_attempted = False

        for _attempt in range(2):
            try:
                controller = await self._ensure_controller()
                await async_refresh_client_stores(
                    controller,
                    require_active_refresh=True,
                )
            except UNIFI_AUTH_EXCEPTIONS as err:
                self._raise_if_stopping()
                if reauth_attempted:
                    self.async_set_connection_error(None)
                    raise ConfigEntryAuthFailed(
                        translation_domain=DOMAIN,
                        translation_key="credentials_rejected",
                    ) from err

                _LOGGER.info("UniFi session expired, re-authenticating")
                await self._async_close_runtime_controller()
                reauth_attempted = True
                continue
            except UNIFI_COMMUNICATION_EXCEPTIONS as err:
                self._raise_if_stopping()
                self.async_set_connection_error(err)
                raise UpdateFailed(
                    translation_domain=DOMAIN,
                    translation_key="cannot_connect",
                    translation_placeholders={"host": self.config_entry.data[CONF_HOST]},
                ) from err

            self._raise_if_stopping()
            if self.websocket is not None:
                self.async_set_connection_error(None)
                if reauth_attempted:
                    self.websocket.restart_with_current_controller()

            return controller

        raise RuntimeError("Unreachable reauthentication state")

    async def async_fetch_available_clients(self) -> dict[str, str] | None:
        """Discover using the current runtime controller, or signal flow fallback."""
        if bool(self._stopping):
            return None
        async with self._client_store_lock:
            if self._stopping:
                return None
            # Reauthentication may replace the controller while discovery waits.
            controller = self._controller
            if controller is None:
                return None
            clients = await async_fetch_all_clients(controller)
            return None if self._stopping else clients

    async def _async_update_data(self) -> UnifiPresenceData:
        """Fallback REST poll — fetch data from the UniFi controller."""
        self._raise_if_stopping()
        async with self._client_store_lock:
            self._raise_if_stopping()

            controller = await self._async_refresh_with_reauth()
            self._raise_if_stopping()
            _LOGGER.debug("Fallback poll for tracked device(s)")

            new_states: dict[str, TrackedClientState] = {}

            for mac in self._tracked_macs:
                previous_state = self._client_states.get(mac)
                previous_name = previous_state.name if previous_state is not None else None
                client = controller.clients.get(mac)
                if client is not None:
                    last_seen = client.last_seen or None
                    name = resolve_client_display_name(
                        mac,
                        current=client,
                        previous_name=previous_name,
                    )
                else:
                    last_seen = None
                    name = resolve_client_display_name(
                        mac,
                        historical=controller.clients_all.get(mac),
                        previous_name=previous_name,
                    )

                is_home, effective_last_seen, expiry_ts = self._apply_presence_observation(mac, last_seen=last_seen)
                new_states[mac] = TrackedClientState(
                    is_home=is_home,
                    name=name,
                    last_seen_ts=effective_last_seen,
                    expiry_ts=expiry_ts,
                )

            self._client_states = new_states
            self._reschedule_heartbeat_check()
            return {mac: (state.is_home, state.name) for mac, state in new_states.items()}
