"""Session lifecycle: provision, destroy, lease and orphan reaping."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import math
import re
import time
import uuid
from typing import Any

import httpx

from . import cloudinit
from .cloudflare import CloudflareDNS, CloudflareError
from .conoha import ConoHaClient, ConoHaError
from .config import (
    Config,
    ConfigError,
    Profile,
    apply_service_overrides,
    build_profile,
    replace_profile_services,
)
from .rules import build_ingress_rules
from .store import Store

LEASE_RE = re.compile(r"^pg-([0-9a-f]{8})-(\d+)$")

log = logging.getLogger("conoha_port_gate.sessions")

ACTIVE_STATES = ("queued", "provisioning", "active", "closing")


class SessionError(RuntimeError):
    pass


class Conflict(SessionError):
    pass


class SessionNotFound(SessionError):
    pass


class SessionManager:
    def __init__(
        self,
        cfg: Config,
        store: Store,
        conoha: ConoHaClient,
        dns: CloudflareDNS,
    ):
        self.cfg = cfg
        self.store = store
        self.conoha = conoha
        self.dns = dns
        self.home_ip = cfg.defaults.home_ip or ""
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._reaper: asyncio.Task[None] | None = None
        self._reap_lock = asyncio.Lock()
        self._started_at = time.time()

    # ------------------------------------------------------------- lifecycle
    async def start(self) -> None:
        if not self.home_ip:
            try:
                self.home_ip = await self._detect_home_ip()
            except SessionError as exc:
                log.warning("%s", exc)
        log.info("home IP: %s", self.home_ip or "(unknown)")
        # Reconcile sessions left behind by a previous process.
        for session in self.store.list(("provisioning", "queued")):
            log.warning("reconciling interrupted session %s", session["id"])
            self.store.update(
                session["id"],
                state="failed",
                step="failed",
                error="control plane restarted during provisioning",
            )
            asyncio.create_task(self._destroy(session["id"]))
        for session in self.store.list(("closing",)):
            log.warning("resuming teardown for %s", session["id"])
            asyncio.create_task(self._destroy(session["id"]))
        self._reaper = asyncio.create_task(self._reaper_loop())

    async def stop(self) -> None:
        if self._reaper:
            self._reaper.cancel()
            await asyncio.gather(self._reaper, return_exceptions=True)
        for task in list(self._tasks.values()):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks.values(), return_exceptions=True)

    async def _detect_home_ip(self) -> str:
        candidates = ("https://api.ipify.org", "https://ifconfig.co/ip")
        async with httpx.AsyncClient(timeout=10) as http:
            for url in candidates:
                try:
                    resp = await http.get(url)
                    ip = resp.text.strip()
                    if ipaddress.ip_address(ip).version == 4:
                        return ip
                except (httpx.HTTPError, ValueError):
                    continue
        raise SessionError(
            "could not detect home IP; set defaults.home_ip in config"
        )

    # ------------------------------------------------------------------ open
    def _resolve_profile(self, name: str) -> Profile | None:
        profile = self.cfg.profiles.get(name)
        if profile is not None:
            return profile
        preset = self.store.get_preset(name)
        if preset is None:
            return None
        return build_profile(
            preset["name"],
            preset["host"],
            preset["services"],
            preset["ttl_minutes"],
            preset.get("flavor"),
            bool(preset.get("debug_ssh")),
            preset.get("ssh_port"),
        )

    def list_presets(self) -> list[dict[str, Any]]:
        items: dict[str, dict[str, Any]] = {}
        for name, profile in self.cfg.profiles.items():
            items[name] = {
                "name": name,
                "host": profile.host,
                "ttlMinutes": profile.ttl_minutes,
                "flavor": profile.flavor,
                "debugSsh": profile.debug_ssh,
                "sshPort": profile.ssh_port,
                "source": "config",
                "services": [
                    {
                        "name": service.name,
                        "protocol": service.protocol,
                        "port": service.port,
                        "localAddr": service.local_addr,
                        "allow": list(service.allow),
                        "public": service.public,
                    }
                    for service in profile.services
                ],
            }
        for preset in self.store.list_presets():
            items[preset["name"]] = {
                "name": preset["name"],
                "host": preset["host"],
                "ttlMinutes": preset["ttl_minutes"],
                "flavor": preset.get("flavor"),
                "debugSsh": bool(preset.get("debug_ssh")),
                "sshPort": preset.get("ssh_port"),
                "source": "custom",
                "services": [
                    {
                        "name": service.get("name"),
                        "protocol": service.get("protocol"),
                        "port": service.get("port"),
                        "localAddr": service.get("localAddr") or service.get("local_addr"),
                        "allow": list(service.get("allow") or []),
                        "public": bool(service.get("public")),
                    }
                    for service in preset["services"]
                ],
            }
        return [items[name] for name in sorted(items)]

    def save_preset(self, data: dict[str, Any]) -> dict[str, Any]:
        name = str(data["name"]).strip()
        if name in self.cfg.profiles:
            raise SessionError(f"preset name is reserved by config: {name}")
        ttl = data.get("ttlMinutes", data.get("ttl_minutes", self.cfg.defaults.ttl_minutes))
        debug = data.get("debugSsh", data.get("debug_ssh", False))
        ssh_port = data.get("sshPort", data.get("ssh_port"))
        profile = build_profile(
            name,
            str(data["host"]),
            list(data.get("services") or []),
            int(ttl),
            data.get("flavor"),
            bool(debug),
            ssh_port,
        )
        self.store.save_preset(
            {
                "name": profile.name,
                "host": profile.host,
                "services": data.get("services") or [],
                "ttl_minutes": profile.ttl_minutes,
                "flavor": profile.flavor,
                "debug_ssh": profile.debug_ssh,
                "ssh_port": profile.ssh_port,
            }
        )
        return next(item for item in self.list_presets() if item["name"] == profile.name)

    def delete_preset(self, name: str) -> None:
        if name in self.cfg.profiles:
            raise SessionError(f"cannot delete config preset: {name}")
        if self.store.get_preset(name) is None:
            raise SessionError(f"preset not found: {name}")
        self.store.delete_preset(name)

    def update_preset(self, old: str, data: dict[str, Any]) -> dict[str, Any]:
        if old in self.cfg.profiles:
            raise SessionError(f"cannot edit config preset: {old}")
        if self.store.get_preset(old) is None:
            raise SessionError(f"preset not found: {old}")
        new = str(data.get("name") or old).strip()
        if new != old and self.store.get_preset(new) is not None:
            raise SessionError(f"preset already exists: {new}")
        result = self.save_preset({**data, "name": new})
        if new != old:
            self.store.delete_preset(old)
        return result

    def rename_preset(self, old: str, new: str) -> dict[str, Any]:
        if old in self.cfg.profiles:
            raise SessionError(f"cannot rename config preset: {old}")
        if new in self.cfg.profiles:
            raise SessionError(f"preset name is reserved by config: {new}")
        preset = self.store.get_preset(old)
        if preset is None:
            raise SessionError(f"preset not found: {old}")
        build_profile(
            new,
            preset["host"],
            preset["services"],
            preset["ttl_minutes"],
            preset.get("flavor"),
            bool(preset.get("debug_ssh")),
            preset.get("ssh_port"),
        )
        self.store.rename_preset(old, new)
        return next(item for item in self.list_presets() if item["name"] == new)

    async def open(
        self,
        profile_name: str,
        ttl_minutes: int | None = None,
        client_ip: str | None = None,
        idempotency_key: str | None = None,
        overrides: dict[str, dict[str, Any]] | None = None,
        services: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        profile = self._resolve_profile(profile_name)
        if profile is None:
            raise SessionError(f"unknown profile: {profile_name}")
        try:
            if services is not None:
                profile = replace_profile_services(profile, services)
            if overrides:
                profile = apply_service_overrides(profile, overrides)
        except ConfigError as exc:
            raise SessionError(str(exc)) from exc
        ttl = int(ttl_minutes or profile.ttl_minutes)
        if not 5 <= ttl <= self.cfg.defaults.max_ttl_minutes:
            raise SessionError(
                f"ttl_minutes must be 5..{self.cfg.defaults.max_ttl_minutes}"
            )

        if idempotency_key:
            existing = self.store.get_by_idempotency(idempotency_key)
            if existing:
                return existing

        existing = self.store.find_active(profile_name)
        if existing:
            return existing

        if self.store.active_count() >= self.cfg.server.max_sessions:
            raise Conflict("maximum active sessions reached")

        ip = client_ip or self.home_ip
        if not ip:
            raise SessionError("home IP is unknown; set defaults.home_ip")
        try:
            ipaddress.IPv4Address(ip)
        except ValueError as exc:
            raise SessionError(f"invalid client IP: {ip}") from exc

        now = time.time()
        expires = now + ttl * 60
        session_id = uuid.uuid4().hex[:8]
        while self.store.get(session_id):
            session_id = uuid.uuid4().hex[:8]

        self.store.create(
            {
                "id": session_id,
                "profile": profile_name,
                "state": "queued",
                "step": "queued",
                "progress": 0,
                "host": profile.host,
                "services": [
                    {
                        "name": service.name,
                        "protocol": service.protocol,
                        "port": service.port,
                        "local_addr": service.local_addr,
                        "allow": list(service.allow),
                        "public": service.public,
                    }
                    for service in profile.services
                ],
                "created_at": now,
                "updated_at": now,
                "expires_at": expires,
                "idempotency_key": idempotency_key,
            }
        )
        task = asyncio.create_task(
            self._provision(session_id, profile, ip, expires)
        )
        self._tasks[session_id] = task
        task.add_done_callback(lambda _: self._tasks.pop(session_id, None))
        return self.store.get(session_id)  # type: ignore[return-value]

    async def close(self, session_id: str) -> dict[str, Any]:
        session = self.store.get(session_id)
        if session is None:
            raise SessionNotFound(f"session not found: {session_id}")
        if session["state"] in ("closed", "failed", "closing"):
            return session
        self.store.update(session_id, state="closing", step="closing")
        task = self._tasks.get(session_id)
        if task and not task.done():
            task.cancel()
        asyncio.create_task(self._destroy(session_id))
        return self.store.get(session_id)  # type: ignore[return-value]

    async def extend(self, session_id: str, minutes: int) -> dict[str, Any]:
        session = self.store.get(session_id)
        if session is None:
            raise SessionNotFound(f"session not found: {session_id}")
        if session["state"] not in ("active", "queued", "provisioning"):
            raise SessionError("session is not extendable")
        if not 5 <= minutes <= self.cfg.defaults.max_ttl_minutes:
            raise SessionError("invalid extend minutes")
        now = time.time()
        max_expires = now + self.cfg.defaults.max_ttl_minutes * 60
        expires = min(session["expires_at"] + minutes * 60, max_expires)
        self.store.update(session_id, expires_at=expires)
        if session.get("server_id"):
            tag = f"pg-{session_id}-{int(expires)}"
            try:
                await self.conoha.update_name_tag(session["server_id"], tag)
            except ConoHaError:
                log.warning("failed to update lease tag for %s", session_id)
        return self.store.get(session_id)  # type: ignore[return-value]

    def get(self, session_id: str) -> dict[str, Any]:
        session = self.store.get(session_id)
        if session is None:
            raise SessionNotFound(f"session not found: {session_id}")
        return self.public(session)

    def list(self) -> list[dict[str, Any]]:
        return [self.public(s) for s in self.store.list()]

    def public(self, session: dict[str, Any]) -> dict[str, Any]:
        now = time.time()
        ttl = self.cfg.profiles.get(session["profile"], None)
        remaining = max(0, int(session["expires_at"] - now))
        end = (
            session["updated_at"]
            if session["state"] in ("closed", "failed")
            else now
        )
        elapsed = max(0.0, end - session["created_at"])
        billed_hours = max(1, math.ceil(elapsed / 3600)) if elapsed else 0
        cost = min(
            billed_hours * self.cfg.conoha.hourly_yen,
            float(self.cfg.conoha.monthly_cap_yen),
        )
        return {
            "id": session["id"],
            "profile": session["profile"],
            "state": session["state"],
            "step": session["step"],
            "progress": session["progress"],
            "services": session.get("services") or [],
            "host": session.get("host") or (ttl.host if ttl else None),
            "ip": session.get("ip"),
            "expiresAt": _iso(session["expires_at"]),
            "remainingSeconds": remaining,
            "estimatedCostYen": round(cost, 1),
            "error": session.get("error"),
            "createdAt": _iso(session["created_at"]),
        }

    # ------------------------------------------------------------ provisioning
    async def _provision(
        self,
        session_id: str,
        profile: Profile,
        home_ip: str,
        expires: float,
    ) -> None:
        tag = f"pg-{session_id}-{int(expires)}"
        try:
            self.store.update(
                session_id, state="provisioning", step="resolve", progress=5
            )
            flavor = await self.conoha.resolve_flavor(
                profile.flavor or self.cfg.conoha.flavor
            )
            image = await self.conoha.resolve_image(self.cfg.conoha.image)
            volume_type = await self.conoha.resolve_volume_type()

            self.store.update(session_id, step="security-group", progress=15)
            sg_name = f"pg-{session_id}-sg"
            sg_id = await self.conoha.create_security_group(
                sg_name, f"conoha-port-gate session {session_id}"
            )
            self.store.update(session_id, sg_id=sg_id)

            await self.conoha.ensure_egress(sg_id)
            rules = build_ingress_rules(self.cfg, profile, home_ip)
            rule_ids: list[str] = []
            for rule in rules:
                rule_id = await self.conoha.create_rule(
                    sg_id,
                    direction="ingress",
                    protocol=rule.protocol,
                    port_min=rule.port,
                    port_max=rule.port,
                    remote_ip=rule.cidr,
                )
                rule_ids.append(rule_id)
            self.store.update(
                session_id, step="security-group", progress=25, rule_ids=rule_ids
            )

            self.store.update(session_id, step="volume", progress=30)
            volume_id = await self.conoha.create_volume(
                f"pg-{session_id}-vol",
                self.cfg.conoha.volume_size_gb,
                image,
                volume_type,
            )
            self.store.update(session_id, volume_id=volume_id, progress=45)

            user_data = cloudinit.render_user_data(
                self.cfg, profile, home_ip, rules
            )
            self.store.update(session_id, step="server", progress=50)
            server_id = await self.conoha.create_server(
                name_tag=tag,
                flavor_id=flavor,
                volume_id=volume_id,
                sg_name=sg_name,
                user_data_b64=cloudinit.encode_user_data(user_data),
                key_name=self.cfg.conoha.key_name,
            )
            self.store.update(session_id, server_id=server_id, progress=60)

            self.store.update(session_id, step="boot", progress=65)
            _server, ip = await self.conoha.wait_server_active(server_id)
            self.store.update(session_id, ip=ip, step="dns", progress=85)
            await self.dns.set_ip(ip, f"conoha-port-gate:{session_id}")
            self.store.update(
                session_id,
                state="active",
                step="done",
                progress=100,
            )
            log.info("session %s active on %s", session_id, ip)
        except asyncio.CancelledError:
            log.info("provisioning cancelled for %s", session_id)
            raise
        except Exception as exc:  # noqa: BLE001 - surface any failure
            log.exception("provisioning failed for %s", session_id)
            self.store.update(
                session_id,
                state="failed",
                step="failed",
                error=_short_error(exc),
            )
            await self._release(session_id, close_dns=True)

    # --------------------------------------------------------------- destroy
    async def _destroy(self, session_id: str) -> None:
        task = self._tasks.get(session_id)
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.store.update(session_id, state="closing", step="closing")
        await self._release(session_id, close_dns=True)
        self.store.update(
            session_id, state="closed", step="done", progress=100, ip=None
        )

    async def _release(self, session_id: str, *, close_dns: bool) -> None:
        session = self.store.get(session_id) or {}
        if close_dns:
            try:
                await self.dns.point_to_placeholder()
            except CloudflareError:
                log.warning("failed to close DNS for %s", session_id)

        server_id = session.get("server_id")
        if server_id:
            try:
                await self.conoha.delete_server(server_id)
            except ConoHaError:
                log.warning("failed to delete server %s", server_id)
        volume_id = session.get("volume_id")
        if volume_id:
            try:
                await self.conoha.delete_volume(volume_id)
            except ConoHaError:
                log.warning("failed to delete volume %s", volume_id)
        for rule_id in session.get("rule_ids") or []:
            try:
                await self.conoha.delete_rule(rule_id)
            except ConoHaError:
                log.warning("failed to delete rule %s", rule_id)
        sg_id = session.get("sg_id")
        if sg_id:
            try:
                await self.conoha.delete_security_group(sg_id)
            except ConoHaError:
                log.warning("failed to delete security group %s", sg_id)

    # --------------------------------------------------------------- reaper
    async def _reaper_loop(self) -> None:
        tick = 0
        while True:
            try:
                await asyncio.sleep(30)
                tick += 1
                for session in self.store.expired(time.time()):
                    log.info("session expired: %s", session["id"])
                    try:
                        await self.close(session["id"])
                    except SessionError:
                        log.warning("failed to close expired %s", session["id"])
                if tick % 10 == 0:
                    await self.reap_orphans()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("reaper loop error")

    async def reap_orphans(self) -> dict[str, int]:
        async with self._reap_lock:
            removed = {"servers": 0, "volumes": 0, "security_groups": 0}
            sessions = {s["id"]: s for s in self.store.list(ACTIVE_STATES)}
            now = time.time()

            servers = await self.conoha.list_servers()
            volumes = await self.conoha.list_volumes()
            sgs = await self.conoha.list_security_groups()
            volume_by_name = {v.get("name"): v for v in volumes}
            sg_by_name = {s.get("name"): s for s in sgs}

            for server in servers:
                tag = str((server.get("metadata") or {}).get("instance_name_tag", ""))
                match = LEASE_RE.match(tag)
                if not match:
                    continue
                sid, exp_text = match.group(1), match.group(2)
                exp = int(exp_text)
                if exp + 60 > now:
                    continue
                if sid in sessions:
                    continue
                log.warning("reaping orphan server %s (%s)", server.get("id"), tag)
                try:
                    await self.conoha.delete_server(server["id"])
                    removed["servers"] += 1
                except ConoHaError:
                    log.warning("failed to delete orphan server %s", server.get("id"))
                    continue
                volume = volume_by_name.get(f"pg-{sid}-vol")
                if volume:
                    try:
                        await self.conoha.delete_volume(volume["id"])
                        removed["volumes"] += 1
                    except ConoHaError:
                        log.warning("failed to delete orphan volume %s", volume["id"])
                sg = sg_by_name.get(f"pg-{sid}-sg")
                if sg:
                    try:
                        await self.conoha.delete_security_group(sg["id"])
                        removed["security_groups"] += 1
                    except ConoHaError:
                        log.warning("failed to delete orphan sg %s", sg["id"])

            active_volume_ids = {s.get("volume_id") for s in sessions.values()}
            for volume in volumes:
                name = str(volume.get("name") or "")
                if not name.startswith("pg-") or volume.get("status") != "available":
                    continue
                if volume.get("id") in active_volume_ids:
                    continue
                created = str(volume.get("created_at") or "")
                if _recent(created, seconds=900):
                    continue
                try:
                    await self.conoha.delete_volume(volume["id"])
                    removed["volumes"] += 1
                except ConoHaError:
                    log.warning("failed to delete orphan volume %s", volume["id"])

            active_sg_ids = {s.get("sg_id") for s in sessions.values()}
            used_sg_ids: set[str] = set()
            for server in servers:
                for sg in server.get("security_groups") or []:
                    used_sg_ids.add(str(sg.get("name")))
            for sg in sgs:
                name = str(sg.get("name") or "")
                if not name.startswith("pg-"):
                    continue
                if sg.get("id") in active_sg_ids or name in used_sg_ids:
                    continue
                try:
                    await self.conoha.delete_security_group(sg["id"])
                    removed["security_groups"] += 1
                except ConoHaError:
                    log.warning("failed to delete orphan sg %s", sg["id"])

            if any(removed.values()):
                log.info("reaped orphans: %s", removed)
            return removed


def _iso(timestamp: float) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat()


def _short_error(exc: Exception) -> str:
    if isinstance(exc, ConoHaError):
        return f"conoha: {exc}"
    if isinstance(exc, CloudflareError):
        return f"cloudflare: {exc}"
    return f"{type(exc).__name__}: {exc}"


def _recent(created_at: str, seconds: int) -> bool:
    from datetime import datetime, timezone

    try:
        parsed = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    except ValueError:
        return False
    return (datetime.now(timezone.utc) - parsed).total_seconds() < seconds
