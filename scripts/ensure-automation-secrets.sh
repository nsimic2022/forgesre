#!/usr/bin/env bash
# Secrets for the optional automations engine (Kestra, compose profile "automation").
# Fills missing keys in secrets/secrets.env (never rotates a set value) and writes the two env files
# the containers read, so Kestra never sees the rest of secrets.env:
#   secrets/kestra-db.env  POSTGRES_PASSWORD for Kestra's own database
#   secrets/kestra.env     DB and login passwords (as Micronaut env keys), SECRET_FORGESRE_* (base64)
set -euo pipefail
ROOT="${FORGESRE_ROOT:-$(cd "$(dirname "$0")/.." && pwd)}"
SECRETS="${ROOT}/secrets/secrets.env"
mkdir -p "${ROOT}/secrets"
chmod 700 "${ROOT}/secrets" 2>/dev/null || true
touch "${SECRETS}"
chmod 600 "${SECRETS}" 2>/dev/null || true

secret_val() {
  awk -v k="$1" 'index($0, k "=") == 1 {v = substr($0, length(k) + 2)} END {print v}' "${SECRETS}"
}
ensure() {
  local key="$1" value="$2"
  if [[ -n "$(secret_val "${key}")" ]]; then return 0; fi
  sed -i "/^${key}=/d" "${SECRETS}"
  printf '%s=%s\n' "${key}" "${value}" >> "${SECRETS}"
}
ensure AUTOMATION_TOKEN "$(openssl rand -hex 32)"
ensure KESTRA_WEBHOOK_KEY "$(openssl rand -hex 24)"
ensure KESTRA_DB_PASSWORD "$(openssl rand -hex 16)"
# Kestra wants 8+ characters with an uppercase letter and a digit.
ensure KESTRA_ADMIN_PASSWORD "Fk$(openssl rand -hex 12)7Q"

b64() { printf '%s' "$1" | openssl base64 -A; }
umask 077
{
  printf 'POSTGRES_PASSWORD=%s\n' "$(secret_val KESTRA_DB_PASSWORD)"
} > "${ROOT}/secrets/kestra-db.env"
{
  # Micronaut maps these onto datasources.postgres.password and kestra.server.basic-auth.password.
  printf 'DATASOURCES_POSTGRES_PASSWORD=%s\n' "$(secret_val KESTRA_DB_PASSWORD)"
  printf 'KESTRA_SERVER_BASIC_AUTH_PASSWORD=%s\n' "$(secret_val KESTRA_ADMIN_PASSWORD)"
  printf 'SECRET_FORGESRE_WEBHOOK_KEY=%s\n' "$(b64 "$(secret_val KESTRA_WEBHOOK_KEY)")"
  printf 'SECRET_FORGESRE_TOKEN=%s\n' "$(b64 "$(secret_val AUTOMATION_TOKEN)")"
} > "${ROOT}/secrets/kestra.env"
chmod 600 "${ROOT}/secrets/kestra-db.env" "${ROOT}/secrets/kestra.env" 2>/dev/null || true
echo "Kestra secrets ready (secrets/kestra.env, secrets/kestra-db.env)."
