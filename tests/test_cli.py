from __future__ import annotations

from conoha_port_gate.cli import _resolve_config, build_parser


def test_config_option_before_and_after_command():
    parser = build_parser()
    assert parser.parse_args(["--config", "a.yaml", "up", "mc"]).config == "a.yaml"
    assert parser.parse_args(["up", "mc", "--config", "b.yaml"]).config == "b.yaml"


def test_config_env(monkeypatch, tmp_path):
    monkeypatch.setenv("CONOHA_PORT_GATE_CONFIG", str(tmp_path / "env.yaml"))
    assert _resolve_config(None) == tmp_path / "env.yaml"


def test_config_default(monkeypatch, tmp_path):
    monkeypatch.delenv("CONOHA_PORT_GATE_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)
    assert _resolve_config(None).name == "config.yaml"
