"""The Panasonic Viera integration."""

import asyncio
from collections.abc import Callable
from functools import partial
from http.client import HTTPException
import logging
from typing import Any
from urllib.error import HTTPError, URLError
from uuid import UUID

from panasonic_viera import EncryptionRequired, Keys, RemoteControl, SOAPError
import probatio

from homeassistant.components.media_player import MediaPlayerState, MediaType
from homeassistant.config_entries import SOURCE_IMPORT, ConfigEntry
from homeassistant.const import CONF_HOST, CONF_MAC, CONF_NAME, CONF_PORT, Platform
from homeassistant.core import Context, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.script import Script
from homeassistant.helpers.typing import ConfigType

from .const import (
    ATTR_DEVICE_INFO,
    ATTR_UDN,
    CONF_APP_ID,
    CONF_ENCRYPTION_KEY,
    CONF_INPUT_SOURCES,
    CONF_ON_ACTION,
    DEFAULT_NAME,
    DEFAULT_PORT,
    DOMAIN,
    INPUT_COMMANDS,
)

type PanasonicVieraConfigEntry = ConfigEntry[Remote]

_LOGGER = logging.getLogger(__name__)

# Bound optimistic power reporting; normal entity polling confirms readiness.
POWER_TRANSITION_TIMEOUT = 75

CONFIG_SCHEMA = probatio.Schema(
    {
        DOMAIN: probatio.All(
            probatio.EnsureList(),
            [
                probatio.Schema(
                    {
                        probatio.Required(CONF_HOST): cv.string,
                        probatio.Optional(CONF_NAME, default=DEFAULT_NAME): cv.string,
                        probatio.Optional(
                            CONF_PORT, default=DEFAULT_PORT
                        ): probatio.Port(),
                        probatio.Optional(CONF_ON_ACTION): cv.SCRIPT_SCHEMA,
                    }
                )
            ],
        )
    },
    extra=probatio.ALLOW_EXTRA,
)

PLATFORMS = [Platform.BUTTON, Platform.MEDIA_PLAYER, Platform.REMOTE]


def mac_from_udn(udn: str) -> str | None:
    """Return the MAC address a UDN is built from, if any.

    Panasonic TVs use time-based UUIDs (RFC 4122 version 1), whose node field
    is the MAC address of the device, e.g. uuid:4D454930-0100-1000-8001-D8AFF1123456
    for a TV whose Ethernet MAC address is D8:AF:F1:12:34:56.
    """
    try:
        uuid = UUID(udn.removeprefix("uuid:"))
    except ValueError:
        return None
    # A node that is not a MAC address has the multicast bit set (RFC 4122 §4.5)
    if uuid.version != 1 or not uuid.node or uuid.node & (1 << 40):
        return None
    return format_mac(f"{uuid.node:012x}")


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up Panasonic Viera from configuration.yaml."""
    if DOMAIN not in config:
        return True

    for conf in config[DOMAIN]:
        hass.async_create_task(
            hass.config_entries.flow.async_init(
                DOMAIN, context={"source": SOURCE_IMPORT}, data=conf
            )
        )

    return True


async def async_setup_entry(
    hass: HomeAssistant, config_entry: PanasonicVieraConfigEntry
) -> None:
    """Set up Panasonic Viera from a config entry."""
    config = config_entry.data

    host = config[CONF_HOST]
    port = config[CONF_PORT]

    if (on_action := config[CONF_ON_ACTION]) is not None:
        on_action = Script(hass, on_action, config[CONF_NAME], DOMAIN)

    params = {}
    if CONF_APP_ID in config and CONF_ENCRYPTION_KEY in config:
        params["app_id"] = config[CONF_APP_ID]
        params["encryption_key"] = config[CONF_ENCRYPTION_KEY]

    remote = Remote(
        hass,
        host,
        port,
        on_action,
        input_sources=config_entry.options.get(CONF_INPUT_SOURCES),
        **params,
    )
    await remote.async_create_remote_control(during_setup=True)

    config_entry.runtime_data = remote
    config_entry.async_on_unload(remote.async_shutdown)

    # Add device_info to older config entries
    if ATTR_DEVICE_INFO not in config or config[ATTR_DEVICE_INFO] is None:
        device_info = await remote.async_get_device_info()
        unique_id = config_entry.unique_id
        if device_info is None:
            _LOGGER.error(
                "Couldn't gather device info; Please restart Home Assistant with your"
                " TV turned on and connected to your network"
            )
        else:
            unique_id = device_info[ATTR_UDN]
        hass.config_entries.async_update_entry(
            config_entry,
            unique_id=unique_id,
            data={**config, ATTR_DEVICE_INFO: device_info},
        )

    if (
        CONF_MAC not in config_entry.data
        and (device_info := config_entry.data[ATTR_DEVICE_INFO]) is not None
        and (mac := mac_from_udn(device_info[ATTR_UDN])) is not None
    ):
        hass.config_entries.async_update_entry(
            config_entry, data={**config_entry.data, CONF_MAC: mac}
        )

    await hass.config_entries.async_forward_entry_setups(config_entry, PLATFORMS)


async def async_unload_entry(
    hass: HomeAssistant, config_entry: PanasonicVieraConfigEntry
) -> None:
    """Unload a config entry."""
    await hass.config_entries.async_unload_platforms_or_raise(config_entry, PLATFORMS)


class Remote:
    """The Remote class.

    It stores the TV properties and the remote control
    connection itself.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        host: str,
        port: int,
        on_action: Script | None = None,
        app_id: str | None = None,
        encryption_key: str | None = None,
        input_sources: dict[str, str] | None = None,
    ) -> None:
        """Initialize the Remote class."""
        self._hass = hass

        self._host = host
        self._port = port

        self._on_action = on_action

        self._app_id = app_id
        self._encryption_key = encryption_key
        self._input_sources = input_sources or {}
        self._io_lock = asyncio.Lock()
        self._power_lock = asyncio.Lock()
        self._power_request = 0
        self._closed = False
        self._power_target: MediaPlayerState | None = None
        self._cancel_power_timeout: Callable[[], None] | None = None
        self._power_settled = asyncio.Event()
        self._power_settled.set()
        self._network_ready = asyncio.Event()
        self._state_listeners: set[Callable[[], None]] = set()
        self._last_notified_state: tuple[
            MediaPlayerState | None, bool, str | None, MediaPlayerState | None
        ] = (
            None,
            False,
            None,
            None,
        )

        self._control: RemoteControl | None = None
        self.state: MediaPlayerState | None = None
        self.available: bool = False
        self.volume: float = 0
        self.muted: bool = False
        self.playing: bool = True
        # Input selection relies on the optional PAC service of the TV.
        # None until probed, an empty list when the TV does not support it.
        self.source_list: list[str] | None = (
            list(self._input_sources) if self._input_sources else None
        )
        self.source: str | None = None

    @property
    def source_is_assumed(self) -> bool:
        """Return whether inputs are explicitly mapped rather than reported."""
        return bool(self._input_sources)

    @property
    def reported_state(self) -> MediaPlayerState | None:
        """Keep the requested power visible while the network catches up."""
        return self._power_target or self.state

    @property
    def network_ready(self) -> bool:
        """Return observed readiness, independently of optimistic power."""
        return self.available and self.state is MediaPlayerState.ON

    @property
    def power_transition(self) -> str | None:
        """Describe an unconfirmed power request."""
        if self._power_target is None:
            return None
        return "starting" if self._power_target is MediaPlayerState.ON else "stopping"

    @callback
    def _async_finish_power_transition(self) -> None:
        """Release pending controls without sending or retrying any command."""
        if self._cancel_power_timeout is not None:
            self._cancel_power_timeout()
            self._cancel_power_timeout = None
        self._power_target = None
        self._power_settled.set()

    @callback
    def _async_start_power_transition(self, target: MediaPlayerState) -> None:
        """Publish intent until observation agrees or the bounded guard expires."""
        self._power_target = target
        self._power_settled.clear()

        @callback
        def expired(_now: Any) -> None:
            _LOGGER.warning(
                "TV power %s was not confirmed within %s seconds",
                target,
                POWER_TRANSITION_TIMEOUT,
            )
            self._async_finish_power_transition()
            self._async_notify_state_listeners()

        self._cancel_power_timeout = async_call_later(
            self._hass, POWER_TRANSITION_TIMEOUT, expired
        )
        self._async_notify_state_listeners()

    async def async_shutdown(self) -> None:
        """Release transition waiters and stop the entry-owned wake action."""
        self._closed = True
        self._async_finish_power_transition()
        if self._on_action is not None:
            await self._on_action.async_stop()

    async def _async_wait_for_network(self) -> None:
        """Defer early controls only while an explicit On request is pending."""
        if self._power_target is MediaPlayerState.ON and not self.network_ready:
            ready = asyncio.create_task(self._network_ready.wait())
            settled = asyncio.create_task(self._power_settled.wait())
            try:
                await asyncio.wait(
                    {ready, settled}, return_when=asyncio.FIRST_COMPLETED
                )
            finally:
                ready.cancel()
                settled.cancel()
                await asyncio.gather(ready, settled, return_exceptions=True)
        if (
            self._closed
            or not self.network_ready
            or self._power_target is MediaPlayerState.OFF
            or self._control is None
        ):
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="tv_off"
            )

    @callback
    def async_add_state_listener(
        self, listener: Callable[[], None]
    ) -> Callable[[], None]:
        """Subscribe to shared power/availability changes without extra polling."""
        self._state_listeners.add(listener)

        @callback
        def remove_listener() -> None:
            self._state_listeners.discard(listener)

        return remove_listener

    @callback
    def _async_notify_state_listeners(self) -> None:
        """Publish changes to entities sharing this connection."""
        if self.network_ready:
            self._network_ready.set()
        else:
            self._network_ready.clear()
        if self._power_target is not None and self._power_target is self.state:
            self._async_finish_power_transition()
        current = (self.state, self.available, self.source, self._power_target)
        if current == self._last_notified_state:
            return
        self._last_notified_state = current
        for listener in tuple(self._state_listeners):
            listener()

    async def async_create_remote_control(self, during_setup: bool = False) -> None:
        """Create remote control."""
        try:
            params = {}
            if self._app_id and self._encryption_key:
                params["app_id"] = self._app_id
                params["encryption_key"] = self._encryption_key

            async with self._io_lock:
                self._control = await self._hass.async_add_executor_job(
                    partial(RemoteControl, self._host, self._port, **params)
                )

            if during_setup:
                await self.async_update()
        except (URLError, SOAPError, OSError, HTTPException) as err:
            _LOGGER.debug("Could not establish remote connection: %s", err)
            self._control = None
            self.state = MediaPlayerState.OFF
            self.available = self._on_action is not None
        except Exception:
            _LOGGER.exception("An unknown error occurred")
            self._control = None
            self.state = MediaPlayerState.OFF
            self.available = self._on_action is not None
        finally:
            self._async_notify_state_listeners()

    async def async_update(self) -> None:
        """Update device data."""
        if self._control is None:
            await self.async_create_remote_control()
            return

        await self._handle_errors(self._update, update_state=True)

    def _update(self) -> None:
        """Retrieve the latest data."""
        assert self._control is not None
        self.muted = self._control.get_mute()
        self.volume = self._control.get_volume() / 100
        self._update_source()

    def _update_source(self) -> None:
        """Retrieve the available inputs and the current one, if supported."""
        assert self._control is not None
        if self._input_sources:
            return
        if self.source_list is None:
            try:
                self.source_list = self._control.list_inputs()
            except SOAPError, HTTPError:
                # TVs without the optional PAC service answer with an HTTP error
                _LOGGER.debug("Input selection is not supported by the TV")
                self.source_list = []
        if self.source_list:
            self.source = self._control.get_input()

    async def async_select_source(self, source: str) -> None:
        """Select the input of the TV."""
        if self._input_sources:
            if source not in self._input_sources:
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="invalid_source"
                )
            await self.async_send_control_key(
                INPUT_COMMANDS[self._input_sources[source]]
            )
            self.source = source
            self._async_notify_state_listeners()
            return
        await self._async_wait_for_network()
        assert self._control is not None
        await self._handle_errors(self._control.set_input, source)
        self.source = source

    async def async_send_key(self, key: Keys | str) -> None:
        """Send a key to the TV and handle exceptions."""
        try:
            key = getattr(Keys, key.upper())
        except AttributeError, TypeError:
            key = getattr(key, "value", key)

        assert self._control is not None
        await self._handle_errors(self._control.send_key, key)

    async def async_send_control_key(self, key: Keys) -> None:
        """Send a navigation/input key only while network control is online."""
        await self._async_wait_for_network()
        await self.async_send_key(key)
        if self.state is not MediaPlayerState.ON or not self.available:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="command_failed"
            )

    async def async_turn_on(self, context: Context | None) -> None:
        """Turn on the TV."""
        self._power_request += 1
        request = self._power_request
        if self._power_target is MediaPlayerState.ON:
            return
        async with self._power_lock:
            await self._power_settled.wait()
            if self._closed or request != self._power_request:
                return
            if self.state is MediaPlayerState.ON:
                return
            self._async_start_power_transition(MediaPlayerState.ON)
            try:
                if self._on_action is not None:
                    await self._on_action.async_run(context=context)
                else:
                    await self.async_send_key(Keys.POWER)
                await self.async_update()
            except Exception, asyncio.CancelledError:
                self._async_finish_power_transition()
                self._async_notify_state_listeners()
                raise

    async def async_turn_off(self) -> None:
        """Turn off the TV."""
        self._power_request += 1
        request = self._power_request
        if self._power_target is MediaPlayerState.OFF:
            return
        async with self._power_lock:
            await self._power_settled.wait()
            if self._closed or request != self._power_request:
                return
            if self.state is MediaPlayerState.OFF:
                return
            self._async_start_power_transition(MediaPlayerState.OFF)
            try:
                await self.async_send_key(Keys.POWER)
            except HomeAssistantError:
                # Shutdown can close the response after accepting POWER. A read
                # is safe; retransmitting the toggle is not.
                await self.async_update()
                await self._power_settled.wait()
                if self.reported_state is not MediaPlayerState.OFF:
                    raise

    async def async_set_mute(self, enable: bool) -> None:
        """Set mute based on 'enable'."""
        assert self._control is not None
        await self._handle_errors(self._control.set_mute, enable)

    async def async_set_volume(self, volume: float) -> None:
        """Set volume level, range 0..1."""
        assert self._control is not None
        volume = int(volume * 100)
        await self._handle_errors(self._control.set_volume, volume)

    async def async_play_media(self, media_type: MediaType, media_id: str) -> None:
        """Play media."""
        assert self._control is not None
        _LOGGER.debug("Play media: %s (%s)", media_id, media_type)
        await self._handle_errors(self._control.open_webpage, media_id)

    async def async_get_device_info(self) -> dict[str, Any] | None:
        """Return device info."""
        if self._control is None:
            return None
        device_info = await self._handle_errors(
            self._control.get_device_info, update_state=True
        )
        _LOGGER.debug("Fetched device info: %s", str(device_info))
        return device_info

    async def async_fetch_device_info(self) -> dict[str, Any] | None:
        """Return the description the TV serves now, None when it is unreachable.

        Unlike async_get_device_info, this leaves the state the entities report
        alone, so a failed fetch cannot mark the TV off.
        """
        if self._control is None:
            await self.async_create_remote_control()
            if self._control is None:
                return None
        try:
            async with self._io_lock:
                device_info = await self._hass.async_add_executor_job(
                    self._control.get_device_info
                )
        except OSError as err:
            _LOGGER.error("Could not fetch the device description: %s", err)
            return None
        else:
            return device_info

    async def _handle_errors[_R, *_Ts](
        self, func: Callable[[*_Ts], _R], *args: *_Ts, update_state: bool = False
    ) -> _R | None:
        """Handle errors from func, set available and reconnect if needed."""
        try:
            async with self._io_lock:
                result = await self._hass.async_add_executor_job(func, *args)
        except EncryptionRequired as err:
            _LOGGER.error(
                "The connection couldn't be encrypted. Please reconfigure your TV"
            )
            self.available = False
            if not update_state:
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="command_failed"
                ) from err
            return None
        except (SOAPError, HTTPError) as err:
            _LOGGER.debug("An error occurred: %s", err)
            if not update_state:
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="command_failed"
                ) from err
            self.state = MediaPlayerState.OFF
            self.available = True
            await self.async_create_remote_control()
            return None
        except (URLError, OSError, HTTPException) as err:
            _LOGGER.debug("An error occurred: %s", err)
            if not update_state:
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="command_failed"
                ) from err
            self.state = MediaPlayerState.OFF
            self.available = self._on_action is not None
            await self.async_create_remote_control()
            return None
        except Exception as err:
            _LOGGER.exception("An unknown error occurred")
            if not update_state:
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="command_failed"
                ) from err
            self.state = MediaPlayerState.OFF
            self.available = self._on_action is not None
            return None
        else:
            if update_state:
                self.state = MediaPlayerState.ON
                self.available = True
            return result
        finally:
            self._async_notify_state_listeners()
