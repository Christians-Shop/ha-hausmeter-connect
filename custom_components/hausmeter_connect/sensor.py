"""Zustand der Verbindung zu HausMeter als Sensoren."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import DOMAIN, MANUFACTURER, NAME, WEB_URL
from .coordinator import HausMeterConfigEntry, HausMeterCoordinator

PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class HausMeterSensorDescription(SensorEntityDescription):
    """Ein Sensor und woher sein Wert kommt."""

    value_fn: Callable[[HausMeterCoordinator], str | int | datetime | None]


def _connection(coordinator: HausMeterCoordinator) -> str:
    if coordinator.state.ready:
        return "connected"
    return "waiting" if coordinator.state.connected else "disconnected"


def _last_sent(coordinator: HausMeterCoordinator) -> datetime | None:
    sent = coordinator.state.last_sent
    return None if sent is None else dt_util.utc_from_timestamp(sent)


SENSORS: tuple[HausMeterSensorDescription, ...] = (
    HausMeterSensorDescription(
        key="connection",
        translation_key="connection",
        device_class=SensorDeviceClass.ENUM,
        options=["connected", "waiting", "disconnected"],
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_connection,
    ),
    HausMeterSensorDescription(
        key="last_sent",
        translation_key="last_sent",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        # Ändert sich jede Minute und füllte sonst nur den Verlauf.
        entity_registry_enabled_default=False,
        value_fn=_last_sent,
    ),
    HausMeterSensorDescription(
        key="sending_devices",
        translation_key="sending_devices",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda coordinator: coordinator.sending,
    ),
    HausMeterSensorDescription(
        key="buffered",
        translation_key="buffered",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda coordinator: coordinator.state.pending,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HausMeterConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Sensoren anlegen."""
    async_add_entities(
        HausMeterSensor(entry.runtime_data, description) for description in SENSORS
    )


class HausMeterSensor(SensorEntity):
    """Ein Wert über die Verbindung."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    entity_description: HausMeterSensorDescription

    def __init__(
        self,
        coordinator: HausMeterCoordinator,
        description: HausMeterSensorDescription,
    ) -> None:
        """Verbinde den Sensor mit der Laufzeit."""
        self._coordinator = coordinator
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.serial}_{description.key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, coordinator.serial)},
            entry_type=DeviceEntryType.SERVICE,
            manufacturer=MANUFACTURER,
            name=NAME,
            serial_number=coordinator.serial,
            sw_version=coordinator.version,
            configuration_url=WEB_URL,
        )

    async def async_added_to_hass(self) -> None:
        """Höre auf Änderungen."""
        self.async_on_remove(
            self._coordinator.async_add_listener(self.async_write_ha_state)
        )

    @property
    def native_value(self) -> str | int | datetime | None:
        """Aktueller Wert."""
        return self.entity_description.value_fn(self._coordinator)
