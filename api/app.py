"""Control API for the agent fleet.

The only way in for people and other systems: submit tasks, see what each
agent is doing, follow the live event stream, and accept or reject the writes
agents have asked for. It reads and writes Redis only; agents never call it.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import random
import re
import time
import uuid
from pathlib import Path
from typing import Any, AsyncIterator

import redis.asyncio as aioredis
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

import callgen

TASKS = "fleet:tasks"
EVENTS = "fleet:events"
GROUP = "agents"
FILED = "fleet:dispositions"

app = FastAPI(title="Agent fleet control API", docs_url="/api/docs", openapi_url="/api/openapi.json")


def get_redis(request: Request) -> Any:
    r = getattr(request.app.state, "redis", None)
    if r is None:
        r = aioredis.from_url(os.environ["REDIS_URL"], decode_responses=True)
        request.app.state.redis = r
    return r


def require_key(authorization: str = Header(default="")) -> None:
    expected = os.environ.get("CONTROL_API_KEY", "")
    supplied = authorization.removeprefix("Bearer ").strip()
    if not expected or not hmac.compare_digest(supplied.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="A valid API key is required.")


def event_view(event_id: str, fields: dict[str, str]) -> dict[str, Any]:
    try:
        data = json.loads(fields.get("data") or "{}")
    except json.JSONDecodeError:
        data = {}
    return {
        "id": event_id,
        "type": fields.get("type", ""),
        "agent": fields.get("agent", ""),
        "task_id": fields.get("task_id", ""),
        "ts": float(fields.get("ts") or 0),
        "data": data,
    }


async def emit(r: Any, kind: str, task_id: str = "", **data: Any) -> None:
    await r.xadd(
        EVENTS,
        {"type": kind, "agent": "", "task_id": task_id, "ts": f"{time.time():.3f}", "data": json.dumps(data)},
        maxlen=10000,
        approximate=True,
    )


async def scan_hashes(r: Any, pattern: str, prefix: str, id_field: str) -> list[dict[str, Any]]:
    rows = []
    async for key in r.scan_iter(pattern, count=500):
        row = await r.hgetall(key)
        if row:
            row[id_field] = key.removeprefix(prefix)
            rows.append(row)
    return rows


INTERACTION = re.compile(r"Interaction ID:\s*(INT-\d+)")


def load_catalog() -> list[dict[str, Any]]:
    """The curated model list: alias, route, list price and a plus and minus for each."""
    path = os.environ.get("CATALOG_FILE", "")
    if not path or not Path(path).exists():
        return []
    return json.loads(Path(path).read_text())


def price_of(alias: str, catalog: list[dict[str, Any]]) -> tuple[float, float] | None:
    """List price per million tokens (input, output), or None when unknown."""
    entry = next((m for m in catalog if m["id"] == alias), None)
    if entry is None:
        return None
    if entry.get("input_per_m") is None:
        # An alias configured by hand: borrow the price of a listed model with the same route.
        entry = next((m for m in catalog if m.get("route") == entry.get("route") and m.get("input_per_m") is not None), None)
        if entry is None:
            return None
    return float(entry["input_per_m"]), float(entry["output_per_m"])


def name_of(alias: str, catalog: list[dict[str, Any]]) -> str:
    entry = next((m for m in catalog if m["id"] == alias), None)
    if entry is None:
        return alias
    if entry.get("input_per_m") is None:
        twin = next((m for m in catalog if m.get("route") == entry.get("route") and m["id"] != alias), None)
        return twin["name"] if twin else entry.get("route", alias).removeprefix("openrouter/")
    return entry["name"]


def with_cost(task: dict[str, Any], catalog: list[dict[str, Any]]) -> dict[str, Any]:
    """Adds the model's display name and an estimated cost: tokens times list price."""
    alias = task.get("model") or ""
    task["model_name"] = name_of(alias, catalog) if alias else ""
    price = price_of(alias, catalog) if alias else None
    tokens_in, tokens_out = int(task.get("tokens_in") or 0), int(task.get("tokens_out") or 0)
    task["cost_usd"] = None if price is None else round(tokens_in * price[0] / 1e6 + tokens_out * price[1] / 1e6, 6)
    return task


async def current_model(r: Any) -> str:
    return (await r.get("fleet:settings:model")) or os.environ.get("DEFAULT_MODEL", "agent-default")


class ModelIn(BaseModel):
    id: str


@app.get("/api/models", dependencies=[Depends(require_key)])
async def list_models(r: Any = Depends(get_redis)) -> dict[str, Any]:
    catalog = load_catalog()
    models = []
    for m in catalog:
        price = price_of(m["id"], catalog)
        if m.get("input_per_m") is None:  # hand-configured: describe it by the listed model on the same route
            twin = next((x for x in catalog if x.get("route") == m.get("route") and x["id"] != m["id"]), {})
            m = {**m, "plus": twin.get("plus", ""), "minus": twin.get("minus", "Not in the curated list, so no price or notes.")}
        models.append({
            "id": m["id"], "name": name_of(m["id"], catalog) if m.get("input_per_m") is None else m["name"],
            "route": m.get("route", "").removeprefix("openrouter/"),
            "input_per_m": None if price is None else price[0], "output_per_m": None if price is None else price[1],
            "plus": m.get("plus", ""), "minus": m.get("minus", ""), "configured": m.get("input_per_m") is None,
        })
    return {"current": await current_model(r), "models": models}


@app.post("/api/models/current", dependencies=[Depends(require_key)])
async def choose_model(body: ModelIn, r: Any = Depends(get_redis)) -> dict[str, str]:
    if body.id not in {m["id"] for m in load_catalog()}:
        raise HTTPException(status_code=422, detail=f"{body.id} is not in the model list.")
    await r.set("fleet:settings:model", body.id)
    await emit(r, "model.changed", model=body.id)
    return {"current": body.id}


@app.post("/api/reset", dependencies=[Depends(require_key)])
async def reset(r: Any = Depends(get_redis)) -> dict[str, int]:
    """Clears every review, approval and event. Agents and the chosen model are kept."""
    removed = 0
    for pattern in ("fleet:task:*", "fleet:approval:*", "fleet:generated:*"):
        async for key in r.scan_iter(pattern, count=500):
            removed += await r.delete(key)
    await r.delete(FILED, EVENTS)
    if await r.exists(TASKS):
        await r.xtrim(TASKS, maxlen=0, approximate=False)  # keeps the consumer group
    await emit(r, "results.cleared")
    return {"removed": removed}


class TaskIn(BaseModel):
    input: str = Field(min_length=1, max_length=20000)
    task_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.-]{1,64}$")


@app.get("/api/info", dependencies=[Depends(require_key)])
async def info() -> dict[str, Any]:
    """Where this fleet is running, as set by the chart for each environment."""
    return {
        "environment": os.environ.get("FLEET_ENVIRONMENT", "an unnamed cluster"),
        # Both zero when the fleet is a fixed size.
        "min_agents": int(os.environ.get("FLEET_MIN_AGENTS") or 0),
        "max_agents": int(os.environ.get("FLEET_MAX_AGENTS") or 0),
    }


@app.get("/healthz")
async def healthz() -> dict[str, bool]:
    return {"ok": True}


@app.post("/api/tasks", status_code=202, dependencies=[Depends(require_key)])
async def submit_task(body: TaskIn, r: Any = Depends(get_redis)) -> dict[str, str]:
    task_id = body.task_id or f"task-{uuid.uuid4().hex[:10]}"
    key = f"fleet:task:{task_id}"
    if await r.exists(key):
        raise HTTPException(status_code=409, detail=f"Task {task_id} already exists.")
    now = f"{time.time():.3f}"
    model = await current_model(r)
    fields = {"status": "queued", "input": body.input, "submitted_at": now, "model": model}
    named = INTERACTION.search(body.input)
    if named:
        fields["interaction_id"] = named.group(1)
        generated = await r.get(f"fleet:generated:{named.group(1)}")
        if generated:  # a call made by /api/generate carries its own answer key
            call = json.loads(generated)
            fields["expected_disposition"] = call["expected"]["disposition"]
            fields["difficulty"] = call["difficulty"]
    await r.hset(key, mapping=fields)
    await r.xadd(TASKS, {"task_id": task_id, "input": body.input, "model": model})
    await emit(r, "task.submitted", task_id)
    return {"task_id": task_id, "status": "queued"}


@app.get("/api/tasks", dependencies=[Depends(require_key)])
async def list_tasks(limit: int = 100, r: Any = Depends(get_redis)) -> list[dict[str, Any]]:
    rows = await scan_hashes(r, "fleet:task:*", "fleet:task:", "task_id")
    rows.sort(key=lambda t: float(t.get("submitted_at") or 0), reverse=True)
    catalog = load_catalog()
    rows = rows[: max(1, min(limit, 500))]
    for t in rows:
        t.pop("input", None)
        decision = ""
        if t.get("approval_id"):
            decision = canonical((await r.hget(f"fleet:approval:{t['approval_id']}", "disposition")) or "")
        if not decision and t.get("status") == "completed":
            decision = written_disposition(t.get("output") or "")
        t["decision"] = decision
        t["agrees"] = None if not (decision and t.get("expected_disposition")) else decision == t["expected_disposition"]
        t["output"] = (t.get("output") or "")[:200]
        with_cost(t, catalog)
    return rows


@app.get("/api/tasks/{task_id}", dependencies=[Depends(require_key)])
async def get_task(task_id: str, r: Any = Depends(get_redis)) -> dict[str, Any]:
    task = await r.hgetall(f"fleet:task:{task_id}")
    if not task:
        raise HTTPException(status_code=404, detail=f"No task {task_id}.")
    events = [event_view(i, f) for i, f in await r.xrange(EVENTS) if f.get("task_id") == task_id]

    # What the agent asked to file, if anything, and what it decided.
    approval: dict[str, Any] = {}
    if task.get("approval_id"):
        approval = await r.hgetall(f"fleet:approval:{task['approval_id']}")
        if approval:
            approval["approval_id"] = task["approval_id"]
    got = canonical(approval.get("disposition", "")) or written_disposition(task.get("output") or "")

    # The answer key, for calls that come from the evaluation set.
    expected = None
    if task.get("interaction_id"):
        call = next((c for c in load_dataset() if c["id"] == task["interaction_id"]), None)
        if call is None:
            generated = await r.get(f"fleet:generated:{task['interaction_id']}")
            call = json.loads(generated) if generated else None
        if call:
            expected = {**call["expected"], "type": call["type"], "difficulty": call["difficulty"]}
    with_cost(task, load_catalog())
    return {"task_id": task_id, **task, "events": events, "approval": approval or None, "got": got, "expected": expected}


@app.get("/api/agents", dependencies=[Depends(require_key)])
async def list_agents(r: Any = Depends(get_redis)) -> list[dict[str, Any]]:
    rows = await scan_hashes(r, "fleet:agent:*", "fleet:agent:", "name")

    def ordinal(a: dict[str, Any]) -> tuple[int, str]:
        tail = a["name"].rsplit("-", 1)[-1]
        return (int(tail) if tail.isdigit() else 10**6, a["name"])

    return sorted(rows, key=ordinal)


@app.post("/api/agents/{name}/crash", status_code=202, dependencies=[Depends(require_key)])
async def crash_agent(name: str, r: Any = Depends(get_redis)) -> dict[str, str]:
    """Asks one agent to exit abruptly, to show the fleet recovering.

    This service has no Kubernetes permissions. It leaves a note the agent
    reads; the agent kills itself and the cluster does the rest.
    """
    if not await r.exists(f"fleet:agent:{name}"):
        raise HTTPException(status_code=404, detail="no agent by that name is reporting")
    await r.set(f"fleet:crash:{name}", "1", ex=30)
    return {"agent": name, "status": "crash requested"}


@app.get("/api/summary", dependencies=[Depends(require_key)])
async def summary(r: Any = Depends(get_redis)) -> dict[str, Any]:
    tasks = await scan_hashes(r, "fleet:task:*", "fleet:task:", "task_id")
    by_status: dict[str, int] = {}
    tokens = 0
    cost = 0.0
    catalog = load_catalog()
    for t in tasks:
        by_status[t.get("status", "unknown")] = by_status.get(t.get("status", "unknown"), 0) + 1
        tokens += int(t.get("tokens_in") or 0) + int(t.get("tokens_out") or 0)
        cost += with_cost(t, catalog)["cost_usd"] or 0.0
    waiting = in_flight = 0
    try:
        for g in await r.xinfo_groups(TASKS):
            if g.get("name") == GROUP:
                in_flight = int(g.get("pending") or 0)
                waiting = int(g.get("lag") or 0)
    except Exception:
        pass
    approvals = await scan_hashes(r, "fleet:approval:*", "fleet:approval:", "approval_id")
    return {
        "filed": await r.hlen(FILED),
        "rejected": sum(a.get("status") == "rejected" for a in approvals),
        "tasks": by_status,
        "tokens": tokens,
        "cost_usd": round(cost, 6),
        "queue": {"waiting": waiting, "in_flight": in_flight},
        "approvals_pending": sum(a.get("status") == "pending" for a in approvals),
    }


@app.get("/api/agents/stats", dependencies=[Depends(require_key)])
async def agent_stats(r: Any = Depends(get_redis)) -> list[dict[str, Any]]:
    """What each agent has done since the last reset: volume, tokens, estimated cost, speed."""
    catalog = load_catalog()
    stats: dict[str, dict[str, Any]] = {}
    for t in await scan_hashes(r, "fleet:task:*", "fleet:task:", "task_id"):
        agent = t.get("agent")
        if not agent or t.get("status") not in ("completed", "failed", "dead"):
            continue
        a = stats.setdefault(agent, {"agent": agent, "reviews": 0, "failed": 0, "tokens": 0, "cost_usd": 0.0, "seconds": 0.0, "tool_calls": 0})
        if t.get("status") != "completed":
            a["failed"] += 1
            continue
        a["reviews"] += 1
        a["tokens"] += int(t.get("tokens_in") or 0) + int(t.get("tokens_out") or 0)
        a["cost_usd"] += with_cost(t, catalog)["cost_usd"] or 0.0
        a["seconds"] += float(t.get("seconds") or 0)
        a["tool_calls"] += int(t.get("tool_calls") or 0)
    out = []
    for a in stats.values():
        n = max(a["reviews"], 1)
        out.append({**a, "cost_usd": round(a["cost_usd"], 6), "avg_seconds": round(a["seconds"] / n, 1),
                    "avg_tokens": round(a["tokens"] / n), "avg_tool_calls": round(a["tool_calls"] / n, 1)})

    def ordinal(a: dict[str, Any]) -> int:
        tail = a["agent"].rsplit("-", 1)[-1]
        return int(tail) if tail.isdigit() else 10**6

    return sorted(out, key=ordinal)


@app.get("/api/approvals", dependencies=[Depends(require_key)])
async def list_approvals(r: Any = Depends(get_redis)) -> list[dict[str, Any]]:
    rows = await scan_hashes(r, "fleet:approval:*", "fleet:approval:", "approval_id")
    rows.sort(key=lambda a: float(a.get("requested_at") or 0), reverse=True)
    return rows


async def decide(r: Any, approval_id: str, decision: str) -> dict[str, Any]:
    key = f"fleet:approval:{approval_id}"
    approval = await r.hgetall(key)
    if not approval:
        raise HTTPException(status_code=404, detail=f"No approval {approval_id}.")
    if approval.get("status") != "pending":
        raise HTTPException(status_code=409, detail=f"Approval {approval_id} was already {approval.get('status')}.")
    now = f"{time.time():.3f}"
    await r.hset(key, mapping={"status": decision, "decided_at": now})
    if decision == "approved":
        # The write the agent asked for happens here, and only here.
        record = {k: approval[k] for k in ("interaction_id", "disposition", "qa_score", "notes") if k in approval}
        await r.hset(FILED, approval.get("interaction_id", approval_id), json.dumps({**record, "approval_id": approval_id, "filed_at": now}))
    await emit(r, f"approval.{decision}", approval_id=approval_id, interaction_id=approval.get("interaction_id", ""))
    return {"approval_id": approval_id, **approval, "status": decision, "decided_at": now}


@app.post("/api/approvals/{approval_id}/approve", dependencies=[Depends(require_key)])
async def approve(approval_id: str, r: Any = Depends(get_redis)) -> dict[str, Any]:
    return await decide(r, approval_id, "approved")


@app.post("/api/approvals/{approval_id}/reject", dependencies=[Depends(require_key)])
async def reject(approval_id: str, r: Any = Depends(get_redis)) -> dict[str, Any]:
    return await decide(r, approval_id, "rejected")


DASHES = dict.fromkeys(map(ord, "\u2010\u2011\u2012\u2013\u2014\u2212"), "-")
DISPOSITION = re.compile(r"disposition\W+(resolved|follow[- ]up|escalat)")


def canonical(word: str) -> str:
    """Maps the ways a model spells a disposition onto the three allowed values."""
    w = word.translate(DASHES).strip().lower()
    if w.startswith("escalat"):
        return "escalate"
    if w.startswith("follow"):
        return "follow-up needed"
    if w.startswith("resolved"):
        return "resolved"
    return ""


def written_disposition(text: str) -> str:
    found = DISPOSITION.search((text or "").translate(DASHES).lower())
    return canonical(found.group(1)) if found else ""


def load_dataset() -> list[dict[str, Any]]:
    path = os.environ.get("DATASET_FILE", "")
    if not path or not Path(path).exists():
        return []
    return json.loads(Path(path).read_text())


class GenerateIn(BaseModel):
    type: str = "random"
    outcome: str = "random"


@app.get("/api/generate/options", dependencies=[Depends(require_key)])
async def generate_options() -> dict[str, list[str]]:
    return {"types": list(callgen.TYPES), "outcomes": callgen.OUTCOMES}


@app.post("/api/generate", dependencies=[Depends(require_key)])
async def generate_call(body: GenerateIn, r: Any = Depends(get_redis)) -> dict[str, str]:
    """Composes one new call. The answer key is kept server-side and only
    shown once the call has been reviewed."""
    kind = random.choice(list(callgen.TYPES)) if body.type == "random" else body.type
    outcome = random.choice(callgen.OUTCOMES) if body.outcome == "random" else body.outcome
    if kind not in callgen.TYPES or outcome not in callgen.OUTCOMES:
        raise HTTPException(status_code=422, detail="Unknown call type or outcome.")
    call_id = f"INT-9{random.randrange(1000, 10000)}"
    call = callgen.compose(kind, outcome, random.random() < 0.5, random.randrange(10**6), call_id)
    await r.set(f"fleet:generated:{call_id}", json.dumps(call), ex=86400)
    return {"interaction_id": call_id, "type": kind, "transcript": call["transcript"]}


class QueueSetIn(BaseModel):
    rounds: int = Field(default=1, ge=1, le=10)


@app.get("/api/dataset", dependencies=[Depends(require_key)])
async def dataset_info() -> dict[str, Any]:
    calls = load_dataset()
    expected: dict[str, int] = {}
    for c in calls:
        d = c["expected"]["disposition"]
        expected[d] = expected.get(d, 0) + 1
    return {"calls": len(calls), "expected": expected}


@app.post("/api/dataset/queue", status_code=202, dependencies=[Depends(require_key)])
async def queue_dataset(body: QueueSetIn, r: Any = Depends(get_redis)) -> dict[str, Any]:
    """Queues every call in the evaluation set, `rounds` times over."""
    calls = load_dataset()
    if not calls:
        raise HTTPException(status_code=404, detail="No evaluation set is mounted.")
    run = uuid.uuid4().hex[:6]
    model = await current_model(r)
    queued = 0
    for n in range(body.rounds):
        for c in calls:
            task_id = f"set-{run}-{n + 1}-{c['id']}"
            await r.hset(
                f"fleet:task:{task_id}",
                mapping={
                    "status": "queued", "input": c["transcript"], "submitted_at": f"{time.time():.3f}",
                    "interaction_id": c["id"], "expected_disposition": c["expected"]["disposition"],
                    "difficulty": c["difficulty"], "run": run, "model": model,
                },
            )
            await r.xadd(TASKS, {"task_id": task_id, "input": c["transcript"], "model": model})
            queued += 1
    await emit(r, "dataset.queued", run=run, tasks=queued)
    return {"run": run, "queued": queued}


async def score_tasks(r: Any, tasks: list[dict[str, Any]]) -> dict[str, Any]:
    """Compares each finished review's disposition with the answer key."""
    catalog = load_catalog()
    done = [t for t in tasks if t.get("status") == "completed"]
    failed = [t for t in tasks if t.get("status") in ("failed", "dead")]
    wrong = []
    by_difficulty: dict[str, dict[str, int]] = {}
    cost = seconds = 0.0
    for t in done:
        # Judge the action first: the disposition the agent actually filed for
        # approval. Fall back to its written reply only if it filed nothing.
        got = ""
        if t.get("approval_id"):
            got = canonical((await r.hget(f"fleet:approval:{t['approval_id']}", "disposition")) or "")
        if not got:
            got = written_disposition(t.get("output") or "") or "no disposition given"
        bucket = by_difficulty.setdefault(t.get("difficulty", "unknown"), {"correct": 0, "total": 0})
        bucket["total"] += 1
        cost += with_cost(t, catalog)["cost_usd"] or 0.0
        seconds += float(t.get("seconds") or 0)
        if got == t["expected_disposition"]:
            bucket["correct"] += 1
        else:
            wrong.append({"task_id": t["task_id"], "interaction_id": t.get("interaction_id", ""),
                          "expected": t["expected_disposition"], "got": got, "difficulty": t.get("difficulty", "")})
    wrong.sort(key=lambda w: w["interaction_id"])
    reasons: dict[str, int] = {}
    for t in failed:
        why = re.sub(r" in agent \S+$", "", (t.get("error") or "unknown"))[:80]
        reasons[why] = reasons.get(why, 0) + 1
    alias = next((t.get("model") for t in tasks if t.get("model")), "")
    return {
        "total": len(tasks),
        "scored": len(done),
        "correct": len(done) - len(wrong),
        "failed": len(failed),
        "failure_reasons": reasons,
        "unfinished": len(tasks) - len(done) - len(failed),
        "by_difficulty": by_difficulty,
        "wrong": wrong,
        "model": alias,
        "model_name": name_of(alias, catalog) if alias else "",
        "cost_usd": round(cost, 6),
        "avg_seconds": round(seconds / len(done), 1) if done else 0,
    }


async def set_tasks(r: Any) -> list[dict[str, Any]]:
    return [
        t for t in await scan_hashes(r, "fleet:task:*", "fleet:task:", "task_id")
        if t.get("expected_disposition") and t.get("run")
    ]


@app.get("/api/dataset/score", dependencies=[Depends(require_key)])
async def dataset_score(run: str = "", r: Any = Depends(get_redis)) -> dict[str, Any]:
    """The most recent run of the sample set, or the run named."""
    tasks = await set_tasks(r)
    if not run and tasks:
        run = max(tasks, key=lambda t: float(t.get("submitted_at") or 0)).get("run", "")
    return {"run": run, **await score_tasks(r, [t for t in tasks if t.get("run") == run])}


@app.get("/api/dataset/runs", dependencies=[Depends(require_key)])
async def dataset_runs(r: Any = Depends(get_redis)) -> list[dict[str, Any]]:
    """Every run of the sample set since the last reset, newest first: one line per model tried."""
    by_run: dict[str, list[dict[str, Any]]] = {}
    for t in await set_tasks(r):
        by_run.setdefault(t["run"], []).append(t)
    runs = []
    for run, tasks in by_run.items():
        score = await score_tasks(r, tasks)
        score.pop("wrong")
        runs.append({"run": run, "started": min(float(t.get("submitted_at") or 0) for t in tasks), **score})
    return sorted(runs, key=lambda x: -x["started"])


async def event_stream(r: Any, replay: int = 50, block_ms: int = 15000) -> AsyncIterator[str]:
    """Server-sent events: the last few events first, then new ones as they happen."""
    recent = list(reversed(await r.xrevrange(EVENTS, count=replay)))
    last_id = recent[-1][0] if recent else "$"
    for event_id, fields in recent:
        yield f"id: {event_id}\ndata: {json.dumps(event_view(event_id, fields))}\n\n"
    if last_id == "$":
        # Resolve "$" once, so events arriving between reads are not skipped.
        last_id = f"{int(time.time() * 1000)}-0"
    while True:
        batch = await r.xread({EVENTS: last_id}, count=100, block=block_ms)
        if not batch:
            yield ": keep-alive\n\n"
            continue
        for event_id, fields in batch[0][1]:
            last_id = event_id
            yield f"id: {event_id}\ndata: {json.dumps(event_view(event_id, fields))}\n\n"
        await asyncio.sleep(0)


@app.get("/api/events/stream", dependencies=[Depends(require_key)])
async def stream(r: Any = Depends(get_redis)) -> StreamingResponse:
    return StreamingResponse(
        event_stream(r),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
