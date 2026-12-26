"""Nachrichten, Kennungen und Zählerstände."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from custom_components.hausmeter_connect import protocol
from custom_components.hausmeter_connect.protocol import (
    CounterGuard,
    Datapoint,
    Node,
    Sample,
)

VECTORS = json.loads((Path(__file__).parent / "fixtures/messages.json").read_text())


def _node(raw: dict) -> Node:
    points = tuple(Datapoint(**point) for point in raw.pop("datapoints", []))
    return Node(**raw, datapoints=points)


def test_messages_match_the_contract() -> None:
    """Jede Nachricht entspricht den vereinbarten Beispielen."""
    given, expected = VECTORS["input"], VECTORS["messages"]
    node = _node(dict(given["node"]))
    samples = [Sample(**sample) for sample in given["samples"]]
    ts = given["ts"]
    assert {
        "status": json.loads(protocol.status(3600, "1.2.3")),
        "offline": json.loads(protocol.online(False)),
        "settings": json.loads(protocol.settings(ts, 60)),
        "nodes": json.loads(protocol.nodes(ts, [node])),
        "datapoints": json.loads(protocol.datapoints(node)),
        "telemetry": json.loads(protocol.telemetry(samples[0])),
        "backfill": json.loads(protocol.backfill(samples)),
    } == expected


def test_serial_never_changes() -> None:
    """An der Installations-ID hängt das Gerät in HausMeter."""
    assert protocol.serial_number("0" * 32) == "HMC-GYYS-QX3W"


def test_node_key() -> None:
    """Der Schlüssel entsteht aus der ID; Unerlaubtes wird abgelehnt."""
    assert protocol.node_key("0a01484147c2") == "ha.0a01484147c2"
    assert protocol.node_key("Küche") is None
    assert protocol.node_key("a" * 62) is None


def test_limits() -> None:
    """Zu große Nachrichten entstehen gar nicht erst."""
    with pytest.raises(ValueError, match="256"):
        protocol.nodes(1, [Node(f"ha.{i}") for i in range(257)])
    with pytest.raises(ValueError, match="128"):
        protocol.datapoints(
            Node(
                "ha.1", datapoints=tuple(Datapoint(f"{i}", "", "W") for i in range(129))
            )
        )


def test_names_are_cut_between_characters() -> None:
    """Ein Umlaut an der Grenze wird nicht zerteilt."""
    message = json.loads(protocol.nodes(1, [Node("ha.1", name="x" * 119 + "ä")]))
    assert message["nodes"][0]["name"] == "x" * 119


def test_parse_allow() -> None:
    """Nur gültige Schlüssel der richtigen Protokollversion."""
    assert protocol.parse_allow(b'{"v":2,"allow":["ha.1","Falsch",3]}') == ["ha.1"]
    assert protocol.parse_allow(b'{"v":2}') == []
    for payload in (b"{", b"[]", b'{"v":1,"allow":[]}', b'{"v":2,"allow":"x"}'):
        with pytest.raises(ValueError):
            protocol.parse_allow(payload)


def test_parse_cloud_status() -> None:
    """Ohne klare Aussage gilt nichts."""
    assert protocol.parse_cloud_status(b'{"v":2,"online":true}') is True
    with pytest.raises(ValueError, match="online"):
        protocol.parse_cloud_status(b'{"v":2}')


def test_counter_guard() -> None:
    """Null nie, ein Rücksprung erst nach der dritten Bestätigung."""
    guard = CounterGuard()
    assert not guard.accept("n", "k", 0)
    assert not guard.accept("n", "k", float("nan"))
    assert guard.accept("n", "k", 100)
    assert not guard.accept("n", "k", 5)
    assert not guard.accept("n", "k", 0)
    assert guard.accept("n", "k", 101)
    assert [guard.accept("n", "k", 5) for _ in range(3)] == [False, False, True]
    assert guard.accept("n", "k", 6)
