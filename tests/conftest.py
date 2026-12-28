"""Gemeinsame Test-Fixtures."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Generator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import patch

from aiohttp.test_utils import TestServer
from homeassistant.config_entries import ConfigSubentryData
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.hausmeter_connect.const import (
    CONF_BASE_TOPIC,
    CONF_CLIENT_ID,
    CONF_DEVICE,
    CONF_HOST,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_SENSORS,
    CONF_SITE_NAME,
    CONF_TYPE,
    CONF_USERNAME,
    DOMAIN,
    SUBENTRY_METER,
)

from .cloud import BASE, PASSWORD, FakeBroker, FakePairing

SERIAL = "HMC-ABCD-2345"
MODULE = "custom_components.hausmeter_connect"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Eigene Integrationen in jedem Test laden."""


@pytest.fixture(autouse=True)
def fast(tmp_path: Path) -> Generator[None]:
    """Keine Wartezeiten, eigener Puffer je Test."""
    with (
        patch(f"{MODULE}.cloud.RETRY_MIN", 0.01),
        patch(f"{MODULE}.cloud.RETRY_MAX", 0.05),
        patch(f"{MODULE}.cloud.BACKFILL_PAUSE", 0),
        patch(f"{MODULE}.coordinator.REGISTRY_COOLDOWN", 0),
        patch(f"{MODULE}.coordinator.buffer_path", return_value=tmp_path / "puffer.db"),
        patch(f"{MODULE}.buffer_path", return_value=tmp_path / "puffer.db"),
    ):
        yield


@pytest.fixture
async def broker(socket_enabled: None) -> AsyncGenerator[FakeBroker]:
    """Laufender Broker, der Werte annimmt."""
    server = FakeBroker()
    await server.start()
    server.accept()
    yield server
    await server.stop()


@pytest.fixture
async def pairing(broker: FakeBroker) -> AsyncGenerator[FakePairing]:
    """Laufende Kopplungsschnittstelle."""
    api = FakePairing(broker)
    server = TestServer(api.app(), host="127.0.0.1")
    await server.start_server()
    with patch(
        f"{MODULE}.config_flow.API_BASE_URL", f"http://127.0.0.1:{server.port}/api/v1"
    ):
        yield api
    await server.close()


@dataclass
class House:
    """Ein Haus mit einem Stromzähler, einer Wallbox und einem losen Sensor."""

    hass: HomeAssistant
    ids: dict[str, str] = field(default_factory=dict)
    meter: str = ""
    wallbox: str = ""

    def set(self, entity_id: str, value: Any, unit: str | None = None) -> None:
        """Setze einen Zustand."""
        entry = er.async_get(self.hass).async_get(entity_id)
        assert entry is not None
        self.hass.states.async_set(
            entity_id,
            str(value),
            {"unit_of_measurement": unit or entry.unit_of_measurement},
        )

    def meter_data(
        self, title: str, device: str | None, sensors: dict[str, str]
    ) -> ConfigSubentryData:
        """Ein gewählter Stromzähler, Rolle → Entitäts-ID."""
        chosen = {role: self.ids[entity_id] for role, entity_id in sensors.items()}
        return ConfigSubentryData(
            data={
                CONF_DEVICE: device,
                CONF_TYPE: "electricity",
                CONF_SENSORS: chosen,
            },
            subentry_type=SUBENTRY_METER,
            title=title,
            unique_id=device or next(iter(chosen.values())),
        )

    @property
    def meters(self) -> list[ConfigSubentryData]:
        """Zähler und Wallbox als Gerät, der lose Sensor einzeln."""
        return [
            self.meter_data(
                "Stromzähler",
                self.meter,
                {
                    "energy_import_total": "sensor.bezug",
                    "power_total": "sensor.leistung",
                },
            ),
            self.meter_data(
                "Wallbox", self.wallbox, {"power_total": "sensor.ladeleistung"}
            ),
            self.meter_data("Lose", None, {"energy_import_total": "sensor.lose"}),
        ]


@pytest.fixture
def house(hass: HomeAssistant) -> House:
    """Lege Geräte, Sensoren und Zustände an."""
    source = MockConfigEntry(domain="quelle")
    source.add_to_hass(hass)
    devices, entities = dr.async_get(hass), er.async_get(hass)
    result = House(hass)
    result.meter = devices.async_get_or_create(
        config_entry_id=source.entry_id,
        identifiers={("quelle", "zaehler")},
        name="Stromzähler",
        manufacturer="Muster",
        model="Z1",
        serial_number="4711",
    ).id
    result.wallbox = devices.async_get_or_create(
        config_entry_id=source.entry_id,
        identifiers={("quelle", "wallbox")},
        name="Wallbox",
    ).id
    for name, device, device_class, state_class, unit, value in (
        ("bezug", result.meter, "energy", "total_increasing", "kWh", 12.3456),
        ("leistung", result.meter, "power", "measurement", "kW", 1.5),
        ("temperatur", result.meter, "temperature", "measurement", "°C", 21),
        ("ladeleistung", result.wallbox, "power", "measurement", "W", 7360),
        ("lose", None, "energy", "total", "Wh", 99),
    ):
        entry = entities.async_get_or_create(
            "sensor",
            "quelle",
            f"uid-{name}",
            suggested_object_id=name,
            config_entry=source,
            device_id=device,
            original_device_class=device_class,
            original_name=name.capitalize(),
            unit_of_measurement=unit,
            capabilities={"state_class": state_class},
        )
        result.ids[entry.entity_id] = entry.id
        result.set(entry.entity_id, value)
    return result


@pytest.fixture
def entry(house: House, broker: FakeBroker) -> MockConfigEntry:
    """Gekoppelter Eintrag mit Auswahl."""
    return MockConfigEntry(
        domain=DOMAIN,
        title="Musterhaus",
        unique_id=SERIAL,
        data={
            CONF_HOST: "127.0.0.1",
            CONF_PORT: broker.port,
            CONF_CLIENT_ID: "gw-test",
            CONF_USERNAME: "gw-test",
            CONF_PASSWORD: PASSWORD,
            CONF_BASE_TOPIC: BASE,
            CONF_SITE_NAME: "Musterhaus",
        },
        subentries_data=house.meters,
    )
