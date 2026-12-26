"""Diagnosedaten ohne Zugangsdaten und ohne Namen."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant

from .const import CONF_HOST, CONF_PORT
from .coordinator import HausMeterConfigEntry
from .selection import read


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: HausMeterConfigEntry
) -> dict[str, Any]:
    """Diagnose für den Eintrag. Aufgezählt statt geschwärzt."""
    coordinator = entry.runtime_data
    state = coordinator.state
    selection = coordinator.selection
    return {
        "version": coordinator.version,
        "broker": f"{entry.data[CONF_HOST]}:{entry.data[CONF_PORT]}",
        "cloud": {
            "connected": state.connected,
            "accepting": state.accepting,
            "last_sent": state.last_sent,
            "buffered": state.pending,
        },
        "missing": selection.missing,
        "too_many_datapoints": len(selection.too_many),
        "devices": [
            {
                "key": node.key,
                "manufacturer": node.manufacturer,
                "product": node.product,
                "allowed": node.key in state.allowed,
                "datapoints": [
                    {
                        "key": point.key,
                        "unit": point.quantity.unit,
                        "role": point.role,
                        "has_value": read(hass, point) is not None,
                    }
                    for point in selection.points
                    if point.node == node.key
                ],
            }
            for node in selection.nodes.values()
        ],
    }
