from __future__ import annotations

import textwrap

import pytest

from conoha_port_gate.config import ConfigError, apply_service_overrides, load_config


def make_config(tmp_path, monkeypatch):
    monkeypatch.setenv("CONOHA_API_PASSWORD", "secret")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "token")
    text = """
    conoha:
      region: c3j1
      tenant_id: "tenant"
      api_user: "user"
      api_password: "${CONOHA_API_PASSWORD}"
      flavor: "g2l-t-c1m512"
      image: "debian-13.5"
      volume_size_gb: 30
    cloudflare:
      api_token: "${CLOUDFLARE_API_TOKEN}"
      zone: example.com
      canonical: server.example.com
      placeholder_ip: 192.0.2.1
    rathole:
      token: "0123456789abcdef0123456789abcdef"
      download_url: "https://example.com/rathole.zip"
      control_port: 2333
    server:
      bind: 127.0.0.1
      port: 8787
      max_sessions: 1
    defaults:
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
    """
    path = tmp_path / "config.yaml"
    path.write_text(textwrap.dedent(text), encoding="utf-8")
    return load_config(path)


def test_override_port_and_local(tmp_path, monkeypatch):
    cfg = make_config(tmp_path, monkeypatch)
    profile = apply_service_overrides(
        cfg.profiles["mc"],
        {"minecraft": {"port": 25566, "local_addr": "127.0.0.1:25570"}},
    )
    service = profile.services[0]
    assert service.port == 25566
    assert service.local_addr == "127.0.0.1:25570"


def test_override_allow_requires_public(tmp_path, monkeypatch):
    cfg = make_config(tmp_path, monkeypatch)
    with pytest.raises(ConfigError, match="public"):
        apply_service_overrides(
            cfg.profiles["mc"],
            {"minecraft": {"allow": ["0.0.0.0/0"], "public": False}},
        )


def test_add_new_service(tmp_path, monkeypatch):
    cfg = make_config(tmp_path, monkeypatch)
    profile = apply_service_overrides(
        cfg.profiles["mc"],
        {
            "nope": {
                "protocol": "tcp",
                "port": 1234,
                "local_addr": "127.0.0.1:1234",
                "allow": ["0.0.0.0/0"],
                "public": True,
            }
        },
    )
    assert any(s.name == "nope" and s.port == 1234 for s in profile.services)
