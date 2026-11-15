"""Configuration loading and validation."""

from __future__ import annotations

import ipaddress
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

ENV_PATTERN = re.compile(r"\$\{([A-Z0-9_]+)\}")
HOST_PATTERN = re.compile(
    r"^(?=.{1,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}$"
)
PROTOCOLS = {"tcp", "udp"}


class ConfigError(ValueError):
    pass


def _expand(value: Any) -> Any:
    if isinstance(value, str):
        def repl(match: re.Match[str]) -> str:
            key = match.group(1)
            if key not in os.environ:
                raise ConfigError(f"environment variable {key} is not set")
            return os.environ[key]

        return ENV_PATTERN.sub(repl, value)
    if isinstance(value, list):
        return [_expand(v) for v in value]
    if isinstance(value, dict):
        return {k: _expand(v) for k, v in value.items()}
    return value


def _require(data: dict[str, Any], key: str, where: str) -> Any:
    if key not in data or data[key] in (None, ""):
        raise ConfigError(f"{where}.{key} is required")
    return data[key]


def _as_int(value: Any, where: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{where} must be an integer") from exc


def _as_bool(value: Any, where: str) -> bool:
    if isinstance(value, bool):
        return value
    if value in (0, 1):
        return bool(value)
    raise ConfigError(f"{where} must be a boolean")


def _validate_host(host: str, where: str) -> str:
    host = host.strip().lower()
    if not HOST_PATTERN.match(host):
        raise ConfigError(f"{where} is not a valid hostname: {host!r}")
    return host


@dataclass(frozen=True)
class Service:
    name: str
    protocol: str
    port: int
    local_addr: str
    allow: tuple[str, ...]
    allow_from_client_ip: bool = False
    public: bool = False


@dataclass(frozen=True)
class Profile:
    name: str
    host: str
    services: tuple[Service, ...]
    ttl_minutes: int
    flavor: str | None = None
    debug_ssh: bool = False
    ssh_port: int | None = None


@dataclass(frozen=True)
class ConoHaConfig:
    region: str
    tenant_id: str
    api_user: str
    api_password: str
    flavor: str
    image: str
    volume_type: str
    volume_size_gb: int
    key_name: str
    hourly_yen: float
    monthly_cap_yen: int


@dataclass(frozen=True)
class CloudflareConfig:
    api_token: str
    zone: str
    canonical: str
    ttl: int
    placeholder_ip: str


@dataclass(frozen=True)
class RatholeConfig:
    token: str
    version: str
    download_url: str
    sha256: str
    control_port: int
    noise_private_key: str
    noise_public_key: str


@dataclass(frozen=True)
class ServerConfig:
    bind: str
    port: int
    max_sessions: int


@dataclass(frozen=True)
class Defaults:
    ttl_minutes: int
    max_ttl_minutes: int
    debug_ssh: bool
    ssh_port: int
    home_ip: str
    relay_public: bool


@dataclass(frozen=True)
class Config:
    conoha: ConoHaConfig
    cloudflare: CloudflareConfig
    rathole: RatholeConfig
    server: ServerConfig
    defaults: Defaults
    profiles: dict[str, Profile]
    path: Path = field(default=Path("config.yaml"))


def _service(raw: dict[str, Any], profile: str, index: int) -> Service:
    where = f"profiles.{profile}.services[{index}]"
    if not isinstance(raw, dict):
        raise ConfigError(f"{where} must be a mapping")
    name = str(_require(raw, "name", where)).strip()
    if not re.match(r"^[a-z0-9-]{1,32}$", name):
        raise ConfigError(f"{where}.name must match [a-z0-9-]{{1,32}}")

    protocol = str(_require(raw, "protocol", where)).lower()
    if protocol not in PROTOCOLS:
        raise ConfigError(f"{where}.protocol must be tcp or udp")

    port = _as_int(_require(raw, "port", where), f"{where}.port")
    if not 1 <= port <= 65535:
        raise ConfigError(f"{where}.port must be 1..65535")

    local_addr = str(_require(raw, "local_addr", where))
    local_host, _, local_port = local_addr.rpartition(":")
    if not local_host or not local_port.isdigit() or not 1 <= int(local_port) <= 65535:
        raise ConfigError(f"{where}.local_addr must be HOST:PORT")

    allow_raw = raw.get("allow") or []
    if not isinstance(allow_raw, list):
        raise ConfigError(f"{where}.allow must be a list")
    allow: list[str] = []
    for item in allow_raw:
        text = str(item).strip()
        try:
            network = ipaddress.ip_network(text, strict=False)
        except ValueError as exc:
            raise ConfigError(f"{where}.allow has invalid CIDR: {text!r}") from exc
        allow.append(str(network))

    allow_from_client_ip = _as_bool(
        raw.get("allow_from_client_ip", False), f"{where}.allow_from_client_ip"
    )
    if not allow and not allow_from_client_ip:
        raise ConfigError(f"{where} needs allow or allow_from_client_ip")

    public = _as_bool(raw.get("public", False), f"{where}.public")
    if any(
        ipaddress.ip_network(cidr, strict=False).prefixlen == 0 for cidr in allow
    ) and not public:
        raise ConfigError(
            f"{where} opens 0.0.0.0/0 or ::/0; set public: true explicitly"
        )

    return Service(
        name=name,
        protocol=protocol,
        port=port,
        local_addr=local_addr,
        allow=tuple(allow),
        allow_from_client_ip=allow_from_client_ip,
        public=public,
    )


def _profile(name: str, raw: dict[str, Any], defaults: Defaults) -> Profile:
    where = f"profiles.{name}"
    if not isinstance(raw, dict):
        raise ConfigError(f"{where} must be a mapping")
    if not re.match(r"^[a-z0-9-]{1,32}$", name):
        raise ConfigError(f"{where}: profile name must match [a-z0-9-]{{1,32}}")

    host = _validate_host(str(_require(raw, "host", where)), f"{where}.host")
    raw_services = raw.get("services")
    if not isinstance(raw_services, list) or not raw_services:
        raise ConfigError(f"{where}.services must be a non-empty list")
    services = tuple(_service(item, name, i) for i, item in enumerate(raw_services))

    seen: set[tuple[str, int]] = set()
    for service in services:
        key = (service.protocol, service.port)
        if key in seen:
            raise ConfigError(f"{where} has duplicate {service.protocol}/{service.port}")
        seen.add(key)

    ttl = _as_int(raw.get("ttl_minutes", defaults.ttl_minutes), f"{where}.ttl_minutes")
    if not 5 <= ttl <= defaults.max_ttl_minutes:
        raise ConfigError(f"{where}.ttl_minutes must be 5..{defaults.max_ttl_minutes}")

    debug_ssh = _as_bool(raw.get("debug_ssh", defaults.debug_ssh), f"{where}.debug_ssh")
    ssh_port = _as_int(raw.get("ssh_port", defaults.ssh_port), f"{where}.ssh_port")
    if debug_ssh and not 1 <= ssh_port <= 65535:
        raise ConfigError(f"{where}.ssh_port must be 1..65535")

    flavor = raw.get("plan") or raw.get("flavor")
    return Profile(
        name=name,
        host=host,
        services=services,
        ttl_minutes=ttl,
        flavor=str(flavor) if flavor else None,
        debug_ssh=debug_ssh,
        ssh_port=ssh_port if debug_ssh else None,
    )


def build_profile(
    name: str,
    host: str,
    services: list[dict[str, Any]],
    ttl_minutes: int,
    flavor: str | None = None,
    debug_ssh: bool = False,
    ssh_port: int | None = None,
) -> Profile:
    if not re.match(r"^[a-z0-9-]{1,32}$", name):
        raise ConfigError("preset name must match [a-z0-9-]{1,32}")
    host = _validate_host(host, "preset.host")
    if not 1 <= int(ttl_minutes) <= 1440:
        raise ConfigError("preset.ttl_minutes must be 1..1440")
    if not services:
        raise ConfigError("preset must have at least one service")
    parsed = [_service(raw, name, index) for index, raw in enumerate(services)]
    if len({service.name for service in parsed}) != len(parsed):
        raise ConfigError("service names must be unique")
    return Profile(
        name=name,
        host=host,
        services=tuple(parsed),
        ttl_minutes=int(ttl_minutes),
        flavor=flavor or None,
        debug_ssh=bool(debug_ssh),
        ssh_port=ssh_port,
    )


def replace_profile_services(
    profile: Profile, raw_services: list[dict[str, Any]]
) -> Profile:
    """Build a profile with exactly the supplied service list."""
    if not raw_services:
        raise ConfigError("at least one service is required")
    services = [
        _service(raw, profile.name, index)
        for index, raw in enumerate(raw_services)
    ]
    names = [service.name for service in services]
    if len(names) != len(set(names)):
        raise ConfigError("service names must be unique")
    return Profile(
        name=profile.name,
        host=profile.host,
        services=tuple(services),
        ttl_minutes=profile.ttl_minutes,
        flavor=profile.flavor,
        debug_ssh=profile.debug_ssh,
        ssh_port=profile.ssh_port,
    )


def apply_service_overrides(
    profile: Profile, overrides: dict[str, dict[str, Any]]
) -> Profile:
    """Return a copy of profile with per-service overrides applied."""
    services: list[Service] = []
    for index, service in enumerate(profile.services):
        override = overrides.get(service.name) or {}
        raw: dict[str, Any] = {
            "name": service.name,
            "protocol": override.get("protocol", service.protocol),
            "port": override.get("port", service.port),
            "local_addr": override.get("local_addr", service.local_addr),
            "allow": override.get("allow", list(service.allow)),
            "allow_from_client_ip": service.allow_from_client_ip,
            "public": override.get("public", service.public),
        }
        services.append(_service(raw, profile.name, index))

    known = {service.name for service in services}
    for name, override in overrides.items():
        if name in known:
            continue
        raw = {
            "name": name,
            "protocol": override.get("protocol", "tcp"),
            "port": override.get("port"),
            "local_addr": override.get("local_addr"),
            "allow": override.get("allow", []),
            "allow_from_client_ip": override.get("allow_from_client_ip", False),
            "public": override.get("public", False),
        }
        services.append(_service(raw, profile.name, len(services)))
    return Profile(
        name=profile.name,
        host=profile.host,
        services=tuple(services),
        ttl_minutes=profile.ttl_minutes,
        flavor=profile.flavor,
        debug_ssh=profile.debug_ssh,
        ssh_port=profile.ssh_port,
    )


def load_config(path: str | Path) -> Config:
    path = Path(path)
    if not path.exists():
        raise ConfigError(f"config not found: {path}")
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ConfigError("config root must be a mapping")
    try:
        data = _expand(raw)
    except ConfigError as exc:
        raise ConfigError(f"{path}: {exc}") from exc

    conoha_raw = data.get("conoha") or {}
    if not isinstance(conoha_raw, dict):
        raise ConfigError("conoha must be a mapping")
    conoha = ConoHaConfig(
        region=str(_require(conoha_raw, "region", "conoha")),
        tenant_id=str(_require(conoha_raw, "tenant_id", "conoha")),
        api_user=str(_require(conoha_raw, "api_user", "conoha")),
        api_password=str(_require(conoha_raw, "api_password", "conoha")),
        flavor=str(_require(conoha_raw, "flavor", "conoha")),
        image=str(_require(conoha_raw, "image", "conoha")),
        volume_type=str(conoha_raw.get("volume_type", "")),
        volume_size_gb=_as_int(
            conoha_raw.get("volume_size_gb", 100), "conoha.volume_size_gb"
        ),
        key_name=str(conoha_raw.get("key_name", "")),
        hourly_yen=float(conoha_raw.get("hourly_yen", 1.9)),
        monthly_cap_yen=_as_int(
            conoha_raw.get("monthly_cap_yen", 1065), "conoha.monthly_cap_yen"
        ),
    )
    if conoha.volume_size_gb not in (30, 100, 200, 500):
        raise ConfigError("conoha.volume_size_gb must be 30, 100, 200 or 500")

    cloudflare_raw = data.get("cloudflare") or {}
    if not isinstance(cloudflare_raw, dict):
        raise ConfigError("cloudflare must be a mapping")
    cloudflare = CloudflareConfig(
        api_token=str(_require(cloudflare_raw, "api_token", "cloudflare")),
        zone=_validate_host(str(_require(cloudflare_raw, "zone", "cloudflare")), "cloudflare.zone"),
        canonical=_validate_host(
            str(_require(cloudflare_raw, "canonical", "cloudflare")), "cloudflare.canonical"
        ),
        ttl=_as_int(cloudflare_raw.get("ttl", 60), "cloudflare.ttl"),
        placeholder_ip=str(cloudflare_raw.get("placeholder_ip", "192.0.2.1")),
    )
    if not 60 <= cloudflare.ttl <= 86400:
        raise ConfigError("cloudflare.ttl must be 60..86400")
    try:
        ipaddress.IPv4Address(cloudflare.placeholder_ip)
    except ValueError as exc:
        raise ConfigError("cloudflare.placeholder_ip must be an IPv4 address") from exc
    if not cloudflare.canonical.endswith("." + cloudflare.zone):
        raise ConfigError("cloudflare.canonical must be under cloudflare.zone")

    rathole_raw = data.get("rathole") or {}
    if not isinstance(rathole_raw, dict):
        raise ConfigError("rathole must be a mapping")
    rathole = RatholeConfig(
        token=str(_require(rathole_raw, "token", "rathole")),
        version=str(rathole_raw.get("version", "0.5.0")),
        download_url=str(_require(rathole_raw, "download_url", "rathole")),
        sha256=str(rathole_raw.get("sha256", "")),
        control_port=_as_int(
            rathole_raw.get("control_port", 2333), "rathole.control_port"
        ),
        noise_private_key=str(rathole_raw.get("noise_private_key", "")),
        noise_public_key=str(rathole_raw.get("noise_public_key", "")),
    )
    if len(rathole.token) < 16:
        raise ConfigError("rathole.token must be at least 16 characters")
    if not rathole.download_url.startswith("https://"):
        raise ConfigError("rathole.download_url must be https")
    if bool(rathole.noise_private_key) != bool(rathole.noise_public_key):
        raise ConfigError(
            "rathole.noise_private_key and noise_public_key must both be set or both empty"
        )
    if not 1 <= rathole.control_port <= 65535:
        raise ConfigError("rathole.control_port must be 1..65535")

    server_raw = data.get("server") or {}
    if not isinstance(server_raw, dict):
        raise ConfigError("server must be a mapping")
    server = ServerConfig(
        bind=str(server_raw.get("bind", "127.0.0.1")),
        port=_as_int(server_raw.get("port", 8787), "server.port"),
        max_sessions=_as_int(server_raw.get("max_sessions", 1), "server.max_sessions"),
    )
    if server.max_sessions < 1:
        raise ConfigError("server.max_sessions must be >= 1")
    if server.bind not in ("127.0.0.1", "::1", "localhost"):
        raise ConfigError(
            "server.bind must be loopback (127.0.0.1); expose the admin page only via Cloudflare Tunnel"
        )

    defaults_raw = data.get("defaults") or {}
    if not isinstance(defaults_raw, dict):
        raise ConfigError("defaults must be a mapping")
    defaults = Defaults(
        ttl_minutes=_as_int(defaults_raw.get("ttl_minutes", 120), "defaults.ttl_minutes"),
        max_ttl_minutes=_as_int(
            defaults_raw.get("max_ttl_minutes", 720), "defaults.max_ttl_minutes"
        ),
        debug_ssh=_as_bool(defaults_raw.get("debug_ssh", False), "defaults.debug_ssh"),
        ssh_port=_as_int(defaults_raw.get("ssh_port", 2222), "defaults.ssh_port"),
        home_ip=str(defaults_raw.get("home_ip", "")),
        relay_public=_as_bool(
            defaults_raw.get("relay_public", False), "defaults.relay_public"
        ),
    )
    if not 5 <= defaults.ttl_minutes <= defaults.max_ttl_minutes:
        raise ConfigError("defaults.ttl_minutes must be within max_ttl_minutes")
    if defaults.home_ip:
        try:
            ipaddress.IPv4Address(defaults.home_ip)
        except ValueError as exc:
            raise ConfigError("defaults.home_ip must be an IPv4 address") from exc

    profiles_raw = data.get("profiles") or {}
    if not isinstance(profiles_raw, dict) or not profiles_raw:
        raise ConfigError("profiles must be a non-empty mapping")
    profiles = {name: _profile(name, raw, defaults) for name, raw in profiles_raw.items()}

    return Config(
        conoha=conoha,
        cloudflare=cloudflare,
        rathole=rathole,
        server=server,
        defaults=defaults,
        profiles=profiles,
        path=path,
    )
