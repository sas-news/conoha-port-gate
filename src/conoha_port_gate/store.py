"""SQLite session store."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    profile TEXT NOT NULL,
    state TEXT NOT NULL,
    step TEXT NOT NULL DEFAULT '',
    progress INTEGER NOT NULL DEFAULT 0,
    server_id TEXT,
    volume_id TEXT,
    sg_id TEXT,
    rule_ids TEXT NOT NULL DEFAULT '[]',
    services TEXT NOT NULL DEFAULT '[]',
    host TEXT,
    ip TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    error TEXT,
    idempotency_key TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_sessions_idem
    ON sessions(idempotency_key) WHERE idempotency_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_sessions_state ON sessions(state);

CREATE TABLE IF NOT EXISTS presets (
    name TEXT PRIMARY KEY,
    host TEXT NOT NULL,
    services TEXT NOT NULL,
    ttl_minutes INTEGER NOT NULL,
    flavor TEXT,
    debug_ssh INTEGER NOT NULL DEFAULT 0,
    ssh_port INTEGER,
    updated_at REAL NOT NULL
);
"""

UPDATABLE = {
    "state",
    "step",
    "progress",
    "server_id",
    "volume_id",
    "sg_id",
    "rule_ids",
    "services",
    "host",
    "ip",
    "expires_at",
    "error",
}


class Store:
    def __init__(self, path: str | Path):
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.executescript(SCHEMA)
            columns = {
                row[1] for row in self._db.execute("PRAGMA table_info(sessions)")
            }
            if "services" not in columns:
                self._db.execute(
                    "ALTER TABLE sessions ADD COLUMN services TEXT NOT NULL DEFAULT '[]'"
                )
            self._db.commit()

    @staticmethod
    def _decode_preset(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        data = dict(row)
        data["services"] = json.loads(data.get("services") or "[]")
        data["debug_ssh"] = bool(data.get("debug_ssh"))
        return data

    def list_presets(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM presets ORDER BY name"
            ).fetchall()
        return [self._decode_preset(row) for row in rows if row is not None]

    def get_preset(self, name: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM presets WHERE name = ?", (name,)
            ).fetchone()
        return self._decode_preset(row)

    def save_preset(self, preset: dict[str, Any]) -> None:
        with self._lock:
            self._db.execute(
                """INSERT INTO presets
                (name, host, services, ttl_minutes, flavor, debug_ssh, ssh_port, updated_at)
                VALUES (?,?,?,?,?,?,?,?)
                ON CONFLICT(name) DO UPDATE SET
                  host=excluded.host,
                  services=excluded.services,
                  ttl_minutes=excluded.ttl_minutes,
                  flavor=excluded.flavor,
                  debug_ssh=excluded.debug_ssh,
                  ssh_port=excluded.ssh_port,
                  updated_at=excluded.updated_at""",
                (
                    preset["name"],
                    preset["host"],
                    json.dumps(preset.get("services", [])),
                    int(preset["ttl_minutes"]),
                    preset.get("flavor"),
                    1 if preset.get("debug_ssh") else 0,
                    preset.get("ssh_port"),
                    time.time(),
                ),
            )
            self._db.commit()

    def delete_preset(self, name: str) -> None:
        with self._lock:
            self._db.execute("DELETE FROM presets WHERE name = ?", (name,))
            self._db.commit()

    def rename_preset(self, old: str, new: str) -> None:
        with self._lock:
            self._db.execute(
                "UPDATE presets SET name = ? WHERE name = ?", (new, old)
            )
            self._db.commit()

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @staticmethod
    def _decode(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        data = dict(row)
        data["rule_ids"] = json.loads(data.get("rule_ids") or "[]")
        data["services"] = json.loads(data.get("services") or "[]")
        return data

    def create(self, session: dict[str, Any]) -> None:
        with self._lock:
            self._db.execute(
                """INSERT INTO sessions
                (id, profile, state, step, progress, server_id, volume_id, sg_id,
                 rule_ids, services, host, ip, created_at, updated_at, expires_at,
                 error, idempotency_key)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    session["id"],
                    session["profile"],
                    session["state"],
                    session.get("step", ""),
                    session.get("progress", 0),
                    session.get("server_id"),
                    session.get("volume_id"),
                    session.get("sg_id"),
                    json.dumps(session.get("rule_ids", [])),
                    json.dumps(session.get("services", [])),
                    session.get("host"),
                    session.get("ip"),
                    session["created_at"],
                    session["updated_at"],
                    session["expires_at"],
                    session.get("error"),
                    session.get("idempotency_key"),
                ),
            )
            self._db.commit()

    def update(self, session_id: str, **fields: Any) -> None:
        unknown = set(fields) - UPDATABLE
        if unknown:
            raise ValueError(f"cannot update fields: {sorted(unknown)}")
        if not fields:
            return
        if "rule_ids" in fields:
            fields["rule_ids"] = json.dumps(fields["rule_ids"])
        if "services" in fields:
            fields["services"] = json.dumps(fields["services"])
        fields["updated_at"] = time.time()
        columns = ", ".join(f"{key} = ?" for key in fields)
        values = list(fields.values()) + [session_id]
        with self._lock:
            self._db.execute(
                f"UPDATE sessions SET {columns} WHERE id = ?", values
            )
            self._db.commit()

    def get(self, session_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM sessions WHERE id = ?", (session_id,)
            ).fetchone()
        return self._decode(row)

    def get_by_idempotency(self, key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM sessions WHERE idempotency_key = ?", (key,)
            ).fetchone()
        return self._decode(row)

    def list(self, states: tuple[str, ...] | None = None) -> list[dict[str, Any]]:
        query = "SELECT * FROM sessions"
        params: list[Any] = []
        if states:
            placeholders = ",".join("?" for _ in states)
            query += f" WHERE state IN ({placeholders})"
            params.extend(states)
        query += " ORDER BY created_at DESC"
        with self._lock:
            rows = self._db.execute(query, params).fetchall()
        return [self._decode(row) for row in rows]  # type: ignore[misc]

    def active_count(self) -> int:
        with self._lock:
            row = self._db.execute(
                "SELECT COUNT(*) AS n FROM sessions WHERE state IN ('queued','provisioning','active','closing')"
            ).fetchone()
        return int(row["n"])

    def find_active(self, profile: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM sessions WHERE profile = ? AND state IN ('queued','provisioning','active') ORDER BY created_at DESC LIMIT 1",
                (profile,),
            ).fetchone()
        return self._decode(row)

    def expired(self, now: float) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM sessions WHERE state IN ('queued','provisioning','active') AND expires_at <= ?",
                (now,),
            ).fetchall()
        return [self._decode(row) for row in rows]  # type: ignore[misc]
