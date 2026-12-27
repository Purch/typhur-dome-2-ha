"""The Typhur integration."""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_EMAIL,
    CONF_PASSWORD,
    EVENT_HOMEASSISTANT_STOP,
    Platform,
)
from homeassistant.core import Event, HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import TyphurApiClient, TyphurAuthError, TyphurApiError
from .const import CONF_COUNTRY, CONF_REGION, DEFAULT_COUNTRY_BY_REGION
from .coordinator import TyphurCoordinator

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.BINARY_SENSOR]

type TyphurConfigEntry = ConfigEntry[TyphurCoordinator]


async def _async_start(coordinator: TyphurCoordinator) -> None:
    """Start the coordinator; release its connections if that fails."""
    try:
        await coordinator.async_setup()
        await coordinator.async_config_entry_first_refresh()
    except BaseException:
        await coordinator.async_shutdown()
        raise


async def async_setup_entry(hass: HomeAssistant, entry: TyphurConfigEntry) -> bool:
    """Set up Typhur from a config entry."""
    api = TyphurApiClient(
        async_get_clientsession(hass),
        email=entry.data[CONF_EMAIL],
        password=entry.data[CONF_PASSWORD],
        region=entry.data[CONF_REGION],
        country=entry.data.get(
            CONF_COUNTRY, DEFAULT_COUNTRY_BY_REGION[entry.data[CONF_REGION]]
        ),
    )

    coordinator = TyphurCoordinator(hass, entry, api)

    try:
        await _async_start(coordinator)
    except (ConfigEntryAuthFailed, ConfigEntryNotReady):
        raise
    except TyphurAuthError as err:
        raise ConfigEntryAuthFailed(str(err)) from err
    except TyphurApiError as err:
        raise ConfigEntryNotReady(str(err)) from err
    except Exception as err:  # noqa: BLE001
        _LOGGER.exception("Unexpected error setting up Typhur entry")
        raise ConfigEntryNotReady(str(err)) from err

    entry.runtime_data = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    async def _async_stop(_event: Event) -> None:
        """Disconnect on shutdown; HA does not unload entries then."""
        await coordinator.async_shutdown()

    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _async_stop)
    )

    return True


async def async_unload_entry(hass: HomeAssistant, entry: TyphurConfigEntry) -> bool:
    """Unload a Typhur config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        await entry.runtime_data.async_shutdown()
    return unload_ok
