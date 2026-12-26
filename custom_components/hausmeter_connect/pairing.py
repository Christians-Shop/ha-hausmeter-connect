"""Kopplung mit der HausMeter Cloud: Code holen, auf Freigabe warten.

Ohne Home-Assistant-Import; die HTTP-Sitzung kommt von außen.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime
import json
import time
from typing import Any

import aiohttp

from .protocol import DEVICE_TYPE

TIMEOUT = aiohttp.ClientTimeout(total=15)


class PairingError(Exception):
    """Die Kopplung ist gescheitert; `reason` ist zugleich der Textschlüssel."""

    def __init__(self, reason: str) -> None:
        """Merke den Grund."""
        super().__init__(reason)
        self.reason = reason


class CannotConnect(PairingError):
    """Die Cloud ist nicht erreichbar oder antwortet unverständlich."""

    def __init__(self) -> None:
        """Setze den Grund."""
        super().__init__("cannot_connect")


@dataclass(frozen=True, slots=True)
class PairingRequest:
    """Ein laufender Kopplungsversuch."""

    code: str
    url: str
    token: str = field(repr=False)
    expires_at: float
    interval: float


@dataclass(frozen=True, slots=True)
class Credentials:
    """Zugangsdaten zum MQTT-Broker der Cloud."""

    host: str
    port: int
    client_id: str
    username: str
    password: str = field(repr=False)
    base_topic: str
    site_name: str | None = None


class PairingClient:
    """Die zwei Aufrufe der Kopplung."""

    def __init__(
        self, session: aiohttp.ClientSession, base_url: str, version: str
    ) -> None:
        """Merke Sitzung und Adresse."""
        self._session = session
        self._url = f"{base_url}/devices/claim-requests"
        self._version = version

    async def _request(self, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        headers = {
            "Accept": "application/json",
            "User-Agent": f"hausmeter-connect/{self._version}",
            **kwargs.pop("headers", {}),
        }
        try:
            async with self._session.request(
                method, url, headers=headers, timeout=TIMEOUT, **kwargs
            ) as response:
                if response.status == 429 or response.status >= 500:
                    raise CannotConnect
                if not response.ok:
                    raise PairingError("rejected")
                body = await response.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, json.JSONDecodeError) as err:
            raise CannotConnect from err
        if not isinstance(body, dict):
            raise CannotConnect
        return body

    async def async_start(self, serial: str) -> PairingRequest:
        """Hole einen Kopplungscode."""
        body = await self._request(
            "POST",
            self._url,
            json={
                "serialNumber": serial,
                "deviceType": DEVICE_TYPE,
                "firmwareVersion": self._version[:32],
            },
        )
        try:
            return PairingRequest(
                code=body["claimCode"],
                url=body["claimUrl"],
                token=body["pollToken"],
                expires_at=datetime.fromisoformat(body["expiresAt"]).timestamp(),
                interval=body.get("pollIntervalSeconds") or 5,
            )
        except (KeyError, TypeError, ValueError) as err:
            raise CannotConnect from err

    async def async_wait(self, request: PairingRequest) -> Credentials:
        """Warte auf die Freigabe. Die Zugangsdaten gibt die Cloud genau einmal aus."""
        while time.time() < request.expires_at:
            await asyncio.sleep(request.interval)
            try:
                body = await self._request(
                    "GET", f"{self._url}/self", headers={"X-Poll-Token": request.token}
                )
            except CannotConnect:
                continue
            state = body.get("status")
            if state == "pending":
                continue
            if state != "approved":
                raise PairingError(
                    state if state in ("denied", "expired") else "rejected"
                )
            try:
                mqtt = body["mqtt"]
                return Credentials(
                    host=mqtt["host"],
                    port=int(mqtt["port"]),
                    client_id=mqtt["clientId"],
                    username=mqtt["username"],
                    password=mqtt["password"],
                    base_topic=mqtt["baseTopic"],
                    site_name=body.get("siteName"),
                )
            except (KeyError, TypeError, ValueError) as err:
                raise PairingError("rejected") from err
        raise PairingError("expired")
