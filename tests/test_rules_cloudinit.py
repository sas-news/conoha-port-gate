from __future__ import annotations

import textwrap

from conoha_port_gate.cloudinit import (
    encode_user_data,
    render_client_toml,
    render_server_toml,
    render_user_data,
)
from conoha_port_gate.config import load_config
from conoha_port_gate.rules import build_ingress_rules


def make_config(tmp_path, monkeypatch, rathole_extra: str = ""):
    monkeypatch.setenv("CONOHA_API_PASSWORD", "secret")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "token")
    text = f"""
    conoha:
      region: c3j1
      tenant_id: "tenant"
      api_user: "user"
      api_password: "${{CONOHA_API_PASSWORD}}"
      flavor: "1gb"
      image: "Ubuntu 24.04"
      volume_size_gb: 100
    cloudflare:
      api_token: "${{CLOUDFLARE_API_TOKEN}}"
      zone: example.com
      canonical: server.example.com
      placeholder_ip: 192.0.2.1
    rathole:
      token: "0123456789abcdef0123456789abcdef"
      download_url: "https://example.com/rathole.zip"
      control_port: 2333
{rathole_extra}    server:
      bind: 127.0.0.1
      port: 8787
      max_sessions: 1
    defaults:
      ttl_minutes: 120
      max_ttl_minutes: 720
      home_ip: "203.0.113.10"
    profiles:
      mc:
        host: mc.example.com
        services:
          - name: minecraft
            protocol: tcp
            port: 25565
            local_addr: 127.0.0.1:25565
            allow: ["0.0.0.0/0"]
            public: true
          - name: bedrock
            protocol: udp
            port: 19132
            local_addr: 127.0.0.1:19132
            allow: ["0.0.0.0/0"]
            public: true
          - name: ssh
            protocol: tcp
            port: 2222
            local_addr: 127.0.0.1:22
            allow_from_client_ip: true
    """
    path = tmp_path / "config.yaml"
    path.write_text(textwrap.dedent(text), encoding="utf-8")
    return load_config(path)


def test_rules(tmp_path, monkeypatch):
    cfg = make_config(tmp_path, monkeypatch)
    profile = cfg.profiles["mc"]
    rules = build_ingress_rules(cfg, profile, "203.0.113.10")
    keys = {(r.protocol, r.port, r.cidr) for r in rules}
    assert ("tcp", 25565, "0.0.0.0/0") in keys
    assert ("udp", 19132, "0.0.0.0/0") in keys
    assert ("tcp", 2222, "203.0.113.10/32") in keys
    assert ("tcp", 2333, "203.0.113.10/32") in keys
    assert all(r.protocol in ("tcp", "udp") for r in rules)
    assert len(rules) == len(keys)


def test_cloud_init(tmp_path, monkeypatch):
    cfg = make_config(tmp_path, monkeypatch)
    profile = cfg.profiles["mc"]
    rules = build_ingress_rules(cfg, profile, "203.0.113.10")
    body = render_user_data(cfg, profile, "203.0.113.10", rules)
    assert body.startswith("#cloud-config")
    assert "default_token = \"0123456789abcdef0123456789abcdef\"" in body
    assert "bind_addr = \"0.0.0.0:25565\"" in body
    assert "bind_addr = \"0.0.0.0:19132\"" in body
    assert 'type = "udp"' in body
    assert "nft add rule inet filter input tcp dport 25565 accept" in body
    assert "ufw allow 25565/tcp" in body
    assert "ufw allow from 203.0.113.10/32 to any port 2333 proto tcp" in body
    assert len(body.encode()) < 16 * 1024
    assert encode_user_data(body)


def test_transport_falls_back_to_tcp_without_noise_keys(tmp_path, monkeypatch):
    cfg = make_config(tmp_path, monkeypatch)
    profile = cfg.profiles["mc"]
    server = render_server_toml(cfg, profile)
    client = render_client_toml(cfg, profile.services, "mc.example.com:2333")
    assert 'type = "tcp"' in server
    assert 'type = "tcp"' in client
    assert "noise" not in server
    assert "noise" not in client


def test_transport_uses_noise_when_keys_are_set(tmp_path, monkeypatch):
    cfg = make_config(
        tmp_path,
        monkeypatch,
        rathole_extra=(
            '      noise_private_key: "server-private-key"\n'
            '      noise_public_key: "server-public-key"\n'
        ),
    )
    profile = cfg.profiles["mc"]
    server = render_server_toml(cfg, profile)
    client = render_client_toml(cfg, profile.services, "mc.example.com:2333")
    assert 'type = "noise"' in server
    assert 'local_private_key = "server-private-key"' in server
    assert 'type = "noise"' in client
    assert 'remote_public_key = "server-public-key"' in client
