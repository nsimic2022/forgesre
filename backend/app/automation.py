"""Automations: incident events sent to flows in an automation engine (Kestra), and their results.

The contract between ForgeSRE and the engine (docs/automation.md):

* ForgeSRE -> engine: for each enabled automation whose events and scope match, one POST to the
  flow's Kestra webhook with the event and a safe view of the incident (no notes, no contacts).
* engine -> ForgeSRE: calls under /api/v1/automation with the AUTOMATION_TOKEN Bearer: read the
  incident, add a note, set a category, report the run's result (app.automation_api).

Nothing here runs inside alert intake. The 30 s leader loop calls ``dispatch`` (reads new incident
events from the database and writes outbox rows); the ``automation_send`` job posts them with a
5 s timeout and retries with backoff. Shared state (cursors, outbox) lives in the database.
"""

from __future__ import annotations

import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote, urlsplit

import httpx
from sqlalchemy.orm import Session, joinedload

from app.models import Automation, AutomationCursor, AutomationEvent, Incident, IncidentEvent, utcnow
from app.settings import settings

EVENTS = ("incident.opened", "incident.acknowledged", "incident.resolved")
RESULT_STATES = ("success", "warning", "error")
SEND_KIND = "automation_send"
SEND_TIMEOUT = 5.0
MAX_ATTEMPTS = 5
BATCH = 50
SCAN_LIMIT = 500
NAME_RE = re.compile(r"^[A-Za-z0-9 _.:-]{2,128}$")
ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")
SCOPE_LISTS = ("types", "environments", "severities", "sources")


# --- Validation and matching ------------------------------------------------------------------------

def clean_scope(scope: dict[str, Any] | None) -> dict[str, Any]:
    """Validated scope: lists of asset types, environments, severities and sources (empty = any), a
    hostname regex and a title substring. Raises ValueError on a bad value."""
    raw = scope or {}
    if not isinstance(raw, dict):
        raise ValueError("scope must be an object")
    out: dict[str, Any] = {}
    for key in SCOPE_LISTS:
        values = raw.get(key) or []
        if not isinstance(values, list) or not all(isinstance(v, str) and 0 < len(v) <= 64 for v in values) or len(values) > 50:
            raise ValueError(f"scope.{key} must be a list of short strings")
        if values:
            out[key] = [v.strip() for v in values]
    hostname = str(raw.get("hostname") or "").strip()
    if hostname:
        if len(hostname) > 200:
            raise ValueError("scope.hostname is too long")
        try:
            re.compile(hostname)
        except re.error as exc:
            raise ValueError(f"scope.hostname is not a valid regex: {exc}") from exc
        out["hostname"] = hostname
    title = str(raw.get("title") or "").strip()
    if title:
        out["title"] = title[:200]
    return out


def clean_events(events: list[str] | None) -> list[str]:
    values = [e for e in (events or []) if e in EVENTS]
    if not values:
        raise ValueError(f"events must name at least one of {', '.join(EVENTS)}")
    return sorted(set(values), key=EVENTS.index)


def validate_target(namespace: str, flow_id: str) -> None:
    if not ID_RE.match(namespace or "") or not ID_RE.match(flow_id or ""):
        raise ValueError("namespace and flow id: lowercase letters, digits, '.', '_' and '-'")


def matches(automation: Automation, incident: Incident) -> bool:
    """Whether this incident is in the automation's scope (every set condition must hold)."""
    scope = automation.scope or {}
    asset = incident.asset

    def within(key: str, value: str) -> bool:
        allowed = scope.get(key)
        return not allowed or value.lower() in {a.lower() for a in allowed}

    if not within("severities", incident.severity or "") or not within("sources", incident.source or ""):
        return False
    if (scope.get("types") or scope.get("environments") or scope.get("hostname")) and asset is None:
        return False
    if asset is not None and (not within("types", asset.type or "") or not within("environments", asset.environment or "")):
        return False
    if scope.get("hostname") and not re.search(scope["hostname"], asset.hostname or "", re.IGNORECASE):
        return False
    return not scope.get("title") or scope["title"].lower() in (incident.title or "").lower()


def incident_view(incident: Incident) -> dict[str, Any]:
    """What the engine may see: no notes, no people's contacts, no evidence bodies."""
    asset = incident.asset
    labels = (incident.alert_payload or {}).get("labels") if isinstance(incident.alert_payload, dict) else None
    return {
        "number": incident.number, "title": incident.title, "severity": incident.severity, "status": incident.status,
        "source": incident.source, "category": incident.category or "",
        "started_at": incident.started_at.isoformat() if incident.started_at else None,
        "ack_at": incident.ack_at.isoformat() if incident.ack_at else None,
        "resolved_at": incident.resolved_at.isoformat() if incident.resolved_at else None,
        "labels": {str(k): str(v)[:200] for k, v in (labels or {}).items()} if isinstance(labels, dict) else {},
        "asset": None if asset is None else {
            "asset_id": asset.asset_id, "hostname": asset.hostname, "ip": asset.ip, "type": asset.type,
            "environment": asset.environment, "owner": asset.owner, "glpi_id": asset.glpi_id,
        },
    }


# --- Dispatch: incident events -> outbox ---------------------------------------------------------------

def _cursor(db: Session, name: str) -> AutomationCursor | None:
    return db.get(AutomationCursor, name)


def _set_cursor(db: Session, name: str, value: str) -> None:
    row = _cursor(db, name)
    if row is None:
        db.add(AutomationCursor(name=name, value=value))
    else:
        row.value = value


def _as_utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _new_incidents(db: Session) -> list[tuple[str, Incident]]:
    """Incident events since the cursors. The first run only sets the cursors, so history is never replayed."""
    found: list[tuple[str, Incident]] = []
    opened = _cursor(db, "incident.opened")
    if opened is None:
        top = db.query(Incident.id).order_by(Incident.id.desc()).first()
        _set_cursor(db, "incident.opened", str(top[0] if top else 0))
    else:
        rows = (db.query(Incident).options(joinedload(Incident.asset)).filter(Incident.id > int(opened.value or 0))
                .order_by(Incident.id).limit(SCAN_LIMIT).all())
        for inc in rows:
            if inc.status != "SUPPRESSED":  # a noise-filtered alarm is not an incident for automations
                found.append(("incident.opened", inc))
        if rows:
            opened.value = str(rows[-1].id)
    for event, column in (("incident.acknowledged", Incident.ack_at), ("incident.resolved", Incident.resolved_at)):
        cur = _cursor(db, event)
        if cur is None:
            _set_cursor(db, event, utcnow().isoformat())
            continue
        since = datetime.fromisoformat(cur.value)
        rows = (db.query(Incident).options(joinedload(Incident.asset)).filter(column.isnot(None), column > since)
                .order_by(column).limit(SCAN_LIMIT).all())
        found += [(event, inc) for inc in rows]
        if rows:
            cur.value = _as_utc(getattr(rows[-1], column.key)).isoformat()
    return found


def dispatch(db: Session) -> int:
    """Leader loop step: write an outbox row for every matching automation, then queue the sender.

    Returns how many rows were written. Cheap when automations are off (one settings read)."""
    if not settings.automation_enabled:
        return 0
    autos = db.query(Automation).filter(Automation.enabled.is_(True)).all()
    created = 0
    for event, incident in _new_incidents(db):
        for auto in autos:
            if event in (auto.events or []) and matches(auto, incident):
                db.add(AutomationEvent(automation_id=auto.id, incident_id=incident.id, event=event))
                created += 1
    db.commit()
    if created or db.query(AutomationEvent.id).filter(AutomationEvent.status == "pending").first():
        from app.jobs import enqueue

        enqueue(db, SEND_KIND, "outbox", object_type="automation")
    return created


# --- Sending -----------------------------------------------------------------------------------------

def callback_base() -> str:
    """Base URL Kestra uses to call back (automation.callback_url; default via Docker's host gateway)."""
    return settings.automation_callback_url


def webhook_url(auto: Automation) -> str:
    path = settings.automation_webhook_path.format(namespace=quote(auto.namespace, safe=""), flow_id=quote(auto.flow_id, safe=""),
                                                   key=quote(settings.kestra_webhook_key, safe=""))
    return settings.automation_kestra_url + path


def body_for(row: AutomationEvent, auto: Automation, incident: Incident | None) -> dict[str, Any]:
    return {"event": row.event, "event_id": row.id, "automation": auto.name,
            "incident": incident_view(incident) if incident is not None else None,
            "forgesre": {"callback": callback_base(), "result_url": f"{callback_base()}/events/{row.id}/result"}}


def _backoff(attempts: int) -> timedelta:
    return timedelta(seconds=min(900, 30 * 2 ** max(0, attempts - 1)))


def send_one(db: Session, row: AutomationEvent) -> None:
    """POST one outbox row to its flow's webhook. Failures are kept on the row and retried with backoff."""
    from app.exchanges import record

    auto = db.get(Automation, row.automation_id)
    incident = db.get(Incident, row.incident_id) if row.incident_id else None
    row.attempts += 1
    if auto is None or not settings.kestra_webhook_key:
        row.status, row.last_error = "failed", "automation deleted" if auto is None else "KESTRA_WEBHOOK_KEY is not set"
        return
    url = webhook_url(auto)
    started = time.monotonic()
    error, code, execution = "", 0, ""
    try:
        response = httpx.post(url, json=body_for(row, auto, incident), timeout=SEND_TIMEOUT)
        code = response.status_code
        if code >= 300:
            error = f"HTTP {code}" + (" (flow, namespace or key not found)" if code == 404 else "")
        else:
            try:
                execution = str((response.json() or {}).get("id") or "")[:128]
            except ValueError:
                execution = ""
    except httpx.HTTPError as exc:
        error = f"{exc.__class__.__name__}: {str(exc)[:160]}"
    ms = int((time.monotonic() - started) * 1000)
    target = f"{auto.namespace}/{auto.flow_id}"
    summary = f"{row.event} {incident.number if incident else ''}".strip()
    record("kestra", "out", "webhook", endpoint=target, peer=urlsplit(url).hostname or "", status="ok" if not error else "error",
           http_status=code, ms=ms, summary=summary if not error else f"{summary}: {error}")
    row.http_status = code
    if not error:
        row.status, row.sent_at, row.execution_id, row.last_error = "sent", utcnow(), execution, ""
        return
    row.last_error = error
    if row.attempts >= MAX_ATTEMPTS:
        row.status = "failed"
        from app.journal import report

        report(db, "automation", "send", "error", summary=f"Automation {auto.name}: {summary} was not delivered",
               detail=f"{target}: {error} after {row.attempts} attempts", object_type="automation", object_id=str(auto.id))
    else:
        row.next_at = utcnow() + _backoff(row.attempts)


def send_pending(db: Session, limit: int = BATCH) -> dict[str, int]:
    """Job handler: deliver due outbox rows (oldest first). Returns counts by outcome."""
    rows = (db.query(AutomationEvent).filter(AutomationEvent.status == "pending", AutomationEvent.next_at <= utcnow())
            .order_by(AutomationEvent.id).limit(limit).all())
    out = {"sent": 0, "retry": 0, "failed": 0}
    for row in rows:
        send_one(db, row)
        out["sent" if row.status == "sent" else "failed" if row.status == "failed" else "retry"] += 1
        db.commit()
    return out


# --- Results from the engine -----------------------------------------------------------------------------

def _clean_steps(steps: Any) -> list[dict[str, str]]:
    out = []
    for item in (steps if isinstance(steps, list) else [])[:50]:
        if isinstance(item, dict):
            status = str(item.get("status") or "").lower()
            out.append({"id": str(item.get("id") or "")[:64], "label": str(item.get("label") or item.get("id") or "")[:120],
                        "status": status if status in {"ok", "warn", "bad", "off", "unknown"} else "unknown",
                        "detail": str(item.get("detail") or "")[:500]})
    return out


def record_result(db: Session, row: AutomationEvent, body: dict[str, Any]) -> AutomationEvent:
    """The engine reports how a run ended; it shows in the incident's timeline and on the Automation page."""
    status = str(body.get("status") or "").lower()
    if status not in RESULT_STATES:
        raise ValueError(f"status must be one of {', '.join(RESULT_STATES)}")
    row.status = status
    row.summary = str(body.get("summary") or "")[:2000]
    row.steps = _clean_steps(body.get("steps"))
    if body.get("execution_id"):
        row.execution_id = str(body["execution_id"])[:128]
    row.finished_at = utcnow()
    auto = db.get(Automation, row.automation_id)
    if row.incident_id:
        db.add(IncidentEvent(incident_id=row.incident_id, actor="automation", kind="automation.run",
                             data={"automation": auto.name if auto else "", "status": status, "summary": row.summary[:500],
                                   "event_id": row.id}))
    db.commit()
    return row


CATEGORY_LINE = re.compile(r"(?im)^\s*\**category\**\s*[:=]\s*\**\s*([a-z0-9][a-z0-9_.-]{0,63})")


def run_forgeai(db: Session, payload: dict[str, Any]) -> dict[str, Any]:
    """Job handler (LLM lane): ask ForgeAI with the automation's skill, write the answer as a note, and set the
    category when the answer names one of the allowed ones. Local model only; never a cloud call."""
    from app import forgeai
    from app.models import IncidentNote

    incident = db.get(Incident, int(payload["incident_id"]))
    if incident is None:
        return {"status": "gone"}
    categories = [str(c) for c in payload.get("categories") or []]
    question = str(payload.get("question") or "What is most likely wrong, and what should the operator check first?")
    if categories:
        question += f"\nStart the answer with one line 'Category: <one of {', '.join(categories)}>'."
    name = str(payload.get("automation") or "kestra")
    try:
        call = forgeai.run(db, "ask", incident, skill_slug=str(payload["skill"]), actor=f"automation:{name}", question=question)
        status, reason = call.status, call.reason or call.status
        answer = str(call.answer.get("answer") or "") if isinstance(call.answer, dict) and call.status in {"trial", "used"} else ""
    except (LookupError, ValueError) as exc:
        status, reason, answer = "error", str(exc), ""
    if not answer:
        # a rejected answer (invented facts) is not written as a note: only the reason
        db.add(IncidentNote(incident_id=incident.id, actor=f"forgeai:{payload['skill']}",
                            body=f"ForgeAI could not answer for automation {name}: {reason}"[:2000]))
        db.commit()
        return {"status": status, "category": ""}
    found = CATEGORY_LINE.search(answer)
    category = found.group(1).lower() if found and found.group(1).lower() in categories else ""
    db.add(IncidentNote(incident_id=incident.id, actor=f"forgeai:{payload['skill']}", body=answer[:4000]))
    if category:
        previous = incident.category
        incident.category = category
        db.add(IncidentEvent(incident_id=incident.id, actor="automation", kind="automation.category",
                             data={"automation": name, "category": category, "previous": previous, "reason": f"ForgeAI {payload['skill']}"}))
    db.commit()
    return {"status": status, "category": category}


def event_dict(row: AutomationEvent, auto: Automation | None = None, incident: Incident | None = None) -> dict[str, Any]:
    return {"id": row.id, "automation": auto.name if auto else None, "automation_id": row.automation_id,
            "incident": incident.number if incident else None, "event": row.event, "status": row.status,
            "attempts": row.attempts, "http_status": row.http_status, "last_error": row.last_error,
            "execution_id": row.execution_id, "summary": row.summary, "steps": row.steps or [],
            "created_at": row.created_at.isoformat() if row.created_at else None,
            "sent_at": row.sent_at.isoformat() if row.sent_at else None,
            "finished_at": row.finished_at.isoformat() if row.finished_at else None}


def automation_dict(auto: Automation) -> dict[str, Any]:
    return {"id": auto.id, "name": auto.name, "description": auto.description, "engine": auto.engine, "namespace": auto.namespace,
            "flow_id": auto.flow_id, "events": auto.events or [], "scope": auto.scope or {}, "enabled": auto.enabled,
            "created_by": auto.created_by, "updated_at": auto.updated_at.isoformat() if auto.updated_at else None}


def status(db: Session) -> dict[str, Any]:
    """For doctor, the CLI and the Automation page: on/off, automations, and the last 24 h of events."""
    since = utcnow() - timedelta(days=1)
    rows = db.query(AutomationEvent).filter(AutomationEvent.created_at >= since).all()
    counts: dict[str, int] = {}
    for row in rows:
        counts[row.status] = counts.get(row.status, 0) + 1
    last_failed = (db.query(AutomationEvent).filter(AutomationEvent.status == "failed")
                   .order_by(AutomationEvent.id.desc()).first())
    return {"enabled": settings.automation_enabled, "kestra_url": settings.automation_kestra_url,
            "token_set": bool(settings.automation_token), "key_set": bool(settings.kestra_webhook_key),
            "automations": db.query(Automation).count(),
            "active": db.query(Automation).filter(Automation.enabled.is_(True)).count(), "last_24h": counts,
            "last_failure": event_dict(last_failed) if last_failed else None}
