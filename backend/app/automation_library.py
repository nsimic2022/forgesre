"""ForgeSRE's flows for Kestra (app/kestra_flows): the step library and the templates, and putting them
into Kestra through its API (job ``automation_sync``, Engineer or ``./forgesre automation sync``).

A sync creates missing flows and overwrites changed ones; flows outside namespaces ``forgesre`` and
``forgesre.examples`` are never touched. 10 s per call, Kestra login from KESTRA_ADMIN_PASSWORD.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import httpx
import yaml
from sqlalchemy.orm import Session

from app.settings import settings

ROOT = Path(__file__).resolve().parent / "kestra_flows"
OWN_NAMESPACES = ("forgesre", "forgesre.examples")
SYNC_KIND = "automation_sync"
TIMEOUT = 10.0


def flows() -> list[dict[str, Any]]:
    """Every flow file: path, namespace, id, description, labels and the YAML source."""
    out = []
    for path in sorted(ROOT.glob("*/*.yml")):
        source = path.read_text(encoding="utf-8")
        data = yaml.safe_load(source) or {}
        out.append({"file": f"{path.parent.name}/{path.name}", "kind": path.parent.name, "namespace": str(data.get("namespace") or ""),
                    "id": str(data.get("id") or ""), "description": " ".join(str(data.get("description") or "").split()),
                    "labels": {str(k): str(v) for k, v in (data.get("labels") or {}).items()}, "source": source})
    return out


def templates() -> list[dict[str, Any]]:
    """Templates as the UI offers them: what to fill in the New automation form."""
    out = []
    for f in flows():
        if f["kind"] != "templates":
            continue
        labels = f["labels"]
        types = [t.strip() for t in labels.get("forgesre.types", "").split(",") if t.strip()]
        out.append({"key": labels.get("forgesre.template") or f["id"], "name": f["id"].replace("_", " ").capitalize(),
                    "description": f["description"], "namespace": f["namespace"], "flow_id": f["id"],
                    "events": [e.strip() for e in labels.get("forgesre.events", "incident.opened").split(",") if e.strip()],
                    "scope": {k: v for k, v in {"types": types, "hostname": labels.get("forgesre.hostname", "")}.items() if v}})
    return out


def _auth() -> tuple[str, str] | None:
    return (settings.kestra_user, settings.kestra_password) if settings.kestra_password else None


def sync(db: Session) -> dict[str, Any]:
    """Job handler: put every ForgeSRE flow into Kestra (create or update). Per-flow result; one journal line."""
    from app.exchanges import record
    from app.journal import report

    base = f"{settings.automation_kestra_url}{settings.automation_api_prefix}/flows"
    rows = []
    for f in flows():
        if f["namespace"] not in OWN_NAMESPACES:
            rows.append({"flow": f"{f['namespace']}/{f['id']}", "status": "skipped", "detail": "not a ForgeSRE namespace"})
            continue
        target = f"{base}/{quote(f['namespace'], safe='')}/{quote(f['id'], safe='')}"
        started = time.monotonic()
        try:
            exists = httpx.get(target, auth=_auth(), timeout=TIMEOUT)
            if exists.status_code == 200:
                response = httpx.put(target, content=f["source"].encode(), headers={"Content-Type": "application/x-yaml"}, auth=_auth(), timeout=TIMEOUT)
                action = "updated"
            elif exists.status_code == 404:
                response = httpx.post(base, content=f["source"].encode(), headers={"Content-Type": "application/x-yaml"}, auth=_auth(), timeout=TIMEOUT)
                action = "created"
            else:
                response, action = exists, "checked"
            ok = response.status_code < 300 and action != "checked"
            detail = action if ok else f"HTTP {response.status_code}: {response.text[:200]}"
            code = response.status_code
        except httpx.HTTPError as exc:
            ok, detail, code = False, f"{exc.__class__.__name__}", 0
        record("kestra", "out", "sync", endpoint=f"{f['namespace']}/{f['id']}", peer=urlsplit(base).hostname or "",
               status="ok" if ok else "error", http_status=code, ms=int((time.monotonic() - started) * 1000), summary=f"sync {f['file']}: {detail}")
        rows.append({"flow": f"{f['namespace']}/{f['id']}", "status": "ok" if ok else "error", "detail": detail})
    failed = [r for r in rows if r["status"] == "error"]
    report(db, "automation", "sync", "error" if failed else "ok",
           summary=f"ForgeSRE flows in Kestra: {len(rows) - len(failed)} of {len(rows)} in place",
           detail="; ".join(f"{r['flow']}: {r['detail']}" for r in failed)[:2000])
    db.commit()
    return {"flows": rows, "failed": len(failed)}
