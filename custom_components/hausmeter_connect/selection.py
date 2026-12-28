"""Was ein Mensch für HausMeter gewählt hat: Geräte und Sensoren, mit Rolle."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
import math
from typing import Final

from homeassistant.components.sensor import (
    ATTR_STATE_CLASS,
    DOMAIN as SENSOR_DOMAIN,
    SensorDeviceClass,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigSubentry
from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfVolume,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.util.unit_conversion import (
    BaseUnitConverter,
    ElectricCurrentConverter,
    ElectricPotentialConverter,
    EnergyConverter,
    PowerConverter,
    UnitlessRatioConverter,
    VolumeConverter,
)

from .const import (
    CONF_DEVICE,
    CONF_METER_NUMBER,
    CONF_NAME,
    CONF_POSITIVE,
    CONF_SENSORS,
    CONF_TYPE,
)
from .protocol import (
    CONTRACT,
    INVERTER,
    MAX_TEXT,
    STORAGE,
    Datapoint,
    MeterNumber,
    Node,
    node_key,
)

# Die Integration der HausMeter-Leseköpfe. Ihr `translation_key` ist die Rolle, die der
# Lesekopf selbst meldet: Dort steht fest, was ein Sensor misst.
READER_PLATFORM: Final = "hausmeter"

PHASES: Final = tuple(
    f"{kind}_l{phase}"
    for kind in ("power", "voltage", "current")
    for phase in (1, 2, 3)
)

# Felder von Wechselrichter und Speicher: Schlüssel der Cloud und Vorzeichen. Ohne
# Vorzeichen sagt der Mensch, was positiv bedeutet; die Hersteller machen es verschieden.
CONTRACT_FIELDS: Final[Mapping[str, tuple[str, int | None]]] = {
    "pv_power": ("pv-power", -1),
    "pv_energy": ("pv-energy", 1),
    "battery_soc": ("soc", 1),
    "battery_power": ("power", None),
    "battery_charge_power": ("power", 1),
    "battery_discharge_power": ("power", -1),
    "battery_energy_charged": ("energy-charged", 1),
    "battery_energy_discharged": ("energy-discharged", 1),
    "ac_power": ("ac-power", None),
    "ac_energy_import": ("ac-energy-import", 1),
    "ac_energy_export": ("ac-energy-export", 1),
}
# Was ein positiver Wert bedeuten kann; das Erste ist die Richtung der Cloud.
DIRECTIONS: Final[Mapping[str, tuple[str, str]]] = {
    "battery_power": ("charging", "discharging"),
    "ac_power": ("importing", "exporting"),
}
# Zwei Sensoren, die zusammen eine Leistung ergeben.
SPLIT_POWER: Final = ("battery_charge_power", "battery_discharge_power")

PV_FIELDS: Final = ("pv_power", "pv_energy")
BATTERY_FIELDS: Final = tuple(
    name for name in CONTRACT_FIELDS if name.startswith("battery_")
)
AC_FIELDS: Final = ("ac_power", "ac_energy_import", "ac_energy_export")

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
    "gas": ("gas_volume",),
    "inverter": (*PV_FIELDS, *BATTERY_FIELDS, *AC_FIELDS),
    "storage": BATTERY_FIELDS,
}
# Als was die Cloud den Knoten führt; ein Zähler braucht keine Angabe.
NODE_TYPES: Final[Mapping[str, str]] = {"inverter": INVERTER, "storage": STORAGE}
# Aufklappbare Abschnitte im Dialog.
SECTIONS: Final[Mapping[str, Mapping[str, tuple[str, ...]]]] = {
    "electricity": {"phases": PHASES},
    "inverter": {"pv": PV_FIELDS, "battery": BATTERY_FIELDS, "ac": AC_FIELDS},
}

# Einheiten, die Home Assistant anders schreibt als die Cloud; ein Anteil hat keine.
HA_UNITS: Final[Mapping[str, str | None]] = {"ratio": None, "l": UnitOfVolume.LITERS}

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
            "pv_energy",
            "battery_energy_charged",
            "battery_energy_discharged",
            "ac_energy_import",
            "ac_energy_export",
        ),
    ),
    SensorDeviceClass.POWER: Quantity(
        "W",
        PowerConverter,
        _NOW,
        (
            "power_total",
            "power_l1",
            "power_l2",
            "power_l3",
            "heat_power",
            "pv_power",
            "battery_power",
            *SPLIT_POWER,
            "ac_power",
        ),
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
    # Immer der Zählerstand in Litern. In Energie rechnet HausMeter um, denn Brennwert
    # und Zustandszahl kennt Home Assistant nicht.
    SensorDeviceClass.GAS: Quantity("l", VolumeConverter, _TOTAL, ("gas_volume",)),
    # Ein Ladezustand allein macht noch keinen Zähler: Den hat auch jedes Telefon.
    SensorDeviceClass.BATTERY: Quantity(
        "ratio", UnitlessRatioConverter, _NOW, ("battery_soc",)
    ),
}
METER_CLASSES: Final = tuple(
    str(name) for name in QUANTITIES if name != SensorDeviceClass.BATTERY
)


@dataclass(frozen=True, slots=True)
class Point:
    """Verbindet Sensoren mit ihrem Datenpunkt.

    Mehrere Sensoren werden mit ihrem Vorzeichen zusammengezählt.
    """

    sensors: tuple[tuple[str, int], ...]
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
    if (
        "gas_volume" in quantity.roles
        and entry.unit_of_measurement not in quantity.converter.VALID_UNITS
    ):
        # Manche Vorlage nennt sich Gas und meldet schon kWh.
        return ()
    known = reported_role(entry)
    return tuple(role for role in quantity.roles if known in (None, role))


@callback
def usable_entries(
    hass: HomeAssistant, device_id: str | None
) -> list[er.RegistryEntry]:
    """Sensoren, die zu einer Rolle passen: die eines Geräts, ohne Angabe alle."""
    registry = er.async_get(hass)
    found: Iterable[er.RegistryEntry] = (
        er.async_entries_for_device(registry, device_id)
        if device_id is not None
        else registry.entities.values()
    )
    usable = [entry for entry in found if fitting_roles(entry)]
    if all(fitting_roles(entry) == ("battery_soc",) for entry in usable):
        return []
    return sorted(usable, key=lambda entry: entry.entity_id)


@callback
def text_entries(hass: HomeAssistant, device_id: str) -> list[er.RegistryEntry]:
    """Alle Textsensoren eines Geräts; einer davon kann die Zählernummer sein."""
    found = er.async_entries_for_device(er.async_get(hass), device_id)
    return sorted(
        (
            entry
            for entry in found
            if entry.domain == SENSOR_DOMAIN
            and not (entry.device_class or entry.original_device_class)
            and not entry.unit_of_measurement
            and not (entry.capabilities or {}).get(ATTR_STATE_CLASS)
        ),
        key=lambda entry: entry.entity_id,
    )


def is_meter_id(entry: er.RegistryEntry) -> bool:
    """Ob ein HausMeter-Lesekopf hier die Geräte-ID des Zählers meldet."""
    return entry.platform == READER_PLATFORM and entry.unique_id.endswith(
        (".1-0:0.0.9", ".id")
    )


def _meter_number(
    hass: HomeAssistant, ident: str | None, known: dict[str, str]
) -> MeterNumber | None:
    """Lies die Zählernummer; fällt der Sensor aus, gilt die zuletzt gelesene."""
    entry = er.async_get(hass).entities.get_entry(ident) if ident else None
    if entry is None:
        return None
    state = hass.states.get(entry.entity_id)
    if state is not None and state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN):
        text = state.state.strip()
        # Eine gekürzte Nummer wäre eine falsche.
        if 0 < len(text) <= MAX_TEXT:
            known[entry.id] = text
    if (value := known.get(entry.id)) is None:
        return None
    return MeterNumber(entry.id, entry_name(hass, entry), value)


def entry_name(hass: HomeAssistant, entry: er.RegistryEntry) -> str:
    """Name des Sensors ohne den Namen des Geräts, soweit bekannt."""
    if name := entry.name or entry.original_name:
        return name
    state = hass.states.get(entry.entity_id)
    return state.name if state is not None else entry.entity_id


@callback
def resolve(
    hass: HomeAssistant,
    meters: Iterable[ConfigSubentry],
    numbers: dict[str, str] | None = None,
) -> Selection:
    """Bilde aus den gewählten Zählern die Knoten und Datenpunkte für die Cloud.

    `numbers` merkt sich die gelesenen Zählernummern über mehrere Aufrufe.
    """
    numbers = {} if numbers is None else numbers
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
        key = node_key(meter.unique_id or "")
        if key is None or not members or (device_id and device is None):
            continue
        name = (
            device.name_by_user or device.name
            if device is not None
            # Bis 0.2.0 stand hier ein einzelner Sensor ohne eigenen Namen.
            else meter.data.get(CONF_NAME) or entry_name(hass, members[0][0])
        )
        # Hersteller und Modell stehen bei einem Kindgerät am Hauptgerät.
        hardware = (
            devices.async_get(device.parent_device_id)
            if isinstance(device, dr.ChildDeviceEntry)
            else device
        )
        if isinstance(hardware, dr.ChildDeviceEntry):
            hardware = None
        points = _points(hass, key, meter, found, members)
        if not points:
            continue
        selection.points.extend(point for point, _ in points)
        selection.nodes[key] = Node(
            key=key,
            name=name,
            manufacturer=hardware.manufacturer if hardware else None,
            product=hardware.model if hardware else None,
            serial=hardware.serial_number if hardware else None,
            datapoints=tuple(datapoint for _, datapoint in points),
            type=NODE_TYPES.get(meter.data.get(CONF_TYPE, "")),
            meter_number=_meter_number(
                hass, meter.data.get(CONF_METER_NUMBER), numbers
            ),
        )
    return selection


def _points(
    hass: HomeAssistant,
    node: str,
    meter: ConfigSubentry,
    found: Mapping[str, er.RegistryEntry | None],
    members: Iterable[tuple[er.RegistryEntry, str]],
) -> list[tuple[Point, Datapoint]]:
    """Datenpunkte eines Knotens mit den Sensoren, aus denen sie kommen."""
    if meter.data.get(CONF_TYPE) in NODE_TYPES:
        return _contract_points(node, meter, found)
    points = []
    for entry, name in members:
        quantity = quantity_of(entry)
        assert quantity is not None
        # Passt die Angabe nicht mehr, geht der Wert ohne Rolle hinaus; geraten wird
        # nicht.
        role = name if name in fitting_roles(entry) else None
        points.append(
            (
                Point(((entry.entity_id, 1),), node, entry.id, quantity, role),
                Datapoint(entry.id, entry_name(hass, entry), quantity.unit, role),
            )
        )
    return points


def _contract_points(
    node: str, meter: ConfigSubentry, found: Mapping[str, er.RegistryEntry | None]
) -> list[tuple[Point, Datapoint]]:
    """Datenpunkte unter den Schlüsseln, die die Cloud vereinbart hat.

    Der Schlüssel sagt schon, was der Wert bedeutet. Passt ein Sensor nicht mehr dazu,
    entfällt der Datenpunkt ganz, auch wenn nur einer von zweien fehlt.
    """
    positive: Mapping[str, str] = meter.data.get(CONF_POSITIVE, {})
    sensors: dict[str, list[tuple[str, int]]] = {}
    broken: set[str] = set()
    for name, entry in found.items():
        key, sign = CONTRACT_FIELDS[name]
        if sign is None and (meaning := positive.get(name)) in DIRECTIONS[name]:
            sign = 1 if meaning == DIRECTIONS[name][0] else -1
        if entry is None or sign is None or name not in fitting_roles(entry):
            broken.add(key)
        else:
            sensors.setdefault(key, []).append((entry.entity_id, sign))
    points = []
    for key, agreed in CONTRACT.items():
        if key not in sensors or key in broken:
            continue
        datapoint = agreed
        if meter.data[CONF_TYPE] == "storage":
            # Ein Speicher ist selbst die Batterie und hat keine Kanäle.
            datapoint = replace(agreed, channel=None)
        quantity = next(q for q in QUANTITIES.values() if q.unit == datapoint.unit)
        points.append(
            (
                Point(tuple(sensors[key]), node, key, quantity, datapoint.role),
                datapoint,
            )
        )
    return points


@callback
def current_value(hass: HomeAssistant, entry: er.RegistryEntry) -> str:
    """Aktueller Wert zum Vergleich mit der Anzeige am Zähler."""
    state = hass.states.get(entry.entity_id)
    german = hass.config.language.startswith("de")
    try:
        value = float(state.state) if state is not None else math.nan
    except ValueError:
        value = math.nan
    if state is None or not math.isfinite(value):
        return "gerade kein Wert" if german else "no value right now"
    text = f"{value:.3f}"
    if german:
        # Auf Deutsch läse sich „8412.370“ als acht Millionen.
        text = text.replace(".", ",")
    return f"{text} {state.attributes.get(ATTR_UNIT_OF_MEASUREMENT, '')}".rstrip()


@callback
def read(hass: HomeAssistant, point: Point) -> float | None:
    """Aktueller Wert in der Einheit der Cloud, oder None, wenn es keinen gibt.

    Umgerechnet wird aus der Einheit, die der Zustand gerade trägt: Der Nutzer
    kann sie in Home Assistant jederzeit umstellen.
    """
    unit = point.quantity.unit
    total = 0.0
    for entity_id, sign in point.sensors:
        if (state := hass.states.get(entity_id)) is None:
            return None
        try:
            total += sign * point.quantity.converter.convert(
                float(state.state),
                state.attributes.get(ATTR_UNIT_OF_MEASUREMENT),
                HA_UNITS.get(unit, unit),
            )
        except ValueError, HomeAssistantError:
            return None
    if not math.isfinite(total) or (unit == "ratio" and not 0 <= total <= 1):
        return None
    return round(total, 3)
