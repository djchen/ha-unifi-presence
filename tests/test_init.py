"""Tests for the UniFi Presence integration setup and unload."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import aiounifi
import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_USERNAME, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.entity_component import async_update_entity
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry

from custom_components.unifi_presence import (
    PLATFORMS,
    async_setup_entry,
    async_unload_entry,
)
from custom_components.unifi_presence.const import (
    CONF_AWAY_SECONDS,
    CONF_FALLBACK_POLL_INTERVAL,
    CONF_SITE,
    CONF_TRACKED_DEVICES,
    DOMAIN,
)
from custom_components.unifi_presence.coordinator import UnifiPresenceCoordinator, UnifiPresenceData
from custom_components.unifi_presence.websocket import UnifiPresenceWebsocket

from .conftest import (
    MOCK_CONFIG_DATA,
    MOCK_OPTIONS,
    _assert_session_cleanup,
    _attach_mock_session,
    _get_tracked_device_options,
    _make_mock_client,
    add_mock_config_entry,
    make_mock_controller,
    make_reconfigure_input,
)
from .test_coordinator_shutdown import assert_stopped
from .websocket_helpers import block_websocket

PATCH_CREATE_CONTROLLER = "custom_components.unifi_presence.coordinator.create_controller_for_params"


def _make_config_entry(hass: HomeAssistant) -> MockConfigEntry:
    """Create and add a mock config entry."""
    return add_mock_config_entry(
        hass,
        title="UniFi Presence (192.168.1.1)",
        data=MOCK_CONFIG_DATA,
        unique_id="192.168.1.1_default",
        options=MOCK_OPTIONS,
    )


@pytest.fixture
async def loaded_entry(
    hass: HomeAssistant, enable_custom_integrations: None, mock_controller: MagicMock
) -> MockConfigEntry:
    """Set up an entry through Home Assistant's real integration lifecycle."""
    entry = _make_config_entry(hass)

    with patch(PATCH_CREATE_CONTROLLER, return_value=mock_controller):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    return entry


async def test_async_setup_entry(loaded_entry: MockConfigEntry, mock_controller: MagicMock) -> None:
    """Test that async_setup_entry creates coordinator, starts WS, and forwards platforms."""
    entry = loaded_entry
    assert entry.state is ConfigEntryState.LOADED
    assert isinstance(entry.runtime_data, UnifiPresenceCoordinator)
    assert isinstance(entry.runtime_data.websocket, UnifiPresenceWebsocket)
    assert entry.runtime_data.controller is mock_controller
    mock_controller.start_websocket.assert_awaited_once_with()


async def test_connection_issue_during_setup_retry(
    hass: HomeAssistant, enable_custom_integrations: None, mock_controller: MagicMock
) -> None:
    """A login timeout leaves one warning until the entry loads."""
    entry = _make_config_entry(hass)
    issue_id = f"controller_unreachable_{entry.entry_id}"
    registry = ir.async_get(hass)
    with patch(PATCH_CREATE_CONTROLLER, side_effect=TimeoutError):
        assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    issue = registry.async_get_issue(DOMAIN, issue_id)
    assert issue is not None
    assert issue.config_entry_id == entry.entry_id
    assert issue.severity is ir.IssueSeverity.WARNING
    assert issue.translation_key == "controller_unreachable"
    assert issue.translation_placeholders == {"title": entry.title, "host": entry.data[CONF_HOST]}

    with patch(PATCH_CREATE_CONTROLLER, return_value=mock_controller):
        assert await hass.config_entries.async_reload(entry.entry_id)
    assert registry.async_get_issue(DOMAIN, issue_id) is None


async def test_connection_issue_follows_poll_and_socket(
    hass: HomeAssistant, enable_custom_integrations: None, mock_controller: MagicMock
) -> None:
    """A live socket covers a failing poll until it drops; either connection can recover."""
    entry = _make_config_entry(hass)
    issue_id = f"controller_unreachable_{entry.entry_id}"
    registry = ir.async_get(hass)
    started = block_websocket(mock_controller)
    with patch(PATCH_CREATE_CONTROLLER, return_value=mock_controller):
        assert await hass.config_entries.async_setup(entry.entry_id)
    await asyncio.wait_for(started.wait(), timeout=1)
    coordinator = entry.runtime_data
    mock_controller.clients.update_mock.side_effect = aiounifi.NoPermission
    await coordinator.async_refresh()
    assert registry.async_get_issue(DOMAIN, issue_id) is None

    mock_controller.clients.update_mock.side_effect = aiounifi.RequestError
    await coordinator.async_refresh()
    assert registry.async_get_issue(DOMAIN, issue_id) is not None
    mock_controller.messages.new_data(b"frame")
    assert registry.async_get_issue(DOMAIN, issue_id) is None
    await coordinator.async_refresh()
    assert registry.async_get_issue(DOMAIN, issue_id) is None
    await coordinator.websocket.stop_and_wait()
    assert registry.async_get_issue(DOMAIN, issue_id) is not None

    mock_controller.clients.update_mock.side_effect = None
    await coordinator.async_refresh()
    assert registry.async_get_issue(DOMAIN, issue_id) is None
    mock_controller.clients.update_mock.side_effect = TimeoutError
    await coordinator.async_refresh()
    assert registry.async_get_issue(DOMAIN, issue_id) is not None
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert registry.async_get_issue(DOMAIN, issue_id) is None


@pytest.mark.parametrize("scheduled", [False, True])
async def test_unload_with_refresh_queued_behind_options_discovery(  # noqa: PLR0915 - Keep lifecycle ordering together.
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    loaded_entry: MockConfigEntry,
    mock_controller: MagicMock,
    scheduled: bool,
) -> None:
    """Queued refreshes must not recreate runtime resources after full entry unload."""
    coordinator = loaded_entry.runtime_data
    session = _attach_mock_session(mock_controller)
    mac = coordinator.tracked_devices[0]
    now = int(dt_util.utcnow().timestamp())
    mock_controller.clients[mac] = _make_mock_client(mac, name="Phone", last_seen=now)
    coordinator.process_message(MagicMock(data={"mac": mac, "name": "Phone", "last_seen": now}))
    previous_data = coordinator.data
    assert coordinator._cancel_heartbeat_check is not None
    entity_id = er.async_get(hass).async_get_entity_id("device_tracker", DOMAIN, f"{loaded_entry.unique_id}-{mac}")
    assert entity_id is not None

    discovery_started = asyncio.Event()
    release_discovery = asyncio.Event()
    refresh_started = asyncio.Event()
    stopping = asyncio.Event()
    update_data = coordinator._async_update_data
    cleanup_runtime = coordinator._async_shutdown_runtime

    async def discover() -> None:
        discovery_started.set()
        await release_discovery.wait()

    async def update() -> UnifiPresenceData:
        refresh_started.set()
        return await update_data()

    async def cleanup() -> None:
        stopping.set()
        await cleanup_runtime()

    async def refresh() -> None:
        if scheduled:
            # A fired interval is entry-owned background work, canceled on unload.
            coordinator._async_unsub_refresh()
            task = loaded_entry.async_create_background_task(
                hass, coordinator._handle_refresh_interval(), "queued scheduled refresh", eager_start=True
            )
            await task
        else:
            # This is the same path as homeassistant.update_entity, not an entry task.
            await async_update_entity(hass, entity_id)

    try:
        with (
            patch.object(mock_controller.clients, "update_mock", side_effect=discover),
            patch.object(coordinator, "_async_update_data", side_effect=update),
            patch.object(coordinator, "_async_shutdown_runtime", side_effect=cleanup),
            patch(PATCH_CREATE_CONTROLLER, return_value=mock_controller) as create_controller,
        ):
            async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
                options = tasks.create_task(coordinator.async_fetch_available_clients())
                await discovery_started.wait()
                queued_refresh = tasks.create_task(refresh())
                await refresh_started.wait()
                assert coordinator._client_store_lock.locked()

                unloading = hass.async_create_task(hass.config_entries.async_unload(loaded_entry.entry_id))
                await stopping.wait()
                assert coordinator._stopping
                assert not coordinator._shutdown_task.done()
                assert not unloading.done()
                session.detach.assert_not_called()
                release_discovery.set()
                await options
                await queued_refresh
                assert await unloading
                assert loaded_entry.state is ConfigEntryState.NOT_LOADED
                assert not hasattr(loaded_entry, "runtime_data")

            await hass.async_block_till_done()
            create_controller.assert_not_called()

        assert_stopped(coordinator)
        assert coordinator.data is previous_data
        assert coordinator.last_update_success is False
        assert isinstance(coordinator.last_exception, asyncio.CancelledError)
        await coordinator.async_shutdown()
        _assert_session_cleanup(session)
    finally:
        # Also clean up resources if a regression resurrects the stopped runtime.
        coordinator._clear_heartbeat_check()
        await coordinator._async_close_runtime_controller()


async def test_failed_platform_unload_keeps_real_runtime_active(
    hass: HomeAssistant, loaded_entry: MockConfigEntry, mock_controller: MagicMock
) -> None:
    """A failed unload preserves polling, heartbeat, WebSocket and session ownership."""
    coordinator = loaded_entry.runtime_data
    session = _attach_mock_session(mock_controller)
    coordinator.process_message(
        MagicMock(data={"mac": coordinator.tracked_devices[0], "last_seen": int(dt_util.utcnow().timestamp())})
    )
    heartbeat = coordinator._cancel_heartbeat_check
    poll = coordinator._unsub_refresh
    ws = coordinator.websocket
    with patch.object(hass.config_entries, "async_unload_platforms", return_value=False):
        assert not await async_unload_entry(hass, loaded_entry)
    assert not coordinator._stopping
    assert coordinator._shutdown_task is None
    assert coordinator.controller is mock_controller
    assert coordinator._cancel_heartbeat_check is heartbeat
    assert heartbeat is not None
    assert coordinator._unsub_refresh is poll
    assert poll is not None
    assert not ws._stopped
    session.detach.assert_not_called()


async def test_async_unload_entry_shuts_down_coordinator(hass: HomeAssistant) -> None:
    """Test direct unload stops websocket and releases coordinator resources."""
    entry = _make_config_entry(hass)
    websocket = MagicMock()
    websocket.stop_and_wait = AsyncMock()
    runtime_data = MagicMock(websocket=websocket)
    runtime_data.async_shutdown = AsyncMock()
    entry.runtime_data = runtime_data

    with patch.object(hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)):
        unloaded = await async_unload_entry(hass, entry)

    assert unloaded is True
    websocket.stop_and_wait.assert_not_awaited()
    runtime_data.async_shutdown.assert_awaited_once_with()


async def test_async_setup_entry_cleans_up_controller_when_platform_setup_fails(
    hass: HomeAssistant,
    mock_controller: MagicMock,
) -> None:
    """Test setup releases the controller if platform setup fails after refresh."""
    entry = _make_config_entry(hass)
    owned_session = _attach_mock_session(mock_controller)

    async def _first_refresh(coordinator: UnifiPresenceCoordinator) -> None:
        coordinator._controller = mock_controller

    with (
        patch.object(
            UnifiPresenceCoordinator,
            "async_config_entry_first_refresh",
            autospec=True,
            side_effect=_first_refresh,
        ),
        patch.object(hass.config_entries, "async_forward_entry_setups", AsyncMock(side_effect=RuntimeError("boom"))),
        pytest.raises(RuntimeError, match="boom"),
    ):
        await async_setup_entry(hass, entry)

    _assert_session_cleanup(owned_session)


@pytest.mark.parametrize("stage", ["login", "legacy_site", "forward"])
@pytest.mark.parametrize("full_stop", [False, True])
async def test_real_setup_cancellation_releases_owned_session(
    hass: HomeAssistant, enable_custom_integrations: None, stage: str, full_stop: bool
) -> None:
    """HA's setup cleanup joins runtime shutdown and preserves factory cancellation cleanup."""
    entry = add_mock_config_entry(hass, data={**MOCK_CONFIG_DATA, CONF_SITE: "legacy-id"}, unique_id="legacy-id")
    controller = make_mock_controller()
    session = _attach_mock_session(controller)
    started = asyncio.Event()
    cancelled = asyncio.Event()
    release = asyncio.Event()
    original_forward = hass.config_entries.async_forward_entry_setups

    async def block() -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
            await release.wait()

    async def forward(*args, **kwargs) -> None:
        await original_forward(*args, **kwargs)
        await block()

    if stage == "login":
        controller.login.side_effect = block
    elif stage == "legacy_site":
        controller.sites.update.side_effect = block

    with (
        patch("custom_components.unifi_presence.helpers.Controller", return_value=controller),
        patch("custom_components.unifi_presence.helpers.async_create_clientsession", return_value=session),
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            side_effect=forward if stage == "forward" else original_forward,
        ),
    ):
        async with asyncio.timeout(5):
            setup = hass.async_create_background_task(hass.config_entries.async_setup(entry.entry_id), "test setup")
            await started.wait()
            runtime = entry.runtime_data if stage == "forward" else None
            if full_stop:
                exiting = hass.async_create_task(hass.async_stop())
            else:
                setup.cancel()
                exiting = None
            await cancelled.wait()
            # In forwarding, the stop listener can independently finish cleanup.
            if not (stage == "forward" and full_stop):
                session.detach.assert_not_called()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await setup
            if exiting is not None:
                await exiting

    assert entry.state is ConfigEntryState.SETUP_ERROR
    _assert_session_cleanup(session)
    if runtime is not None:
        assert_stopped(runtime)
    # Cancellation during forwarding must remove the immediately registered listener.
    if not full_stop:
        session.detach.reset_mock()
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
        await hass.async_block_till_done()
        session.detach.assert_not_called()


async def test_setup_error_joins_stop_cleanup_already_in_progress(
    hass: HomeAssistant, enable_custom_integrations: None, mock_controller: MagicMock
) -> None:
    """An already scheduled stop is not mistaken for completed setup-error cleanup."""
    entry = _make_config_entry(hass)
    session = _attach_mock_session(mock_controller)
    closing = asyncio.Event()
    release = asyncio.Event()
    close_runtime = UnifiPresenceCoordinator._async_close_runtime_controller

    async def close(coordinator: UnifiPresenceCoordinator) -> None:
        closing.set()
        await release.wait()
        await close_runtime(coordinator)

    async def forward(*args, **kwargs) -> None:
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
        await closing.wait()
        raise RuntimeError("forward failed during stop")

    with (
        patch(PATCH_CREATE_CONTROLLER, return_value=mock_controller),
        patch.object(UnifiPresenceCoordinator, "_async_close_runtime_controller", new=close),
        patch.object(hass.config_entries, "async_forward_entry_setups", side_effect=forward),
    ):
        setup = hass.async_create_task(hass.config_entries.async_setup(entry.entry_id))
        await closing.wait()
        runtime = entry.runtime_data
        assert runtime._stopping
        assert not setup.done()
        session.detach.assert_not_called()
        release.set()
        assert not await setup
        await hass.async_block_till_done()
    assert_stopped(runtime)
    _assert_session_cleanup(session)


@pytest.mark.parametrize("replacement", [False, True])
@pytest.mark.parametrize("route", ["unload", "stop_event"])
async def test_lifecycle_drains_outstanding_runtime_work(  # noqa: PLR0915 - Keep barriers and lifecycle assertions together.
    hass: HomeAssistant,
    loaded_entry: MockConfigEntry,
    mock_controller: MagicMock,
    replacement: bool,
    route: str,
) -> None:
    """Real unload and HA-stop join refresh/factory work without late publication."""
    coordinator = loaded_entry.runtime_data
    original_session = _attach_mock_session(mock_controller)
    late = make_mock_controller()
    late_session = _attach_mock_session(late)
    mac = coordinator.tracked_devices[0]
    now = int(dt_util.utcnow().timestamp())
    coordinator.process_message(MagicMock(data={"mac": mac, "last_seen": now}))
    previous = coordinator.data
    started = asyncio.Event()
    release = asyncio.Event()
    stopping = asyncio.Event()
    cleanup_runtime = coordinator._async_shutdown_runtime

    async def cleanup() -> None:
        stopping.set()
        await cleanup_runtime()

    async def create(*args, **kwargs):
        started.set()
        await release.wait()
        return late

    async def update() -> None:
        if replacement:
            raise aiounifi.LoginRequired
        started.set()
        await release.wait()
        mock_controller.clients[mac] = _make_mock_client(mac, name="Late", last_seen=now)

    with (
        patch(PATCH_CREATE_CONTROLLER, side_effect=create) as factory,
        patch.object(mock_controller.clients, "update_mock", side_effect=update),
        patch.object(coordinator, "_async_shutdown_runtime", side_effect=cleanup),
    ):
        async with asyncio.timeout(5):
            refresh = hass.async_create_task(coordinator.async_refresh())
            await started.wait()
            if route == "unload":
                exiting = hass.async_create_task(hass.config_entries.async_unload(loaded_entry.entry_id))
            else:
                hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
                exiting = None
            await stopping.wait()
            assert coordinator._stopping
            assert not coordinator._shutdown_task.done()
            late_session.detach.assert_not_called()
            if not replacement:
                original_session.detach.assert_not_called()
            release.set()
            await refresh
            if exiting is not None:
                assert await exiting
            await coordinator.async_shutdown()
            await hass.async_block_till_done()

    assert coordinator.data is previous
    assert_stopped(coordinator)
    _assert_session_cleanup(original_session)
    _assert_session_cleanup(late_session, owned=replacement)
    assert factory.await_count == int(replacement)


@pytest.mark.parametrize("full_stop", [False, True])
async def test_shutdown_joins_socket_cleanup_before_session_detach(
    hass: HomeAssistant, loaded_entry: MockConfigEntry, mock_controller: MagicMock, full_stop: bool
) -> None:
    """Both stop-event and full HA stop wait for the socket child and health wrapper."""
    coordinator = loaded_entry.runtime_data
    ws = coordinator.websocket
    await ws.stop_and_wait()
    started = asyncio.Event()
    cancelling = asyncio.Event()
    release = asyncio.Event()
    original_new_data = mock_controller.messages.new_data
    session = _attach_mock_session(mock_controller)
    detach = session.detach.side_effect

    def detach_after_wrapper() -> None:
        assert mock_controller.messages.new_data is original_new_data
        assert ws._unsub_messages is None
        detach()

    session.detach.side_effect = detach_after_wrapper

    async def socket() -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelling.set()
            await release.wait()

    mock_controller.start_websocket.side_effect = socket
    ws.start()
    await started.wait()
    runner = ws.ws_task
    if full_stop:
        exiting = hass.async_create_task(hass.async_stop())
    else:
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
        # Stop and real entry unload must join the same pending socket cleanup.
        exiting = hass.async_create_task(hass.config_entries.async_unload(loaded_entry.entry_id))
    await cancelling.wait()
    assert not runner.done()
    session.detach.assert_not_called()
    assert not coordinator._shutdown_task.done()
    release.set()
    if exiting is not None:
        await exiting
    await coordinator.async_shutdown()
    assert runner.done()
    assert_stopped(coordinator)
    _assert_session_cleanup(session)


async def test_full_stop_drains_cancelled_background_refresh(
    hass: HomeAssistant, loaded_entry: MockConfigEntry, mock_controller: MagicMock
) -> None:
    """HA cancels scheduled work before its stop event, but cleanup still owns it."""
    coordinator = loaded_entry.runtime_data
    session = _attach_mock_session(mock_controller)
    started = asyncio.Event()
    cancelling = asyncio.Event()
    release = asyncio.Event()

    async def update() -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelling.set()
            await release.wait()

    with patch.object(mock_controller.clients, "update_mock", side_effect=update):
        coordinator._async_unsub_refresh()
        refresh = loaded_entry.async_create_background_task(
            hass, coordinator._handle_refresh_interval(), "shutdown scheduled refresh", eager_start=True
        )
        await started.wait()
        exiting = hass.async_create_task(hass.async_stop())
        await cancelling.wait()
        assert coordinator._stopping
        assert not exiting.done()
        session.detach.assert_not_called()
        release.set()
        await exiting
        assert refresh.cancelled()
    assert_stopped(coordinator)
    _assert_session_cleanup(session)


async def test_unload_unregisters_shutdown_listener(
    hass: HomeAssistant, loaded_entry: MockConfigEntry, mock_controller: MagicMock
) -> None:
    """Test normal unload removes the HA stop listener."""
    entry = loaded_entry
    coordinator = entry.runtime_data
    ws = coordinator.websocket
    assert ws is not None
    ws.stop = MagicMock(wraps=ws.stop)
    owned_session = _attach_mock_session(mock_controller)

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert ws.stop.call_count == 1
    _assert_session_cleanup(owned_session)

    ws.stop.reset_mock()
    owned_session.detach.reset_mock()

    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()

    ws.stop.assert_not_called()
    owned_session.detach.assert_not_called()


async def test_websocket_starts_after_shutdown_registration(
    hass: HomeAssistant, enable_custom_integrations, mock_controller: MagicMock
) -> None:
    """Test that websocket startup is deferred until teardown hooks are registered."""
    entry = _make_config_entry(hass)

    setup_events: list[str] = []
    original_forward = hass.config_entries.async_forward_entry_setups
    original_listen_once = type(hass.bus).async_listen_once

    async def _forward_and_record(*args, **kwargs):
        setup_events.append("forward-start")
        result = await original_forward(*args, **kwargs)
        setup_events.append("forward-complete")
        return result

    def _async_listen_once_and_record(bus, *args, **kwargs):
        # Forwarded HA platforms can register additional shutdown listeners.
        if (
            bus is hass.bus
            and args
            and args[0] == EVENT_HOMEASSISTANT_STOP
            and "shutdown-registration" not in setup_events
        ):
            setup_events.append("shutdown-registration")
        return original_listen_once(bus, *args, **kwargs)

    with (
        patch(PATCH_CREATE_CONTROLLER, return_value=mock_controller),
        patch.object(hass.config_entries, "async_forward_entry_setups", side_effect=_forward_and_record),
        patch.object(type(hass.bus), "async_listen_once", new=_async_listen_once_and_record),
        patch.object(
            UnifiPresenceWebsocket,
            "start",
            autospec=True,
            side_effect=lambda _ws: setup_events.append("websocket-start"),
        ),
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert setup_events == ["shutdown-registration", "forward-start", "forward-complete", "websocket-start"]


async def test_setup_while_stopping_releases_runtime_without_starting_websocket(
    hass: HomeAssistant, mock_controller: MagicMock
) -> None:
    """Test setup during HA shutdown cleans up and skips WebSocket start."""
    entry = _make_config_entry(hass)
    hass.set_state(CoreState.stopping)

    async def _first_refresh(coordinator: UnifiPresenceCoordinator) -> None:
        coordinator._controller = mock_controller

    forward_setups = AsyncMock()

    try:
        with (
            patch.object(
                UnifiPresenceCoordinator,
                "async_config_entry_first_refresh",
                autospec=True,
                side_effect=_first_refresh,
            ),
            patch.object(hass.config_entries, "async_forward_entry_setups", forward_setups),
            patch.object(UnifiPresenceWebsocket, "start", autospec=True) as start,
        ):
            loaded = await async_setup_entry(hass, entry)
    finally:
        hass.set_state(CoreState.running)

    coordinator = entry.runtime_data
    assert loaded is False
    assert coordinator.controller is None
    assert coordinator.websocket is not None
    assert coordinator.websocket._stopped is True
    forward_setups.assert_not_awaited()
    start.assert_not_called()


async def test_setup_stopping_after_platform_forward_unloads_platforms(
    hass: HomeAssistant, mock_controller: MagicMock
) -> None:
    """Test setup unloads forwarded platforms if HA stops during forwarding."""
    entry = _make_config_entry(hass)

    async def _first_refresh(coordinator: UnifiPresenceCoordinator) -> None:
        coordinator._controller = mock_controller

    async def _forward_and_stop(*args, **kwargs) -> None:
        hass.set_state(CoreState.stopping)

    unload_platforms = AsyncMock(return_value=True)

    try:
        with (
            patch.object(
                UnifiPresenceCoordinator,
                "async_config_entry_first_refresh",
                autospec=True,
                side_effect=_first_refresh,
            ),
            patch.object(hass.config_entries, "async_forward_entry_setups", AsyncMock(side_effect=_forward_and_stop)),
            patch.object(hass.config_entries, "async_unload_platforms", unload_platforms),
            patch.object(UnifiPresenceWebsocket, "start", autospec=True) as start,
        ):
            loaded = await async_setup_entry(hass, entry)
    finally:
        hass.set_state(CoreState.running)

    assert loaded is False
    unload_platforms.assert_awaited_once_with(entry, PLATFORMS)
    start.assert_not_called()
    assert entry.runtime_data.controller is None
    assert entry.runtime_data.websocket._stopped is True


async def test_entity_states_reflect_coordinator_data(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    enable_custom_integrations,
    mock_controller: MagicMock,
) -> None:
    """Test that device_tracker entities have correct states after full setup.

    No entity pre-seeding — entities should be enabled by default on a clean install.
    """
    now = int(dt_util.utcnow().timestamp())
    home_client = _make_mock_client(
        "aa:bb:cc:dd:ee:ff", name="Dan Phone", hostname="dan-phone", ip="192.168.1.100", last_seen=now, is_wired=False
    )
    away_client = _make_mock_client(
        "11:22:33:44:55:66", name="Jane Phone", hostname="jane-phone", ip="192.168.1.101", last_seen=now - 120
    )

    mock_controller.clients[home_client.mac] = home_client
    mock_controller.clients[away_client.mac] = away_client

    entry = _make_config_entry(hass)

    with patch(PATCH_CREATE_CONTROLLER, return_value=mock_controller):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED

    home_state = hass.states.get("device_tracker.dan_phone")
    away_state = hass.states.get("device_tracker.jane_phone")
    assert home_state is not None
    assert away_state is not None

    assert home_state.state == "home"
    assert away_state.state == "not_home"

    assert home_state.attributes["mac"] == "aa:bb:cc:dd:ee:ff"
    assert home_state.attributes["source_type"] == "router"

    assert away_state.attributes["mac"] == "11:22:33:44:55:66"
    assert away_state.attributes["source_type"] == "router"


async def test_offline_tracked_client_entity_is_not_home(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    enable_custom_integrations,
    mock_controller: MagicMock,
) -> None:
    """Test that offline selected tracked clients show as not_home, not unavailable."""
    now = int(dt_util.utcnow().timestamp())
    home_client = _make_mock_client(
        "aa:bb:cc:dd:ee:ff", name="Dan Phone", hostname="dan-phone", ip="192.168.1.100", last_seen=now
    )

    mock_controller.clients[home_client.mac] = home_client

    entry = _make_config_entry(hass)

    with patch(PATCH_CREATE_CONTROLLER, return_value=mock_controller):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    entity_registry = er.async_get(hass)
    missing_entry = entity_registry.async_get_entity_id(
        "device_tracker",
        DOMAIN,
        f"{entry.unique_id}-11:22:33:44:55:66",
    )

    assert missing_entry is not None
    missing_state = hass.states.get(missing_entry)
    assert missing_state is not None
    assert missing_state.state == "not_home"
    assert missing_state.attributes["friendly_name"] == "11:22:33:44:55:66"


@pytest.mark.parametrize(
    ("deselect", "change_timing"),
    [(False, True), (True, False), (True, True)],
    ids=["timing-only", "deselect-only", "deselect-and-timing"],
)
async def test_options_flow_keeps_missing_tracker_and_removes_only_deselected(
    hass: HomeAssistant, loaded_entry: MockConfigEntry, mock_controller: MagicMock, deselect: bool, change_timing: bool
) -> None:
    """Saving options preserves a still-selected missing tracker and reloads once."""
    entry = loaded_entry
    missing_mac, available_mac = entry.options[CONF_TRACKED_DEVICES]
    mock_controller.clients[available_mac] = _make_mock_client(available_mac, name="Jane Phone")
    entity_registry = er.async_get(hass)
    missing_id = entity_registry.async_get_entity_id("device_tracker", DOMAIN, f"{entry.unique_id}-{missing_mac}")
    available_id = entity_registry.async_get_entity_id("device_tracker", DOMAIN, f"{entry.unique_id}-{available_mac}")
    assert missing_id is not None
    assert available_id is not None
    missing_entry = entity_registry.async_get(missing_id)
    available_entry = entity_registry.async_get(available_id)
    assert missing_entry is not None
    assert available_entry is not None

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert _get_tracked_device_options(result) == {
        missing_mac: f"{missing_mac} (No longer in UniFi Client Devices)",
        available_mac: f"Jane Phone ({available_mac})",
    }
    new_options = dict(entry.options)
    if deselect:
        new_options[CONF_TRACKED_DEVICES] = [missing_mac]
    if change_timing:
        new_options.update({CONF_AWAY_SECONDS: 120, CONF_FALLBACK_POLL_INTERVAL: 600})
    with patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload:
        result = await hass.config_entries.options.async_configure(result["flow_id"], user_input=new_options)
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == new_options
    assert entity_registry.async_get(missing_id) is missing_entry
    assert entity_registry.async_get(available_id) is (None if deselect else available_entry)
    schedule_reload.assert_called_once_with(entry.entry_id)


async def test_data_update_does_not_schedule_listener_reload(
    hass: HomeAssistant, loaded_entry: MockConfigEntry
) -> None:
    """Test reauth/reconfigure data updates rely on their own reload scheduling."""
    entry = loaded_entry
    with patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload:
        hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, CONF_USERNAME: "new-admin"},
        )
        await hass.async_block_till_done()

    schedule_reload.assert_not_called()


async def test_reconfigure_schedules_one_reload(hass: HomeAssistant, loaded_entry: MockConfigEntry) -> None:
    """Test reconfigure schedules a single reload after updating entry data."""
    entry = loaded_entry
    flow_controller = make_mock_controller()
    with (
        patch(
            "custom_components.unifi_presence.config_flow.create_controller_for_params",
            return_value=flow_controller,
        ),
        patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload,
    ):
        result = await entry.start_reconfigure_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input=make_reconfigure_input(username="new-admin"),
        )
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    schedule_reload.assert_called_once_with(entry.entry_id)
