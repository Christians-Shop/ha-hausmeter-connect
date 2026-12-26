"""Verbindung zur HausMeter Cloud über MQTT.

Ohne Home-Assistant-Import. paho läuft in einem eigenen Thread und meldet sich
nur über `call_soon_threadsafe`; aller Zustand gehört der Ereignisschleife.

Für jeden Verbindungsversuch entsteht ein neuer paho-Client. So kann paho keine
Nachricht nach einem Abriss selbst wiederholen, die hier schon gepuffert ist.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
import contextlib
from dataclasses import dataclass, field
import ipaddress
import logging
import random
import ssl
import time
from typing import Any

import paho.mqtt.client as mqtt
from paho.mqtt.enums import CallbackAPIVersion

from . import protocol
from .buffer import Buffer
from .pairing import Credentials
from .protocol import Node, Sample

_LOGGER = logging.getLogger(__name__)

TLS_PORT = 8883
KEEPALIVE = 60
CONNECT_TIMEOUT = 15.0
PUBLISH_TIMEOUT = 10.0
STATUS_INTERVAL = 300.0
RETRY_MIN = 1.0
RETRY_MAX = 300.0
BACKFILL_PAUSE = 1.0
# So lange muss der Broker die Zugangsdaten durchgehend ablehnen, bis sie als
# ungültig gelten. Bei einer Störung der Cloud lehnt er sie auch kurz ab.
REJECTED_AFTER = 3600.0


class ConnectionFailed(Exception):
    """Der Broker ist nicht erreichbar."""


class CredentialsRejected(ConnectionFailed):
    """Der Broker lehnt die Zugangsdaten ab."""


@dataclass(slots=True)
class CloudState:
    """Was die Sensoren und die Diagnose zeigen."""

    connected: bool = False
    # None: seit dem Verbinden hat sich die Annahmestelle nicht gemeldet.
    accepting: bool | None = None
    allowed: list[str] = field(default_factory=list)
    pending: int = 0
    last_sent: float | None = None

    @property
    def ready(self) -> bool:
        """Verbunden, und jemand nimmt die Werte an."""
        return self.connected and self.accepting is True


def _is_local(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_private
    except ValueError:
        return False


def _tls_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


def _retrieved(future: asyncio.Future[None]) -> None:
    """Hole die Ausnahme ab, auch wenn niemand mehr auf das Ergebnis wartet."""
    if not future.cancelled():
        future.exception()


class _Session:
    """Eine einzelne MQTT-Verbindung."""

    def __init__(
        self,
        credentials: Credentials,
        on_message: Callable[[str, bytes], None],
    ) -> None:
        self._credentials = credentials
        self._on_message = on_message
        self._loop = asyncio.get_running_loop()
        self._connack = self._future()
        self._acks: dict[int, asyncio.Future[None]] = {}
        self._client: mqtt.Client | None = None
        self.lost = asyncio.Event()

    def _future(self) -> asyncio.Future[None]:
        # Ein Abriss kann eintreffen, wenn der Wartende schon aufgegeben hat.
        future: asyncio.Future[None] = self._loop.create_future()
        future.add_done_callback(_retrieved)
        return future

    async def open(self) -> None:
        """Verbinde, oder melde warum nicht."""
        cred = self._credentials
        if cred.port != TLS_PORT and not _is_local(cred.host):
            raise ConnectionFailed(f"{cred.host}:{cred.port} ist unverschlüsselt")
        client = self._client = mqtt.Client(
            CallbackAPIVersion.VERSION2,
            client_id=cred.client_id,
            clean_session=False,
            reconnect_on_failure=False,
        )
        client.username_pw_set(cred.username, cred.password)
        client.will_set(f"{cred.base_topic}/status", protocol.online(False), 1, True)
        client.connect_timeout = CONNECT_TIMEOUT
        client.on_connect = self._paho_connect
        client.on_disconnect = self._paho_disconnect
        client.on_publish = self._paho_publish
        client.on_message = self._paho_message
        try:
            if cred.port == TLS_PORT:
                client.tls_set_context(
                    await self._loop.run_in_executor(None, _tls_context)
                )
            await self._loop.run_in_executor(
                None, client.connect, cred.host, cred.port, KEEPALIVE
            )
            client.loop_start()
            async with asyncio.timeout(CONNECT_TIMEOUT):
                await self._connack
        except (OSError, TimeoutError) as err:
            await self.close()
            raise ConnectionFailed(str(err) or type(err).__name__) from err
        except BaseException:
            await self.close()
            raise

    async def close(self) -> None:
        """Trenne geordnet; das Testament entfällt damit."""
        if (client := self._client) is None:
            return
        self._client = None
        client.disconnect()
        await self._loop.run_in_executor(None, client.loop_stop)
        self._fail_acks()

    def subscribe(self, topic: str) -> None:
        """Abonniere ein Thema."""
        if self._client is not None:
            self._client.subscribe(topic, 1)

    async def publish(self, topic: str, payload: str, retain: bool = False) -> bool:
        """Sende und warte auf die Bestätigung des Brokers."""
        if self._client is None or self.lost.is_set():
            return False
        info = self._client.publish(topic, payload, 1, retain)
        ack = self._acks[info.mid] = self._future()
        try:
            async with asyncio.timeout(PUBLISH_TIMEOUT):
                await ack
        except ConnectionFailed:
            return False
        except TimeoutError:
            # Eine stumme Verbindung ist keine: neu verbinden, solange puffern.
            _LOGGER.debug("Nicht bestätigt: %s", topic)
            self.lost.set()
            return False
        finally:
            self._acks.pop(info.mid, None)
        return True

    def _fail_acks(self) -> None:
        for ack in self._acks.values():
            if not ack.done():
                ack.set_exception(ConnectionFailed("getrennt"))

    # --- aus dem paho-Thread ------------------------------------------------

    def _call(self, func: Callable[..., None], *args: Any) -> None:
        # Beim Beenden kann die Schleife schon geschlossen sein.
        with contextlib.suppress(RuntimeError):
            self._loop.call_soon_threadsafe(func, *args)

    def _paho_connect(
        self, _client: Any, _userdata: Any, _flags: Any, reason: Any, _props: Any
    ) -> None:
        self._call(self._connected, str(reason), reason.is_failure)

    def _paho_disconnect(
        self, _client: Any, _userdata: Any, _flags: Any, _reason: Any, _props: Any
    ) -> None:
        self._call(self._disconnected)

    def _paho_publish(
        self, _client: Any, _userdata: Any, mid: int, _reason: Any, _props: Any
    ) -> None:
        self._call(self._published, mid)

    def _paho_message(
        self, _client: Any, _userdata: Any, message: mqtt.MQTTMessage
    ) -> None:
        self._call(self._on_message, message.topic, message.payload)

    # --- in der Ereignisschleife --------------------------------------------

    def _connected(self, reason: str, failed: bool) -> None:
        if self._connack.done():
            return
        if not failed:
            self._connack.set_result(None)
        elif reason in ("Not authorized", "Bad user name or password"):
            self._connack.set_exception(CredentialsRejected(reason))
        else:
            self._connack.set_exception(ConnectionFailed(reason))

    def _disconnected(self) -> None:
        self.lost.set()
        self._fail_acks()
        if not self._connack.done():
            self._connack.set_exception(ConnectionFailed("getrennt"))

    def _published(self, mid: int) -> None:
        if (ack := self._acks.get(mid)) is not None and not ack.done():
            ack.set_result(None)


class CloudClient:
    """Hält die Verbindung, meldet Geräte, sendet und liefert nach."""

    def __init__(
        self,
        credentials: Credentials,
        buffer: Buffer,
        serial: str,
        version: str,
        interval: int,
        on_change: Callable[[], None],
        on_credentials: Callable[[bool], None],
    ) -> None:
        """Merke, womit und wohin; verbunden wird in `run`."""
        self.state = CloudState()
        self._credentials = credentials
        self._base = credentials.base_topic
        self._buffer = buffer
        self._serial = serial
        self._version = version
        self._interval = interval
        self._on_change = on_change
        self._on_credentials = on_credentials
        self._nodes: dict[str, Node] = {}
        self._online: dict[str, bool] = {}
        # Was der Broker von uns behält: je Thema die zuletzt bestätigte Nachricht.
        self._retained: dict[str, str] = {}
        self._session: _Session | None = None
        self._sync = asyncio.Lock()
        self._drain = asyncio.Lock()
        self._tasks: set[asyncio.Task[None]] = set()
        self._started = time.monotonic()
        self._rejected_since: float | None = None
        self._down_logged = False

    # --- Verbindung ---------------------------------------------------------

    async def _io[*Ts, T](self, func: Callable[[*Ts], T], *args: *Ts) -> T:
        return await asyncio.get_running_loop().run_in_executor(None, func, *args)

    async def load(self) -> None:
        """Übernimm Zulassung und Füllstand aus dem Puffer."""
        self.state.allowed = await self._io(self._buffer.allowed)
        self.state.pending = await self._io(self._buffer.pending)

    async def run(self) -> None:
        """Verbinde und verbinde neu, bis die Aufgabe abgebrochen wird."""
        delay = RETRY_MIN
        try:
            while True:
                try:
                    await self._connect()
                except ConnectionFailed as err:
                    self._note_failure(err)
                    await asyncio.sleep(delay * random.uniform(0.5, 1))
                    delay = min(delay * 2, RETRY_MAX)
                    continue
                delay = RETRY_MIN
                await self._serve()
                self._note_failure(ConnectionFailed("Verbindung abgerissen"))
        finally:
            await self._shutdown()

    async def _connect(self) -> None:
        session = _Session(self._credentials, self._handle)
        await session.open()
        self._session = session
        self._retained.clear()
        # Was vor einem Abriss galt, sagt nichts über jetzt.
        self.state.connected, self.state.accepting = True, None
        self._rejected_since = None
        self._on_credentials(True)
        if self._down_logged:
            _LOGGER.info("Wieder mit der HausMeter Cloud verbunden")
            self._down_logged = False
        self._on_change()

    async def _serve(self) -> None:
        session = self._session
        assert session is not None
        session.subscribe(f"{self._base}/allow")
        session.subscribe(protocol.CLOUD_STATUS_TOPIC)
        await self._retain("hello", protocol.hello(self._serial, self._version))
        await self._retain("settings", protocol.settings(self._now(), self._interval))
        self._spawn(self._announce())
        while not session.lost.is_set():
            uptime = int(time.monotonic() - self._started)
            await self._retain("status", protocol.status(uptime, self._version))
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(STATUS_INTERVAL):
                    await session.lost.wait()
        self._session = None
        self.state.connected = False
        await session.close()

    def _note_failure(self, err: ConnectionFailed) -> None:
        self.state.connected, self.state.accepting = False, None
        if not self._down_logged:
            _LOGGER.info(
                "Keine Verbindung zur HausMeter Cloud (%s), Werte werden gepuffert", err
            )
            self._down_logged = True
        if isinstance(err, CredentialsRejected):
            now = time.monotonic()
            self._rejected_since = self._rejected_since or now
            if now - self._rejected_since >= REJECTED_AFTER:
                self._on_credentials(False)
        else:
            self._rejected_since = None
        self._on_change()

    async def _shutdown(self) -> None:
        for task in self._tasks:
            task.cancel()
        if (session := self._session) is not None:
            await session.publish(f"{self._base}/status", protocol.online(False), True)
            self._session = None
            await session.close()
        self.state.connected, self.state.accepting = False, None

    async def async_unlink(self) -> None:
        """Sage der Cloud, dass die Integration entfernt wurde."""
        session = _Session(self._credentials, lambda _topic, _payload: None)
        await session.open()
        try:
            await session.publish(f"{self._base}/unlink", protocol.unlink(self._now()))
            await session.publish(f"{self._base}/status", protocol.online(False), True)
        finally:
            await session.close()

    # --- Senden -------------------------------------------------------------

    @staticmethod
    def _now() -> int:
        return int(time.time())

    def _spawn(self, coro: Any) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _publish(self, topic: str, payload: str, retain: bool = False) -> bool:
        if (session := self._session) is None:
            return False
        return await session.publish(f"{self._base}/{topic}", payload, retain)

    async def _retain(self, topic: str, payload: str) -> bool:
        """Sende eine behaltene Nachricht, wenn der Broker sie noch nicht hat."""
        if self._retained.get(topic) == payload:
            return True
        if not await self._publish(topic, payload, True):
            return False
        self._retained[topic] = payload
        return True

    async def set_nodes(self, nodes: Mapping[str, Node]) -> None:
        """Übernimm die gewählten Geräte und melde, was sich geändert hat."""
        self._nodes = dict(nodes)
        self._online = {k: v for k, v in self._online.items() if k in self._nodes}
        self._retained.pop("nodes", None)
        await self._announce()

    async def _announce(self) -> None:
        """Melde den Fund und die Kataloge der zugelassenen Geräte."""
        async with self._sync:
            if self._session is None:
                return
            if "nodes" not in self._retained:
                await self._retain(
                    "nodes", protocol.nodes(self._now(), self._nodes.values())
                )
            for key in self.state.allowed:
                await self._describe(key)

    async def _describe(self, key: str) -> bool:
        """Katalog und Zustand eines Knotens; der Katalog geht vor jedem Wert."""
        if (node := self._nodes.get(key)) is None:
            return False
        if not await self._retain(f"node/{key}/datapoints", protocol.datapoints(node)):
            return False
        if (online := self._online.get(key)) is not None:
            await self._retain(f"node/{key}/status", protocol.online(online))
        return True

    async def send(self, ts: int, values: Mapping[str, Mapping[str, float]]) -> None:
        """Sende die Werte aller Geräte oder puffere sie.

        `values` nennt jedes gewählte Gerät; ohne Werte gilt es als nicht
        erreichbar. Eine Lücke bleibt eine Lücke.
        """
        for key, dp in values.items():
            self._online[key] = bool(dp)
            if key not in self.state.allowed:
                continue
            if self.state.connected:
                async with self._sync:
                    described = await self._describe(key)
            else:
                described = False
            if not dp:
                continue
            sample = Sample(ts, dp)
            if (
                self.state.ready
                and described
                and await self._publish(
                    f"node/{key}/telemetry", protocol.telemetry(sample)
                )
            ):
                self.state.last_sent = time.time()
            else:
                await self._io(self._buffer.add, key, sample)
        self.state.pending = await self._io(self._buffer.pending)
        self._on_change()
        if self.state.ready and self.state.pending:
            self._spawn(self._backfill())

    async def _backfill(self) -> None:
        """Liefere Gepuffertes nach, Block für Block."""
        if self._drain.locked():
            return
        async with self._drain:
            for key in await self._io(self._buffer.nodes):
                async with self._sync:
                    if not await self._describe(key):
                        continue
                while samples := await self._io(self._buffer.peek, key):
                    if not self.state.ready or not await self._publish(
                        f"node/{key}/backfill", protocol.backfill(samples)
                    ):
                        return
                    await self._io(self._buffer.commit, key)
                    self.state.last_sent = time.time()
                    self.state.pending = await self._io(self._buffer.pending)
                    self._on_change()
                    await asyncio.sleep(BACKFILL_PAUSE)

    # --- Empfangen ----------------------------------------------------------

    def _handle(self, topic: str, payload: bytes) -> None:
        try:
            if topic == protocol.CLOUD_STATUS_TOPIC:
                self.state.accepting = protocol.parse_cloud_status(payload)
                if self.state.ready:
                    self._spawn(self._backfill())
            elif topic == f"{self._base}/allow":
                self._spawn(self._allow(protocol.parse_allow(payload)))
        except ValueError as err:
            _LOGGER.debug("Unlesbare Nachricht auf %s: %s", topic, err)
        self._on_change()

    async def _allow(self, allowed: list[str]) -> None:
        self.state.allowed = allowed
        await self._io(self._buffer.set_allowed, allowed)
        self.state.pending = await self._io(self._buffer.pending)
        self._on_change()
        await self._announce()
