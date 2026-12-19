"""Coordinator for Pylontech FB-L-16 battery telemetry over BLE."""

from __future__ import annotations

import asyncio
import logging
import struct
import time
from typing import Any

from bleak import BleakClient
from bleak_retry_connector import establish_connection

from homeassistant.components import bluetooth
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .const import (
    CMD_CHALLENGE_REQ,
    CMD_CHALLENGE_RESP,
    CMD_LOGIN_REQ,
    CMD_LOGIN_RESP,
    CMD_TELEMETRY_STREAM,
    CMD_TTLV_READ_REQ,
    CMD_TTLV_READ_RESP,
    DOMAIN,
    FIELD_AMBIENT_TEMP,
    FIELD_CAPACITY_CHG_TODAY,
    FIELD_CAPACITY_CHG_TOTAL,
    FIELD_CAPACITY_DISCHG_TODAY,
    FIELD_CAPACITY_DISCHG_TOTAL,
    FIELD_CELL_TEMP_MAX,
    FIELD_CELL_TEMP_MAX_IDX,
    FIELD_CELL_TEMP_MIN,
    FIELD_CELL_TEMP_MIN_IDX,
    FIELD_CELL_TEMPS_BYTES,
    FIELD_CELL_VOLTAGE_MAX,
    FIELD_CELL_VOLTAGE_MAX_IDX,
    FIELD_CELL_VOLTAGE_MIN,
    FIELD_CELL_VOLTAGE_MIN_IDX,
    FIELD_CELL_VOLTAGES_BYTES,
    FIELD_CUTOFF_VOLTAGE,
    FIELD_DEVICE_MODEL,
    FIELD_ENERGY_CHG_TODAY,
    FIELD_ENERGY_CHG_TOTAL,
    FIELD_ENERGY_DISCHG_TODAY,
    FIELD_ENERGY_DISCHG_TOTAL,
    FIELD_GRID_CUTOFF_SOC,
    FIELD_HEATER_STATE,
    FIELD_HEATER_STATE_MASK,
    FIELD_MANUFACTURER,
    FIELD_MAX_CHG_CURRENT_LIMIT,
    FIELD_MAX_DISCHG_CURRENT_LIMIT,
    FIELD_MAX_TARGET_SOC,
    FIELD_MODULE_SN,
    FIELD_MODULE_STATE,
    FIELD_CHG_DISCHG_STATE,
    FIELD_MOS_TEMP,
    FIELD_PACK_CURRENT,
    FIELD_PACK_VOLTAGE,
    FIELD_RATED_CAPACITY_AH,
    FIELD_REMAINING_HEATING_TIME,
    FIELD_RESERVE_SOC,
    FIELD_SOC,
    FIELD_SOH,
    FIELD_SUGGESTED_CHG_I,
    FIELD_SUGGESTED_CHG_V,
    FIELD_SUGGESTED_DISCHG_I,
    FIELD_SUGGESTED_DISCHG_V,
    FIELD_SYSTEM_SN,
    FIELD_TOTAL_CELLS,
    FIELD_TOTAL_CYCLES,
    FIELD_TOTAL_MODULES,
    QUEC_CHAR_UUID,
    TTLV_INVALID_INT32,
    TTLV_INVALID_INT32_NEG,
)
from .quectel_codec import (
    QuectelFrameStreamParser,
    build_quec_frame,
    decode_ttlv_payload,
    derive_quectel_session,
    encode_ttlv_binary,
)

_LOGGER = logging.getLogger(__name__)

STALE_TIMEOUT_SECONDS = 900.0
ZOMBIE_TIMEOUT_SECONDS = 660.0


def _sanitize_num(val: Any) -> Any:
    """Convert Quectel/Pylontech INT32 sentinel values to None."""
    if val is None or isinstance(val, bool):
        return val
    if isinstance(val, (int, float)) and val in (TTLV_INVALID_INT32, TTLV_INVALID_INT32_NEG):
        return None
    return val


class Fbl16DataUpdateCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Coordinates BLE connection, Quectel handshake, and live telemetry streaming."""

    def __init__(
        self,
        hass: HomeAssistant,
        address: str,
        device_key: str,
        name: str = "Pylontech FB-L-16",
        config_entry_id: str | None = None,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=name,
            update_interval=None,
        )
        self.address = address
        self.device_key = device_key
        self._config_entry_id = config_entry_id
        self._client: BleakClient | None = None
        self._parser = QuectelFrameStreamParser()
        self._ttlv_queue: asyncio.Queue[tuple[int, int, dict[int, Any]]] = asyncio.Queue()
        self._probe_queue: asyncio.Queue[tuple[int, int, bytes]] | None = None
        self._stream_task: asyncio.Task | None = None
        self._restart_handle: asyncio.TimerHandle | None = None
        self._packet_id = 1
        self._shutdown = False
        self._handshaking = False
        self._stale_notified = False
        self._device_info_updated = False
        self.last_telemetry_time: float = 0.0

    @property
    def is_connected(self) -> bool:
        """Return True if BLE client is currently connected."""
        return bool(self._client and self._client.is_connected)

    @property
    def is_stale(self) -> bool:
        """Return True if no telemetry has been received for over 15 minutes."""
        if self.last_telemetry_time == 0.0:
            return True
        return (time.monotonic() - self.last_telemetry_time) > STALE_TIMEOUT_SECONDS

    def _check_staleness(self) -> None:
        """Notify HA listeners once when telemetry crosses the staleness threshold."""
        if self.data and self.is_stale and not self._stale_notified:
            self._stale_notified = True
            _LOGGER.info(
                "No telemetry received from %s for over %ds; marking entities unavailable.",
                self.address,
                int(STALE_TIMEOUT_SECONDS),
            )
            self.async_update_listeners()

    def _next_packet_id(self) -> int:
        pid = self._packet_id
        self._packet_id = 1 if self._packet_id >= 65534 else (self._packet_id + 1)
        return pid

    async def async_start_streaming(self) -> None:
        """Starts the persistent background BLE streaming task."""
        if self._restart_handle is not None:
            self._restart_handle.cancel()
            self._restart_handle = None
        if self._stream_task is None or self._stream_task.done():
            self._shutdown = False
            self._stream_task = self.hass.async_create_background_task(
                self._run_streaming_loop(), f"{DOMAIN}_{self.address}_stream"
            )
            self._stream_task.add_done_callback(self._on_stream_task_done)

    def _on_stream_task_done(self, task: asyncio.Task) -> None:
        """Watchdog callback if streaming loop finishes unexpectedly."""
        if self._shutdown:
            return
        exc = task.exception() if not task.cancelled() else None
        if exc:
            _LOGGER.error("Streaming loop terminated unexpectedly: %s; restarting in 5s...", exc)
        else:
            _LOGGER.warning("Streaming loop terminated; restarting in 5s...")

        def _schedule_restart() -> None:
            self._restart_handle = None
            if self._shutdown:
                return
            self.hass.async_create_background_task(
                self.async_start_streaming(), f"{DOMAIN}_{self.address}_restart"
            )

        self._restart_handle = self.hass.loop.call_later(5.0, _schedule_restart)

    async def async_stop_streaming(self) -> None:
        """Stops the streaming loop and cleans up BLE connection."""
        self._shutdown = True
        if self._restart_handle is not None:
            self._restart_handle.cancel()
            self._restart_handle = None
        if self._stream_task:
            self._stream_task.cancel()
            try:
                await self._stream_task
            except asyncio.CancelledError:
                pass
            self._stream_task = None
        await self._disconnect_client()

    async def _disconnect_client(self) -> None:
        if self._client:
            try:
                if self._client.is_connected:
                    await self._client.disconnect()
            except Exception as exc:
                _LOGGER.debug("Error disconnecting BleakClient: %s", exc)
            finally:
                self._client = None

    async def _async_update_data(self) -> dict[str, Any]:
        """Ensures streaming task is alive."""
        if not self._shutdown and (self._stream_task is None or self._stream_task.done()):
            await self.async_start_streaming()
        return self.data or {}

    async def _run_streaming_loop(self) -> None:
        """Main loop that connects, authenticates, and streams live telemetry frames."""
        retry_delay = 5.0

        while not self._shutdown:
            try:
                ble_device = bluetooth.async_ble_device_from_address(
                    self.hass, self.address, connectable=True
                )
                if ble_device is None:
                    self._check_staleness()
                    _LOGGER.debug("Battery %s not in range yet; waiting for advertisement...", self.address)
                    await asyncio.sleep(retry_delay)
                    retry_delay = min(60.0, retry_delay * 1.5)
                    continue

                _LOGGER.info("Connecting to Pylontech FB-L-16 (%s)...", self.address)
                self._parser = QuectelFrameStreamParser()
                while not self._ttlv_queue.empty():
                    self._ttlv_queue.get_nowait()

                self._client = await establish_connection(
                    client_class=BleakClient,
                    device=ble_device,
                    name=f"{self.name} ({self.address})",
                    disconnected_callback=self._on_disconnected,
                    max_attempts=4,
                    use_services_cache=True,
                    ble_device_callback=lambda: bluetooth.async_ble_device_from_address(
                        self.hass, self.address, connectable=True
                    ),
                )

                await self._client.start_notify(QUEC_CHAR_UUID, self._on_ble_notification)
                self._handshaking = True
                try:
                    await self._perform_handshake()
                finally:
                    self._handshaking = False
                while not self._ttlv_queue.empty():
                    self._ttlv_queue.get_nowait()

                connected_at = time.monotonic()
                retry_delay = 5.0  # Reset backoff on successful handshake
                _LOGGER.info("Authentication complete. Listening for telemetry broadcast...")

                # Wait for connection to drop, zombie silence timeout, or shutdown
                while self._client and self._client.is_connected and not self._shutdown:
                    self._check_staleness()
                    silence = time.monotonic() - max(connected_at, self.last_telemetry_time)
                    if silence > ZOMBIE_TIMEOUT_SECONDS:
                        _LOGGER.warning(
                            "No telemetry from %s for %.0fs while connected; forcing reconnect.",
                            self.address,
                            silence,
                        )
                        break
                    await asyncio.sleep(1.0)

                # Link dropped normally or timed out
                await self._disconnect_client()
                self._check_staleness()
                if not self._shutdown:
                    _LOGGER.info("Battery %s connection dropped; waiting %.1fs before reconnecting...", self.address, retry_delay)
                    await asyncio.sleep(retry_delay)

            except asyncio.CancelledError:
                break
            except Exception as err:
                _LOGGER.warning("Connection to %s failed: %s; retrying in %.1fs...", self.address, err, retry_delay)
                await self._disconnect_client()
                self._check_staleness()
                await asyncio.sleep(retry_delay)
                retry_delay = min(60.0, retry_delay * 1.5)

    def _on_disconnected(self, _client: BleakClient) -> None:
        """Callback when the underlying BLE connection disconnects."""
        _LOGGER.info("Battery %s disconnected. Stream loop will reconnect automatically.", self.address)

    def _on_ble_notification(self, _sender: Any, data: bytearray) -> None:
        """Notification handler for characteristic 0x9C40."""
        try:
            for pid, cmd, payload in self._parser.feed(bytes(data)):
                if self._probe_queue is not None:
                    try:
                        self._probe_queue.put_nowait((pid, cmd, payload))
                    except asyncio.QueueFull:
                        pass
                if cmd in (CMD_TELEMETRY_STREAM, CMD_TTLV_READ_RESP):
                    ttlv = decode_ttlv_payload(payload)
                    # Primary telemetry is packed in Struct 33 / Struct 0
                    if 33 in ttlv and isinstance(ttlv[33], dict) and 0 in ttlv[33]:
                        self._process_telemetry_dict(ttlv[33][0])
                elif self._handshaking:
                    ttlv = decode_ttlv_payload(payload)
                    self._ttlv_queue.put_nowait((pid, cmd, ttlv))
        except Exception as exc:
            _LOGGER.warning("Error processing BLE notification from %s: %s", self.address, exc)

    async def async_request_telemetry(
        self,
        ttlv_ids: list[int] | None = None,
        timeout: float = 5.0,
    ) -> dict[str, Any]:
        """Send a read-only Quectel TTLV read request (cmd 0x0011) and capture replies."""
        if not self._client or not self._client.is_connected or not self._parser.aes_key or not self._parser.aes_iv:
            _LOGGER.warning(
                "Cannot request telemetry from %s: not connected or not authenticated.",
                self.address,
            )
            return {"connected": False, "responses": []}

        ids = [33] if ttlv_ids is None else [int(tid) for tid in ttlv_ids]
        payload = b"".join(struct.pack(">H", tid & 0xFFFF) for tid in ids)
        pid = self._next_packet_id()
        frame = build_quec_frame(
            CMD_TTLV_READ_REQ,
            payload,
            packet_id=pid,
            aes_key=self._parser.aes_key,
            aes_iv=self._parser.aes_iv,
        )

        probe_queue: asyncio.Queue[tuple[int, int, bytes]] = asyncio.Queue(maxsize=32)
        self._probe_queue = probe_queue
        responses: list[dict[str, Any]] = []
        try:
            _LOGGER.info(
                "Sending TTLV read request to %s: pid=%d, cmd=0x%04X, ids=%s, payload=%s",
                self.address,
                pid,
                CMD_TTLV_READ_REQ,
                ids,
                payload.hex(),
            )
            await self._client.write_gatt_char(QUEC_CHAR_UUID, frame, response=False)
            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    rx_pid, rx_cmd, rx_payload = await asyncio.wait_for(
                        probe_queue.get(), timeout=remaining
                    )
                except asyncio.TimeoutError:
                    break
                decoded = decode_ttlv_payload(rx_payload) if rx_payload else {}
                entry_info = {
                    "pid": rx_pid,
                    "cmd": f"0x{rx_cmd:04X}",
                    "payload_len": len(rx_payload),
                    "ttlv_keys": sorted(decoded.keys()),
                    "raw_hex": rx_payload[:64].hex(),
                }
                responses.append(entry_info)
                _LOGGER.info(
                    "TTLV probe RX from %s: pid=%d, cmd=0x%04X, len=%dB, keys=%s, hex=%s",
                    self.address,
                    rx_pid,
                    rx_cmd,
                    len(rx_payload),
                    entry_info["ttlv_keys"],
                    entry_info["raw_hex"],
                )
        finally:
            self._probe_queue = None

        return {
            "connected": True,
            "sent_pid": pid,
            "sent_ids": ids,
            "responses": responses,
        }

    async def _wait_for_cmd(self, expected_cmd: int, timeout: float = 10.0) -> dict[int, Any]:
        """Wait for a specific Quectel command response from the handshake queue."""
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise asyncio.TimeoutError(f"Timed out waiting for command 0x{expected_cmd:04X}")
            _pid, cmd, ttlv = await asyncio.wait_for(self._ttlv_queue.get(), timeout=remaining)
            if cmd == expected_cmd:
                return ttlv
            _LOGGER.debug("Ignoring unexpected command 0x%04X while waiting for 0x%04X", cmd, expected_cmd)

    async def _perform_handshake(self) -> None:
        """Performs Quectel 2-step challenge-response authentication."""
        req1 = build_quec_frame(CMD_CHALLENGE_REQ, b"", packet_id=self._next_packet_id())
        await self._client.write_gatt_char(QUEC_CHAR_UUID, req1, response=False)

        ttlv1 = await self._wait_for_cmd(CMD_CHALLENGE_RESP, timeout=10.0)
        random_val = ttlv1.get(1)
        if isinstance(random_val, bytes):
            random_str = random_val.decode("utf-8", errors="replace")
        elif isinstance(random_val, str):
            random_str = random_val
        else:
            raise RuntimeError(f"Unexpected challenge response: {ttlv1}")

        _binding_key, auth_token, aes_key, aes_iv = derive_quectel_session(self.device_key, random_str)

        login_payload = encode_ttlv_binary(2, auth_token.encode("utf-8"))
        req2 = build_quec_frame(CMD_LOGIN_REQ, login_payload, packet_id=self._next_packet_id())
        await self._client.write_gatt_char(QUEC_CHAR_UUID, req2, response=False)

        ttlv2 = await self._wait_for_cmd(CMD_LOGIN_RESP, timeout=10.0)
        if ttlv2.get(3) != 0:
            raise RuntimeError(f"Quectel login failed! Code: {ttlv2.get(3)}")

        self._parser.set_encryption(aes_key, aes_iv)
        _LOGGER.debug("Quectel AES encryption activated successfully")

    def _update_device_registry(self, model: str, manufacturer: str, serial_number: str) -> None:
        """Update the HA Device Registry once serial number and model are received."""
        if not serial_number or self._device_info_updated:
            return
        try:
            dev_reg = dr.async_get(self.hass)
            if hasattr(dev_reg, "async_get_device_by_identifier") and self._config_entry_id:
                device = dev_reg.async_get_device_by_identifier(
                    (DOMAIN, self.address),
                    self._config_entry_id,
                )
            else:
                device = dev_reg.async_get_device(identifiers={(DOMAIN, self.address)})
            if device is not None:
                dev_reg.async_update_device(
                    device.id,
                    manufacturer=manufacturer,
                    model=model,
                    serial_number=serial_number,
                )
                self._device_info_updated = True
        except Exception as exc:
            _LOGGER.debug("Unable to update device registry for %s: %s", self.address, exc)

    def _process_telemetry_dict(self, t: dict[int, Any]) -> None:
        """Parses Struct 33/0 and dispatches data to Home Assistant."""
        self.last_telemetry_time = time.monotonic()
        self._stale_notified = False

        v = _sanitize_num(t.get(FIELD_PACK_VOLTAGE))
        i = _sanitize_num(t.get(FIELD_PACK_CURRENT))
        power_w = round(float(v) * float(i), 1) if (v is not None and i is not None) else None

        # Heating state: check bit 4 of Struct 33 field 34 (MOS/Relay/Heater bitmask), or field 164
        raw_mask = _sanitize_num(t.get(FIELD_HEATER_STATE_MASK))
        heat_mask = int(raw_mask or 0)
        raw_heater = _sanitize_num(t.get(FIELD_HEATER_STATE))
        heater_active = bool(heat_mask & (1 << 4)) or bool(raw_heater == 1)
        raw_heat_time = _sanitize_num(t.get(FIELD_REMAINING_HEATING_TIME))
        remaining_heating_time = 0 if (raw_heat_time is None and not heater_active) else raw_heat_time

        device_model = str(t.get(FIELD_DEVICE_MODEL) or "FB-L-16")
        manufacturer = str(t.get(FIELD_MANUFACTURER) or "Pylontech")
        system_sn = str(t.get(FIELD_SYSTEM_SN) or "")

        parsed: dict[str, Any] = {
            "device_model": device_model,
            "manufacturer": manufacturer,
            "system_sn": system_sn,
            "module_sn": str(t.get(FIELD_MODULE_SN) or ""),
            "rated_capacity_ah": _sanitize_num(t.get(FIELD_RATED_CAPACITY_AH)),
            "system_state": _sanitize_num(t.get(FIELD_MODULE_STATE)),
            "charge_discharge_status": _sanitize_num(t.get(FIELD_CHG_DISCHG_STATE)),
            "online_modules": 1,
            "total_modules": _sanitize_num(t.get(FIELD_TOTAL_MODULES)),
            "total_cells": _sanitize_num(t.get(FIELD_TOTAL_CELLS)),
            "soc": _sanitize_num(t.get(FIELD_SOC)),
            "soh": _sanitize_num(t.get(FIELD_SOH)),
            "voltage": v,
            "cutoff_voltage": _sanitize_num(t.get(FIELD_CUTOFF_VOLTAGE)),
            "current": i,
            "power": power_w,
            "suggested_charge_voltage": _sanitize_num(t.get(FIELD_SUGGESTED_CHG_V)),
            "suggested_discharge_voltage": _sanitize_num(t.get(FIELD_SUGGESTED_DISCHG_V)),
            "suggested_charge_current": _sanitize_num(t.get(FIELD_SUGGESTED_CHG_I)),
            "suggested_discharge_current": _sanitize_num(t.get(FIELD_SUGGESTED_DISCHG_I)),
            "max_charge_current_limit": _sanitize_num(t.get(FIELD_MAX_CHG_CURRENT_LIMIT)),
            "max_discharge_current_limit": _sanitize_num(t.get(FIELD_MAX_DISCHG_CURRENT_LIMIT)),
            "ambient_temperature": _sanitize_num(t.get(FIELD_AMBIENT_TEMP)),
            "mos_temperature": _sanitize_num(t.get(FIELD_MOS_TEMP)),
            "min_cell_voltage": _sanitize_num(t.get(FIELD_CELL_VOLTAGE_MIN)),
            "min_cell_voltage_idx": _sanitize_num(t.get(FIELD_CELL_VOLTAGE_MIN_IDX)),
            "max_cell_voltage": _sanitize_num(t.get(FIELD_CELL_VOLTAGE_MAX)),
            "max_cell_voltage_idx": _sanitize_num(t.get(FIELD_CELL_VOLTAGE_MAX_IDX)),
            "min_cell_temperature": _sanitize_num(t.get(FIELD_CELL_TEMP_MIN)),
            "min_cell_temperature_idx": _sanitize_num(t.get(FIELD_CELL_TEMP_MIN_IDX)),
            "max_cell_temperature": _sanitize_num(t.get(FIELD_CELL_TEMP_MAX)),
            "max_cell_temperature_idx": _sanitize_num(t.get(FIELD_CELL_TEMP_MAX_IDX)),
            "cycles": _sanitize_num(t.get(FIELD_TOTAL_CYCLES)),
            "energy_charged_today": _sanitize_num(t.get(FIELD_ENERGY_CHG_TODAY)),
            "energy_discharged_today": _sanitize_num(t.get(FIELD_ENERGY_DISCHG_TODAY)),
            "energy_charged_total": _sanitize_num(t.get(FIELD_ENERGY_CHG_TOTAL)),
            "energy_discharged_total": _sanitize_num(t.get(FIELD_ENERGY_DISCHG_TOTAL)),
            "capacity_charged_today": _sanitize_num(t.get(FIELD_CAPACITY_CHG_TODAY)),
            "capacity_discharged_today": _sanitize_num(t.get(FIELD_CAPACITY_DISCHG_TODAY)),
            "capacity_charged_total": _sanitize_num(t.get(FIELD_CAPACITY_CHG_TOTAL)),
            "capacity_discharged_total": _sanitize_num(t.get(FIELD_CAPACITY_DISCHG_TOTAL)),
            "max_target_soc": _sanitize_num(t.get(FIELD_MAX_TARGET_SOC)),
            "grid_cutoff_soc": _sanitize_num(t.get(FIELD_GRID_CUTOFF_SOC)),
            "reserve_soc": _sanitize_num(t.get(FIELD_RESERVE_SOC)),
            "heater_state": 1 if heater_active else 0,
            "heating_state": "Heating" if heater_active else "Standby",
            "remaining_heating_time": remaining_heating_time,
        }

        # Decode 16 Cell Voltages & Temperatures (with auto-detection between ID 100 and ID 99)
        raw_a = t.get(FIELD_CELL_VOLTAGES_BYTES)
        raw_b = t.get(FIELD_CELL_TEMPS_BYTES)
        if isinstance(raw_a, str):
            raw_a = raw_a.encode("utf-8")
        if isinstance(raw_b, str):
            raw_b = raw_b.encode("utf-8")

        candidates = [
            c for c in (raw_a, raw_b)
            if isinstance(c, (bytes, bytearray)) and len(c) >= 32
        ]
        cv_bytes: bytes | bytearray | None = None
        ct_bytes: bytes | bytearray | None = None
        for candidate in candidates:
            # Use signed int16 so sub-zero temperatures (e.g. -10.0°C = -100) are not
            # misclassified as high unsigned voltages.
            first_val = struct.unpack(">h", candidate[:2])[0]
            if 1500 <= first_val <= 5000 and cv_bytes is None:
                cv_bytes = candidate
            elif ct_bytes is None:
                ct_bytes = candidate
            elif cv_bytes is None:
                cv_bytes = candidate

        if isinstance(cv_bytes, (bytes, bytearray)) and len(cv_bytes) >= 32:
            for idx in range(16):
                cell_v = struct.unpack(">H", cv_bytes[idx * 2 : (idx + 1) * 2])[0] / 1000.0
                parsed[f"cell_{idx + 1}_voltage"] = cell_v

        if isinstance(ct_bytes, (bytes, bytearray)) and len(ct_bytes) >= 32:
            for idx in range(16):
                cell_t = struct.unpack(">h", ct_bytes[idx * 2 : (idx + 1) * 2])[0] / 10.0
                parsed[f"cell_{idx + 1}_temperature"] = cell_t

        self._update_device_registry(device_model, manufacturer, system_sn)
        self.async_set_updated_data(parsed)
