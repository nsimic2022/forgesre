# ForgeSRE flows for Kestra

`./forgesre automation sync` (or Automation › Automations (Kestra) › Install ForgeSRE steps) puts
these into Kestra through its API. Edit them here, not in Kestra: a sync overwrites them.

- `library/`: one ForgeSRE step per flow in namespace `forgesre`, called from your flows with the
  Subflow task (`namespace: forgesre`, `flowId: note`, `inputs: {...}`, `wait: true`).
- `templates/`: starting points in namespace `forgesre.examples`. Copy one to your own namespace
  before changing it.

Every step calls ForgeSRE back with `secret('FORGESRE_TOKEN')` (AUTOMATION_TOKEN). See docs/automation.md.
