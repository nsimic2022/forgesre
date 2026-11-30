"""ForgeSRE ↔ Kestra (automations), block by block (registered in app.flows).

Out: settings → DNS/TCP → Kestra /ping → each automation's flow exists (API with the Kestra login)
→ deliveries of the last 24 h. In: callback URL and token → calls Kestra made back → runs that
reported a result. Read-only; 3 s per call; no password, key or token is shown.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from urllib.parse import quote

import httpx
from sqlalchemy.orm import Session

from app.flows import Flow, http_step, network_steps, register, step
from app.settings import settings

STUCK_MINUTES = 15


def _auth() -> tuple[str, str] | None:
    return (settings.kestra_user, settings.kestra_password) if settings.kestra_password else None


def _flows_step(db: Session) -> dict[str, Any]:
    from app.models import Automation

    autos = db.query(Automation).filter(Automation.enabled.is_(True)).order_by(Automation.name).all()
    if not autos:
        return step("flows", "Flows", "none", "unknown", "No active automation yet (Automation page › Automations).")
    rows, missing, refused = [], [], False
    for auto in autos[:20]:
        url = f"{settings.automation_kestra_url}{settings.automation_api_prefix}/flows/{quote(auto.namespace, safe='')}/{quote(auto.flow_id, safe='')}"
        try:
            code = httpx.get(url, auth=_auth(), timeout=3.0).status_code
        except httpx.HTTPError as exc:
            code, why = 0, exc.__class__.__name__
        else:
            why = {200: "exists", 404: "missing in Kestra", 401: "Kestra refused the login"}.get(code, f"HTTP {code}")
        refused = refused or code == 401
        if code != 200:
            missing.append(auto.name)
        rows.append({"at": "", "status": "ok" if code == 200 else "error", "error": "" if code == 200 else why,
                     "subject": f"{auto.name} → {auto.namespace}/{auto.flow_id}"})
    if refused:
        return step("flows", "Flows", "login", "bad", "Kestra refused ForgeSRE's login.", rows=rows,
                    fix="./forgesre settings set-secret KESTRA_ADMIN_PASSWORD, then ./forgesre optional enable automation")
    return step("flows", "Flows", f"{len(autos) - len(missing)} of {len(autos)}", "bad" if missing else "ok",
                f"Missing in Kestra: {', '.join(missing)}." if missing else "Every active automation's flow exists in Kestra.",
                rows=rows, fix="Create the flow in Kestra with the same namespace and id, or fix them on the Automation page." if missing else "")


def _deliveries_step(db: Session) -> dict[str, Any]:
    from app.automation import status

    st = status(db)
    counts = st["last_24h"]
    failed = counts.get("failed", 0)
    total = sum(counts.values())
    fail = st["last_failure"]
    return step("deliveries", "Deliveries", f"{total} in 24 h", "unknown" if not total else ("bad" if failed else "ok"),
                (", ".join(f"{v} {k}" for k, v in sorted(counts.items())) + "." if total else "No event sent in the last 24 h."),
                rows=[{"at": fail["created_at"], "status": "failed", "error": fail["last_error"], "subject": f"{fail['event']} #{fail['id']}"}] if fail else [],
                log={"direction": "out", "kinds": ["webhook"]},
                fix="A 404 means the namespace, flow id or webhook key does not match the flow's Webhook trigger." if failed else "")


def _in_lane(db: Session) -> list[dict[str, Any]]:
    from app.exchanges import list_exchanges
    from app.models import AutomationEvent, utcnow

    steps = [step("callback", "Callback URL", settings.automation_callback_url, "ok" if settings.automation_token else "bad",
                  f"Kestra calls {settings.automation_callback_url} with the AUTOMATION_TOKEN Bearer." if settings.automation_token
                  else "AUTOMATION_TOKEN is empty, so every call back is refused.",
                  fix="" if settings.automation_token else "./update.sh creates it (then ./forgesre optional enable automation)")]
    calls = list_exchanges(db, "kestra", direction="in", limit=20)["rows"]
    refused = [c for c in calls if c["status"] != "ok"]
    steps.append(step("calls", "Calls back", f"{len(calls)} recent", "unknown" if not calls else ("bad" if calls[0]["status"] != "ok" else ("warn" if refused else "ok")),
                      (f"Last: {calls[0]['summary']} ({calls[0]['status']}); {len(refused)} of the last {len(calls)} refused." if calls
                       else "Kestra has not called ForgeSRE yet."),
                      rows=[{"at": c["at"], "status": c["status"], "error": c["summary"] if c["status"] != "ok" else "", "subject": c["summary"]} for c in calls],
                      log={"direction": "in", "kinds": ["callback"]},
                      fix="A 401 is a flow using another token than SECRET_FORGESRE_TOKEN." if refused else ""))
    since = utcnow() - timedelta(minutes=STUCK_MINUTES)
    stuck = db.query(AutomationEvent).filter(AutomationEvent.status == "sent", AutomationEvent.sent_at < since).count()
    done = db.query(AutomationEvent).filter(AutomationEvent.status.in_(["success", "warning", "error"])).count()
    steps.append(step("results", "Results", f"{done} reported", "warn" if stuck else ("ok" if done else "unknown"),
                      (f"{stuck} run(s) sent more than {STUCK_MINUTES} min ago never reported a result." if stuck
                       else f"{done} run(s) reported how they ended." if done else "No run has reported a result yet."),
                      fix="End each flow with a call to forgesre.result_url (docs/automation.md › 5)." if stuck else ""))
    return steps


def check(db: Session) -> dict[str, Any]:
    """Both directions between ForgeSRE and Kestra."""
    url = settings.automation_kestra_url
    out = [step("cfg", "Settings", "automation.enabled", "ok" if settings.automation_enabled and settings.kestra_webhook_key else "bad",
                (f"On; Kestra at {url}." if settings.kestra_webhook_key else "On, but KESTRA_WEBHOOK_KEY is empty.") if settings.automation_enabled
                else "Off (automation.enabled: false).",
                fix="" if settings.automation_enabled and settings.kestra_webhook_key else "./forgesre optional enable automation")]
    net, ok = network_steps(url, what="Kestra")
    out += net
    if ok:
        ping, _ = http_step("ping", "Kestra", url + "/ping", ok_text="Kestra answers.",
                            fix="docker compose --profile automation logs kestra")
        out.append(ping)
        if ping["status"] == "ok":
            out.append(_flows_step(db))
    out.append(_deliveries_step(db))
    return {"lanes": [{"id": "out", "title": "ForgeSRE → Kestra (incident events)", "steps": out},
                      {"id": "in", "title": "Kestra → ForgeSRE (calls back)", "steps": _in_lane(db)}]}


register(Flow(
    name="kestra", label="Automations (Kestra)", check=check, configured=lambda: bool(settings.automation_enabled),
    log_words=("automation", "kestra"), services=("core", "kestra"),
    about="How incident events reach Kestra flows and how the flows report back: settings, network, flows, deliveries, calls back and results.",
))
