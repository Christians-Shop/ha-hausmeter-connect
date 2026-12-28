"""Geräteprotokoll der HausMeter Cloud: Kennungen, Grenzen, Nachrichten.

Ohne Home-Assistant-Import, ohne Netz, ohne Uhr. Alles, was über die Leitung
geht, entsteht hier.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import hashlib
import json
import math
import re
from typing import Any, Final

VERSION: Final = 2
CLOUD_STATUS_TOPIC: Final = "hm/v2/cloud/status"

# Für die Cloud ist die Integration ein eigener Gerätetyp, der sich wie ein
# Gateway verhält: ein Gerät, das für andere Geräte (Knoten) spricht.
DEVICE_TYPE: Final = "hausmeter_connect"
PRODUCT: Final = "HausMeter Connect"
MANUFACTURER: Final = "HausMeter"

MAX_NODES: Final = 256
MAX_DATAPOINTS: Final = 128
MAX_BACKFILL_SAMPLES: Final = 500
MAX_NAME: Final = 120
MAX_SERIAL: Final = 64

NODE_KEY = re.compile(r"[a-z0-9][a-z0-9._:-]{0,63}")

# Einheiten auf der Leitung als DLMS-Code.
UNIT_CODES: Final = {"W": 27, "Wh": 30, "A": 33, "V": 35}

COUNTER_ROLES: Final = frozenset(
    {
        "energy_import_total",
        "energy_import_t1",
        "energy_import_t2",
        "energy_export_total",
        "heat_energy",
        "gas_volume",
    }
)

# Kennzahl der Geräte-ID eines Zählers; an ihr erkennt die Cloud die Nummer.
METER_ID_OBIS: Final = "1-0:0.0.9"
MAX_TEXT: Final = 64

_SERIAL_ALPHABET: Final = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


@dataclass(frozen=True, slots=True)
class Datapoint:
    """Eine Messgröße eines Knotens."""

    key: str
    name: str
    unit: str
    role: str | None = None
    channel: str | None = None


# Wechselrichter und Speicher versteht die Cloud am Schlüssel des Datenpunkts, nicht an
# der Rolle: Diese Schlüssel sind vereinbart. Leistung ist positiv in Bezugsrichtung,
# erzeugter Strom also negativ, und eine Batterie lädt mit positiver Leistung.
CONTRACT: Final[Mapping[str, Datapoint]] = {
    point.key: point
    for point in (
        Datapoint("pv-power", "PV-Leistung (− Erzeugung)", "W", "power_total", "pv"),
        Datapoint("pv-energy", "PV-Ertrag gesamt", "Wh", "energy_export_total", "pv"),
        Datapoint("soc", "Ladezustand", "ratio", None, "battery"),
        Datapoint(
            "power", "Leistung (+ Laden, − Entladen)", "W", "power_total", "battery"
        ),
        Datapoint(
            "energy-charged", "Geladen gesamt", "Wh", "energy_import_total", "battery"
        ),
        Datapoint(
            "energy-discharged",
            "Entladen gesamt",
            "Wh",
            "energy_export_total",
            "battery",
        ),
        Datapoint(
            "ac-power",
            "Leistung Netzseite (+ Bezug, − Abgabe)",
            "W",
            "power_total",
            "ac",
        ),
        Datapoint(
            "ac-energy-import",
            "Aus dem Hausnetz bezogen",
            "Wh",
            "energy_import_total",
            "ac",
        ),
        Datapoint(
            "ac-energy-export",
            "Ins Hausnetz abgegeben",
            "Wh",
            "energy_export_total",
            "ac",
        ),
    )
}

# Aus jedem Kanal wird in der Cloud ein eigener Zählervorschlag mit diesem Namen.
CHANNELS: Final[Mapping[str, str]] = {
    "pv": "PV-Eingang",
    "battery": "Batterie",
    "ac": "Netzseite",
}

INVERTER: Final = "homeassistant_inverter"
STORAGE: Final = "homeassistant_battery"


@dataclass(frozen=True, slots=True)
class MeterNumber:
    """Die Zählernummer: eine Stammangabe im Katalog, kein Messwert."""

    key: str
    name: str
    value: str


@dataclass(frozen=True, slots=True)
class Node:
    """Ein Gerät aus Home Assistant, wie die Cloud es sieht."""

    key: str
    name: str | None = None
    manufacturer: str | None = None
    product: str | None = None
    serial: str | None = None
    datapoints: tuple[Datapoint, ...] = ()
    meter_number: MeterNumber | None = None
    # Nur bei Wechselrichter und Speicher; ein Zähler nennt keine Art.
    type: str | None = None


@dataclass(frozen=True, slots=True)
class Sample:
    """Werte eines Knotens zu einem Zeitpunkt (UTC-Sekunden)."""

    ts: int
    values: Mapping[str, float]


def serial_number(instance_id: str) -> str:
    """Installations-ID aus der Kennung von Home Assistant.

    Sie bleibt beim Löschen und Neueinrichten gleich, damit die Cloud die
    Installation wiedererkennt, und lässt keinen Rückschluss auf die Kennung zu.
    Diese Regel gilt für immer.
    """
    digest = hashlib.sha256(f"hausmeter_connect:{instance_id}".encode()).digest()
    chars = "".join(_SERIAL_ALPHABET[b % len(_SERIAL_ALPHABET)] for b in digest[:8])
    return f"HMC-{chars[:4]}-{chars[4:]}"


def node_key(registry_id: str) -> str | None:
    """Knotenschlüssel aus der ID eines Geräts oder Sensors, nie aus dem Namen.

    An ihm hängt der Verlauf in HausMeter. Diese Regel gilt für immer.
    """
    key = f"ha.{registry_id}"
    return key if NODE_KEY.fullmatch(key) else None


def _dump(message: Mapping[str, Any]) -> str:
    return json.dumps({"v": VERSION, **message}, separators=(",", ":"))


def _short(text: str | None, limit: int = MAX_NAME) -> str | None:
    """Kürze auf höchstens `limit` Bytes, ohne ein Zeichen zu zerteilen."""
    if not text:
        return None
    return text.encode()[:limit].decode(errors="ignore")


def _compact(fields: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in fields.items() if value is not None}


def hello(serial: str, version: str) -> str:
    """Wer sich hier meldet."""
    return _dump(
        {
            "deviceType": DEVICE_TYPE,
            "product": PRODUCT,
            "manufacturer": MANUFACTURER,
            "serialNumber": serial,
            "fw": version[:32],
            "hw": "home-assistant",
        }
    )


def status(uptime: int, version: str) -> str:
    """Lebenszeichen."""
    return _dump({"online": True, "uptime": uptime, "fw": version[:32]})


def online(is_online: bool) -> str:
    """Zustand eines Knotens; `False` ist zugleich das Testament der Verbindung."""
    return _dump({"online": is_online})


def settings(ts: int, interval: int) -> str:
    """Name und Sendetakt; aus dem Takt rechnet die Cloud „überfällig“."""
    return _dump(
        {
            "ts": ts,
            "rev": 1,
            "settings": {
                "cloudInterval": str(interval),
                "deviceName": "Home Assistant",
            },
        }
    )


def nodes(ts: int, found: Iterable[Node]) -> str:
    """Der vollständige Fund. Die Cloud verwirft ihn ganz, wenn er zu groß ist."""
    entries = [
        _compact(
            {
                "key": node.key,
                "name": _short(node.name),
                "type": node.type,
                "manufacturer": _short(node.manufacturer),
                "product": _short(node.product),
                "serial": _short(node.serial, MAX_SERIAL),
                "protocol": "home-assistant",
            }
        )
        for node in found
    ]
    if len(entries) > MAX_NODES:
        raise ValueError(f"{len(entries)} Geräte, erlaubt sind {MAX_NODES}")
    return _dump({"ts": ts, "nodes": entries})


def datapoints(node: Node) -> str:
    """Der Katalog eines Knotens."""
    entries = [
        _compact(
            {
                "key": dp.key,
                "name": _short(dp.name) or dp.key,
                "u": UNIT_CODES.get(dp.unit),
                "unit": None if dp.unit in UNIT_CODES else dp.unit,
                "role": dp.role,
                "channel": dp.channel,
            }
        )
        for dp in node.datapoints
    ]
    if (number := node.meter_number) is not None:
        entries.append(
            {
                "key": number.key,
                "name": _short(number.name) or number.key,
                "obis": METER_ID_OBIS,
                "type": "string",
                "value": number.value,
            }
        )
    if len(entries) > MAX_DATAPOINTS:
        raise ValueError(f"{len(entries)} Werte, erlaubt sind {MAX_DATAPOINTS}")
    # Nur Kanäle, unter denen etwas steht: Ein leerer Batteriekanal hieße „Hybrid“.
    used = {dp.channel for dp in node.datapoints}
    channels = [
        {"key": key, "name": name} for key, name in CHANNELS.items() if key in used
    ]
    return _dump(
        {**({"channels": channels} if channels else {}), "datapoints": entries}
    )


def telemetry(sample: Sample) -> str:
    """Werte eines Knotens."""
    return _dump({"ts": sample.ts, "dp": dict(sample.values)})


def backfill(samples: Iterable[Sample]) -> str:
    """Nachgelieferte Werte mit ihren echten Messzeiten."""
    return _dump(
        {
            "samples": [
                {"ts": sample.ts, "dp": dict(sample.values)}
                for sample in sorted(samples, key=lambda sample: sample.ts)
            ]
        }
    )


def unlink(ts: int) -> str:
    """Die Integration wurde in Home Assistant entfernt."""
    return _dump({"ts": ts, "reason": "local"})


def _parse(payload: bytes) -> dict[str, Any]:
    message = json.loads(payload)
    if not isinstance(message, dict) or message.get("v") != VERSION:
        raise ValueError("unbekannte Protokollversion")
    return message


def parse_allow(payload: bytes) -> list[str]:
    """Die vollständige Liste der Knoten, die senden dürfen."""
    allow = _parse(payload).get("allow") or []
    if not isinstance(allow, list):
        raise ValueError("allow ist keine Liste")
    return [key for key in allow if isinstance(key, str) and NODE_KEY.fullmatch(key)]


def parse_cloud_status(payload: bytes) -> bool:
    """Ob die Cloud gerade Werte annimmt."""
    value = _parse(payload).get("online")
    if not isinstance(value, bool):
        raise ValueError("online fehlt")
    return value


class CounterGuard:
    """Hält unglaubwürdige Zählerstände zurück.

    Ein Rücksprung sieht für die Cloud wie ein Zählerwechsel aus. Ein Stand von
    null geht deshalb nie hinaus und ein gefallener erst, wenn er sich
    `CONFIRMATIONS`-mal bestätigt hat.
    """

    CONFIRMATIONS: Final = 3

    def __init__(self) -> None:
        """Beginne ohne bekannte Stände."""
        self._last: dict[tuple[str, str], float] = {}
        self._fallen: dict[tuple[str, str], int] = {}

    def accept(self, node: str, key: str, value: float) -> bool:
        """Ob der Stand gesendet werden darf."""
        if not math.isfinite(value) or value <= 0:
            return False
        ident = (node, key)
        if value < self._last.get(ident, 0):
            self._fallen[ident] = self._fallen.get(ident, 0) + 1
            if self._fallen[ident] < self.CONFIRMATIONS:
                return False
        self._fallen.pop(ident, None)
        self._last[ident] = value
        return True
