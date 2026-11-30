"""ForgeAI model on another server: the Bearer token reaches the model server on every call
(chat, /models probes, doctor) and is never shown back."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app.settings import settings

TOKEN = "remote-model-token-123"


class ModelServer:
    def __init__(self) -> None:
        self.seen: list[str] = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def _answer(self, code: int, body: dict) -> None:
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _authorized(self) -> bool:
                auth = self.headers.get("Authorization", "")
                server.seen.append(auth)
                return auth == f"Bearer {TOKEN}"

            def do_GET(self) -> None:  # noqa: N802
                if not self._authorized():
                    return self._answer(401, {"error": "invalid api key"})
                self._answer(200, {"data": [{"id": "qwen3-32b"}]})

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(length)
                if not self._authorized():
                    return self._answer(401, {"error": "invalid api key"})
                self._answer(200, {"choices": [{"message": {"content": '{"summary": "ok"}'}}]})

            def log_message(self, *a) -> None:
                return

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/v1"


@pytest.fixture
def model(monkeypatch):
    srv = ModelServer()
    cls = type(settings)
    monkeypatch.setattr(cls, "ai_enabled", property(lambda s: True))
    monkeypatch.setattr(cls, "llm_url", property(lambda s: srv.url))
    yield srv
    srv.httpd.shutdown()


def _with_token(monkeypatch, token: str) -> None:
    monkeypatch.setattr(type(settings), "llm_api_token", property(lambda s: token))


def test_chat_call_sends_the_token(model, monkeypatch):
    from app.forgeai import _provider

    _with_token(monkeypatch, TOKEN)
    llm = _provider()
    assert llm.complete_json("system", "user") == {"summary": "ok"}
    assert model.seen and all(s == f"Bearer {TOKEN}" for s in model.seen)


def test_no_token_means_no_header(model, monkeypatch):
    from rca.llm import make_provider

    _with_token(monkeypatch, "")
    assert settings.llm_http() == {"headers": {}, "verify": True}
    make_provider(model.url, "local", timeout=5).complete_json("s", "u")
    assert model.seen and model.seen[-1] == ""


def test_probes_name_the_token_fix_and_never_show_it(model, monkeypatch):
    from app import api
    from app.flow_forgeai import check

    _with_token(monkeypatch, "wrong")
    row = api.llm_models_probe()
    assert row["status"] == "error" and "set-secret LLM_API_TOKEN" in row["fix"]
    _with_token(monkeypatch, TOKEN)
    assert api.llm_models_probe()["status"] == "ok"
    assert api._llm_check()["status"] == "ok"
    from app.db import SessionLocal

    from app.models import ForgeAiCall

    db = SessionLocal()
    call = ForgeAiCall(task="incident", skill_slug="exchange-triage", status="error", reason="timeout", duration_ms=90000)
    db.add(call)
    db.commit()
    try:
        steps = {s["id"]: s for s in check(db)["lanes"][0]["steps"]}
    finally:
        db.delete(call)
        db.commit()
        db.close()
    # regression: the Answers block read a field that does not exist once a call was stored
    assert "exchange-triage" in json.dumps(steps["calls"]["rows"])
    assert steps["model"]["status"] == "ok" and steps["model"]["sub"] == "qwen3-32b"
    assert TOKEN not in json.dumps(steps) and TOKEN not in json.dumps(row)


def test_token_is_a_write_only_secret():
    from app.system_settings import REGISTRY

    row = next(d for d in REGISTRY if d.key == "LLM_API_TOKEN")
    assert row.store == "secret" and row.group == "ai"
