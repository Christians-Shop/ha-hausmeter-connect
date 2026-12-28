"""Vom Sensor bis zum Broker, mit echter MQTT-Verbindung."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable, Coroutine, Generator
from datetime import datetime, timedelta
import gc
from types import MappingProxyType
from typing import Any
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import (
    SOURCE_REAUTH,
    ConfigEntryState,
    ConfigSubentry,
)
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from pytest_homeassistant_custom_component.components.diagnostics import (
    get_diagnostics_for_config_entry,
)

from custom_components.hausmeter_connect.cloud import _Session
from custom_components.hausmeter_connect.const import (
    CONF_METER_NUMBER,
    CONF_PORT,
    CONF_TYPE,
    DOMAIN,
)
from custom_components.hausmeter_connect.pairing import Credentials
from custom_components.hausmeter_connect.selection import resolve

from .cloud import BASE, PASSWORD, FakeBroker
from .conftest import MODULE, SERIAL, House

type Tick = Callable[[], Coroutine[Any, Any, int]]


@pytest.fixture
def keys(house: House) -> dict[str, str]:
    """Knotenschlüssel der drei Geräte."""
    return {
        "meter": f"ha.{house.meter}",
        "wallbox": f"ha.{house.wallbox}",
        "lose": f"ha.{house.ids['sensor.lose']}",
    }


@pytest.fixture
def tick(hass: HomeAssistant, entry: MockConfigEntry) -> Tick:
    """Lasse einen Sendetakt vergehen; liefert die Messzeit."""
    clock = {"now": dt_util.utcnow()}

    async def run() -> int:
        # Vorspulen löst auch laufende Zeitgrenzen aus: erst Bestätigungen abwarten.
        session = entry.runtime_data._cloud._session
        while session is not None and session._acks:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
        clock["now"] += timedelta(seconds=61)
        with patch("homeassistant.util.dt.utcnow", return_value=clock["now"]):
            async_fire_time_changed(hass, clock["now"])
            await hass.async_block_till_done()
        # Gesendet wird im Hintergrund; darauf wartet Home Assistant nicht.
        async with entry.runtime_data._sending:
            pass
        return int(clock["now"].timestamp())

    return run


@pytest.fixture
async def running(
    hass: HomeAssistant, entry: MockConfigEntry, broker: FakeBroker
) -> AsyncGenerator[MockConfigEntry]:
    """Eingerichteter, verbundener Eintrag."""
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await broker.wait(lambda: entry.runtime_data.state.ready and broker.on("nodes"))
    yield entry
    if entry.state is ConfigEntryState.LOADED:
        await hass.config_entries.async_unload(entry.entry_id)


async def test_announce(
    broker: FakeBroker, running: MockConfigEntry, keys: dict[str, str]
) -> None:
    """Beim Verbinden meldet sich die Installation mit ihrem Fund."""
    await broker.wait(lambda: broker.on("status"))
    assert broker.on("hello")[0]["serialNumber"] == SERIAL
    assert broker.on("hello")[0]["product"] == "HausMeter Connect"
    assert broker.on("settings")[0]["settings"]["cloudInterval"] == "60"
    assert broker.on("status")[0]["online"] is True
    assert broker.will == (f"{BASE}/status", '{"v":2,"online":false}')
    assert {node["key"] for node in broker.on("nodes")[0]["nodes"]} == set(
        keys.values()
    )
    # Ohne Zulassung geht kein Katalog hinaus.
    assert not [topic for topic, _, _ in broker.messages if "/node/" in topic]


async def test_send_only_what_is_allowed(
    broker: FakeBroker,
    running: MockConfigEntry,
    keys: dict[str, str],
    house: House,
    tick: Tick,
) -> None:
    """Erst Katalog, dann Werte in Wh und W, nur für zugelassene Geräte."""
    meter = keys["meter"]
    broker.allow(meter)
    await broker.wait(lambda: broker.on(f"node/{meter}/datapoints"))
    ts = await tick()
    await broker.wait(lambda: broker.on(f"node/{meter}/telemetry"))
    bezug, leistung = house.ids["sensor.bezug"], house.ids["sensor.leistung"]
    assert broker.on(f"node/{meter}/datapoints") == [
        {
            "v": 2,
            "datapoints": [
                {"key": bezug, "name": "Bezug", "u": 30, "role": "energy_import_total"},
                {"key": leistung, "name": "Leistung", "u": 27, "role": "power_total"},
            ],
        }
    ]
    assert broker.on(f"node/{meter}/telemetry") == [
        {"v": 2, "ts": ts, "dp": {bezug: 12345.6, leistung: 1500}}
    ]
    assert broker.on(f"node/{meter}/status") == [{"v": 2, "online": True}]
    assert not broker.on(f"node/{keys['wallbox']}/telemetry")
    # Werte dürfen nicht behalten werden, Beschreibungen müssen es.
    assert {topic.rsplit("/", 1)[1] for topic, _, keep in broker.messages if keep} == {
        "hello",
        "status",
        "settings",
        "nodes",
        "datapoints",
    }


async def test_gap_stays_a_gap(
    broker: FakeBroker,
    running: MockConfigEntry,
    keys: dict[str, str],
    house: House,
    tick: Tick,
) -> None:
    """Fehlende Werte werden weder wiederholt noch zu null."""
    meter = keys["meter"]
    broker.allow(meter)
    await broker.wait(lambda: running.runtime_data.sending)
    house.set("sensor.leistung", "unavailable")
    house.set("sensor.bezug", "0")
    await tick()
    house.set("sensor.leistung", "nan")
    house.set("sensor.bezug", "0.02", "MWh")
    ts = await tick()
    await broker.wait(lambda: broker.on(f"node/{meter}/telemetry"))
    assert broker.on(f"node/{meter}/telemetry") == [
        {"v": 2, "ts": ts, "dp": {house.ids["sensor.bezug"]: 20000}}
    ]
    assert [msg["online"] for msg in broker.on(f"node/{meter}/status")] == [False, True]


async def test_gas_reading(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    broker: FakeBroker,
    house: House,
    tick: Tick,
) -> None:
    """Stillstand wird weiter gemeldet, Ausfall ist eine Lücke, eine kurze Null auch."""
    er.async_get(hass).async_update_entity(
        "sensor.lose", device_class="gas", unit_of_measurement="m³"
    )
    ident = house.ids["sensor.lose"]
    meter = house.meter_data("Gas", None, {"gas_volume": "sensor.lose"})
    meter["data"] = {**meter["data"], CONF_TYPE: "gas"}
    entry.add_to_hass(hass)
    for subentry_id in list(entry.subentries):
        hass.config_entries.async_remove_subentry(entry, subentry_id)
    hass.config_entries.async_add_subentry(
        entry, ConfigSubentry(**{**meter, "data": MappingProxyType(meter["data"])})
    )
    topic = f"node/ha.{ident}/telemetry"

    async def send(*values: Any) -> list[float]:
        """Ein Sendetakt je Stand; liefert, was davon ankam."""
        before = len(broker.on(topic))
        for value in values:
            house.set("sensor.lose", value, "m³")
            await tick()
        return [message["dp"][ident] for message in broker.on(topic)[before:]]

    async def start() -> None:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await broker.wait(lambda: entry.runtime_data.state.ready)
        broker.allow(f"ha.{ident}")
        await broker.wait(lambda: entry.runtime_data.sending)

    await start()
    assert await send(8412.37, 8412.37, 8412.37) == [8412370] * 3
    assert await send("unavailable", "unknown", 8412.37) == [8412370]
    assert await send(0, 0, 0, 0, 8412.38) == [8412380]
    # Nach einem Neustart ist kein früherer Stand bekannt; null geht trotzdem nicht.
    await hass.config_entries.async_unload(entry.entry_id)
    await start()
    assert await send(0, 0, 0, 0, 8412.38) == [8412380]
    await hass.config_entries.async_unload(entry.entry_id)


async def test_buffer_and_backfill(
    hass: HomeAssistant,
    broker: FakeBroker,
    running: MockConfigEntry,
    keys: dict[str, str],
    tick: Tick,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Bei Ausfall puffern, danach mit echter Messzeit nachliefern."""
    caplog.set_level("INFO", logger=MODULE)
    meter, state = keys["meter"], running.runtime_data.state
    broker.allow(meter)
    await broker.wait(lambda: running.runtime_data.sending)
    port = broker.port
    await broker.stop()
    await broker.wait(lambda: not state.connected)
    connection = hass.states.get("sensor.hausmeter_connect_connection")
    assert connection is not None
    assert connection.state == "disconnected"
    first, second = await tick(), await tick()
    assert state.pending == 2

    await broker.start(port)
    await broker.wait(lambda: broker.on(f"node/{meter}/backfill"))
    await broker.wait(lambda: state.pending == 0)
    assert [s["ts"] for s in broker.on(f"node/{meter}/backfill")[0]["samples"]] == [
        first,
        second,
    ]
    assert not broker.on(f"node/{meter}/telemetry")
    # Ausfall und Wiederkehr stehen je einmal im Protokoll.
    assert caplog.text.count("Keine Verbindung zur HausMeter Cloud") == 1
    assert caplog.text.count("Wieder mit der HausMeter Cloud verbunden") == 1


async def test_cloud_not_accepting(
    hass: HomeAssistant,
    broker: FakeBroker,
    running: MockConfigEntry,
    keys: dict[str, str],
    tick: Tick,
) -> None:
    """Verbunden heißt nicht, dass jemand zuhört."""
    state = running.runtime_data.state
    broker.allow(keys["meter"])
    await broker.wait(lambda: running.runtime_data.sending)
    broker.accept(False)
    await broker.wait(lambda: state.accepting is False)
    assert hass.states.get("sensor.hausmeter_connect_connection").state == "waiting"
    await tick()
    assert state.pending == 1
    # Ohne Bestätigung des Brokers gilt nichts als gesendet.
    with patch(f"{MODULE}.cloud.PUBLISH_TIMEOUT", 0.05):
        broker.ack = False
        broker.accept()
        await broker.wait(lambda: state.ready)
        await tick()
        assert state.pending == 2
    broker.ack = True
    await tick()
    await broker.wait(lambda: state.pending == 0)


async def test_revoked(
    broker: FakeBroker,
    running: MockConfigEntry,
    keys: dict[str, str],
    tick: Tick,
) -> None:
    """Eine zurückgenommene Zulassung beendet das Senden."""
    broker.allow(keys["meter"])
    await broker.wait(lambda: running.runtime_data.sending)
    broker.allow()
    await broker.wait(lambda: not running.runtime_data.sending)
    await tick()
    assert not broker.on(f"node/{keys['meter']}/telemetry")
    # Unlesbares ändert nichts.
    broker.push(f"{BASE}/allow", {"v": 1})
    await tick()


async def test_no_values_while_starting(
    hass: HomeAssistant,
    broker: FakeBroker,
    running: MockConfigEntry,
    keys: dict[str, str],
    tick: Tick,
) -> None:
    """Während des Starts wird nichts gesendet, auch kein „nicht erreichbar“."""
    broker.allow(keys["meter"])
    await broker.wait(lambda: running.runtime_data.sending)
    hass.set_state(CoreState.starting)
    await tick()
    assert not broker.on(f"node/{keys['meter']}/status")
    hass.set_state(CoreState.running)


async def test_wrong_clock(
    broker: FakeBroker,
    running: MockConfigEntry,
    keys: dict[str, str],
    freezer: FrozenDateTimeFactory,
) -> None:
    """Mit falsch gehender Uhr entstehen keine Werte."""
    broker.allow(keys["meter"])
    await broker.wait(lambda: running.runtime_data.sending)
    await running.runtime_data._async_send(datetime(2000, 1, 1, tzinfo=dt_util.UTC))
    assert running.runtime_data.state.pending == 0
    assert not broker.on(f"node/{keys['meter']}/telemetry")


async def test_registry_changes(
    hass: HomeAssistant,
    broker: FakeBroker,
    running: MockConfigEntry,
    keys: dict[str, str],
    house: House,
    tick: Tick,
) -> None:
    """Umbenennen behält den Schlüssel, Löschen meldet einen Hinweis."""
    meter = keys["meter"]
    broker.allow(meter)
    await broker.wait(lambda: broker.on(f"node/{meter}/datapoints"))
    er.async_get(hass).async_update_entity(
        "sensor.bezug", new_entity_id="sensor.neu", name="Netzbezug"
    )
    await tick()
    catalog = (await broker.wait(lambda: broker.on(f"node/{meter}/datapoints")[1:]))[0]
    names = {point["key"]: point["name"] for point in catalog["datapoints"]}
    assert names[house.ids["sensor.bezug"]] == "Netzbezug"

    issues = ir.async_get(hass)
    assert issues.async_get_issue(DOMAIN, "selection_missing") is None
    er.async_get(hass).async_remove("sensor.lose")
    dr.async_get(hass).async_remove_device(house.wallbox)
    await tick()
    issue = issues.async_get_issue(DOMAIN, "selection_missing")
    assert issue is not None
    assert issue.translation_placeholders == {"meters": "Wallbox, Lose"}
    await broker.wait(lambda: len(broker.on("nodes")[-1]["nodes"]) == 1)


async def test_child_device(
    hass: HomeAssistant, entry: MockConfigEntry, house: House
) -> None:
    """Kindgeräte erben Hersteller und Modell."""
    source = er.async_get(hass).async_get("sensor.bezug")
    assert source is not None
    child = dr.async_get(hass).async_get_or_create_child(
        config_entry_id=str(source.config_entry_id),
        parent_device_id=house.meter,
        identifiers={("quelle", "kanal2")},
        name="Kanal 2",
    )
    er.async_get(hass).async_update_entity("sensor.ladeleistung", device_id=child.id)
    meter = house.meter_data(
        "Kanal 2", child.id, {"power_total": "sensor.ladeleistung"}
    )
    (node,) = resolve(hass, [ConfigSubentry(**meter)]).nodes.values()  # type: ignore[arg-type]
    assert (node.key, node.name) == (f"ha.{child.id}", "Kanal 2")
    assert (node.manufacturer, node.product) == ("Muster", "Z1")


async def test_meter_number(
    hass: HomeAssistant,
    broker: FakeBroker,
    running: MockConfigEntry,
    keys: dict[str, str],
    house: House,
    tick: Tick,
) -> None:
    """Die Nummer kommt nach, sobald sie da ist, und bleibt bei einem Ausfall."""
    topic = f"node/{keys['meter']}/datapoints"
    source = er.async_get(hass).async_get("sensor.bezug")
    assert source is not None
    number = er.async_get(hass).async_get_or_create(
        "sensor",
        "quelle",
        "nummer",
        suggested_object_id="nummer",
        device_id=house.meter,
        original_name="Geräte-ID",
    )
    meter = next(m for m in running.subentries.values() if m.title == "Stromzähler")
    hass.config_entries.async_update_subentry(
        running, meter, data={**meter.data, CONF_METER_NUMBER: number.id}
    )
    await hass.async_block_till_done()
    broker.allow(keys["meter"])
    first = (await broker.wait(lambda: broker.on(topic)))[-1]
    assert not [point for point in first["datapoints"] if "value" in point]

    hass.states.async_set("sensor.nummer", "1 ISK 00 0815")
    await tick()
    expected = {
        "key": number.id,
        "name": "Geräte-ID",
        "obis": "1-0:0.0.9",
        "type": "string",
        "value": "1 ISK 00 0815",
    }
    await broker.wait(lambda: expected in broker.on(topic)[-1]["datapoints"])
    count = len(broker.on(topic))
    for state in ("unavailable", "x" * 65):
        hass.states.async_set("sensor.nummer", state)
        await tick()
    assert len(broker.on(topic)) == count


async def test_meter_changes_take_effect(
    hass: HomeAssistant,
    broker: FakeBroker,
    running: MockConfigEntry,
    keys: dict[str, str],
) -> None:
    """Ein entfernter Zähler verschwindet aus dem Fund, die anderen bleiben."""
    wallbox = next(
        meter for meter in running.subentries.values() if meter.title == "Wallbox"
    )
    hass.config_entries.async_remove_subentry(running, wallbox.subentry_id)
    await hass.async_block_till_done()
    await broker.wait(lambda: len(broker.on("nodes")[-1]["nodes"]) == 2)
    found = {node["key"] for node in broker.on("nodes")[-1]["nodes"]}
    assert found == {keys["meter"], keys["lose"]}


async def test_credentials_rejected(
    hass: HomeAssistant, entry: MockConfigEntry, broker: FakeBroker
) -> None:
    """Erst eine anhaltende Ablehnung verlangt eine neue Kopplung."""
    broker.connack = 5
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await broker.wait(lambda: broker.connects > 2)
    assert not list(entry.async_get_active_flows(hass, {SOURCE_REAUTH}))
    with patch(f"{MODULE}.cloud.REJECTED_AFTER", 0):
        await broker.wait(
            lambda: list(entry.async_get_active_flows(hass, {SOURCE_REAUTH}))
        )
    # Nimmt der Broker sie doch wieder an, ist die Aufforderung hinfällig.
    broker.connack = 0
    await broker.wait(
        lambda: not list(entry.async_get_active_flows(hass, {SOURCE_REAUTH}))
    )
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_broker_unavailable(
    hass: HomeAssistant, entry: MockConfigEntry, broker: FakeBroker
) -> None:
    """Ohne Cloud startet die Integration trotzdem, sonst ginge das Puffern nicht."""
    broker.connack = 3
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await broker.wait(lambda: broker.connects > 1)
    state = hass.states.get("sensor.hausmeter_connect_connection")
    assert state is not None
    assert state.state == "disconnected"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_never_unencrypted_to_the_internet(
    hass: HomeAssistant, entry: MockConfigEntry, broker: FakeBroker
) -> None:
    """Ohne TLS geht nichts aus dem Haus."""
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "host": "mqtt.example.com"}
    )
    with patch(f"{MODULE}.cloud.mqtt.Client") as client:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert await hass.config_entries.async_unload(entry.entry_id)
    client.assert_not_called()


async def test_tls_is_verified(
    hass: HomeAssistant, entry: MockConfigEntry, broker: FakeBroker
) -> None:
    """Auf dem TLS-Port wird verschlüsselt und das Zertifikat geprüft."""
    entry.add_to_hass(hass)
    with (
        patch(f"{MODULE}.cloud.TLS_PORT", broker.port),
        patch(f"{MODULE}.cloud.mqtt.Client.tls_set_context") as context,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await broker.wait(lambda: context.called)
        assert await hass.config_entries.async_unload(entry.entry_id)
    assert context.call_args.args[0].check_hostname


async def test_disconnect_nobody_waits_for(hass: HomeAssistant) -> None:
    """Ein Abriss, auf den niemand mehr wartet, landet nicht als Fehler im Protokoll."""
    errors: list[dict[str, Any]] = []
    hass.loop.set_exception_handler(lambda _loop, context: errors.append(context))
    credentials = Credentials("127.0.0.1", 1, "c", "u", PASSWORD, BASE, None)
    session = _Session(credentials, lambda _topic, _payload: None)
    session._disconnected()
    del session
    gc.collect()
    assert errors == []


async def test_unload_says_goodbye(
    hass: HomeAssistant, broker: FakeBroker, running: MockConfigEntry
) -> None:
    """Beim Entladen meldet sich die Installation ab."""
    assert await hass.config_entries.async_unload(running.entry_id)
    await broker.wait(lambda: broker.clean_disconnects)
    assert broker.on("status")[-1] == {"v": 2, "online": False}


@pytest.mark.parametrize("reachable", [True, False])
async def test_remove(
    hass: HomeAssistant, broker: FakeBroker, running: MockConfigEntry, reachable: bool
) -> None:
    """Beim Löschen erfährt HausMeter davon, wenn es erreichbar ist."""
    if not reachable:
        broker.connack = 3
    await hass.config_entries.async_remove(running.entry_id)
    await hass.async_block_till_done()
    assert bool(broker.on("unlink")) is reachable


async def test_buffer_fails(
    hass: HomeAssistant, entry: MockConfigEntry, broker: FakeBroker
) -> None:
    """Ohne Puffer wird die Einrichtung später wiederholt."""
    entry.add_to_hass(hass)
    with patch(f"{MODULE}.buffer.sqlite3.connect", side_effect=OSError("voll")):
        await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY


@pytest.fixture
def all_sensors() -> Generator[None]:
    """Auch die ab Werk ausgeschalteten Sensoren anlegen."""
    with patch(
        "homeassistant.helpers.entity.Entity.entity_registry_enabled_default", True
    ):
        yield


async def test_sensors(
    hass: HomeAssistant,
    all_sensors: None,
    broker: FakeBroker,
    running: MockConfigEntry,
    keys: dict[str, str],
    tick: Tick,
) -> None:
    """Zustand der Verbindung."""

    def state(key: str) -> str:
        found = hass.states.get(f"sensor.hausmeter_connect_{key}")
        assert found is not None
        return found.state

    assert state("connection") == "connected"
    assert state("allowed_devices") == "0"
    assert state("last_sent") == "unknown"
    broker.allow(keys["meter"], "ha.fremd")
    await broker.wait(lambda: running.runtime_data.sending)
    await tick()
    assert state("allowed_devices") == "1"
    assert state("last_sent") != "unknown"
    assert state("buffered_measurements") == "0"
    entity = er.async_get(hass).async_get("sensor.hausmeter_connect_connection")
    assert entity is not None
    assert entity.unique_id == f"{SERIAL}_connection"


async def test_diagnostics(
    hass: HomeAssistant,
    hass_client: Any,
    running: MockConfigEntry,
    keys: dict[str, str],
) -> None:
    """Hilfreich, aber ohne Zugangsdaten, Namen und Installations-ID."""
    data = await get_diagnostics_for_config_entry(hass, hass_client, running)
    text = str(data)
    for secret in (PASSWORD, SERIAL, "Musterhaus", "Stromzähler", "4711", "gw-test"):
        assert secret not in text
    assert data["broker"] == f"127.0.0.1:{running.data[CONF_PORT]}"
    assert {device["key"] for device in data["devices"]} == set(keys.values())
    assert data["devices"][0]["datapoints"][0]["has_value"] is True
