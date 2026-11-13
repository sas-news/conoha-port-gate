from __future__ import annotations

import textwrap

import pytest

from conoha_port_gate.config import ConfigError, load_config

BASE = """
conoha:
  region: c3j1
  tenant_id: "tenant"
  api_user: "user"
  api_password: "${CONOHA_API_PASSWORD}"
  flavor: "1gb"
  image: "Ubuntu 24.04"
  volume_type: ""
  volume_size_gb: 100
  key_name: ""
  hourly_yen: 1.9
  monthly_cap_yen: 1065
cloudflare:
  api_token: "${CLOUDFLARE_API_TOKEN}"
  zone: example.com
  canonical: server.example.com
  ttl: 60
  placeholder_ip: 192.0.2.1
rathole:
  token: "0123456789abcdef0123456789abcdef"
  version: "0.5.0"
  download_url: "https://example.com/rathole.zip"
  sha256: ""
  control_port: 2333
server:
  bind: 127.0.0.1
  port: 8787
  max_sessions: 1
defaults:
  ttl_minutes: 120
  max_ttl_minutes: 720
  debug_ssh: false
  ssh_port: 2222
  home_ip: "203.0.113.10"
  relay_public: false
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
"""


def write(tmp_path, text: str):
    path = tmp_path / "config.yaml"
    path.write_text(textwrap.dedent(text), encoding="utf-8")
    return path


def test_load_valid(tmp_path, monkeypatch):
    monkeypatch.setenv("CONOHA_API_PASSWORD", "secret")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "token")
    cfg = load_config(write(tmp_path, BASE))
    assert cfg.cloudflare.canonical == "server.example.com"
    assert cfg.profiles["mc"].services[0].port == 25565
    assert cfg.conoha.api_password == "secret"


def test_missing_env(tmp_path, monkeypatch):
    monkeypatch.delenv("CONOHA_API_PASSWORD", raising=False)
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "token")
    with pytest.raises(ConfigError, match="CONOHA_API_PASSWORD"):
        load_config(write(tmp_path, BASE))


def test_wildcard_requires_public(tmp_path, monkeypatch):
    monkeypatch.setenv("CONOHA_API_PASSWORD", "secret")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "token")
    text = BASE.replace("        public: true\n", "")
    with pytest.raises(ConfigError, match="public: true"):
        load_config(write(tmp_path, text))


def test_duplicate_port(tmp_path, monkeypatch):
    monkeypatch.setenv("CONOHA_API_PASSWORD", "secret")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "token")
    text = BASE.replace(
        "        public: true\n",
        "        public: true\n"
        "      - name: dup\n"
        "        protocol: tcp\n"
        "        port: 25565\n"
        "        local_addr: 127.0.0.1:25565\n"
        '        allow: ["0.0.0.0/0"]\n'
        "        public: true\n",
    )
    with pytest.raises(ConfigError, match="duplicate"):
        load_config(write(tmp_path, text))


def test_bad_ttl(tmp_path, monkeypatch):
    monkeypatch.setenv("CONOHA_API_PASSWORD", "secret")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "token")
    text = BASE.replace("  ttl_minutes: 120\n", "  ttl_minutes: 1\n")
    with pytest.raises(ConfigError, match="ttl_minutes"):
        load_config(write(tmp_path, text))


def test_bind_must_be_loopback(tmp_path, monkeypatch):
    monkeypatch.setenv("CONOHA_API_PASSWORD", "secret")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "token")
    text = BASE.replace("  bind: 127.0.0.1", "  bind: 0.0.0.0")
    with pytest.raises(ConfigError, match="loopback"):
        load_config(write(tmp_path, text))
