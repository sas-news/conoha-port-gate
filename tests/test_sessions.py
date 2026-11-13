from __future__ import annotations

import asyncio
import textwrap
import time

import pytest

from conoha_port_gate.cloudflare import CloudflareDNS
from conoha_port_gate.config import load_config
from conoha_port_gate.sessions import SessionManager
from conoha_port_gate.store import Store

CONFIG = """
conoha:
  region: c3j1
  tenant_id: "tenant"
  api_user: "user"
  api_password: "${CONOHA_API_PASSWORD}"
  flavor: "1gb"
  image: "Ubuntu 24.04"
  volume_size_gb: 100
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


class FakeConoHa:
    def __init__(self):
        self.deleted: list[tuple[str, str]] = []

    async def resolve_flavor(self, value):
        return "flavor-1"

    async def resolve_image(self, value):
        return "image-1"

    async def resolve_volume_type(self):
        return "boot"

    async def create_security_group(self, name, description):
        return "sg-1"

    async def ensure_egress(self, sg_id):
        return None

    async def create_rule(self, sg_id, **kwargs):
        return "rule-" + kwargs["protocol"]

    async def create_volume(self, name, size, image, volume_type):
        return "vol-1"

    async def create_server(self, **kwargs):
        return "srv-1"

    async def wait_server_active(self, server_id):
        return {"id": server_id}, "133.130.1.2"

    async def update_name_tag(self, server_id, tag):
        return None

    async def delete_server(self, server_id):
        self.deleted.append(("server", server_id))

    async def delete_volume(self, volume_id):
        self.deleted.append(("volume", volume_id))

    async def delete_rule(self, rule_id):
        self.deleted.append(("rule", rule_id))

    async def delete_security_group(self, sg_id):
        self.deleted.append(("sg", sg_id))

    async def list_servers(self):
        return []

    async def list_volumes(self):
        return []

    async def list_security_groups(self):
        return []


class FakeDNS:
    def __init__(self):
        self.ips: list[str] = []

    async def set_ip(self, ip, comment):
        self.ips.append(ip)

    async def point_to_placeholder(self, comment="closed"):
        self.ips.append("192.0.2.1")


def make_manager(tmp_path, monkeypatch):
    monkeypatch.setenv("CONOHA_API_PASSWORD", "secret")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "token")
    path = tmp_path / "config.yaml"
    path.write_text(textwrap.dedent(CONFIG), encoding="utf-8")
    cfg = load_config(path)
    store = Store(tmp_path / "test.db")
    conoha = FakeConoHa()
    dns = FakeDNS()
    manager = SessionManager(cfg, store, conoha, dns)  # type: ignore[arg-type]
    manager.home_ip = "203.0.113.10"
    return cfg, manager, conoha, dns, store


async def wait_state(store, session_id, states, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        session = store.get(session_id)
        if session and session["state"] in states:
            return session
        await asyncio.sleep(0.02)
    raise AssertionError(f"state not reached: {store.get(session_id)}")


@pytest.mark.asyncio
async def test_open_and_close(tmp_path, monkeypatch):
    cfg, manager, conoha, dns, store = make_manager(tmp_path, monkeypatch)
    session = await manager.open("mc", ttl_minutes=30)
    active = await wait_state(store, session["id"], {"active", "failed"})
    assert active["state"] == "active"
    assert active["ip"] == "133.130.1.2"
    assert dns.ips[-1] == "133.130.1.2"

    await manager.close(session["id"])
    closed = await wait_state(store, session["id"], {"closed", "failed"})
    assert closed["state"] == "closed"
    assert dns.ips[-1] == "192.0.2.1"
    assert ("server", "srv-1") in conoha.deleted
    assert ("volume", "vol-1") in conoha.deleted
    await manager.stop()


@pytest.mark.asyncio
async def test_idempotency(tmp_path, monkeypatch):
    cfg, manager, conoha, dns, store = make_manager(tmp_path, monkeypatch)
    first = await manager.open("mc", idempotency_key="abc")
    second = await manager.open("mc", idempotency_key="abc")
    assert first["id"] == second["id"]
    await wait_state(store, first["id"], {"active", "failed"})
    await manager.close(first["id"])
    await wait_state(store, first["id"], {"closed", "failed"})
    await manager.stop()
