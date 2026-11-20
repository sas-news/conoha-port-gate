"""Local HTTP API and admin page."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlencode

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from pydantic import BaseModel

from . import cloudinit, ui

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

    # ---------------------------------------------------------------- admin UI
    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request):
        return HTMLResponse(ui.dashboard(cfg, manager, request.query_params.get("msg", "")))

    @app.get("/new", response_class=HTMLResponse)
    async def new_session_page(request: Request):
        return HTMLResponse(
            ui.new_session(
                cfg,
                manager,
                selected=request.query_params.get("preset", ""),
                ttl=int(request.query_params.get("ttl") or 0),
                message=request.query_params.get("msg", ""),
                message_tone=request.query_params.get("tone", "ok"),
            )
        )

    @app.post("/new")
    async def new_session_post(request: Request):
        form = await request.form()
        profile = str(form.get("profile") or "")
        try:
            ttl = int(form.get("ttl_minutes") or 0) or None
            services = ui.parse_services(form)
            session = await manager.open(
                profile,
                ttl_minutes=ttl,
                services=services or None,
            )
            return RedirectResponse(f"/sessions/{session['id']}", status_code=303)
        except (SessionError, ConfigError, ValueError) as exc:
            return RedirectResponse(
                "/new?" + urlencode({"preset": profile, "msg": str(exc), "tone": "err"}),
                status_code=303,
            )

    @app.get("/presets", response_class=HTMLResponse)
    async def presets_page(request: Request):
        return HTMLResponse(
            ui.presets_page(
                cfg,
                manager,
                edit_name=request.query_params.get("edit", ""),
                message=request.query_params.get("msg", ""),
                message_tone=request.query_params.get("tone", "ok"),
            )
        )

    @app.post("/presets/save")
    async def save_preset(request: Request):
        form = await request.form()
        original = str(form.get("original_name") or "").strip()
        data = {
            "name": str(form.get("name") or "").strip(),
            "host": str(form.get("host") or "").strip(),
            "ttlMinutes": int(form.get("ttl_minutes") or 0),
            "services": ui.parse_services(form),
        }
        try:
            if original:
                manager.update_preset(original, data)
            else:
                manager.save_preset(data)
            return RedirectResponse("/presets?msg=保存しました", status_code=303)
        except (SessionError, ConfigError, ValueError) as exc:
            return RedirectResponse(
                "/presets?" + urlencode({"edit": original, "msg": str(exc), "tone": "err"}),
                status_code=303,
            )

    @app.post("/presets/{name}/delete")
    async def delete_preset(name: str):
        try:
            manager.delete_preset(name)
            return RedirectResponse("/presets?msg=削除しました", status_code=303)
        except SessionError as exc:
            return RedirectResponse(
                "/presets?" + urlencode({"msg": str(exc), "tone": "err"}),
                status_code=303,
            )

    @app.get("/sessions/{session_id}", response_class=HTMLResponse)
    async def session_page(session_id: str):
        try:
            page = ui.session_detail(cfg, manager, session_id)
        except SessionNotFound:
            return RedirectResponse("/", status_code=303)
        if page is None:
            return RedirectResponse("/", status_code=303)
        return HTMLResponse(page)

    @app.post("/sessions/{session_id}/close")
    async def session_close(session_id: str):
        try:
            await manager.close(session_id)
        except SessionError:
            pass
        return RedirectResponse("/", status_code=303)

    @app.post("/admin/open")
    async def admin_open_legacy():
        return RedirectResponse("/new", status_code=303)

    @app.post("/admin/close/{session_id}")
    async def admin_close_legacy(session_id: str):
        return RedirectResponse(f"/sessions/{session_id}/close", status_code=307)

    return app
