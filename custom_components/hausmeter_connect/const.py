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

# Ein Untereintrag je Zähler. Gerät als Geräte-ID, Sensoren als Rolle → Registry-ID;
# beide Kennungen überstehen eine Umbenennung. Ohne Gerät trägt er einen eigenen Namen.
SUBENTRY_METER: Final = "meter"
CONF_DEVICE: Final = "device"
CONF_POSITIVE: Final = "positive"
CONF_METER_NUMBER: Final = "meter_number"
CONF_NAME: Final = "name"
CONF_SENSORS: Final = "sensors"
CONF_TYPE: Final = "type"

SEND_INTERVAL: Final = timedelta(seconds=60)

BUFFER_FILE: Final = f"{DOMAIN}.db"

ISSUE_MISSING: Final = "selection_missing"
