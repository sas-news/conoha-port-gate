"""Local HTTP API and admin page."""

from __future__ import annotations

import html
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI, Form, Header, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from pydantic import BaseModel

from . import cloudinit

from .cloudflare import CloudflareDNS, CloudflareError
from .conoha import ConoHaClient, ConoHaError
from .config import Config, ConfigError
from .sessions import (
    Conflict,
    SessionError,
    SessionManager,
    SessionNotFound,
)
from .store import Store

log = logging.getLogger("conoha_port_gate.api")


class ServiceOverride(BaseModel):
    name: str
    protocol: str | None = None
    port: int | None = None
    local_addr: str | None = None
    allow: list[str] | None = None
    public: bool | None = None


class OpenRequest(BaseModel):
    profile: str
    ttl_minutes: int | None = None
    client_ip: str | None = None
    overrides: list[ServiceOverride] | None = None


class ExtendRequest(BaseModel):
    extend_minutes: int


def create_app(cfg: Config, db_path: str | Path = "conoha_port_gate.db") -> FastAPI:
    store = Store(db_path)
    conoha = ConoHaClient(cfg.conoha)
    dns = CloudflareDNS(cfg.cloudflare)
    manager = SessionManager(cfg, store, conoha, dns)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        await manager.start()
        try:
            yield
        finally:
            await manager.stop()
            await conoha.close()
            await dns.close()
            store.close()

    app = FastAPI(title="PortGate", version="0.1.0", lifespan=lifespan)
    app.state.manager = manager
    app.state.cfg = cfg

    @app.exception_handler(SessionNotFound)
    async def _not_found(_: Request, exc: SessionNotFound):
        return JSONResponse({"error": str(exc)}, status_code=404)

    @app.exception_handler(Conflict)
    async def _conflict(_: Request, exc: Conflict):
        return JSONResponse({"error": str(exc)}, status_code=409)

    @app.exception_handler(SessionError)
    async def _bad_request(_: Request, exc: SessionError):
        return JSONResponse({"error": str(exc)}, status_code=400)

    @app.exception_handler(ValueError)
    async def _value_error(_: Request, exc: ValueError):
        return JSONResponse({"error": str(exc)}, status_code=400)

    @app.exception_handler(ConoHaError)
    async def _conoha_error(_: Request, exc: ConoHaError):
        log.warning("ConoHa error: %s", exc)
        return JSONResponse({"error": str(exc)}, status_code=502)

    @app.exception_handler(CloudflareError)
    async def _cloudflare_error(_: Request, exc: CloudflareError):
        log.warning("Cloudflare error: %s", exc)
        return JSONResponse({"error": str(exc)}, status_code=502)

    # ------------------------------------------------------------------ API
    @app.post("/api/sessions", status_code=202)
    async def open_session(
        body: OpenRequest,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ):
        overrides = {
            item.name: item.model_dump(exclude_none=True)
            for item in (body.overrides or [])
        }
        session = await manager.open(
            body.profile,
            ttl_minutes=body.ttl_minutes,
            client_ip=body.client_ip,
            idempotency_key=idempotency_key,
            overrides=overrides or None,
        )
        return manager.public(session)

    @app.get("/api/sessions")
    async def list_sessions():
        return {"sessions": manager.list()}

    @app.get("/api/sessions/{session_id}")
    async def get_session(session_id: str):
        return manager.get(session_id)

    @app.post("/api/sessions/{session_id}/heartbeat")
    async def heartbeat(session_id: str, body: ExtendRequest):
        session = await manager.extend(session_id, body.extend_minutes)
        return manager.public(session)

    @app.get("/api/sessions/{session_id}/client-config", response_class=PlainTextResponse)
    async def session_client_config(session_id: str):
        session = store.get(session_id)
        if session is None:
            raise SessionNotFound(f"session not found: {session_id}")
        services = [SimpleNamespace(**item) for item in session.get("services") or []]
        host = session.get("host") or cfg.cloudflare.canonical
        return cloudinit.render_client_toml(
            cfg, services, f"{host}:{cfg.rathole.control_port}"
        )

    @app.delete("/api/sessions/{session_id}", status_code=202)
    async def close_session(session_id: str):
        session = await manager.close(session_id)
        return manager.public(session)

    @app.post("/api/reap")
    async def reap():
        return await manager.reap_orphans()

    @app.get("/api/profiles")
    async def profiles():
        return {
            "profiles": {
                name: {
                    "host": profile.host,
                    "ttlMinutes": profile.ttl_minutes,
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
                for name, profile in cfg.profiles.items()
            }
        }

    @app.get("/api/health")
    async def health():
        return {
            "ok": True,
            "canonical": cfg.cloudflare.canonical,
            "profiles": sorted(cfg.profiles),
            "activeSessions": store.active_count(),
            "homeIp": manager.home_ip or None,
        }

    # ---------------------------------------------------------------- admin
    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request):
        message = request.query_params.get("msg", "")
        return HTMLResponse(_render_page(cfg, manager, message))

    @app.post("/admin/open")
    async def admin_open(request: Request):
        form = await request.form()
        profile_name = str(form.get("profile", ""))
        try:
            ttl = int(form.get("ttl_minutes") or 0) or None
        except ValueError:
            ttl = None
        profile = cfg.profiles.get(profile_name)
        overrides: dict[str, dict[str, Any]] = {}
        if profile:
            for service in profile.services:
                prefix = f"{service.name}_"
                if f"port_{service.name}" not in form:
                    continue
                item: dict[str, Any] = {}
                try:
                    item["port"] = int(form.get(f"port_{service.name}") or service.port)
                except ValueError:
                    pass
                local_addr = str(form.get(f"local_{service.name}") or "")
                if local_addr:
                    item["local_addr"] = local_addr
                protocol = str(form.get(f"protocol_{service.name}") or "")
                if protocol in ("tcp", "udp"):
                    item["protocol"] = protocol
                allow = str(form.get(f"allow_{service.name}") or "").strip()
                if allow:
                    item["allow"] = [part.strip() for part in allow.split(",") if part.strip()]
                item["public"] = f"public_{service.name}" in form
                overrides[service.name] = item

        new_names = [str(v) for v in form.getlist("new_name")]
        new_protocols = [str(v) for v in form.getlist("new_protocol")]
        new_ports = [str(v) for v in form.getlist("new_port")]
        new_locals = [str(v) for v in form.getlist("new_local")]
        new_allows = [str(v) for v in form.getlist("new_allow")]
        new_publics = [str(v) for v in form.getlist("new_public")]
        for index, name in enumerate(new_names):
            name = name.strip()
            if not name:
                continue
            try:
                port = int(new_ports[index]) if index < len(new_ports) else 0
            except ValueError:
                continue
            overrides[name] = {
                "protocol": new_protocols[index] if index < len(new_protocols) else "tcp",
                "port": port,
                "local_addr": new_locals[index] if index < len(new_locals) else "",
                "allow": [
                    part.strip()
                    for part in (new_allows[index] if index < len(new_allows) else "").split(",")
                    if part.strip()
                ],
                "public": index < len(new_publics) and new_publics[index] == "1",
            }
        try:
            await manager.open(
                profile_name,
                ttl_minutes=ttl,
                overrides=overrides or None,
            )
            return RedirectResponse("/?msg=opening", status_code=303)
        except (SessionError, ValueError, ConfigError) as exc:
            return RedirectResponse(
                "/?msg=" + html.escape(str(exc)), status_code=303
            )

    @app.post("/admin/close/{session_id}")
    async def admin_close(session_id: str):
        try:
            await manager.close(session_id)
        except SessionError:
            pass
        return RedirectResponse("/?msg=closing", status_code=303)

    return app


def _render_page(cfg: Config, manager: SessionManager, message: str) -> str:
    sessions = manager.list()
    active = [
        s
        for s in sessions
        if s["state"] in ("queued", "provisioning", "active", "closing")
    ]
    refresh = (
        5
        if any(s["state"] in ("queued", "provisioning") for s in active)
        else 15
    )

    rows: list[str] = []
    for session in active:
        remaining = session["remainingSeconds"]
        minutes = remaining // 60
        rows.append(
            "<tr>"
            f"<td><code>{html.escape(session['profile'])}</code></td>"
            f"<td>{html.escape(session['state'])}</td>"
            f"<td>{html.escape(session.get('step') or '')}</td>"
            f"<td>{session['progress']}%</td>"
            f"<td>{html.escape(session.get('host') or '-')}</td>"
            f"<td>{html.escape(session.get('ip') or '-')}</td>"
            f"<td>{minutes} 分</td>"
            f"<td>{session['estimatedCostYen']} 円</td>"
            f"<td><a href='/api/sessions/{html.escape(session['id'])}/client-config' target='_blank'>client.toml</a></td>"
            "<td><form method='post' action='/admin/close/"
            + html.escape(session["id"])
            + "'><button type='submit'>閉じる</button></form></td>"
            "</tr>"
        )
    if not rows:
        rows.append(
            "<tr><td colspan='10' class='muted'>セッションはありません</td></tr>"
        )

    options = "".join(
        f"<option value='{html.escape(name)}'>{html.escape(name)} "
        f"({profile.ttl_minutes} 分)</option>"
        for name, profile in sorted(cfg.profiles.items())
    )

    details: list[str] = []
    for name, profile in sorted(cfg.profiles.items()):
        service_rows: list[str] = []
        for service in profile.services:
            allow = ", ".join(service.allow)
            service_rows.append(
                "<tr>"
                f"<td><code>{html.escape(service.name)}</code></td>"
                f"<td><select name='protocol_{html.escape(service.name)}'>"
                f"<option value='tcp'{' selected' if service.protocol == 'tcp' else ''}>tcp</option>"
                f"<option value='udp'{' selected' if service.protocol == 'udp' else ''}>udp</option>"
                "</select></td>"
                f"<td><input type='number' min='1' max='65535' name='port_{html.escape(service.name)}' value='{service.port}'></td>"
                f"<td><input name='local_{html.escape(service.name)}' value='{html.escape(service.local_addr)}'></td>"
                f"<td><input name='allow_{html.escape(service.name)}' value='{html.escape(allow)}' placeholder='0.0.0.0/0 または空（client IP）'></td>"
                f"<td><input type='checkbox' name='public_{html.escape(service.name)}'{' checked' if service.public else ''}></td>"
                "</tr>"
            )
        details.append(
            f"<details class='profile'><summary>詳細設定: "
            f"{html.escape(name)} <span class='muted'>{html.escape(profile.host)}</span></summary>"
            "<form method='post' action='/admin/open'>"
            f"<input type='hidden' name='profile' value='{html.escape(name)}'>"
            "<div class='row'>"
            f"<label>TTL（分）<input type='number' min='5' max='{cfg.defaults.max_ttl_minutes}' "
            f"name='ttl_minutes' value='{profile.ttl_minutes}'></label>"
            "<button type='submit'>この設定で開く</button>"
            "</div>"
            "<table class='edit'><thead><tr><th>service</th><th>proto</th><th>公開ポート</th>"
            "<th>転送先 (host:port)</th><th>許可 CIDR</th><th>public</th></tr></thead>"
            f"<tbody>{''.join(service_rows)}<tr class='new-template' style='display:none'>"
            "<td><input name='new_name' placeholder='例: voice' pattern='[a-z0-9-]{1,32}'></td>"
            "<td><select name='new_protocol'><option value='tcp'>tcp</option><option value='udp'>udp</option></select></td>"
            "<td><input type='number' min='1' max='65535' name='new_port'></td>"
            "<td><input name='new_local' placeholder='127.0.0.1:2456'></td>"
            "<td><input name='new_allow' placeholder='0.0.0.0/0 または 203.0.113.7/32'></td>"
            "<td><select name='new_public'><option value=''>no</option><option value='1'>yes</option></select></td>"
            "</tr></tbody></table>"
            "<button type='button' class='add-row' onclick='addServiceRow(this)'>サービスを追加</button>"
            "<p class='meta'>public は 0.0.0.0/0 を許可する場合に必要。公開ポートを変えた場合、"
            "自宅側 rathole の設定も合わせてください（<code>cpg client-config</code>）。</p>"
            "</form></details>"
        )

    msg = f"<p class='message'>{html.escape(message)}</p>" if message else ""
    return f"""<!doctype html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="{refresh}">
<title>conoha-port-gate</title>
<style>
:root {{ color-scheme: light dark; }}
body {{ font-family: system-ui, sans-serif; max-width: 1080px; margin: 2rem auto; padding: 0 1rem; }}
h1 {{ font-size: 1.4rem; }}
table {{ width: 100%; border-collapse: collapse; margin: 1rem 0; }}
th, td {{ text-align: left; padding: .45rem .5rem; border-bottom: 1px solid #8884; vertical-align: top; }}
th {{ font-size: .8rem; opacity: .7; font-weight: 600; }}
code {{ font-size: .9em; }}
form.open {{ display: flex; gap: .5rem; align-items: end; flex-wrap: wrap; }}
details.profile {{ border: 1px solid #8884; border-radius: 8px; padding: .7rem .9rem; margin: .8rem 0; }}
details.profile summary {{ cursor: pointer; font-weight: 600; }}
input[type=number] {{ width: 7rem; }}
input[name^=local_] {{ width: 13rem; }}
input[name^=allow_] {{ width: 15rem; }}
.row {{ display: flex; gap: .8rem; align-items: end; margin: .8rem 0; }}
button {{ padding: .4rem .8rem; cursor: pointer; }}
.muted {{ opacity: .6; }}
.message {{ padding: .6rem .8rem; background: #8881; border-radius: 6px; }}
.card {{ border: 1px solid #8884; border-radius: 8px; padding: .8rem 1rem; margin: 1rem 0; }}
.meta {{ font-size: .85rem; opacity: .7; }}
</style>
</head>
<body>
<h1>conoha-port-gate</h1>
<p class="meta">canonical: <code>{html.escape(cfg.cloudflare.canonical)}</code>
 / home IP: <code>{html.escape(manager.home_ip or 'unknown')}</code>
 / 管理ページは Cloudflare Access または Tailscale で保護</p>
{msg}
<div class="card">
<strong>クイック起動</strong>
<form class="open" method="post" action="/admin/open">
  <label>プロファイル<br><select name="profile">{options}</select></label>
  <label>TTL（分、0 = 既定）<br><input type="number" name="ttl_minutes" value="0" min="0" max="{cfg.defaults.max_ttl_minutes}"></label>
  <button type="submit">開く</button>
</form>
</div>
<table>
<thead><tr><th>profile</th><th>state</th><th>step</th><th>進捗</th><th>host</th><th>IP</th><th>残り</th><th>概算</th><th>client</th><th></th></tr></thead>
<tbody>{''.join(rows)}</tbody>
</table>
<h2 style="font-size:1rem">詳細設定</h2>
{''.join(details)}
<p class="meta">表示は {refresh} 秒ごとに更新。API は localhost のみ。VPS は TTL で自動削除されます。</p>
<script>
function addServiceRow(button) {{
  const form = button.closest('form');
  const table = form.querySelector('table.edit tbody');
  const template = table.querySelector('tr.new-template');
  const row = template.cloneNode(true);
  row.classList.remove('new-template');
  row.style.display = '';
  table.appendChild(row);
}}
</script>
</body>
</html>"""
