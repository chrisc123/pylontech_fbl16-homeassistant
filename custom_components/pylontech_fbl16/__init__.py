"""The Pylontech FB-L-16 Battery integration."""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS, EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant

from .const import CONF_DEVICE_KEY
from .coordinator import Fbl16DataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.BINARY_SENSOR]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Pylontech FB-L-16 from a config entry."""
    address: str = entry.data[CONF_ADDRESS]
    device_key: str = entry.data[CONF_DEVICE_KEY]

    coordinator = Fbl16DataUpdateCoordinator(
        hass=hass,
        address=address,
        device_key=device_key,
        name=entry.title,
        config_entry_id=entry.entry_id,
    )

    # Store coordinator on runtime_data (modern HA standard)
    entry.runtime_data = coordinator

    # Start persistent BLE telemetry stream task in background
    await coordinator.async_start_streaming()

    # Cleanly release the battery's single BLE slot on Home Assistant shutdown
    async def _async_stop(_event: Event) -> None:
        await coordinator.async_stop_streaming()

    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _async_stop)
    )

    # Forward setup to sensor and binary_sensor platforms
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        coordinator: Fbl16DataUpdateCoordinator = entry.runtime_data
        await coordinator.async_stop_streaming()

    return unload_ok
