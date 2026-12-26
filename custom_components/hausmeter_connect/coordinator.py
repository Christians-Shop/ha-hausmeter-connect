"""Verbindet Home Assistant mit der Cloud: Werte abholen, Änderungen melden."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import datetime
import logging
from pathlib import Path
from typing import Any

from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import CALLBACK_TYPE, CoreState, Event, HomeAssistant, callback
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.dispatcher import (
    async_dispatcher_connect,
    async_dispatcher_send,
)
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from . import protocol
from .buffer import Buffer
from .cloud import CloudClient, CloudState
from .const import (
    BUFFER_FILE,
    CONF_BASE_TOPIC,
    CONF_CLIENT_ID,
    CONF_HOST,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_SITE_NAME,
    CONF_USERNAME,
    DOMAIN,
    ISSUE_MISSING,
    ISSUE_TOO_MANY,
    SEND_INTERVAL,
)
from .pairing import Credentials
from .selection import Selection, read, resolve

_LOGGER = logging.getLogger(__name__)

# Eine Uhr davor steht falsch; solche Messzeiten verfälschten den Verlauf.
CLOCK_VALID_FROM = datetime(2026, 12, 1, tzinfo=dt_util.UTC).timestamp()
REGISTRY_COOLDOWN = 5.0

type HausMeterConfigEntry = ConfigEntry[HausMeterCoordinator]


def buffer_path(hass: HomeAssistant) -> Path:
    """Ort des Puffers."""
    return Path(hass.config.path(".storage", BUFFER_FILE))


def credentials_from(data: Mapping[str, Any]) -> Credentials:
    """Zugangsdaten aus dem Eintrag."""
    return Credentials(
        host=data[CONF_HOST],
        port=data[CONF_PORT],
        client_id=data[CONF_CLIENT_ID],
        username=data[CONF_USERNAME],
        password=data[CONF_PASSWORD],
        base_topic=data[CONF_BASE_TOPIC],
        site_name=data.get(CONF_SITE_NAME),
    )


class HausMeterCoordinator:
    """Laufzeit eines Eintrags."""

    def __init__(
        self, hass: HomeAssistant, entry: HausMeterConfigEntry, version: str
    ) -> None:
        """Bereite Puffer und Verbindung vor."""
        assert entry.unique_id is not None
        self.hass = hass
        self.entry = entry
        self.serial = entry.unique_id
        self.version = version
        self.selection = Selection()
        self._credentials = credentials_from(entry.data)
        self._signal = f"{DOMAIN}_{entry.entry_id}"
        self._guard = protocol.CounterGuard()
        self._sending = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None
        self._buffer = Buffer(buffer_path(hass))
        self._cloud = CloudClient(
            self._credentials,
            self._buffer,
            self.serial,
            version,
            int(SEND_INTERVAL.total_seconds()),
            self._async_changed,
            self._async_credentials,
        )

    @property
    def state(self) -> CloudState:
        """Zustand der Verbindung."""
        return self._cloud.state

    @property
    def sending(self) -> int:
        """Zahl der gewählten Geräte, die in HausMeter zugelassen sind."""
        return len(self.selection.nodes.keys() & set(self.state.allowed))

    async def async_start(self) -> None:
        """Öffne den Puffer, löse die Wahl auf und verbinde im Hintergrund.

        Eine nicht erreichbare Cloud hält die Einrichtung nicht auf: Genau dann
        muss gepuffert werden.
        """
        await self.hass.async_add_executor_job(
            self._buffer.open, self._credentials.base_topic
        )
        await self._cloud.load()
        await self._async_refresh_selection()

        entry = self.entry
        debouncer = Debouncer(
            self.hass,
            _LOGGER,
            cooldown=REGISTRY_COOLDOWN,
            immediate=False,
            function=self._async_refresh_selection,
        )
        entry.async_on_unload(debouncer.async_shutdown)

        @callback
        def registry_changed(_event: Event[Any]) -> None:
            debouncer.async_schedule_call()

        listen = self.hass.bus.async_listen
        entry.async_on_unload(
            listen(er.EVENT_ENTITY_REGISTRY_UPDATED, registry_changed)
        )
        entry.async_on_unload(
            listen(dr.EVENT_DEVICE_REGISTRY_UPDATED, registry_changed)
        )
        entry.async_on_unload(
            async_track_time_interval(
                self.hass, self._async_send, SEND_INTERVAL, name=DOMAIN
            )
        )
        # Beim Beenden von Home Assistant werden Einträge nicht entladen.
        entry.async_on_unload(
            self.hass.bus.async_listen(EVENT_HOMEASSISTANT_STOP, self.async_stop)
        )
        self._task = entry.async_create_background_task(
            self.hass, self._cloud.run(), DOMAIN
        )

    async def async_stop(self, _event: Event | None = None) -> None:
        """Melde dich ab und schließe den Puffer."""
        if (task := self._task) is None:
            return
        self._task = None
        task.cancel()
        await asyncio.wait([task])
        async with self._sending:
            await self.hass.async_add_executor_job(self._buffer.close)

    @callback
    def async_add_listener(self, update: CALLBACK_TYPE) -> CALLBACK_TYPE:
        """Rufe `update`, wenn sich der Zustand ändert."""
        return async_dispatcher_connect(self.hass, self._signal, update)

    @callback
    def _async_changed(self) -> None:
        async_dispatcher_send(self.hass, self._signal)

    @callback
    def _async_credentials(self, valid: bool) -> None:
        """Starte die erneute Kopplung oder räume sie weg, wenn sie unnötig ist."""
        if not valid:
            self.entry.async_start_reauth(self.hass)
            return
        for flow in self.entry.async_get_active_flows(self.hass, {SOURCE_REAUTH}):
            self.hass.config_entries.flow.async_abort(flow["flow_id"])

    async def _async_refresh_selection(self) -> None:
        """Lies die Wahl neu und melde geänderte Geräte."""
        old = self.selection
        self.selection = resolve(self.hass, self.entry.options)
        self._async_update_issues()
        if self.selection.nodes != old.nodes:
            await self._cloud.set_nodes(self.selection.nodes)
        self._async_changed()

    @callback
    def _async_update_issues(self) -> None:
        for issue, active, placeholders in (
            (
                ISSUE_MISSING,
                self.selection.missing > 0,
                {"count": str(self.selection.missing)},
            ),
            (
                ISSUE_TOO_MANY,
                bool(self.selection.too_many),
                {
                    "devices": ", ".join(self.selection.too_many),
                    "limit": str(protocol.MAX_DATAPOINTS),
                },
            ),
        ):
            if active:
                ir.async_create_issue(
                    self.hass,
                    DOMAIN,
                    issue,
                    is_fixable=False,
                    severity=ir.IssueSeverity.WARNING,
                    translation_key=issue,
                    translation_placeholders=placeholders,
                )
            else:
                ir.async_delete_issue(self.hass, DOMAIN, issue)

    async def _async_send(self, now: datetime) -> None:
        """Sende die aktuellen Werte aller gewählten Geräte."""
        ts = int(now.timestamp())
        # Während des Starts fehlen Werte nur, weil andere Integrationen noch laden.
        if self.hass.state is not CoreState.running or ts < CLOCK_VALID_FROM:
            return
        values: dict[str, dict[str, float]] = {key: {} for key in self.selection.nodes}
        for point in self.selection.points:
            if (value := read(self.hass, point)) is None:
                continue
            if point.role in protocol.COUNTER_ROLES and not self._guard.accept(
                point.node, point.key, value
            ):
                continue
            values[point.node][point.key] = value
        async with self._sending:
            if self._task is not None:
                await self._cloud.send(ts, values)
