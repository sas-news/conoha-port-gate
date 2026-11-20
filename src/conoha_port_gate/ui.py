"""Server-rendered admin UI.

The UI is deliberately task-oriented: dashboard, new session, presets and
session detail. Ports are the primary object; presets are reusable port sets.
"""

from __future__ import annotations

import html
from types import SimpleNamespace
from typing import Any

from . import cloudinit
from .config import Config
from .sessions import SessionManager

CSS = """
:root{
  --bg:#f6f7fb; --panel:#fff; --text:#172033; --muted:#687386;
  --line:#dfe3eb; --accent:#2f6fed; --accent-2:#1f56c9;
  --ok:#147d55; --warn:#9a5b00; --danger:#b42318;
  --code:#f1f3f7;
}
@media (prefers-color-scheme: dark){
  :root{--bg:#0e1117;--panel:#151a23;--text:#e7ebf3;--muted:#9aa6b8;
        --line:#28303d;--accent:#6b9bff;--accent-2:#4f83f1;
        --ok:#4ed6a7;--warn:#f0b35a;--danger:#ff7b72;--code:#0b0f15;}
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);
  font:15px/1.55 system-ui,-apple-system,"Segoe UI",sans-serif}
a{color:var(--accent);text-decoration:none}
a:hover{text-decoration:underline}
.wrap{max-width:1120px;margin:0 auto;padding:18px 16px 64px}
header.top{display:flex;align-items:center;gap:14px;flex-wrap:wrap;
  padding:14px 0;border-bottom:1px solid var(--line);margin-bottom:22px}
.brand{font-weight:700;font-size:1.1rem;margin-right:auto}
nav{display:flex;gap:6px;flex-wrap:wrap}
nav a{padding:7px 12px;border-radius:8px;color:var(--muted);font-weight:600}
nav a.active{background:var(--panel);color:var(--text);box-shadow:0 0 0 1px var(--line)}
h1{font-size:1.45rem;margin:0 0 6px}
h2{font-size:1.05rem;margin:24px 0 10px}
p.lede{color:var(--muted);margin:0 0 18px}
.grid{display:grid;gap:14px;grid-template-columns:repeat(auto-fit,minmax(220px,1fr))}
.card{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:16px}
.stat{font-size:1.6rem;font-weight:700}
.muted{color:var(--muted)}
.small{font-size:.85rem}
.badge{display:inline-block;padding:2px 8px;border-radius:999px;
  font-size:.78rem;font-weight:700;border:1px solid var(--line)}
.badge.active{color:var(--ok)}
.badge.provisioning,.badge.queued{color:var(--warn)}
.badge.failed,.badge.closing{color:var(--danger)}
.badge.config{color:var(--muted)}
.badge.custom{color:var(--accent)}
.btn{display:inline-flex;align-items:center;gap:6px;padding:9px 14px;
  border-radius:9px;border:1px solid var(--line);background:var(--panel);
  color:var(--text);font:inherit;font-weight:650;cursor:pointer}
.btn.primary{background:var(--accent);border-color:var(--accent);color:#fff}
.btn.primary:hover{background:var(--accent-2)}
.btn.danger{color:var(--danger)}
.btn.small{padding:5px 9px;font-size:.85rem}
table{width:100%;border-collapse:collapse;background:var(--panel);
  border:1px solid var(--line);border-radius:12px;overflow:hidden}
th,td{text-align:left;padding:10px 12px;border-bottom:1px solid var(--line);vertical-align:top}
tr:last-child td{border-bottom:0}
th{font-size:.78rem;text-transform:uppercase;letter-spacing:.03em;color:var(--muted)}
.table-wrap{overflow-x:auto}
input,select,textarea{font:inherit;color:var(--text);background:var(--bg);
  border:1px solid var(--line);border-radius:8px;padding:8px 10px;width:100%}
input[type=checkbox]{width:auto}
label{display:block;font-size:.85rem;font-weight:650;color:var(--muted)}
.row{display:flex;gap:12px;align-items:end;flex-wrap:wrap;margin:12px 0}
.row > label{flex:1 1 180px}
.ports input[name=svc_name]{min-width:130px}
.ports input[name=svc_local]{min-width:180px}
.ports input[name=svc_allow]{min-width:190px}
.ports input[name=svc_port]{min-width:90px}
.ports td{padding:8px}
.msg{padding:11px 13px;border-radius:10px;background:var(--panel);
  border:1px solid var(--line);margin:0 0 16px}
.msg.ok{border-color:var(--ok);color:var(--ok)}
.msg.err{border-color:var(--danger);color:var(--danger)}
.empty{padding:30px;text-align:center;color:var(--muted);background:var(--panel);
  border:1px dashed var(--line);border-radius:12px}
pre{background:var(--code);border:1px solid var(--line);border-radius:10px;
  padding:14px;overflow:auto;font-size:.86rem;line-height:1.45}
.split{display:grid;gap:18px;grid-template-columns:1.6fr 1fr}
@media (max-width:820px){.split{grid-template-columns:1fr}}
.actions{display:flex;gap:6px;flex-wrap:wrap}
hr{border:0;border-top:1px solid var(--line);margin:22px 0}
"""

JS_COMMON = """
function addPortRow(){
  const body=document.getElementById('ports-body');
  if(!body) return;
  const tr=document.createElement('tr');
  tr.innerHTML=`<td><input name="svc_name" pattern="[a-z0-9-]{1,32}" placeholder="palworld"></td>
<td><select name="svc_protocol"><option value="tcp">tcp</option><option value="udp">udp</option></select></td>
<td><input type="number" name="svc_port" min="1" max="65535" placeholder="8211"></td>
<td><input name="svc_local" placeholder="127.0.0.1:8211"></td>
<td><input name="svc_allow" placeholder="0.0.0.0/0 または空"></td>
<td><select name="svc_public"><option value="">no</option><option value="1">yes</option></select></td>
<td><button type="button" class="btn small danger" onclick="this.closest('tr').remove()">×</button></td>`;
  body.appendChild(tr);
}
function copyClient(){
  const pre=document.getElementById('client-config');
  if(!pre) return;
  navigator.clipboard.writeText(pre.textContent).then(()=>{
    const b=document.getElementById('copy-btn');
    if(b){b.textContent='コピーしました';setTimeout(()=>b.textContent='client.toml をコピー',1500);}
  });
}
"""


def esc(value: Any) -> str:
    return html.escape("" if value is None else str(value))


def _service_value(service: dict[str, Any], key: str, default: Any = "") -> Any:
    if key in service:
        return service[key]
    if key == "localAddr":
        return service.get("local_addr", default)
    return default


def service_rows(services: list[dict[str, Any]] | None) -> str:
    rows: list[str] = []
    for service in services or []:
        rows.append(
            "<tr>"
            f"<td><input name='svc_name' pattern='[a-z0-9-]{{1,32}}' value='{esc(_service_value(service, 'name'))}'></td>"
            "<td><select name='svc_protocol'>"
            f"<option value='tcp'{' selected' if _service_value(service, 'protocol') == 'tcp' else ''}>tcp</option>"
            f"<option value='udp'{' selected' if _service_value(service, 'protocol') == 'udp' else ''}>udp</option>"
            "</select></td>"
            f"<td><input type='number' name='svc_port' min='1' max='65535' value='{esc(_service_value(service, 'port'))}'></td>"
            f"<td><input name='svc_local' value='{esc(_service_value(service, 'localAddr'))}'></td>"
            f"<td><input name='svc_allow' value='{esc(', '.join(_service_value(service, 'allow', []) or []))}'></td>"
            "<td><select name='svc_public'>"
            f"<option value=''>no</option><option value='1'{' selected' if _service_value(service, 'public') else ''}>yes</option>"
            "</select></td>"
            "<td><button type='button' class='btn small danger' onclick='this.closest(\"tr\").remove()'>×</button></td>"
            "</tr>"
        )
    return "".join(rows)


def parse_services(form: Any) -> list[dict[str, Any]]:
    names = [str(value) for value in form.getlist("svc_name")]
    protocols = [str(value) for value in form.getlist("svc_protocol")]
    ports = [str(value) for value in form.getlist("svc_port")]
    locals_ = [str(value) for value in form.getlist("svc_local")]
    allows = [str(value) for value in form.getlist("svc_allow")]
    publics = [str(value) for value in form.getlist("svc_public")]
    services: list[dict[str, Any]] = []
    for index, name in enumerate(names):
        name = name.strip()
        if not name:
            continue
        try:
            port = int(ports[index]) if index < len(ports) else 0
        except ValueError:
            port = 0
        services.append(
            {
                "name": name,
                "protocol": protocols[index] if index < len(protocols) else "tcp",
                "port": port,
                "local_addr": locals_[index] if index < len(locals_) else "",
                "allow": [
                    item.strip()
                    for item in (allows[index] if index < len(allows) else "").split(",")
                    if item.strip()
                ],
                "public": index < len(publics) and publics[index] == "1",
            }
        )
    return services


def _page(
    title: str,
    active: str,
    body: str,
    *,
    message: str = "",
    message_tone: str = "ok",
    refresh: int | None = None,
) -> str:
    meta_refresh = (
        f'<meta http-equiv="refresh" content="{refresh}">' if refresh else ""
    )
    # message_tone can arrive from a query parameter; whitelist it so it can
    # never inject attributes into the page.
    tone = message_tone if message_tone in ("ok", "err") else "ok"
    msg = (
        f"<div class='msg {tone}'>{esc(message)}</div>" if message else ""
    )
    nav = "".join(
        f"<a href='{href}' class='{ 'active' if key == active else '' }'>{label}</a>"
        for key, href, label in (
            ("dashboard", "/", "ダッシュボード"),
            ("new", "/new", "新規セッション"),
            ("presets", "/presets", "プリセット"),
        )
    )
    return f"""<!doctype html>
<html lang="ja">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
{meta_refresh}
<title>{esc(title)} · conoha-port-gate</title>
<style>{CSS}</style>
</head>
<body>
<div class="wrap">
<header class="top">
  <div class="brand">conoha-port-gate</div>
  <nav>{nav}</nav>
</header>
{msg}
<h1>{esc(title)}</h1>
{body}
</div>
<script>{JS_COMMON}</script>
</body>
</html>"""


def dashboard(cfg: Config, manager: SessionManager, message: str = "") -> str:
    sessions = [
        session
        for session in manager.list()
        if session["state"] in ("queued", "provisioning", "active", "closing")
    ]
    presets = manager.list_presets()
    cards = "".join(
        f"<div class='card'><div class='muted small'>{esc(item['name'])}</div>"
        f"<div class='stat'>{item['ttlMinutes']} 分</div>"
        f"<div class='muted small'>{esc(item['host'])} · {len(item['services'])} ports</div></div>"
        for item in presets[:3]
    )
    rows: list[str] = []
    for session in sessions:
        services = session.get("services") or []
        ports = ", ".join(f"{item.get('port')}/{item.get('protocol')}" for item in services)
        rows.append(
            "<tr>"
            f"<td><a href='/sessions/{esc(session['id'])}'><code>{esc(session['id'][:8])}</code></a></td>"
            f"<td>{esc(session['state'])}</td>"
            f"<td>{esc(session.get('host') or '-')}<br><span class='muted small'>{esc(session.get('ip') or '-')}</span></td>"
            f"<td>{esc(ports or '-')}</td>"
            f"<td>{session['remainingSeconds'] // 60} 分</td>"
            f"<td>{session['estimatedCostYen']} 円</td>"
            f"<td><div class='actions'><a class='btn small' href='/sessions/{esc(session['id'])}'>詳細</a>"
            f"<form method='post' action='/sessions/{esc(session['id'])}/close' onsubmit=\"return confirm('閉じますか？')\">"
            "<button class='btn small danger' type='submit'>閉じる</button></form></div></td>"
            "</tr>"
        )
    table = (
        "<div class='table-wrap'><table><thead><tr><th>ID</th><th>状態</th><th>接続先</th>"
        "<th>公開ポート</th><th>残り</th><th>概算</th><th></th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table></div>"
        if rows
        else "<div class='empty'>セッションはありません。まず「新規セッション」から開いてください。</div>"
    )
    body = f"""
<p class="lede">一時 VPS を開き、<code>{esc(cfg.cloudflare.canonical)}:&lt;port&gt;</code> で自宅サービスへ転送します。</p>
<div class="actions" style="margin-bottom:18px">
  <a class="btn primary" href="/new">新規セッション</a>
  <a class="btn" href="/presets">プリセット管理</a>
</div>
<div class="grid">
  <div class="card"><div class="muted small">稼働中</div><div class="stat">{len(sessions)}</div></div>
  <div class="card"><div class="muted small">プリセット</div><div class="stat">{len(presets)}</div></div>
  <div class="card"><div class="muted small">canonical</div><div style="font-weight:650;margin-top:6px">{esc(cfg.cloudflare.canonical)}</div></div>
</div>
<h2>稼働中のセッション</h2>
{table}
<h2>プリセット</h2>
<div class="grid">{cards or "<div class='empty'>プリセットがありません</div>"}</div>
<p class="small muted">待機中は DNS が <code>{esc(cfg.cloudflare.placeholder_ip)}</code> に戻ります。この画面は 15 秒ごとに更新されます。</p>
"""
    return _page("ダッシュボード", "dashboard", body, message=message, refresh=15)


def new_session(
    cfg: Config,
    manager: SessionManager,
    *,
    selected: str = "",
    ttl: int = 0,
    services: list[dict[str, Any]] | None = None,
    message: str = "",
    message_tone: str = "ok",
) -> str:
    presets = manager.list_presets()
    if not presets:
        return _page("新規セッション", "new", "<div class='empty'>プリセットがありません</div>")
    names = {item["name"] for item in presets}
    if selected not in names:
        selected = presets[0]["name"]
    chosen = next(item for item in presets if item["name"] == selected)
    rows = services if services is not None else chosen["services"]
    ttl_value = ttl or chosen["ttlMinutes"]
    options = "".join(
        f"<option value='{esc(item['name'])}'{' selected' if item['name'] == selected else ''}>"
        f"{esc(item['name'])} — {esc(item['host'])} ({esc(item['source'])})</option>"
        for item in presets
    )
    body = f"""
<p class="lede">公開ポートが外部の入口です。サブドメインではなく、<code>host:port</code> で届きます。</p>
<form method="post" action="/new">
  <div class="row">
    <label>プリセット<select name="profile" id="preset" onchange="loadPreset()">{options}</select></label>
    <label>TTL（分）<input type="number" name="ttl_minutes" value="{ttl_value}" min="5" max="{cfg.defaults.max_ttl_minutes}"></label>
  </div>
  <div class="table-wrap">
  <table class="ports"><thead><tr><th>service</th><th>proto</th><th>公開ポート</th>
  <th>転送先 (host:port)</th><th>許可 CIDR</th><th>public</th><th></th></tr></thead>
  <tbody id="ports-body">{service_rows(rows)}</tbody></table>
  </div>
  <div class="actions" style="margin:12px 0 18px">
    <button class="btn" type="button" onclick="addPortRow()">ポートを追加</button>
    <button class="btn primary" type="submit">この構成で開く</button>
    {f'<a class="btn" href="/presets?edit={esc(selected)}">このプリセットを編集</a>' if chosen['source'] == 'custom' else ''}
  </div>
  <p class="small muted">public は <code>0.0.0.0/0</code> を許可する場合に必要。CIDR が空なら自宅 IP のみ。</p>
</form>
<script>
async function loadPreset(){{
  const name=document.getElementById('preset').value;
  try{{
    const resp=await fetch('/api/profiles');
    const data=await resp.json();
    const services=(data.profiles[name]||{{}}).services||[];
    const body=document.getElementById('ports-body');
    body.innerHTML='';
    for(const s of services){{
      const tr=document.createElement('tr');
      tr.innerHTML=`<td><input name="svc_name" pattern="[a-z0-9-]{{1,32}}" value="${{s.name||''}}"></td>
<td><select name="svc_protocol"><option value="tcp"${{s.protocol==='udp'?'':' selected'}}>tcp</option><option value="udp"${{s.protocol==='udp'?' selected':''}}>udp</option></select></td>
<td><input type="number" name="svc_port" min="1" max="65535" value="${{s.port||''}}"></td>
<td><input name="svc_local" value="${{s.localAddr||s.local_addr||''}}"></td>
<td><input name="svc_allow" value="${{(s.allow||[]).join(', ')}}"></td>
<td><select name="svc_public"><option value="">no</option><option value="1"${{s.public?' selected':''}}>yes</option></select></td>
<td><button type="button" class="btn small danger" onclick="this.closest('tr').remove()">×</button></td>`;
      body.appendChild(tr);
    }}
  }}catch(e){{console.error(e)}}
}}
</script>
"""
    return _page("新規セッション", "new", body, message=message, message_tone=message_tone)


def presets_page(
    cfg: Config,
    manager: SessionManager,
    *,
    edit_name: str = "",
    message: str = "",
    message_tone: str = "ok",
) -> str:
    presets = manager.list_presets()
    edit_item = next(
        (item for item in presets if item["name"] == edit_name and item["source"] == "custom"),
        None,
    )
    rows: list[str] = []
    for item in presets:
        actions = ""
        if item["source"] == "custom":
            actions = (
                f"<a class='btn small' href='/presets?edit={esc(item['name'])}'>編集</a>"
                f"<form method='post' action='/presets/{esc(item['name'])}/delete' onsubmit=\"return confirm('削除しますか？')\">"
                "<button class='btn small danger' type='submit'>削除</button></form>"
            )
        rows.append(
            "<tr>"
            f"<td><code>{esc(item['name'])}</code></td>"
            f"<td>{esc(item['host'])}</td>"
            f"<td>{item['ttlMinutes']} 分</td>"
            f"<td>{len(item['services'])}</td>"
            f"<td><span class='badge {esc(item['source'])}'>{esc(item['source'])}</span></td>"
            f"<td><div class='actions'>{actions or '<span class=\"muted small\">読み取り専用</span>'}</div></td>"
            "</tr>"
        )
    if edit_item:
        name = edit_item["name"]
        host = edit_item["host"]
        ttl = edit_item["ttlMinutes"]
        services = edit_item["services"]
        original = name
        heading = f"プリセットを編集: {name}"
    else:
        name = ""
        host = cfg.cloudflare.canonical
        ttl = cfg.defaults.ttl_minutes
        services = [{}]
        original = ""
        heading = "プリセットを追加"
    body = f"""
<p class="lede">よく使うポート構成を保存します。<code>config</code> は YAML 由来で読み取り専用、<code>custom</code> はここで編集できます。</p>
<div class="table-wrap">
<table><thead><tr><th>name</th><th>host</th><th>TTL</th><th>ports</th><th>source</th><th></th></tr></thead>
<tbody>{''.join(rows)}</tbody></table>
</div>
<h2>{esc(heading)}</h2>
<form method="post" action="/presets/save">
  <input type="hidden" name="original_name" value="{esc(original)}">
  <div class="row">
    <label>name<input name="name" pattern="[a-z0-9-]{{1,32}}" value="{esc(name)}" required></label>
    <label>host<input name="host" value="{esc(host)}" required></label>
    <label>TTL（分）<input type="number" name="ttl_minutes" min="1" max="1440" value="{ttl}"></label>
  </div>
  <div class="table-wrap">
  <table class="ports"><thead><tr><th>service</th><th>proto</th><th>公開ポート</th>
  <th>転送先 (host:port)</th><th>許可 CIDR</th><th>public</th><th></th></tr></thead>
  <tbody id="ports-body">{service_rows(services)}</tbody></table>
  </div>
  <div class="actions" style="margin:12px 0 18px">
    <button class="btn" type="button" onclick="addPortRow()">ポートを追加</button>
    <button class="btn primary" type="submit">保存</button>
    {f'<a class="btn" href="/presets">新規追加に切り替え</a>' if edit_item else ''}
  </div>
</form>
"""
    return _page("プリセット", "presets", body, message=message, message_tone=message_tone)


def session_detail(cfg: Config, manager: SessionManager, session_id: str) -> str | None:
    public = manager.get(session_id)
    raw = public
    services = raw.get("services") or []
    rows = "".join(
        "<tr>"
        f"<td><code>{esc(item.get('name'))}</code></td>"
        f"<td>{esc(item.get('protocol'))}</td>"
        f"<td>{esc(item.get('port'))}</td>"
        f"<td>{esc(item.get('local_addr'))}</td>"
        f"<td>{esc(', '.join(item.get('allow') or []) or '自宅IPのみ')}</td>"
        f"<td>{'public' if item.get('public') else 'private'}</td>"
        "</tr>"
        for item in services
    )
    ns = [SimpleNamespace(**item) for item in services]
    host = raw.get("host") or cfg.cloudflare.canonical
    client_text = cloudinit.render_client_toml(
        cfg, ns, f"{host}:{cfg.rathole.control_port}"
    )
    refresh = 5 if raw["state"] in ("queued", "provisioning") else 0
    body = f"""
<p class="lede">セッション <code>{esc(session_id)}</code> の状態と接続情報です。</p>
<div class="split">
  <div>
    <div class="card">
      <div class="actions" style="justify-content:space-between">
        <div><span class="badge {esc(raw['state'])}">{esc(raw['state'])}</span>
        <span class="muted small">{raw['progress']}% · {esc(raw.get('step') or '')}</span></div>
        <form method="post" action="/sessions/{esc(session_id)}/close" onsubmit="return confirm('閉じますか？')">
          <button class="btn danger" type="submit">閉じる</button>
        </form>
      </div>
      <hr>
      <div class="grid">
        <div><div class="muted small">host</div><strong>{esc(host)}</strong></div>
        <div><div class="muted small">IP</div><strong>{esc(raw.get('ip') or '-')}</strong></div>
        <div><div class="muted small">残り</div><strong>{public['remainingSeconds'] // 60} 分</strong></div>
        <div><div class="muted small">概算</div><strong>{public['estimatedCostYen']} 円</strong></div>
      </div>
      {f"<div class='msg err' style='margin-top:14px'>{esc(raw.get('error'))}</div>" if raw.get('error') else ''}
    </div>
    <h2>公開ポート</h2>
    <div class="table-wrap"><table><thead><tr><th>service</th><th>proto</th><th>公開</th><th>転送先</th><th>許可</th><th>公開範囲</th></tr></thead>
    <tbody>{rows or "<tr><td colspan='6' class='muted'>なし</td></tr>"}</tbody></table></div>
  </div>
  <div>
    <h2 style="margin-top:0">client.toml</h2>
    <div class="actions" style="margin-bottom:8px">
      <button class="btn small" type="button" id="copy-btn" onclick="copyClient()">client.toml をコピー</button>
      <a class="btn small" href="/api/sessions/{esc(session_id)}/client-config" target="_blank">生テキスト</a>
    </div>
    <pre id="client-config">{esc(client_text)}</pre>
    <p class="small muted">自宅側の rathole はこの設定で再起動してください。</p>
  </div>
</div>
<p><a class="btn" href="/">ダッシュボードへ戻る</a></p>
"""
    return _page(
        f"セッション {session_id[:8]}",
        "dashboard",
        body,
        refresh=refresh or None,
    )
