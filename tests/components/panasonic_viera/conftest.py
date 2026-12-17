"""Test helpers for Panasonic Viera."""

import asyncio
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from unittest.mock import Mock, patch

from panasonic_viera import TV_TYPE_ENCRYPTED, TV_TYPE_NONENCRYPTED, SOAPError
import pytest
from pytest_homeassistant.common import MockConfigEntry

from homeassistant.components.panasonic_viera.const import (
    ATTR_DEVICE_INFO,
    ATTR_FRIENDLY_NAME,
    ATTR_MODEL_NUMBER,
    ATTR_UDN,
    CONF_APP_ID,
    CONF_ENCRYPTION_KEY,
    CONF_INPUT_SOURCES,
    CONF_ON_ACTION,
    DEFAULT_MANUFACTURER,
    DEFAULT_MODEL_NUMBER,
    DEFAULT_NAME,
    DEFAULT_PORT,
    DOMAIN,
)
from homeassistant.const import CONF_HOST, CONF_NAME, CONF_PORT
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers.typing import Undefined

from tests.components.homekit.conftest import hk_driver, iid_storage  # noqa: F401

MOCK_USER_INPUT = {
    CONF_HOST: "0.0.0.0",
}

MOCK_BASIC_DATA = {
    CONF_HOST: "0.0.0.0",
    CONF_NAME: DEFAULT_NAME,
}

MOCK_CONFIG_DATA = {
    **MOCK_BASIC_DATA,
    CONF_PORT: DEFAULT_PORT,
    CONF_ON_ACTION: None,
}

MOCK_ENCRYPTION_DATA = {
    CONF_APP_ID: "mock-app-id",
    CONF_ENCRYPTION_KEY: "mock-encryption-key",
}

MOCK_INPUTS = ["TV", "HDMI1", "HDMI2"]

MOCK_MAC = "d8:af:f1:12:34:56"
MOCK_UDN = "uuid:4D454930-0100-1000-8001-D8AFF1123456"

MOCK_DEVICE_INFO = {
    ATTR_FRIENDLY_NAME: DEFAULT_NAME,
    "manufacturer": DEFAULT_MANUFACTURER,
    ATTR_MODEL_NUMBER: DEFAULT_MODEL_NUMBER,
    ATTR_UDN: "mock-unique-id",
}


def get_mock_remote(
    request_error=None,
    authorize_error=None,
    encrypted=False,
    app_id=None,
    encryption_key=None,
    device_info: Undefined | None = Undefined,
):
    """Return a mock remote."""
    mock_remote = Mock()

    mock_remote.type = TV_TYPE_ENCRYPTED if encrypted else TV_TYPE_NONENCRYPTED
    mock_remote.app_id = app_id
    mock_remote.enc_key = encryption_key

    def request_pin_code(name=None):
        if request_error is not None:
            raise request_error

    mock_remote.request_pin_code = request_pin_code

    def authorize_pin_code(pincode):
        if pincode == "1234":
            return

        if authorize_error is not None:
            raise authorize_error

    mock_remote.authorize_pin_code = authorize_pin_code

    mock_remote.get_device_info = Mock(
        return_value=MOCK_DEVICE_INFO if device_info is Undefined else device_info
    )

    mock_remote.send_key = Mock()

    mock_remote.get_mute = Mock(return_value=False)
    mock_remote.get_volume = Mock(return_value=100)

    mock_remote.list_inputs = Mock(return_value=list(MOCK_INPUTS))
    mock_remote.get_input = Mock(return_value=MOCK_INPUTS[0])

    def set_input(input_name, timeout=5):
        mock_remote.get_input.return_value = input_name

    mock_remote.set_input = Mock(side_effect=set_input)

    return mock_remote


@pytest.fixture(name="mock_remote")
def mock_remote_fixture():
    """Patch the library remote."""
    mock_remote = get_mock_remote()

    with patch(
        "homeassistant.components.panasonic_viera.RemoteControl",
        return_value=mock_remote,
    ):
        yield mock_remote


@pytest.fixture
async def init_integration(hass: HomeAssistant, mock_remote: Mock) -> MockConfigEntry:
    """Set up the Panasonic Viera integration for testing."""

    mock_entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=MOCK_DEVICE_INFO[ATTR_UDN],
        data={**MOCK_CONFIG_DATA, **MOCK_ENCRYPTION_DATA, **MOCK_DEVICE_INFO},
    )

    mock_entry.add_to_hass(hass)

    await hass.config_entries.async_setup(mock_entry.entry_id)
    await hass.async_block_till_done()

    return mock_entry


LEGACY_INPUT_SOURCES = {"Apple TV": "HDMI2", "Cast": "HDMI3"}


@pytest.fixture
async def legacy_entry(hass: HomeAssistant, mock_remote: Mock) -> MockConfigEntry:
    """Set up explicit sources on a TV without PAC input discovery."""
    mock_remote.list_inputs.side_effect = SOAPError()
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=MOCK_DEVICE_INFO[ATTR_UDN],
        data={**MOCK_CONFIG_DATA, ATTR_DEVICE_INFO: MOCK_DEVICE_INFO},
        options={CONF_INPUT_SOURCES: LEGACY_INPUT_SOURCES},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


@dataclass
class WakeFlow:
    """Hold an HA wake action open without sending physical commands."""

    entry: MockConfigEntry
    started: asyncio.Event = field(default_factory=asyncio.Event)
    release: asyncio.Event = field(default_factory=asyncio.Event)
    cancelled: asyncio.Event = field(default_factory=asyncio.Event)
    calls: int = 0
    failure: Exception | None = None


@pytest.fixture
async def wake_flow(hass: HomeAssistant, mock_remote: Mock) -> AsyncGenerator[WakeFlow]:
    """Configure the real action path with a controlled, mocked wake service."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=MOCK_DEVICE_INFO[ATTR_UDN],
        data={
            **MOCK_CONFIG_DATA,
            ATTR_DEVICE_INFO: MOCK_DEVICE_INFO,
            CONF_ON_ACTION: [{"action": "test.wake"}],
        },
        options={CONF_INPUT_SOURCES: LEGACY_INPUT_SOURCES},
    )
    flow = WakeFlow(entry)

    async def wake(call: ServiceCall) -> None:
        flow.calls += 1
        flow.started.set()
        try:
            await flow.release.wait()
        except asyncio.CancelledError:
            flow.cancelled.set()
            raise
        if flow.failure is not None:
            raise flow.failure

    hass.services.async_register("test", "wake", wake)
    mock_remote.get_mute.side_effect = SOAPError()
    mock_remote.list_inputs.side_effect = SOAPError()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    yield flow
    flow.release.set()
    await hass.config_entries.async_unload(entry.entry_id)
