"""HausMeter Connect: Zähler aus Home Assistant in die HausMeter Cloud bringen."""

from __future__ import annotations

import logging
import sqlite3

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import issue_registry as ir
from homeassistant.loader import async_get_integration

from .buffer import Buffer, delete
from .cloud import CloudClient, ConnectionFailed
from .const import DOMAIN, ISSUE_MISSING
from .coordinator import (
    HausMeterConfigEntry,
    HausMeterCoordinator,
    buffer_path,
    credentials_from,
)

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.SENSOR]


async def async_setup_entry(hass: HomeAssistant, entry: HausMeterConfigEntry) -> bool:
    """Eintrag einrichten."""
    integration = await async_get_integration(hass, DOMAIN)
    coordinator = HausMeterCoordinator(hass, entry, str(integration.version))
    try:
        await coordinator.async_start()
    except (OSError, sqlite3.Error) as err:
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="buffer_failed",
            translation_placeholders={"error": str(err)},
        ) from err
    entry.runtime_data = coordinator
    entry.async_on_unload(entry.add_update_listener(_async_updated))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _async_updated(hass: HomeAssistant, entry: HausMeterConfigEntry) -> None:
    """Lade neu, wenn ein Zähler oder die Kopplung geändert wurde."""
    hass.config_entries.async_schedule_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: HausMeterConfigEntry) -> bool:
    """Eintrag entladen."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.async_stop()
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: HausMeterConfigEntry) -> None:
    """Melde die Installation ab und räume auf.

    Die Freigabe in HausMeter hebt nur ein Mensch dort auf. Ist die Cloud nicht
    erreichbar, unterbleibt die Meldung.
    """
    ir.async_delete_issue(hass, DOMAIN, ISSUE_MISSING)
    path = buffer_path(hass)
    client = CloudClient(
        credentials_from(entry.data),
        Buffer(path),
        entry.unique_id or "",
        "",
        0,
        lambda: None,
        lambda _valid: None,
    )
    try:
        await client.async_unlink()
    except ConnectionFailed as err:
        _LOGGER.info("Abmeldung bei HausMeter nicht möglich: %s", err)
    await hass.async_add_executor_job(delete, path)
