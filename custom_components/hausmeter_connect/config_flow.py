"""Einrichtung: mit HausMeter koppeln, danach Geräte und Sensoren wählen."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
import logging
from typing import Any

from homeassistant.config_entries import (
    SOURCE_REAUTH,
    SOURCE_RECONFIGURE,
    SOURCE_USER,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    FlowType,
    SubentryFlowResult,
)
from homeassistant.core import callback
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    instance_id,
)
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    DeviceSelector,
    DeviceSelectorConfig,
    EntityFilterSelectorConfig,
    EntitySelector,
    EntitySelectorConfig,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)
from homeassistant.loader import async_get_integration
import probatio as vol

from .const import (
    API_BASE_URL,
    CONF_BASE_TOPIC,
    CONF_CLIENT_ID,
    CONF_DEVICE,
    CONF_ENTITY,
    CONF_HOST,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_SENSORS,
    CONF_SITE_NAME,
    CONF_USERNAME,
    DOMAIN,
    NAME,
    SUBENTRY_METER,
)
from .pairing import Credentials, PairingClient, PairingError, PairingRequest
from .protocol import MAX_DATAPOINTS, MAX_NODES, serial_number
from .selection import (
    QUANTITIES,
    ROLE_NONE,
    entry_name,
    quantity_of,
    role_choices,
    usable_entries,
)

_LOGGER = logging.getLogger(__name__)

# Vorgabe im Dialog: Was niemand wählt, verlässt das Haus nicht.
CHOICE_SKIP = "skip"


class HausMeterConfigFlow(ConfigFlow, domain=DOMAIN):
    """Kopplung mit Code und Freigabe in HausMeter."""

    VERSION = 1
    MINOR_VERSION = 1

    def __init__(self) -> None:
        """Lege den Zustand des Dialogs an."""
        self._client: PairingClient | None = None
        self._request: PairingRequest | None = None
        self._task: asyncio.Task[Credentials] | None = None
        self._error: str | None = None

    @staticmethod
    @callback
    def async_get_supported_subentry_types(
        config_entry: ConfigEntry,
    ) -> dict[str, type[ConfigSubentryFlow]]:
        """Jeder Zähler ist ein eigener Untereintrag."""
        return {SUBENTRY_METER: MeterSubentryFlow}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Einstieg über „Integration hinzufügen“."""
        return await self._async_confirm("user", user_input)

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Die Cloud lehnt die Zugangsdaten dauerhaft ab."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Erneut koppeln."""
        return await self._async_confirm("reauth_confirm", user_input)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Mit einer anderen Anlage koppeln."""
        return await self._async_confirm("reconfigure", user_input)

    async def _async_confirm(
        self, step_id: str, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        """Zeige, was passiert, und hole auf Bestätigung einen Code."""
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                return await self._async_start_pairing()
            except PairingError as err:
                errors["base"] = err.reason
        return self.async_show_form(step_id=step_id, errors=errors)

    async def _async_start_pairing(self) -> ConfigFlowResult:
        if self.source in (SOURCE_REAUTH, SOURCE_RECONFIGURE):
            entry = (
                self._get_reauth_entry()
                if self.source == SOURCE_REAUTH
                else self._get_reconfigure_entry()
            )
            assert entry.unique_id is not None
            serial = entry.unique_id
        else:
            serial = serial_number(await instance_id.async_get(self.hass))
            await self.async_set_unique_id(serial)
            self._abort_if_unique_id_configured()
        integration = await async_get_integration(self.hass, DOMAIN)
        self._client = PairingClient(
            async_get_clientsession(self.hass), API_BASE_URL, str(integration.version)
        )
        self._request = await self._client.async_start(serial)
        self._task = self.hass.async_create_task(
            self._client.async_wait(self._request), eager_start=False
        )
        return await self.async_step_pair()

    async def async_step_pair(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Zeige Code und Link, bis in HausMeter entschieden ist."""
        assert self._task is not None and self._request is not None
        if not self._task.done():
            return self.async_show_progress(
                step_id="pair",
                progress_action="wait_for_approval",
                description_placeholders={
                    "code": self._request.code,
                    "url": self._request.url,
                },
                progress_task=self._task,
            )
        if (err := self._task.exception()) is None:
            return self.async_show_progress_done(next_step_id="finish")
        if not isinstance(err, PairingError):
            _LOGGER.error("Unerwarteter Fehler bei der Kopplung", exc_info=err)
        self._error = err.reason if isinstance(err, PairingError) else "unknown"
        return self.async_show_progress_done(next_step_id="retry")

    async def async_step_retry(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Nicht freigegeben: auf Wunsch mit einem neuen Code noch einmal."""
        if user_input is not None:
            try:
                return await self._async_start_pairing()
            except PairingError as err:
                self._error = err.reason
        assert self._error is not None
        return self.async_show_form(step_id="retry", errors={"base": self._error})

    async def async_step_finish(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Sichere die Zugangsdaten sofort; die Cloud gibt sie nur einmal aus."""
        assert self._task is not None
        cred = self._task.result()
        data = {
            CONF_HOST: cred.host,
            CONF_PORT: cred.port,
            CONF_CLIENT_ID: cred.client_id,
            CONF_USERNAME: cred.username,
            CONF_PASSWORD: cred.password,
            CONF_BASE_TOPIC: cred.base_topic,
            CONF_SITE_NAME: cred.site_name,
        }
        if self.source == SOURCE_REAUTH:
            return self.async_update_and_abort(self._get_reauth_entry(), data=data)
        if self.source == SOURCE_RECONFIGURE:
            return self.async_update_and_abort(self._get_reconfigure_entry(), data=data)
        return self.async_create_entry(title=cred.site_name or NAME, data=data)

    async def async_on_create_entry(self, result: ConfigFlowResult) -> ConfigFlowResult:
        """Führe nach der Kopplung gleich zum ersten Zähler."""
        meter = await self.hass.config_entries.subentries.async_init(
            (result["result"].entry_id, SUBENTRY_METER),
            context={"source": SOURCE_USER},
        )
        result["next_flow"] = (FlowType.CONFIG_SUBENTRIES_FLOW, meter["flow_id"])
        return result

    @callback
    def async_remove(self) -> None:
        """Beende das Warten, wenn der Dialog geschlossen wird."""
        if self._task is not None:
            self._task.cancel()


class MeterSubentryFlow(ConfigSubentryFlow):
    """Ein Zähler: erst das Gerät, dann was seine Sensoren messen."""

    def __init__(self) -> None:
        """Beginne ohne Auswahl."""
        self._device_id: str | None = None
        self._sensors: list[er.RegistryEntry] = []
        self._old: Mapping[str, str] = {}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Ein Gerät wählen, oder einen Sensor, der zu keinem gehört."""
        if len(self._get_entry().subentries) >= MAX_NODES:
            return self.async_abort(
                reason="too_many_meters",
                description_placeholders={"limit": str(MAX_NODES)},
            )
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = self._pick(user_input)
            if not errors:
                return await self.async_step_sensors()
        classes = [str(device_class) for device_class in QUANTITIES]
        schema = vol.Schema(
            {
                vol.Optional(CONF_DEVICE): DeviceSelector(
                    DeviceSelectorConfig(
                        entity=EntityFilterSelectorConfig(
                            domain="sensor", device_class=classes
                        )
                    )
                ),
                vol.Optional(CONF_ENTITY): EntitySelector(
                    EntitySelectorConfig(domain="sensor", device_class=classes)
                ),
            }
        )
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(schema, user_input),
            errors=errors,
        )

    @callback
    def _pick(self, user_input: Mapping[str, Any]) -> dict[str, str]:
        """Übernimm die Wahl; liefert die Fehler des Formulars."""
        self._device_id = user_input.get(CONF_DEVICE)
        entity_id: str | None = user_input.get(CONF_ENTITY)
        if (self._device_id is None) == (entity_id is None):
            return {"base": "choose_one"}
        field = CONF_DEVICE
        if entity_id is not None:
            field = CONF_ENTITY
            if (found := er.async_get(self.hass).async_get(entity_id)) is None:
                # Ohne eindeutige Kennung bräche der Verlauf beim Umbenennen.
                return {field: "no_unique_id"}
            self._device_id = found.device_id
            self._sensors = [found] if quantity_of(found) is not None else []
        if self._device_id is not None:
            self._sensors = usable_entries(self.hass, self._device_id)
        if not self._sensors:
            return {field: "no_sensors"}
        if self._ident in {
            meter.unique_id for meter in self._get_entry().subentries.values()
        }:
            return {field: "already_configured"}
        return {}

    @property
    def _ident(self) -> str:
        """Woran der Verlauf in HausMeter hängt."""
        return self._device_id or self._sensors[0].id

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Einen Zähler bearbeiten."""
        data = self._get_reconfigure_subentry().data
        entities = er.async_get(self.hass)
        self._device_id = data.get(CONF_DEVICE)
        # Verschwundenes fällt hier heraus und ist nach dem Speichern bereinigt.
        self._old = {
            ident: choice
            for ident, choice in data[CONF_SENSORS].items()
            if entities.entities.get_entry(ident) is not None
        }
        if self._device_id is not None:
            self._sensors = usable_entries(self.hass, self._device_id)
        else:
            self._sensors = [
                entry
                for ident in self._old
                if (entry := entities.entities.get_entry(ident)) is not None
                and quantity_of(entry) is not None
            ]
        if not self._sensors:
            return self.async_abort(reason="no_sensors")
        return await self.async_step_sensors()

    async def async_step_sensors(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Was misst jeder Sensor? Home Assistant weiß es nicht."""
        names = [entry_name(self.hass, entry) for entry in self._sensors]
        fields = {
            name if names.count(name) == 1 else f"{name} ({entry.entity_id})": entry
            for name, entry in zip(names, self._sensors, strict=True)
        }
        device = (
            dr.async_get(self.hass).async_get(self._device_id)
            if self._device_id
            else None
        )
        title = (device and (device.name_by_user or device.name)) or names[0]
        errors: dict[str, str] = {}
        if user_input is not None:
            shown = {entry.id for entry in self._sensors}
            sensors = {
                # Gerade deaktivierte Sensoren stehen nicht im Formular.
                **{key: val for key, val in self._old.items() if key not in shown},
                **{
                    fields[field].id: choice
                    for field, choice in user_input.items()
                    if choice != CHOICE_SKIP
                },
            }
            if not sensors:
                errors["base"] = "nothing_selected"
            elif len(sensors) > MAX_DATAPOINTS:
                errors["base"] = "too_many_sensors"
            else:
                data = {CONF_DEVICE: self._device_id, CONF_SENSORS: sensors}
                if self.source == SOURCE_RECONFIGURE:
                    return self.async_update_and_abort(
                        self._get_entry(),
                        self._get_reconfigure_subentry(),
                        title=title,
                        data=data,
                    )
                return self.async_create_entry(
                    title=title, data=data, unique_id=self._ident
                )
        schema: dict[Any, Any] = {}
        for field, entry in fields.items():
            choices = [CHOICE_SKIP, ROLE_NONE, *role_choices(entry)]
            default = (user_input or {}).get(field) or self._old.get(entry.id)
            schema[
                vol.Required(
                    field, default=default if default in choices else CHOICE_SKIP
                )
            ] = SelectSelector(
                SelectSelectorConfig(
                    options=choices,
                    translation_key="role",
                    mode=SelectSelectorMode.DROPDOWN,
                )
            )
        return self.async_show_form(
            step_id="sensors",
            data_schema=vol.Schema(schema),
            errors=errors,
            description_placeholders={"name": title, "limit": str(MAX_DATAPOINTS)},
        )
