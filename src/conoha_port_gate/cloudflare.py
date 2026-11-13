"""Cloudflare DNS API client (single canonical A record)."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx

from .config import CloudflareConfig

API = "https://api.cloudflare.com/client/v4"


class CloudflareError(RuntimeError):
    def __init__(self, message: str, status: int | None = None, body: Any = None):
        super().__init__(message)
        self.status = status
        self.body = body


class CloudflareDNS:
    def __init__(self, cfg: CloudflareConfig):
        self.cfg = cfg
        self._http = httpx.AsyncClient(
            timeout=httpx.Timeout(30.0, connect=10.0),
            headers={
                "Authorization": f"Bearer {cfg.api_token}",
                "Content-Type": "application/json",
            },
        )
        self._zone_id: str | None = None
        self._record_id: str | None = None

    async def close(self) -> None:
        await self._http.aclose()

    async def _request(
        self, method: str, path: str, *, json: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        last: Exception | None = None
        for attempt in range(3):
            try:
                resp = await self._http.request(method, f"{API}{path}", json=json)
            except httpx.TransportError as exc:
                last = exc
                await asyncio.sleep(1 + attempt)
                continue
            if resp.status_code == 429 or resp.status_code >= 500:
                last = CloudflareError(
                    f"Cloudflare API {resp.status_code}", resp.status_code
                )
                await asyncio.sleep(1 + attempt)
                continue
            try:
                data = resp.json()
            except ValueError as exc:
                raise CloudflareError("Cloudflare API returned non-JSON") from exc
            if resp.status_code >= 400 or not data.get("success", True):
                raise CloudflareError(
                    f"Cloudflare API error {resp.status_code}: {data.get('errors')}",
                    resp.status_code,
                    data.get("errors"),
                )
            return data
        raise CloudflareError(f"Cloudflare request failed: {last}")

    async def zone_id(self) -> str:
        if self._zone_id:
            return self._zone_id
        data = await self._request("GET", f"/zones?name={self.cfg.zone}")
        result = data.get("result") or []
        if not result:
            raise CloudflareError(f"zone not found in Cloudflare: {self.cfg.zone}")
        self._zone_id = result[0]["id"]
        return self._zone_id

    async def record_id(self) -> str:
        if self._record_id:
            return self._record_id
        zone = await self.zone_id()
        data = await self._request(
            "GET",
            f"/zones/{zone}/dns_records?type=A&name={self.cfg.canonical}",
        )
        result = data.get("result") or []
        if result:
            self._record_id = result[0]["id"]
            return self._record_id
        created = await self._request(
            "POST",
            f"/zones/{zone}/dns_records",
            json=self._payload(self.cfg.placeholder_ip, "conoha-port-gate:init"),
        )
        self._record_id = created["result"]["id"]
        return self._record_id

    def _payload(self, ip: str, comment: str) -> dict[str, Any]:
        return {
            "type": "A",
            "name": self.cfg.canonical,
            "content": ip,
            "ttl": self.cfg.ttl,
            "proxied": False,
            "comment": comment[:100],
        }

    async def set_ip(self, ip: str, comment: str) -> None:
        zone = await self.zone_id()
        for attempt in range(2):
            record = await self.record_id()
            try:
                await self._request(
                    "PUT",
                    f"/zones/{zone}/dns_records/{record}",
                    json=self._payload(ip, comment),
                )
                return
            except CloudflareError as exc:
                if exc.status == 404 and attempt == 0:
                    self._record_id = None
                    continue
                raise

    async def point_to_placeholder(self, comment: str = "conoha-port-gate:closed") -> None:
        await self.set_ip(self.cfg.placeholder_ip, comment)

    async def current_ip(self) -> str | None:
        zone = await self.zone_id()
        record = await self.record_id()
        data = await self._request(
            "GET", f"/zones/{zone}/dns_records/{record}"
        )
        return (data.get("result") or {}).get("content")
