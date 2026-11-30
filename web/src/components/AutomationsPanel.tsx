import { useCallback, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { getJson, postJson, putJson } from "../lib/api";
import { clock } from "../lib/format";
import { useRoleRank } from "../lib/me";
import { Card, Chip } from "./ui";

export type RunStep = { id: string; label: string; status: "ok" | "warn" | "bad" | "off" | "unknown"; detail: string };
export type AutomationRun = {
  id: number; automation: string | null; incident: string | null; event: string; status: string; attempts: number;
  last_error: string; summary: string; steps: RunStep[]; created_at: string | null; finished_at: string | null;
};
type Scope = { types?: string[]; environments?: string[]; severities?: string[]; sources?: string[]; hostname?: string; title?: string };
type Automation = {
  id: number; name: string; description: string; namespace: string; flow_id: string; events: string[]; scope: Scope;
  enabled: boolean; last: AutomationRun | null;
};
type Status = { enabled: boolean; kestra_url: string; automations: number; active: number; last_24h: Record<string, number> };
type Data = { status: Status; automations: Automation[]; events: string[] };
export type Template = { key: string; name: string; description: string; namespace: string; flow_id: string; events: string[]; scope: Scope };
type Library = {
  steps: { namespace: string; id: string; description: string }[];
  templates: Template[];
  last_sync: { job: number; status: string; error: string; at: string | null; result: { failed: number; flows: { flow: string; status: string; detail: string }[] } | null } | null;
};

const DOT: Record<string, string> = { ok: "var(--ok)", warn: "var(--warn)", bad: "var(--crit)", off: "var(--faint)", unknown: "var(--faint)" };
const TONE: Record<string, "ok" | "warn" | "crit" | "off" | "info"> = {
  success: "ok", warning: "warn", error: "crit", failed: "crit", sent: "info", pending: "off",
};
const WORD: Record<string, string> = {
  success: "Done", warning: "Done with warnings", error: "Failed in the flow", failed: "Not delivered", sent: "Running", pending: "Waiting",
};

/** The steps a run reported, as a row of coloured dots (same colours as the Flow pages). */
export function StepDots({ steps }: { steps: RunStep[] }) {
  if (!steps.length) return null;
  return (
    <span className="row" style={{ gap: 4 }} role="list" aria-label="Steps">
      {steps.map((s) => (
        <i key={s.id + s.label} role="listitem" aria-label={`${s.label}: ${s.status}`} title={`${s.label}${s.detail ? ` — ${s.detail}` : ""}`}
          style={{ width: 10, height: 10, borderRadius: "50%", background: DOT[s.status] ?? DOT.unknown, display: "inline-block" }} />
      ))}
    </span>
  );
}

export function RunLine({ run, showAutomation }: { run: AutomationRun; showAutomation?: boolean }) {
  return (
    <div className="cell-stack" style={{ borderTop: "1px solid var(--border)", paddingTop: 8, gap: 4 }}>
      <div className="row" style={{ justifyContent: "space-between", gap: 8 }}>
        <span>{showAutomation ? <b>{run.automation} · </b> : null}{run.event}{run.incident ? <> · <Link to={`/incidents/${encodeURIComponent(run.incident)}`}>{run.incident}</Link></> : null}</span>
        <Chip tone={TONE[run.status] ?? "off"}>{WORD[run.status] ?? run.status}</Chip>
      </div>
      {run.summary ? <span className="small">{run.summary}</span> : null}
      {run.last_error && run.status !== "success" ? <span className="small" style={{ color: "var(--crit)" }}>{run.last_error}</span> : null}
      <span className="row small faint" style={{ gap: 10 }}><StepDots steps={run.steps} />{clock(run.finished_at ?? run.created_at)}</span>
    </div>
  );
}

function scopeText(scope: Scope): string {
  const parts = [
    scope.types?.length ? `type ${scope.types.join(", ")}` : "",
    scope.environments?.length ? `env ${scope.environments.join(", ")}` : "",
    scope.severities?.length ? `severity ${scope.severities.join(", ")}` : "",
    scope.sources?.length ? `from ${scope.sources.join(", ")}` : "",
    scope.hostname ? `host ~ ${scope.hostname}` : "",
    scope.title ? `title has "${scope.title}"` : "",
  ].filter(Boolean);
  return parts.length ? parts.join(" · ") : "every incident";
}

const list = (v: string) => v.split(",").map((x) => x.trim()).filter(Boolean);
const EMPTY = { name: "", description: "", namespace: "", flow_id: "", events: ["incident.opened"], types: "", environments: "", severities: "", sources: "", hostname: "", title: "" };

function fromTemplate(t: Template): typeof EMPTY {
  return { ...EMPTY, name: t.name, description: t.description, namespace: t.namespace, flow_id: t.flow_id, events: t.events,
    types: (t.scope.types ?? []).join(", "), hostname: t.scope.hostname ?? "" };
}

function NewAutomation({ events, templates, onDone }: { events: string[]; templates: Template[]; onDone: () => void }) {
  const [form, setForm] = useState(EMPTY);
  const [error, setError] = useState("");
  const set = (key: keyof typeof EMPTY) => (e: { target: { value: string } }) => setForm({ ...form, [key]: e.target.value });
  const save = () => {
    setError("");
    const scope = { types: list(form.types), environments: list(form.environments), severities: list(form.severities),
      sources: list(form.sources), hostname: form.hostname.trim(), title: form.title.trim() };
    postJson("/api/v1/automations", { name: form.name, description: form.description, namespace: form.namespace.trim(),
      flow_id: form.flow_id.trim(), events: form.events, scope, enabled: true })
      .then(() => (setForm(EMPTY), onDone()))
      .catch((e: Error) => setError(e.message));
  };
  const field = (key: keyof typeof EMPTY, label: string, hint = "") => (
    <label className="cell-stack" style={{ gap: 4 }}>
      <span className="small">{label}</span>
      <input className="search" aria-label={label} value={form[key] as string} onChange={set(key)} placeholder={hint} />
    </label>
  );
  return (
    <Card title="New automation">
      {templates.length ? (
        <label className="row small" style={{ gap: 8 }}>
          <span>From template</span>
          <select aria-label="From template" defaultValue="" onChange={(e) => {
            const t = templates.find((x) => x.key === e.target.value);
            setForm(t ? fromTemplate(t) : EMPTY);
          }}>
            <option value="">None (my own flow)</option>
            {templates.map((t) => <option key={t.key} value={t.key}>{t.name}</option>)}
          </select>
        </label>
      ) : null}
      <span className="small faint">Build the flow in Kestra first (namespace and id as below, a Webhook trigger with key {"{{ secret('FORGESRE_WEBHOOK_KEY') }}"}),
        or pick a template that "Install ForgeSRE steps" put into Kestra.</span>
      <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fill, minmax(220px, 1fr))", gap: 10 }}>
        {field("name", "Name", "Exchange triage")}
        {field("namespace", "Kestra namespace", "forgesre.examples")}
        {field("flow_id", "Kestra flow id", "exchange_triage")}
        {field("description", "Description")}
      </div>
      <div className="row" style={{ gap: 14, flexWrap: "wrap" }} role="group" aria-label="Runs on">
        {events.map((ev) => (
          <label key={ev} className="row small" style={{ gap: 6 }}>
            <input type="checkbox" checked={form.events.includes(ev)}
              onChange={(e) => setForm({ ...form, events: e.target.checked ? [...form.events, ev] : form.events.filter((x) => x !== ev) })} />
            {ev}
          </label>
        ))}
      </div>
      <span className="small faint">Scope: leave empty for any. Lists are comma-separated.</span>
      <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fill, minmax(220px, 1fr))", gap: 10 }}>
        {field("types", "Asset types", "Windows Server")}
        {field("environments", "Environments", "Production")}
        {field("severities", "Severities", "HIGH, CRITICAL")}
        {field("sources", "Sources", "zabbix, prometheus")}
        {field("hostname", "Hostname (regex)", "^exch")}
        {field("title", "Title contains")}
      </div>
      {error ? <div className="banner error" role="alert">{error}</div> : null}
      <div><button className="btn primary" type="button" onClick={save} disabled={!form.name || !form.namespace || !form.flow_id || !form.events.length}>Save automation</button></div>
    </Card>
  );
}

function OneAutomation({ auto, canEdit, onChanged }: { auto: Automation; canEdit: boolean; onChanged: () => void }) {
  const [runs, setRuns] = useState<AutomationRun[] | null>(null);
  const [sure, setSure] = useState(false);
  const [error, setError] = useState("");
  const toggle = () => putJson(`/api/v1/automations/${auto.id}`, { ...auto, enabled: !auto.enabled }).then(onChanged).catch((e: Error) => setError(e.message));
  const remove = () => getJson(`/api/v1/automations/${auto.id}`, { method: "DELETE" }).then(onChanged).catch((e: Error) => setError(e.message));
  const showRuns = () => (runs ? setRuns(null) : getJson<{ events: AutomationRun[] }>(`/api/v1/automations/${auto.id}/events`).then((d) => setRuns(d.events)));
  return (
    <section className="card" style={{ gap: 8, minWidth: 0 }} aria-label={auto.name}>
      <div className="row" style={{ justifyContent: "space-between" }}>
        <h3 style={{ margin: 0, fontSize: 15 }}>{auto.name}</h3>
        <Chip tone={auto.enabled ? "ok" : "off"}>{auto.enabled ? "On" : "Off"}</Chip>
      </div>
      {auto.description ? <span className="small muted">{auto.description}</span> : null}
      <span className="small mono">{auto.namespace}/{auto.flow_id}</span>
      <span className="small">On {auto.events.join(", ")} · {scopeText(auto.scope)}</span>
      {auto.last ? <RunLine run={auto.last} /> : <span className="small faint">Never ran.</span>}
      {error ? <div className="banner error" role="alert">{error}</div> : null}
      <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
        <button className="btn" type="button" onClick={() => void showRuns()}>{runs ? "Hide runs" : "Runs"}</button>
        {canEdit ? <button className="btn" type="button" onClick={() => void toggle()}>{auto.enabled ? "Turn off" : "Turn on"}</button> : null}
        {canEdit ? (sure
          ? <button className="btn" style={{ color: "var(--crit)" }} type="button" onClick={() => void remove()}>Delete for good</button>
          : <button className="btn" type="button" onClick={() => setSure(true)}>Delete</button>) : null}
      </div>
      {runs ? (runs.length ? runs.map((r) => <RunLine key={r.id} run={r} />) : <span className="small faint">No runs yet.</span>) : null}
    </section>
  );
}

/**
 * Automation › Automations (Kestra): the flows ForgeSRE calls on incident events and what they did.
 * Engineers add, switch and delete them here; the flows themselves are built in Kestra.
 */
export function AutomationsPanel() {
  const [data, setData] = useState<Data | null>(null);
  const [error, setError] = useState("");
  const rank = useRoleRank();
  const [lib, setLib] = useState<Library | null>(null);
  const [syncNote, setSyncNote] = useState("");
  const load = useCallback(() => {
    getJson<Data>("/api/v1/automations").then(setData).catch((e: Error) => setError(e.message));
    // the library is extra: the page still works without it
    getJson<Library>("/api/v1/automations/library")
      .then((d) => setLib(Array.isArray(d?.steps) && Array.isArray(d?.templates) ? d : null))
      .catch(() => setLib(null));
  }, []);
  useEffect(() => void load(), [load]);
  const install = () => {
    setSyncNote("");
    postJson<{ job: number | null }>("/api/v1/automations/sync", {})
      .then((d) => setSyncNote(`Queued (job ${d.job ?? "?"}). Reload in a moment to see the result.`))
      .catch((e: Error) => setSyncNote(e.message));
  };
  const last = lib?.last_sync;
  const st = data?.status;
  const counts = st ? Object.entries(st.last_24h).map(([k, v]) => `${v} ${WORD[k]?.toLowerCase() ?? k}`).join(", ") : "";
  return (
    <>
      {error ? <div className="banner error" role="alert">{error}</div> : null}
      <Card title="Automations (Kestra)" actions={rank >= 3 ? <Link className="btn" to="/settings/integrations/kestra">Flow and log</Link> : null}>
        {!data && !error ? <span className="muted">Loading…</span> : null}
        {st ? (
          <span className="small">
            {st.enabled ? <>On · {st.active} of {st.automations} active · last 24 h: {counts || "nothing sent"}</>
              : <>Off. An Admin switches it on with <code className="mono">./forgesre optional enable automation</code>.</>}
          </span>
        ) : null}
        <span className="small faint">
          Each automation is a Kestra flow ForgeSRE calls when an incident in its scope opens, is acknowledged or is resolved. The result shows
          on the incident. Engineers build flows in Kestra (127.0.0.1:8085 on the server, over an SSH tunnel).
        </span>
        {lib ? (
          <span className="small">
            ForgeSRE steps for Kestra: {lib.steps.length} (namespace <code className="mono">forgesre</code>), templates: {lib.templates.length}.{" "}
            {last ? <>Last install: {last.status}{last.result ? `, ${last.result.failed} failed` : ""}{last.error ? ` — ${last.error}` : ""} · {clock(last.at)}</> : "Not installed yet."}
          </span>
        ) : null}
        {lib && rank >= 2 ? (
          <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
            <button className="btn" type="button" onClick={install} disabled={!st?.enabled}>Install ForgeSRE steps in Kestra</button>
            {syncNote ? <span className="small" role="status">{syncNote}</span> : null}
          </div>
        ) : null}
      </Card>
      <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fill, minmax(320px, 1fr))", gap: 16 }}>
        {(data?.automations ?? []).map((a) => <OneAutomation key={a.id} auto={a} canEdit={rank >= 2} onChanged={() => void load()} />)}
      </div>
      {data && !data.automations.length ? <Card><span className="muted">No automation yet.</span></Card> : null}
      {data && rank >= 2 ? <NewAutomation events={data.events} templates={lib?.templates ?? []} onDone={() => void load()} /> : null}
    </>
  );
}

/** Incident page: the category an automation set and each run's result. Hidden when there is none. */
export function IncidentAutomations({ number }: { number: string }) {
  const [data, setData] = useState<{ category: string; runs: AutomationRun[] } | null>(null);
  useEffect(() => {
    getJson<{ category: string; runs: AutomationRun[] }>(`/api/v1/incidents/${encodeURIComponent(number)}/automations`).then(setData).catch(() => setData(null));
  }, [number]);
  const runs = Array.isArray(data?.runs) ? data.runs : [];
  const category = typeof data?.category === "string" ? data.category : "";
  if (!runs.length && !category) return null;
  return (
    <Card title="Automations" actions={category ? <Chip tone="info">{category}</Chip> : null}>
      {runs.map((r) => <RunLine key={r.id} run={r} showAutomation />)}
    </Card>
  );
}
