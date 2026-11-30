"""HTTP side of automations (app.automation).

* ``/api/v1/automations``: list and manage automations from the UI. Viewers read, Engineers change.
* ``/api/v1/automation/...``: the narrow API the engine (Kestra) calls back, with the AUTOMATION_TOKEN
  Bearer. It can read one incident (safe view), add a note, set a category and report a run's result.
  Read helpers (Loki, Prometheus) are bounded and time out after 5 s. Every call is logged without the token.
"""

from __future__ import annotations

import hmac
import re
import time
from datetime import timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session, joinedload

from app import automation
from app.audit import audit
from app.db import get_db
from app.models import Automation, AutomationEvent, Incident, IncidentEvent, IncidentNote, User, utcnow
from app.settings import settings

router = APIRouter(prefix="/api/v1")
CATEGORY_RE = r"^[a-z0-9][a-z0-9_.-]{0,63}$"


def _require(permission: str):
    # Imported late: app.api imports this module's router.
    from app.api import require

    return require(permission)


def _engine(request: Request) -> str:
    """Dependency for engine callbacks: automations on and the Bearer equal to AUTOMATION_TOKEN."""
    expected = settings.automation_token
    if not settings.automation_enabled or not expected:
        raise HTTPException(status_code=404, detail="automations are off (automation.enabled and AUTOMATION_TOKEN)")
    given = (request.headers.get("authorization") or "").removeprefix("Bearer ").strip()
    if not hmac.compare_digest(given.encode(), expected.encode()):
        _log(request, "refused", 401, "Wrong or missing AUTOMATION_TOKEN")
        raise HTTPException(status_code=401, detail="bearer AUTOMATION_TOKEN required")
    return "automation"


def _log(request: Request, status: str, code: int, summary: str) -> None:
    from app.exchanges import record

    record("kestra", "in", "callback", endpoint=request.url.path[:120], peer=request.client.host if request.client else "",
           status=status, http_status=code, summary=summary[:300])


def _incident(db: Session, number: str) -> Incident:
    row = db.query(Incident).options(joinedload(Incident.asset)).filter(Incident.number == number).first()
    if row is None:
        raise HTTPException(status_code=404, detail="incident not found")
    return row


# --- Management (UI) ----------------------------------------------------------------------------------

class AutomationBody(BaseModel):
    name: str = Field(min_length=2, max_length=128)
    description: str = Field(default="", max_length=2000)
    namespace: str
    flow_id: str
    events: list[str]
    scope: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True


def _apply(row: Automation, body: AutomationBody) -> None:
    if not automation.NAME_RE.match(body.name.strip()):
        raise ValueError("name: letters, digits, spaces and . _ : -")
    automation.validate_target(body.namespace, body.flow_id)
    row.name, row.description = body.name.strip(), body.description.strip()
    row.namespace, row.flow_id = body.namespace, body.flow_id
    row.events = automation.clean_events(body.events)
    row.scope = automation.clean_scope(body.scope)
    row.enabled = body.enabled
    row.updated_at = utcnow()


@router.get("/automations")
def automations_list(db: Session = Depends(get_db), user: User = Depends(_require("read_incidents"))) -> dict[str, Any]:
    """Viewer: every automation with its last run, plus the delivery status of the last 24 h."""
    rows = db.query(Automation).order_by(Automation.name).all()
    out = []
    for row in rows:
        last = db.query(AutomationEvent).filter(AutomationEvent.automation_id == row.id).order_by(AutomationEvent.id.desc()).first()
        out.append({**automation.automation_dict(row), "last": automation.event_dict(last) if last else None})
    return {"status": automation.status(db), "automations": out, "events": list(automation.EVENTS)}


@router.post("/automations")
def automations_create(body: AutomationBody, db: Session = Depends(get_db), user: User = Depends(_require("write_play"))) -> dict[str, Any]:
    """Engineer: register a flow of the engine as an automation (the flow itself is made in Kestra)."""
    if db.query(Automation).filter(Automation.name == body.name.strip()).first():
        raise HTTPException(status_code=409, detail="an automation with this name exists")
    row = Automation(created_by=user.email)
    try:
        _apply(row, body)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    db.add(row)
    db.commit()
    audit(db, "automation.create", user.email, "automation", str(row.id), data={"name": row.name, "flow": f"{row.namespace}/{row.flow_id}"}, commit=True)
    return automation.automation_dict(row)


@router.put("/automations/{automation_id}")
def automations_update(automation_id: int, body: AutomationBody, db: Session = Depends(get_db),
                       user: User = Depends(_require("write_play"))) -> dict[str, Any]:
    row = db.get(Automation, automation_id)
    if row is None:
        raise HTTPException(status_code=404, detail="automation not found")
    clash = db.query(Automation).filter(Automation.name == body.name.strip(), Automation.id != automation_id).first()
    if clash:
        raise HTTPException(status_code=409, detail="an automation with this name exists")
    try:
        _apply(row, body)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    db.commit()
    audit(db, "automation.update", user.email, "automation", str(row.id), data={"name": row.name, "enabled": row.enabled}, commit=True)
    return automation.automation_dict(row)


@router.delete("/automations/{automation_id}")
def automations_delete(automation_id: int, db: Session = Depends(get_db), user: User = Depends(_require("write_play"))) -> dict[str, Any]:
    row = db.get(Automation, automation_id)
    if row is None:
        raise HTTPException(status_code=404, detail="automation not found")
    name = row.name
    db.query(AutomationEvent).filter(AutomationEvent.automation_id == automation_id).delete(synchronize_session=False)
    db.delete(row)
    db.commit()
    audit(db, "automation.delete", user.email, "automation", str(automation_id), data={"name": name}, commit=True)
    return {"deleted": automation_id}


@router.get("/automations/library")
def automations_library(db: Session = Depends(get_db), user: User = Depends(_require("read_incidents"))) -> dict[str, Any]:
    """Viewer: ForgeSRE's steps and templates for Kestra, and how the last sync went."""
    from app.automation_library import SYNC_KIND, flows, templates
    from app.models import Job

    last = db.query(Job).filter(Job.kind == SYNC_KIND).order_by(Job.id.desc()).first()
    return {"steps": [{k: f[k] for k in ("namespace", "id", "description")} for f in flows() if f["kind"] == "library"],
            "templates": templates(),
            "last_sync": None if last is None else {"job": last.id, "status": last.status, "error": last.error or "",
                                                    "at": last.created_at.isoformat() if last.created_at else None,
                                                    "result": (last.payload or {}).get("result")}}


@router.post("/automations/sync")
def automations_sync(db: Session = Depends(get_db), user: User = Depends(_require("write_play"))) -> dict[str, Any]:
    """Engineer: queue putting ForgeSRE's steps and templates into Kestra (background job, Kestra API)."""
    from app.automation_library import SYNC_KIND
    from app.jobs import enqueue

    if not settings.automation_enabled:
        raise HTTPException(status_code=409, detail="automations are off (./forgesre optional enable automation)")
    job = enqueue(db, SYNC_KIND, "kestra", object_type="automation", payload={"actor": user.email})
    audit(db, "automation.sync", user.email, "automation", "kestra", data={}, commit=True)
    return {"job": job.id if job else None}


@router.get("/automations/{automation_id}/events")
def automations_events(automation_id: int, limit: int = 50, db: Session = Depends(get_db),
                       user: User = Depends(_require("read_incidents"))) -> dict[str, Any]:
    row = db.get(Automation, automation_id)
    if row is None:
        raise HTTPException(status_code=404, detail="automation not found")
    events = (db.query(AutomationEvent).filter(AutomationEvent.automation_id == automation_id)
              .order_by(AutomationEvent.id.desc()).limit(max(1, min(limit, 200))).all())
    numbers = {i.id: i for i in db.query(Incident).filter(Incident.id.in_({e.incident_id for e in events if e.incident_id})).all()}
    return {"automation": automation.automation_dict(row),
            "events": [automation.event_dict(e, row, numbers.get(e.incident_id)) for e in events]}


@router.get("/incidents/{number}/automations")
def incident_automations(number: str, db: Session = Depends(get_db), user: User = Depends(_require("read_incidents"))) -> dict[str, Any]:
    """Viewer: the category automations set and what each run did (the card on the incident page)."""
    incident = _incident(db, number)
    events = db.query(AutomationEvent).filter(AutomationEvent.incident_id == incident.id).order_by(AutomationEvent.id).all()
    autos = {a.id: a for a in db.query(Automation).filter(Automation.id.in_({e.automation_id for e in events})).all()}
    return {"category": incident.category or "", "runs": [automation.event_dict(e, autos.get(e.automation_id), incident) for e in events]}


# --- Engine callbacks -----------------------------------------------------------------------------------

class NoteBody(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    automation: str = Field(default="", max_length=128)


class CategoryBody(BaseModel):
    category: str = Field(pattern=CATEGORY_RE)
    reason: str = Field(default="", max_length=1000)
    automation: str = Field(default="", max_length=128)


class ResultBody(BaseModel):
    status: str
    summary: str = Field(default="", max_length=2000)
    execution_id: str = Field(default="", max_length=128)
    steps: list[Any] = Field(default_factory=list, max_length=200)


@router.get("/automation/incidents/{number}")
def engine_incident(number: str, request: Request, db: Session = Depends(get_db), _: str = Depends(_engine)) -> dict[str, Any]:
    incident = _incident(db, number)
    _log(request, "ok", 200, f"read {number}")
    return automation.incident_view(incident)


@router.post("/automation/incidents/{number}/note")
def engine_note(number: str, body: NoteBody, request: Request, db: Session = Depends(get_db), _: str = Depends(_engine)) -> dict[str, Any]:
    incident = _incident(db, number)
    actor = f"automation:{body.automation or 'kestra'}"[:255]
    db.add(IncidentNote(incident_id=incident.id, actor=actor, body=body.text))
    db.add(IncidentEvent(incident_id=incident.id, actor="automation", kind="automation.note", data={"automation": body.automation}))
    db.commit()
    _log(request, "ok", 200, f"note on {number}")
    return {"ok": True}


@router.post("/automation/incidents/{number}/category")
def engine_category(number: str, body: CategoryBody, request: Request, db: Session = Depends(get_db),
                    _: str = Depends(_engine)) -> dict[str, Any]:
    incident = _incident(db, number)
    previous = incident.category
    incident.category = body.category
    db.add(IncidentEvent(incident_id=incident.id, actor="automation", kind="automation.category",
                         data={"automation": body.automation, "category": body.category, "previous": previous, "reason": body.reason}))
    db.commit()
    _log(request, "ok", 200, f"{number} category {body.category}")
    return {"ok": True, "category": body.category}


@router.post("/automation/events/{event_id}/result")
def engine_result(event_id: int, body: ResultBody, request: Request, db: Session = Depends(get_db),
                  _: str = Depends(_engine)) -> dict[str, Any]:
    row = db.get(AutomationEvent, event_id)
    if row is None:
        raise HTTPException(status_code=404, detail="event not found")
    try:
        automation.record_result(db, row, body.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    _log(request, "ok", 200, f"event {event_id} {row.status}")
    return automation.event_dict(row)


class ForgeAiBody(BaseModel):
    skill: str = Field(default="exchange-triage", pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    question: str = Field(default="", max_length=1000)
    categories: str = Field(default="", max_length=500)
    automation: str = Field(default="", max_length=128)


@router.post("/automation/incidents/{number}/forgeai")
def engine_forgeai(number: str, body: ForgeAiBody, request: Request, db: Session = Depends(get_db), _: str = Depends(_engine)) -> dict[str, Any]:
    """Queue ForgeAI (local model only) on the incident with a skill; the answer becomes a note and,
    with categories, may set the category. Returns at once: the model can take minutes."""
    from app.jobs import enqueue
    from app.models import ForgeAiSkill

    incident = _incident(db, number)
    if not (settings.ai_enabled and settings.llm_url):
        raise HTTPException(status_code=409, detail="ForgeAI's local model is off")
    from app.forgeai import seed_skills

    seed_skills(db)
    if db.query(ForgeAiSkill).filter_by(slug=body.skill).first() is None:
        raise HTTPException(status_code=404, detail=f"no ForgeAI skill {body.skill}")
    categories = [c.strip() for c in body.categories.split(",") if c.strip()]
    if any(not re.match(CATEGORY_RE, c) for c in categories):
        raise HTTPException(status_code=422, detail="categories: lowercase letters, digits, '.', '_', '-'")
    job = enqueue(db, "automation_forgeai", f"{incident.id}:{body.skill}", object_type="incident",
                  payload={"incident_id": incident.id, "skill": body.skill, "question": body.question,
                           "categories": categories, "automation": body.automation})
    _log(request, "ok", 200, f"forgeai {body.skill} on {number}")
    return {"queued": job.id if job else None}


@router.get("/automation/loki")
def engine_loki(query: str, request: Request, minutes: int = 15, limit: int = 100, _: str = Depends(_engine)) -> dict[str, Any]:
    """LogQL over the last ``minutes`` (at most 60), at most 200 lines; 5 s timeout."""
    from app.services import _query_loki_selector

    if not query.strip().startswith("{") or len(query) > 1000:
        raise HTTPException(status_code=422, detail="query must be a LogQL selector, at most 1000 characters")
    end = utcnow()
    started = time.monotonic()
    lines = _query_loki_selector(query, max(1, min(limit, 200)), end - timedelta(minutes=max(1, min(minutes, 60))), end)
    _log(request, "ok" if lines is not None else "error", 200, f"loki {len(lines or [])} lines in {int((time.monotonic() - started) * 1000)} ms")
    return {"ok": lines is not None, "lines": lines or []}


@router.get("/automation/prometheus")
def engine_prometheus(query: str, request: Request, _: str = Depends(_engine)) -> dict[str, Any]:
    """Instant PromQL, 5 s timeout."""
    from app.services import query_prometheus_expr

    if not query.strip() or len(query) > 1000:
        raise HTTPException(status_code=422, detail="query must be PromQL, at most 1000 characters")
    result = query_prometheus_expr(query, timeout=5.0)
    _log(request, "ok", 200, "prometheus query")
    return result
