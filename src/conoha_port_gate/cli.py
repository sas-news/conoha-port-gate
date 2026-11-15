"""Command line interface."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import httpx
import uvicorn

from . import cloudinit
from .config import Config, ConfigError, load_config
from .rules import build_ingress_rules
from .sessions import SessionError
from .store import Store


def _resolve_config(value: str | None) -> Path:
    """Resolve config path from --config, env, or common locations."""
    if value:
        return Path(value).expanduser()
    env = os.environ.get("CONOHA_PORT_GATE_CONFIG")
    if env:
        return Path(env).expanduser()
    candidates = (
        Path("config.yaml"),
        Path.home() / ".config" / "conoha-port-gate" / "config.yaml",
        Path("/etc/conoha-port-gate/config.yaml"),
    )
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return Path("config.yaml")



def _load_env_file() -> None:
    """Load ~/.config/conoha-port-gate/env (or $CONOHA_PORT_GATE_ENV)."""
    override = os.environ.get("CONOHA_PORT_GATE_ENV")
    path = Path(override).expanduser() if override else Path.home() / ".config" / "conoha-port-gate" / "env"
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            os.environ.setdefault(key, value)


def _base_url(cfg: Config) -> str:
    host = cfg.server.bind
    if host in ("0.0.0.0", "::"):
        host = "127.0.0.1"
    return f"http://{host}:{cfg.server.port}"


def _request(
    cfg: Config, method: str, path: str, *, json_body: dict[str, Any] | None = None
) -> Any:
    url = _base_url(cfg) + path
    try:
        with httpx.Client(timeout=30) as client:
            resp = client.request(method, url, json=json_body)
    except httpx.HTTPError as exc:
        raise SystemExit(
            f"PortGate API に接続できません ({url})。`conoha-port-gate serve` を起動してください: {exc}"
        ) from exc
    if resp.status_code >= 400:
        try:
            detail = resp.json().get("error")
        except ValueError:
            detail = resp.text
        raise SystemExit(f"API error {resp.status_code}: {detail}")
    if resp.status_code == 204 or not resp.content:
        return {}
    return resp.json()


def _print_session(session: dict[str, Any]) -> None:
    print(f"id       : {session['id']}")
    print(f"profile  : {session['profile']}")
    print(f"state    : {session['state']} ({session['step']} {session['progress']}%)")
    print(f"host     : {session.get('host') or '-'}")
    print(f"ip       : {session.get('ip') or '-'}")
    print(f"expires  : {session['expiresAt']} (残り {session['remainingSeconds']//60} 分)")
    print(f"cost     : 約 {session['estimatedCostYen']} 円")
    if session.get("error"):
        print(f"error    : {session['error']}")


def cmd_serve(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    from .api import create_app

    app = create_app(cfg, args.db)
    uvicorn.run(app, host=cfg.server.bind, port=cfg.server.port, log_level="info")
    return 0


def cmd_up(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    overrides: dict[str, dict[str, Any]] = {}
    for spec in args.port or []:
        name, _, value = spec.partition("=")
        overrides.setdefault(name, {})["port"] = int(value)
    for spec in args.local or []:
        name, _, value = spec.partition("=")
        overrides.setdefault(name, {})["local_addr"] = value
    for spec in args.allow or []:
        name, _, value = spec.partition("=")
        overrides.setdefault(name, {})["allow"] = [
            item.strip() for item in value.split(",") if item.strip()
        ]
    for spec in args.add or []:
        name, _, value = spec.partition("=")
        host, _, port_text = value.rpartition(":")
        if not host or not port_text.isdigit():
            raise SystemExit(f"--add must be SERVICE=HOST:PORT: {spec!r}")
        overrides.setdefault(name, {}).update(
            {"local_addr": value, "port": int(port_text)}
        )
    for spec in args.add_proto or []:
        name, _, value = spec.partition("=")
        overrides.setdefault(name, {})["protocol"] = value
    for spec in args.public or []:
        overrides.setdefault(spec, {})["public"] = True
    body: dict[str, Any] = {
        "profile": args.profile,
        "ttl_minutes": args.ttl,
    }
    if overrides:
        body["overrides"] = [
            {"name": name, **values} for name, values in overrides.items()
        ]
    if args.services_file:
        body["services"] = json.loads(Path(args.services_file).read_text())
    if args.services_json:
        body["services"] = json.loads(args.services_json)
    session = _request(cfg, "POST", "/api/sessions", json_body=body)
    if args.json:
        print(json.dumps(session, ensure_ascii=False, indent=2))
        return 0
    print(f"起動中: {session['id']} ({session['profile']})")
    if not args.wait:
        return 0
    deadline = time.monotonic() + args.timeout
    while time.monotonic() < deadline:
        time.sleep(3)
        session = _request(cfg, "GET", f"/api/sessions/{session['id']}")
        print(f"  {session['state']} {session['step']} {session['progress']}%")
        if session["state"] == "active":
            _print_session(session)
            return 0
        if session["state"] in ("failed", "closed"):
            _print_session(session)
            return 1
    print("タイムアウト。`conoha-port-gate status` で確認してください。")
    return 1


def cmd_down(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    if args.id:
        session = _request(cfg, "DELETE", f"/api/sessions/{args.id}")
        print(f"closing: {session['id']}")
        return 0
    data = _request(cfg, "GET", "/api/sessions")
    active = [
        s
        for s in data.get("sessions", [])
        if s["state"] in ("queued", "provisioning", "active")
    ]
    if not active:
        print("開いているセッションはありません。")
        return 0
    for session in active:
        _request(cfg, "DELETE", f"/api/sessions/{session['id']}")
        print(f"closing: {session['id']} ({session['profile']})")
    return 0


def cmd_presets(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    data = _request(cfg, "GET", "/api/presets")
    print(json.dumps(data.get("presets", []), ensure_ascii=False, indent=2))
    return 0


def cmd_preset_save(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    services = json.loads(Path(args.services_file).read_text()) if args.services_file else json.loads(args.services_json or "[]")
    data = {
        "name": args.name,
        "host": args.host,
        "ttl_minutes": args.ttl,
        "services": services,
    }
    _request(cfg, "POST", "/api/presets", json_body=data)
    print(f"saved preset: {args.name}")
    return 0


def cmd_preset_delete(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    _request(cfg, "DELETE", f"/api/presets/{args.name}")
    print(f"deleted preset: {args.name}")
    return 0


def cmd_preset_rename(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    data = _request(cfg, "GET", "/api/presets")
    item = next((p for p in data.get("presets", []) if p["name"] == args.old), None)
    if item is None:
        raise SystemExit(f"preset not found: {args.old}")
    item["name"] = args.new
    item["ttl_minutes"] = item.pop("ttlMinutes", 120)
    item["services"] = [
        {
            "name": service["name"],
            "protocol": service["protocol"],
            "port": service["port"],
            "local_addr": service.get("localAddr") or service.get("local_addr"),
            "allow": service.get("allow") or [],
            "public": bool(service.get("public")),
        }
        for service in item.get("services", [])
    ]
    _request(cfg, "PUT", f"/api/presets/{args.old}", json_body=item)
    print(f"renamed preset: {args.old} -> {args.new}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    data = _request(cfg, "GET", "/api/sessions")
    sessions = data.get("sessions", [])
    if args.json:
        print(json.dumps(sessions, ensure_ascii=False, indent=2))
        return 0
    if not sessions:
        print("セッションはありません。")
        return 0
    for session in sessions:
        _print_session(session)
        print()
    return 0


def cmd_reap(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    result = _request(cfg, "POST", "/api/reap")
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_config_check(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    print(f"config: {cfg.path}")
    print(f"region: {cfg.conoha.region}")
    print(f"canonical: {cfg.cloudflare.canonical}")
    for name, profile in sorted(cfg.profiles.items()):
        print(
            f"  {name}: host={profile.host} ttl={profile.ttl_minutes}m "
            f"services={[f'{s.protocol}/{s.port}' for s in profile.services]}"
        )
    print("OK")
    return 0


def cmd_cloud_init(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    profile = cfg.profiles.get(args.profile)
    if profile is None:
        raise SystemExit(f"unknown profile: {args.profile}")
    home_ip = args.home_ip or cfg.defaults.home_ip
    if not home_ip:
        raise SystemExit("--home-ip か defaults.home_ip が必要です")
    rules = build_ingress_rules(cfg, profile, home_ip)
    print(cloudinit.render_user_data(cfg, profile, home_ip, rules))
    return 0


def cmd_client_config(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    if args.session:
        url = _base_url(cfg) + f"/api/sessions/{args.session}/client-config"
        try:
            with httpx.Client(timeout=30) as client:
                resp = client.get(url)
        except httpx.HTTPError as exc:
            raise SystemExit(f"API error: {exc}") from exc
        if resp.status_code >= 400:
            raise SystemExit(f"API error {resp.status_code}: {resp.text}")
        print(resp.text, end="")
        return 0
    profile = cfg.profiles.get(args.profile)
    if profile is None:
        raise SystemExit(f"unknown profile: {args.profile}")
    print(
        cloudinit.render_client_toml(
            cfg,
            profile.services,
            f"{profile.host}:{cfg.rathole.control_port}",
        )
    )
    return 0


def cmd_init_db(args: argparse.Namespace) -> int:
    Store(args.db).close()
    print(f"initialized {args.db}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cpg", description="On-demand ConoHa relay")
    parser.add_argument(
        "--config",
        default=None,
        help="config file (default: $CONOHA_PORT_GATE_CONFIG, ./config.yaml, ~/.config/conoha-port-gate/config.yaml, /etc/conoha-port-gate/config.yaml)",
    )
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", default=argparse.SUPPRESS, help="config file")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("serve", help="start API and admin page", parents=[common])
    p.add_argument("--db", default="conoha_port_gate.db")
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("up", parents=[common], help="open a session")
    p.add_argument("profile")
    p.add_argument("--ttl", type=int, default=0, help="minutes")
    p.add_argument("--wait", action="store_true")
    p.add_argument("--timeout", type=int, default=300)
    p.add_argument("--json", action="store_true")
    p.add_argument(
        "--port",
        action="append",
        metavar="SERVICE=PORT",
        help="公開ポートを上書き（例: minecraft=25566）",
    )
    p.add_argument(
        "--local",
        action="append",
        metavar="SERVICE=HOST:PORT",
        help="転送先を上書き（例: minecraft=127.0.0.1:25570）",
    )
    p.add_argument(
        "--allow",
        action="append",
        metavar="SERVICE=CIDR[,CIDR]",
        help="許可 CIDR を上書き（例: minecraft=203.0.113.0/24）",
    )
    p.add_argument(
        "--add",
        action="append",
        metavar="SERVICE=HOST:PORT",
        help="新しいサービスを追加（例: voice=127.0.0.1:2456）",
    )
    p.add_argument(
        "--add-proto",
        action="append",
        metavar="SERVICE=tcp|udp",
        help="追加サービスのプロトコル（既定 tcp）",
    )
    p.add_argument(
        "--public",
        action="append",
        metavar="SERVICE",
        help="0.0.0.0/0 を許可するサービス（--allow と併用）",
    )
    p.add_argument("--services-file", help="サービス定義 JSON ファイル（プリセットを置き換え）")
    p.add_argument("--services-json", help="サービス定義 JSON 文字列（プリセットを置き換え）")
    p.set_defaults(func=cmd_up)

    p = sub.add_parser("down", parents=[common], help="close session(s)")
    p.add_argument("id", nargs="?")
    p.set_defaults(func=cmd_down)

    p = sub.add_parser("presets", parents=[common], help="list presets")
    p.set_defaults(func=cmd_presets)

    p = sub.add_parser("preset-save", parents=[common], help="create/update a custom preset")
    p.add_argument("name")
    p.add_argument("--host", required=True)
    p.add_argument("--ttl", type=int, default=120)
    p.add_argument("--services-file")
    p.add_argument("--services-json")
    p.set_defaults(func=cmd_preset_save)

    p = sub.add_parser("preset-delete", parents=[common], help="delete a custom preset")
    p.add_argument("name")
    p.set_defaults(func=cmd_preset_delete)

    p = sub.add_parser("preset-rename", parents=[common], help="rename a custom preset")
    p.add_argument("old")
    p.add_argument("new")
    p.set_defaults(func=cmd_preset_rename)

    p = sub.add_parser("status", parents=[common], help="show sessions")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("reap", parents=[common], help="delete expired/orphan resources")
    p.set_defaults(func=cmd_reap)

    p = sub.add_parser("config-check", parents=[common], help="validate config")
    p.set_defaults(func=cmd_config_check)

    p = sub.add_parser("cloud-init", parents=[common], help="render cloud-init for a profile")
    p.add_argument("profile")
    p.add_argument("--home-ip")
    p.set_defaults(func=cmd_cloud_init)

    p = sub.add_parser("client-config", parents=[common], help="render rathole client config")
    p.add_argument("profile", nargs="?")
    p.add_argument("--session", help="active session ID (include ad-hoc services)")
    p.set_defaults(func=cmd_client_config)

    p = sub.add_parser("init-db", parents=[common], help="initialize sqlite database")
    p.add_argument("--db", default="conoha_port_gate.db")
    p.set_defaults(func=cmd_init_db)
    return parser


def main(argv: list[str] | None = None) -> int:
    _load_env_file()
    parser = build_parser()
    args = parser.parse_args(argv)
    args.config = _resolve_config(getattr(args, "config", None))
    try:
        return int(args.func(args))
    except (ConfigError, SessionError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
