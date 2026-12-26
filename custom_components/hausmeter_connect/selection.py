"""Was ein Mensch für HausMeter gewählt hat: Geräte und Sensoren, mit Rolle."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
import math
from typing import Final

from homeassistant.components.sensor import (
    ATTR_STATE_CLASS,
    DOMAIN as SENSOR_DOMAIN,
    SensorDeviceClass,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigSubentry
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

from .const import CONF_DEVICE, CONF_SENSORS
from .protocol import Datapoint, Node, node_key

# Die Integration der HausMeter-Leseköpfe. Ihr `translation_key` ist die Rolle, die der
# Lesekopf selbst meldet: Dort steht fest, was ein Sensor misst.
READER_PLATFORM: Final = "hausmeter"

PHASES: Final = tuple(
    f"{kind}_l{phase}"
    for kind in ("power", "voltage", "current")
    for phase in (1, 2, 3)
)

# Zählertypen im Dialog mit ihren Rollen in HausMeter. Ein neuer Typ ist hier eine Zeile
# und braucht Texte in den Übersetzungen.
METER_TYPES: Final[Mapping[str, tuple[str, ...]]] = {
    "electricity": (
        "energy_import_total",
        "energy_import_t1",
        "energy_import_t2",
        "energy_export_total",
        "power_total",
        *PHASES,
    ),
    "heat": ("heat_energy", "heat_power"),
}

_TOTAL = (SensorStateClass.TOTAL, SensorStateClass.TOTAL_INCREASING)
_NOW = (SensorStateClass.MEASUREMENT,)


@dataclass(frozen=True, slots=True)
class Quantity:
    """Eine Messgröße: Einheit auf der Leitung und erlaubte Rollen."""

    unit: str
    converter: type[BaseUnitConverter]
    state_classes: tuple[SensorStateClass, ...]
    roles: tuple[str, ...]


# Strom und Wärme haben in Home Assistant dieselbe Geräteklasse; das sagt der Mensch.
QUANTITIES: Final[Mapping[str, Quantity]] = {
    SensorDeviceClass.ENERGY: Quantity(
        "Wh",
        EnergyConverter,
        _TOTAL,
        (
            "energy_import_total",
            "energy_import_t1",
            "energy_import_t2",
            "energy_export_total",
            "heat_energy",
        ),
    ),
    SensorDeviceClass.POWER: Quantity(
        "W",
        PowerConverter,
        _NOW,
        ("power_total", "power_l1", "power_l2", "power_l3", "heat_power"),
    ),
    SensorDeviceClass.VOLTAGE: Quantity(
        "V",
        ElectricPotentialConverter,
        _NOW,
        ("voltage_l1", "voltage_l2", "voltage_l3"),
    ),
    SensorDeviceClass.CURRENT: Quantity(
        "A",
        ElectricCurrentConverter,
        _NOW,
        ("current_l1", "current_l2", "current_l3"),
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
    # Zähler, von denen es etwas in Home Assistant nicht mehr gibt.
    missing: list[str] = field(default_factory=list)


def quantity_of(entry: er.RegistryEntry) -> Quantity | None:
    """Messgröße eines Sensors, oder None, wenn HausMeter ihn nicht aufnimmt."""
    if entry.domain != SENSOR_DOMAIN or entry.disabled:
        return None
    return QUANTITIES.get(entry.device_class or entry.original_device_class or "")


def reported_role(entry: er.RegistryEntry) -> str | None:
    """Die Rolle, die ein HausMeter-Lesekopf selbst zu seinem Sensor meldet."""
    return entry.translation_key if entry.platform == READER_PLATFORM else None


def fitting_roles(entry: er.RegistryEntry) -> tuple[str, ...]:
    """Rollen, die zu diesem Sensor passen."""
    quantity = quantity_of(entry)
    state_class = (entry.capabilities or {}).get(ATTR_STATE_CLASS)
    if quantity is None or state_class not in quantity.state_classes:
        return ()
    known = reported_role(entry)
    return tuple(role for role in quantity.roles if known in (None, role))


@callback
def usable_entries(hass: HomeAssistant, device_id: str) -> list[er.RegistryEntry]:
    """Alle Sensoren eines Geräts, die zu einer Rolle passen."""
    found = er.async_entries_for_device(er.async_get(hass), device_id)
    return sorted(
        (entry for entry in found if fitting_roles(entry)),
        key=lambda entry: entry.entity_id,
    )


def entry_name(hass: HomeAssistant, entry: er.RegistryEntry) -> str:
    """Name des Sensors ohne den Namen des Geräts, soweit bekannt."""
    if name := entry.name or entry.original_name:
        return name
    state = hass.states.get(entry.entity_id)
    return state.name if state is not None else entry.entity_id


@callback
def resolve(hass: HomeAssistant, meters: Iterable[ConfigSubentry]) -> Selection:
    """Bilde aus den gewählten Zählern die Knoten und Datenpunkte für die Cloud."""
    selection = Selection()
    entities = er.async_get(hass)
    devices = dr.async_get(hass)
    for meter in meters:
        device_id: str | None = meter.data.get(CONF_DEVICE)
        sensors: Mapping[str, str] = meter.data[CONF_SENSORS]
        device = devices.async_get(device_id) if device_id else None
        found = {
            role: entities.entities.get_entry(ident) for role, ident in sensors.items()
        }
        if None in found.values() or (device_id and device is None):
            selection.missing.append(meter.title)
        members = sorted(
            (
                (entry, role)
                for role, entry in found.items()
                if entry and quantity_of(entry) is not None
            ),
            key=lambda member: member[0].entity_id,
        )
        # Ein Sensor ohne Gerät ist sein eigener Knoten.
        key = node_key(meter.unique_id or "")
        if key is None or not members or (device_id and device is None):
            continue
        name = (
            device.name_by_user or device.name
            if device is not None
            else entry_name(hass, members[0][0])
        )
        # Hersteller und Modell stehen bei einem Kindgerät am Hauptgerät.
        hardware = (
            devices.async_get(device.parent_device_id)
            if isinstance(device, dr.ChildDeviceEntry)
            else device
        )
        if isinstance(hardware, dr.ChildDeviceEntry):
            hardware = None
        points = [_point(entry, key, role) for entry, role in members]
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
                for point, (entry, _) in zip(points, members, strict=True)
            ),
        )
    return selection


def _point(entry: er.RegistryEntry, node: str, role: str) -> Point:
    quantity = quantity_of(entry)
    assert quantity is not None
    # Passt die Angabe nicht mehr, geht der Wert ohne Rolle hinaus; geraten wird nicht.
    fits = role in fitting_roles(entry)
    return Point(entry.entity_id, node, entry.id, quantity, role if fits else None)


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
