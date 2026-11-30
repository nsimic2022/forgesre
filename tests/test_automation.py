"""Automations (app.automation): matching, the outbox and its sender against a fake Kestra, the engine's
callback API with AUTOMATION_TOKEN, and the management API's roles."""

from __future__ import annotations

import json
import threading
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app import automation
from app.db import Base, SessionLocal, engine
from app.main import create_app
from app.models import (
    Asset, Automation, AutomationCursor, AutomationEvent, Incident, IncidentEvent, IncidentNote, IntegrationExchange, JournalEntry, utcnow,
)
from app.settings import settings
from tests.test_incident_tools import _client

TOKEN = "automation-token-xyz"
KEY = "webhook-key-abc"


class FakeKestra:
    def __init__(self) -> None:
        self.posts: list[tuple[str, dict]] = []
        self.code = 200
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                fake.posts.append((self.path, body))
                data = json.dumps({"id": f"exec-{len(fake.posts)}"} if fake.code < 300 else {"message": "not found"}).encode()
                self.send_response(fake.code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:  # noqa: N802
                import base64

                if self.path == "/ping":
                    code, data = 200, b"pong"
                elif self.headers.get("Authorization") != "Basic " + base64.b64encode(b"admin@forgesre.local:Kpass123").decode():
                    code, data = 401, b"{}"
                else:
                    code = 200 if self.path == "/api/v1/main/flows/forgesre.examples/exchange_triage" else 404
                    data = b"{}"
                self.send_response(code)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a) -> None:
                return

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"


@pytest.fixture
def env(monkeypatch):
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    db.query(AutomationEvent).delete()
    db.query(Automation).delete()
    db.query(AutomationCursor).delete()
    db.query(IntegrationExchange).filter_by(integration="kestra").delete()
    db.commit()
    kestra = FakeKestra()
    cls = type(settings)
    for name, value in {"automation_enabled": True, "automation_token": TOKEN, "kestra_webhook_key": KEY,
                        "automation_kestra_url": kestra.url, "kestra_password": "Kpass123"}.items():
        monkeypatch.setattr(cls, name, property(lambda s, v=value: v))
    tag = uuid4().hex[:6]
    exch = Asset(asset_id=f"exch-{tag}", hostname=f"exch-{tag}", ip="10.1.1.5", type="Windows Server", owner="mail",
                 owner_email="ana@example.com", owner_phone="+381601234567")
    web = Asset(asset_id=f"web-{tag}", hostname=f"web-{tag}", ip="10.1.1.6", type="Linux Server")
    db.add_all([exch, web])
    db.commit()
    yield db, kestra, exch, web, tag
    kestra.httpd.shutdown()
    db.rollback()
    db.query(AutomationEvent).delete()
    db.query(Automation).delete()
    db.query(AutomationCursor).delete()
    for inc in db.query(Incident).filter(Incident.number.like(f"INC-{tag}%")).all():
        db.query(IncidentEvent).filter(IncidentEvent.incident_id == inc.id).delete()
        db.query(IncidentNote).filter(IncidentNote.incident_id == inc.id).delete()
        db.delete(inc)
    db.commit()
    db.query(Asset).filter(Asset.asset_id.in_([exch.asset_id, web.asset_id])).delete(synchronize_session=False)
    db.commit()
    db.close()


def _incident(db, tag: str, n: int, asset: Asset | None, **kw) -> Incident:
    inc = Incident(number=f"INC-{tag}-{n}", title=kw.pop("title", "Exchange queue high"), severity=kw.pop("severity", "HIGH"),
                   status=kw.pop("status", "OPEN"), fingerprint=f"{tag}-{n}", source="zabbix", asset_id=asset.id if asset else None,
                   alert_payload={"labels": {"alertname": "QueueHigh"}}, **kw)
    db.add(inc)
    db.commit()
    return inc


def _auto(db, **kw) -> Automation:
    row = Automation(name=kw.pop("name", "Exchange triage"), namespace="forgesre.examples", flow_id="exchange_triage",
                     events=kw.pop("events", ["incident.opened"]), scope=automation.clean_scope(kw.pop("scope", {"types": ["Windows Server"]})))
    db.add(row)
    db.commit()
    return row


def test_scope_and_events_are_validated():
    assert automation.clean_scope({"types": ["Windows Server"], "hostname": "^exch"}) == {"types": ["Windows Server"], "hostname": "^exch"}
    with pytest.raises(ValueError):
        automation.clean_scope({"hostname": "(unclosed"})
    with pytest.raises(ValueError):
        automation.clean_scope({"types": "Windows"})
    with pytest.raises(ValueError):
        automation.clean_events(["incident.deleted"])
    with pytest.raises(ValueError):
        automation.validate_target("Bad NS", "flow")


def test_dispatch_matches_scope_skips_suppressed_and_never_replays_history(env):
    db, _, exch, web, tag = env
    old = _incident(db, tag, 0, exch)
    auto = _auto(db, events=["incident.opened", "incident.resolved"])
    assert automation.dispatch(db) == 0  # first run only sets the cursors: old incidents are not replayed
    mine = _incident(db, tag, 1, exch)
    _incident(db, tag, 2, web)  # other asset type
    _incident(db, tag, 3, exch, status="SUPPRESSED")  # noise-filtered
    assert automation.dispatch(db) == 1
    rows = db.query(AutomationEvent).all()
    assert [(r.incident_id, r.event, r.status) for r in rows] == [(mine.id, "incident.opened", "pending")]
    assert automation.dispatch(db) == 0  # cursors moved on
    mine.status, mine.resolved_at = "RESOLVED", utcnow() + timedelta(seconds=1)
    old.status, old.resolved_at = "RESOLVED", utcnow() + timedelta(seconds=1)
    db.commit()
    assert automation.dispatch(db) == 2
    assert {r.event for r in db.query(AutomationEvent).all()} == {"incident.opened", "incident.resolved"}
    auto.enabled = False
    db.commit()
    _incident(db, tag, 4, exch)
    assert automation.dispatch(db) == 0


def test_dispatch_is_off_when_automations_are_off(env, monkeypatch):
    db, *_ = env
    monkeypatch.setattr(type(settings), "automation_enabled", property(lambda s: False))
    _auto(db)
    assert automation.dispatch(db) == 0 and db.query(AutomationCursor).count() == 0


def test_sender_posts_safe_view_and_retries(env):
    db, kestra, exch, _, tag = env
    _auto(db)
    automation.dispatch(db)
    inc = _incident(db, tag, 1, exch)
    automation.dispatch(db)
    assert automation.send_pending(db) == {"sent": 1, "retry": 0, "failed": 0}
    path, body = kestra.posts[0]
    assert path == f"/api/v1/main/executions/webhook/forgesre.examples/exchange_triage/{KEY}"
    assert body["event"] == "incident.opened" and body["incident"]["number"] == inc.number
    assert body["incident"]["asset"]["hostname"] == exch.hostname and body["incident"]["labels"] == {"alertname": "QueueHigh"}
    dumped = json.dumps(body)
    assert "ana@example.com" not in dumped and "+381" not in dumped and TOKEN not in dumped
    row = db.query(AutomationEvent).one()
    assert row.status == "sent" and row.execution_id == "exec-1" and body["forgesre"]["result_url"].endswith(f"/events/{row.id}/result")
    log = db.query(IntegrationExchange).filter_by(integration="kestra").order_by(IntegrationExchange.id.desc()).first()
    assert log.endpoint == "forgesre.examples/exchange_triage" and KEY not in log.endpoint + log.summary
    # not delivered: kept with backoff, then failed after MAX_ATTEMPTS with a journal line
    kestra.code = 404
    _incident(db, tag, 2, exch)
    automation.dispatch(db)
    assert automation.send_pending(db) == {"sent": 0, "retry": 1, "failed": 0}
    bad = db.query(AutomationEvent).filter(AutomationEvent.status == "pending").one()
    assert "not found" in bad.last_error and automation._as_utc(bad.next_at) > utcnow()
    for _ in range(automation.MAX_ATTEMPTS):
        bad.next_at = utcnow() - timedelta(seconds=1)
        db.commit()
        automation.send_pending(db)
    assert bad.status == "failed" and bad.attempts == automation.MAX_ATTEMPTS
    assert db.query(JournalEntry).filter(JournalEntry.module == "automation", JournalEntry.status == "error").count() >= 1


def test_engine_callbacks_need_the_token_and_write_the_trace(env):
    db, _, exch, _, tag = env
    auto = _auto(db)
    inc = _incident(db, tag, 1, exch)
    row = AutomationEvent(automation_id=auto.id, incident_id=inc.id, event="incident.opened", status="sent")
    db.add(row)
    db.commit()
    client = TestClient(create_app())
    good = {"Authorization": f"Bearer {TOKEN}"}
    assert client.get(f"/api/v1/automation/incidents/{inc.number}").status_code == 401
    assert client.get(f"/api/v1/automation/incidents/{inc.number}", headers={"Authorization": "Bearer nope"}).status_code == 401
    view = client.get(f"/api/v1/automation/incidents/{inc.number}", headers=good).json()
    assert view["asset"]["type"] == "Windows Server" and "owner_email" not in json.dumps(view)
    assert client.post(f"/api/v1/automation/incidents/{inc.number}/note", headers=good,
                       json={"text": "Retry queue 340 messages", "automation": auto.name}).status_code == 200
    assert client.post(f"/api/v1/automation/incidents/{inc.number}/category", headers=good, json={"category": "Bad Cat"}).status_code == 422
    assert client.post(f"/api/v1/automation/incidents/{inc.number}/category", headers=good,
                       json={"category": "transport", "reason": "retry queue"}).json()["category"] == "transport"
    assert client.post(f"/api/v1/automation/events/{row.id}/result", headers=good, json={"status": "done"}).status_code == 422
    result = client.post(f"/api/v1/automation/events/{row.id}/result", headers=good, json={
        "status": "success", "summary": "Transport: retry queue", "execution_id": "exec-9",
        "steps": [{"id": "loki", "label": "Event log", "status": "ok"}, {"id": "x", "status": "weird"}, "junk"]}).json()
    assert result["status"] == "success" and [s["status"] for s in result["steps"]] == ["ok", "unknown"]
    db.expire_all()
    assert db.get(Incident, inc.id).category == "transport"
    kinds = [e.kind for e in db.query(IncidentEvent).filter(IncidentEvent.incident_id == inc.id).all()]
    assert kinds == ["automation.note", "automation.category", "automation.run"]
    note = db.query(IncidentNote).filter(IncidentNote.incident_id == inc.id).one()
    assert note.actor == f"automation:{auto.name}"
    assert TOKEN not in json.dumps([[r.summary, r.endpoint] for r in db.query(IntegrationExchange).filter_by(integration="kestra").all()])


def test_callbacks_are_off_when_automations_are_off(env, monkeypatch):
    monkeypatch.setattr(type(settings), "automation_enabled", property(lambda s: False))
    client = TestClient(create_app())
    assert client.get("/api/v1/automation/incidents/INC-1", headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 404


def test_management_roles_and_validation(env):
    db, _, exch, _, tag = env
    body = {"name": f"Exchange triage {tag}", "namespace": "forgesre.examples", "flow_id": "exchange_triage",
            "events": ["incident.opened"], "scope": {"types": ["Windows Server"], "hostname": "^exch"}}
    viewer, analyst, engineer = _client("viewer"), _client("analyst"), _client("engineer")
    assert viewer.get("/api/v1/automations").status_code == 200
    assert analyst.post("/api/v1/automations", json=body).status_code == 403
    created = engineer.post("/api/v1/automations", json=body)
    assert created.status_code == 200 and created.json()["scope"]["hostname"] == "^exch"
    assert engineer.post("/api/v1/automations", json=body).status_code == 409
    assert engineer.post("/api/v1/automations", json={**body, "name": "x2", "namespace": "Bad NS"}).status_code == 422
    assert engineer.post("/api/v1/automations", json={**body, "name": "x3", "scope": {"hostname": "("}}).status_code == 422
    aid = created.json()["id"]
    assert engineer.put(f"/api/v1/automations/{aid}", json={**body, "enabled": False}).json()["enabled"] is False
    listing = viewer.get("/api/v1/automations").json()
    assert listing["status"]["enabled"] is True and listing["automations"][0]["last"] is None
    inc = _incident(db, tag, 1, exch)
    db.add(AutomationEvent(automation_id=aid, incident_id=inc.id, event="incident.opened", status="success", summary="ok"))
    db.commit()
    trace = viewer.get(f"/api/v1/incidents/{inc.number}/automations").json()
    assert trace["category"] == "" and trace["runs"][0]["automation"] == body["name"] and trace["runs"][0]["status"] == "success"
    assert viewer.get(f"/api/v1/automations/{aid}/events").json()["events"][0]["incident"] == inc.number
    assert analyst.delete(f"/api/v1/automations/{aid}").status_code == 403
    assert engineer.delete(f"/api/v1/automations/{aid}").status_code == 200


def test_doctor_and_cli_text(env):
    from app.api import _automation_check
    from app.cli_ops import format_automations

    db, *_ = env
    _auto(db)
    assert _automation_check()["status"] == "ok"
    text = format_automations({"status": automation.status(db), "automations": [{**automation.automation_dict(a), "last": None}
                                                                                for a in db.query(Automation).all()]})
    assert "Automations: on" in text and "Exchange triage" in text and "never ran" in text and KEY not in text


def test_kestra_flow_page_both_directions(env, monkeypatch):
    from app.flow_kestra import check

    db, kestra, exch, _, tag = env
    _auto(db)
    _auto(db, name="Missing one", scope={})
    db.query(Automation).filter(Automation.name == "Missing one").update({"flow_id": "nope"})
    db.commit()
    result = check(db)
    out = {s["id"]: s for s in result["lanes"][0]["steps"]}
    assert out["cfg"]["status"] == "ok" and out["ping"]["status"] == "ok"
    assert out["flows"]["status"] == "bad" and "Missing one" in out["flows"]["detail"]
    inn = {s["id"]: s for s in result["lanes"][1]["steps"]}
    assert inn["callback"]["status"] == "ok" and "host.docker.internal" in inn["callback"]["sub"]
    assert inn["calls"]["status"] == "unknown"
    monkeypatch.setattr(type(settings), "kestra_password", property(lambda s: "wrong"))
    out = {s["id"]: s for s in check(db)["lanes"][0]["steps"]}
    assert out["flows"]["status"] == "bad" and "set-secret KESTRA_ADMIN_PASSWORD" in out["flows"]["fix"]
    assert "Kpass123" not in json.dumps(out) and KEY not in json.dumps(out)


def test_kestra_card_links_to_its_flow_and_hides_behind_ssh():
    admin = _client("admin")
    cards = admin.get("/api/v1/integrations", headers={"Host": "forge.example.com"}).json()
    card = next(c for group in cards.values() for c in group if c["id"] == "automation")
    assert card["flow"] == "/settings/integrations/kestra"
    assert "AUTOMATION_TOKEN" in card["settings"] and "automation.enabled" in card["settings"]


def test_ensure_kestra_secrets_writes_only_what_kestra_needs(tmp_path):
    import base64
    import subprocess
    from pathlib import Path

    script = Path(__file__).resolve().parents[1] / "scripts" / "ensure-automation-secrets.sh"
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "secrets.env").write_text("AUTOMATION_TOKEN=tok123\nPOSTGRES_PASSWORD=forge-db\n")
    for _ in range(2):  # idempotent: nothing is rotated on the second run
        subprocess.run(["bash", str(script)], check=True, env={"FORGESRE_ROOT": str(tmp_path), "PATH": "/usr/bin:/bin"}, capture_output=True)
    secrets = dict(line.split("=", 1) for line in (tmp_path / "secrets" / "secrets.env").read_text().splitlines())
    kestra = dict(line.split("=", 1) for line in (tmp_path / "secrets" / "kestra.env").read_text().splitlines())
    assert set(kestra) == {"DATASOURCES_POSTGRES_PASSWORD", "KESTRA_SERVER_BASIC_AUTH_PASSWORD", "SECRET_FORGESRE_WEBHOOK_KEY", "SECRET_FORGESRE_TOKEN"}
    assert base64.b64decode(kestra["SECRET_FORGESRE_TOKEN"]).decode() == "tok123"
    assert kestra["DATASOURCES_POSTGRES_PASSWORD"] == secrets["KESTRA_DB_PASSWORD"] != secrets["POSTGRES_PASSWORD"]
    pw = secrets["KESTRA_ADMIN_PASSWORD"]
    assert len(pw) >= 8 and any(c.isupper() for c in pw) and any(c.isdigit() for c in pw)
    assert "forge-db" not in (tmp_path / "secrets" / "kestra.env").read_text()
    assert (tmp_path / "secrets" / "kestra-db.env").read_text().strip() == f"POSTGRES_PASSWORD={secrets['KESTRA_DB_PASSWORD']}"
    assert oct((tmp_path / "secrets" / "kestra.env").stat().st_mode)[-3:] == "600"
