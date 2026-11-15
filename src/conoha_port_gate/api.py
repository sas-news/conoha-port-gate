"""Local HTTP API and admin page."""

from __future__ import annotations

import html
import json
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


class ServiceSpec(BaseModel):
    name: str
    protocol: str
    port: int
    local_addr: str
    allow: list[str] = []
    public: bool = False


class PresetSpec(BaseModel):
    name: str
    host: str
    ttl_minutes: int = 120
    flavor: str | None = None
    debug_ssh: bool = False
    ssh_port: int | None = None
    services: list[ServiceSpec] = []


class OpenRequest(BaseModel):
    profile: str
    ttl_minutes: int | None = None
    client_ip: str | None = None
    services: list[ServiceSpec] | None = None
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
            services=[item.model_dump() for item in body.services]
            if body.services is not None
            else None,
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
        return {"profiles": {item["name"]: item for item in manager.list_presets()}}

    @app.get("/api/presets")
    async def presets():
        return {"presets": manager.list_presets()}

    @app.post("/api/presets", status_code=201)
    async def create_preset(body: PresetSpec):
        try:
            return manager.save_preset(body.model_dump())
        except (SessionError, ConfigError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.put("/api/presets/{name}")
    async def update_preset(name: str, body: PresetSpec):
        try:
            return manager.update_preset(name, body.model_dump())
        except (SessionError, ConfigError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/presets/{name}", status_code=204)
    async def delete_preset(name: str):
        try:
            manager.delete_preset(name)
        except SessionError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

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
        services: list[dict[str, Any]] = []
        names = [str(v) for v in form.getlist("svc_name")]
        protocols = [str(v) for v in form.getlist("svc_protocol")]
        ports = [str(v) for v in form.getlist("svc_port")]
        locals_ = [str(v) for v in form.getlist("svc_local")]
        allows = [str(v) for v in form.getlist("svc_allow")]
        publics = [str(v) for v in form.getlist("svc_public")]
        for index, name in enumerate(names):
            name = name.strip()
            if not name:
                continue
            try:
                port = int(ports[index]) if index < len(ports) else 0
            except ValueError:
                continue
            services.append(
                {
                    "name": name,
                    "protocol": protocols[index] if index < len(protocols) else "tcp",
                    "port": port,
                    "local_addr": locals_[index] if index < len(locals_) else "",
                    "allow": [
                        part.strip()
                        for part in (allows[index] if index < len(allows) else "").split(",")
                        if part.strip()
                    ],
                    "public": index < len(publics) and publics[index] == "1",
                }
            )
        try:
            await manager.open(
                profile_name,
                ttl_minutes=ttl,
                services=services or None,
            )
            return RedirectResponse("/?msg=opening", status_code=303)
        except (SessionError, ValueError, ConfigError) as exc:
            return RedirectResponse(
                "/?msg=" + html.escape(str(exc)), status_code=303
            )

    @app.post("/admin/presets")
    async def admin_presets(request: Request):
        form = await request.form()
        original = str(form.get("original_name") or "").strip()
        try:
            services = json.loads(str(form.get("preset_services_json") or "[]"))
            if not isinstance(services, list):
                raise ValueError("services must be a JSON array")
            data = {
                "name": str(form.get("preset_name") or "").strip(),
                "host": str(form.get("preset_host") or "").strip(),
                "ttlMinutes": int(form.get("preset_ttl") or 0),
                "services": services,
            }
            if original:
                manager.update_preset(original, data)
            else:
                manager.save_preset(data)
            return RedirectResponse("/?msg=preset-saved", status_code=303)
        except (SessionError, ConfigError, ValueError, json.JSONDecodeError) as exc:
            return RedirectResponse(
                "/?msg=" + html.escape(f"preset: {exc}"), status_code=303
            )

    @app.post("/admin/presets/{name}/delete")
    async def admin_preset_delete(name: str):
        try:
            manager.delete_preset(name)
            return RedirectResponse("/?msg=preset-deleted", status_code=303)
        except SessionError as exc:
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
    refresh = 5 if any(s["state"] in ("queued", "provisioning") for s in active) else 15

    presets = manager.list_presets()
    if not presets:
        raise RuntimeError("no presets configured")
    default_profile = presets[0]

    rows: list[str] = []
    for session in active:
        remaining = session["remainingSeconds"]
        services = session.get("services") or []
        service_text = ", ".join(
            f"{item.get('name')}:{item.get('port')}→{item.get('local_addr')}"
            for item in services
        ) or "-"
        rows.append(
            "<tr>"
            f"<td><code>{html.escape(session['profile'])}</code></td>"
            f"<td>{html.escape(session['state'])}</td>"
            f"<td>{session['progress']}%</td>"
            f"<td>{html.escape(session.get('host') or '-')}</td>"
            f"<td>{html.escape(session.get('ip') or '-')}</td>"
            f"<td class='ports'>{html.escape(service_text)}</td>"
            f"<td>{remaining // 60} 分</td>"
            f"<td>{session['estimatedCostYen']} 円</td>"
            f"<td><a href='/api/sessions/{html.escape(session['id'])}/client-config' target='_blank'>client.toml</a></td>"
            "<td><form method='post' action='/admin/close/"
            + html.escape(session["id"])
            + "'><button type='submit'>閉じる</button></form></td>"
            "</tr>"
        )
    if not rows:
        rows.append("<tr><td colspan='10' class='muted'>セッションはありません</td></tr>")

    options = "".join(
        f"<option value='{html.escape(item['name'])}'>{html.escape(item['name'])} "
        f"({html.escape(item['host'])}, {html.escape(item['source'])})</option>"
        for item in presets
    )

    default_rows: list[str] = []
    for service in default_profile["services"]:
        default_rows.append(
            "<tr>"
            f"<td><input name='svc_name' value='{html.escape(service['name'])}' pattern='[a-z0-9-]{{1,32}}'></td>"
            "<td><select name='svc_protocol'>"
            f"<option value='tcp'{' selected' if service.get('protocol') == 'tcp' else ''}>tcp</option>"
            f"<option value='udp'{' selected' if service.get('protocol') == 'udp' else ''}>udp</option>"
            "</select></td>"
            f"<td><input type='number' name='svc_port' min='1' max='65535' value='{service.get('port')}'></td>"
            f"<td><input name='svc_local' value='{html.escape(service.get('localAddr') or service.get('local_addr') or '')}'></td>"
            f"<td><input name='svc_allow' value='{html.escape(', '.join(service.get('allow') or []))}'></td>"
            "<td><select name='svc_public'>"
            f"<option value=''>no</option><option value='1'{' selected' if service.get('public') else ''}>yes</option>"
            "</select></td>"
            "<td><button type='button' class='remove' onclick='this.closest(\"tr\").remove()'>×</button></td>"
            "</tr>"
        )

    preset_rows: list[str] = []
    for item in presets:
        actions = ""
        if item["source"] == "custom":
            actions = (
                f"<button type='button' onclick=\"loadPresetForEdit('{html.escape(item['name'])}')\">編集</button> "
                f"<form method='post' action='/admin/presets/{html.escape(item['name'])}/delete' style='display:inline'>"
                "<button type='submit'>削除</button></form>"
            )
        preset_rows.append(
            "<tr>"
            f"<td><code>{html.escape(item['name'])}</code></td>"
            f"<td>{html.escape(item['host'])}</td>"
            f"<td>{item['ttlMinutes']} 分</td>"
            f"<td>{html.escape(item['source'])}</td>"
            f"<td>{len(item['services'])} 個</td>"
            f"<td>{actions}</td>"
            "</tr>"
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
body {{ font-family: system-ui, sans-serif; max-width: 1180px; margin: 2rem auto; padding: 0 1rem; }}
h1 {{ font-size: 1.4rem; margin-bottom: .3rem; }}
h2 {{ font-size: 1rem; margin-top: 1.6rem; }}
table {{ width: 100%; border-collapse: collapse; margin: 1rem 0; }}
th, td {{ text-align: left; padding: .45rem .5rem; border-bottom: 1px solid #8884; vertical-align: top; }}
th {{ font-size: .8rem; opacity: .7; font-weight: 600; }}
code {{ font-size: .9em; }}
input, select, button {{ font: inherit; }}
input[name=svc_name] {{ width: 8rem; }}
input[name=svc_local] {{ width: 13rem; }}
input[name=svc_allow] {{ width: 15rem; }}
input[name=svc_port] {{ width: 6rem; }}
td.ports {{ max-width: 24rem; font-size: .85rem; }}
.row {{ display: flex; gap: .8rem; align-items: end; flex-wrap: wrap; margin: .8rem 0; }}
button {{ padding: .4rem .8rem; cursor: pointer; }}
button.remove {{ padding: .1rem .45rem; }}
.muted {{ opacity: .6; }}
.message {{ padding: .6rem .8rem; background: #8881; border-radius: 6px; }}
.meta {{ font-size: .85rem; opacity: .7; }}
</style>
</head>
<body>
<h1>conoha-port-gate</h1>
<p class="meta">canonical: <code>{html.escape(cfg.cloudflare.canonical)}</code>
 / home IP: <code>{html.escape(manager.home_ip or 'unknown')}</code>
 / 管理ページは Tailscale または Cloudflare Access で保護</p>
<p class="meta">どのサブドメインも同じ VPS の同じ IP に届きます。実際の振り分けは <strong>公開ポート</strong> です。</p>
{msg}
<h2>セッションを開く</h2>
<form method="post" action="/admin/open">
  <div class="row">
    <label>プリセット<br><select name="profile" id="profile" onchange="loadPreset()">{options}</select></label>
    <label>TTL（分、0 = 既定）<br><input type="number" name="ttl_minutes" value="0" min="0" max="{cfg.defaults.max_ttl_minutes}"></label>
    <button type="submit">このポート構成で開く</button>
    <button type="button" onclick="addPortRow()">ポートを追加</button>
    <button type="button" onclick="loadPreset()">プリセットを読み込む</button>
  </div>
  <table class="edit">
    <thead><tr><th>service</th><th>proto</th><th>公開ポート</th><th>転送先 (host:port)</th><th>許可 CIDR</th><th>public</th><th></th></tr></thead>
    <tbody id="ports-body">{''.join(default_rows)}</tbody>
  </table>
  <p class="meta">公開ポートがそのまま外部の入口です。`server.sasnews.dev:&lt;port&gt;` で届きます。public は 0.0.0.0/0 を許可する場合に必要。CIDR が空なら自宅 IP のみ。</p>
</form>
<h2>プリセット管理</h2>
<table>
<thead><tr><th>name</th><th>host</th><th>TTL</th><th>source</th><th>ports</th><th></th></tr></thead>
<tbody>{''.join(preset_rows)}</tbody>
</table>
<details class="preset-editor">
<summary>プリセットを追加 / 編集</summary>
<form method="post" action="/admin/presets">
  <input type="hidden" name="original_name" id="preset-original" value="">
  <div class="row">
    <label>name<br><input name="preset_name" id="preset-name" pattern="[a-z0-9-]{{1,32}}" required></label>
    <label>host<br><input name="preset_host" id="preset-host" value="{html.escape(cfg.cloudflare.canonical)}" required></label>
    <label>TTL（分）<br><input type="number" name="preset_ttl" id="preset-ttl" min="1" max="1440" value="120"></label>
    <button type="submit">保存</button>
  </div>
  <label>services JSON<br>
    <textarea name="preset_services_json" id="preset-services" rows="6" style="width:100%" placeholder='[{{"name":"palworld","protocol":"udp","port":8211,"local_addr":"127.0.0.1:8211","allow":["0.0.0.0/0"],"public":true}}]'></textarea>
  </label>
  <p class="meta">config プリセットは読み取り専用。custom プリセットのみ編集・削除できます。ホストは server.sasnews.dev でも任意の CNAME でも可。</p>
</form>
</details>
<h2>セッション</h2>
<table>
<thead><tr><th>profile</th><th>state</th><th>進捗</th><th>host</th><th>IP</th><th>ports</th><th>残り</th><th>概算</th><th>client</th><th></th></tr></thead>
<tbody>{''.join(rows)}</tbody>
</table>
<p class="meta">表示は {refresh} 秒ごとに更新。VPS は TTL で自動削除されます。</p>
<script>
function addPortRow(data) {{
  const body = document.getElementById('ports-body');
  const tr = document.createElement('tr');
  tr.innerHTML = `
    <td><input name="svc_name" pattern="[a-z0-9-]{{1,32}}" value="${{data?.name || ''}}"></td>
    <td><select name="svc_protocol"><option value="tcp">tcp</option><option value="udp"${{data?.protocol === 'udp' ? ' selected' : ''}}>udp</option></select></td>
    <td><input type="number" name="svc_port" min="1" max="65535" value="${{data?.port || ''}}"></td>
    <td><input name="svc_local" value="${{data?.localAddr || data?.local_addr || ''}}"></td>
    <td><input name="svc_allow" value="${{(data?.allow || []).join(', ')}}"></td>
    <td><select name="svc_public"><option value="">no</option><option value="1"${{data?.public ? ' selected' : ''}}>yes</option></select></td>
    <td><button type="button" class="remove" onclick="this.closest('tr').remove()">×</button></td>`;
  body.appendChild(tr);
}}
async function loadPresetForEdit(name) {{
  try {{
    const resp = await fetch('/api/presets');
    const data = await resp.json();
    const item = (data.presets || []).find(p => p.name === name);
    if (!item) return;
    document.getElementById('preset-original').value = item.name;
    document.getElementById('preset-name').value = item.name;
    document.getElementById('preset-host').value = item.host;
    document.getElementById('preset-ttl').value = item.ttlMinutes;
    const services = (item.services || []).map(s => ({{
      name: s.name, protocol: s.protocol, port: s.port,
      local_addr: s.localAddr || s.local_addr, allow: s.allow, public: s.public
    }}));
    document.getElementById('preset-services').value = JSON.stringify(services, null, 2);
    document.querySelector('details.preset-editor').open = true;
  }} catch (e) {{ console.error(e); }}
}}
async function loadPreset() {{
  const name = document.getElementById('profile').value;
  try {{
    const resp = await fetch('/api/profiles');
    const data = await resp.json();
    const services = data.profiles[name]?.services || [];
    document.getElementById('ports-body').innerHTML = '';
    services.forEach(addPortRow);
  }} catch (e) {{ console.error(e); }}
}}
</script>
</body>
</html>"""
