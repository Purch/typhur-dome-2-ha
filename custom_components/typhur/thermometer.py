"""Sensors of Typhur Sync thermometers: a base station and its probes."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    EntityCategory,
    UnitOfTemperature,
    UnitOfTime,
)

from .const import PROBE_LOST_STATES, TEMPERATURE_DIVISOR
from .coordinator import TyphurCoordinator, TyphurThermometerState
from .entity import TyphurEntity


def _temperature(value: Any) -> float | None:
    return value / TEMPERATURE_DIVISOR if isinstance(value, (int, float)) else None


def _measured(probe: dict[str, Any], field: str) -> float | None:
    if probe.get("cookingState") in PROBE_LOST_STATES:
        return None
    return _temperature(probe.get(field))


def _seconds(value: Any) -> int | None:
    return value if isinstance(value, int) and value >= 0 else None


def _target(probe: dict[str, Any]) -> float | None:
    params = probe.get("setParams") or []
    return _temperature(params[0].get("setTemperature")) if params else None


def _area(probe: dict[str, Any], index: int) -> float | None:
    if probe.get("cookingState") in PROBE_LOST_STATES:
        return None
    areas = probe.get("areaTemperature") or []
    return _temperature(areas[index]) if index < len(areas) else None


@dataclass(frozen=True, kw_only=True)
class ThermometerSensorDescription(SensorEntityDescription):
    """Describes a sensor by how its value is read from the report."""

    value_fn: Callable[[dict[str, Any]], Any]


def _temperature_sensor(
    key: str, value_fn: Callable[[dict[str, Any]], Any], **kwargs: Any
) -> ThermometerSensorDescription:
    return ThermometerSensorDescription(
        key=key,
        translation_key=f"probe_{key}",
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.FAHRENHEIT,
        value_fn=value_fn,
        **kwargs,
    )


def _duration_sensor(key: str, field: str) -> ThermometerSensorDescription:
    return ThermometerSensorDescription(
        key=key,
        translation_key=f"probe_{key}",
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        value_fn=lambda probe: _seconds(probe.get(field)),
    )


BASE_SENSORS: tuple[ThermometerSensorDescription, ...] = (
    ThermometerSensorDescription(
        key="battery",
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda base: base.get("batteryValue"),
    ),
    ThermometerSensorDescription(
        key="wifi_signal",
        translation_key="wifi_signal",
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda base: base.get("wifiRssi"),
    ),
)

PROBE_SENSORS: tuple[ThermometerSensorDescription, ...] = (
    _temperature_sensor("core_temperature", lambda p: _measured(p, "curTemperature")),
    _temperature_sensor(
        "ambient_temperature", lambda p: _measured(p, "curAmbientTemperature")
    ),
    _temperature_sensor("target_temperature", _target),
    # The five sensors along the probe; the core temperature sums them up.
    *(
        _temperature_sensor(
            f"area_temperature_{i + 1}",
            lambda p, i=i: _area(p, i),
            entity_category=EntityCategory.DIAGNOSTIC,
            entity_registry_enabled_default=False,
        )
        for i in range(5)
    ),
    ThermometerSensorDescription(
        key="state",
        translation_key="probe_state",
        icon="mdi:thermometer-probe",
        value_fn=lambda probe: probe.get("cookingState"),
    ),
    ThermometerSensorDescription(
        key="cooking_mode",
        translation_key="probe_cooking_mode",
        icon="mdi:chef-hat",
        value_fn=lambda probe: probe.get("cookingMode"),
    ),
    _duration_sensor("elapsed_time", "curCookSec"),
    _duration_sensor("remaining_time", "curRemainedSec"),
    ThermometerSensorDescription(
        key="battery",
        translation_key="probe_battery",
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda probe: probe.get("batteryValue"),
    ),
)


class ThermometerSensor(TyphurEntity, SensorEntity):
    """A sensor of the base station, or of one probe."""

    entity_description: ThermometerSensorDescription

    def __init__(
        self,
        coordinator: TyphurCoordinator,
        device_id: str,
        description: ThermometerSensorDescription,
        probe: int | None = None,
    ) -> None:
        prefix = "" if probe is None else f"probe_{probe + 1}_"
        super().__init__(coordinator, device_id, prefix + description.key)
        self.entity_description = description
        self._probe = probe
        if probe is not None:
            self._attr_translation_placeholders = {"probe": str(probe + 1)}

    @property
    def native_value(self) -> Any:
        state = self._state
        if not isinstance(state, TyphurThermometerState):
            return None
        if self._probe is None:
            return self.entity_description.value_fn(state.raw)
        if (probe := state.probes.get(self._probe)) is None:
            return None
        return self.entity_description.value_fn(probe)
