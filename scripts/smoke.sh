#!/usr/bin/env bash
# Proves the platform layer: gateway is up, authenticated, and (with a real
# OpenRouter key) can complete a model call end to end.
set -euo pipefail

NS="${NAMESPACE:-agent-fleet}"
RELEASE="${RELEASE:-fleet}"
NAME="${SECRET_NAME:-agent-fleet-secrets}"
PORT="${SMOKE_PORT:-14000}"
CTX_ARG=()
[ -n "${KUBE_CONTEXT:-}" ] && CTX_ARG=(--context "$KUBE_CONTEXT")
k() { kubectl ${CTX_ARG[@]+"${CTX_ARG[@]}"} -n "$NS" "$@"; }

get() { k get secret "$NAME" -o "jsonpath={.data.$1}" | base64 --decode; }
MASTER="$(get LITELLM_MASTER_KEY)"
ORKEY="$(get OPENROUTER_API_KEY)"

k port-forward "svc/${RELEASE}-gateway" "${PORT}:4000" >/dev/null 2>&1 &
PF=$!
trap 'kill $PF 2>/dev/null || true' EXIT

BASE="http://127.0.0.1:${PORT}"
for i in $(seq 1 30); do
  curl -fsS "$BASE/health/readiness" >/dev/null 2>&1 && break
  [ "$i" = 30 ] && { echo "FAIL: gateway not reachable on $BASE"; exit 1; }
  sleep 1
done
echo "ok   gateway ready"

code="$(curl -s -o /dev/null -w '%{http_code}' "$BASE/v1/models")"
[ "$code" = 401 ] || [ "$code" = 403 ] || { echo "FAIL: unauthenticated call returned $code, expected 401"; exit 1; }
echo "ok   unauthenticated call rejected ($code)"

curl -fsS -H "Authorization: Bearer $MASTER" "$BASE/v1/models" | grep -q agent-default \
  || { echo "FAIL: agent-default not in model list"; exit 1; }
echo "ok   model alias agent-default registered"

case "$ORKEY" in
  dummy*) echo "skip direct model call (placeholder OpenRouter key)"; LIVE=0 ;;
  *) LIVE=1 ;;
esac

if [ "$LIVE" = 1 ]; then

OUT="$(curl -sS -H "Authorization: Bearer $MASTER" -H 'Content-Type: application/json' \
  -d '{"model":"agent-default","max_tokens":16,"messages":[{"role":"user","content":"Reply with the single word: ready"}]}' \
  "$BASE/v1/chat/completions")"
echo "$OUT" | grep -q '"choices"' || { echo "FAIL: model call did not return choices:"; echo "$OUT" | head -c 600; echo; exit 1; }
echo "ok   model call through gateway -> OpenRouter succeeded"
fi

# --- the fleet: agents are alive, and a task travels queue -> agent -> gateway -> result
rc() { k exec "deploy/${RELEASE}-redis" -- redis-cli "$@"; }

AGENTS=0
for i in $(seq 1 30); do
  AGENTS="$(rc --scan --pattern 'fleet:agent:*' | grep -c . || true)"
  [ "$AGENTS" -ge 1 ] && break
  sleep 2
done
[ "$AGENTS" -ge 1 ] || { echo "FAIL: no agent heartbeats in Redis"; exit 1; }
echo "ok   $AGENTS agents reporting heartbeats"

AGENT0_KEY="$(k get secret "${AGENT_KEYS_SECRET:-agent-fleet-agent-keys}" -o go-template='{{index .data "agent-0"}}' | base64 --decode)"
INFO="$(curl -sS -H "Authorization: Bearer $MASTER" "$BASE/key/info?key=$AGENT0_KEY")"
BUDGET="$(echo "$INFO" | grep -o '"max_budget": *[0-9.eE+-]*' | head -1 | sed 's/.*: *//')"
[ -n "$BUDGET" ] || { echo "FAIL: agent-0 key has no budget registered at the gateway"; echo "$INFO" | head -c 400; echo; exit 1; }
echo "ok   agent-0 key registered with a spend ceiling of \$$BUDGET"

TID="smoke-$(date +%s)"
k exec -i "deploy/${RELEASE}-redis" -- redis-cli -x XADD fleet:tasks '*' task_id "$TID" input \
  < samples/transcript-001.txt >/dev/null
STATUS=""
for i in $(seq 1 90); do
  STATUS="$(rc HGET "fleet:task:$TID" status)"
  case "$STATUS" in completed|failed|dead) break ;; esac
  sleep 2
done
if [ "$STATUS" != completed ]; then
  echo "FAIL: task $TID ended as '${STATUS:-never picked up}'"
  rc HGETALL "fleet:task:$TID" || true
  exit 1
fi
echo "ok   task $TID completed by $(rc HGET "fleet:task:$TID" agent) in $(rc HGET "fleet:task:$TID" seconds)s"
TOOLS="$(rc HGET "fleet:task:$TID" tools_available)"
[ "${TOOLS:-0}" -ge 1 ] || { echo "FAIL: the agent reached no tools (tools_available=${TOOLS:-0})"; exit 1; }
echo "ok   agent had $TOOLS tools from the tool service and made $(rc HGET "fleet:task:$TID" tool_calls) tool calls"
PENDING="$(rc --scan --pattern 'fleet:approval:*' | grep -c . || true)"
echo "info $PENDING dispositions waiting for human approval"
echo "---- agent output ----"
rc HGET "fleet:task:$TID" output
