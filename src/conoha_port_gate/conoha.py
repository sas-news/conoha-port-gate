"""Minimal ConoHa VPS 3.0 API client."""

from __future__ import annotations

import asyncio
import secrets
from datetime import datetime, timezone
from typing import Any

import httpx

from .config import ConoHaConfig

RETRY_STATUS = {429, 500, 502, 503, 504}


class ConoHaError(RuntimeError):
    def __init__(self, message: str, status: int | None = None, body: Any = None):
        super().__init__(message)
        self.status = status
        self.body = body


class NotFound(ConoHaError):
    pass


class ConoHaClient:
    def __init__(self, cfg: ConoHaConfig):
        self.cfg = cfg
        self.region = cfg.region
        self.identity = f"https://identity.{self.region}.conoha.io"
        self.compute = f"https://compute.{self.region}.conoha.io"
        self.volume = f"https://block-storage.{self.region}.conoha.io"
        self.network = f"https://networking.{self.region}.conoha.io"
        self.image = f"https://image.{self.region}.conoha.io"
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=15.0))
        self._token: str | None = None
        self._token_expires: float = 0.0

    async def close(self) -> None:
        await self._http.aclose()

    # ------------------------------------------------------------------ auth
    async def token(self) -> str:
        now = datetime.now(timezone.utc).timestamp()
        if self._token and now < self._token_expires - 120:
            return self._token
        body = {
            "auth": {
                "identity": {
                    "methods": ["password"],
                    "password": {
                        "user": {
                            "name": self.cfg.api_user,
                            "domain": {"name": "default"},
                            "password": self.cfg.api_password,
                        }
                    },
                },
                "scope": {"project": {"id": self.cfg.tenant_id}},
            }
        }
        resp = await self._http.post(f"{self.identity}/v3/auth/tokens", json=body)
        if resp.status_code not in (200, 201):
            raise ConoHaError(
                f"ConoHa authentication failed ({resp.status_code})",
                resp.status_code,
                _safe_body(resp),
            )
        token = resp.headers.get("x-subject-token")
        if not token:
            raise ConoHaError("ConoHa auth response has no x-subject-token")
        try:
            expires = resp.json()["token"]["expires_at"]
            self._token_expires = datetime.fromisoformat(
                expires.replace("Z", "+00:00")
            ).timestamp()
        except (KeyError, ValueError):
            self._token_expires = now + 3600
        self._token = token
        return token

    # --------------------------------------------------------------- requests
    async def _request(
        self,
        method: str,
        base: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        auth: bool = True,
        retries: int = 3,
    ) -> httpx.Response:
        headers = {"Accept": "application/json"}
        if auth:
            headers["X-Auth-Token"] = await self.token()

        last_error: Exception | None = None
        for attempt in range(retries):
            try:
                resp = await self._http.request(
                    method, f"{base}{path}", json=json, headers=headers
                )
            except httpx.TransportError as exc:
                last_error = exc
                if attempt == retries - 1:
                    raise ConoHaError(f"ConoHa transport error: {exc}") from exc
                await asyncio.sleep(1.5 * (attempt + 1))
                continue

            if resp.status_code in RETRY_STATUS and attempt < retries - 1:
                await asyncio.sleep(1.5 * (attempt + 1))
                continue
            if resp.status_code == 404:
                raise NotFound("ConoHa resource not found", 404, _safe_body(resp))
            if resp.status_code >= 400:
                raise ConoHaError(
                    f"ConoHa API error {resp.status_code} on {method} {path}",
                    resp.status_code,
                    _safe_body(resp),
                )
            return resp
        raise ConoHaError(f"ConoHa request failed: {last_error}")

    # --------------------------------------------------------------- lookup
    async def flavors(self) -> list[dict[str, Any]]:
        resp = await self._request("GET", self.compute, "/v2.1/flavors/detail")
        return resp.json().get("flavors", [])

    async def resolve_flavor(self, value: str) -> str:
        flavors = await self.flavors()
        for flavor in flavors:
            if flavor.get("id") == value:
                return flavor["id"]
        matches = [
            f
            for f in flavors
            if value.lower() in str(f.get("name", "")).lower()
        ]
        if not matches:
            raise ConoHaError(f"flavor not found: {value!r}")
        matches.sort(key=lambda f: (f.get("ram", 0), f.get("vcpus", 0)))
        return matches[0]["id"]

    async def images(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for visibility in ("public", "shared"):
            resp = await self._request(
                "GET",
                self.image,
                f"/v2/images?limit=1000&visibility={visibility}",
            )
            result.extend(resp.json().get("images", []))
        return result

    async def resolve_image(self, value: str) -> str:
        images = await self.images()
        matches = [
            img for img in images if value.lower() in str(img.get("name", "")).lower()
        ]
        if not matches:
            raise ConoHaError(f"image not found: {value!r}")
        matches.sort(key=lambda img: str(img.get("created_at", "")), reverse=True)
        return matches[0]["id"]

    async def volume_types(self) -> list[dict[str, Any]]:
        resp = await self._request(
            "GET", self.volume, f"/v3/{self.cfg.tenant_id}/types"
        )
        return resp.json().get("volume_types", [])

    async def resolve_volume_type(self) -> str:
        if self.cfg.volume_type:
            return self.cfg.volume_type
        types = await self.volume_types()
        public = [t for t in types if t.get("is_public", True)]
        boot = [t for t in public if "add" not in str(t.get("name", "")).lower()]
        candidate = (boot or public or types)
        if not candidate:
            raise ConoHaError("no volume type available")
        return str(candidate[0].get("name") or candidate[0].get("id"))

    # --------------------------------------------------------------- volume
    async def create_volume(
        self, name: str, size_gb: int, image_id: str, volume_type: str
    ) -> str:
        body = {
            "volume": {
                "size": size_gb,
                "name": name,
                "volume_type": volume_type,
                "imageRef": image_id,
            }
        }
        resp = await self._request(
            "POST", self.volume, f"/v3/{self.cfg.tenant_id}/volumes", json=body
        )
        volume_id = resp.json()["volume"]["id"]
        await self.wait_volume(volume_id, "available", timeout=180)
        return volume_id

    async def get_volume(self, volume_id: str) -> dict[str, Any]:
        resp = await self._request(
            "GET", self.volume, f"/v3/{self.cfg.tenant_id}/volumes/{volume_id}"
        )
        return resp.json().get("volume", {})

    async def wait_volume(self, volume_id: str, status: str, timeout: float = 180) -> None:
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            volume = await self.get_volume(volume_id)
            if volume.get("status") == status:
                return
            if volume.get("status") == "error":
                raise ConoHaError(f"volume {volume_id} entered error state")
            await asyncio.sleep(3)
        raise ConoHaError(f"volume {volume_id} did not become {status} in {timeout}s")

    async def delete_volume(self, volume_id: str, timeout: float = 180) -> None:
        try:
            await self._request(
                "DELETE",
                self.volume,
                f"/v3/{self.cfg.tenant_id}/volumes/{volume_id}",
            )
        except NotFound:
            return
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            try:
                await self.get_volume(volume_id)
            except NotFound:
                return
            await asyncio.sleep(3)
        raise ConoHaError(f"volume {volume_id} was not deleted in {timeout}s")

    # ------------------------------------------------------------ security
    async def create_security_group(self, name: str, description: str) -> str:
        body = {"security_group": {"name": name, "description": description}}
        resp = await self._request("POST", self.network, "/v2.0/security-groups", json=body)
        return resp.json()["security_group"]["id"]

    async def create_rule(
        self,
        sg_id: str,
        *,
        direction: str,
        protocol: str | None,
        port_min: int | None = None,
        port_max: int | None = None,
        remote_ip: str | None = None,
        ethertype: str = "IPv4",
    ) -> str:
        rule: dict[str, Any] = {
            "security_group_id": sg_id,
            "direction": direction,
            "ethertype": ethertype,
        }
        if protocol is not None:
            rule["protocol"] = protocol
        if port_min is not None:
            rule["port_range_min"] = port_min
        if port_max is not None:
            rule["port_range_max"] = port_max
        if remote_ip is not None:
            rule["remote_ip_prefix"] = remote_ip
        resp = await self._request(
            "POST", self.network, "/v2.0/security-group-rules", json={"security_group_rule": rule}
        )
        return resp.json()["security_group_rule"]["id"]

    async def list_rules(self, sg_id: str) -> list[dict[str, Any]]:
        resp = await self._request(
            "GET",
            self.network,
            f"/v2.0/security-group-rules?security_group_id={sg_id}",
        )
        return resp.json().get("security_group_rules", [])

    async def ensure_egress(self, sg_id: str) -> None:
        rules = await self.list_rules(sg_id)
        if any(rule.get("direction") == "egress" for rule in rules):
            return
        await self.create_rule(
            sg_id, direction="egress", protocol=None, remote_ip="0.0.0.0/0"
        )
        await self.create_rule(
            sg_id,
            direction="egress",
            protocol=None,
            remote_ip="::/0",
            ethertype="IPv6",
        )

    async def delete_rule(self, rule_id: str) -> None:
        try:
            await self._request(
                "DELETE", self.network, f"/v2.0/security-group-rules/{rule_id}"
            )
        except NotFound:
            pass

    async def delete_security_group(self, sg_id: str) -> None:
        for rule in await self.list_rules(sg_id):
            await self.delete_rule(rule["id"])
        try:
            await self._request(
                "DELETE", self.network, f"/v2.0/security-groups/{sg_id}"
            )
        except NotFound:
            pass

    async def list_security_groups(self) -> list[dict[str, Any]]:
        resp = await self._request("GET", self.network, "/v2.0/security-groups")
        return resp.json().get("security_groups", [])

    # --------------------------------------------------------------- server
    async def create_server(
        self,
        *,
        name_tag: str,
        flavor_id: str,
        volume_id: str,
        sg_name: str,
        user_data_b64: str,
        key_name: str = "",
    ) -> str:
        server: dict[str, Any] = {
            "flavorRef": flavor_id,
            "adminPass": secrets.token_urlsafe(18),
            "block_device_mapping_v2": [
                {
                    "uuid": volume_id,
                    "boot_index": 0,
                    "source_type": "volume",
                    "destination_type": "volume",
                    "delete_on_termination": False,
                }
            ],
            "metadata": {"instance_name_tag": name_tag},
            "security_groups": [{"name": sg_name}],
            "user_data": user_data_b64,
        }
        if key_name:
            server["key_name"] = key_name
        resp = await self._request(
            "POST", self.compute, "/v2.1/servers", json={"server": server}
        )
        return resp.json()["server"]["id"]

    async def get_server(self, server_id: str) -> dict[str, Any]:
        resp = await self._request(
            "GET", self.compute, f"/v2.1/servers/{server_id}"
        )
        return resp.json().get("server", {})

    @staticmethod
    def server_ipv4(server: dict[str, Any]) -> str | None:
        import ipaddress

        for addresses in (server.get("addresses") or {}).values():
            for addr in addresses:
                if addr.get("version") != 4:
                    continue
                ip = str(addr.get("addr", ""))
                try:
                    parsed = ipaddress.ip_address(ip)
                except ValueError:
                    continue
                if parsed.is_private or parsed.is_loopback or parsed.is_link_local:
                    continue
                return ip
        return None

    async def wait_server_active(
        self, server_id: str, timeout: float = 300
    ) -> tuple[dict[str, Any], str]:
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            server = await self.get_server(server_id)
            status = server.get("status")
            if status == "ERROR":
                raise ConoHaError(f"server {server_id} entered ERROR state")
            if status == "ACTIVE":
                ip = self.server_ipv4(server)
                if ip:
                    return server, ip
            await asyncio.sleep(4)
        raise ConoHaError(f"server {server_id} did not become ACTIVE in {timeout}s")

    async def update_name_tag(self, server_id: str, tag: str) -> None:
        body = {"metadata": {"instance_name_tag": tag}}
        await self._request(
            "POST", self.compute, f"/v2.1/servers/{server_id}/metadata", json=body
        )

    async def delete_server(self, server_id: str, timeout: float = 180) -> None:
        try:
            await self._request(
                "DELETE", self.compute, f"/v2.1/servers/{server_id}"
            )
        except NotFound:
            return
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            try:
                await self.get_server(server_id)
            except NotFound:
                return
            await asyncio.sleep(3)
        raise ConoHaError(f"server {server_id} was not deleted in {timeout}s")

    async def list_servers(self) -> list[dict[str, Any]]:
        resp = await self._request("GET", self.compute, "/v2.1/servers/detail")
        return resp.json().get("servers", [])

    async def list_volumes(self) -> list[dict[str, Any]]:
        resp = await self._request(
            "GET", self.volume, f"/v3/{self.cfg.tenant_id}/volumes/detail"
        )
        return resp.json().get("volumes", [])


def _safe_body(resp: httpx.Response) -> Any:
    try:
        data = resp.json()
    except ValueError:
        return resp.text[:500]
    if isinstance(data, dict):
        return {
            key: data[key]
            for key in ("error", "message", "code", "details")
            if key in data
        }
    return data
