"""Konstanten der Integration HausMeter Connect."""

from __future__ import annotations

from datetime import timedelta
from typing import Final

DOMAIN: Final = "hausmeter_connect"
NAME: Final = "HausMeter Connect"
MANUFACTURER: Final = "HausMeter"

API_BASE_URL: Final = "https://app.hausmeter.de/api/v1"
WEB_URL: Final = "https://app.hausmeter.de"

# Eintrag (data): Zugangsdaten aus der Kopplung.
CONF_HOST: Final = "host"
CONF_PORT: Final = "port"
CONF_CLIENT_ID: Final = "client_id"
CONF_USERNAME: Final = "username"
CONF_PASSWORD: Final = "password"
CONF_BASE_TOPIC: Final = "base_topic"
CONF_SITE_NAME: Final = "site_name"

# Optionen: Geräte als Geräte-ID, Sensoren und Rollen als Registry-ID. Beide
# überstehen eine Umbenennung.
CONF_DEVICES: Final = "devices"
CONF_ENTITIES: Final = "entities"
CONF_ROLES: Final = "roles"

SEND_INTERVAL: Final = timedelta(seconds=60)

BUFFER_FILE: Final = f"{DOMAIN}.db"

ISSUE_MISSING: Final = "selection_missing"
ISSUE_TOO_MANY: Final = "too_many_datapoints"
