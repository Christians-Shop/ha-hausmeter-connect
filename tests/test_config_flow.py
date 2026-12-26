"""Kopplung und Auswahl."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

from homeassistant.config_entries import SOURCE_USER, FlowType
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr, entity_registry as er
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.hausmeter_connect.const import (
    CONF_BASE_TOPIC,
    CONF_DEVICE,
    CONF_ENTITY,
    CONF_PASSWORD,
    CONF_SENSORS,
    DOMAIN,
    SUBENTRY_METER,
)
from custom_components.hausmeter_connect.protocol import COUNTER_ROLES, serial_number
from custom_components.hausmeter_connect.selection import resolve, role_choices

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


def _fields(result: Result) -> dict[str, tuple[str, list[str]]]:
    """Felder des Formulars mit Vorgabe und Auswahl."""
    return {
        str(key): (key.default(), selector.config["options"])
        for key, selector in result["data_schema"].schema.items()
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
    """Je Zähler nur seine Sensoren; gesendet wird nur Gewähltes."""
    configure = hass.config_entries.subentries.async_configure
    result = await _add(hass, empty, {CONF_DEVICE: house.meter})
    assert result["step_id"] == "sensors"
    assert result["description_placeholders"]["name"] == "Stromzähler"
    fields = _fields(result)
    assert list(fields) == ["Bezug", "Leistung"]
    assert {default for default, _ in fields.values()} == {"skip"}
    assert "heat_energy" in fields["Bezug"][1]

    result = await configure(result["flow_id"], {"Bezug": "skip", "Leistung": "skip"})
    assert result["errors"] == {"base": "nothing_selected"}
    with patch(f"{MODULE}.config_flow.MAX_DATAPOINTS", 0):
        result = await configure(
            result["flow_id"], {"Bezug": "import", "Leistung": "skip"}
        )
    assert result["errors"] == {"base": "too_many_sensors"}
    # Nach einem Fehler steht die Eingabe noch da.
    assert _fields(result)["Bezug"][0] == "import"
    result = await configure(result["flow_id"], {"Bezug": "import", "Leistung": "skip"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    (meter,) = empty.subentries.values()
    assert (meter.title, meter.unique_id) == ("Stromzähler", house.meter)
    bezug, leistung = house.ids["sensor.bezug"], house.ids["sensor.leistung"]
    assert meter.data == {CONF_DEVICE: house.meter, CONF_SENSORS: {bezug: "import"}}

    # Ein inzwischen deaktivierter Sensor behält beim Bearbeiten seine Angabe.
    er.async_get(hass).async_update_entity(
        "sensor.bezug", disabled_by=er.RegistryEntryDisabler.USER
    )
    result = await empty.start_subentry_reconfigure_flow(hass, meter.subentry_id)
    assert _fields(result)["Leistung"][0] == "skip"
    result = await configure(result["flow_id"], {"Leistung": "total"})
    assert result["reason"] == "reconfigure_successful"
    (meter,) = empty.subentries.values()
    assert meter.data[CONF_SENSORS] == {bezug: "import", leistung: "total"}


async def test_heat_meter(hass: HomeAssistant, empty: MockConfigEntry) -> None:
    """Ein Wärmezähler bekommt Wärme-Rollen; gleiche Namen bleiben unterscheidbar."""
    source = MockConfigEntry(domain="wmz")
    source.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=source.entry_id, identifiers={("wmz", "eg")}, name="WMZ EG"
    )
    for kind, state_class in (("energy", "total_increasing"), ("power", "measurement")):
        er.async_get(hass).async_get_or_create(
            "sensor",
            "wmz",
            kind,
            suggested_object_id=kind,
            device_id=device.id,
            config_entry=source,
            original_name="Wärme",
            original_device_class=kind,
            capabilities={"state_class": state_class},
        )
    result = await _add(hass, empty, {CONF_DEVICE: device.id})
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {
            "Wärme (sensor.energy)": "heat_energy",
            "Wärme (sensor.power)": "heat_power",
        },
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
    """Ein HausMeter-Lesekopf sagt selbst, was er misst; anderes steht nicht da."""
    source = MockConfigEntry(domain="hausmeter")
    source.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=source.entry_id, identifiers={("hausmeter", "1")}, name="Kopf"
    )
    for key, kind, state_class in (
        ("energy_export_total", "energy", "total_increasing"),
        ("energy_export_t1", "energy", "total_increasing"),
        ("heat_energy", "energy", "total_increasing"),
        ("heat_power", "power", "measurement"),
    ):
        er.async_get(hass).async_get_or_create(
            "sensor",
            "hausmeter",
            key,
            suggested_object_id=key,
            device_id=device.id,
            config_entry=source,
            original_name=key,
            original_device_class=kind,
            translation_key=key,
            capabilities={"state_class": state_class},
        )
    result = await _add(hass, empty, {CONF_DEVICE: device.id})
    assert {name: options for name, (_, options) in _fields(result).items()} == {
        "energy_export_total": ["skip", "none", "export"],
        "heat_energy": ["skip", "none", "heat_energy"],
        "heat_power": ["skip", "none", "heat_power"],
    }


async def test_sensor_without_device(
    hass: HomeAssistant, empty: MockConfigEntry, house: House
) -> None:
    """Ein loser Sensor ist sein eigener Zähler, einer mit Gerät öffnet das Gerät."""
    result = await _add(hass, empty, {CONF_ENTITY: "sensor.bezug"})
    assert list(_fields(result)) == ["Bezug", "Leistung"]
    result = await _add(hass, empty, {CONF_ENTITY: "sensor.lose"})
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"Lose": "none"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    (meter,) = empty.subentries.values()
    lose = house.ids["sensor.lose"]
    assert (meter.title, meter.unique_id) == ("Lose", lose)
    assert meter.data == {CONF_DEVICE: None, CONF_SENSORS: {lose: "none"}}
    result = await empty.start_subentry_reconfigure_flow(hass, meter.subentry_id)
    assert _fields(result)["Lose"][0] == "none"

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
    assert role_choices(sensor) == []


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
