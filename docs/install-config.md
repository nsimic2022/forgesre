# ForgeSRE install and configuration

Operator manual for a **single Ubuntu host**. A vCenter VM is the usual lab. ForgeSRE is an appliance: Docker Compose and **host networking**.

Repository: https://github.com/nsimic2022/forgesre (`main`).

| Chapter | What it covers |
|---|---|
| [1. What you install](#1-what-you-install) | Containers and ports |
| [2. Sizing](#2-sizing) | CPU, RAM, disk |
| [3. vCenter guest](#3-vcenter-guest) | VM settings and open-vm-tools |
| [4. Host preparation](#4-host-preparation) | apt, Docker, clone |
| [5. First install](#5-first-install) | `./install.sh` (new VM only) |
| [6. Open the UI](#6-open-the-ui) | URLs and firewall |
| [6a. Hardening the server](#6a-hardening-the-server) | SSH keys, firewall, updates, what not to change |
| [7. Verify the appliance](#7-verify-the-appliance) | `./forgesre doctor` vs `test` vs `verify` |
| [8. Configuration files](#8-configuration-files) | `.env`, YAML, secrets |
| [9. `config/forgesre.yml`](#9-configforgesreyml) | Features |
| [10. `.env`](#10-env) | Deployment (ports, profiles) |
| [11. `secrets/secrets.env`](#11-secretssecretsenv) | Passwords and tokens (plaintext) |
| [11a. Changing passwords](#11a-changing-passwords) | Edit secrets → recreate containers |
| [12. Operator CLI](#12-operator-cli) | Everyday `./forgesre` commands |
| [13. Advanced CLI](#13-advanced-cli) | Logs, rebuild Core, LLM profile, git pull |
| [14. Updates](#14-updates) | Existing VM after `git pull` |
| [15. Optional local LLM](#15-optional-local-llm) | Download into `data/models/model.gguf`, activate profile `ai` + `ai.enabled` — details: [`llm.md`](llm.md) |
| [16. Troubleshooting](#16-troubleshooting) | Common failures |

Day-to-day product work (users, inventory, incidents, email): [`operator-handbook.md`](operator-handbook.md).  
How to read a test report: [`verify.md`](verify.md).  
CLI index: [`cli.md`](cli.md).

---

## 1. What you install

| Piece | Role | Listens |
|---|---|---|
| Core (FastAPI + UI) | Product UI and API | `0.0.0.0:8080` (changeable) |
| Grafana | Graphs | host port `3000` |
| PostgreSQL | ForgeSRE database | `127.0.0.1:5432` |
| Prometheus | Metrics | `127.0.0.1:9090` |
| snmp_exporter | SNMP walks | `127.0.0.1:9116` |
| Alertmanager | Alert webhook → incidents | `127.0.0.1:9093` |
| Loki | Log store (localhost only) | `127.0.0.1:3100` (`/ready`) |
| Alloy | Demo Core logs + device syslog | UI `127.0.0.1:12345`; syslog **UDP/TCP 514** on the host |
| llama.cpp (optional) | Local LLM | `127.0.0.1:8088` |
| NetBox (default on) | DCIM/IPAM; Core read-sync | host port `8001` |
| LibreNMS (default on) | Discovery SNMP identify; snmp_exporter still scrapes | host port `8000` |

From a laptop you open **Core :8080**, **Grafana :3000**, **NetBox :8001**, and **LibreNMS :8000**. Everything else stays on localhost on the VM.

AI is read-only. It never SSH-es, never runs playbooks, never writes NetBox.

---

## 2. Sizing

Installer preflight:

- 2 CPU (4 is more comfortable)
- 4 GB RAM (8 GB recommended; bundled NetBox adds ~1–2 GB)
- 10 GB free disk (40 GB recommended)
- Ubuntu Server 22.04 or 24.04 LTS
- Outbound internet on first install (GitHub + container registries)

Nested virtualization is **not** required.

---

## 3. vCenter guest

Create a VM from an Ubuntu Server 22.04 or 24.04 ISO (or a golden template).

| Setting | Value |
|---|---|
| Guest OS | Ubuntu Linux (64-bit) |
| vCPU | 2 (4 better) |
| Memory | 8 GB recommended |
| Disk | 40 GB thin is enough for a lab |
| NIC | VMXNET3 on the **management** network |
| Firmware | BIOS or EFI |
| Nested HV | Off |

Give the VM a **static IP** (or a DHCP reservation). Laptops use `http://<VM-IP>:8080`, not `127.0.0.1`.

On a VMware guest, install tools so the hypervisor can see the VM cleanly:

```bash
sudo apt install -y open-vm-tools
sudo systemctl enable --now open-vm-tools
systemctl status vmtoolsd
```

Do not install Kubernetes, snap MicroK8s, or extra reverse proxies for V0.x.

---

## 4. Host preparation

Run as **root**, or prefix every command with `sudo`. This is the path used on the Ubuntu appliance:

```bash
apt update
apt upgrade -y
apt autoremove -y
apt install -y ca-certificates curl git docker.io docker-compose-v2
systemctl enable --now docker
usermod -aG docker "$USER"
```

Log out and back in (so the docker group applies), then:

```bash
docker info
docker compose version
timedatectl   # optional: timedatectl set-timezone Europe/Belgrade
```

Clone **main**:

```bash
git clone https://github.com/nsimic2022/forgesre.git
cd forgesre
```

If `docker info` still needs `sudo`, `./install.sh` and Compose still work via `sudo docker compose`.

---

## 5. First install

**New VM only.** Do not re-run this on a box that already has `secrets/secrets.env`.

Install copies [`.env.example`](../.env.example) → `.env` and [`secrets/secrets.example.env`](../secrets/secrets.example.env) → `secrets/secrets.env`, then fills generated passwords (comments/groups kept). Manual lab without install: copy those two templates yourself; never put real passwords in git.

Non-interactive lab:

```bash
./install.sh --non-interactive --profile standard --port 8080
```

Guided wizard:

```bash
./install.sh
```

| Flag | Meaning |
|---|---|
| `--non-interactive` | No prompts; use flags/defaults |
| `--profile standard\|full-ai` | Standard = no LLM download. `full-ai` downloads Qwen3 4B (2.5 GB) and starts llama.cpp |
| `--timezone ZONE` | Default `Europe/Belgrade` |
| `--data-dir PATH` | Default `./data` |
| `--port N` | Core UI/API port (default `8080`) |
| `--enable-ai yes\|no` | `yes` downloads the GGUF. ForgeRCA still works without it |
| `--enable-discovery yes\|no` | Default yes |
| `--discovery-cidrs 10.20.30.0/24,10.10.0.0/24` | Ranges LibreNMS may discover (`lnms config nets`). ForgeSRE never scans networks itself; see [discovery.md](discovery.md) |
| `--netbox-url URL` | Point Core at an **external** NetBox; bundled still starts unless you stop it |
| `--offline` | Do not pull images |

After install, verify:

```bash
./forgesre test
./forgesre doctor
```

The local LLM is **optional**. A standard profile does not download a GGUF. On this box later, use `./forgesre fetch-llm` — do **not** re-run `./install.sh` to add AI. Where the file lands and how to activate: [§15](#15-optional-local-llm) and [`llm.md`](llm.md).

---

## 6. Open the UI

Credentials: `installation-report.md` and `secrets/secrets.env`.

From a laptop use the **VM IP**:

- ForgeSRE: `http://<VM-IP>:8080`
- Grafana: `http://<VM-IP>:3000` (user `admin`; sign-in required unless `GRAFANA_ANONYMOUS=true`, see §10)
- NetBox: `http://<VM-IP>:8001` (user `admin`, email `admin@forgesre.local`; password in `secrets/secrets.env`)
- LibreNMS: `http://<VM-IP>:8000` (Discovery SNMP Identify; token `LIBRENMS_API_TOKEN`)

```bash
sudo ufw allow OpenSSH
sudo ufw allow 8080/tcp
sudo ufw allow 3000/tcp
sudo ufw allow 8001/tcp
sudo ufw allow 514/udp
sudo ufw allow 514/tcp
sudo ufw enable
```

514 is device syslog into Alloy (BSD / RFC3164). Do not open Prometheus `:9090`, Alertmanager `:9093`, Loki `:3100`, or Alloy's own UI `:12345` — those stay on `127.0.0.1`.

Also allow those ports on the vCenter / NSX / physical firewall toward the management network only.

First-hour path:

```bash
./forgesre demo
./forgesre demo-rca
```

Then in the UI: Dashboard **Run demo** (top right) → pick Linux HighCPU → incident on `forge-demo-01` (DEMO pill) → Who to call. `./forgesre demo-reset` lowers the demo gauges when you are done.

---

## 6a. Hardening the server

Do these steps by hand, one at a time, on a working appliance. Before you start, run
`sudo ./forgesre security`; run it again at the end. The check only reads: it changes nothing
and says for every finding what to do. Keep a second SSH session open until a new login works.

**1. SSH with keys only.** From your laptop: `ssh-copy-id user@VM-IP`, then log in with the key.
On the server:

```bash
sudo tee /etc/ssh/sshd_config.d/10-forgesre.conf >/dev/null <<'EOF'
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
EOF
sudo sshd -t && sudo systemctl reload ssh
```

The name starts with `10-` on purpose: sshd keeps the first value it reads, and Ubuntu's
`50-cloud-init.conf` often turns passwords back on. Test a new login before you close the old one.

**2. Firewall (ufw), only from the management network.** Replace `10.0.0.0/24` with your
management network and the device network for syslog. Allow SSH first, then enable:

```bash
sudo ufw allow from 10.0.0.0/24 to any port 22 proto tcp
sudo ufw allow from 10.0.0.0/24 to any port 8080 proto tcp   # UI and webhooks (443 and 80 with HTTPS)
sudo ufw allow from 10.0.0.0/24 to any port 3000 proto tcp   # Grafana
sudo ufw allow from 10.0.0.0/24 to any port 8001 proto tcp   # NetBox
sudo ufw allow from 10.0.0.0/24 to any port 8000 proto tcp   # LibreNMS, when on
sudo ufw allow from 10.20.0.0/16 to any port 514             # device syslog, TCP and UDP
sudo ufw default deny incoming
sudo ufw default allow outgoing
sudo ufw enable
```

Keep outgoing traffic allowed: ForgeSRE polls devices (ping, SNMP, APIs) and sends mail and chat.
Prometheus, Alertmanager, Loki, Postgres, the LLM and docker-ro already listen on 127.0.0.1 only;
`./forgesre security` reports it if one of them is ever open to the network. The optional mailbox
(25, 993, Roundcube 8081) is published by Docker, which writes its own rules ahead of ufw: limit
it on the outer firewall, or keep the mailbox off.

**3. fail2ban** blocks addresses that keep guessing SSH: `sudo apt-get install fail2ban` (the
default `sshd` jail is enough).

**4. Security updates.** `sudo apt-get install unattended-upgrades` and
`sudo dpkg-reconfigure -plow unattended-upgrades`. It installs Ubuntu security fixes only; Docker
and ForgeSRE are updated by you (`./forgesre update`). After a kernel fix the check shows
*Restart needed*: `sudo reboot` at a quiet time; ForgeSRE comes back by itself.

**5. File permissions.** `chmod 700 secrets data/backups` and
`chmod 600 secrets/secrets.env installation-report.md` (install sets these; the check reports drift).

**6. Optional: auditd** records who read or changed the secrets:
`sudo apt-get install auditd` and
`sudo auditctl -w "$PWD/secrets" -p rwa -k forgesre-secrets` (persist it in `/etc/audit/rules.d/forgesre.rules`).

**Do not do these on a ForgeSRE server.** They are common in generic hardening guides and
scripts, but break the appliance or bring nothing:

| Change | Why not |
|---|---|
| `net.ipv4.ip_forward = 0` | Docker needs forwarding for its networks (docker-ro, mailbox) |
| A global `umask 027` | Files written by `./forgesre update` can become unreadable for Prometheus, Grafana and Loki |
| `userns-remap` in Docker's `daemon.json` | Containers may no longer read their bind-mounted files and data |
| `ufw default deny outgoing` | Polling, mail, chat and LLM downloads stop |
| AIDE or rkhunter over `/var/lib/docker` | Image layers change at every update: slow scans and false alarms |
| Disabling `snmpd` | Only if no one monitors this server over SNMP (LibreNMS can) |
| Running a hardening script with "apply all" | Review each change; use the check above and these steps instead |

---

## 7. Verify the appliance

Three commands. They do not replace each other.

| Command | What it is |
|---|---|
| `./forgesre doctor` | Short lights (same as System Health). HEALTHY or DEGRADED |
| `./forgesre test` | Long appliance report: host, files, Compose, HTTP, login, APIs |
| `./forgesre verify` | Live **inventory** path (ICMP / exporter / SNMP → Prometheus). Not doctor, not test. |

```bash
./forgesre test
./test.sh                 # same
./forgesre doctor
./forgesre verify
```

The test writes Markdown + JSON under `data/reports/forgesre-test-<timestamp>.*` and prints the table. Exit code `1` only when a check **FAIL**s. **SKIP** means the feature is off (LLM, mailbox, SMTP). **WARN** is degraded but usable.

Details: [`verify.md`](verify.md).

---

## 8. Configuration files

Three files. Do not merge `.env` and `secrets/secrets.env`.

| File | Purpose | Git |
|---|---|---|
| `.env` (repo root) | Deployment: ports, data dir, compose profiles, generated monitoring paths. Install also mirrors some NetBox/Postgres passwords here for Compose `${VAR}` interpolation. | ignored (example [`.env.example`](../.env.example) is committed) |
| `config/forgesre.yml` | Discovery, NetBox URL, AI/RCA, Loki, Grafana, SMTP host | ignored (example is committed) |
| `secrets/secrets.env` | Secrets: passwords and tokens. **Plaintext** for Docker / Postgres / NetBox / Grafana / SMTP — not bcrypt hashes. | ignored, mode `600` (example [`secrets/secrets.example.env`](../secrets/secrets.example.env) is committed) |

Templates:

```bash
cp .env.example .env
cp secrets/secrets.example.env secrets/secrets.env
chmod 700 secrets && chmod 600 secrets/secrets.env
cp config/forgesre.example.yml config/forgesre.yml
```

`./install.sh` (new VM only) copies the `.env` and secrets examples, then fills generated passwords. Do not re-run install on a live box.

Do not commit `config/forgesre.yml`, `.env`, or `secrets/secrets.env`. Do not paste secrets into tickets. Core reads the live YAML, not the example.

```bash
./forgesre config
```

After editing YAML, recreate Core (settings load at process start):

```bash
docker compose up -d --force-recreate core
# after code or Dockerfile changes:
docker compose build core
docker compose up -d core
```

After editing generated Prometheus/Alertmanager YAML:

```bash
curl -fsS -X POST http://127.0.0.1:9090/-/reload
```

---

## 9. `config/forgesre.yml`

Only keys Core reads are listed. Prometheus / Alertmanager / Loki URLs, `GRAFANA_PORT` and `FORGESRE_HTTP_PORT` come from `docker-compose.yml` + `.env`, not this file.

```yaml
system:
  timezone: Europe/Belgrade
  log_level: info
  cookie_secure: false  # true when Core is behind HTTPS (or FORGESRE_COOKIE_SECURE=1)

inventory:
  provider: local       # local | netbox
  netbox:
    enabled: true
    mode: bundled          # only "disabled" is read (turns NetBox sync off)
    url: "http://127.0.0.1:8001"
  # zabbix / glpi: optional read-only sources — see zabbix.md and glpi.md
  # tokens stay in secrets/secrets.env

discovery:
  enabled: true
  mode: semi-automatic   # new LibreNMS devices: listed (semi-automatic), added (automatic), manual

monitoring:
  snmp:
    enabled: true
    exporter_url: http://127.0.0.1:9116
    module: if_mib

logging:
  loki:
    enabled: true

grafana:
  enabled: true

ai:
  enabled: false
  llm:
    mode: disabled      # bundled | external | disabled
    url: http://127.0.0.1:8088/v1
    model: local
  rca:
    window_minutes: 30
    max_log_lines: 20

notifications:
  email:
    enabled: false
    host: smtp.example.local
    port: 587
    from: forgesre@example.local
    tls: true
    # Gmail: smtp.gmail.com  Outlook/M365: smtp.office365.com
```

- **Discovery** reads LibreNMS's device list; ForgeSRE does not scan networks ([discovery.md](discovery.md)). Only **Add devices › One device** asks the one address typed.
- **RCA** works with `ai.enabled: false`. Set `ai.enabled: true` only with a local OpenAI-compatible endpoint or a GGUF.
- Discovery ranges live in LibreNMS: `./forgesre discovery nets CIDR …`.
- Changing `SNMP_COMMUNITY` needs `./forgesre render-monitoring`.

---

## 10. `.env`

**Where:** repo root (next to `docker-compose.yml`).  
**What for:** deployment — ports, data directory, compose profiles, generated Prometheus/Alertmanager/SNMP paths.  
**Template:** [`.env.example`](../.env.example) (English `#` comments; variables grouped by service — `# --- Postgres ---`, `# --- NetBox ---`, etc.).

Written by `./install.sh` from the example. Full key list and comments live in the example file; the live file is gitignored.

| Group (`# --- … ---`) | Examples | Used for |
|---|---|---|
| Appliance | `FORGESRE_VERSION`, `FORGESRE_DATA`, `FORGESRE_HTTP_PORT`, … | Paths, labels, Core listen port |
| Compose profiles | `COMPOSE_PROFILES`, `FORGESRE_LLM_THREADS` | Optional `ai` / `mailbox` |
| Postgres | `POSTGRES_PASSWORD` | Compose `${VAR}` mirror — canonical in `secrets/secrets.env` |
| Grafana | `GRAFANA_PORT`, `GRAFANA_ADMIN_PASSWORD` | Grafana listen port + Compose password mirror |
| Grafana | `GRAFANA_ANONYMOUS` (`false`) | `true`: anyone who reaches the Grafana port sees every dashboard as Viewer, without a sign-in. ForgeSRE's wall screen (NOC › Wall screen) does not need it. Doctor shows yellow while it is on |
| Prometheus | `PROMETHEUS_RETENTION` (`15d`) | How long metrics are kept: 7d 15d 30d 60d 90d 180d 365d. **Shorter deletes older data for good.** Apply with `docker compose up -d prometheus` (a restart keeps the old value); doctor's Prometheus row shows the value in use |
| NetBox | `NETBOX_PORT`, `NETBOX_URL`, `NETBOX_*` | Bundled NetBox port/URL + Compose secret mirrors |
| Generated monitoring | `PROMETHEUS_CONFIG`, `ALERTMANAGER_CONFIG`, … | Under `FORGESRE_DATA` |
| Optional mailbox | `MAIL_DOMAIN`, … (commented) | When `./forgesre mailbox` is enabled |

Start the bundled LLM container later with `COMPOSE_PROFILES=ai` (or `./forgesre fetch-llm`) then:

```bash
docker compose --profile ai up -d llm
curl -fsS http://127.0.0.1:8088/v1/models
```

Details: [`llm.md`](llm.md).

---

## 11. `secrets/secrets.env`

**Where:** `secrets/secrets.env` (directory mode `700`, file mode `600`).  
**What for:** passwords and tokens consumed by containers and Core.  
**Template:** [`secrets/secrets.example.env`](../secrets/secrets.example.env) (English `#` comments grouped by service — `# --- Postgres ---`, `# --- NetBox ---`, …; placeholder empty/example values only — never real secrets in git).

### Plaintext vs bcrypt (check the code)

| Value | Stored as | Where |
|---|---|---|
| Everything in `secrets/secrets.env` | **Plaintext** env strings | File on disk → Docker `env_file` / Core bind-mount |
| Postgres / Grafana / NetBox Django / SMTP / SNMP / `SECRET_KEY` / tokens | **Plaintext** in that file | Containers read them as env |
| ForgeSRE UI users (including the install admin after first boot) | **bcrypt** hash | Postgres table `users.password_hash` (`backend/app/seed.py` hashes `FORGESRE_ADMIN_PASSWORD` once when the email row is missing) |

Do **not** treat `FORGESRE_ADMIN_PASSWORD` or `NETBOX_SUPERUSER_PASSWORD` in the secrets file as hashes — they are plaintext for first boot / CLI fallback / NetBox container env.

| Group (`# --- … ---`) | Keys | Used for |
|---|---|---|
| Postgres | `POSTGRES_PASSWORD` | ForgeSRE DB + Core `DATABASE_URL` |
| ForgeSRE Core | `FORGESRE_ADMIN_EMAIL`, `FORGESRE_ADMIN_PASSWORD`, `SECRET_KEY`, `ALERTMANAGER_WEBHOOK_TOKEN` | First-boot admin seed, sessions, HTTP SD / webhook |
| Grafana | `GRAFANA_ADMIN_PASSWORD` | Bundled Grafana admin |
| SMTP | `SMTP_USERNAME`, `SMTP_PASSWORD` (+ optional mailbox bind keys) | Email when YAML enables it |
| Changes | `CHANGES_WEBHOOK_TOKEN` (generated by install) | Bearer for `POST /api/v1/changes` from CI/CD and scripts ([ui.md](ui.md#what-changed-before-an-incident)) |
| Chat | `SLACK_WEBHOOK_URL`, `TEAMS_WEBHOOK_URL`, `DISCORD_WEBHOOK_URL` (empty = off) | Incident messages when `notifications.chat.<channel>.enabled` is true ([settings.md](settings.md#chat-channels-slack-microsoft-teams-discord)) |
| SNMP | `SNMP_COMMUNITY` | Discovery + snmp_exporter |
| NetBox | `NETBOX_SUPERUSER_*`, `NETBOX_DB_PASSWORD`, `NETBOX_REDIS_PASSWORD`, `NETBOX_SECRET_KEY`, `NETBOX_API_TOKEN`, `SUPERUSER_API_TOKEN`, `NETBOX_API_TOKEN_PEPPER`, `API_TOKEN_PEPPER_1` | Bundled NetBox UI/API |
| Zabbix | `ZABBIX_URL`, `ZABBIX_API_TOKEN`, `ZABBIX_WEBHOOK_TOKEN` | Optional read-only host import + webhook ([zabbix.md](zabbix.md)) |
| GLPI | `GLPI_URL`, `GLPI_APP_TOKEN`, `GLPI_USER_TOKEN` | Optional read-only Computer / NetworkEquipment import ([glpi.md](glpi.md)) |
| LibreNMS | `LIBRENMS_API_TOKEN`, `LIBRENMS_APP_KEY`, `APP_KEY`, `LIBRENMS_DB_*`, `LIBRENMS_ADMIN_PASSWORD` | Discovery SNMP Identify. **Always double-quote** `LIBRENMS_API_TOKEN` and `LIBRENMS_APP_KEY` (UI token is `id\|secret`; APP_KEY is `base64:…`). See below. |
| Optional mailbox | `MAILBOX_*` (commented) | Local mailserver when enabled |

**LibreNMS token / APP_KEY — how to type them.** LibreNMS → Settings → API Access shows the token **once**, in the form `2|plainSecret`. Keep the `|`. One line, exact key name, double quotes, no wrap:

```bash
LIBRENMS_API_TOKEN="2|plainSecretFromTheOrangeBox"
LIBRENMS_APP_KEY="base64:...."
APP_KEY="base64:...."
```

Wrong: `librenms_api_token=`, `LIBRENMS_API_TOKEN=2|abc` (unquoted), or the token on the next line. `./forgesre update` rewrites this file (`scripts/librenms_dotenv.py`) and must **keep** those quotes. Appliance scripts never `source` this file (`scripts/dotenv_export.py` parses `KEY=value`); an unquoted `|` is still a bash pipe if you source it by hand.

```bash
./forgesre secrets-check
```

---

## 11a. Changing passwords

1. Edit `secrets/secrets.env` (keep mode `600`). If Compose interpolates the same key from `.env`, update that mirror too (or run `./forgesre update` / `scripts/ensure-netbox-secrets.sh` for NetBox keys).
2. Recreate affected containers, for example:

```bash
docker compose up -d --force-recreate postgres core
docker compose up -d --force-recreate netbox netbox-redis
docker compose up -d --force-recreate grafana
```

3. **ForgeSRE UI admin (`FORGESRE_ADMIN_PASSWORD`):** changing the file after first boot does **not** update Postgres. Seed only creates the user when that email is absent. Change the password in **Administration → users**, or delete the user row and recreate Core so seed runs again. If the CLI still uses the secrets-file fallback (no `./forgesre login` session), keep `FORGESRE_ADMIN_PASSWORD` matching the password you actually type.
4. **Grafana admin (`GRAFANA_ADMIN_PASSWORD`):** Grafana reads the variable only on its first start. Use `./forgesre settings set-secret GRAFANA_ADMIN_PASSWORD`: it saves both copies (`secrets.env`, `.env`) and changes the stored password in the running Grafana. Sign in as `admin`.
5. **NetBox UI (`NETBOX_SUPERUSER_PASSWORD`):** first boot creates the Django superuser. Changing the env later may not rewrite an existing NetBox user — rotate inside the NetBox UI at `:8001` when needed, then keep secrets in sync for documentation/CLI.
6. **Postgres / Redis data passwords:** changing them after volumes exist usually requires aligning the DB role password with the new secret (or a controlled reset). Prefer rotating before production data lands, or follow a deliberate Postgres `ALTER USER` + recreate path. Never re-run `./install.sh` on a live box (it regenerates secrets).

Container logs (`docker logs`, `./forgesre logs`) are capped at 3 files of 20 MB per container
(`x-logging` in `docker-compose.yml`); older lines are dropped. Long-term logs are in Loki.

---

## 12. Operator CLI

From the clone directory. `./forgesre help` is the index. `./forgesre help <command>` has examples (`./forgesre help quit` for leaving the prompt). `./f` is the same CLI. TAB completes names.

```bash
./forgesre                 # prompt; then journal / incidents / doctor / test / quit
./forgesre help quit
./forgesre login
./forgesre whoami
./forgesre doctor
./forgesre test
./forgesre status
./forgesre logs core
./forgesre config
./forgesre assets
./forgesre snmp
./forgesre sd
./forgesre incidents
./forgesre history --days 90
./forgesre jobs
./forgesre journal
./forgesre demo
./forgesre demo-reset
./forgesre secrets-check
./forgesre render-monitoring
./forgesre backup
./forgesre backup --no-secrets
./forgesre backup --include-models
./forgesre restore data/backups/backup_YYYYMMDDTHHMMSSZ --yes
./forgesre version
```

Full list and debug recipes: [`cli.md`](cli.md).

---

## 13. Advanced CLI

Recipes (logs, rebuild Core, LLM profile, git pull): [`cli.md`](cli.md) § Advanced CLI. LLM debug: [`llm.md`](llm.md) §8.

Do not run `./install.sh` again on a live box. `config/forgesre.yml` is gitignored — edit it on the VM, then recreate Core.

---

## 14. Updates

Existing VM after new commits land on `main`:

```bash
git checkout main
git pull origin main
./forgesre update
./forgesre test
./forgesre secrets-check
./forgesre snmp
```

`./forgesre update` = doctor (warn ok) → backup → render-monitoring → NetBox secrets → LibreNMS secrets → compose pull (unless `--offline`, or when image pins in `docker-compose.yml` are unchanged) / `up -d` (including **snmp-exporter** on `127.0.0.1:9116`, **NetBox** on `:8001`, and **LibreNMS** on `:8000`; Core `--build` skipped when Dockerfile/backend/agents/frontend are unchanged) → wait for NetBox / LibreNMS `/login` (migrations can take several minutes; doctor stays yellow until then) → doctor. Lab: `./forgesre update --offline` skips image pull. llama.cpp is pinned (`server-b11718`); a day-2 update does not re-download it unless that pin changes in git. It does **not** regenerate passwords. Host backup dumps Postgres via `docker compose exec postgres` (no sqlalchemy on the host). A backup failure is a clear error; update still starts the stack.

Platform backup files: `data/backups/backup_YYYYMMDDTHHMMSSZ/forgesre.tar.gz` (one folder per run). Restore is not silent — `./forgesre restore FOLDER` prints the plan; add `--yes` after `docker compose stop core`, then `./forgesre update`. Administration can create/import the same archives (admin session only). Details: [`operator-handbook.md`](operator-handbook.md) (Platform backup).

---

## 15. Optional local LLM

ForgeRCA (Python) always runs. The local model only **rewrites prose**. Skip this on a 4 GB VM. Full implementation guide (hardware, jobs, debug CLI, external `/v1`): [`llm.md`](llm.md).

Not stored in git. Default is **Qwen3 4B Q4_K_M** (2.5 GB). Settings › RCA / AI has a catalog (Qwen3 4B/8B, Llama 3.1 8B, Qwen2.5 7B/14B), Hugging Face links, file import and the switch between installed models; `./forgesre fetch-llm --model ID` does the same from the shell. Ollama is not the product default. Mailbox stays opt-in (`./forgesre mailbox`); `COMPOSE_PROFILES=ai` does not turn mail on.

### Where the file lands

Compose always loads **one** file named `model.gguf`:

```text
$FORGESRE_DATA/models/model.gguf
```

Default `$FORGESRE_DATA` is `./data` (from `.env`). Check:

```bash
ls -lah ./data/models/
```

A `wget -O model.gguf` in the **clone root** does not count. The container argument is `-m /models/model.gguf` (volume `${FORGESRE_DATA:-./data}/models`).

### Download

On an existing install (`scripts/fetch-llm.sh`, same as `./forgesre fetch-llm`):

```bash
./forgesre fetch-llm
```

Without `--download-only` this also **activates**: `COMPOSE_PROFILES=ai` in `.env`, `ai.enabled: true` and `ai.llm.mode: bundled` in **`config/forgesre.yml`** (not the example), starts service `llm` on `127.0.0.1:8088`, recreates Core.

Download only (no Compose / YAML changes):

```bash
./forgesre fetch-llm --download-only
```

**Lab / 8 GB RAM** — Qwen3-4B Q4_K_M (~2.5 GB), still in `scripts/fetch-llm.sh --help`:

```bash
mkdir -p data/models
wget -O data/models/model.gguf \
  https://huggingface.co/Qwen/Qwen3-4B-GGUF/resolve/main/Qwen3-4B-Q4_K_M.gguf
./forgesre fetch-llm --offline
```

`--offline` skips Hugging Face; the file must already exist and be larger than 1 GB. Override URL: `FORGESRE_LLM_URL='https://…' ./forgesre fetch-llm`.

Need **~6 GB RAM** free for the default 4B, ~10 GB for 8B models, ~16 GB for 14B. Do not re-run `./install.sh` just to add AI.

### Activate

If `fetch-llm` already ran without `--download-only`, skip to the wait/`doctor` block. Otherwise:

1. `.env`: `COMPOSE_PROFILES=ai` (or `ai,mailbox` only if mailbox is already enabled).
2. Live `config/forgesre.yml` (gitignored; copy keys from [`config/forgesre.example.yml`](../config/forgesre.example.yml) if `ai:` is missing):

```yaml
ai:
  enabled: true
  llm:
    mode: bundled          # bundled | external | disabled
    url: http://127.0.0.1:8088/v1
    model: local
    timeout_seconds: 90    # lab 4B; raise toward 600 only for slow 14B CPU
```

3. Start llama.cpp and reload Core:

```bash
docker compose --profile ai up -d llm
docker compose up -d --force-recreate core
```

4. Wait until `:8088` answers (first GGUF load is minutes), then doctor:

```bash
curl -fsS http://127.0.0.1:8088/v1/models
./forgesre doctor          # llm: ok
./forgesre test
```

Without a model, ForgeRCA still runs. Cloud LLMs are not required. Do not commit the GGUF or the live YAML.

---

## 16. Troubleshooting

| Symptom | What to do |
|---|---|
| Preflight: port in use | `./install.sh --port 8081` or free 8080 |
| Grafana 3000 busy | Change `GRAFANA_PORT` in `.env`, recreate Grafana |
| `docker info` denied | `usermod -aG docker "$USER"` then re-login, or use sudo |
| Clone URL fails | Use `https://github.com/nsimic2022/forgesre.git` (slash after `.com`) |
| UI only on the VM | You used `127.0.0.1` from the laptop, or 8080 is blocked |
| Core UI/API not reachable on :8080 | Unauthenticated `GET /api/v1/health` failed — Core is down or the port is wrong, not a missing webhook. `curl -fsS http://127.0.0.1:8080/api/v1/health` then `docker compose logs core --tail=80`. Webhook token is only for `/api/v1/system/doctor` after Core answers. |
| Core will not start | Shipped default `SECRET_KEY` / token. Put real values in secrets |
| SNMP empty `[]` | No Network device with an IP yet |
| Doctor snmp paused (no SNMP targets) | No Network device + IP yet — yellow, not DOWN. Do not add devices just to un-pause. Overall stays healthy for snmp. |
| Doctor / Health NetBox paused | Wrong if the bundled UI on `:8001` is up. UI up + API 403 is **warn** (yellow). First-boot (UI down) is **starting**. Recreate netbox+core after secrets. Core is a token on the NetBox superuser (`NETBOX_SUPERUSER_NAME`), not a UI login. |
| Doctor snmp error | `docker compose up -d snmp-exporter && ./forgesre snmp` |
| LLM download / :8088 down | `docker compose --profile ai up -d llm` then wait for the GGUF to load |
| Re-install wiped logins | `./install.sh` regenerates secrets; use `update` on a live box |
| Redis `:6379` already in use | Bundled NetBox binds Redis on `127.0.0.1:6379` (host network). Stop the other Redis, or do not run a second one on the VM |
| NetBox `manifest unknown` / image not found | Docker Hub has no `netboxcommunity/netbox:v4.4-3.2.0`. Current pin is `v4.6.9-5.0.2` (Granian, same Redis/Postgres env). `git pull origin main && ./forgesre update`. First NetBox pull is large and slow. |
| NetBox first boot yellow | Django migrations can take several minutes. Doctor stays **yellow** until `http://127.0.0.1:8001/login/` answers — wait, do not fake green. `docker compose logs --tail=80 netbox` |
| Mailbox 25 / 993 | Optional `./forgesre mailbox` uses a **bridge** network and publishes inbound SMTP **TCP/25**, IMAP **TCP/993**, Roundcube `:8081`. Free those ports on the VM; many ISPs/clouds block port 25 |

```bash
docker compose logs --tail 80 core
./forgesre test
./forgesre doctor
```
