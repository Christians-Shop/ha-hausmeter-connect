"""Puffer auf der Platte."""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path
import time
from unittest.mock import patch

import pytest

from custom_components.hausmeter_connect.buffer import MAX_AGE, Buffer, delete
from custom_components.hausmeter_connect.protocol import Sample

NOW = int(time.time())


@pytest.fixture
def path(tmp_path: Path) -> Path:
    """Ort des Puffers."""
    return tmp_path / "test.db"


@pytest.fixture
def buffer(path: Path) -> Generator[Buffer]:
    """Offener Puffer."""
    result = Buffer(path, max_rows=5)
    result.open("gw")
    yield result
    result.close()


def test_survives_restart(buffer: Buffer, path: Path) -> None:
    """Werte und Zulassung überstehen einen Neustart, die Datei ist privat."""
    buffer.set_allowed(["a"])
    buffer.add("a", Sample(NOW, {"x": 1.5}))
    buffer.close()
    again = Buffer(path)
    again.open("gw")
    assert again.allowed() == ["a"]
    assert again.peek("a") == [Sample(NOW, {"x": 1.5})]
    assert path.stat().st_mode & 0o777 == 0o600
    again.close()


def test_other_pairing_starts_empty(buffer: Buffer, path: Path) -> None:
    """Werte gehen nie an eine andere Kopplung."""
    buffer.set_allowed(["a"])
    buffer.add("a", Sample(NOW, {"x": 1}))
    buffer.close()
    again = Buffer(path)
    again.open("anderes")
    assert (again.pending(), again.allowed()) == (0, [])
    again.close()


def test_repeated_block_is_identical(buffer: Buffer) -> None:
    """Eine Wiederholung nimmt keine neuen Werte auf."""
    buffer.add("a", Sample(NOW, {"x": 1}))
    first = buffer.peek("a")
    buffer.add("a", Sample(NOW + 60, {"x": 2}))
    assert buffer.peek("a") == first
    buffer.commit("a")
    assert buffer.peek("a") == [Sample(NOW + 60, {"x": 2})]
    buffer.commit("a")
    assert buffer.peek("a") == []
    assert buffer.nodes() == []


def test_oldest_give_way(buffer: Buffer) -> None:
    """Zahl und Alter sind begrenzt."""
    buffer.add("a", Sample(NOW - MAX_AGE - 5, {"x": 0}))
    assert buffer.pending() == 0
    for i in range(8):
        buffer.add("a", Sample(NOW + i, {"x": i}))
    assert [sample.ts - NOW for sample in buffer.peek("a")] == [3, 4, 5, 6, 7]


def test_revoked_nodes_are_dropped(buffer: Buffer) -> None:
    """Was nicht mehr zugelassen ist, wird nicht nachgeliefert."""
    buffer.add("a", Sample(NOW, {"x": 1}))
    buffer.add("b", Sample(NOW, {"x": 1}))
    buffer.set_allowed(["b"])
    assert buffer.nodes() == ["b"]


def test_corrupt_file_is_replaced(path: Path) -> None:
    """Ein beschädigter Puffer verhindert den Start nicht."""
    path.write_bytes(b"kaputt" * 1000)
    buffer = Buffer(path)
    buffer.open("gw")
    assert buffer.pending() == 0
    buffer.close()
    delete(path)
    assert not path.exists()
    delete(path)


def test_unwritable_place_is_reported(tmp_path: Path) -> None:
    """Ein Fehler des Dateisystems ist keine Beschädigung."""
    with pytest.raises(OSError, match="Platte"), patch("sqlite3.connect") as connect:
        connect.side_effect = OSError("Platte")
        Buffer(tmp_path / "x.db").open("gw")
