"""Container log limits, Prometheus retention from .env, Grafana sign-in (GRAFANA_ANONYMOUS) and the
doctor rows that show them; plus GRAFANA_ADMIN_PASSWORD through set-secret."""

from __future__ import annotations

import io
import json
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from app import api, cli_ops, env_catalog
from app.settings import settings

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")


def test_every_container_log_is_capped():
    data = yaml.safe_load(COMPOSE)
    assert data["x-logging"] == {"driver": "json-file", "options": {"max-size": "20m", "max-file": "3"}}
    missing = [name for name, svc in data["services"].items() if svc.get("logging") != data["x-logging"]]
    assert not missing, missing


def test_retention_and_grafana_sign_in_come_from_env_with_safe_defaults():
    data = yaml.safe_load(COMPOSE)["services"]
    assert "--storage.tsdb.retention.time=${PROMETHEUS_RETENTION:-15d}" in data["prometheus"]["command"]
    assert data["grafana"]["environment"]["GF_AUTH_ANONYMOUS_ENABLED"] == "${GRAFANA_ANONYMOUS:-false}"
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert "\nGRAFANA_ANONYMOUS=false\n" in example and "\nPROMETHEUS_RETENTION=15d\n" in example
    assert env_catalog.validate("PROMETHEUS_RETENTION", "30d") == "30d"
    assert env_catalog.validate("GRAFANA_ANONYMOUS", "true") == "true"
    for key, bad in (("PROMETHEUS_RETENTION", "15"), ("PROMETHEUS_RETENTION", "2y"), ("GRAFANA_ANONYMOUS", "yes")):
        with pytest.raises(ValueError):
            env_catalog.validate(key, bad)
    assert env_catalog.BY_KEY["PROMETHEUS_RETENTION"].restart == ("prometheus",)
    assert env_catalog.BY_KEY["GRAFANA_ANONYMOUS"].restart == ("grafana",)


def _update_block() -> str:
    text = (ROOT / "scripts" / "update.sh").read_text(encoding="utf-8")
    start = text.index("# .env keys newer than this appliance")
    return text[start:text.index("# STAMP = Core input hash", start)]


def test_update_adds_the_new_keys_once_and_keeps_a_chosen_value(tmp_path):
    env = tmp_path / ".env"
    env.write_text("GRAFANA_PORT=3000\nPROMETHEUS_RETENTION=90d\n", encoding="utf-8")
    script = tmp_path / "block.sh"
    script.write_text("set -euo pipefail\nROOT=\"$1\"\n" + _update_block(), encoding="utf-8")
    first = subprocess.run(["bash", str(script), str(tmp_path)], capture_output=True, text=True, timeout=30, check=True)
    subprocess.run(["bash", str(script), str(tmp_path)], capture_output=True, text=True, timeout=30, check=True)
    values = env_catalog.read_dotenv(env)
    assert values["GRAFANA_ANONYMOUS"] == "false" and values["PROMETHEUS_RETENTION"] == "90d"
    assert env.read_text(encoding="utf-8").count("GRAFANA_ANONYMOUS=") == 1
    assert "asks for a sign-in" in first.stdout


def test_set_secret_grafana_password_keeps_the_env_copy_equal(tmp_path, monkeypatch):
    (tmp_path / "secrets").mkdir()
    secrets = tmp_path / "secrets" / "secrets.env"
    secrets.write_text("GRAFANA_ADMIN_PASSWORD=old\n", encoding="utf-8")
    dotenv = tmp_path / ".env"
    dotenv.write_text("GRAFANA_PORT=3000\nGRAFANA_ADMIN_PASSWORD=old\n", encoding="utf-8")
    dotenv.chmod(0o644)
    monkeypatch.setattr("sys.stdin", io.StringIO("N3w-grafana-pass\n"))
    cli_ops.main(["8080", "set-secret", "GRAFANA_ADMIN_PASSWORD", str(secrets)])
    assert env_catalog.read_dotenv(secrets)["GRAFANA_ADMIN_PASSWORD"] == "N3w-grafana-pass"
    assert env_catalog.read_dotenv(dotenv) == {"GRAFANA_PORT": "3000", "GRAFANA_ADMIN_PASSWORD": "N3w-grafana-pass"}
    assert oct(secrets.stat().st_mode & 0o777) == "0o600" and oct(dotenv.stat().st_mode & 0o777) == "0o644"
    # other secrets never touch .env
    monkeypatch.setattr("sys.stdin", io.StringIO("tok\n"))
    cli_ops.main(["8080", "set-secret", "MCP_TOKEN", str(secrets)])
    assert "MCP_TOKEN" not in dotenv.read_text(encoding="utf-8")
    shell = (ROOT / "scripts" / "forgesre").read_text(encoding="utf-8")
    assert "grafana cli admin reset-admin-password --password-from-stdin" in shell and "timeout 60 docker compose exec -T grafana" in shell


class Fake:
    """Answers GET paths from a dict: path -> (status, json body)."""

    def __init__(self, routes: dict[str, tuple[int, dict]]) -> None:
        self.routes = routes
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                code, body = fake.routes.get(self.path, (404, {}))
                raw = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *a) -> None:
                return

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"


@pytest.mark.parametrize("search,status", [(200, "warn"), (401, "ok")])
def test_doctor_grafana_warns_when_open_without_sign_in(monkeypatch, search, status):
    fake = Fake({"/api/health": (200, {"database": "ok"}), "/api/search?limit=1": (search, [] if search == 200 else {})})
    monkeypatch.setattr(api, "grafana_health_url", lambda: fake.url + "/api/health")
    monkeypatch.setattr(type(settings), "grafana_enabled", property(lambda s: True))
    try:
        row = api._grafana_check()
    finally:
        fake.httpd.shutdown()
    assert row["status"] == status
    if status == "warn":
        assert "without a sign-in" in row["why"] and "GRAFANA_ANONYMOUS=false" in row["fix"]


@pytest.mark.parametrize("wanted,status", [("15d", "ok"), ("30d", "warn")])
def test_doctor_prometheus_shows_retention_and_a_forgotten_recreate(monkeypatch, wanted, status):
    fake = Fake({"/-/ready": (200, {}), "/api/v1/status/flags": (200, {"data": {"storage.tsdb.retention.time": "15d"}})})
    monkeypatch.setattr(api, "settings", SimpleNamespace(prometheus_url=fake.url))  # settings is read-only
    monkeypatch.setattr(env_catalog, "read_dotenv", lambda path=None: {"PROMETHEUS_RETENTION": wanted})
    try:
        row = api._prometheus_check()
    finally:
        fake.httpd.shutdown()
    assert row["status"] == status
    assert row["why"] == ("metrics kept for 15d" if status == "ok" else "Prometheus keeps metrics for 15d, .env asks for 30d.")
