"""Local HTTP API and admin page."""

from __future__ import annotations

import html
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Form, Header, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel

from .cloudflare import CloudflareDNS, CloudflareError
from .conoha import ConoHaClient, ConoHaError
from .config import Config
from .sessions import (
    Conflict,
    SessionError,
    SessionManager,
    SessionNotFound,
)
from .store import Store

log = logging.getLogger("conoha_port_gate.api")


class OpenRequest(BaseModel):
    profile: str
    ttl_minutes: int | None = None
    client_ip: str | None = None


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
        session = await manager.open(
            body.profile,
            ttl_minutes=body.ttl_minutes,
            client_ip=body.client_ip,
            idempotency_key=idempotency_key,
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

    @app.delete("/api/sessions/{session_id}", status_code=202)
    async def close_session(session_id: str):
        session = await manager.close(session_id)
        return manager.public(session)

    @app.post("/api/reap")
    async def reap():
        return await manager.reap_orphans()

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
    async def admin_open(profile: str = Form(...), ttl_minutes: int = Form(0)):
        ttl = ttl_minutes or None
        try:
            await manager.open(profile, ttl_minutes=ttl)
            return RedirectResponse("/?msg=opening", status_code=303)
        except (SessionError, ValueError) as exc:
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
    active = [s for s in sessions if s["state"] in ("queued", "provisioning", "active", "closing")]
    refresh = 5 if any(s["state"] in ("queued", "provisioning") for s in active) else 15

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
            "<td><form method='post' action='/admin/close/"
            + html.escape(session["id"])
            + "'><button type='submit'>閉じる</button></form></td>"
            "</tr>"
        )
    if not rows:
        rows.append("<tr><td colspan='9' class='muted'>セッションはありません</td></tr>")

    options = "".join(
        f"<option value='{html.escape(name)}'>{html.escape(name)} "
        f"({profile.ttl_minutes} 分)</option>"
        for name, profile in sorted(cfg.profiles.items())
    )
    msg = (
        f"<p class='message'>{html.escape(message)}</p>" if message else ""
    )
    return f"""<!doctype html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="{refresh}">
<title>PortGate</title>
<style>
:root {{ color-scheme: light dark; }}
body {{ font-family: system-ui, sans-serif; max-width: 960px; margin: 2rem auto; padding: 0 1rem; }}
h1 {{ font-size: 1.4rem; }}
table {{ width: 100%; border-collapse: collapse; margin: 1rem 0; }}
th, td {{ text-align: left; padding: .45rem .5rem; border-bottom: 1px solid #8884; }}
th {{ font-size: .8rem; opacity: .7; font-weight: 600; }}
code {{ font-size: .9em; }}
form.open {{ display: flex; gap: .5rem; align-items: end; flex-wrap: wrap; }}
button {{ padding: .4rem .8rem; cursor: pointer; }}
.muted {{ opacity: .6; }}
.message {{ padding: .6rem .8rem; background: #8881; border-radius: 6px; }}
.meta {{ font-size: .85rem; opacity: .7; }}
</style>
</head>
<body>
<h1>PortGate</h1>
<p class="meta">canonical: <code>{html.escape(cfg.cloudflare.canonical)}</code>
 / home IP: <code>{html.escape(manager.home_ip or 'unknown')}</code>
 / 管理ページは Cloudflare Access で保護</p>
{msg}
<form class="open" method="post" action="/admin/open">
  <label>プロファイル<br><select name="profile">{options}</select></label>
  <label>TTL（分、0 = 既定）<br><input type="number" name="ttl_minutes" value="0" min="0" max="{cfg.defaults.max_ttl_minutes}"></label>
  <button type="submit">開く</button>
</form>
<table>
<thead><tr><th>profile</th><th>state</th><th>step</th><th>進捗</th><th>host</th><th>IP</th><th>残り</th><th>概算</th><th></th></tr></thead>
<tbody>{''.join(rows)}</tbody>
</table>
<p class="meta">表示は {refresh} 秒ごとに更新。API は localhost のみ。VPS は TTL で自動削除されます。</p>
</body>
</html>"""
