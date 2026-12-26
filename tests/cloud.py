"""Nachgestellte HausMeter Cloud: Kopplung über HTTP und ein kleiner MQTT-Broker.

Der Broker spricht echtes MQTT 3.1.1 über TCP, soweit die Integration es
braucht. So läuft in den Tests dieselbe MQTT-Bibliothek wie im Betrieb.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
import json
import time
from typing import Any

from aiohttp import web

BASE = "hm/v2/gw-test"
PASSWORD = "geheim-mqtt"
POLL_TOKEN = "geheim-poll"


class FakeBroker:
    """Ein Broker für genau einen Client."""

    def __init__(self) -> None:
        """Beginne leer."""
        self.messages: list[tuple[str, dict[str, Any], bool]] = []
        self.retained_down: dict[str, dict[str, Any]] = {}
        self.connack = 0
        self.ack = True
        self.connects = 0
        self.clean_disconnects = 0
        self.will: tuple[str, str] | None = None
        self.port = 0
        self._server: asyncio.Server | None = None
        self._writers: list[asyncio.StreamWriter] = []
        self._changed = asyncio.Event()

    async def start(self, port: int = 0) -> None:
        """Lausche auf 127.0.0.1."""
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", port)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        """Beende den Broker und trenne alle."""
        if self._server is not None:
            self._server.close()
            self._server = None
        self.kick()

    def kick(self) -> None:
        """Reiße die Verbindung ab."""
        for writer in self._writers:
            writer.close()
        self._writers.clear()

    def push(self, topic: str, message: dict[str, Any]) -> None:
        """Sende eine behaltene Nachricht an den Client."""
        self.retained_down[topic] = message
        for writer in self._writers:
            self._send(writer, topic, message)

    def allow(self, *keys: str) -> None:
        """Lasse Geräte zu."""
        self.push(f"{BASE}/allow", {"v": 2, "allow": list(keys)})

    def accept(self, online: bool = True) -> None:
        """Melde, ob die Cloud Werte annimmt."""
        self.push("hm/v2/cloud/status", {"v": 2, "online": online})

    def on(self, topic: str) -> list[dict[str, Any]]:
        """Alles, was auf einem Thema ankam."""
        return [msg for name, msg, _ in self.messages if name == f"{BASE}/{topic}"]

    async def wait(self, check: Callable[[], Any]) -> Any:
        """Warte, bis `check` etwas liefert."""
        async with asyncio.timeout(5):
            while not (result := check()):
                self._changed.clear()
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout(0.05):
                        await self._changed.wait()
        return result

    @staticmethod
    def _packet(kind: int, body: bytes) -> bytes:
        size, length = len(body), bytearray()
        while True:
            size, digit = divmod(size, 128)
            length.append(digit | (0x80 if size else 0))
            if not size:
                return bytes([kind]) + bytes(length) + body

    def _send(
        self, writer: asyncio.StreamWriter, topic: str, message: dict[str, Any]
    ) -> None:
        name = topic.encode()
        payload = json.dumps(message).encode()
        writer.write(self._packet(0x30, len(name).to_bytes(2, "big") + name + payload))

    async def _serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        with contextlib.suppress(asyncio.IncompleteReadError, ConnectionError):
            while True:
                kind = (await reader.readexactly(1))[0]
                size, shift = 0, 0
                while True:
                    digit = (await reader.readexactly(1))[0]
                    size |= (digit & 0x7F) << shift
                    shift += 7
                    if not digit & 0x80:
                        break
                self._packet_in(kind, await reader.readexactly(size), writer)
        writer.close()

    def _packet_in(self, kind: int, body: bytes, writer: asyncio.StreamWriter) -> None:
        def text(at: int) -> tuple[str, int]:
            end = at + 2 + int.from_bytes(body[at : at + 2], "big")
            return body[at + 2 : end].decode(), end

        match kind >> 4:
            case 1:  # CONNECT
                self.connects += 1
                _client, at = text(10)
                topic, at = text(at)
                payload, at = text(at)
                self.will = (topic, payload)
                writer.write(bytes([0x20, 2, 0, self.connack]))
                if self.connack:
                    writer.close()
                else:
                    self._writers.append(writer)
            case 3:  # PUBLISH, QoS 1
                topic, at = text(0)
                mid = body[at : at + 2]
                message = json.loads(body[at + 2 :])
                if self.ack:
                    self.messages.append((topic, message, bool(kind & 1)))
                    writer.write(bytes([0x40, 2]) + mid)
            case 8:  # SUBSCRIBE
                topic, _ = text(2)
                writer.write(bytes([0x90, 3]) + body[:2] + b"\x01")
                if topic in self.retained_down:
                    self._send(writer, topic, self.retained_down[topic])
            case 12:  # PINGREQ
                writer.write(bytes([0xD0, 0]))
            case 14:  # DISCONNECT
                self.clean_disconnects += 1
                if writer in self._writers:
                    self._writers.remove(writer)
        self._changed.set()


class FakePairing:
    """Die zwei HTTP-Aufrufe der Kopplung."""

    def __init__(self, broker: FakeBroker) -> None:
        """Beginne mit einer sofort freigegebenen Anfrage."""
        self.broker = broker
        self.states: list[Any] = ["approved"]
        self.start_status = 200
        self.start_body: Any = None
        self.lifetime = 900.0
        self.requests: list[dict[str, Any]] = []
        self.tokens: list[str | None] = []

    def app(self) -> web.Application:
        """Die Anwendung für den Testserver."""
        app = web.Application()
        app.router.add_post("/api/v1/devices/claim-requests", self._start)
        app.router.add_get("/api/v1/devices/claim-requests/self", self._poll)
        return app

    async def _start(self, request: web.Request) -> web.Response:
        self.requests.append(await request.json())
        body = self.start_body or {
            "claimCode": "ABCD-1234",
            "claimUrl": "https://example.invalid/verbinden?code=ABCD-1234",
            "pollToken": POLL_TOKEN,
            "expiresAt": time.strftime(
                "%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + self.lifetime)
            ),
            "pollIntervalSeconds": 0.01,
        }
        return web.json_response(body, status=self.start_status)

    async def _poll(self, request: web.Request) -> web.Response:
        self.tokens.append(request.headers.get("X-Poll-Token"))
        state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        if isinstance(state, int):
            return web.json_response({}, status=state)
        if isinstance(state, dict):
            return web.json_response(state)
        body: dict[str, Any] = {"status": state}
        if state == "approved":
            body["siteName"] = "Musterhaus"
            body["mqtt"] = {
                "host": "127.0.0.1",
                "port": self.broker.port,
                "clientId": "gw-test",
                "username": "gw-test",
                "password": PASSWORD,
                "baseTopic": BASE,
            }
        return web.json_response(body)
