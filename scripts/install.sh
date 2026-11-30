#!/usr/bin/env bash
# ForgeSRE installer. Host needs Docker, Compose, Bash, Git.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

OFFLINE=0
NONINTERACTIVE=0
PROFILE="${FORGESRE_PROFILE:-standard}"
TIMEZONE="${FORGESRE_TIMEZONE:-Europe/Belgrade}"
DATA_DIR="${FORGESRE_DATA:-./data}"
HTTP_PORT="${FORGESRE_HTTP_PORT:-8080}"
BUNDLED_PROM="yes"
BUNDLED_GRAFANA="yes"
ENABLE_LOKI="yes"
ENABLE_AI="no"
ENABLE_DISCOVERY="yes"
DISCOVERY_CIDRS="${FORGESRE_DISCOVERY_CIDRS:-}"
ENABLE_NETBOX="yes"
NETBOX_URL="${FORGESRE_NETBOX_URL:-http://127.0.0.1:8001}"
NETBOX_TOKEN="${NETBOX_API_TOKEN:-}"
NETBOX_MODE="bundled"
# Bundled NetBox and LibreNMS are optional Compose profiles; on unless --netbox no / --librenms no.
BUNDLED_NETBOX="${FORGESRE_INSTALL_NETBOX:-yes}"
BUNDLED_LIBRENMS="${FORGESRE_INSTALL_LIBRENMS:-yes}"
# Nightly backup timer (systemd): on for new installs, --backup-schedule no to skip.
BACKUP_SCHEDULE="${FORGESRE_INSTALL_BACKUP_SCHEDULE:-02:30}"
# Apply helper (systemd path unit): Settings › Server may change .env and restart containers.
APPLY_HELPER="${FORGESRE_INSTALL_APPLY_HELPER:-yes}"
# HTTPS front (Caddy, self-signed certificate until you add your own): on for new installs.
ENABLE_HTTPS="${FORGESRE_INSTALL_HTTPS:-yes}"

usage() {
  cat <<'EOF'
Usage: ./install.sh [--offline] [--non-interactive] [options]

Options:
  --offline              Do not pull images
  --non-interactive      Use flags/defaults, no prompts
  --profile standard|full-ai   full-ai downloads Qwen3 4B GGUF, 2.5 GB (not stored in git)
  --timezone ZONE
  --data-dir PATH
  --port N
  --enable-ai yes|no     Download GGUF and start llama.cpp (yes). RCA works without it.
  --enable-discovery yes|no
  --discovery-cidrs CIDR[,CIDR]  Ranges LibreNMS may discover (ForgeSRE never scans itself)
  --netbox-url URL      External NetBox; bundled still starts unless you stop it
  --netbox yes|no       Bundled NetBox (default yes; no with --netbox-url or when you do not need it)
  --librenms yes|no     Bundled LibreNMS for discovery (default yes)
  --backup-schedule HH:MM|no  Nightly backup time (default 02:30); later ./forgesre backup schedule
  --apply-helper yes|no       Let Settings › Server change .env and restart containers (default yes)
  --https yes|no        HTTPS on port 443 with a self-signed certificate (default yes); later:
                        ./forgesre https on|only|off|cert
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --offline) OFFLINE=1; shift ;;
    --non-interactive) NONINTERACTIVE=1; shift ;;
    --profile) PROFILE="$2"; shift 2 ;;
    --timezone) TIMEZONE="$2"; shift 2 ;;
    --data-dir) DATA_DIR="$2"; shift 2 ;;
    --port) HTTP_PORT="$2"; shift 2 ;;
    --enable-ai) ENABLE_AI="$2"; shift 2 ;;
    --enable-discovery) ENABLE_DISCOVERY="$2"; shift 2 ;;
    --discovery-cidrs) DISCOVERY_CIDRS="$2"; shift 2 ;;
    --netbox-url) NETBOX_URL="$2"; ENABLE_NETBOX="yes"; NETBOX_MODE="external"; BUNDLED_NETBOX="no"; shift 2 ;;
    --netbox) BUNDLED_NETBOX="$2"; shift 2 ;;
    --librenms) BUNDLED_LIBRENMS="$2"; shift 2 ;;
    --https) ENABLE_HTTPS="$2"; shift 2 ;;
    --backup-schedule) BACKUP_SCHEDULE="$2"; shift 2 ;;
    --apply-helper) APPLY_HELPER="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown argument: $1" >&2; usage; exit 1 ;;
  esac
done

if [[ "$PROFILE" == "3" || "$PROFILE" == "full-ai" || "$PROFILE" == "full_ai" ]]; then
  PROFILE="full-ai"
  ENABLE_AI="yes"
elif [[ "$PROFILE" == "2" || "$PROFILE" == "standard" ]]; then
  PROFILE="standard"
fi

dc() {
  if docker info >/dev/null 2>&1; then
    docker compose "$@"
  elif command -v sudo >/dev/null; then
    sudo docker compose "$@"
  else
    echo "Docker daemon is not accessible." >&2
    exit 1
  fi
}

need_cmd() {
  command -v "$1" >/dev/null 2>&1
}

preflight() {
  echo
  echo "FORGESRE PREFLIGHT"
  local fail=0
  if need_cmd docker; then echo "Docker                ✓"; else echo "Docker                ✗"; fail=1; fi
  if docker compose version >/dev/null 2>&1 || sudo docker compose version >/dev/null 2>&1; then
    echo "Docker Compose        ✓"
  else
    echo "Docker Compose        ✗"; fail=1
  fi
  if docker info >/dev/null 2>&1 || sudo docker info >/dev/null 2>&1; then
    echo "Docker daemon         ✓"
  else
    echo "Docker daemon         ✗"; fail=1
  fi
  local cpus ram_gb disk_gb
  cpus="$(nproc)"
  ram_gb="$(awk '/MemTotal/ {printf "%.0f", $2/1024/1024}' /proc/meminfo)"
  disk_gb="$(df -BG --output=avail . | tail -1 | tr -dc 0-9)"
  if [[ "${cpus}" -ge 2 ]]; then echo "CPU                   ✓  (${cpus} cores)"; else echo "CPU                   ✗  need >= 2 cores"; fail=1; fi
  if [[ "${ram_gb}" -ge 4 ]]; then echo "Memory                ✓  (${ram_gb} GB)"; else echo "Memory                ✗  need >= 4 GB"; fail=1; fi
  local need_disk=10
  if [[ "$ENABLE_AI" == "yes" ]]; then need_disk=20; fi
  if [[ "${disk_gb}" -ge "$need_disk" ]]; then echo "Disk                  ✓  (${disk_gb} GB free)"; else echo "Disk                  ✗  need >= ${need_disk} GB"; fail=1; fi
  if command -v ss >/dev/null 2>&1 && ss -lnt 2>/dev/null | awk '{print $4}' | grep -qE ":${HTTP_PORT}$"; then
    echo "Ports                 ✗  Port ${HTTP_PORT} is already in use."
    echo
    echo "ERROR"
    echo "Port ${HTTP_PORT} is already in use."
    echo "Run: ./doctor.sh"
    echo "or choose another port."
    fail=1
  else
    echo "Ports                 ✓  ${HTTP_PORT}"
  fi
  if [[ "$fail" -ne 0 ]]; then
    echo
    echo "Preflight failed."
    exit 1
  fi
  echo
  echo "Ready for installation."
}

explain() {
  local title="$1" why="$2" required="$3" skip="$4"
  echo
  echo "--- ${title} ---"
  echo "What: ${title}"
  echo "Why: ${why}"
  echo "Required: ${required}"
  echo "If skipped: ${skip}"
}

wizard() {
  echo "================================="
  echo "        ForgeSRE Installer"
  echo "================================="
  echo
  echo "Welcome."
  echo "This wizard will configure your ForgeSRE installation."
  echo
  echo "Installation profile:"
  echo "  1) Minimal   (not offered in V0.1)"
  echo "  2) Standard"
  echo "  3) Full AI"
  local choice
  read -r -p "Select [2-3]: " choice
  case "$choice" in
    3) PROFILE="full-ai"; ENABLE_AI="yes" ;;
    *) PROFILE="standard"; ENABLE_AI="no" ;;
  esac
  explain "Timezone" "Timestamps on incidents and logs." "yes" "Defaults to Europe/Belgrade."
  read -r -p "Timezone [${TIMEZONE}]: " ans || true
  TIMEZONE="${ans:-$TIMEZONE}"
  explain "Data directory" "Where Postgres, Prometheus, Loki and logs persist." "yes" "You must choose a writable path."
  read -r -p "Data directory [${DATA_DIR}]: " ans || true
  DATA_DIR="${ans:-$DATA_DIR}"
  explain "HTTP port" "ForgeSRE UI and API bind port on the host." "yes" "Change it if the port is busy."
  read -r -p "ForgeSRE HTTP port [${HTTP_PORT}]: " ans || true
  HTTP_PORT="${ans:-$HTTP_PORT}"
  explain "Prometheus" "Metrics engine. Bundled unless you already run Prometheus." "recommended" "Monitoring will be disabled (not supported in V0.1)."
  read -r -p "Use bundled Prometheus? [Y/n]: " ans || true
  [[ "${ans:-Y}" =~ ^[Nn] ]] && BUNDLED_PROM="no"
  explain "Grafana" "Deep dashboards. ForgeSRE UI stays a summary." "no" "Open Grafana link is hidden."
  read -r -p "Use bundled Grafana? [Y/n]: " ans || true
  [[ "${ans:-Y}" =~ ^[Nn] ]] && BUNDLED_GRAFANA="no"
  explain "Loki" "Local logs used as incident evidence." "no" "Incidents still work; log evidence degrades."
  read -r -p "Enable Loki? [Y/n]: " ans || true
  [[ "${ans:-Y}" =~ ^[Nn] ]] && ENABLE_LOKI="no"
  explain "AI / LLM" "Read-only wording on ForgeRCA. Downloads a 2.5 GB GGUF to data/models/ (not git); bigger models from Settings." "no" "Incidents and ForgeRCA still work without a model."
  if [[ "$PROFILE" == "full-ai" ]]; then ENABLE_AI="yes"; fi
  echo "Enable local LLM (downloads Qwen3 4B Q4_K_M, 2.5 GB)?"
  echo "  1) Yes"
  echo "  2) No"
  read -r -p "Select [1-2] default $([[ $ENABLE_AI == yes ]] && echo 1 || echo 2): " ans || true
  case "${ans:-}" in
    1) ENABLE_AI="yes" ;;
    2) ENABLE_AI="no" ;;
  esac
  explain "Discovery" "TCP probe of 22/80/443/9100/9182 plus SNMP GET on UDP/161, then HTTP /metrics on :9182/:9100 to pick Windows vs Linux. New hosts wait for Approve/Ignore. Not nmap." "no" "Inventory stays manual plus optional NetBox."
  read -r -p "Enable discovery? [Y/n]: " ans || true
  [[ "${ans:-Y}" =~ ^[Nn] ]] && ENABLE_DISCOVERY="no"
  if [[ "$ENABLE_DISCOVERY" == "yes" ]]; then
    read -r -p "Networks LibreNMS may discover (CIDR, comma-separated) [${DISCOVERY_CIDRS:-none}]: " ans || true
    DISCOVERY_CIDRS="${ans:-$DISCOVERY_CIDRS}"
  fi
  explain "NetBox" "Bundled DCIM/IPAM container (default on). Core read-syncs devices; it never writes NetBox. First boot runs migrations and can take several minutes." "yes" "Point --netbox-url at an existing instance; local inventory still works."
  echo "Bundled NetBox UI will be http://<VM-IP>:8001 (user admin). Compose starts it with no profile."
  read -r -p "Connect an *external* NetBox instead of the bundled one? [y/N]: " ans || true
  if [[ "${ans:-N}" =~ ^[Yy] ]]; then
    ENABLE_NETBOX="yes"
    NETBOX_MODE="external"
    read -r -p "External NetBox URL [${NETBOX_URL}]: " ans || true
    NETBOX_URL="${ans:-$NETBOX_URL}"
    read -r -p "NetBox API token (stored in secrets/secrets.env): " NETBOX_TOKEN || true
  else
    ENABLE_NETBOX="yes"
    NETBOX_MODE="bundled"
    NETBOX_URL="http://127.0.0.1:8001"
  fi
}

# Set KEY=value in a dotenv file (preserves comments / grouping from the example).
set_kv() {
  local file="$1" key="$2" value="$3"
  if [[ ! -f "$file" ]]; then
    printf '%s=%s\n' "$key" "$value" > "$file"
    return
  fi
  if grep -qE "^${key}=" "$file"; then
    sed -i "s|^${key}=.*|${key}=${value}|" "$file"
  else
    printf '%s=%s\n' "$key" "$value" >> "$file"
  fi
}

write_files() {
  mkdir -p "$DATA_DIR"/{postgres,prometheus,alertmanager,loki,grafana,logs,alloy,models,backups,generated,apply/requests,apply/results,netbox/media,netbox/reports,netbox/scripts,netbox/redis,librenms/mysql,librenms/redis,librenms/data} secrets config
  touch "$DATA_DIR/logs/forgesre.log"
  chmod 700 secrets || true
  chmod 750 "$DATA_DIR" 2>/dev/null || true
  chmod 700 "$DATA_DIR/backups" 2>/dev/null || true
  chmod 750 "$DATA_DIR/logs" 2>/dev/null || true
  chmod 770 "$DATA_DIR/postgres" "$DATA_DIR/prometheus" "$DATA_DIR/grafana" "$DATA_DIR/loki" "$DATA_DIR/alloy" 2>/dev/null || true
  sudo chown 70:70 "$DATA_DIR/postgres" 2>/dev/null || true
  local pg_pass admin_pass gf_pass webhook secret nb_db nb_redis nb_secret nb_admin nb_token nb_pepper
  pg_pass="$(openssl rand -hex 12)"
  admin_pass="$(openssl rand -hex 8)"
  gf_pass="$(openssl rand -hex 8)"
  webhook="$(openssl rand -hex 16)"
  secret="$(openssl rand -hex 24)"
  nb_db="$(openssl rand -hex 16)"
  nb_redis="$(openssl rand -hex 16)"
  nb_secret="$(openssl rand -hex 32)"
  nb_admin="$(openssl rand -hex 8)"
  nb_pepper="$(openssl rand -hex 32)"
  if [[ -n "${NETBOX_TOKEN}" ]]; then
    nb_token="${NETBOX_TOKEN}"
  else
    nb_token="$(openssl rand -hex 20)"
  fi

  umask 077
  # Prefer commented template from the repo, then substitute generated passwords.
  if [[ -f "$ROOT/secrets/secrets.example.env" ]]; then
    cp "$ROOT/secrets/secrets.example.env" "$ROOT/secrets/secrets.env"
  else
    : > "$ROOT/secrets/secrets.env"
  fi
  set_kv "$ROOT/secrets/secrets.env" POSTGRES_PASSWORD "$pg_pass"
  set_kv "$ROOT/secrets/secrets.env" FORGESRE_ADMIN_EMAIL "admin@forgesre.local"
  set_kv "$ROOT/secrets/secrets.env" FORGESRE_ADMIN_PASSWORD "$admin_pass"
  set_kv "$ROOT/secrets/secrets.env" GRAFANA_ADMIN_PASSWORD "$gf_pass"
  set_kv "$ROOT/secrets/secrets.env" ALERTMANAGER_WEBHOOK_TOKEN "$webhook"
  set_kv "$ROOT/secrets/secrets.env" CHANGES_WEBHOOK_TOKEN "$(openssl rand -hex 24)"
  set_kv "$ROOT/secrets/secrets.env" MCP_TOKEN "$(openssl rand -hex 32)"
  set_kv "$ROOT/secrets/secrets.env" AUTOMATION_TOKEN "$(openssl rand -hex 32)"
  set_kv "$ROOT/secrets/secrets.env" KESTRA_WEBHOOK_KEY "$(openssl rand -hex 24)"
  set_kv "$ROOT/secrets/secrets.env" SECRET_KEY "$secret"
  set_kv "$ROOT/secrets/secrets.env" SMTP_USERNAME ""
  set_kv "$ROOT/secrets/secrets.env" SMTP_PASSWORD ""
  set_kv "$ROOT/secrets/secrets.env" SLACK_WEBHOOK_URL ""
  set_kv "$ROOT/secrets/secrets.env" TEAMS_WEBHOOK_URL ""
  set_kv "$ROOT/secrets/secrets.env" DISCORD_WEBHOOK_URL ""
  set_kv "$ROOT/secrets/secrets.env" NETBOX_API_TOKEN "$nb_token"
  set_kv "$ROOT/secrets/secrets.env" SUPERUSER_API_TOKEN "$nb_token"
  set_kv "$ROOT/secrets/secrets.env" NETBOX_API_TOKEN_PEPPER "$nb_pepper"
  set_kv "$ROOT/secrets/secrets.env" API_TOKEN_PEPPER_1 "$nb_pepper"
  set_kv "$ROOT/secrets/secrets.env" NETBOX_DB_PASSWORD "$nb_db"
  set_kv "$ROOT/secrets/secrets.env" NETBOX_REDIS_PASSWORD "$nb_redis"
  set_kv "$ROOT/secrets/secrets.env" NETBOX_SECRET_KEY "$nb_secret"
  set_kv "$ROOT/secrets/secrets.env" NETBOX_SUPERUSER_NAME "admin"
  set_kv "$ROOT/secrets/secrets.env" NETBOX_SUPERUSER_EMAIL "admin@forgesre.local"
  set_kv "$ROOT/secrets/secrets.env" NETBOX_SUPERUSER_PASSWORD "$nb_admin"
  set_kv "$ROOT/secrets/secrets.env" SNMP_COMMUNITY "public"
  chmod 600 "$ROOT/secrets/secrets.env"

  local compose_profiles="" llm_mode="disabled" ai_enabled="false" llm_threads="8"
  llm_threads="$(nproc 2>/dev/null || echo 8)"
  if [[ "$llm_threads" -gt 2 ]]; then llm_threads=$((llm_threads - 2)); fi
  [[ "$llm_threads" -lt 2 ]] && llm_threads=2
  if [[ "$ENABLE_AI" == "yes" ]]; then
    ai_enabled="true"
    llm_mode="disabled"
    if [[ -f "$DATA_DIR/models/model.gguf" ]]; then
      llm_mode="bundled"
      compose_profiles="ai"
      echo "Found $DATA_DIR/models/model.gguf — starting bundled llama.cpp."
    else
      echo "No GGUF at $DATA_DIR/models/model.gguf"
      echo "AI RCA still runs via the builtin analyst on real Prometheus/Loki evidence."
      echo "On an existing install run: ./forgesre fetch-llm"
    fi
  fi

  local discovery_enabled="true" netbox_enabled="true"
  [[ "$ENABLE_DISCOVERY" == "yes" ]] || discovery_enabled="false"
  if [[ "${NETBOX_MODE}" == "external" && -n "${NETBOX_URL}" ]]; then
    ENABLE_NETBOX="yes"
  fi
  [[ "$ENABLE_NETBOX" == "yes" ]] && netbox_enabled="true"
  if [[ "${NETBOX_MODE}" != "external" ]]; then
    NETBOX_MODE="bundled"
    NETBOX_URL="${NETBOX_URL:-http://127.0.0.1:8001}"
    [[ "$BUNDLED_NETBOX" == "yes" ]] || netbox_enabled="false"
  fi
  local librenms_enabled="true"
  [[ "$BUNDLED_LIBRENMS" == "yes" ]] || librenms_enabled="false"
  # optional bundled parts are Compose profiles; ai (above) stays first when set
  [[ "$BUNDLED_NETBOX" == "yes" ]] && compose_profiles="${compose_profiles:+${compose_profiles},}netbox"
  [[ "$BUNDLED_LIBRENMS" == "yes" ]] && compose_profiles="${compose_profiles:+${compose_profiles},}librenms"

  if [[ -f "$ROOT/.env.example" ]]; then
    cp "$ROOT/.env.example" "$ROOT/.env"
  else
    : > "$ROOT/.env"
  fi
  set_kv "$ROOT/.env" FORGESRE_VERSION "2.0.0"
  set_kv "$ROOT/.env" FORGESRE_DOMAIN "forgesre.local"
  set_kv "$ROOT/.env" FORGESRE_DATA "${DATA_DIR}"
  set_kv "$ROOT/.env" FORGESRE_TIMEZONE "${TIMEZONE}"
  set_kv "$ROOT/.env" FORGESRE_HTTP_PORT "${HTTP_PORT}"
  set_kv "$ROOT/.env" GRAFANA_PORT "3000"
  set_kv "$ROOT/.env" FORGESRE_DOCKER_RO_PORT "2377"
  set_kv "$ROOT/.env" FORGESRE_PROFILE "${PROFILE}"
  set_kv "$ROOT/.env" COMPOSE_PROFILES "${compose_profiles}"
  set_kv "$ROOT/.env" FORGESRE_OPTIONAL_PROFILES "1"
  set_kv "$ROOT/.env" FORGESRE_LLM_THREADS "${llm_threads}"
  set_kv "$ROOT/.env" POSTGRES_PASSWORD "$pg_pass"
  set_kv "$ROOT/.env" GRAFANA_ADMIN_PASSWORD "$gf_pass"
  set_kv "$ROOT/.env" NETBOX_PORT "8001"
  set_kv "$ROOT/.env" NETBOX_URL "${NETBOX_URL}"
  set_kv "$ROOT/.env" NETBOX_DB_PASSWORD "$nb_db"
  set_kv "$ROOT/.env" NETBOX_REDIS_PASSWORD "$nb_redis"
  set_kv "$ROOT/.env" NETBOX_SECRET_KEY "$nb_secret"
  set_kv "$ROOT/.env" NETBOX_API_TOKEN "$nb_token"
  set_kv "$ROOT/.env" NETBOX_API_TOKEN_PEPPER "$nb_pepper"
  set_kv "$ROOT/.env" NETBOX_SUPERUSER_NAME "admin"
  set_kv "$ROOT/.env" NETBOX_SUPERUSER_EMAIL "admin@forgesre.local"
  set_kv "$ROOT/.env" NETBOX_SUPERUSER_PASSWORD "$nb_admin"
  set_kv "$ROOT/.env" ALERTMANAGER_CONFIG "${DATA_DIR}/generated/alertmanager.yml"
  set_kv "$ROOT/.env" PROMETHEUS_CONFIG "${DATA_DIR}/generated/prometheus.yml"
  set_kv "$ROOT/.env" PROMETHEUS_ALERTS "${DATA_DIR}/generated/alerts.yml"
  set_kv "$ROOT/.env" SNMP_EXPORTER_CONFIG "${DATA_DIR}/generated/snmp.yml"
  set_kv "$ROOT/.env" ALLOY_CONFIG "${DATA_DIR}/generated/config.alloy"
  set_kv "$ROOT/.env" LOKI_CONFIG "${DATA_DIR}/generated/loki.yml"
  "$ROOT/scripts/ensure-librenms-secrets.sh"
  # Kestra (optional automations): secrets and secrets/kestra*.env, so docker compose finds every env_file.
  "$ROOT/scripts/ensure-automation-secrets.sh" >/dev/null

  local grafana_enabled="true" loki_enabled="true"
  [[ "$BUNDLED_GRAFANA" == "yes" ]] || grafana_enabled="false"
  [[ "$ENABLE_LOKI" == "yes" ]] || loki_enabled="false"

  # Only keys Core reads. Service URLs/ports come from docker-compose.yml + .env.
  cat > "$ROOT/config/forgesre.yml" <<EOF
schema_version: 1
system:
  timezone: ${TIMEZONE}
  log_level: info
  cookie_secure: false
inventory:
  provider: local
  netbox:
    enabled: ${netbox_enabled}
    mode: ${NETBOX_MODE}
    url: "${NETBOX_URL}"
  librenms:
    enabled: ${librenms_enabled}
    url: "http://127.0.0.1:8000"
discovery:
  enabled: ${discovery_enabled}
  mode: semi-automatic
monitoring:
  snmp:
    enabled: true
    exporter_url: http://127.0.0.1:9116
    module: if_mib
logging:
  loki:
    enabled: ${loki_enabled}
grafana:
  enabled: ${grafana_enabled}
ai:
  enabled: ${ai_enabled}
  llm:
    mode: ${llm_mode}
    url: http://127.0.0.1:8088/v1
    model: local
  rca:
    window_minutes: 30
    max_log_lines: 20
notifications:
  email:
    enabled: false
    host: smtp.local
    port: 587
    from: forgesre@example.local
    tls: true
EOF

  "$ROOT/scripts/render-monitoring.sh"

  cat > "$ROOT/installation-report.md" <<EOF
# ForgeSRE installation report

- Version: 2.0.0
- Profile: ${PROFILE}
- Timezone: ${TIMEZONE}
- Data: ${DATA_DIR}
- UI: http://127.0.0.1:${HTTP_PORT}
- Grafana: http://127.0.0.1:3000 (user admin)
- NetBox: http://127.0.0.1:8001 (user admin / email admin@forgesre.local)
- LibreNMS: http://127.0.0.1:8000 (Discovery SNMP Identify; snmp_exporter still scrapes)
- Admin email: admin@forgesre.local
- Admin password: ${admin_pass}
- Grafana password: ${gf_pass}
- NetBox password: ${nb_admin}
- AI enabled: ${ai_enabled}
- LLM mode: ${llm_mode}
- Loki enabled: ${loki_enabled}
- Discovery enabled: ${discovery_enabled}
- Discovery: from LibreNMS; ranges for LibreNMS: ${DISCOVERY_CIDRS:-none yet (./forgesre discovery nets CIDR)}
- NetBox enabled: ${netbox_enabled} (mode ${NETBOX_MODE}, url ${NETBOX_URL})
- NetBox first boot: migrations can take several minutes; doctor stays yellow until http://127.0.0.1:8001/login/ answers
- LibreNMS first boot: MariaDB migrations; doctor stays yellow until http://127.0.0.1:8000/login answers and LIBRENMS_API_TOKEN is set

Keep secrets/secrets.env private (mode 600).

First-hour demo (nothing here is a real server):
1. Sign in at the UI and open Dashboard. Run demo is top right (admin).
2. Open Assets → forge-demo-01 (owner contacts + a closed HighCPU history row).
3. Run ./forgesre demo (or Dashboard → Run demo → Linux HighCPU). Incidents are labeled DEMO.
4. Open the new incident (Who to call), then Escalation (mail to platform@forgesre.local).
5. Discovery candidate 10.20.30.41 is on /discovery (Approve / Ignore).
6. Console (/journal) lists ok/error reports per module (install, seed, inventory, snmp, demo, …).
7. Network devices: Assets → type Network device + IP. Then ./forgesre snmp (UDP/161 via bundled snmp_exporter).
EOF
  chmod 600 "$ROOT/installation-report.md"
}

start_stack() {
  set -a
  # shellcheck disable=SC1091
  source "$ROOT/.env"
  set +a
  export DOCKER_BUILDKIT=0
  export COMPOSE_DOCKER_CLI_BUILD=0
  local pull_flag=()
  if [[ "$OFFLINE" -eq 1 ]]; then
    pull_flag=(--pull never)
  fi
  if [[ "$OFFLINE" -eq 1 && -f "$ROOT/data/.offline-bundle" ]]; then
    # Images came from ./load-bundle.sh: building Core would need pip and the internet.
    echo "Starting containers from the loaded bundle..."
    dc up -d "${pull_flag[@]}"
  else
    echo "Building and starting containers..."
    dc up -d --build "${pull_flag[@]}"
  fi
  if [[ "$OFFLINE" -ne 1 ]]; then
    mkdir -p "$ROOT/data"
    awk '/^[[:space:]]+image:/{print}' "$ROOT/docker-compose.yml" | sha256sum | awk '{print $1}' > "$ROOT/data/.compose-images.stamp"
  fi
  echo "Waiting for Core..."
  local i
  for i in $(seq 1 60); do
    if curl -fsS "http://127.0.0.1:${HTTP_PORT}/api/v1/health" >/dev/null 2>&1; then
      echo "Core is up."
      return 0
    fi
    sleep 2
  done
  echo "Core did not become healthy. Check: dc logs core"
  dc logs --tail 80 core || true
  exit 1
}

post_install_journal() {
  if [[ ! -f "$ROOT/secrets/secrets.env" ]]; then
    return 0
  fi
  # Parse KEY=value — never source secrets.env (LibreNMS tokens contain `|`).
  # shellcheck source=dotenv_load.sh
  source "$ROOT/scripts/dotenv_load.sh"
  dotenv_load "$ROOT/secrets/secrets.env"
  local jar
  jar="$(mktemp)"
  printf '%s' "$FORGESRE_ADMIN_PASSWORD" | curl -fsS -c "$jar" -b "$jar" -X POST "http://127.0.0.1:${HTTP_PORT}/login" \
    --data-urlencode "email=${FORGESRE_ADMIN_EMAIL}" --data-urlencode "password@-" >/dev/null || { rm -f "$jar"; return 0; }
  curl -fsS -c "$jar" -b "$jar" -X POST "http://127.0.0.1:${HTTP_PORT}/api/v1/journal" \
    -H "Content-Type: application/json" \
    -d "{\"module\":\"install\",\"action\":\"install\",\"status\":\"ok\",\"summary\":\"Install finished profile=${PROFILE} port=${HTTP_PORT}\",\"detail\":\"See installation-report.md. Open Dashboard, then Console.\"}" >/dev/null || true
  rm -f "$jar"
}

echo "================================="
echo "        ForgeSRE Installer"
echo "================================="
if [[ "$NONINTERACTIVE" -eq 0 ]]; then
  wizard
else
  echo "Non-interactive install profile=${PROFILE}"
fi
preflight
if [[ "$ENABLE_AI" == "yes" ]]; then
  fetch_args=(--download-only)
  [[ "$OFFLINE" -eq 1 ]] && fetch_args+=(--offline)
  FORGESRE_DATA="$DATA_DIR" "$ROOT/scripts/fetch-llm.sh" "${fetch_args[@]}"
fi
write_files
start_stack
if [[ -n "${DISCOVERY_CIDRS}" ]]; then
  # LibreNMS discovers devices; give it the ranges (it may still be migrating on first boot).
  "$ROOT/forgesre" discovery nets ${DISCOVERY_CIDRS//,/ } \
    || echo "LibreNMS not ready yet: run ./forgesre discovery nets ${DISCOVERY_CIDRS//,/ } later."
fi
HTTPS_NOTE=""
if [[ "$ENABLE_HTTPS" == "yes" ]]; then
  if command -v ss >/dev/null 2>&1 && ss -lnt 2>/dev/null | awk '{print $4}' | grep -qE ':443$'; then
    HTTPS_NOTE="Port 443 is in use, HTTPS not started. Later: FORGESRE_HTTPS_PORT=8443 in .env, then ./forgesre https on"
  elif "$ROOT/scripts/https.sh" on; then
    HTTPS_NOTE="https://$(hostname -f 2>/dev/null || hostname)/  (self-signed: ./forgesre https cert, or your own certificate)"
  else
    HTTPS_NOTE="HTTPS did not start: ./forgesre https status ; ./forgesre logs proxy"
  fi
fi
BACKUP_NOTE="off (./forgesre backup schedule on)"
if [[ "$BACKUP_SCHEDULE" != "no" ]] && command -v systemctl >/dev/null 2>&1; then
  if "$ROOT/scripts/backup-schedule.sh" on "$BACKUP_SCHEDULE" >/dev/null; then
    BACKUP_NOTE="nightly at ${BACKUP_SCHEDULE} (./forgesre backup schedule)"
  else
    BACKUP_NOTE="timer not created: ./forgesre backup schedule on"
  fi
fi
APPLY_NOTE="off (./forgesre apply-helper on)"
if [[ "$APPLY_HELPER" != "no" ]] && command -v systemctl >/dev/null 2>&1; then
  if "$ROOT/scripts/apply-env.sh" on >/dev/null; then
    APPLY_NOTE="on: Settings › Server changes .env and restarts containers"
  else
    APPLY_NOTE="not installed: ./forgesre apply-helper on"
  fi
fi
"$ROOT/scripts/doctor.sh" || true
post_install_journal || true
echo
echo "Installation finished."
echo "UI:              http://127.0.0.1:${HTTP_PORT}"
[[ -n "$HTTPS_NOTE" ]] && echo "HTTPS:           ${HTTPS_NOTE}"
echo "Backup:          ${BACKUP_NOTE}"
echo "Apply helper:    ${APPLY_NOTE}"
echo "Grafana:         http://127.0.0.1:3000"
[[ "$BUNDLED_NETBOX" == "yes" ]] && echo "NetBox:          http://127.0.0.1:8001  (admin / see installation-report.md)"
[[ "$BUNDLED_LIBRENMS" == "yes" ]] && echo "LibreNMS:        http://127.0.0.1:8000"
echo "Optional parts:  ./forgesre optional   (NetBox, LibreNMS, HTTPS, AI, mailbox)"
echo "Admin:           admin@forgesre.local"
echo "Password:        (see installation-report.md or secrets/secrets.env)"
echo "Demo workflow:   ./forgesre demo"
echo "Network SNMP:    ./forgesre snmp"
echo "Health lights:   ./forgesre doctor"
echo "Full report:     ./forgesre test"
echo "CLI help:        ./forgesre help"
echo "Then open:       Dashboard → forge-demo-01 → Incidents → Escalation → Console"
echo "Report:          installation-report.md"
