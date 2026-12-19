"""The Pylontech FB-L-16 Battery integration."""

from __future__ import annotations

import logging

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS, EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse

from .const import CONF_DEVICE_KEY, DOMAIN, SERVICE_REQUEST_TELEMETRY
from .coordinator import Fbl16DataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.BINARY_SENSOR]

REQUEST_TELEMETRY_SCHEMA = vol.Schema(
    {
        vol.Optional("ttlv_ids", default=[33]): [vol.Coerce(int)],
        vol.Optional("timeout", default=5.0): vol.All(
            vol.Coerce(float), vol.Range(min=1.0, max=15.0)
        ),
    }
)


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

    # Register diagnostic on-demand TTLV read service once
    if not hass.services.has_service(DOMAIN, SERVICE_REQUEST_TELEMETRY):

        async def _async_handle_request_telemetry(call: ServiceCall) -> ServiceResponse:
            ttlv_ids: list[int] = call.data["ttlv_ids"]
            timeout: float = call.data["timeout"]
            results: dict[str, dict] = {}
            for loaded_entry in hass.config_entries.async_loaded_entries(DOMAIN):
                coord: Fbl16DataUpdateCoordinator = loaded_entry.runtime_data
                results[coord.address] = await coord.async_request_telemetry(
                    ttlv_ids=ttlv_ids, timeout=timeout
                )
            return {"results": results}

        hass.services.async_register(
            DOMAIN,
            SERVICE_REQUEST_TELEMETRY,
            _async_handle_request_telemetry,
            schema=REQUEST_TELEMETRY_SCHEMA,
            supports_response=SupportsResponse.OPTIONAL,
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
        if not hass.config_entries.async_loaded_entries(DOMAIN):
            hass.services.async_remove(DOMAIN, SERVICE_REQUEST_TELEMETRY)

    return unload_ok
