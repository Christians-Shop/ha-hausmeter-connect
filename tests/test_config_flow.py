"""Kopplung und Auswahl."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

from homeassistant.config_entries import SOURCE_USER, FlowType
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.hausmeter_connect.const import (
    CONF_BASE_TOPIC,
    CONF_DEVICES,
    CONF_ENTITIES,
    CONF_PASSWORD,
    CONF_ROLES,
    DOMAIN,
)
from custom_components.hausmeter_connect.protocol import COUNTER_ROLES, serial_number
from custom_components.hausmeter_connect.selection import resolve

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
    assert result["next_flow"][0] is FlowType.OPTIONS_FLOW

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
    options = dict(entry.options)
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
    assert (entry.unique_id, dict(entry.options)) == (SERIAL, options)
    assert pairing.requests[0]["serialNumber"] == SERIAL


async def test_select(
    hass: HomeAssistant, entry: MockConfigEntry, house: House
) -> None:
    """Auswahl speichert IDs statt Namen, Rollen nur wo jemand sie angibt."""
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(entry, options={})
    options = hass.config_entries.options
    result = await options.async_init(entry.entry_id)
    result = await options.async_configure(
        result["flow_id"],
        {CONF_DEVICES: [house.meter], CONF_ENTITIES: ["sensor.lose"]},
    )
    assert result["step_id"] == "roles"
    assert [str(key) for key in result["data_schema"].schema] == [
        "Stromzähler · Bezug (sensor.bezug)",
        "Stromzähler · Leistung (sensor.leistung)",
        "Lose (sensor.lose)",
    ]
    result = await options.async_configure(
        result["flow_id"],
        {
            "Stromzähler · Bezug (sensor.bezug)": "import",
            "Stromzähler · Leistung (sensor.leistung)": "total",
            "Lose (sensor.lose)": "none",
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    # Der Eintrag lädt danach neu; darauf warten, sonst endet der Test mittendrin.
    await hass.async_block_till_done()
    assert entry.options == {
        CONF_DEVICES: [house.meter],
        CONF_ENTITIES: [house.ids["sensor.lose"]],
        CONF_ROLES: {
            house.ids["sensor.bezug"]: "import",
            house.ids["sensor.leistung"]: "total",
        },
    }

    # Beim nächsten Öffnen steht die Auswahl wieder da, auch die Rollen.
    result = await options.async_init(entry.entry_id)
    defaults = {str(k): k.default() for k in result["data_schema"].schema}
    assert defaults == {CONF_DEVICES: [house.meter], CONF_ENTITIES: ["sensor.lose"]}
    result = await options.async_configure(result["flow_id"], defaults)
    assert [k.default() for k in result["data_schema"].schema] == [
        "import",
        "total",
        "none",
    ]


async def test_select_nothing(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Eine leere Auswahl ist erlaubt und fragt nicht nach Rollen."""
    entry.add_to_hass(hass)
    options = hass.config_entries.options
    result = await options.async_init(entry.entry_id)
    result = await options.async_configure(
        result["flow_id"], {CONF_DEVICES: [], CONF_ENTITIES: []}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    # Der Eintrag lädt danach neu; darauf warten, sonst endet der Test mittendrin.
    await hass.async_block_till_done()
    assert entry.options == {CONF_DEVICES: [], CONF_ENTITIES: [], CONF_ROLES: {}}


async def test_select_without_role(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Zu einer Energie, die kein Zählerstand ist, gibt es keine Rolle."""
    entry.add_to_hass(hass)
    sensor = er.async_get(hass).async_get_or_create(
        "sensor",
        "test",
        "heute",
        original_device_class="energy",
        capabilities={"state_class": "measurement"},
    )
    options = hass.config_entries.options
    result = await options.async_init(entry.entry_id)
    result = await options.async_configure(
        result["flow_id"], {CONF_DEVICES: [], CONF_ENTITIES: [sensor.entity_id]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    # Der Eintrag lädt danach neu; darauf warten, sonst endet der Test mittendrin.
    await hass.async_block_till_done()
    assert entry.options[CONF_ROLES] == {}


async def test_select_heat(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Ein Wärmezähler bekommt Wärme-Rollen, nie eine geratene für Strom."""
    entry.add_to_hass(hass)
    entities = er.async_get(hass)
    energy, power = (
        entities.async_get_or_create(
            "sensor",
            "test",
            kind,
            original_device_class=kind,
            capabilities={"state_class": state_class},
        )
        for kind, state_class in (
            ("energy", "total_increasing"),
            ("power", "measurement"),
        )
    )
    options = hass.config_entries.options
    result = await options.async_init(entry.entry_id)
    result = await options.async_configure(
        result["flow_id"],
        {CONF_DEVICES: [], CONF_ENTITIES: [energy.entity_id, power.entity_id]},
    )
    schema = result["data_schema"].schema
    assert [key.default() for key in schema] == ["none", "none"]
    result = await options.async_configure(
        result["flow_id"],
        dict(zip(map(str, schema), ("heat_energy", "heat_power"), strict=True)),
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    points = resolve(hass, entry.options).points
    assert [(point.role, point.quantity.unit) for point in points] == [
        ("heat_energy", "Wh"),
        ("heat_power", "W"),
    ]
    # Auch ein Wärmezählerstand läuft über den Schutz vor Rücksprüngen.
    assert "heat_energy" in COUNTER_ROLES


async def test_select_refuses(
    hass: HomeAssistant, entry: MockConfigEntry, house: House
) -> None:
    """Sensoren ohne eindeutige Kennung und zu viele Geräte."""
    entry.add_to_hass(hass)
    hass.states.async_set("sensor.yaml", "1", {"device_class": "energy"})
    options = hass.config_entries.options
    result = await options.async_init(entry.entry_id)
    result = await options.async_configure(
        result["flow_id"], {CONF_DEVICES: [], CONF_ENTITIES: ["sensor.yaml"]}
    )
    assert result["errors"] == {CONF_ENTITIES: "no_unique_id"}
    with patch(f"{MODULE}.config_flow.MAX_NODES", 1):
        result = await options.async_configure(
            result["flow_id"],
            {CONF_DEVICES: [house.meter, house.wallbox], CONF_ENTITIES: []},
        )
    assert result["errors"] == {"base": "too_many_devices"}
