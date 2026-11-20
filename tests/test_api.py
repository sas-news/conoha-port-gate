from __future__ import annotations

import textwrap

import pytest
from fastapi.testclient import TestClient

from conoha_port_gate.api import create_app
from conoha_port_gate.config import load_config

CONFIG = """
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

SERVICE = {
    "name": "palworld",
    "protocol": "udp",
    "port": 8211,
    "local_addr": "127.0.0.1:8211",
    "allow": ["0.0.0.0/0"],
    "public": True,
}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("CONOHA_API_PASSWORD", "secret")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "token")
    path = tmp_path / "config.yaml"
    path.write_text(textwrap.dedent(CONFIG), encoding="utf-8")
    cfg = load_config(path)
    app = create_app(cfg, db_path=tmp_path / "test.db")
    return TestClient(app)


def test_preset_error_returns_400_not_500(client):
    # "mc" is reserved by config.yaml; the error path used to raise
    # NameError (HTTPException was not imported) and return a 500.
    resp = client.post(
        "/api/presets",
        json={
            "name": "mc",
            "host": "mc.example.com",
            "ttl_minutes": 60,
            "services": [SERVICE],
        },
    )
    assert resp.status_code == 400
    assert "reserved" in resp.json()["detail"]


def test_preset_crud(client):
    body = {
        "name": "palworld",
        "host": "pal.example.com",
        "ttl_minutes": 60,
        "services": [SERVICE],
    }
    resp = client.post("/api/presets", json=body)
    assert resp.status_code == 201

    resp = client.put("/api/presets/palworld", json={**body, "ttl_minutes": 90})
    assert resp.status_code == 200
    assert resp.json()["ttlMinutes"] == 90

    assert client.delete("/api/presets/palworld").status_code == 204
    assert client.delete("/api/presets/palworld").status_code == 400


def test_new_page_sanitizes_tone_parameter(client):
    payload = "'><script>alert(1)</script>"
    resp = client.get("/new", params={"msg": "hi", "tone": payload})
    assert resp.status_code == 200
    assert "alert(1)" not in resp.text
    assert "class='msg ok'" in resp.text


def test_new_session_redirect_encodes_error(client):
    resp = client.post(
        "/new", data={"profile": "nope", "ttl_minutes": "30"}, follow_redirects=False
    )
    assert resp.status_code == 303
    location = resp.headers["location"]
    assert location.startswith("/new?")
    assert "tone=err" in location
    assert "preset=nope" in location
    assert "msg=unknown+profile%3A+nope" in location


def test_new_session_error_roundtrip(client):
    resp = client.post("/new", data={"profile": "nope", "ttl_minutes": "30"})
    assert resp.status_code == 200
    assert "unknown profile: nope" in resp.text
    assert "class='msg err'" in resp.text
