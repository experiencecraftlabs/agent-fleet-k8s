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
CONTROL="$(existing CONTROL_API_KEY)"
[ -n "$CONTROL" ] || CONTROL="fleet-$(openssl rand -hex 20)"
[ -n "$MASTER" ] || MASTER="sk-$(openssl rand -hex 24)"
[ -n "$PGPASS" ] || PGPASS="$(openssl rand -hex 24)"

umask 077
TMP="$(mktemp)"
TMP2="$(mktemp)"
trap 'rm -f "$TMP" "$TMP2"' EXIT
{
  echo "OPENROUTER_API_KEY=$OPENROUTER_API_KEY"
  echo "LITELLM_MASTER_KEY=$MASTER"
  echo "POSTGRES_PASSWORD=$PGPASS"
  echo "CONTROL_API_KEY=$CONTROL"
} > "$TMP"

k create secret generic "$NAME" --from-env-file="$TMP" --dry-run=client -o yaml \
  | k apply -f - >/dev/null
echo "secret/$NAME ready in namespace $NS"

# One gateway key per agent. Created once and then left alone, so keys already
# registered with the gateway keep working. To change the count, delete the
# Secret and re-run.
AGENT_KEYS="${AGENT_KEYS_SECRET:-agent-fleet-agent-keys}"
MAX_AGENTS="${MAX_AGENTS:-20}"
if k get secret "$AGENT_KEYS" >/dev/null 2>&1; then
  echo "secret/$AGENT_KEYS already present, left unchanged"
else
  i=0
  while [ "$i" -lt "$MAX_AGENTS" ]; do
    echo "agent-$i=sk-$(openssl rand -hex 24)"
    i=$((i+1))
  done > "$TMP2"
  k create secret generic "$AGENT_KEYS" --from-env-file="$TMP2" >/dev/null
  echo "secret/$AGENT_KEYS created with $MAX_AGENTS agent keys"
fi

# Optional: registry credentials, only needed while the images are private.
# GHCR_USER is a GitHub username; GHCR_TOKEN a token with read:packages.
if [ -n "${GHCR_TOKEN:-}" ] && [ -n "${GHCR_USER:-}" ]; then
  GHCR_USER="$GHCR_USER" GHCR_TOKEN="$GHCR_TOKEN" python3 -c '
import base64, json, os
u, t = os.environ["GHCR_USER"], os.environ["GHCR_TOKEN"]
auth = base64.b64encode(f"{u}:{t}".encode()).decode()
print(json.dumps({"auths": {"ghcr.io": {"username": u, "password": t, "auth": auth}}}))' > "$TMP2"
  k create secret generic ghcr --type=kubernetes.io/dockerconfigjson \
    --from-file=.dockerconfigjson="$TMP2" --dry-run=client -o yaml | k apply -f - >/dev/null
  echo "secret/ghcr ready (registry pull credentials)"
fi
