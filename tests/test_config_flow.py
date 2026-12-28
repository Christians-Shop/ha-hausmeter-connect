"""Kopplung und Auswahl."""

from __future__ import annotations

from collections.abc import Iterable
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

from homeassistant.config_entries import SOURCE_USER, FlowType
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.translation import async_get_translations
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.hausmeter_connect import selection
from custom_components.hausmeter_connect.const import (
    CONF_BASE_TOPIC,
    CONF_DEVICE,
    CONF_METER_NUMBER,
    CONF_NAME,
    CONF_PASSWORD,
    CONF_POSITIVE,
    CONF_SENSORS,
    CONF_TYPE,
    DOMAIN,
    SUBENTRY_METER,
)
from custom_components.hausmeter_connect.protocol import (
    COUNTER_ROLES,
    datapoints,
    nodes,
    serial_number,
)
from custom_components.hausmeter_connect.selection import (
    DIRECTIONS,
    METER_TYPES,
    SECTIONS,
    fitting_roles,
    read,
    resolve,
)

from .cloud import BASE, PASSWORD, POLL_TOKEN, FakePairing
from .conftest import MODULE, SERIAL, House

type Result = dict[str, Any]


async def _start(hass: HomeAssistant) -> Result:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    return result


async def _confirm(hass: HomeAssistant, result: Result) -> Result:
    return await hass.config_entries.flow.async_configure(result["flow_id"], {})


async def _approve(hass: HomeAssistant, result: Result) -> Result:
    """Warte, bis die Kopplung entschieden ist."""
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    await hass.async_block_till_done()
    return await hass.config_entries.flow.async_configure(result["flow_id"])


async def test_pair(hass: HomeAssistant, pairing: FakePairing) -> None:
    """Code zeigen, auf Freigabe warten, Eintrag anlegen, Auswahl öffnen."""
    pairing.states = ["pending", 503, "approved"]
    result = await _confirm(hass, await _start(hass))
    assert result["progress_action"] == "wait_for_approval"
    assert result["description_placeholders"] == {
        "code": "ABCD-1234",
        "url": "https://example.invalid/verbinden?code=ABCD-1234",
    }
    with patch(f"{MODULE}.async_setup_entry", return_value=True):
        result = await _approve(hass, result)
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Musterhaus"
    assert result["data"][CONF_PASSWORD] == PASSWORD
    assert result["data"][CONF_BASE_TOPIC] == BASE
    assert result["next_flow"][0] is FlowType.CONFIG_SUBENTRIES_FLOW

    serial = result["result"].unique_id
    assert serial == serial_number(hass.data["core.uuid"])
    assert pairing.requests == [
        {
            "serialNumber": serial,
            "deviceType": "hausmeter_connect",
            "firmwareVersion": "0.3.0",
        }
    ]
    assert pairing.tokens == [POLL_TOKEN] * 3


@pytest.mark.parametrize(
    ("status", "body", "error"),
    [
        (503, None, "cannot_connect"),
        (429, None, "cannot_connect"),
        (400, None, "rejected"),
        (200, {"claimCode": "x"}, "cannot_connect"),
        (200, ["x"], "cannot_connect"),
    ],
)
async def test_start_fails_and_recovers(
    hass: HomeAssistant, pairing: FakePairing, status: int, body: Any, error: str
) -> None:
    """Kein Code zu bekommen beendet den Dialog nicht."""
    pairing.start_status, pairing.start_body = status, body
    result = await _confirm(hass, await _start(hass))
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}

    pairing.start_status, pairing.start_body = 200, None
    with patch(f"{MODULE}.async_setup_entry", return_value=True):
        result = await _approve(hass, await _confirm(hass, result))
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY


@pytest.mark.parametrize(
    ("state", "error"),
    [
        ("denied", "denied"),
        ("expired", "expired"),
        ("consumed", "rejected"),
        (404, "rejected"),
        ({"status": "approved"}, "rejected"),
    ],
)
async def test_not_approved_then_retry(
    hass: HomeAssistant, pairing: FakePairing, state: Any, error: str
) -> None:
    """Nach einer Ablehnung geht es mit einem neuen Code weiter."""
    pairing.states = [state]
    result = await _approve(hass, await _confirm(hass, await _start(hass)))
    assert (result["type"], result["step_id"]) == (FlowResultType.FORM, "retry")
    assert result["errors"] == {"base": error}

    pairing.start_status = 503
    result = await _confirm(hass, result)
    assert result["errors"] == {"base": "cannot_connect"}

    pairing.start_status, pairing.states = 200, ["approved"]
    with patch(f"{MODULE}.async_setup_entry", return_value=True):
        result = await _approve(hass, await _confirm(hass, result))
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_code_expires(hass: HomeAssistant, pairing: FakePairing) -> None:
    """Ohne Entscheidung endet das Warten mit dem Code."""
    pairing.lifetime = -1
    result = await _approve(hass, await _confirm(hass, await _start(hass)))
    assert result["errors"] == {"base": "expired"}


async def test_unexpected_error(hass: HomeAssistant, pairing: FakePairing) -> None:
    """Ein Programmfehler erscheint als solcher und steht im Protokoll."""
    with patch(
        f"{MODULE}.config_flow.PairingClient.async_wait", side_effect=RuntimeError("x")
    ):
        result = await _confirm(hass, await _start(hass))
        result = await _approve(hass, result)
    assert result["errors"] == {"base": "unknown"}


async def test_closing_the_dialog_stops_waiting(
    hass: HomeAssistant, pairing: FakePairing
) -> None:
    """Nach dem Schließen fragt niemand mehr nach."""
    pairing.states = ["pending"]
    result = await _confirm(hass, await _start(hass))
    hass.config_entries.flow.async_abort(result["flow_id"])
    await hass.async_block_till_done()


async def test_only_once(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Ein zweiter Eintrag ist nicht möglich."""
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "single_instance_allowed"


@pytest.mark.parametrize("source", ["reauth", "reconfigure"])
async def test_pair_again(
    hass: HomeAssistant, pairing: FakePairing, entry: MockConfigEntry, source: str
) -> None:
    """Erneutes Koppeln behält Installations-ID und Auswahl."""
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_PASSWORD: "alt"}
    )
    meters = dict(entry.subentries)
    if source == "reauth":
        result = await entry.start_reauth_flow(hass)
        assert result["step_id"] == "reauth_confirm"
    else:
        result = await entry.start_reconfigure_flow(hass)
        assert result["step_id"] == "reconfigure"
    with patch(f"{MODULE}.async_setup_entry", return_value=True):
        result = await _approve(hass, await _confirm(hass, result))
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == f"{source}_successful"
    assert entry.data[CONF_PASSWORD] == PASSWORD
    assert (entry.unique_id, dict(entry.subentries)) == (SERIAL, meters)
    assert pairing.requests[0]["serialNumber"] == SERIAL


async def _add(
    hass: HomeAssistant, entry: MockConfigEntry, picked: dict[str, str]
) -> Result:
    """Öffne „Zähler hinzufügen“ und wähle ein Gerät oder einen eigenen Namen."""
    flows = hass.config_entries.subentries
    result = await flows.async_init(
        (entry.entry_id, SUBENTRY_METER), context={"source": SOURCE_USER}
    )
    assert result["step_id"] == "user"
    return await flows.async_configure(result["flow_id"], picked)


async def _type(hass: HomeAssistant, result: Result, meter_type: str) -> Result:
    assert result["step_id"] == "type"
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {CONF_TYPE: meter_type}
    )
    assert result["step_id"] == "assign"
    return result


def _types(result: Result) -> tuple[str | None, list[str]]:
    """Vorgeschlagener Typ und die Auswahl."""
    ((key, selector),) = result["data_schema"].schema.items()
    return (key.description or {}).get("suggested_value"), selector.config["options"]


def _fields(result: Result) -> dict[str, tuple[str | None, list[str]]]:
    """Werte mit vorgeschlagener Entität und Auswahl, die Phasen eingeschlossen."""
    schema = dict(result["data_schema"].schema)
    for name in ("phases", "pv", "battery", "ac"):
        if (folded := schema.pop(name, None)) is not None:
            schema |= folded.schema.schema
    return {
        str(key): (
            key.description["suggested_value"],
            selector.config.get("include_entities") or selector.config["options"],
        )
        for key, selector in schema.items()
    }


@pytest.fixture
def empty(hass: HomeAssistant, entry: MockConfigEntry) -> MockConfigEntry:
    """Gekoppelt, aber noch ohne Zähler."""
    entry.add_to_hass(hass)
    for subentry_id in list(entry.subentries):
        hass.config_entries.async_remove_subentry(entry, subentry_id)
    return entry


async def test_add_and_edit_meter(
    hass: HomeAssistant, empty: MockConfigEntry, house: House
) -> None:
    """Gerät, Typ, Zuordnung; gesendet wird nur Zugeordnetes."""
    configure = hass.config_entries.subentries.async_configure
    result = await _add(hass, empty, {CONF_DEVICE: house.meter})
    # Ob Strom oder Wärme, weiß Home Assistant nicht: Es gibt keinen Vorschlag.
    # Ohne Gassensor steht auch kein Gaszähler zur Wahl.
    assert _types(result) == (None, [t for t in METER_TYPES if t != "gas"])
    result = await _type(hass, result, "electricity")
    assert result["description_placeholders"] == {"name": "Stromzähler"}
    fields = _fields(result)
    assert fields["energy_import_total"] == (None, ["sensor.bezug"])
    assert fields["power_l1"] == (None, ["sensor.leistung"])
    # Ohne passenden Sensor kein Feld.
    assert not {"voltage_l1", "heat_energy"} & fields.keys()

    result = await configure(result["flow_id"], {"phases": {}})
    assert result["errors"] == {"base": "nothing_selected"}
    result = await configure(
        result["flow_id"],
        {"power_total": "sensor.leistung", "phases": {"power_l1": "sensor.leistung"}},
    )
    assert result["errors"] == {"base": "used_twice"}
    # Nach einem Fehler steht die Eingabe noch da.
    assert _fields(result)["power_l1"][0] == "sensor.leistung"
    result = await configure(
        result["flow_id"], {"energy_import_total": "sensor.bezug", "phases": {}}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    (meter,) = empty.subentries.values()
    assert (meter.title, meter.unique_id) == ("Stromzähler", house.meter)
    bezug, leistung = house.ids["sensor.bezug"], house.ids["sensor.leistung"]
    assert meter.data == {
        CONF_DEVICE: house.meter,
        CONF_TYPE: "electricity",
        CONF_SENSORS: {"energy_import_total": bezug},
        CONF_METER_NUMBER: None,
        CONF_POSITIVE: {},
    }

    result = await empty.start_subentry_reconfigure_flow(hass, meter.subentry_id)
    assert _types(result)[0] == "electricity"
    result = await _type(hass, result, "electricity")
    assert _fields(result)["energy_import_total"][0] == "sensor.bezug"

    # Ein inzwischen deaktivierter Sensor behält beim Bearbeiten seine Zuordnung.
    er.async_get(hass).async_update_entity(
        "sensor.bezug", disabled_by=er.RegistryEntryDisabler.USER
    )
    result = await empty.start_subentry_reconfigure_flow(hass, meter.subentry_id)
    result = await _type(hass, result, "electricity")
    result = await configure(
        result["flow_id"], {"power_total": "sensor.leistung", "phases": {}}
    )
    assert result["reason"] == "reconfigure_successful"
    (meter,) = empty.subentries.values()
    assert meter.data[CONF_SENSORS] == {
        "power_total": leistung,
        "energy_import_total": bezug,
    }


async def test_heat_meter(
    hass: HomeAssistant, empty: MockConfigEntry, house: House
) -> None:
    """Ein Wärmezähler bekommt Wärme-Rollen."""
    result = await _add(hass, empty, {CONF_DEVICE: house.meter})
    result = await _type(hass, result, "heat")
    assert list(_fields(result)) == ["heat_energy", "heat_power"]
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {"heat_energy": "sensor.bezug", "heat_power": "sensor.leistung"},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    points = resolve(hass, empty.subentries.values()).points
    assert [(point.role, point.quantity.unit) for point in points] == [
        ("heat_energy", "Wh"),
        ("heat_power", "W"),
    ]
    # Auch ein Wärmezählerstand läuft über den Schutz vor Rücksprüngen.
    assert "heat_energy" in COUNTER_ROLES


@pytest.fixture
def gas(hass: HomeAssistant, house: House) -> str:
    """Ein Gaszähler mit zwei Gassensoren, dazu Durchfluss und eine Energie in kWh."""
    source = MockConfigEntry(domain="gas")
    source.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=source.entry_id, identifiers={("gas", "1")}, name="Gaszähler"
    )
    for name, device_id, device_class, state_class, unit, value in (
        ("Zählerstand", device.id, "gas", "total_increasing", "m³", 8412.37),
        ("Gas-Volumen", device.id, "gas", "total_increasing", "m³", 0),
        ("Momentan", device.id, "gas", "measurement", "m³", 1),
        ("Gas in kWh", device.id, "gas", "total_increasing", "kWh", 88000),
        ("Energie", device.id, "energy", "total_increasing", "kWh", 88000),
        ("Vorlage", None, "gas", "total", "ft³", 100),
    ):
        entry = er.async_get(hass).async_get_or_create(
            "sensor",
            "gas",
            name,
            suggested_object_id=f"g_{name}",
            config_entry=source,
            device_id=device_id,
            original_device_class=device_class,
            original_name=name,
            unit_of_measurement=unit,
            capabilities={"state_class": state_class},
        )
        house.ids[entry.entity_id] = entry.id
        house.set(entry.entity_id, value)
    return device.id


async def test_gas_meter(
    hass: HomeAssistant, empty: MockConfigEntry, house: House, gas: str
) -> None:
    """Zur Wahl stehen nur Zählerstände in Volumen, jeder mit seinem Wert."""
    hass.config.language = "de"
    result = await _add(hass, empty, {CONF_DEVICE: gas})
    # Die Energie in kWh passte auch zu einem Stromzähler; vorgeschlagen ist Gas.
    chosen, types = _types(result)
    assert chosen == "gas"
    assert "electricity" in types
    result = await _type(hass, result, "gas")
    assert _fields(result) == {
        "gas_volume": (
            None,
            [
                {"value": "sensor.g_gas_volumen", "label": "Gas-Volumen: 0,000 m³"},
                {"value": "sensor.g_zahlerstand", "label": "Zählerstand: 8412,370 m³"},
            ],
        )
    }
    configure = hass.config_entries.subentries.async_configure
    result = await configure(result["flow_id"], {})
    assert result["errors"] == {"base": "nothing_selected"}
    result = await configure(result["flow_id"], {"gas_volume": "sensor.g_zahlerstand"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    (node,) = resolve(hass, empty.subentries.values()).nodes.values()
    ident = house.ids["sensor.g_zahlerstand"]
    # Ein Einheitencode daneben machte die Einheit für HausMeter undeutbar.
    assert json.loads(datapoints(node))["datapoints"] == [
        {"key": ident, "name": "Zählerstand", "unit": "l", "role": "gas_volume"}
    ]
    assert "gas_volume" in COUNTER_ROLES
    for value, unit, litres in (
        (8412.37, "m³", 8412370),
        (8412370, "L", 8412370),
        (100, "ft³", 2831.685),
        (1, "CCF", 2831.685),
        (88000, "kWh", None),
        ("unavailable", "m³", None),
        ("unknown", "m³", None),
    ):
        house.set("sensor.g_zahlerstand", value, unit)
        assert _values(hass, empty) == {ident: litres}

    # Beim Bearbeiten steht die Wahl wieder da, auch ohne aktuellen Wert.
    (meter,) = empty.subentries.values()
    result = await empty.start_subentry_reconfigure_flow(hass, meter.subentry_id)
    assert _types(result)[0] == "gas"
    result = await _type(hass, result, "gas")
    chosen, options = _fields(result)["gas_volume"]
    assert chosen == "sensor.g_zahlerstand"
    assert options[1]["label"] == "Zählerstand: gerade kein Wert"
    hass.config.language = "en"
    result = await empty.start_subentry_reconfigure_flow(hass, meter.subentry_id)
    result = await _type(hass, result, "gas")
    assert [option["label"] for option in _fields(result)["gas_volume"][1]] == [
        "Gas-Volumen: 0.000 m³",
        "Zählerstand: no value right now",
    ]


async def test_gas_sensor_without_device(
    hass: HomeAssistant, empty: MockConfigEntry, house: House, gas: str
) -> None:
    """Ein eigener Name bietet alle Gassensoren an, mit vollem Namen, ohne kWh."""
    hass.states.async_set(
        "sensor.g_zahlerstand",
        "8412.37",
        {"unit_of_measurement": "m³", "friendly_name": "Gaszähler Zählerstand"},
    )
    result = await _add(hass, empty, {CONF_NAME: "Gas Keller"})
    # Was der Zähler misst, sagt sein Name nur dem Menschen.
    assert _types(result) == (None, list(METER_TYPES))
    result = await _type(hass, result, "gas")
    labels = {o["value"]: o["label"] for o in _fields(result)["gas_volume"][1]}
    assert labels.keys() == {
        "sensor.g_gas_volumen",
        "sensor.g_vorlage",
        "sensor.g_zahlerstand",
    }
    assert labels["sensor.g_zahlerstand"] == "Gaszähler Zählerstand: 8412.370 m³"
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"gas_volume": "sensor.g_vorlage"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert _values(hass, empty) == {house.ids["sensor.g_vorlage"]: 2831.685}


async def test_reading_head(hass: HomeAssistant, empty: MockConfigEntry) -> None:
    """Ein HausMeter-Lesekopf sagt selbst, was er misst: Alles ist vorgeschlagen."""
    source = MockConfigEntry(domain="hausmeter")
    source.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=source.entry_id, identifiers={("hausmeter", "1")}, name="Kopf"
    )
    for key, kind, state_class in (
        ("energy_export_total", "energy", "total_increasing"),
        ("energy_export_t1", "energy", "total_increasing"),
        ("power_total", "power", "measurement"),
    ):
        er.async_get(hass).async_get_or_create(
            "sensor",
            "hausmeter",
            key,
            suggested_object_id=key,
            device_id=device.id,
            config_entry=source,
            original_device_class=kind,
            translation_key=key,
            capabilities={"state_class": state_class},
        )
    result = await _add(hass, empty, {CONF_DEVICE: device.id})
    assert _types(result) == ("electricity", ["electricity"])
    # Einspeisung nach Tarif kennt HausMeter nicht, sie steht nirgends zur Wahl.
    number = er.async_get(hass).async_get_or_create(
        "sensor",
        "hausmeter",
        "kopf_ch0.1-0:0.0.9",
        suggested_object_id="nummer",
        device_id=device.id,
        config_entry=source,
    )
    result = await _type(hass, result, "electricity")
    assert _fields(result) == {
        "energy_export_total": (
            "sensor.energy_export_total",
            ["sensor.energy_export_total"],
        ),
        "power_total": ("sensor.power_total", ["sensor.power_total"]),
        CONF_METER_NUMBER: ("sensor.nummer", ["sensor.nummer"]),
    }
    configure = hass.config_entries.subentries.async_configure
    assigned = {"power_total": "sensor.power_total"}
    result = await configure(
        result["flow_id"], {**assigned, CONF_METER_NUMBER: "sensor.nummer"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    (meter,) = empty.subentries.values()
    assert meter.data[CONF_METER_NUMBER] == number.id

    # Beim Bearbeiten steht sie wieder da und lässt sich wegnehmen.
    result = await empty.start_subentry_reconfigure_flow(hass, meter.subentry_id)
    result = await _type(hass, result, "electricity")
    assert _fields(result)[CONF_METER_NUMBER][0] == "sensor.nummer"
    await configure(result["flow_id"], assigned)
    (meter,) = empty.subentries.values()
    assert meter.data[CONF_METER_NUMBER] is None


async def test_type_names_reach_the_dialog(
    hass: HomeAssistant, empty: MockConfigEntry
) -> None:
    """Home Assistant liefert die Namen der Typen für den Dialog aus."""
    texts = await async_get_translations(hass, "de", "selector", {DOMAIN})
    prefix = f"component.{DOMAIN}.selector.meter_type.options."
    assert {
        key.removeprefix(prefix): text
        for key, text in texts.items()
        if key.startswith(prefix)
    } == {
        "electricity": "Stromzähler",
        "heat": "Wärmemengenzähler",
        "gas": "Gaszähler",
        "inverter": "Wechselrichter",
        "storage": "Speicher",
    }


async def test_own_name(
    hass: HomeAssistant, empty: MockConfigEntry, house: House
) -> None:
    """Ein selbst benannter Zähler sammelt Sensoren aus dem ganzen Haus."""
    configure = hass.config_entries.subentries.async_configure
    result = await _add(hass, empty, {CONF_NAME: "  Werkstatt "})
    result = await _type(hass, result, "electricity")
    assert result["description_placeholders"] == {"name": "Werkstatt"}
    fields = _fields(result)
    assert fields["energy_import_total"] == (None, ["sensor.bezug", "sensor.lose"])
    assert fields["power_total"] == (None, ["sensor.ladeleistung", "sensor.leistung"])
    result = await configure(
        result["flow_id"],
        {
            "energy_import_total": "sensor.lose",
            "power_total": "sensor.ladeleistung",
            "phases": {},
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    (meter,) = empty.subentries.values()
    assert (meter.title, meter.data[CONF_NAME]) == ("Werkstatt", "Werkstatt")
    assert meter.data[CONF_DEVICE] is None
    ((key, node),) = resolve(hass, empty.subentries.values()).nodes.items()
    # Weder Name noch Sensor stecken in der Kennung.
    assert key == f"ha.{meter.unique_id}"
    assert meter.unique_id not in house.ids.values()
    assert (node.name, node.manufacturer, len(node.datapoints)) == (
        "Werkstatt",
        None,
        2,
    )

    # Umbenennen und Sensoren tauschen lassen die Kennung stehen.
    er.async_get(hass).async_remove("sensor.lose")
    result = await empty.start_subentry_reconfigure_flow(hass, meter.subentry_id)
    assert result["step_id"] == "rename"
    result = await configure(result["flow_id"], {CONF_NAME: " "})
    assert result["errors"] == {CONF_NAME: "name_missing"}
    result = await configure(result["flow_id"], {CONF_NAME: "Garage"})
    result = await _type(hass, result, "electricity")
    assert _fields(result)["power_total"][0] == "sensor.ladeleistung"
    result = await configure(
        result["flow_id"],
        {
            "energy_import_total": "sensor.bezug",
            "power_total": "sensor.ladeleistung",
            "phases": {},
        },
    )
    assert result["reason"] == "reconfigure_successful"
    ((renamed, node),) = resolve(hass, empty.subentries.values()).nodes.items()
    assert (renamed, node.name) == (key, "Garage")
    assert [meter.title for meter in empty.subentries.values()] == ["Garage"]


async def test_own_name_refuses_used_sensors(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    """Was schon zu einem anderen Zähler gehört, würde doppelt gezählt."""
    entry.add_to_hass(hass)
    result = await _add(hass, entry, {CONF_NAME: "Doppelt"})
    result = await _type(hass, result, "electricity")
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"power_total": "sensor.leistung", "phases": {}}
    )
    assert result["errors"] == {"base": "used_elsewhere"}
    assert _fields(result)["power_total"][0] == "sensor.leistung"


async def test_single_sensor_from_earlier_versions(
    hass: HomeAssistant, entry: MockConfigEntry, house: House
) -> None:
    """Ein einzelner Sensor von früher behält seinen Verlauf und lässt sich ausbauen."""
    entry.add_to_hass(hass)
    lose = house.ids["sensor.lose"]
    assert resolve(hass, entry.subentries.values()).nodes[f"ha.{lose}"].name == "Lose"
    meter = next(m for m in entry.subentries.values() if m.unique_id == lose)
    configure = hass.config_entries.subentries.async_configure
    result = await entry.start_subentry_reconfigure_flow(hass, meter.subentry_id)
    result = await configure(result["flow_id"], {CONF_NAME: "Werkstatt"})
    result = await _type(hass, result, "electricity")
    assert _fields(result)["energy_import_total"][0] == "sensor.lose"
    result = await configure(
        result["flow_id"], {"energy_import_total": "sensor.lose", "phases": {}}
    )
    assert result["reason"] == "reconfigure_successful"
    node = resolve(hass, entry.subentries.values()).nodes[f"ha.{lose}"]
    assert (node.name, node.datapoints[0].key) == ("Werkstatt", lose)

    # Ohne jeden Sensor gibt es nichts zu bearbeiten.
    for entity_id in house.ids:
        er.async_get(hass).async_remove(entity_id)
    result = await entry.start_subentry_reconfigure_flow(hass, meter.subentry_id)
    assert (result["type"], result["reason"]) == (FlowResultType.ABORT, "no_sensors")
    result = await _add(hass, entry, {CONF_NAME: "Leer"})
    assert result["errors"] == {"base": "no_sensors"}


@pytest.fixture
def hybrid(hass: HomeAssistant, house: House) -> str:
    """Ein Hybrid-Wechselrichter mit Batterie und Netzseite."""
    source = MockConfigEntry(domain="pv")
    source.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=source.entry_id, identifiers={("pv", "1")}, name="Hybrid"
    )
    for name, device_class, state_class, unit, value in (
        ("pv", "power", "measurement", "kW", 3.2),
        ("ertrag", "energy", "total_increasing", "kWh", 1200),
        ("soc", "battery", "measurement", "%", 62),
        ("batterie", "power", "measurement", "W", 500),
        ("entladen", "power", "measurement", "W", 0),
        ("netz", "power", "measurement", "W", 2600),
    ):
        entry = er.async_get(hass).async_get_or_create(
            "sensor",
            "pv",
            name,
            suggested_object_id=f"h_{name}",
            config_entry=source,
            device_id=device.id,
            original_device_class=device_class,
            unit_of_measurement=unit,
            capabilities={"state_class": state_class},
        )
        house.ids[entry.entity_id] = entry.id
        house.set(entry.entity_id, value)
    return device.id


def _values(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, float | None]:
    points = resolve(hass, entry.subentries.values()).points
    return {point.key: read(hass, point) for point in points}


async def test_inverter(
    hass: HomeAssistant, empty: MockConfigEntry, house: House, hybrid: str
) -> None:
    """Ein Hybrid spricht die vereinbarten Schlüssel, je Teil ein Kanal."""
    configure = hass.config_entries.subentries.async_configure
    result = await _add(hass, empty, {CONF_DEVICE: hybrid})
    result = await _type(hass, result, "inverter")
    assert _fields(result)["battery_soc"] == (None, ["sensor.h_soc"])
    assert CONF_METER_NUMBER not in _fields(result)
    given: dict[str, dict[str, str]] = {
        "pv": {"pv_power": "sensor.h_pv", "pv_energy": "sensor.h_ertrag"},
        "battery": {
            "battery_soc": "sensor.h_soc",
            "battery_power": "sensor.h_batterie",
        },
        "ac": {"ac_power": "sensor.h_netz", "ac_power_positive": "exporting"},
    }
    # Was positiv heißt, sagt der Mensch.
    result = await configure(result["flow_id"], given)
    assert result["errors"] == {"battery": "direction_missing"}
    assert _fields(result)["ac_power_positive"][0] == "exporting"
    given["battery"]["battery_power_positive"] = "discharging"
    result = await configure(result["flow_id"], given)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    (meter,) = empty.subentries.values()
    assert meter.data[CONF_POSITIVE] == {
        "battery_power": "discharging",
        "ac_power": "exporting",
    }

    (node,) = resolve(hass, empty.subentries.values()).nodes.values()
    assert json.loads(datapoints(node)) == {
        "v": 2,
        "channels": [
            {"key": "pv", "name": "PV-Eingang"},
            {"key": "battery", "name": "Batterie"},
            {"key": "ac", "name": "Netzseite"},
        ],
        "datapoints": [
            {
                "key": "pv-power",
                "name": "PV-Leistung (− Erzeugung)",
                "u": 27,
                "role": "power_total",
                "channel": "pv",
            },
            {
                "key": "pv-energy",
                "name": "PV-Ertrag gesamt",
                "u": 30,
                "role": "energy_export_total",
                "channel": "pv",
            },
            {
                "key": "soc",
                "name": "Ladezustand",
                "unit": "ratio",
                "channel": "battery",
            },
            {
                "key": "power",
                "name": "Leistung (+ Laden, − Entladen)",
                "u": 27,
                "role": "power_total",
                "channel": "battery",
            },
            {
                "key": "ac-power",
                "name": "Leistung Netzseite (+ Bezug, − Abgabe)",
                "u": 27,
                "role": "power_total",
                "channel": "ac",
            },
        ],
    }
    assert json.loads(nodes(1, [node]))["nodes"][0]["type"] == "homeassistant_inverter"
    assert _values(hass, empty) == {
        "pv-power": -3200,
        "pv-energy": 1200000,
        "soc": 0.62,
        "power": -500,
        "ac-power": -2600,
    }
    # Ein Ladezustand über 100 % ist keiner.
    house.set("sensor.h_soc", 140)
    assert _values(hass, empty)["soc"] is None

    # Beim Bearbeiten steht alles wieder da; ein deaktivierter Sensor bleibt samt
    # Richtung zugeordnet, sein Wert geht aber nicht hinaus.
    er.async_get(hass).async_update_entity(
        "sensor.h_batterie", disabled_by=er.RegistryEntryDisabler.USER
    )
    assert "power" not in _values(hass, empty)
    result = await empty.start_subentry_reconfigure_flow(hass, meter.subentry_id)
    result = await _type(hass, result, "inverter")
    assert _fields(result)["ac_power_positive"][0] == "exporting"
    before = dict(meter.data)
    given["battery"] = {"battery_soc": "sensor.h_soc"}
    await configure(result["flow_id"], given)
    (meter,) = empty.subentries.values()
    assert dict(meter.data) == before


async def test_storage(
    hass: HomeAssistant, empty: MockConfigEntry, house: House, hybrid: str
) -> None:
    """Laden und Entladen in zwei Sensoren ergeben eine Leistung mit Vorzeichen."""
    configure = hass.config_entries.subentries.async_configure
    result = await _add(hass, empty, {CONF_DEVICE: hybrid})
    result = await _type(hass, result, "storage")
    charge = {"battery_charge_power": "sensor.h_batterie"}
    result = await configure(result["flow_id"], charge)
    assert result["errors"] == {"battery_charge_power": "power_incomplete"}
    both = {**charge, "battery_discharge_power": "sensor.h_entladen"}
    result = await configure(
        result["flow_id"],
        {
            **both,
            "battery_power": "sensor.h_netz",
            "battery_power_positive": "charging",
        },
    )
    assert result["errors"] == {"battery_charge_power": "power_twice"}
    result = await configure(result["flow_id"], both)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    (node,) = resolve(hass, empty.subentries.values()).nodes.values()
    assert node.type == "homeassistant_battery"
    assert [(point.key, point.channel) for point in node.datapoints] == [
        ("power", None)
    ]
    assert _values(hass, empty) == {"power": 500}
    house.set("sensor.h_batterie", 0)
    house.set("sensor.h_entladen", 800)
    assert _values(hass, empty) == {"power": -800}
    # Fehlt einer der beiden, gibt es keine halbe Leistung.
    house.set("sensor.h_entladen", "unavailable")
    assert _values(hass, empty) == {"power": None}
    er.async_get(hass).async_remove("sensor.h_entladen")
    assert not resolve(hass, empty.subentries.values()).nodes


async def test_battery_alone_is_no_meter(
    hass: HomeAssistant, empty: MockConfigEntry, hybrid: str
) -> None:
    """Einen Ladezustand hat auch ein Telefon."""
    for name in ("pv", "ertrag", "batterie", "entladen", "netz"):
        er.async_get(hass).async_remove(f"sensor.h_{name}")
    result = await _add(hass, empty, {CONF_DEVICE: hybrid})
    assert result["errors"] == {CONF_DEVICE: "no_sensors"}


async def test_role_needs_a_matching_sensor(hass: HomeAssistant) -> None:
    """Zu einer Energie, die kein Zählerstand ist, gibt es keine Rolle."""
    sensor = er.async_get(hass).async_get_or_create(
        "sensor",
        "test",
        "heute",
        original_device_class="energy",
        capabilities={"state_class": "measurement"},
    )
    assert fitting_roles(sensor) == ()


@pytest.mark.parametrize("language", ["de", "en"])
def test_every_type_and_value_has_a_name(language: str) -> None:
    """Ein neuer Typ ohne Text fiele sonst erst im Dialog auf."""
    path = Path(selection.__file__).parent / "translations" / f"{language}.json"
    texts = json.loads(path.read_text(encoding="utf-8"))
    assert texts["selector"]["meter_type"]["options"].keys() == METER_TYPES.keys()
    assign = texts["config_subentries"]["meter"]["step"]["assign"]
    directions = {
        f"{name}_positive": set(values) for name, values in DIRECTIONS.items()
    }
    for name, values in directions.items():
        assert texts["selector"][name]["options"].keys() == values

    def named(roles: Iterable[str]) -> set[str]:
        return {*roles, *({f"{role}_positive" for role in roles} & directions.keys())}

    flat = {CONF_METER_NUMBER}
    for meter_type, roles in METER_TYPES.items():
        sections = SECTIONS.get(meter_type, {})
        for name, members in sections.items():
            assert assign["sections"][name]["data"].keys() == named(members)
        folded = {role for members in sections.values() for role in members}
        flat |= named(set(roles) - folded)
    assert assign["data"].keys() == flat


async def test_add_refuses(
    hass: HomeAssistant, entry: MockConfigEntry, house: House
) -> None:
    """Was nicht geht, sagt das Formular am passenden Feld."""
    entry.add_to_hass(hass)
    for picked, errors in (
        ({}, {"base": "choose_one"}),
        ({CONF_NAME: " "}, {"base": "choose_one"}),
        ({CONF_DEVICE: house.meter, CONF_NAME: "Zähler"}, {"base": "choose_one"}),
        ({CONF_DEVICE: house.meter}, {CONF_DEVICE: "already_configured"}),
    ):
        assert (await _add(hass, entry, picked))["errors"] == errors
    with patch(f"{MODULE}.config_flow.MAX_NODES", 3):
        result = await hass.config_entries.subentries.async_init(
            (entry.entry_id, SUBENTRY_METER), context={"source": SOURCE_USER}
        )
    assert result["reason"] == "too_many_meters"
