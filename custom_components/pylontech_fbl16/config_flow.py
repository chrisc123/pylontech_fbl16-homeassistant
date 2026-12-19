"""Config flow for Pylontech FB-L-16 integration."""

from __future__ import annotations

import logging
import re
from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.components.bluetooth import (
    BluetoothServiceInfoBleak,
    async_discovered_service_info,
)
from homeassistant.const import CONF_ADDRESS
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers.device_registry import format_mac

from .const import CONF_DEVICE_KEY, CONF_PRODUCT_KEY, DOMAIN
from .quectel_codec import extract_quec_info_from_manufacturer_data

_LOGGER = logging.getLogger(__name__)

PYLONTECH_NAME_PREFIXES = ("PY_FBL16_", "PY_Fidus_", "PY_UF5000_", "PY_FB-L", "PY_")
_MAC_RE = re.compile(r"^[0-9A-F]{2}(:[0-9A-F]{2}){5}$")


def _normalize_mac(address: str) -> str:
    """Normalize a BLE MAC address to uppercase colon-separated format."""
    return format_mac(address.strip()).upper()


def _is_valid_mac(address: str) -> bool:
    """Return True if address is a valid 6-octet colon-separated MAC."""
    return bool(_MAC_RE.match(address))


class Fbl16ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Pylontech FB-L-16."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._discovery_info: BluetoothServiceInfoBleak | None = None
        self._discovered_device_key: str = ""
        self._discovered_product_key: str = ""

    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> FlowResult:
        """Handle discovery via Bluetooth advertisements."""
        name = discovery_info.name or ""
        if not name.startswith(PYLONTECH_NAME_PREFIXES):
            return self.async_abort(reason="not_supported")

        address = _normalize_mac(discovery_info.address)
        await self.async_set_unique_id(address)
        self._abort_if_unique_id_configured()

        self._discovery_info = discovery_info
        adv_info = extract_quec_info_from_manufacturer_data(discovery_info.manufacturer_data)
        if adv_info:
            self._discovered_device_key = adv_info.dk
            self._discovered_product_key = adv_info.pk

        self.context["title_placeholders"] = {"name": name or address}
        return await self.async_step_bluetooth_confirm()

    async def async_step_bluetooth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Confirm discovery of a Pylontech battery."""
        assert self._discovery_info is not None

        errors: dict[str, str] = {}
        address = _normalize_mac(self._discovery_info.address)
        name = self._discovery_info.name or address

        if user_input is not None:
            dk = user_input.get(CONF_DEVICE_KEY, self._discovered_device_key).strip()
            if not dk:
                errors[CONF_DEVICE_KEY] = "invalid_device_key"
            else:
                return self.async_create_entry(
                    title=name,
                    data={
                        CONF_ADDRESS: address,
                        CONF_DEVICE_KEY: dk,
                        CONF_PRODUCT_KEY: self._discovered_product_key,
                    },
                )

        return self.async_show_form(
            step_id="bluetooth_confirm",
            description_placeholders={"name": name},
            errors=errors,
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_DEVICE_KEY,
                        default=self._discovered_device_key,
                    ): str,
                }
            ),
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle manual user addition of a Pylontech battery."""
        errors: dict[str, str] = {}

        # Build lookup of discovered Pylontech batteries keyed by normalized MAC
        discovered: dict[str, tuple[str, str, str]] = {}
        configured_ids = self._async_current_ids()
        for info in async_discovered_service_info(self.hass):
            if (info.name or "").startswith(PYLONTECH_NAME_PREFIXES):
                norm_addr = _normalize_mac(info.address)
                adv_info = extract_quec_info_from_manufacturer_data(info.manufacturer_data)
                dk = adv_info.dk if adv_info else ""
                pk = adv_info.pk if adv_info else ""
                discovered[norm_addr] = (info.name or f"FB-L-16 ({norm_addr})", dk, pk)

        if user_input is not None:
            address = _normalize_mac(user_input[CONF_ADDRESS])
            if not _is_valid_mac(address):
                errors[CONF_ADDRESS] = "invalid_address"
            else:
                disc_name, disc_dk, disc_pk = discovered.get(
                    address, (f"FB-L-16 ({address})", "", "")
                )
                dk = (user_input.get(CONF_DEVICE_KEY) or disc_dk).strip()
                pk = (user_input.get(CONF_PRODUCT_KEY) or disc_pk).strip()
                if not dk:
                    errors[CONF_DEVICE_KEY] = "invalid_device_key"
                else:
                    await self.async_set_unique_id(address)
                    self._abort_if_unique_id_configured()
                    return self.async_create_entry(
                        title=disc_name,
                        data={
                            CONF_ADDRESS: address,
                            CONF_DEVICE_KEY: dk,
                            CONF_PRODUCT_KEY: pk,
                        },
                    )

        # Pre-populate defaults with the first unconfigured discovered battery, if any
        default_addr = ""
        default_dk = ""
        default_pk = ""
        for norm_addr, (_name, dk, pk) in discovered.items():
            if norm_addr not in configured_ids:
                default_addr = norm_addr
                default_dk = dk
                default_pk = pk
                break

        schema = vol.Schema(
            {
                vol.Required(CONF_ADDRESS, default=default_addr): str,
                vol.Optional(CONF_DEVICE_KEY, default=default_dk): str,
                vol.Optional(CONF_PRODUCT_KEY, default=default_pk): str,
            }
        )

        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)
