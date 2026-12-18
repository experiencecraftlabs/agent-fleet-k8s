#!/usr/bin/env bash
# Proves the platform layer: gateway is up, authenticated, and (with a real
# OpenRouter key) can complete a model call end to end.
set -euo pipefail

NS="${NAMESPACE:-agent-fleet}"
RELEASE="${RELEASE:-fleet}"
NAME="${SECRET_NAME:-agent-fleet-secrets}"
# A port nothing else is using. A fixed port is how a forward left over from
# another cluster ends up answering this test.
free_port() { python3 -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])'; }
PORT="${SMOKE_PORT:-$(free_port)}"
CTX_ARG=()
[ -n "${KUBE_CONTEXT:-}" ] && CTX_ARG=(--context "$KUBE_CONTEXT")
k() { kubectl ${CTX_ARG[@]+"${CTX_ARG[@]}"} -n "$NS" "$@"; }

get() { k get secret "$NAME" -o "jsonpath={.data.$1}" | base64 --decode; }
MASTER="$(get LITELLM_MASTER_KEY)"
ORKEY="$(get OPENROUTER_API_KEY)"

# kubectl is started directly, not through the k() helper, so that $! is
# kubectl itself and the cleanup below really stops it.
kubectl ${CTX_ARG[@]+"${CTX_ARG[@]}"} -n "$NS" port-forward "svc/${RELEASE}-gateway" "${PORT}:4000" >/dev/null 2>&1 &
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

MODELS="$(curl -sS -w '\n%{http_code}' -H "Authorization: Bearer $MASTER" "$BASE/v1/models")"
case "$(echo "$MODELS" | tail -1)" in
  200) ;;
  401) echo "FAIL: the gateway rejected its own master key. This test may be talking to a different cluster than $NS on ${KUBE_CONTEXT:-the current context}."; exit 1 ;;
  *) echo "FAIL: listing models returned HTTP $(echo "$MODELS" | tail -1)"; exit 1 ;;
esac
echo "$MODELS" | grep -q agent-default || { echo "FAIL: agent-default not in model list"; exit 1; }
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

# --- network policy: the agent reaches what it needs and nothing else
probe() { k exec agent-0 -c agent -- python -c "import socket,sys; s=socket.socket(); s.settimeout(4); sys.exit(s.connect_ex((sys.argv[1], int(sys.argv[2]))) != 0)" "$1" "$2" >/dev/null 2>&1; }
probe "${RELEASE}-redis" 6379 || { echo "FAIL: agent cannot reach the queue"; exit 1; }
if probe "${RELEASE}-postgres" 5432; then echo "FAIL: agent can reach Postgres; network policy is not enforced"; exit 1; fi
if probe "${RELEASE}-api" 8080; then echo "FAIL: agent can reach the control API; network policy is not enforced"; exit 1; fi
echo "ok   network policy: agent reaches the queue, is blocked from Postgres and the control API"

AGENT0_KEY="$(k get secret "${AGENT_KEYS_SECRET:-agent-fleet-agent-keys}" -o go-template='{{index .data "agent-0"}}' | base64 --decode)"
INFO="$(curl -sS -H "Authorization: Bearer $MASTER" "$BASE/key/info?key=$AGENT0_KEY")"
BUDGET="$(echo "$INFO" | grep -o '"max_budget": *[0-9.eE+-]*' | head -1 | sed 's/.*: *//')"
[ -n "$BUDGET" ] || { echo "FAIL: agent-0 key has no budget registered at the gateway"; echo "$INFO" | head -c 400; echo; exit 1; }
echo "ok   agent-0 key registered with a spend ceiling of \$$BUDGET"

# --- the front door: dashboard -> nginx proxy -> control API -> queue -> agent
DPORT="${DASH_PORT:-$(free_port)}"
kubectl ${CTX_ARG[@]+"${CTX_ARG[@]}"} -n "$NS" port-forward "svc/${RELEASE}-dashboard" "${DPORT}:8080" >/dev/null 2>&1 &
PF2=$!
trap 'kill $PF $PF2 2>/dev/null || true' EXIT
DASH="http://127.0.0.1:${DPORT}"
for i in $(seq 1 30); do
  curl -fsS "$DASH/healthz" >/dev/null 2>&1 && break
  [ "$i" = 30 ] && { echo "FAIL: dashboard not reachable on $DASH"; exit 1; }
  sleep 1
done
curl -fsS "$DASH/" | grep -q '<div id="root">' || { echo "FAIL: dashboard did not serve the app"; exit 1; }
echo "ok   dashboard serving"

CONTROL="$(get CONTROL_API_KEY)"
code="$(curl -s -o /dev/null -w '%{http_code}' "$DASH/api/agents")"
[ "$code" = 401 ] || { echo "FAIL: control API answered $code without a key, expected 401"; exit 1; }
echo "ok   control API rejects calls without a key"

curl -fsS -H "Authorization: Bearer $CONTROL" "$DASH/api/dataset" | grep -q '"calls":40' \
  || { echo "FAIL: the 40-call evaluation set is not mounted in the control API"; exit 1; }
echo "ok   evaluation set of 40 labelled calls is mounted"

TID="smoke-$(date +%s)"
BODY="$(TID="$TID" python3 -c 'import json,os,sys; print(json.dumps({"task_id": os.environ["TID"], "input": sys.stdin.read()}))' < samples/transcript-001.txt)"
code="$(curl -s -o /dev/null -w '%{http_code}' -X POST "$DASH/api/tasks" \
  -H "Authorization: Bearer $CONTROL" -H 'Content-Type: application/json' -d "$BODY")"
[ "$code" = 202 ] || { echo "FAIL: submitting a task through the dashboard returned $code"; exit 1; }
echo "ok   task $TID submitted through the dashboard"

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
curl -fsS -H "Authorization: Bearer $CONTROL" "$DASH/api/tasks/$TID" | grep -q '"task.completed"' \
  || { echo "FAIL: control API does not show the task's completion event"; exit 1; }
echo "ok   control API reports the task and its event timeline"
TOOLS="$(rc HGET "fleet:task:$TID" tools_available)"
[ "${TOOLS:-0}" -ge 1 ] || { echo "FAIL: the agent reached no tools (tools_available=${TOOLS:-0})"; exit 1; }
echo "ok   agent had $TOOLS tools from the tool service and made $(rc HGET "fleet:task:$TID" tool_calls) tool calls"
# --- recovery: an agent told to crash is restarted by the cluster and reports again
restarts() { k get pod agent-0 -o 'jsonpath={.status.containerStatuses[?(@.name=="agent")].restartCount}'; }
BEFORE="$(restarts)"
code="$(curl -s -o /dev/null -w '%{http_code}' -X POST -H "Authorization: Bearer $CONTROL" "$DASH/api/agents/agent-0/crash")"
[ "$code" = 202 ] || { echo "FAIL: asking agent-0 to crash returned $code"; exit 1; }
BACK=""
for i in $(seq 1 60); do
  if [ "$(restarts)" -gt "$BEFORE" ] && [ "$(rc HGET fleet:agent:agent-0 state)" = idle ]; then BACK=yes; break; fi
  sleep 2
done
[ -n "$BACK" ] || { echo "FAIL: agent-0 did not crash and come back (restarts before: $BEFORE, now: $(restarts))"; exit 1; }
echo "ok   agent-0 crashed on request, was restarted by Kubernetes, and is reporting again"

# --- autoscaling: the scaler can read the queue; in CI, a backlog grows the fleet
if k get scaledobject agent >/dev/null 2>&1; then
  READY=""
  for i in $(seq 1 30); do
    READY="$(k get scaledobject agent -o 'jsonpath={.status.conditions[?(@.type=="Ready")].status}')"
    [ "$READY" = True ] && break
    sleep 2
  done
  [ "$READY" = True ] || { echo "FAIL: the autoscaler is not ready"; k describe scaledobject agent | tail -20; exit 1; }
  MIN="$(k get scaledobject agent -o 'jsonpath={.spec.minReplicaCount}')"
  MAX="$(k get scaledobject agent -o 'jsonpath={.spec.maxReplicaCount}')"
  echo "ok   autoscaler is reading the queue, fleet scales between $MIN and $MAX agents"
  # Only where the model is a free stand-in: this queues several hundred calls.
  if [ -n "${SMOKE_SCALE:-}" ]; then
    curl -fsS -X POST -H "Authorization: Bearer $CONTROL" -H 'Content-Type: application/json' \
      -d '{"rounds": 10}' "$DASH/api/dataset/queue" >/dev/null
    GREW=""
    for i in $(seq 1 60); do
      NOW="$(k get statefulset agent -o 'jsonpath={.spec.replicas}')"
      if [ "${NOW:-0}" -gt "$MIN" ]; then GREW="$NOW"; break; fi
      sleep 2
    done
    [ -n "$GREW" ] || { echo "FAIL: a backlog of 400 calls did not grow the fleet past $MIN agents"; k describe hpa | tail -30; exit 1; }
    echo "ok   a backlog grew the fleet from $MIN to $GREW agents"
  fi
else
  echo "info autoscaling is off for this cluster"
fi

PENDING="$(rc --scan --pattern 'fleet:approval:*' | grep -c . || true)"
echo "info $PENDING dispositions waiting for human approval"
echo "---- agent output ----"
rc HGET "fleet:task:$TID" output
