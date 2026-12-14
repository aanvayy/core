"""Verify command uncertainty, retained inputs and shared TV state."""

import asyncio
from collections.abc import Callable
from http.client import IncompleteRead
from typing import Any
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from panasonic_viera import Keys, SOAPError
import pytest
from pytest_homeassistant.common import MockConfigEntry, mock_restore_cache

from homeassistant.components.media_player import ATTR_INPUT_SOURCE, MediaPlayerState
from homeassistant.components.panasonic_viera import Remote
from homeassistant.components.panasonic_viera.const import (
    ATTR_DEVICE_INFO,
    ATTR_UDN,
    CONF_INPUT_SOURCES,
    DOMAIN,
)
from homeassistant.const import ATTR_ASSUMED_STATE, STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError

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
async def test_failed_power_off_keeps_last_known_on(
    hass: HomeAssistant, mock_remote: Mock
) -> None:
    """A failed power response cannot be reported as confirmed Off."""
    mock_remote.send_key.side_effect = URLError("timeout")
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "media_player", "turn_off", {"entity_id": PLAYER}, blocking=True
        )
    assert hass.states.get(PLAYER).state == STATE_ON
    assert hass.states.get(REMOTE).state == STATE_ON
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
