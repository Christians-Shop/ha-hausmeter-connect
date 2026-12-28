"""Einrichtung: mit HausMeter koppeln, danach Geräte und Sensoren wählen."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping
import logging
from typing import Any
from uuid import uuid4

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
from homeassistant.data_entry_flow import section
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
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
)
from homeassistant.loader import async_get_integration
import probatio as vol

from .const import (
    API_BASE_URL,
    CONF_BASE_TOPIC,
    CONF_CLIENT_ID,
    CONF_DEVICE,
    CONF_HOST,
    CONF_METER_NUMBER,
    CONF_NAME,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_POSITIVE,
    CONF_SENSORS,
    CONF_SITE_NAME,
    CONF_TYPE,
    CONF_USERNAME,
    DOMAIN,
    NAME,
    SUBENTRY_METER,
)
from .pairing import Credentials, PairingClient, PairingError, PairingRequest
from .protocol import MAX_NODES, serial_number
from .selection import (
    DIRECTIONS,
    METER_CLASSES,
    METER_TYPES,
    NODE_TYPES,
    SECTIONS,
    SPLIT_POWER,
    current_value,
    entry_name,
    fitting_roles,
    is_meter_id,
    reported_role,
    text_entries,
    usable_entries,
)

_LOGGER = logging.getLogger(__name__)

DIRECTION_SUFFIX = "_positive"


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
    """Ein Zähler: Gerät wählen oder benennen, Typ wählen, Entitäten zuordnen."""

    def __init__(self) -> None:
        """Beginne ohne Auswahl."""
        # Ohne Gerät hat der Mensch den Zähler selbst benannt und wählt aus allen Sensoren.
        self._device_id: str | None = None
        self._name = ""
        self._sensors: list[er.RegistryEntry] = []
        self._type = ""
        # Bisherige Zuordnung, Rolle → Registry-ID.
        self._old: Mapping[str, str] = {}
        self._old_number: str | None = None
        # Was ein positiver Wert bedeutet, je Feld mit wählbarer Richtung.
        self._old_positive: Mapping[str, str] = {}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Ein Gerät wählen, oder eines mit eigenem Namen anlegen."""
        if len(self._get_entry().subentries) >= MAX_NODES:
            return self.async_abort(
                reason="too_many_meters",
                description_placeholders={"limit": str(MAX_NODES)},
            )
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = self._pick(user_input)
            if not errors:
                return await self.async_step_type()
        schema = vol.Schema(
            {
                vol.Optional(CONF_DEVICE): DeviceSelector(
                    DeviceSelectorConfig(
                        entity=EntityFilterSelectorConfig(
                            domain="sensor", device_class=list(METER_CLASSES)
                        )
                    )
                ),
                vol.Optional(CONF_NAME): TextSelector(),
            }
        )
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(schema, user_input),
            errors=errors,
            last_step=False,
        )

    @callback
    def _pick(self, user_input: Mapping[str, Any]) -> dict[str, str]:
        """Übernimm die Wahl; liefert die Fehler des Formulars."""
        self._device_id = user_input.get(CONF_DEVICE)
        self._name = user_input.get(CONF_NAME, "").strip()
        if (self._device_id is None) == (not self._name):
            return {"base": "choose_one"}
        self._sensors = usable_entries(self.hass, self._device_id)
        if not self._sensors:
            return {CONF_DEVICE if self._device_id else "base": "no_sensors"}
        if self._device_id in {
            meter.unique_id for meter in self._get_entry().subentries.values()
        }:
            return {CONF_DEVICE: "already_configured"}
        return {}

    @property
    def _title(self) -> str:
        """Eigener Name, sonst der des Geräts."""
        if self._device_id is None:
            return self._name
        device = dr.async_get(self.hass).async_get(self._device_id)
        name = device and (device.name_by_user or device.name)
        return name or entry_name(self.hass, self._sensors[0])

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Einen Zähler bearbeiten."""
        meter = self._get_reconfigure_subentry()
        data = meter.data
        entities = er.async_get(self.hass).entities
        self._device_id = data[CONF_DEVICE]
        self._type = data[CONF_TYPE]
        # Verschwundenes fällt hier heraus und ist nach dem Speichern bereinigt.
        self._old = {
            role: ident
            for role, ident in data[CONF_SENSORS].items()
            if entities.get_entry(ident) is not None
        }
        self._old_number = data.get(CONF_METER_NUMBER)
        self._old_positive = data.get(CONF_POSITIVE, {})
        self._sensors = usable_entries(self.hass, self._device_id)
        if not self._sensors:
            return self.async_abort(reason="no_sensors")
        if self._device_id is None:
            self._name = data.get(CONF_NAME) or meter.title
            return await self.async_step_rename()
        return await self.async_step_type()

    async def async_step_rename(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Den eigenen Namen ändern; der Verlauf hängt nicht an ihm."""
        errors: dict[str, str] = {}
        if user_input is not None:
            if name := user_input[CONF_NAME].strip():
                self._name = name
                return await self.async_step_type()
            errors[CONF_NAME] = "name_missing"
        return self.async_show_form(
            step_id="rename",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema({vol.Required(CONF_NAME): TextSelector()}),
                {CONF_NAME: self._name},
            ),
            errors=errors,
            last_step=False,
        )

    async def async_step_type(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Was für ein Zähler ist das in HausMeter?"""
        if user_input is not None:
            self._type = user_input[CONF_TYPE]
            return await self.async_step_assign()
        # Zur Wahl steht nur, wozu das Gerät etwas beitragen kann.
        types = [name for name in METER_TYPES if self._candidates(name)]
        chosen = self._type if self._type in types else None
        if chosen is None and len(types) == 1:
            chosen = types[0]
        elif chosen is None and self._device_id and "gas" in types:
            # Gas misst nur ein Gaszähler. Ohne Vorschlag wählt Home Assistant die erste
            # Zeile vor, und die Energie in kWh daneben ginge als Strom hinaus.
            chosen = "gas"
        return self.async_show_form(
            step_id="type",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(
                    {
                        vol.Required(CONF_TYPE): SelectSelector(
                            SelectSelectorConfig(
                                options=types,
                                translation_key="meter_type",
                                mode=SelectSelectorMode.LIST,
                            )
                        )
                    }
                ),
                {CONF_TYPE: chosen} if chosen else None,
            ),
            description_placeholders={"name": self._title},
            last_step=False,
        )

    @callback
    def _candidates(self, meter_type: str) -> dict[str, list[er.RegistryEntry]]:
        """Je Rolle des Typs die Sensoren, die dazu passen."""
        fitting = {
            role: [entry for entry in self._sensors if role in fitting_roles(entry)]
            for role in METER_TYPES[meter_type]
        }
        if meter_type in NODE_TYPES:
            # Laden und Entladen getrennt geht nur mit zwei Sensoren.
            if len(fitting[SPLIT_POWER[0]]) < 2:
                fitting = {k: v for k, v in fitting.items() if k not in SPLIT_POWER}
            if not any(v for k, v in fitting.items() if k != "battery_soc"):
                return {}
        return {role: entries for role, entries in fitting.items() if entries}

    @callback
    def _entity_choice(
        self, role: str, entries: list[er.RegistryEntry]
    ) -> EntitySelector | SelectSelector:
        """Auswahl der Entität für einen Wert.

        Ein Gaszähler hat oft mehrere Gassensoren. Welcher der Zählerstand ist, zeigt
        erst der Vergleich mit der Anzeige am Zähler, deshalb steht der Wert daneben.
        """
        if role != "gas_volume":
            return EntitySelector(
                EntitySelectorConfig(
                    include_entities=[entry.entity_id for entry in entries]
                )
            )
        return SelectSelector(
            SelectSelectorConfig(
                options=[
                    SelectOptionDict(
                        value=entry.entity_id,
                        label=f"{self._sensor_name(entry)}: "
                        f"{current_value(self.hass, entry)}",
                    )
                    for entry in entries
                ],
                mode=SelectSelectorMode.LIST,
            )
        )

    @callback
    def _sensor_name(self, entry: er.RegistryEntry) -> str:
        """Name des Sensors; steht er neben fremden, mit dem seines Geräts."""
        if self._device_id is None and (state := self.hass.states.get(entry.entity_id)):
            return state.name
        return entry_name(self.hass, entry)

    @callback
    def _used_elsewhere(self, sensors: Mapping[str, str]) -> bool:
        """Ob ein frei gewählter Sensor schon zu einem anderen Zähler gehört."""
        if self._device_id is not None:
            return False
        own = (
            self._get_reconfigure_subentry().subentry_id
            if self.source == SOURCE_RECONFIGURE
            else None
        )
        return any(
            not set(sensors.values()).isdisjoint(meter.data[CONF_SENSORS].values())
            for meter in self._get_entry().subentries.values()
            if meter.subentry_id != own
        )

    @staticmethod
    def _problem(
        sensors: Mapping[str, str], positive: Mapping[str, str]
    ) -> tuple[str, str] | None:
        """Was an der Zuordnung nicht stimmt: Feld und Fehler."""
        if not sensors:
            return "base", "nothing_selected"
        if len(set(sensors.values())) < len(sensors):
            return "base", "used_twice"
        for name in DIRECTIONS:
            if name in sensors and name not in positive:
                return name, "direction_missing"
        split = [name for name in SPLIT_POWER if name in sensors]
        if split and "battery_power" in sensors:
            return split[0], "power_twice"
        return (split[0], "power_incomplete") if len(split) == 1 else None

    async def async_step_assign(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Jedem Wert in HausMeter eine Entität zuordnen."""
        candidates = self._candidates(self._type)
        # Ein Wechselrichter oder Speicher trägt seine Seriennummer am Gerät.
        texts = (
            text_entries(self.hass, self._device_id)
            if self._device_id and self._type not in NODE_TYPES
            else []
        )
        sections = SECTIONS.get(self._type, {})
        positive = dict(self._old_positive)
        numbers = {entry.id: entry.entity_id for entry in texts}
        number: str | None = None
        errors: dict[str, str] = {}
        values: dict[str, Any]
        if user_input is None:
            number = numbers.get(self._old_number or "")
            shown = {entry.id: entry.entity_id for entry in self._sensors}
            values = {
                role: shown[ident]
                for role, ident in self._old.items()
                if ident in shown
            }
            if self.source != SOURCE_RECONFIGURE and self._device_id:
                # Ein HausMeter-Lesekopf sagt selbst, was er misst.
                values = {
                    role: entry.entity_id
                    for role, entries in candidates.items()
                    for entry in entries
                    if reported_role(entry) == role
                }
                number = next(
                    (entry.entity_id for entry in texts if is_meter_id(entry)), None
                )
        else:
            values = {**user_input}
            for name in sections:
                values |= values.pop(name, {})
            positive = {
                name: value
                for name in DIRECTIONS
                if (value := values.pop(name + DIRECTION_SUFFIX, None))
            }
            number = values.pop(CONF_METER_NUMBER, None)
            ids = {entry.entity_id: entry.id for entry in self._sensors}
            sensors = {role: ids[entity_id] for role, entity_id in values.items()}
            if problem := self._problem(sensors, positive):
                field, error = problem
                # Die Meldung steht am Abschnitt; am Anfang des langen Formulars sähe
                # sie niemand.
                place = next((k for k, v in sections.items() if field in v), field)
                errors[place] = error
            elif self._used_elsewhere(sensors):
                # Er würde doppelt gezählt.
                errors["base"] = "used_elsewhere"
            else:
                return self._save(
                    sensors,
                    {name: positive[name] for name in DIRECTIONS if name in sensors},
                    next((key for key, val in numbers.items() if val == number), None),
                )

        def fields(roles: Iterable[str]) -> dict[Any, Any]:
            found: dict[Any, Any] = {}
            for role in roles:
                found[
                    vol.Optional(
                        role, description={"suggested_value": values.get(role)}
                    )
                ] = self._entity_choice(role, candidates[role])
                if role in DIRECTIONS:
                    name = role + DIRECTION_SUFFIX
                    found[
                        vol.Optional(
                            name, description={"suggested_value": positive.get(role)}
                        )
                    ] = SelectSelector(
                        SelectSelectorConfig(
                            options=list(DIRECTIONS[role]),
                            translation_key=name,
                            mode=SelectSelectorMode.LIST,
                        )
                    )
            return found

        folded = {role for roles in sections.values() for role in roles}
        schema = fields(role for role in candidates if role not in folded)
        if numbers:
            schema[
                vol.Optional(CONF_METER_NUMBER, description={"suggested_value": number})
            ] = EntitySelector(
                EntitySelectorConfig(include_entities=list(numbers.values()))
            )
        for name, members in sections.items():
            if roles := [role for role in candidates if role in members]:
                schema[vol.Required(name)] = section(
                    vol.Schema(fields(roles)),
                    # Der PV-Eingang ist bei einem Wechselrichter das Naheliegende.
                    {
                        "collapsed": name != "pv"
                        and not any(role in values for role in roles)
                    },
                )
        return self.async_show_form(
            step_id="assign",
            data_schema=vol.Schema(schema),
            errors=errors,
            description_placeholders={"name": self._title},
            last_step=True,
        )

    @callback
    def _save(
        self, sensors: dict[str, str], positive: dict[str, str], number: str | None
    ) -> SubentryFlowResult:
        """Lege den Zähler an oder ändere ihn."""
        entities = er.async_get(self.hass).entities
        for role, ident in self._old.items():
            # Ein gerade deaktivierter Sensor stand nicht im Formular.
            entry = entities.get_entry(ident)
            if not entry or not entry.disabled or role not in METER_TYPES[self._type]:
                continue
            kept = {role: ident, **sensors}
            directions = {**self._old_positive, **positive}
            problem = self._problem(kept, directions)
            if problem is None or problem[1] == "power_incomplete":
                sensors = kept
                positive = {k: v for k, v in directions.items() if k in kept}
        data = {
            CONF_DEVICE: self._device_id,
            CONF_TYPE: self._type,
            CONF_SENSORS: sensors,
            CONF_METER_NUMBER: number,
            CONF_POSITIVE: positive,
        }
        if self._device_id is None:
            data[CONF_NAME] = self._name
        if self.source == SOURCE_RECONFIGURE:
            return self.async_update_and_abort(
                self._get_entry(),
                self._get_reconfigure_subentry(),
                title=self._title,
                data=data,
            )
        return self.async_create_entry(
            title=self._title,
            data=data,
            # Daran hängt der Verlauf in HausMeter. Ein selbst benannter Zähler bekommt
            # eine eigene Kennung: Name und Sensoren dürfen sich ändern.
            unique_id=self._device_id or uuid4().hex,
        )
