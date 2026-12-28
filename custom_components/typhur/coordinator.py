"""Typhur DataUpdateCoordinator — orchestrates auth, MQTT, and REST fallback."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import MqttCredentials, TyphurApiClient, TyphurAuthError, TyphurApiError, TyphurDevice
from .const import (
    DEVICE_TYPE_THERMOMETER,
    DOMAIN,
    FALLBACK_POLL_INTERVAL,
    MQTT_INITIAL_RECONNECT_DELAY,
    MQTT_MAX_RECONNECT_DELAY,
    PROBE_IDLE_STATES,
    PROBE_SLOTS,
    STALE_COOKING_SECONDS,
    STALE_IDLE_SECONDS,
    TOKEN_REFRESH_INTERVAL,
)
from .mqtt_client import TyphurMqttClient

_LOGGER = logging.getLogger(__name__)


class TyphurDeviceState:
    """Holds the current parsed state for a single Typhur device."""

    def __init__(self, device: TyphurDevice) -> None:
        self.device = device
        self.raw: dict[str, Any] = device.last_state.copy()
        self.last_updated: float = time.monotonic()
        # False when the fryer is silent and REST could not fill in either.
        self.reachable = True

    def update(self, cmd_data: dict[str, Any]) -> None:
        self.raw = cmd_data
        self.last_updated = time.monotonic()
        self.reachable = True

    def update_from_rest(
        self, cmd_data: dict[str, Any], reported_at: float | None = None
    ) -> None:
        """Apply the cloud's last known state, which may itself be old."""
        if self.is_in_cook_session and cmd_data == self.raw:
            # The fryer reports every ~2s until the program is ended, even when
            # paused or with the basket out. Unchanged data is an old snapshot.
            if self.is_stale():
                self.reachable = False
            return
        self.update(cmd_data)

    def is_stale(self) -> bool:
        """Return True if nothing new has been heard for too long."""
        limit = STALE_COOKING_SECONDS if self.is_in_cook_session else STALE_IDLE_SECONDS
        return time.monotonic() - self.last_updated > limit

    # ── Convenience accessors ─────────────────────────────────────────────

    @property
    def global_status(self) -> str:
        return self.raw.get("globalStatus", "offline")

    @property
    def cooking_state(self) -> int | None:
        return self.raw.get("cookingState")

    @property
    def cur_temperature_f(self) -> float | None:
        v = self.raw.get("curTemperature")
        return v / 10.0 if v is not None else None

    @property
    def cur_down_temperature_f(self) -> float | None:
        v = self.raw.get("curDownTemperature")
        return v / 10.0 if v is not None else None

    @property
    def target_temperature_f(self) -> float | None:
        params = self.raw.get("setParams") or []
        if params:
            v = params[0].get("setTemperature")
            return v / 10.0 if v is not None else None
        return None

    @property
    def set_time(self) -> int | None:
        params = self.raw.get("setParams") or []
        return params[0].get("setTime") if params else None

    @property
    def cooking_mode(self) -> int | None:
        params = self.raw.get("setParams") or []
        return params[0].get("cookingMode") if params else None

    @property
    def remaining_time(self) -> int | None:
        return self.raw.get("curRemainingTime")

    @property
    def elapsed_time(self) -> int | None:
        return self.raw.get("curCookSec")

    @property
    def preheat_remaining(self) -> int | None:
        return self.raw.get("curPreheatRemainingTime")

    @property
    def basket_in(self) -> bool:
        return self.raw.get("curBasketState", 0) == 0

    @property
    def fan_speed(self) -> int | None:
        v = self.raw.get("curFanSpeed")
        return v if v is not None and v >= 0 else None

    @property
    def error_code(self) -> int:
        return self.raw.get("errorCode", 0)

    @property
    def cooking_stage(self) -> int | None:
        return self.raw.get("cookingStage")

    @property
    def cooking_stage_count(self) -> int | None:
        return self.raw.get("cookingStageNum")

    @property
    def is_actively_cooking(self) -> bool:
        """True only when the heating element is running (not paused/done)."""
        return self.global_status == "cooking" and self.cooking_state == 3

    @property
    def is_in_cook_session(self) -> bool:
        """True for the entire cook session including paused and done states."""
        return self.global_status == "cooking"

    # Keep old name as alias so existing references still work
    @property
    def is_cooking(self) -> bool:
        return self.is_actively_cooking

    @property
    def derived_status(self) -> str:
        """
        Human-friendly status derived from globalStatus + cookingState + basketState.

        globalStatus alone is insufficient: it stays "cooking" while paused and
        after the timer expires.  This property gives automations a clean single
        value to trigger on.
        """
        gs = self.global_status
        cs = self.cooking_state

        if gs == "offline":
            return "offline"
        if gs == "online":
            return "standby"
        if gs == "cooking":
            if cs == 3:
                return "cooking"
            if cs == 0:
                return "basket_open" if not self.basket_in else "paused"
            if cs == 4:
                return "done"
            if cs in (1, 2):
                return "preheating"
        return gs  # pass through any future unknown values

    @property
    def has_error(self) -> bool:
        return self.error_code != 0


class TyphurThermometerState(TyphurDeviceState):
    """State of a base station; the temperatures belong to its probes."""

    @property
    def probes(self) -> dict[int, dict[str, Any]]:
        """The reported probes by their slot in the base."""
        return {
            PROBE_SLOTS.get(probe.get("probeColor"), index): probe
            for index, probe in enumerate(self.raw.get("probes") or [])
        }

    @property
    def is_in_cook_session(self) -> bool:
        """True while a probe is out of the base, i.e. temperatures matter."""
        return any(
            p.get("cookingState") not in PROBE_IDLE_STATES for p in self.probes.values()
        )

    def update_from_rest(
        self, cmd_data: dict[str, Any], reported_at: float | None = None
    ) -> None:
        """Apply the cloud's last known state unless its temperatures are old."""
        self.update(cmd_data)
        if (
            self.is_in_cook_session
            and reported_at is not None
            and time.time() - reported_at > STALE_COOKING_SECONDS
        ):
            # A frozen meat temperature is worse than none.
            self.reachable = False


def _create_state(device: TyphurDevice) -> TyphurDeviceState:
    """Return the state object for the type of the device."""
    if device.device_type != DEVICE_TYPE_THERMOMETER:
        return TyphurDeviceState(device)
    state = TyphurThermometerState(device)
    state.update_from_rest(device.last_state, device.last_state_at)
    return state


class TyphurCoordinator(DataUpdateCoordinator[dict[str, TyphurDeviceState]]):
    """
    Central coordinator for the Typhur integration.

    Data flow:
      Primary  — Typhur cloud MQTT (AWS IoT, ~2s push updates while cooking)
      Fallback — REST poll of /app/device/bind/list every 30s when MQTT is down
                 or a fryer has gone silent
    """

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        api: TyphurApiClient,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(seconds=FALLBACK_POLL_INTERVAL),
        )
        self._api = api
        self._mqtt: TyphurMqttClient | None = None
        self._devices: list[TyphurDevice] = []
        self._creds: MqttCredentials | None = None
        self._token_refreshed_at: float = 0.0
        self._mqtt_connected = False
        self._refresh_lock = asyncio.Lock()
        # The single recovery task; it owns the back-off (5s → … → 300s).
        self._reconnect_task: asyncio.Task[None] | None = None
        self._closing = False
        # Set when the password is rejected; reauth reloads the entry.
        self._auth_failed = False
        self._outage_logged = False

    # ── Setup / teardown ──────────────────────────────────────────────────

    async def async_setup(self) -> None:
        """Authenticate, discover devices, and start the MQTT listener."""
        await self._refresh_token()
        await self._discover_devices()
        if not self._devices:
            raise ConfigEntryNotReady(
                "No supported device found on the account; check the account country"
            )
        await self._start_mqtt()
        # Also covers a first connection that never succeeds: paho reports no
        # disconnect for it. The task ends as soon as MQTT is up.
        self._schedule_reconnect()

    async def async_shutdown(self) -> None:
        """Clean up connections."""
        self._closing = True
        await super().async_shutdown()
        if self._reconnect_task:
            self._reconnect_task.cancel()
            await asyncio.gather(self._reconnect_task, return_exceptions=True)
            self._reconnect_task = None
        if self._mqtt:
            # stop() joins paho's thread, so keep it off the event loop.
            await self.hass.async_add_executor_job(self._mqtt.stop)
            self._mqtt = None

    # ── DataUpdateCoordinator hook (REST fallback) ────────────────────────

    async def _async_update_data(self) -> dict[str, TyphurDeviceState]:
        """
        Called by the coordinator on the update_interval schedule.

        A no-op while MQTT is up and every fryer reports; otherwise REST fills in.
        """
        current = self.data or {}
        # With MQTT up, only silent fryers need REST; its answer may be older
        # than what the others have already reported.
        silent = [
            s
            for s in current.values()
            if not self._mqtt_connected or not s.reachable or s.is_stale()
        ]
        if current and not silent:
            return current

        _LOGGER.debug("Typhur: MQTT down or silent, polling REST")
        started = time.monotonic()
        try:
            if self._auth_failed:
                raise TyphurApiError("Waiting for a new password")
            await self._maybe_refresh_token()
            devices = await self._api.async_get_devices()
        except (TyphurAuthError, TyphurApiError) as err:
            for state in silent:
                if state.last_updated <= started:
                    state.reachable = False
            others_ok = any(s.reachable for s in current.values())
            if isinstance(err, TyphurAuthError):
                if not others_ok:
                    self._auth_failed = True
                    raise ConfigEntryAuthFailed(str(err)) from err
                self._handle_auth_failure()
            if others_ok:
                _LOGGER.debug("Typhur: REST polling failed: %s", err)
                return current
            raise UpdateFailed(str(err)) from err

        result: dict[str, TyphurDeviceState] = {}
        for dev in devices:
            state = current.get(dev.device_id)
            if state is None:
                state = _create_state(dev)
            elif state in silent and state.last_updated <= started:
                state.update_from_rest(dev.last_state, dev.last_state_at)
            # else: MQTT has reported something newer than REST
            result[dev.device_id] = state

        # Keep fryers the list omits, so that either source can restore them.
        for device_id, state in current.items():
            if device_id not in result:
                if state in silent and state.last_updated <= started:
                    state.reachable = False
                result[device_id] = state
        return result

    # ── MQTT message handler ──────────────────────────────────────────────

    def handle_mqtt_message(self, topic: str, payload: dict[str, Any]) -> None:
        """
        Called on the HA event loop when a MQTT message arrives.

        Only ``AF04:status:report`` (and equivalent model-specific status
        messages) carry device state.  Other message types (version reports,
        bind confirmations, cmd receipts) are logged and ignored for now.
        """
        if not isinstance(payload, dict):
            return
        cmd_type = str(payload.get("cmdType", ""))
        cmd_data = payload.get("cmdData")
        device_id = str(payload.get("deviceId") or "")

        if not cmd_type.endswith(":status:report") or not (
            cmd_data and isinstance(cmd_data, dict)
        ):
            _LOGGER.debug("Typhur MQTT: ignoring cmdType=%s", cmd_type)
            return

        # Find matching device by ID (embedded in topic or payload)
        if not device_id:
            # Parse device ID from topic: device/{model}/{id}/pub
            parts = topic.split("/")
            device_id = parts[2] if len(parts) >= 3 else ""

        current = (self.data or {}).get(device_id)
        if current is None:
            _LOGGER.debug("Typhur MQTT: ignoring report from unknown device")
            return

        current.update(cmd_data)
        if self.last_update_success:
            # Not async_set_updated_data(): it restarts the poll timer, so a
            # busy fryer would keep postponing the stale check of a silent one.
            self.async_update_listeners()
        else:
            # Polling may have stopped altogether after a rejected login.
            self.async_set_updated_data(self.data)

    # ── Internal helpers ──────────────────────────────────────────────────

    async def _refresh_token(self) -> None:
        await self._api.async_login()
        self._token_refreshed_at = time.monotonic()

    async def _maybe_refresh_token(self) -> None:
        if time.monotonic() - self._token_refreshed_at > TOKEN_REFRESH_INTERVAL:
            async with self._refresh_lock:
                if time.monotonic() - self._token_refreshed_at > TOKEN_REFRESH_INTERVAL:
                    await self._refresh_token()

    async def _discover_devices(self) -> None:
        devices = await self._api.async_get_devices()
        self._devices = devices

        states: dict[str, TyphurDeviceState] = {}
        existing = self.data or {}
        for dev in devices:
            state = existing.get(dev.device_id) or _create_state(dev)
            # Seed with REST-provided last state if we have nothing yet
            if not state.raw:
                state.update(dev.last_state)
            states[dev.device_id] = state

        self.async_set_updated_data(states)
        _LOGGER.debug("Typhur: discovered %d device(s)", len(devices))

    async def _start_mqtt(self) -> None:
        """Fetch fresh credentials and (re)start MQTT; REST polling covers failures."""
        topics = [t for dev in self._devices for t in dev.sub_topics]
        if not topics:
            _LOGGER.debug("Typhur: no MQTT topics found, relying on REST polling")
            return

        try:
            self._creds = await self._api.async_get_mqtt_certs()
            if self._closing or self._mqtt_connected:
                return  # paho recovered by itself while we fetched certificates
            if old := self._mqtt:
                await self.hass.async_add_executor_job(old.stop)
                self._mqtt_connected = False
            self._mqtt = TyphurMqttClient(
                hass_loop=self.hass.loop,
                creds=self._creds,
                topics=topics,
                on_message=self.handle_mqtt_message,
                on_connected=self._handle_mqtt_connected,
                on_disconnected=self._handle_mqtt_disconnected,
            )
            # Writing cert files and tls_set() block; keep them off the loop.
            await self.hass.async_add_executor_job(self._mqtt.start)
        except TyphurAuthError:
            raise
        except Exception as err:  # noqa: BLE001
            self._log_outage(err)

    def _handle_auth_failure(self) -> None:
        """Ask for the new password and stop trying the rejected one."""
        self._auth_failed = True
        self.config_entry.async_start_reauth(self.hass)

    def _log_outage(self, reason: Exception | str) -> None:
        """Warn once per outage; details of later retries go to debug."""
        _LOGGER.log(
            logging.DEBUG if self._outage_logged else logging.WARNING,
            "Typhur: no MQTT connection, using REST polling: %s",
            reason,
            exc_info=isinstance(reason, Exception)
            and not isinstance(reason, TyphurApiError),
        )
        self._outage_logged = True

    def _handle_mqtt_connected(self) -> None:
        self._mqtt_connected = True
        if self._outage_logged:
            self._outage_logged = False
            _LOGGER.info("Typhur: MQTT connection restored")
        _LOGGER.debug("Typhur: MQTT connection established")

    def _handle_mqtt_disconnected(self) -> None:
        self._mqtt_connected = False
        _LOGGER.debug("Typhur: MQTT disconnected, using REST polling")
        self._schedule_reconnect()

    def _schedule_reconnect(self) -> None:
        """Start the recovery task unless it is running or has nothing to do."""
        if (
            self._closing
            or self._auth_failed
            or not any(dev.sub_topics for dev in self._devices)
            or (self._reconnect_task and not self._reconnect_task.done())
        ):
            return
        self._reconnect_task = self.hass.async_create_background_task(
            self._reconnect_mqtt(), name="typhur_mqtt_reconnect"
        )

    async def _reconnect_mqtt(self) -> None:
        """Retry with back-off and fresh certificates until MQTT is up again."""
        delay = MQTT_INITIAL_RECONNECT_DELAY
        while True:
            # paho reconnects by itself too; give it (and a new client) time.
            await asyncio.sleep(delay)
            if self._mqtt_connected or self._auth_failed:
                return
            if delay > MQTT_INITIAL_RECONNECT_DELAY:
                self._log_outage("still disconnected")
            try:
                await self._start_mqtt()
            except TyphurAuthError:
                self._handle_auth_failure()
                return
            delay = min(delay * 2, MQTT_MAX_RECONNECT_DELAY)
