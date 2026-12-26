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
    FlowType,
    OptionsFlowWithReload,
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
    CONF_DEVICES,
    CONF_ENTITIES,
    CONF_HOST,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_ROLES,
    CONF_SITE_NAME,
    CONF_USERNAME,
    DOMAIN,
    NAME,
)
from .pairing import Credentials, PairingClient, PairingError, PairingRequest
from .protocol import MAX_NODES, serial_number
from .selection import QUANTITIES, ROLE_NONE, chosen_entries, resolve, role_choices

_LOGGER = logging.getLogger(__name__)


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
    def async_get_options_flow(config_entry: ConfigEntry) -> HausMeterOptionsFlow:
        """Auswahl der Geräte und Sensoren."""
        return HausMeterOptionsFlow()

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
            return self.async_update_reload_and_abort(
                self._get_reauth_entry(), data=data
            )
        if self.source == SOURCE_RECONFIGURE:
            return self.async_update_reload_and_abort(
                self._get_reconfigure_entry(), data=data
            )
        return self.async_create_entry(title=cred.site_name or NAME, data=data)

    async def async_on_create_entry(self, result: ConfigFlowResult) -> ConfigFlowResult:
        """Führe nach der Kopplung gleich zur Auswahl der Geräte."""
        options = await self.hass.config_entries.options.async_init(
            result["result"].entry_id, context={"source": SOURCE_USER}
        )
        result["next_flow"] = (FlowType.OPTIONS_FLOW, options["flow_id"])
        return result

    @callback
    def async_remove(self) -> None:
        """Beende das Warten, wenn der Dialog geschlossen wird."""
        if self._task is not None:
            self._task.cancel()


class HausMeterOptionsFlow(OptionsFlowWithReload):
    """Erst Geräte und Sensoren wählen, dann sagen, was sie messen."""

    def __init__(self) -> None:
        """Beginne ohne Auswahl."""
        self._picked: dict[str, list[str]] = {}

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Geräte und einzelne Sensoren."""
        entities = er.async_get(self.hass)
        errors: dict[str, str] = {}
        options = self.config_entry.options
        # Verschwundenes fällt hier heraus und ist nach dem Speichern bereinigt.
        devices = [
            device_id
            for device_id in options.get(CONF_DEVICES, [])
            if dr.async_get(self.hass).async_get(device_id) is not None
        ]
        entity_ids = [
            entry.entity_id
            for registry_id in options.get(CONF_ENTITIES, [])
            if (entry := entities.entities.get_entry(registry_id)) is not None
        ]
        if user_input is not None:
            devices = user_input.get(CONF_DEVICES, [])
            entity_ids = user_input.get(CONF_ENTITIES, [])
            entries = {eid: entities.async_get(eid) for eid in entity_ids}
            self._picked = {
                CONF_DEVICES: devices,
                CONF_ENTITIES: [entry.id for entry in entries.values() if entry],
            }
            if not all(entries.values()):
                # Ohne eindeutige Kennung bräche der Verlauf beim Umbenennen.
                errors[CONF_ENTITIES] = "no_unique_id"
            elif len(resolve(self.hass, self._picked).nodes) > MAX_NODES:
                errors["base"] = "too_many_devices"
            else:
                return await self.async_step_roles()

        classes = [str(device_class) for device_class in QUANTITIES]
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_DEVICES, default=devices): DeviceSelector(
                        DeviceSelectorConfig(
                            multiple=True,
                            entity=EntityFilterSelectorConfig(
                                domain="sensor", device_class=classes
                            ),
                        )
                    ),
                    vol.Optional(CONF_ENTITIES, default=entity_ids): EntitySelector(
                        EntitySelectorConfig(
                            multiple=True, domain="sensor", device_class=classes
                        )
                    ),
                }
            ),
            errors=errors,
            description_placeholders={"limit": str(MAX_NODES)},
        )

    async def async_step_roles(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Was misst jeder Sensor? Home Assistant weiß es nicht."""
        old: Mapping[str, str] = self.config_entry.options.get(CONF_ROLES, {})
        fields: dict[str, str] = {}
        schema: dict[Any, Any] = {}
        devices = dr.async_get(self.hass)
        for entry in chosen_entries(self.hass, self._picked)[0]:
            if not (choices := role_choices(entry)):
                continue
            device = devices.async_get(entry.device_id) if entry.device_id else None
            label = " · ".join(
                name
                for name in (
                    device and (device.name_by_user or device.name),
                    entry.name or entry.original_name,
                )
                if name
            )
            field = f"{label} ({entry.entity_id})" if label else entry.entity_id
            fields[field] = entry.id
            default = old.get(entry.id, ROLE_NONE)
            schema[
                vol.Required(
                    field, default=default if default in choices else ROLE_NONE
                )
            ] = SelectSelector(
                SelectSelectorConfig(
                    options=[ROLE_NONE, *choices],
                    translation_key="role",
                    mode=SelectSelectorMode.DROPDOWN,
                )
            )
        if user_input is None and schema:
            return self.async_show_form(
                step_id="roles",
                data_schema=vol.Schema(schema),
                description_placeholders={"count": str(len(schema))},
            )
        roles = {
            fields[field]: role
            for field, role in (user_input or {}).items()
            if field in fields and role != ROLE_NONE
        }
        return self.async_create_entry(data={**self._picked, CONF_ROLES: roles})
