"""Kopplung und Auswahl."""

from __future__ import annotations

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
    CONF_ENTITY,
    CONF_METER_NUMBER,
    CONF_PASSWORD,
    CONF_SENSORS,
    CONF_TYPE,
    DOMAIN,
    SUBENTRY_METER,
)
from custom_components.hausmeter_connect.protocol import COUNTER_ROLES, serial_number
from custom_components.hausmeter_connect.selection import (
    METER_TYPES,
    PHASES,
    fitting_roles,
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
            "deviceType": "hausmeter_gateway",
            "firmwareVersion": "0.1.0",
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
    """Öffne „Zähler hinzufügen“ und wähle ein Gerät oder einen Sensor."""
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
    if (phases := schema.pop("phases", None)) is not None:
        schema |= phases.schema.schema
    return {
        str(key): (
            key.description["suggested_value"],
            selector.config["include_entities"],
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
    assert _types(result) == (None, ["electricity", "heat"])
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
    prefix = f"component.{DOMAIN}.selector.meter_type.options"
    assert texts == {
        f"{prefix}.electricity": "Stromzähler",
        f"{prefix}.heat": "Wärmemengenzähler",
    }


async def test_sensor_without_device(
    hass: HomeAssistant, empty: MockConfigEntry, house: House
) -> None:
    """Ein loser Sensor ist sein eigener Zähler, einer mit Gerät öffnet das Gerät."""
    result = await _add(hass, empty, {CONF_ENTITY: "sensor.bezug"})
    assert result["description_placeholders"] == {"name": "Stromzähler"}
    result = await _add(hass, empty, {CONF_ENTITY: "sensor.lose"})
    result = await _type(hass, result, "electricity")
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"energy_export_total": "sensor.lose"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    (meter,) = empty.subentries.values()
    lose = house.ids["sensor.lose"]
    assert (meter.title, meter.unique_id) == ("Lose", lose)
    assert meter.data[CONF_SENSORS] == {"energy_export_total": lose}
    result = await empty.start_subentry_reconfigure_flow(hass, meter.subentry_id)
    result = await _type(hass, result, "electricity")
    assert _fields(result)["energy_export_total"][0] == "sensor.lose"

    er.async_get(hass).async_remove("sensor.lose")
    result = await empty.start_subentry_reconfigure_flow(hass, meter.subentry_id)
    assert (result["type"], result["reason"]) == (FlowResultType.ABORT, "no_sensors")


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
    phases = assign["sections"]["phases"]["data"]
    assert phases.keys() == set(PHASES)
    assert assign["data"].keys() | phases.keys() == {
        role for roles in METER_TYPES.values() for role in roles
    } | {CONF_METER_NUMBER}


async def test_add_refuses(
    hass: HomeAssistant, entry: MockConfigEntry, house: House
) -> None:
    """Was nicht geht, sagt das Formular am passenden Feld."""
    entry.add_to_hass(hass)
    hass.states.async_set("sensor.yaml", "1", {"device_class": "energy"})
    unsuitable = er.async_get(hass).async_get_or_create("sensor", "test", "text")
    for picked, errors in (
        ({}, {"base": "choose_one"}),
        (
            {CONF_DEVICE: house.meter, CONF_ENTITY: "sensor.lose"},
            {"base": "choose_one"},
        ),
        ({CONF_ENTITY: "sensor.yaml"}, {CONF_ENTITY: "no_unique_id"}),
        ({CONF_ENTITY: unsuitable.entity_id}, {CONF_ENTITY: "no_sensors"}),
        ({CONF_DEVICE: house.meter}, {CONF_DEVICE: "already_configured"}),
        ({CONF_ENTITY: "sensor.lose"}, {CONF_ENTITY: "already_configured"}),
    ):
        assert (await _add(hass, entry, picked))["errors"] == errors
    with patch(f"{MODULE}.config_flow.MAX_NODES", 3):
        result = await hass.config_entries.subentries.async_init(
            (entry.entry_id, SUBENTRY_METER), context={"source": SOURCE_USER}
        )
    assert result["reason"] == "too_many_meters"
