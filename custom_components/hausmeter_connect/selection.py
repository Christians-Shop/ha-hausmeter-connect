"""Was ein Mensch für HausMeter gewählt hat: Geräte und Sensoren, mit Rolle."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import math
from typing import Any, Final

from homeassistant.components.sensor import (
    ATTR_STATE_CLASS,
    DOMAIN as SENSOR_DOMAIN,
    SensorDeviceClass,
    SensorStateClass,
)
from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.util.unit_conversion import (
    BaseUnitConverter,
    ElectricCurrentConverter,
    ElectricPotentialConverter,
    EnergyConverter,
    PowerConverter,
)

from .const import CONF_DEVICES, CONF_ENTITIES, CONF_ROLES
from .protocol import MAX_DATAPOINTS, Datapoint, Node, node_key

ROLE_NONE: Final = "none"

_TOTAL = (SensorStateClass.TOTAL, SensorStateClass.TOTAL_INCREASING)
_NOW = (SensorStateClass.MEASUREMENT,)


@dataclass(frozen=True, slots=True)
class Quantity:
    """Eine Messgröße: Einheit auf der Leitung und erlaubte Rollen."""

    unit: str
    converter: type[BaseUnitConverter]
    state_classes: tuple[SensorStateClass, ...]
    # Wahl im Dialog → Rolle in HausMeter
    roles: Mapping[str, str]


QUANTITIES: Final[Mapping[str, Quantity]] = {
    SensorDeviceClass.ENERGY: Quantity(
        "Wh",
        EnergyConverter,
        _TOTAL,
        {
            "import": "energy_import_total",
            "import_t1": "energy_import_t1",
            "import_t2": "energy_import_t2",
            "export": "energy_export_total",
            # Home Assistant trennt Strom und Wärme nicht; das sagt der Mensch.
            "heat_energy": "heat_energy",
        },
    ),
    SensorDeviceClass.POWER: Quantity(
        "W",
        PowerConverter,
        _NOW,
        {
            "total": "power_total",
            "l1": "power_l1",
            "l2": "power_l2",
            "l3": "power_l3",
            "heat_power": "heat_power",
        },
    ),
    SensorDeviceClass.VOLTAGE: Quantity(
        "V",
        ElectricPotentialConverter,
        _NOW,
        {"l1": "voltage_l1", "l2": "voltage_l2", "l3": "voltage_l3"},
    ),
    SensorDeviceClass.CURRENT: Quantity(
        "A",
        ElectricCurrentConverter,
        _NOW,
        {"l1": "current_l1", "l2": "current_l2", "l3": "current_l3"},
    ),
}


@dataclass(frozen=True, slots=True)
class Point:
    """Verbindet einen Sensor mit seinem Datenpunkt."""

    entity_id: str
    node: str
    key: str
    quantity: Quantity
    role: str | None


@dataclass(slots=True)
class Selection:
    """Die aufgelöste Wahl."""

    nodes: dict[str, Node] = field(default_factory=dict)
    points: list[Point] = field(default_factory=list)
    # Gewähltes, das es in Home Assistant nicht mehr gibt.
    missing: int = 0
    # Geräte mit mehr Sensoren, als die Cloud je Gerät annimmt.
    too_many: list[str] = field(default_factory=list)


def quantity_of(entry: er.RegistryEntry) -> Quantity | None:
    """Messgröße eines Sensors, oder None, wenn HausMeter ihn nicht aufnimmt."""
    if entry.domain != SENSOR_DOMAIN or entry.disabled:
        return None
    return QUANTITIES.get(entry.device_class or entry.original_device_class or "")


def role_choices(entry: er.RegistryEntry) -> list[str]:
    """Rollen, die zu diesem Sensor passen."""
    quantity = quantity_of(entry)
    state_class = (entry.capabilities or {}).get(ATTR_STATE_CLASS)
    if quantity is None or state_class not in quantity.state_classes:
        return []
    return list(quantity.roles)


@callback
def chosen_entries(
    hass: HomeAssistant, options: Mapping[str, Any]
) -> tuple[list[er.RegistryEntry], int]:
    """Alle gewählten Sensoren und die Zahl der verschwundenen Einträge.

    Ein gewähltes Gerät bringt alle passenden Sensoren mit, auch spätere.
    """
    entities = er.async_get(hass)
    devices = dr.async_get(hass)
    chosen: dict[str, er.RegistryEntry] = {}
    missing = 0
    for device_id in options.get(CONF_DEVICES, []):
        if devices.async_get(device_id) is None:
            missing += 1
            continue
        for entry in er.async_entries_for_device(entities, device_id):
            chosen[entry.id] = entry
    for registry_id in options.get(CONF_ENTITIES, []):
        if (found := entities.entities.get_entry(registry_id)) is None:
            missing += 1
        else:
            chosen[found.id] = found
    entries = [entry for entry in chosen.values() if quantity_of(entry) is not None]
    return sorted(entries, key=lambda entry: entry.entity_id), missing


def entry_name(hass: HomeAssistant, entry: er.RegistryEntry) -> str:
    """Name des Sensors ohne den Namen des Geräts, soweit bekannt."""
    if name := entry.name or entry.original_name:
        return name
    state = hass.states.get(entry.entity_id)
    return state.name if state is not None else entry.entity_id


@callback
def resolve(hass: HomeAssistant, options: Mapping[str, Any]) -> Selection:
    """Bilde aus der Wahl die Knoten und Datenpunkte für die Cloud."""
    entries, missing = chosen_entries(hass, options)
    selection = Selection(missing=missing)
    devices = dr.async_get(hass)
    roles: Mapping[str, str] = options.get(CONF_ROLES, {})

    grouped: dict[str, list[er.RegistryEntry]] = {}
    for entry in entries:
        # Ein Sensor ohne Gerät ist sein eigener Knoten.
        grouped.setdefault(entry.device_id or entry.id, []).append(entry)

    for ident, members in grouped.items():
        if (key := node_key(ident)) is None:
            continue
        device = devices.async_get(ident)
        name = (
            device.name_by_user or device.name
            if device is not None
            else entry_name(hass, members[0])
        )
        # Hersteller und Modell stehen bei einem Kindgerät am Hauptgerät.
        hardware = (
            devices.async_get(device.parent_device_id)
            if isinstance(device, dr.ChildDeviceEntry)
            else device
        )
        if isinstance(hardware, dr.ChildDeviceEntry):
            hardware = None
        if len(members) > MAX_DATAPOINTS:
            selection.too_many.append(name or ident)
            continue
        points = [_point(entry, key, roles) for entry in members]
        selection.points.extend(points)
        selection.nodes[key] = Node(
            key=key,
            name=name,
            manufacturer=hardware.manufacturer if hardware else None,
            product=hardware.model if hardware else None,
            serial=hardware.serial_number if hardware else None,
            datapoints=tuple(
                Datapoint(
                    point.key,
                    entry_name(hass, entry),
                    point.quantity.unit,
                    point.role,
                )
                for point, entry in zip(points, members, strict=True)
            ),
        )
    return selection


def _point(entry: er.RegistryEntry, node: str, roles: Mapping[str, str]) -> Point:
    quantity = quantity_of(entry)
    assert quantity is not None
    choice = roles.get(entry.id, ROLE_NONE)
    # Ohne passende Angabe geht der Wert ohne Rolle hinaus; geraten wird nicht.
    role = quantity.roles[choice] if choice in role_choices(entry) else None
    return Point(entry.entity_id, node, entry.id, quantity, role)


@callback
def read(hass: HomeAssistant, point: Point) -> float | None:
    """Aktueller Wert in der Einheit der Cloud, oder None, wenn es keinen gibt.

    Umgerechnet wird aus der Einheit, die der Zustand gerade trägt: Der Nutzer
    kann sie in Home Assistant jederzeit umstellen.
    """
    if (state := hass.states.get(point.entity_id)) is None:
        return None
    try:
        value = point.quantity.converter.convert(
            float(state.state),
            state.attributes.get(ATTR_UNIT_OF_MEASUREMENT),
            point.quantity.unit,
        )
    except ValueError, HomeAssistantError:
        return None
    return round(value, 3) if math.isfinite(value) else None
