"""ForgeSRE's flows for Kestra (app.automation_library): the YAML hangs together, sync puts them into a fake
Kestra (POST new, PUT existing, basic auth, own namespaces only), and the ForgeAI step writes a note and
sets only an allowed category."""

from __future__ import annotations

import base64
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
import yaml
from fastapi.testclient import TestClient

from app import automation, automation_library, forgeai
from app.db import SessionLocal
from app.main import create_app
from app.models import ForgeAiSkill, IncidentEvent, IncidentNote, IntegrationExchange, JournalEntry, Job
from app.settings import settings
from tests import test_automation
from tests.test_automation import TOKEN, _incident
from tests.test_incident_tools import _client

SUBFLOW = "io.kestra.plugin.core.flow.Subflow"

# the same setup as test_automation: automations on, a fake Kestra, an Exchange asset
env = pytest.fixture(test_automation.env.__wrapped__)


def _tasks(flow: dict) -> list[dict]:
    return list(flow.get("tasks") or []) + list(flow.get("errors") or [])


def test_library_and_templates_hang_together():
    flows = automation_library.flows()
    by_key = {(f["namespace"], f["id"]): yaml.safe_load(f["source"]) for f in flows}
    library = {f["id"] for f in flows if f["kind"] == "library"}
    assert {"note", "category", "result", "loki", "prometheus", "forgeai"} <= library
    for f in flows:
        data = by_key[(f["namespace"], f["id"])]
        assert f["namespace"] in automation_library.OWN_NAMESPACES and f["id"] and f["description"]
        assert "{{ secret('FORGESRE_TOKEN') }}" not in f["source"] or f["kind"] == "library"
        for task in _tasks(data):
            if task["type"] != SUBFLOW:
                continue
            target = by_key.get((task["namespace"], task["flowId"]))
            assert target is not None, f"{f['file']}: {task['id']} calls a missing step {task['flowId']}"
            declared = {i["id"]: i for i in target.get("inputs") or []}
            given = set(task.get("inputs") or {})
            assert given <= set(declared), f"{f['file']}: {task['id']} passes unknown inputs {given - set(declared)}"
            needed = {k for k, v in declared.items() if "defaults" not in v and v.get("required", True)}
            assert needed <= given, f"{f['file']}: {task['id']} misses {needed - given}"
    (tpl,) = automation_library.templates()
    assert tpl["key"] == "exchange-triage" and tpl["namespace"] == "forgesre.examples" and tpl["flow_id"] == "exchange_triage"
    assert tpl["events"] == ["incident.opened"] and tpl["scope"] == {"types": ["Windows Server"], "hostname": "^exch"}
    # what the template asks for matches what ForgeSRE accepts
    assert automation.clean_events(tpl["events"]) and automation.clean_scope(tpl["scope"])["hostname"] == "^exch"
    assert any(row[0] == "exchange-triage" for row in forgeai.BUILTIN)


class FakeKestraApi:
    """Kestra's flows API: GET 200 for flows it already has, POST creates, PUT updates; basic auth."""

    def __init__(self, have: set[str]) -> None:
        self.have, self.calls = set(have), []
        fake = self
        auth = "Basic " + base64.b64encode(b"admin@forgesre.local:Kpass123").decode()

        class Handler(BaseHTTPRequestHandler):
            def _answer(self, code: int) -> None:
                self.send_response(code)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def _handle(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
                fake.calls.append((self.command, self.path, self.headers.get("Content-Type"), body))
                if self.headers.get("Authorization") != auth:
                    return self._answer(401)
                key = self.path.removeprefix("/api/v1/main/flows/")
                if self.command == "GET":
                    return self._answer(200 if key in fake.have else 404)
                if self.command == "POST":
                    data = yaml.safe_load(body)
                    fake.have.add(f"{data['namespace']}/{data['id']}")
                return self._answer(200)

            do_GET = do_POST = do_PUT = _handle  # noqa: N815

            def log_message(self, *a) -> None:
                return

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"


def test_sync_creates_new_updates_existing_and_logs(env, monkeypatch):
    db = env[0]
    api = FakeKestraApi({"forgesre/note"})
    monkeypatch.setattr(type(settings), "automation_kestra_url", property(lambda s: api.url))
    try:
        result = automation_library.sync(db)
    finally:
        api.httpd.shutdown()
    assert result["failed"] == 0 and len(result["flows"]) == len(automation_library.flows())
    methods = {(m, p) for m, p, _, _ in api.calls}
    assert ("PUT", "/api/v1/main/flows/forgesre/note") in methods
    assert ("POST", "/api/v1/main/flows") in methods and ("PUT", "/api/v1/main/flows/forgesre/loki") not in methods
    assert all(ct == "application/x-yaml" for m, _, ct, _ in api.calls if m != "GET")
    assert "forgesre.examples/exchange_triage" in api.have
    rows = db.query(IntegrationExchange).filter_by(integration="kestra", kind="sync").all()
    assert rows and all(r.status == "ok" for r in rows) and "Kpass123" not in str([r.summary for r in rows])
    line = db.query(JournalEntry).filter_by(module="automation", action="sync").order_by(JournalEntry.id.desc()).first()
    assert line.status == "ok"


def test_sync_reports_a_wrong_password_and_never_touches_other_namespaces(env, monkeypatch):
    db = env[0]
    api = FakeKestraApi(set())
    monkeypatch.setattr(type(settings), "automation_kestra_url", property(lambda s: api.url))
    monkeypatch.setattr(type(settings), "kestra_password", property(lambda s: "wrong"))
    real = automation_library.flows
    monkeypatch.setattr(automation_library, "flows", lambda: real() + [{**real()[0], "namespace": "company.prod", "file": "x/y.yml"}])
    try:
        result = automation_library.sync(db)
    finally:
        api.httpd.shutdown()
    assert result["failed"] == len(real()) and all("HTTP 401" in r["detail"] for r in result["flows"] if r["status"] == "error")
    assert [r["status"] for r in result["flows"]][-1] == "skipped"
    assert not any("company.prod" in p for _, p, _, _ in api.calls)
    assert all(m == "GET" for m, _, _, _ in api.calls)


def test_library_and_sync_api_roles(env):
    viewer, analyst, engineer = _client("viewer"), _client("analyst"), _client("engineer")
    lib = viewer.get("/api/v1/automations/library").json()
    assert {s["id"] for s in lib["steps"]} >= {"note", "forgeai"} and lib["templates"][0]["key"] == "exchange-triage"
    assert "source" not in str(lib["steps"][0])
    assert analyst.post("/api/v1/automations/sync").status_code == 403
    queued = engineer.post("/api/v1/automations/sync").json()["job"]
    db = SessionLocal()
    try:
        assert db.get(Job, queued).kind == automation_library.SYNC_KIND
        assert viewer.get("/api/v1/automations/library").json()["last_sync"]["job"] == queued
        db.query(Job).filter(Job.id == queued).delete()
        db.commit()
    finally:
        db.close()


def _ai_on(monkeypatch) -> None:
    cls = type(settings)
    monkeypatch.setattr(cls, "ai_enabled", property(lambda s: True))
    monkeypatch.setattr(cls, "llm_url", property(lambda s: "http://127.0.0.1:9/v1"))


def test_forgeai_callback_validates_and_queues(env, monkeypatch):
    db, _, exch, _, tag = env
    inc = _incident(db, tag, 1, exch)
    client = TestClient(create_app())
    good = {"Authorization": f"Bearer {TOKEN}"}
    url = f"/api/v1/automation/incidents/{inc.number}/forgeai"
    assert client.post(url, json={}).status_code == 401
    monkeypatch.setattr(type(settings), "ai_enabled", property(lambda s: False))
    assert client.post(url, headers=good, json={}).status_code == 409
    _ai_on(monkeypatch)
    assert client.post(url, headers=good, json={"skill": "no-such-skill"}).status_code == 404
    assert client.post(url, headers=good, json={"categories": "Transport,disk"}).status_code == 422
    job_id = client.post(url, headers=good, json={"categories": "transport,disk", "automation": "Exchange triage"}).json()["queued"]
    db.expire_all()
    job = db.get(Job, job_id)
    assert job.kind == "automation_forgeai" and job.payload["categories"] == ["transport", "disk"] and job.payload["incident_id"] == inc.id
    from app.jobs import LLM_KINDS

    assert "automation_forgeai" in LLM_KINDS
    db.query(Job).filter(Job.id == job_id).delete()
    db.commit()


def test_forgeai_step_sets_only_an_allowed_category(env, monkeypatch):
    db, _, exch, _, tag = env
    seen = {}

    def fake_run(db_, task, incident, *, skill_slug, actor, question):
        seen.update(task=task, skill=skill_slug, actor=actor, question=question)
        return SimpleNamespace(status="trial", reason="", answer={"answer": seen["answer"]})

    monkeypatch.setattr(forgeai, "run", fake_run)
    payload = {"skill": "exchange-triage", "categories": ["transport", "disk"], "automation": "Exchange triage"}
    one = _incident(db, tag, 1, exch)
    seen["answer"] = "Category: Transport\nThe retry queue grows; check the send connector."
    assert automation.run_forgeai(db, {**payload, "incident_id": one.id})["category"] == "transport"
    assert seen["task"] == "ask" and seen["actor"] == "automation:Exchange triage" and "Category: <one of transport, disk>" in seen["question"]
    two = _incident(db, tag, 2, exch)
    seen["answer"] = "Category: printer\nNot sure."
    assert automation.run_forgeai(db, {**payload, "incident_id": two.id})["category"] == ""
    db.expire_all()
    assert one.category == "transport" and not two.category
    assert [e.kind for e in db.query(IncidentEvent).filter_by(incident_id=one.id)] == ["automation.category"]
    assert db.query(IncidentEvent).filter_by(incident_id=two.id).count() == 0
    assert db.query(IncidentNote).filter_by(incident_id=two.id).one().actor == "forgeai:exchange-triage"

    three = _incident(db, tag, 3, exch)
    monkeypatch.setattr(forgeai, "run", lambda *a, **k: SimpleNamespace(status="rejected", reason="invented an IP", answer={"answer": "10.9.9.9 is down"}))
    assert automation.run_forgeai(db, {**payload, "incident_id": three.id}) == {"status": "rejected", "category": ""}
    note = db.query(IncidentNote).filter_by(incident_id=three.id).one()
    assert "invented an IP" in note.body and "10.9.9.9" not in note.body


def test_exchange_skill_is_only_used_when_named(env):
    db = env[0]
    forgeai.seed_skills(db)
    db.commit()
    assert db.query(ForgeAiSkill).filter_by(slug="exchange-triage").one().match_alerts == []
    inc = _incident(db, env[4], 1, env[2], title="Exchange transport queue high")
    assert forgeai.pick_skill(db, "ask", inc).slug != "exchange-triage"
    assert forgeai.pick_skill(db, "ask", inc, "exchange-triage").slug == "exchange-triage"


def test_cli_automation_sync_and_library_line(monkeypatch, capsys, tmp_path):
    from app import cli_ops

    posted = []
    monkeypatch.setattr(cli_ops, "ensure_jar", lambda port: (tmp_path / "jar", {}))
    monkeypatch.setattr(cli_ops, "post_json", lambda port, jar, path, body: posted.append(path) or {"job": 9})
    monkeypatch.setattr(cli_ops, "format_automations", lambda data: "Automations: on\n")
    monkeypatch.setattr(cli_ops, "get_json", lambda port, jar, path: {} if path == "/api/v1/automations" else {
        "steps": [{}] * 6, "templates": [{}], "last_sync": {"status": "done", "at": "2026-11-30T10:00:00", "result": {"failed": 0}}})
    cli_ops.cmd_automation("8080", ["sync"])
    assert posted == ["/api/v1/automations/sync"] and "job 9" in capsys.readouterr().out
    cli_ops.cmd_automation("8080", [])
    assert "ForgeSRE steps: 6, templates: 1; last sync: done 2026-11-30T10:00, 0 failed" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        cli_ops.cmd_automation("8080", ["nope"])
