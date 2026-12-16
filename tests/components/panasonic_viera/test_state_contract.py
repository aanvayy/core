"""Verify command uncertainty, retained inputs and shared TV state."""

import asyncio
from collections.abc import Callable
from datetime import timedelta
from http.client import IncompleteRead
from typing import Any
from unittest.mock import AsyncMock, Mock, patch
from urllib.error import HTTPError, URLError

from panasonic_viera import Keys, SOAPError
import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
    mock_restore_cache,
)

from homeassistant.components.media_player import ATTR_INPUT_SOURCE, MediaPlayerState
from homeassistant.components.panasonic_viera import POWER_TRANSITION_TIMEOUT, Remote
from homeassistant.components.panasonic_viera.const import (
    ATTR_DEVICE_INFO,
    ATTR_UDN,
    CONF_INPUT_SOURCES,
    DOMAIN,
)
from homeassistant.const import ATTR_ASSUMED_STATE, STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from .conftest import MOCK_CONFIG_DATA, MOCK_DEVICE_INFO
from .test_controls import PLAYER, SOURCES

REMOTE = "remote.panasonic_viera_tv"


@pytest.mark.usefixtures("legacy_entry")
@pytest.mark.parametrize(
    "error",
    [
        pytest.param(URLError("timeout"), id="timeout"),
        pytest.param(HTTPError("", 500, "failure", None, None), id="http"),
        pytest.param(SOAPError(), id="soap"),
        pytest.param(IncompleteRead(b"", 10), id="incomplete-response"),
    ],
)
async def test_failed_input_preserves_power_and_last_success(
    hass: HomeAssistant, mock_remote: Mock, error: Exception
) -> None:
    """A failed source request neither proves Off nor confirms the new input."""
    await hass.services.async_call(
        "media_player",
        "select_source",
        {"entity_id": PLAYER, "source": "Cast"},
        blocking=True,
    )
    mock_remote.send_key.reset_mock()
    mock_remote.send_key.side_effect = error
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "media_player",
            "select_source",
            {"entity_id": PLAYER, "source": "Apple TV"},
            blocking=True,
        )
    assert hass.states.get(PLAYER).state == STATE_ON
    assert hass.states.get(REMOTE).state == STATE_ON
    assert hass.states.get(PLAYER).attributes[ATTR_INPUT_SOURCE] == "Cast"
    mock_remote.send_key.assert_called_once_with(Keys.HMDI_2.value)


@pytest.mark.usefixtures("legacy_entry")
async def test_power_cycle_keeps_last_requested_input(
    hass: HomeAssistant, mock_remote: Mock
) -> None:
    """Power controls keep the assumed input and update both entities together."""
    await hass.services.async_call(
        "media_player",
        "select_source",
        {"entity_id": PLAYER, "source": "Cast"},
        blocking=True,
    )
    mock_remote.send_key.reset_mock()
    mock_remote.get_mute.side_effect = SOAPError()
    await hass.services.async_call(
        "media_player", "turn_off", {"entity_id": PLAYER}, blocking=True
    )
    assert hass.states.get(PLAYER).state == STATE_OFF
    assert not hass.states.get(PLAYER).attributes.get(ATTR_ASSUMED_STATE, False)
    assert hass.states.get(REMOTE).state == STATE_OFF
    assert hass.states.get(PLAYER).attributes[ATTR_INPUT_SOURCE] == "Cast"
    mock_remote.send_key.assert_called_once_with(Keys.POWER.value)
    mock_remote.get_mute.side_effect = None
    await hass.services.async_call(
        "remote", "turn_on", {"entity_id": REMOTE}, blocking=True
    )
    assert hass.states.get(PLAYER).state == STATE_ON
    assert hass.states.get(REMOTE).state == STATE_ON
    assert hass.states.get(PLAYER).attributes[ATTR_INPUT_SOURCE] == "Cast"


@pytest.mark.usefixtures("legacy_entry")
async def test_turn_on_already_on_sends_no_power_toggle(
    hass: HomeAssistant, mock_remote: Mock
) -> None:
    """A repeated On request must never toggle an already-awake television."""
    await hass.services.async_call(
        "media_player", "turn_on", {"entity_id": PLAYER}, blocking=True
    )
    await hass.services.async_call(
        "remote", "turn_on", {"entity_id": REMOTE}, blocking=True
    )
    mock_remote.send_key.assert_not_called()


@pytest.mark.usefixtures("legacy_entry")
async def test_failed_power_off_reconciles_after_bounded_wait(
    hass: HomeAssistant, mock_remote: Mock, legacy_entry: MockConfigEntry
) -> None:
    """An uncertain toggle is not retried and cannot hide a failed shutdown forever."""
    observed = asyncio.Event()

    def observe() -> bool:
        hass.loop.call_soon_threadsafe(observed.set)
        return False

    mock_remote.get_mute.side_effect = observe
    mock_remote.send_key.side_effect = URLError("timeout")
    task = asyncio.create_task(legacy_entry.runtime_data.async_turn_off())
    await observed.wait()
    assert hass.states.get(PLAYER).state == STATE_OFF
    assert hass.states.get(PLAYER).attributes["power_transition"] == "stopping"
    async_fire_time_changed(
        hass, dt_util.utcnow() + timedelta(seconds=POWER_TRANSITION_TIMEOUT + 1)
    )
    with pytest.raises(HomeAssistantError):
        await task
    assert hass.states.get(PLAYER).state == STATE_ON
    assert hass.states.get(REMOTE).state == STATE_ON
    mock_remote.send_key.assert_called_once_with(Keys.POWER.value)


async def test_early_input_waits_without_power_snapback(
    hass: HomeAssistant, mock_remote: Mock, legacy_entry: MockConfigEntry
) -> None:
    """Startup exposes On immediately but sends the selected input only when ready."""
    remote = legacy_entry.runtime_data
    remote._on_action = Mock(async_run=AsyncMock(), async_stop=AsyncMock())
    mock_remote.get_mute.side_effect = SOAPError()
    await remote.async_update()
    started = asyncio.Event()
    finish = asyncio.Event()

    async def wake(**kwargs: Any) -> None:
        started.set()
        await finish.wait()

    remote._on_action = Mock(
        async_run=AsyncMock(side_effect=wake), async_stop=AsyncMock()
    )
    on = asyncio.create_task(remote.async_turn_on(None))
    await started.wait()
    assert hass.states.get(PLAYER).state == STATE_ON
    assert hass.states.get(REMOTE).state == STATE_ON
    assert hass.states.get(PLAYER).attributes["network_ready"] is False
    assert hass.states.get(PLAYER).attributes["power_transition"] == "starting"
    source = asyncio.create_task(remote.async_select_source("Cast"))
    await asyncio.sleep(0)
    assert not source.done()
    await remote.async_turn_on(None)
    await remote.async_update()
    assert hass.states.get(PLAYER).state == STATE_ON
    mock_remote.send_key.assert_not_called()
    mock_remote.get_mute.side_effect = None
    await remote.async_update()
    await source
    assert hass.states.get(PLAYER).attributes["network_ready"] is True
    assert hass.states.get(PLAYER).attributes["power_transition"] is None
    assert hass.states.get(PLAYER).attributes[ATTR_INPUT_SOURCE] == "Cast"
    mock_remote.send_key.assert_called_once_with(Keys.HMDI_3.value)
    remote._on_action.async_run.assert_awaited_once()
    finish.set()
    await on


async def test_shutdown_polls_do_not_bounce_back_on(
    hass: HomeAssistant, mock_remote: Mock, legacy_entry: MockConfigEntry
) -> None:
    """A still-live TV during shutdown cannot undo the requested Off presentation."""
    remote = legacy_entry.runtime_data
    await hass.services.async_call(
        "media_player", "turn_off", {"entity_id": PLAYER}, blocking=True
    )
    for _ in range(2):
        await remote.async_update()
        assert hass.states.get(PLAYER).state == STATE_OFF
        assert hass.states.get(REMOTE).state == STATE_OFF
        assert hass.states.get(PLAYER).attributes["power_transition"] == "stopping"
        assert hass.states.get("button.panasonic_viera_tv_up").state == "unavailable"
    await remote.async_turn_off()
    mock_remote.send_key.assert_called_once_with(Keys.POWER.value)
    mock_remote.get_mute.side_effect = SOAPError()
    await remote.async_update()
    assert hass.states.get(PLAYER).state == STATE_OFF
    assert hass.states.get(PLAYER).attributes["power_transition"] is None
    assert hass.states.get(PLAYER).attributes["network_ready"] is False


async def test_incomplete_shutdown_response_confirmed_by_poll(
    hass: HomeAssistant, mock_remote: Mock, legacy_entry: MockConfigEntry
) -> None:
    """A dropped POWER response followed by standby is successful without retry."""
    mock_remote.send_key.side_effect = IncompleteRead(b"", 10)
    mock_remote.get_mute.side_effect = SOAPError()
    await legacy_entry.runtime_data.async_turn_off()
    assert hass.states.get(PLAYER).state == STATE_OFF
    assert hass.states.get(PLAYER).attributes["power_transition"] is None
    mock_remote.send_key.assert_called_once_with(Keys.POWER.value)


async def test_startup_timeout_releases_early_input_without_sending(
    hass: HomeAssistant, mock_remote: Mock, legacy_entry: MockConfigEntry
) -> None:
    """A failed startup clears optimism and rejects queued input without a wake retry."""
    remote = legacy_entry.runtime_data
    remote._on_action = Mock(async_run=AsyncMock(), async_stop=AsyncMock())
    mock_remote.get_mute.side_effect = SOAPError()
    await remote.async_update()
    remote._on_action = Mock(async_run=AsyncMock(), async_stop=AsyncMock())
    await remote.async_turn_on(None)
    source = asyncio.create_task(remote.async_select_source("Cast"))
    await asyncio.sleep(0)
    async_fire_time_changed(
        hass, dt_util.utcnow() + timedelta(seconds=POWER_TRANSITION_TIMEOUT + 1)
    )
    with pytest.raises(HomeAssistantError):
        await source
    assert hass.states.get(PLAYER).state == STATE_OFF
    assert hass.states.get(PLAYER).attributes["power_transition"] is None
    mock_remote.send_key.assert_not_called()


async def test_opposite_power_waits_for_prior_transition(
    hass: HomeAssistant, mock_remote: Mock, legacy_entry: MockConfigEntry
) -> None:
    """An On during shutdown waits for standby instead of issuing another toggle early."""
    remote = legacy_entry.runtime_data
    await remote.async_turn_off()
    on = asyncio.create_task(remote.async_turn_on(None))
    await asyncio.sleep(0)
    mock_remote.send_key.assert_called_once_with(Keys.POWER.value)
    mock_remote.get_mute.side_effect = SOAPError()
    await remote.async_update()
    mock_remote.get_mute.side_effect = None
    await on
    assert mock_remote.send_key.call_count == 2
    assert hass.states.get(PLAYER).state == STATE_ON


async def test_unload_releases_transition_and_queued_source(
    hass: HomeAssistant, mock_remote: Mock, legacy_entry: MockConfigEntry
) -> None:
    """Entry unload removes its timer and releases controls waiting for startup."""
    remote = legacy_entry.runtime_data
    remote._on_action = Mock(async_run=AsyncMock(), async_stop=AsyncMock())
    mock_remote.get_mute.side_effect = SOAPError()
    await remote.async_update()
    remote._on_action = Mock(async_run=AsyncMock(), async_stop=AsyncMock())
    await remote.async_turn_on(None)
    source = asyncio.create_task(remote.async_select_source("Cast"))
    await asyncio.sleep(0)
    assert await hass.config_entries.async_unload(legacy_entry.entry_id)
    with pytest.raises(HomeAssistantError):
        await source
    assert remote._cancel_power_timeout is None
    mock_remote.send_key.assert_not_called()


async def test_latest_power_request_supersedes_queued_opposite(
    hass: HomeAssistant, mock_remote: Mock, legacy_entry: MockConfigEntry
) -> None:
    """Off/On/Off during shutdown must not run an obsolete queued On later."""
    remote = legacy_entry.runtime_data
    await remote.async_turn_off()
    on = asyncio.create_task(remote.async_turn_on(None))
    await asyncio.sleep(0)
    await remote.async_turn_off()
    mock_remote.get_mute.side_effect = SOAPError()
    await remote.async_update()
    await on
    assert hass.states.get(PLAYER).state == STATE_OFF
    mock_remote.send_key.assert_called_once_with(Keys.POWER.value)


async def test_source_restored_without_sending_commands(
    hass: HomeAssistant, mock_remote: Mock, legacy_entry: MockConfigEntry
) -> None:
    """Reload preserves a configured prior input without changing the TV."""
    await hass.services.async_call(
        "media_player",
        "select_source",
        {"entity_id": PLAYER, "source": "Cast"},
        blocking=True,
    )
    mock_remote.send_key.reset_mock()
    assert await hass.config_entries.async_reload(legacy_entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(PLAYER).attributes[ATTR_INPUT_SOURCE] == "Cast"
    mock_remote.send_key.assert_not_called()


@pytest.mark.parametrize(
    ("source", "expected"), [("Cast", "Cast"), ("Removed input", None)]
)
async def test_restore_only_configured_source(
    hass: HomeAssistant, mock_remote: Mock, source: str, expected: str | None
) -> None:
    """A persisted source must still belong to the configured input map."""
    mock_restore_cache(hass, [State(PLAYER, STATE_OFF, {ATTR_INPUT_SOURCE: source})])
    mock_remote.list_inputs.side_effect = SOAPError()
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=MOCK_DEVICE_INFO[ATTR_UDN],
        data={**MOCK_CONFIG_DATA, ATTR_DEVICE_INFO: MOCK_DEVICE_INFO},
        options={CONF_INPUT_SOURCES: SOURCES},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(PLAYER).attributes.get(ATTR_INPUT_SOURCE) == expected
    mock_remote.send_key.assert_not_called()


async def test_shared_network_calls_are_serialized(hass: HomeAssistant) -> None:
    """Polling and controls never overlap on the shared synchronous client."""
    remote = Remote(hass, "example.invalid", 55000)
    remote.state = MediaPlayerState.ON
    remote.available = True
    remote._control = Mock()
    entered = asyncio.Event()
    release = asyncio.Event()
    active = 0
    maximum = 0

    async def execute(func: Callable[..., Any], *args: Any) -> Any:
        nonlocal active, maximum
        active += 1
        maximum = max(maximum, active)
        entered.set()
        await release.wait()
        try:
            return func(*args)
        finally:
            active -= 1

    with patch.object(hass, "async_add_executor_job", side_effect=execute):
        first = asyncio.create_task(remote.async_send_key(Keys.UP))
        await entered.wait()
        second = asyncio.create_task(remote.async_send_key(Keys.DOWN))
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(first, second)
    assert maximum == 1
    assert remote._control.send_key.call_count == 2
