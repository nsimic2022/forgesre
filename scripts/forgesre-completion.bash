# bash completion for ./forgesre and ./f
# Login shell (optional, once):
#   source /path/to/forgesre/scripts/forgesre-completion.bash
#
# Do not `complete -I` here — that would steal TAB for every command in the
# operator's shell. The interactive forgesre> prompt enables -I itself.

# Clone directory, then the word lists TAB offers: every ./forgesre subcommand
# (keep in sync with the dispatcher in scripts/forgesre), Compose services for
# `logs`, Journal modules for `journal`, and incident statuses for `history`.
_forgesre_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
_forgesre_cmds="help shell quit exit install doctor test ping probe verify status logs config settings assets inventory capacity metrics security zabbix flow automation sources discovery snmp snmp-auths render-monitoring journal demo demo-rca demo-reset jobs checks slo alert-quality power https optional gpu lifecycle racks synthetic network known-errors handover actions sla forgeai kubernetes incidents history login logout whoami sd version secrets-check fetch-llm backup restore import remove update restart bundle mailbox librenms-token apply-helper env tls completion"
_forgesre_services="core postgres prometheus alertmanager snmp-exporter blackbox-exporter loki alloy grafana netbox netbox-redis netbox-db-init librenms-db librenms-redis librenms librenms-dispatcher llm llm-gpu proxy mailserver roundcube"
_forgesre_journal="install core seed inventory discovery incident rca escalation notification demo netbox snmp jobs backup"
_forgesre_status="OPEN INVESTIGATING ESCALATED RESOLVED CLOSED"

_forgesre_is_wrapper() {
  local name="${1##*/}"
  [[ "$name" == "forgesre" || "$name" == "f" ]]
}

# Incident ids from Core, cached for 30s so TAB does not hit the API each keypress.
_forgesre_incident_ids() {
  # port = Core HTTP port; cache = id list file; now / age = cache freshness in seconds.
  local port="8080" cache now age
  cache="${_forgesre_root}/data/.cli-complete-incidents"
  mkdir -p "${_forgesre_root}/data" 2>/dev/null || true
  now="$(date +%s)"
  if [[ -f "$cache" ]]; then
    age=$((now - $(stat -c %Y "$cache" 2>/dev/null || echo 0)))
    if [[ "$age" -ge 0 && "$age" -lt 30 ]]; then
      cat "$cache"
      return
    fi
  fi
  if [[ -f "${_forgesre_root}/.env" ]]; then
    port="$(awk -F= '/FORGESRE_HTTP_PORT/ {print $2}' "${_forgesre_root}/.env" | tail -1 | tr -d '"')"
    port="${port:-8080}"
  fi
  PYTHONPATH="${_forgesre_root}/backend" python3 -m app.cli_ops "$port" numbers 2>/dev/null | tee "$cache" || true
}

# Asset numbers / ids / hostnames from Core, cached for 30s like incident ids.
_forgesre_asset_refs() {
  # port = Core HTTP port; cache = ref list file; now / age = cache freshness in seconds.
  local port="8080" cache now age
  cache="${_forgesre_root}/data/.cli-complete-assets"
  mkdir -p "${_forgesre_root}/data" 2>/dev/null || true
  now="$(date +%s)"
  if [[ -f "$cache" ]]; then
    age=$((now - $(stat -c %Y "$cache" 2>/dev/null || echo 0)))
    if [[ "$age" -ge 0 && "$age" -lt 30 ]]; then
      cat "$cache"
      return
    fi
  fi
  if [[ -f "${_forgesre_root}/.env" ]]; then
    port="$(awk -F= '/FORGESRE_HTTP_PORT/ {print $2}' "${_forgesre_root}/.env" | tail -1 | tr -d '"')"
    port="${port:-8080}"
  fi
  PYTHONPATH="${_forgesre_root}/backend" python3 -m app.cli_ops "$port" asset-refs 2>/dev/null | tee "$cache" || true
}

_forgesre_complete() {
  # cur = word being completed; first = ./forgesre, ./f, or (inside forgesre>) the command itself.
  local cur="${COMP_WORDS[COMP_CWORD]-}"
  local first="${COMP_WORDS[0]-}"
  local cmd=""

  # Work out which subcommand is being completed, or offer command names for the first word.
  if _forgesre_is_wrapper "$first"; then
    if [[ ${COMP_CWORD} -eq 1 ]]; then
      COMPREPLY=($(compgen -W "${_forgesre_cmds}" -- "$cur"))
      return
    fi
    cmd="${COMP_WORDS[1]-}"
  else
    if [[ ${COMP_CWORD} -eq 0 ]]; then
      COMPREPLY=($(compgen -W "${_forgesre_cmds} quit exit" -- "$cur"))
      return
    fi
    cmd="${COMP_WORDS[0]-}"
  fi

  # Per-command arguments: flags, services, journal modules, incident ids, asset refs.
  case "$cmd" in
    help)
      COMPREPLY=($(compgen -W "${_forgesre_cmds}" -- "$cur"))
      ;;
    logs)
      COMPREPLY=($(compgen -W "${_forgesre_services}" -- "$cur"))
      ;;
    journal)
      COMPREPLY=($(compgen -W "${_forgesre_journal}" -- "$cur"))
      ;;
    backup)
      COMPREPLY=($(compgen -W "--no-secrets --include-models" -- "$cur"))
      ;;
    restore|import)
      COMPREPLY=($(compgen -W "backup --yes" -- "$cur"))
      ;;
    remove)
      COMPREPLY=($(compgen -W "backup --yes" -- "$cur"))
      ;;
    update)
      COMPREPLY=($(compgen -W "--offline" -- "$cur"))
      ;;
    automation)
      COMPREPLY=($(compgen -W "sync" -- "$cur"))
      ;;
    fetch-llm)
      COMPREPLY=($(compgen -W "--download-only --offline" -- "$cur"))
      ;;
    test)
      COMPREPLY=($(compgen -W "--json --quiet --out" -- "$cur"))
      ;;
    mailbox)
      COMPREPLY=($(compgen -W "--reset --bind-core" -- "$cur"))
      ;;
    install)
      COMPREPLY=($(compgen -W "--non-interactive --profile --port" -- "$cur"))
      ;;
    history)
      COMPREPLY=($(compgen -W "--days --status --asset ${_forgesre_status} $(_forgesre_incident_ids)" -- "$cur"))
      ;;
    incidents)
      COMPREPLY=($(compgen -W "$(_forgesre_incident_ids)" -- "$cur"))
      ;;
    ping|probe|verify)
      COMPREPLY=($(compgen -W "--timeout --demo $(_forgesre_asset_refs)" -- "$cur"))
      ;;
    assets|inventory|capacity|metrics)
      COMPREPLY=($(compgen -W "$(_forgesre_asset_refs)" -- "$cur"))
      ;;
    *)
      COMPREPLY=()
      ;;
  esac
}

# ':' is in default COMP_WORDBREAKS and would split 09:13 during TAB.
COMP_WORDBREAKS="${COMP_WORDBREAKS//:}"
complete -F _forgesre_complete forgesre f ./forgesre ./f
