"""cloud-init user_data generation for the ephemeral relay VPS."""

from __future__ import annotations

import base64
import json

from .config import Config, Profile
from .rules import IngressRule

USER_DATA_LIMIT = 16 * 1024


class CloudInitError(ValueError):
    pass


def _toml_string(value: str) -> str:
    return json.dumps(value)


def render_server_toml(cfg: Config, profile: Profile) -> str:
    lines = [
        "[server]",
        f'bind_addr = "0.0.0.0:{cfg.rathole.control_port}"',
        f"default_token = {_toml_string(cfg.rathole.token)}",
        "heartbeat_interval = 30",
        "",
    ]
    # Keep the transport symmetric with render_client_toml: Noise keys are
    # optional, and an unset key must fall back to plain tcp on BOTH sides.
    if cfg.rathole.noise_private_key:
        lines.extend(
            [
                "[server.transport]",
                'type = "noise"',
                "",
                "[server.transport.noise]",
                'pattern = "Noise_NK_25519_ChaChaPoly_BLAKE2s"',
                f"local_private_key = {_toml_string(cfg.rathole.noise_private_key)}",
                "",
            ]
        )
    else:
        lines.extend(["[server.transport]", 'type = "tcp"', ""])
    for service in profile.services:
        lines.append(f"[server.services.{service.name}]")
        lines.append(f'bind_addr = "0.0.0.0:{service.port}"')
        if service.protocol == "udp":
            lines.append('type = "udp"')
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _systemd_unit() -> str:
    return """[Unit]
Description=rathole server (conoha-port-gate ephemeral)
After=network-online.target
Wants=network-online.target

[Service]
ExecStart=/usr/local/bin/rathole /etc/rathole/server.toml
Restart=always
RestartSec=3
LimitNOFILE=1048576
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
"""


def _nft_rule(rule: IngressRule) -> str:
    if rule.protocol == "tcp":
        match = f"tcp dport {rule.port}"
    elif rule.protocol == "udp":
        match = f"udp dport {rule.port}"
    else:
        return ""
    if rule.cidr in ("0.0.0.0/0", "::/0"):
        source = ""
    elif ":" in rule.cidr:
        source = f"ip6 saddr {rule.cidr} "
    else:
        source = f"ip saddr {rule.cidr} "
    return f"nft add rule inet filter input {source}{match} accept"


def _ufw_rule(rule: IngressRule) -> str:
    if rule.cidr in ("0.0.0.0/0", "::/0"):
        return f"ufw allow {rule.port}/{rule.protocol}"
    return f"ufw allow from {rule.cidr} to any port {rule.port} proto {rule.protocol}"


def _block(text: str, indent: int = 6) -> str:
    pad = " " * indent
    return "\n".join(pad + line if line else "" for line in text.splitlines())


def render_user_data(
    cfg: Config, profile: Profile, home_ip: str, rules: list[IngressRule]
) -> str:
    server_toml = render_server_toml(cfg, profile)

    runcmd: list[str] = [
        "command -v curl >/dev/null 2>&1 || (apt-get update && apt-get install -y curl)",
        "curl -fsSL -o /tmp/rathole.zip " + cfg.rathole.download_url,
    ]
    if cfg.rathole.sha256:
        runcmd.append(
            'echo "' + cfg.rathole.sha256 + '  /tmp/rathole.zip" | sha256sum -c -'
        )
    runcmd.extend(
        [
            "python3 -m zipfile -e /tmp/rathole.zip /usr/local/bin",
            "chmod 0755 /usr/local/bin/rathole",
            "systemctl daemon-reload",
            "systemctl enable --now rathole",
        ]
    )
    firewall = [
        "if command -v nft >/dev/null 2>&1 && nft list table inet filter >/dev/null 2>&1; then"
    ]
    firewall.extend(_nft_rule(rule) for rule in rules)
    firewall.extend(
        [
            "nft list table inet filter > /etc/nftables.conf",
            "systemctl enable nftables 2>/dev/null || true",
            "else",
            "command -v ufw >/dev/null 2>&1 || (apt-get update && apt-get install -y ufw)",
            "ufw --force reset",
            "ufw default deny incoming",
            "ufw default allow outgoing",
            "ufw logging on",
        ]
    )
    firewall.extend(_ufw_rule(rule) for rule in rules)
    firewall.extend(["ufw --force enable", "fi"])
    runcmd.append("\n".join(firewall))

    lines = [
        "#cloud-config",
        "package_update: false",
        "timezone: Asia/Tokyo",
    ]
    lines.extend(
        [
        "write_files:",
        "  - path: /etc/rathole/server.toml",
        '    permissions: "0600"',
        "    content: |",
        _block(server_toml),
        "  - path: /etc/systemd/system/rathole.service",
        "    content: |",
        _block(_systemd_unit()),
        "runcmd:",
        ]
    )
    lines.extend(f"  - {json.dumps(cmd)}" for cmd in runcmd)
    body = "\n".join(lines) + "\n"

    if len(body.encode("utf-8")) > USER_DATA_LIMIT:
        raise CloudInitError(
            f"user_data exceeds {USER_DATA_LIMIT} bytes; reduce services or token size"
        )
    return body


def render_client_toml(cfg: Config, services: list, remote_addr: str) -> str:
    lines = [
        "[client]",
        f'remote_addr = {_toml_string(remote_addr)}',
        f"default_token = {_toml_string(cfg.rathole.token)}",
        "",
        "[client.transport]",
    ]
    if cfg.rathole.noise_public_key:
        lines.extend(
            [
                'type = "noise"',
                "",
                "[client.transport.noise]",
                'pattern = "Noise_NK_25519_ChaChaPoly_BLAKE2s"',
                f"remote_public_key = {_toml_string(cfg.rathole.noise_public_key)}",
            ]
        )
    else:
        lines.append('type = "tcp"')
    lines.append("")
    for service in services:
        lines.append(f"[client.services.{service.name}]")
        lines.append(f"local_addr = {_toml_string(service.local_addr)}")
        if service.protocol == "udp":
            lines.append('type = "udp"')
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def encode_user_data(user_data: str) -> str:
    return base64.b64encode(user_data.encode("utf-8")).decode("ascii")
