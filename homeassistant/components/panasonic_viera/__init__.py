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


class _RequestSuperseded(Exception):
    """A later user request made a queued input obsolete."""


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
        self._requested_power: MediaPlayerState | None = None
        self._cancel_power_timeout: Callable[[], None] | None = None
        self._power_settled = asyncio.Event()
        self._power_settled.set()
        self._changed = asyncio.Event()
        self._source_epoch = 0
        self._source_request = 0
        self._source_request_epoch = 0
        self.requested_source: str | None = None
        self.source_request_status: str | None = None
        self._state_listeners: set[Callable[[], None]] = set()
        self._last_notified_state: tuple[Any, ...] | None = None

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
        return self._requested_power or self.state

    @property
    def reported_source(self) -> str | None:
        """Keep a queued choice visible without treating it as sent or confirmed."""
        if (
            self.source_is_assumed
            and self.source_request_status in ("queued", "sending")
            and self._source_request_epoch == self._source_epoch
            and not self._closed
            and self._requested_power is not MediaPlayerState.OFF
        ):
            return self.requested_source
        return self.source

    @property
    def network_ready(self) -> bool:
        """Return observed readiness, independently of optimistic power."""
        return self.available and self.state is MediaPlayerState.ON

    @property
    def power_transition(self) -> str | None:
        """Describe an unconfirmed power request."""
        if self._requested_power is None:
            return None
        return (
            "starting" if self._requested_power is MediaPlayerState.ON else "stopping"
        )

    @callback
    def _async_finish_power_transition(self) -> None:
        """Release pending controls without sending or retrying any command."""
        if self._cancel_power_timeout is not None:
            self._cancel_power_timeout()
            self._cancel_power_timeout = None
        previous = self._power_target
        self._power_target = None
        if self._requested_power in (previous, self.state):
            self._requested_power = None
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
        self._source_epoch += 1
        self._requested_power = None
        self._async_finish_power_transition()
        self._async_notify_state_listeners()
        if self._on_action is not None:
            await self._on_action.async_stop()
        # Do not let a reloaded entry race work still running in the executor.
        async with self._io_lock:
            pass

    async def _async_wait_for_network(
        self, before_call: Callable[[], None] | None = None
    ) -> None:
        """Defer controls until the requested power operation has settled."""
        while (
            (self._power_target is not None or self._requested_power is not None)
            and not self._closed
            and self._requested_power is not MediaPlayerState.OFF
        ):
            if before_call is not None:
                before_call()
            await self._changed.wait()
        if before_call is not None:
            before_call()
        if (
            self._closed
            or not self.network_ready
            or self._requested_power is MediaPlayerState.OFF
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
        if self._power_target is not None and self._power_target is self.state:
            self._async_finish_power_transition()
        if self._power_target is None and self._requested_power is self.state:
            self._requested_power = None
        self._changed.set()
        self._changed = asyncio.Event()
        current = (
            self.state,
            self.available,
            self.source,
            self._power_target,
            self._requested_power,
            self.requested_source,
            self.source_request_status,
        )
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

            self._control = await self._async_client_call(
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
        if self._input_sources and source not in self._input_sources:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="invalid_source"
            )
        self._source_request += 1
        request, epoch = self._source_request, self._source_epoch
        self._source_request_epoch = epoch
        self.requested_source = source
        self.source_request_status = "queued"
        self._async_notify_state_listeners()
        wire_started = False

        @callback
        def still_current() -> None:
            if self._closed:
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="command_failed"
                )
            if request != self._source_request or epoch != self._source_epoch:
                raise _RequestSuperseded
            if self._requested_power is MediaPlayerState.OFF:
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="tv_off"
                )

        @callback
        def before_send() -> None:
            nonlocal wire_started
            still_current()
            wire_started = True

        try:
            await self._async_wait_for_network(still_current)
            self.source_request_status = "sending"
            self._async_notify_state_listeners()
            if self._input_sources:
                await self.async_send_key(
                    INPUT_COMMANDS[self._input_sources[source]],
                    before_call=before_send,
                )
            else:
                assert self._control is not None
                await self._handle_errors(
                    self._control.set_input, source, before_call=before_send
                )
        except _RequestSuperseded:
            if request == self._source_request:
                self.source_request_status = "cancelled"
            return
        except asyncio.CancelledError:
            if request == self._source_request:
                self.source_request_status = (
                    "uncertain" if wire_started else "cancelled"
                )
            raise
        except HomeAssistantError:
            if request == self._source_request:
                self.source_request_status = "failed"
            raise
        else:
            self.source = source
            if request == self._source_request:
                self.source_request_status = (
                    "sent" if self._input_sources else "confirmed"
                )
        finally:
            self._async_notify_state_listeners()

    async def async_send_key(
        self, key: Keys | str, *, before_call: Callable[[], None] | None = None
    ) -> None:
        """Send a key to the TV and handle exceptions."""
        try:
            key = getattr(Keys, key.upper())
        except AttributeError, TypeError:
            key = getattr(key, "value", key)

        assert self._control is not None
        await self._handle_errors(self._control.send_key, key, before_call=before_call)

    async def async_send_control_key(self, key: Keys) -> None:
        """Send a navigation/input key only while network control is online."""
        await self._async_wait_for_network()
        await self.async_send_key(key)
        if self.state is not MediaPlayerState.ON or not self.available:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="command_failed"
            )

    async def async_turn_on(self, context: Context | None) -> None:
        """Request On without repeating an in-progress wake."""
        await self._async_set_power(MediaPlayerState.ON, context)

    async def async_turn_off(self) -> None:
        """Request Off without racing an in-progress wake or shutdown."""
        await self._async_set_power(MediaPlayerState.OFF, None)

    async def _async_set_power(
        self, target: MediaPlayerState, context: Context | None
    ) -> None:
        """Keep latest intent separate from a serialized physical operation."""
        self._power_request += 1
        request = self._power_request
        self._requested_power = target
        if target is MediaPlayerState.OFF:
            self._source_epoch += 1
        self._async_notify_state_listeners()
        if self._power_target is target:
            return
        started = False
        deadline: asyncio.Timeout | None = None
        try:
            async with self._power_lock:
                await self._power_settled.wait()
                if self._closed or request != self._power_request:
                    return
                if self.state is target:
                    self._async_notify_state_listeners()
                    return
                self._async_start_power_transition(target)
                started = True
                if target is MediaPlayerState.ON:
                    deadline = asyncio.timeout(POWER_TRANSITION_TIMEOUT)
                    async with deadline:
                        if self._on_action is not None:
                            await self._on_action.async_run(context=context)
                        else:
                            await self.async_send_key(Keys.POWER)
                        await self.async_update()
                else:
                    try:
                        await self.async_send_key(Keys.POWER)
                    except HomeAssistantError:
                        # A dropped shutdown response can follow an applied toggle.
                        await self.async_update()
                        await self._power_settled.wait()
                        if self.reported_state is not MediaPlayerState.OFF:
                            raise
        except TimeoutError as err:
            if deadline is None or not deadline.expired():
                self._async_notify_state_listeners()
                raise
            self._async_finish_power_transition()
            self._async_notify_state_listeners()
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="power_unconfirmed"
            ) from err
        except asyncio.CancelledError:
            if not started and request == self._power_request:
                self._requested_power = self._power_target
            if started and target is MediaPlayerState.ON:
                self._source_epoch += 1
            # Once started, the toggle may have reached the TV. Existing polling
            # or the deadline must resolve it before another toggle is allowed.
            self._async_notify_state_listeners()
            raise
        except Exception:
            self._async_notify_state_listeners()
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
            device_info = await self._async_client_call(self._control.get_device_info)
        except OSError as err:
            _LOGGER.error("Could not fetch the device description: %s", err)
            return None
        else:
            return device_info

    async def _async_client_call[_R, *_Ts](
        self,
        func: Callable[[*_Ts], _R],
        *args: *_Ts,
        before_call: Callable[[], None] | None = None,
    ) -> _R:
        """Keep the client serialized until executor work actually completes."""
        async with self._io_lock:
            if self._closed:
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="command_failed"
                )
            if before_call is not None:
                before_call()
            job = asyncio.ensure_future(self._hass.async_add_executor_job(func, *args))
            cancelled = False
            while True:
                try:
                    result = await asyncio.shield(job)
                except asyncio.CancelledError:
                    if job.cancelled():
                        raise
                    cancelled = True
                except Exception:
                    if cancelled:
                        raise asyncio.CancelledError from None
                    raise
                else:
                    break
            if cancelled:
                raise asyncio.CancelledError
            return result

    async def _handle_errors[_R, *_Ts](
        self,
        func: Callable[[*_Ts], _R],
        *args: *_Ts,
        update_state: bool = False,
        before_call: Callable[[], None] | None = None,
    ) -> _R | None:
        """Handle errors from func, set available and reconnect if needed."""
        try:
            result = await self._async_client_call(func, *args, before_call=before_call)
        except _RequestSuperseded, HomeAssistantError:
            raise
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
