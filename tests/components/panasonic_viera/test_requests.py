"""Exercise overlapping requests through HA entity actions; no TV I/O."""

import asyncio
from datetime import timedelta
from http.client import IncompleteRead
import threading
from unittest.mock import Mock, call, patch
from urllib.error import HTTPError, URLError

from panasonic_viera import Keys, SOAPError
import pytest
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
    mock_restore_cache,
)

from homeassistant.components.homekit.accessories import HomeDriver
from homeassistant.components.homekit.type_media_players import TelevisionMediaPlayer
from homeassistant.components.panasonic_viera import POWER_TRANSITION_TIMEOUT
from homeassistant.components.panasonic_viera.const import (
    ATTR_DEVICE_INFO,
    ATTR_UDN,
    CONF_INPUT_SOURCES,
    DOMAIN,
)
from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import Event, HomeAssistant, State, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from .conftest import MOCK_CONFIG_DATA, MOCK_DEVICE_INFO, WakeFlow
from .test_controls import PLAYER, SOURCES


@pytest.fixture(autouse=True)
async def setup_core_actions(hass: HomeAssistant) -> None:
    """Provide the real update-entity action used by normal polling checks."""
    assert await async_setup_component(hass, "homeassistant", {})


async def action(hass: HomeAssistant, service: str, **data: str | float) -> None:
    """Use the same actions as dashboards and the HomeKit bridge."""
    await hass.services.async_call(
        "media_player", service, {"entity_id": PLAYER, **data}, blocking=True
    )


async def poll(hass: HomeAssistant) -> None:
    """Deliver a network observation through the normal entity update."""
    await hass.services.async_call(
        "homeassistant", "update_entity", {"entity_id": PLAYER}, blocking=True
    )


async def state_is(
    hass: HomeAssistant, state: str | None = None, **attributes: str
) -> None:
    """Wait for published state without relying on task scheduling order."""
    changed = asyncio.Event()

    @callback
    def check(event: Event | None = None) -> None:
        current = hass.states.get(PLAYER)
        if (
            current is not None
            and (state is None or current.state == state)
            and all(
                current.attributes.get(key) == value
                for key, value in attributes.items()
            )
        ):
            changed.set()

    remove = hass.bus.async_listen(EVENT_STATE_CHANGED, check)
    try:
        check()
        await asyncio.wait_for(changed.wait(), 2)
    finally:
        remove()


async def start(hass: HomeAssistant, flow: WakeFlow) -> asyncio.Task[None]:
    """Start a wake and wait until its configured hook is running."""
    task = asyncio.create_task(action(hass, "turn_on"))
    await asyncio.wait_for(flow.started.wait(), 2)
    return task


async def test_off_during_startup_keeps_latest_requested_presentation(
    hass: HomeAssistant, mock_remote: Mock, wake_flow: WakeFlow
) -> None:
    """Off stays visible through the old startup and subsequent shutdown."""
    on = await start(hass, wake_flow)
    off = asyncio.create_task(action(hass, "turn_off"))
    await state_is(hass, "off", power_transition="stopping")
    mock_remote.get_mute.side_effect = None
    await poll(hass)
    assert hass.states.get(PLAYER).state == "off"
    wake_flow.release.set()
    await asyncio.gather(on, off)
    assert hass.states.get(PLAYER).state == "off"
    mock_remote.send_key.assert_called_once_with(Keys.POWER.value)
    mock_remote.get_mute.side_effect = SOAPError()
    await poll(hass)
    assert hass.states.get(PLAYER).attributes["power_transition"] is None
    assert wake_flow.calls == 1


async def test_latest_on_cancels_queued_off_during_startup(
    hass: HomeAssistant, mock_remote: Mock, wake_flow: WakeFlow
) -> None:
    """On/Off/On performs one wake and never executes the obsolete Off."""
    on = await start(hass, wake_flow)
    off = asyncio.create_task(action(hass, "turn_off"))
    await state_is(hass, "off")
    await action(hass, "turn_on")
    assert hass.states.get(PLAYER).state == "on"
    mock_remote.get_mute.side_effect = None
    await poll(hass)
    wake_flow.release.set()
    await asyncio.gather(on, off)
    mock_remote.send_key.assert_not_called()
    assert wake_flow.calls == 1


@pytest.mark.parametrize(
    "error", [HomeAssistantError("Wake failed"), TimeoutError("Hook timeout")]
)
async def test_startup_failure_with_queued_off_does_not_toggle(
    hass: HomeAssistant, mock_remote: Mock, wake_flow: WakeFlow, error: Exception
) -> None:
    """A failed wake releases a later Off without sending a blind toggle."""
    on = await start(hass, wake_flow)
    off = asyncio.create_task(action(hass, "turn_off"))
    await state_is(hass, "off")
    wake_flow.failure = error
    wake_flow.release.set()
    with pytest.raises(type(error)):
        await on
    await state_is(hass, "off", power_transition="stopping")
    async_fire_time_changed(
        hass, dt_util.utcnow() + timedelta(seconds=POWER_TRANSITION_TIMEOUT + 1)
    )
    await off
    assert hass.states.get(PLAYER).state == "off"
    assert hass.states.get(PLAYER).attributes["power_transition"] is None
    mock_remote.send_key.assert_not_called()


async def test_on_during_shutdown_keeps_latest_requested_presentation(
    hass: HomeAssistant, mock_remote: Mock, legacy_entry: MockConfigEntry
) -> None:
    """On during shutdown remains visible until the queued wake completes."""
    await action(hass, "turn_off")
    on = asyncio.create_task(action(hass, "turn_on"))
    await state_is(hass, "on", power_transition="starting")
    mock_remote.send_key.assert_called_once_with(Keys.POWER.value)
    mock_remote.get_mute.side_effect = SOAPError()
    await poll(hass)
    assert hass.states.get(PLAYER).state == "on"
    mock_remote.get_mute.side_effect = None
    await on
    await poll(hass)
    assert hass.states.get(PLAYER).state == "on"
    assert mock_remote.send_key.call_args_list == [call(Keys.POWER.value)] * 2


async def test_early_source_runs_once_when_network_ready(
    hass: HomeAssistant, mock_remote: Mock, wake_flow: WakeFlow
) -> None:
    """An early selection is retained and sends an actual NRC input key."""
    on = await start(hass, wake_flow)
    source = asyncio.create_task(action(hass, "select_source", source="Cast"))
    await state_is(hass, "on", requested_source="Cast", source_request_status="queued")
    mock_remote.send_key.assert_not_called()
    assert hass.states.get(PLAYER).attributes["source"] == "Cast"
    assert hass.states.get(PLAYER).attributes["last_sent_source"] is None
    mock_remote.get_mute.side_effect = None
    await poll(hass)
    await source
    assert hass.states.get(PLAYER).attributes["source"] == "Cast"
    assert hass.states.get(PLAYER).attributes["source_request_status"] == "sent"
    mock_remote.send_key.assert_called_once_with(Keys.HMDI_3.value)
    wake_flow.release.set()
    await on
    assert wake_flow.calls == 1


async def test_source_during_shutdown_and_rewake_waits_for_new_on(
    hass: HomeAssistant, mock_remote: Mock, legacy_entry: MockConfigEntry
) -> None:
    """A live audio endpoint during shutdown is not the readiness of the next On."""
    await action(hass, "turn_off")
    on = asyncio.create_task(action(hass, "turn_on"))
    await state_is(hass, "on", power_transition="starting")
    source = asyncio.create_task(action(hass, "select_source", source="Cast"))
    await state_is(hass, source_request_status="queued")
    mock_remote.send_key.assert_called_once_with(Keys.POWER.value)
    mock_remote.get_mute.side_effect = SOAPError()
    await poll(hass)
    mock_remote.get_mute.side_effect = None
    await on
    await poll(hass)
    await source
    assert mock_remote.send_key.call_args_list == [
        call(Keys.POWER.value),
        call(Keys.POWER.value),
        call(Keys.HMDI_3.value),
    ]
    assert hass.states.get(PLAYER).attributes["source"] == "Cast"


async def test_off_cancels_early_source_before_network_ready(
    hass: HomeAssistant, mock_remote: Mock, wake_flow: WakeFlow
) -> None:
    """Off drops a queued startup input before readiness, without waiting."""
    on = await start(hass, wake_flow)
    source = asyncio.create_task(action(hass, "select_source", source="Cast"))
    await state_is(hass, source_request_status="queued")
    off = asyncio.create_task(action(hass, "turn_off"))
    await state_is(hass, "off", source_request_status="cancelled")
    await source
    mock_remote.send_key.assert_not_called()
    mock_remote.get_mute.side_effect = None
    await poll(hass)
    wake_flow.release.set()
    await asyncio.gather(on, off)
    mock_remote.send_key.assert_called_once_with(Keys.POWER.value)
    assert "source" not in hass.states.get(PLAYER).attributes


@pytest.mark.parametrize("first_source", ["Apple TV", "Cast"])
async def test_latest_early_source_supersedes_old_choice(
    hass: HomeAssistant, mock_remote: Mock, wake_flow: WakeFlow, first_source: str
) -> None:
    """Several startup choices send only the newest source and no extra wake."""
    on = await start(hass, wake_flow)
    first = asyncio.create_task(action(hass, "select_source", source=first_source))
    await state_is(hass, requested_source=first_source, source_request_status="queued")
    second = asyncio.create_task(action(hass, "select_source", source="Cast"))
    await state_is(hass, requested_source="Cast", source_request_status="queued")
    await first
    mock_remote.get_mute.side_effect = None
    await poll(hass)
    await second
    mock_remote.send_key.assert_called_once_with(Keys.HMDI_3.value)
    wake_flow.release.set()
    await on


@pytest.mark.usefixtures("legacy_entry")
@pytest.mark.parametrize(
    "error",
    [
        HTTPError("", 503, "Not ready", None, None),
        URLError("timeout"),
        IncompleteRead(b"", 10),
    ],
)
async def test_nrc_failure_while_audio_service_responds(
    hass: HomeAssistant, mock_remote: Mock, error: Exception
) -> None:
    """Audio readiness does not imply that an input command succeeded."""
    await action(hass, "select_source", source="Apple TV")
    mock_remote.send_key.reset_mock()
    mock_remote.send_key.side_effect = error
    with pytest.raises(HomeAssistantError):
        await action(hass, "select_source", source="Cast")
    state = hass.states.get(PLAYER)
    assert state.state == "on"
    assert state.attributes["source"] == "Apple TV"
    assert state.attributes["network_ready"] is True
    assert state.attributes["requested_source"] == "Cast"
    assert state.attributes["source_request_status"] == "failed"
    mock_remote.send_key.assert_called_once_with(Keys.HMDI_3.value)


async def test_hung_wake_is_bounded_and_cancelled(
    hass: HomeAssistant, mock_remote: Mock, wake_flow: WakeFlow
) -> None:
    """A hung hook cannot hold the power lock indefinitely."""
    with (
        patch("homeassistant.components.panasonic_viera.POWER_TRANSITION_TIMEOUT", 0.1),
        pytest.raises(HomeAssistantError, match="wait expired"),
    ):
        await action(hass, "turn_on")
    assert wake_flow.cancelled.is_set()
    assert hass.states.get(PLAYER).state == "off"
    assert hass.states.get(PLAYER).attributes["power_transition"] is None
    mock_remote.send_key.assert_not_called()


async def test_failed_startup_rejects_source_after_timeout(
    hass: HomeAssistant, mock_remote: Mock, wake_flow: WakeFlow
) -> None:
    """Timeout releases a source without sending it or retrying the wake."""
    on = await start(hass, wake_flow)
    source = asyncio.create_task(action(hass, "select_source", source="Cast"))
    await state_is(hass, source_request_status="queued")
    async_fire_time_changed(
        hass, dt_util.utcnow() + timedelta(seconds=POWER_TRANSITION_TIMEOUT + 1)
    )
    with pytest.raises(HomeAssistantError):
        await source
    assert hass.states.get(PLAYER).state == "off"
    assert hass.states.get(PLAYER).attributes["source_request_status"] == "failed"
    wake_flow.release.set()
    with pytest.raises(HomeAssistantError, match="wait expired"):
        await on
    mock_remote.send_key.assert_not_called()


@pytest.mark.usefixtures("legacy_entry")
async def test_off_invalidates_source_waiting_for_client_lock(
    hass: HomeAssistant, mock_remote: Mock
) -> None:
    """A source that passed readiness must still be checked after a busy client."""
    entered = asyncio.Event()
    release = threading.Event()

    def hold_volume(level: int) -> None:
        hass.loop.call_soon_threadsafe(entered.set)
        assert release.wait(3)

    mock_remote.set_volume = hold_volume
    volume = asyncio.create_task(action(hass, "volume_set", volume_level=0.2))
    await asyncio.wait_for(entered.wait(), 2)
    try:
        source = asyncio.create_task(action(hass, "select_source", source="Cast"))
        await state_is(hass, source_request_status="sending")
        off = asyncio.create_task(action(hass, "turn_off"))
        await state_is(hass, "off")
    finally:
        release.set()
    await asyncio.gather(volume, source, off)
    mock_remote.send_key.assert_called_once_with(Keys.POWER.value)
    assert hass.states.get(PLAYER).attributes["source_request_status"] == "cancelled"


@pytest.mark.usefixtures("legacy_entry")
async def test_latest_source_wins_while_client_busy(
    hass: HomeAssistant, mock_remote: Mock
) -> None:
    """A superseded input is checked under the connection lock, not sent late."""
    entered = asyncio.Event()
    release = threading.Event()

    def hold_volume(level: int) -> None:
        hass.loop.call_soon_threadsafe(entered.set)
        assert release.wait(3)

    mock_remote.set_volume = hold_volume
    volume = asyncio.create_task(action(hass, "volume_set", volume_level=0.2))
    await asyncio.wait_for(entered.wait(), 2)
    try:
        first = asyncio.create_task(action(hass, "select_source", source="Apple TV"))
        await state_is(
            hass, requested_source="Apple TV", source_request_status="sending"
        )
        second = asyncio.create_task(action(hass, "select_source", source="Cast"))
        await state_is(hass, requested_source="Cast", source_request_status="sending")
    finally:
        release.set()
    await asyncio.gather(volume, first, second)
    mock_remote.send_key.assert_called_once_with(Keys.HMDI_3.value)
    assert hass.states.get(PLAYER).attributes["source"] == "Cast"


async def test_cancelling_source_wait_does_not_leave_pending_command(
    hass: HomeAssistant, mock_remote: Mock, wake_flow: WakeFlow
) -> None:
    """Cancelling the caller releases its wait without sending a late input."""
    on = await start(hass, wake_flow)
    source = asyncio.create_task(action(hass, "select_source", source="Cast"))
    await state_is(hass, source_request_status="queued")
    source.cancel()
    with pytest.raises(asyncio.CancelledError):
        await source
    assert hass.states.get(PLAYER).attributes["source_request_status"] == "cancelled"
    mock_remote.get_mute.side_effect = None
    await poll(hass)
    wake_flow.release.set()
    await on
    mock_remote.send_key.assert_not_called()


@pytest.mark.usefixtures("legacy_entry")
async def test_cancelled_inflight_input_keeps_client_locked_until_finished(
    hass: HomeAssistant, mock_remote: Mock
) -> None:
    """Repeated cancellation cannot let POWER race an in-flight input request."""
    entered = asyncio.Event()
    release = threading.Event()
    wire: list[str] = []

    def send_key(key: str) -> None:
        wire.append(key)
        if key == Keys.HMDI_3.value:
            hass.loop.call_soon_threadsafe(entered.set)
            assert release.wait(3)

    mock_remote.send_key = send_key
    source = asyncio.create_task(action(hass, "select_source", source="Cast"))
    await asyncio.wait_for(entered.wait(), 2)
    try:
        source.cancel()
        await asyncio.sleep(0)
        source.cancel()
        off = asyncio.create_task(action(hass, "turn_off"))
        await state_is(hass, "off")
        assert wire == [Keys.HMDI_3.value]
        assert not source.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await source
    await off
    assert wire == [Keys.HMDI_3.value, Keys.POWER.value]
    assert hass.states.get(PLAYER).attributes["source_request_status"] == "uncertain"


@pytest.mark.parametrize("last_sent", ["Apple TV", None])
async def test_reload_restores_only_last_sent_input_not_pending_choice(
    hass: HomeAssistant, mock_remote: Mock, last_sent: str | None
) -> None:
    """A queued HomeKit choice is not persisted as if it had reached the TV."""
    mock_restore_cache(
        hass,
        [
            State(
                PLAYER,
                "on",
                {
                    "source": "Cast",
                    "last_sent_source": last_sent,
                    "requested_source": "Cast",
                    "source_request_status": "queued",
                },
            )
        ],
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=MOCK_DEVICE_INFO[ATTR_UDN],
        data={**MOCK_CONFIG_DATA, ATTR_DEVICE_INFO: MOCK_DEVICE_INFO},
        options={CONF_INPUT_SOURCES: SOURCES},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(PLAYER).attributes.get("source") == last_sent
    assert hass.states.get(PLAYER).attributes["last_sent_source"] == last_sent
    assert hass.states.get(PLAYER).attributes["source_request_status"] is None
    mock_remote.send_key.assert_not_called()


async def test_stock_homekit_retains_pending_input_and_latest_off(
    hass: HomeAssistant, mock_remote: Mock, wake_flow: WakeFlow, hk_driver: HomeDriver
) -> None:
    """The stock TV characteristics reflect pending choice and cancellation."""
    accessory = TelevisionMediaPlayer(hass, hk_driver, "TV", PLAYER, 2, None)
    accessory.run()
    await hass.async_block_till_done()
    try:
        accessory.char_active.client_update_value(1)
        await asyncio.wait_for(wake_flow.started.wait(), 2)
        accessory.char_input_source.client_update_value(1)
        await state_is(hass, "on", source_request_status="queued", source="Cast")
        accessory.async_update_state(hass.states.get(PLAYER))
        assert accessory.char_active.value == 1
        assert accessory.char_input_source.value == 1
        mock_remote.send_key.assert_not_called()
        accessory.char_active.client_update_value(0)
        await state_is(hass, "off", source_request_status="cancelled")
        accessory.async_update_state(hass.states.get(PLAYER))
        assert accessory.char_active.value == 0
        mock_remote.get_mute.side_effect = None
        await poll(hass)
        accessory.async_update_state(hass.states.get(PLAYER))
        assert accessory.char_active.value == 0
        wake_flow.release.set()
        await hass.async_block_till_done()
        mock_remote.send_key.assert_called_once_with(Keys.POWER.value)
    finally:
        accessory.async_stop()


@pytest.mark.usefixtures("legacy_entry")
async def test_stock_homekit_reverts_failed_input_without_power_bounce(
    hass: HomeAssistant, mock_remote: Mock, hk_driver: HomeDriver
) -> None:
    """The real bridge's failure resync restores the input while keeping TV On."""
    await action(hass, "select_source", source="Apple TV")
    mock_remote.send_key.reset_mock()
    mock_remote.send_key.side_effect = HTTPError("", 503, "Not ready", None, None)
    accessory = TelevisionMediaPlayer(hass, hk_driver, "TV", PLAYER, 2, None)
    accessory.run()
    await hass.async_block_till_done()
    try:
        accessory.char_input_source.client_update_value(1)
        await hass.async_block_till_done()
        assert accessory.char_active.value == 1
        assert accessory.char_input_source.value == 0
        assert hass.states.get(PLAYER).attributes["source"] == "Apple TV"
        assert hass.states.get(PLAYER).attributes["source_request_status"] == "failed"
        mock_remote.send_key.assert_called_once_with(Keys.HMDI_3.value)
    finally:
        accessory.async_stop()


@pytest.mark.usefixtures("legacy_entry")
async def test_failed_shutdown_with_new_on_does_not_send_another_toggle(
    hass: HomeAssistant, mock_remote: Mock
) -> None:
    """Uncertain Off followed by On uses the observation, not a retransmission."""
    mock_remote.send_key.side_effect = URLError("response lost")
    off = asyncio.create_task(action(hass, "turn_off"))
    await state_is(hass, "off", power_transition="stopping")
    on = asyncio.create_task(action(hass, "turn_on"))
    await state_is(hass, "on", power_transition="starting")
    async_fire_time_changed(
        hass, dt_util.utcnow() + timedelta(seconds=POWER_TRANSITION_TIMEOUT + 1)
    )
    with pytest.raises(HomeAssistantError):
        await off
    await on
    assert hass.states.get(PLAYER).state == "on"
    assert hass.states.get(PLAYER).attributes["power_transition"] is None
    mock_remote.send_key.assert_called_once_with(Keys.POWER.value)


async def test_cancelled_wake_releases_queued_source(
    hass: HomeAssistant, mock_remote: Mock, wake_flow: WakeFlow
) -> None:
    """Cancelling a committed wake drops its input while preserving bounded power tracking."""
    on = await start(hass, wake_flow)
    source = asyncio.create_task(action(hass, "select_source", source="Cast"))
    await state_is(hass, source_request_status="queued")
    on.cancel()
    with pytest.raises(asyncio.CancelledError):
        await on
    await source
    assert wake_flow.cancelled.is_set()
    assert hass.states.get(PLAYER).attributes["source_request_status"] == "cancelled"
    assert hass.states.get(PLAYER).state == "on"
    async_fire_time_changed(
        hass, dt_util.utcnow() + timedelta(seconds=POWER_TRANSITION_TIMEOUT + 1)
    )
    assert hass.states.get(PLAYER).state == "off"
    mock_remote.send_key.assert_not_called()


@pytest.mark.usefixtures("legacy_entry")
async def test_new_choice_stays_visible_while_previous_input_finishes(
    hass: HomeAssistant, mock_remote: Mock
) -> None:
    """An older input acknowledgement cannot undo the new pending label."""
    entered = asyncio.Event()
    release = threading.Event()
    wire: list[str] = []

    def send_key(key: str) -> None:
        wire.append(key)
        if key == Keys.HMDI_2.value:
            hass.loop.call_soon_threadsafe(entered.set)
            assert release.wait(3)

    mock_remote.send_key = send_key
    first = asyncio.create_task(action(hass, "select_source", source="Apple TV"))
    await asyncio.wait_for(entered.wait(), 2)
    try:
        second = asyncio.create_task(action(hass, "select_source", source="Cast"))
        await state_is(
            hass,
            source="Cast",
            requested_source="Cast",
            source_request_status="sending",
        )
        assert hass.states.get(PLAYER).attributes["last_sent_source"] is None
    finally:
        release.set()
    await asyncio.gather(first, second)
    assert wire == [Keys.HMDI_2.value, Keys.HMDI_3.value]
    assert hass.states.get(PLAYER).attributes["source"] == "Cast"
    assert hass.states.get(PLAYER).attributes["last_sent_source"] == "Cast"


@pytest.mark.usefixtures("legacy_entry")
async def test_cancelling_queued_on_restores_shutdown_intent(
    hass: HomeAssistant, mock_remote: Mock
) -> None:
    """A cancelled queued On cannot leave an unbounded pending On behind."""
    await action(hass, "turn_off")
    on = asyncio.create_task(action(hass, "turn_on"))
    await state_is(hass, "on", power_transition="starting")
    on.cancel()
    with pytest.raises(asyncio.CancelledError):
        await on
    assert hass.states.get(PLAYER).state == "off"
    assert hass.states.get(PLAYER).attributes["power_transition"] == "stopping"
    mock_remote.get_mute.side_effect = SOAPError()
    await poll(hass)
    assert hass.states.get(PLAYER).attributes["power_transition"] is None
    with pytest.raises(HomeAssistantError):
        await asyncio.wait_for(action(hass, "select_source", source="Cast"), 1)
    mock_remote.send_key.assert_called_once_with(Keys.POWER.value)


async def test_cancelling_queued_off_does_not_strand_next_source(
    hass: HomeAssistant, mock_remote: Mock, wake_flow: WakeFlow
) -> None:
    """Cancellation of a queued Off restores the active wake and releases future input."""
    on = await start(hass, wake_flow)
    off = asyncio.create_task(action(hass, "turn_off"))
    await state_is(hass, "off")
    off.cancel()
    with pytest.raises(asyncio.CancelledError):
        await off
    assert hass.states.get(PLAYER).state == "on"
    source = asyncio.create_task(action(hass, "select_source", source="Cast"))
    await state_is(hass, source_request_status="queued")
    mock_remote.get_mute.side_effect = None
    await poll(hass)
    wake_flow.release.set()
    await asyncio.gather(on, source)
    mock_remote.send_key.assert_called_once_with(Keys.HMDI_3.value)
    assert hass.states.get(PLAYER).attributes["power_transition"] is None
