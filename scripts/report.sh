#!/usr/bin/env bash
# Prints the latest sample-set run: score, failures, and each disagreement in detail.
set -euo pipefail
NS="${NAMESPACE:-agent-fleet}"; RELEASE="${RELEASE:-fleet}"
PORT="${REPORT_PORT:-$(python3 -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')}"
CTX_ARG=(); [ -n "${KUBE_CONTEXT:-}" ] && CTX_ARG=(--context "$KUBE_CONTEXT")
k() { kubectl ${CTX_ARG[@]+"${CTX_ARG[@]}"} -n "$NS" "$@"; }
KEY="$(k get secret agent-fleet-secrets -o jsonpath='{.data.CONTROL_API_KEY}' | base64 --decode)"
kubectl ${CTX_ARG[@]+"${CTX_ARG[@]}"} -n "$NS" port-forward "svc/${RELEASE}-dashboard" "${PORT}:8080" >/dev/null 2>&1 &
PF=$!; trap 'kill $PF 2>/dev/null || true' EXIT
for i in $(seq 1 20); do curl -fsS "http://127.0.0.1:${PORT}/healthz" >/dev/null 2>&1 && break; sleep 1; done
BASE="http://127.0.0.1:${PORT}" KEY="$KEY" python3 - <<'PY'
import json, os, urllib.request
base, key = os.environ["BASE"], os.environ["KEY"]
def get(path):
    req = urllib.request.Request(base + path, headers={"Authorization": f"Bearer {key}"})
    return json.load(urllib.request.urlopen(req, timeout=20))
s = get("/api/dataset/score")
print(f"score: {s['correct']} of {s['scored']} agree; {s['failed']} failed; {s['unfinished']} unfinished")
print("by difficulty:", s["by_difficulty"])
print("failures:", s["failure_reasons"])
for w in s["wrong"]:
    t = get("/api/tasks/" + w["task_id"])
    print(f"\n== {w['interaction_id']} ({w['difficulty']}) expected: {w['expected']} | got: {w['got']} | tool calls: {t.get('tool_calls')} | repaired names: {t.get('repaired_tool_names')}")
    for e in t["events"]:
        if e["type"] == "tool.finished":
            print(f"   {e['data'].get('tool')}: {str(e['data'].get('result'))[:150]!r}")
    print("   reply ends:", repr((t.get("output") or "")[-260:]))
PY
