#!/usr/bin/env bash
# Creates or refreshes the one Secret the chart references.
# Reads OPENROUTER_API_KEY from the environment or ./.env. The gateway master
# key and the Postgres password are generated once and then kept, so re-running
# never rotates them underneath a running database.
set -euo pipefail

NS="${NAMESPACE:-agent-fleet}"
NAME="${SECRET_NAME:-agent-fleet-secrets}"
CTX_ARG=()
[ -n "${KUBE_CONTEXT:-}" ] && CTX_ARG=(--context "$KUBE_CONTEXT")
k() { kubectl ${CTX_ARG[@]+"${CTX_ARG[@]}"} -n "$NS" "$@"; }

if [ -z "${OPENROUTER_API_KEY:-}" ] && [ -f .env ]; then
  set -a; . ./.env; set +a
fi
: "${OPENROUTER_API_KEY:?Set OPENROUTER_API_KEY in .env (see .env.example)}"

existing() { k get secret "$NAME" -o "jsonpath={.data.$1}" 2>/dev/null | base64 --decode 2>/dev/null || true; }

MASTER="$(existing LITELLM_MASTER_KEY)"
PGPASS="$(existing POSTGRES_PASSWORD)"
[ -n "$MASTER" ] || MASTER="sk-$(openssl rand -hex 24)"
[ -n "$PGPASS" ] || PGPASS="$(openssl rand -hex 24)"

umask 077
TMP="$(mktemp)"
trap 'rm -f "$TMP"' EXIT
{
  echo "OPENROUTER_API_KEY=$OPENROUTER_API_KEY"
  echo "LITELLM_MASTER_KEY=$MASTER"
  echo "POSTGRES_PASSWORD=$PGPASS"
} > "$TMP"

k create secret generic "$NAME" --from-env-file="$TMP" --dry-run=client -o yaml \
  | k apply -f - >/dev/null
echo "secret/$NAME ready in namespace $NS"
