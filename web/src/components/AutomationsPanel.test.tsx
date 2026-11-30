import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AutomationsPanel, IncidentAutomations } from "./AutomationsPanel";

const run = {
  id: 7, automation: "Exchange triage", incident: "INC-1043", event: "incident.opened", status: "success", attempts: 1, last_error: "",
  summary: "Transport: retry queue 340", steps: [{ id: "loki", label: "Event log", status: "ok", detail: "" }, { id: "ai", label: "ForgeAI", status: "warn", detail: "slow" }],
  created_at: "2026-11-30T10:00:00Z", finished_at: "2026-11-30T10:00:20Z",
};
const listing = {
  status: { enabled: true, kestra_url: "http://127.0.0.1:8085", automations: 1, active: 1, last_24h: { success: 3, failed: 1 } },
  events: ["incident.opened", "incident.acknowledged", "incident.resolved"],
  automations: [{ id: 1, name: "Exchange triage", description: "", namespace: "forgesre.examples", flow_id: "exchange_triage",
    events: ["incident.opened"], scope: { types: ["Windows Server"], hostname: "^exch" }, enabled: true, last: run }],
};

const library = {
  steps: [{ namespace: "forgesre", id: "note", description: "Add a note" }],
  templates: [{ key: "exchange-triage", name: "Exchange triage", description: "Exchange alarm triage", namespace: "forgesre.examples",
    flow_id: "exchange_triage", events: ["incident.opened"], scope: { types: ["Windows Server"], hostname: "^exch" } }],
  last_sync: null,
};

describe("Automations panel", () => {
  let calls: { method: string; url: string; body?: unknown }[];
  beforeEach(() => {
    calls = [];
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      calls.push({ method: init?.method ?? "GET", url, body: init?.body ? JSON.parse(String(init.body)) : undefined });
      const body = url === "/api/v1/me" ? { email: "e@x", role: "engineer", name: "E" }
        : url === "/api/v1/automations" ? listing
        : url === "/api/v1/automations/library" ? library
        : url === "/api/v1/automations/sync" ? { job: 42 }
        : url.endsWith("/automations") ? { category: "transport", runs: [run] } : {};
      return new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });
    }));
  });
  afterEach(() => (cleanup(), vi.unstubAllGlobals()));

  it("lists automations with scope and last run, and lets an engineer add one", async () => {
    render(<MemoryRouter><AutomationsPanel /></MemoryRouter>);
    const card = await screen.findByRole("region", { name: "Exchange triage" });
    expect(card.textContent).toContain("forgesre.examples/exchange_triage");
    expect(card.textContent).toContain("type Windows Server · host ~ ^exch");
    expect(card.textContent).toContain("Transport: retry queue 340");
    expect(screen.getByRole("listitem", { name: "ForgeAI: warn" })).toBeTruthy();
    expect(screen.getByText(/3 done, 1 not delivered/)).toBeTruthy();
    fireEvent.change(await screen.findByLabelText("Name"), { target: { value: "SQL triage" } });
    fireEvent.change(screen.getByLabelText("Kestra namespace"), { target: { value: "forgesre.examples" } });
    fireEvent.change(screen.getByLabelText("Kestra flow id"), { target: { value: "sql_triage" } });
    fireEvent.change(screen.getByLabelText("Severities"), { target: { value: "HIGH, CRITICAL" } });
    fireEvent.click(screen.getByRole("button", { name: "Save automation" }));
    await waitFor(() => expect(calls.some((c) => c.method === "POST")).toBe(true));
    const post = calls.find((c) => c.method === "POST")!;
    expect(post.url).toBe("/api/v1/automations");
    expect(post.body).toMatchObject({ name: "SQL triage", flow_id: "sql_triage", events: ["incident.opened"], scope: { severities: ["HIGH", "CRITICAL"] } });
  });

  it("fills the form from a template and queues the Kestra install", async () => {
    render(<MemoryRouter><AutomationsPanel /></MemoryRouter>);
    expect(await screen.findByText(/ForgeSRE steps for Kestra: 1/)).toBeTruthy();
    fireEvent.change(screen.getByLabelText("From template"), { target: { value: "exchange-triage" } });
    expect((screen.getByLabelText("Kestra flow id") as HTMLInputElement).value).toBe("exchange_triage");
    expect((screen.getByLabelText("Asset types") as HTMLInputElement).value).toBe("Windows Server");
    expect((screen.getByLabelText("Hostname (regex)") as HTMLInputElement).value).toBe("^exch");
    fireEvent.click(screen.getByRole("button", { name: "Install ForgeSRE steps in Kestra" }));
    expect(await screen.findByText(/Queued \(job 42\)/)).toBeTruthy();
    expect(calls.some((c) => c.method === "POST" && c.url === "/api/v1/automations/sync")).toBe(true);
  });

  it("asks before deleting", async () => {
    render(<MemoryRouter><AutomationsPanel /></MemoryRouter>);
    fireEvent.click(await screen.findByRole("button", { name: "Delete" }));
    expect(calls.some((c) => c.method === "DELETE")).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "Delete for good" }));
    await waitFor(() => expect(calls.some((c) => c.method === "DELETE" && c.url === "/api/v1/automations/1")).toBe(true));
  });

  it("shows the category and runs on the incident page", async () => {
    render(<MemoryRouter><IncidentAutomations number="INC-1043" /></MemoryRouter>);
    expect(await screen.findByText("transport")).toBeTruthy();
    expect(screen.getByText("Transport: retry queue 340")).toBeTruthy();
    expect(calls.some((c) => c.url === "/api/v1/incidents/INC-1043/automations")).toBe(true);
  });
});
