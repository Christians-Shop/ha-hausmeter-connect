"""Puffer für Werte, die gerade nicht zur Cloud können.

SQLite statt JSON-Store: Bei einem Ausfall kommt jede Minute eine Zeile je
Gerät dazu, und geschrieben wird nur dann. Alle Methoden blockieren und gehören
in den Executor. Ohne Home-Assistant-Import.
"""

from __future__ import annotations

from collections.abc import Iterable
import contextlib
import json
import logging
from pathlib import Path
import sqlite3
import threading
import time

from .protocol import MAX_BACKFILL_SAMPLES, Sample

_LOGGER = logging.getLogger(__name__)

MAX_AGE = 7 * 24 * 3600
MAX_ROWS = 200_000

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sample (
  id INTEGER PRIMARY KEY AUTOINCREMENT, node TEXT NOT NULL, ts INTEGER NOT NULL,
  dp TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS sample_node ON sample (node, id);
CREATE INDEX IF NOT EXISTS sample_ts ON sample (ts);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


class Buffer:
    """Gepufferte Werte je Knoten, dazu die zuletzt bekannte Zulassung."""

    def __init__(self, path: Path, max_rows: int = MAX_ROWS) -> None:
        """Merke den Ort; geöffnet wird erst mit `open`."""
        self._path = path
        self._max_rows = max_rows
        self._lock = threading.Lock()
        self._db: sqlite3.Connection | None = None
        # Letzte Zeile eines Blocks, der schon einmal hinausging. Eine
        # Wiederholung muss denselben Zuschnitt haben, sonst zählt die Cloud
        # Werte doppelt.
        self._cut: dict[str, int] = {}

    @property
    def _conn(self) -> sqlite3.Connection:
        assert self._db is not None
        return self._db

    def open(self, device: str) -> None:
        """Öffne den Puffer. Werte einer anderen Kopplung werden verworfen."""
        try:
            self._connect()
        except sqlite3.DatabaseError as err:
            if isinstance(err, sqlite3.OperationalError):
                raise
            _LOGGER.warning("Puffer beschädigt, er wird neu angelegt: %s", err)
            self.close()
            delete(self._path)
            self._connect()
        if self._meta("device") != device:
            with self._lock, self._conn:
                self._conn.execute("DELETE FROM sample")
                self._conn.execute("DELETE FROM meta")
            self._set_meta("device", device)

    def _connect(self) -> None:
        self._db = sqlite3.connect(self._path, check_same_thread=False)
        self._db.executescript(_SCHEMA)
        self._path.chmod(0o600)

    def close(self) -> None:
        """Schließe den Puffer."""
        with self._lock:
            if self._db is not None:
                self._db.close()
                self._db = None

    def _meta(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM meta WHERE key = ?", (key,)
            ).fetchone()
        return None if row is None else str(row[0])

    def _set_meta(self, key: str, value: str) -> None:
        with self._lock, self._conn:
            self._conn.execute("REPLACE INTO meta VALUES (?, ?)", (key, value))

    def allowed(self) -> list[str]:
        """Zuletzt bekannte Zulassung, damit auch ohne Verbindung gepuffert wird."""
        return list(json.loads(self._meta("allowed") or "[]"))

    def set_allowed(self, keys: Iterable[str]) -> None:
        """Merke die Zulassung und verwirf Werte nicht mehr zugelassener Knoten."""
        keys = list(keys)
        self._set_meta("allowed", json.dumps(keys))
        for node in set(self.nodes()) - set(keys):
            with self._lock, self._conn:
                self._conn.execute("DELETE FROM sample WHERE node = ?", (node,))
            self._cut.pop(node, None)

    def add(self, node: str, sample: Sample) -> None:
        """Lege Werte ab. Zu alte und überzählige weichen, die ältesten zuerst."""
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO sample (node, ts, dp) VALUES (?, ?, ?)",
                (node, sample.ts, json.dumps(dict(sample.values))),
            )
            self._conn.execute(
                "DELETE FROM sample WHERE ts < ?", (int(time.time()) - MAX_AGE,)
            )
            self._conn.execute(
                "DELETE FROM sample WHERE id <= (SELECT id FROM sample "
                "ORDER BY id DESC LIMIT 1 OFFSET ?)",
                (self._max_rows,),
            )

    def nodes(self) -> list[str]:
        """Knoten mit gepufferten Werten."""
        with self._lock:
            rows = self._conn.execute("SELECT DISTINCT node FROM sample ORDER BY node")
            return [row[0] for row in rows]

    def pending(self) -> int:
        """Zahl der gepufferten Zeitpunkte."""
        with self._lock:
            row = self._conn.execute("SELECT count(*) FROM sample").fetchone()
        return int(row[0])

    def peek(self, node: str) -> list[Sample]:
        """Der nächste Block; bei einer Wiederholung derselbe."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, ts, dp FROM sample WHERE node = ? AND id <= ? "
                "ORDER BY id LIMIT ?",
                (node, self._cut.get(node, 2**62), MAX_BACKFILL_SAMPLES),
            ).fetchall()
        if rows:
            self._cut[node] = rows[-1][0]
        else:
            self._cut.pop(node, None)
        return [Sample(row[1], json.loads(row[2])) for row in rows]

    def commit(self, node: str) -> None:
        """Der zuletzt gelesene Block ist angekommen."""
        cut = self._cut.pop(node, 0)
        with self._lock, self._conn:
            self._conn.execute(
                "DELETE FROM sample WHERE node = ? AND id <= ?", (node, cut)
            )


def delete(path: Path) -> None:
    """Entferne die Datei des Puffers."""
    for suffix in ("", "-journal"):
        with contextlib.suppress(FileNotFoundError):
            path.with_name(path.name + suffix).unlink()
