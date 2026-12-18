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


class TaskIn(BaseModel):
    input: str = Field(min_length=1, max_length=20000)
    task_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.-]{1,64}$")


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
    fields = {"status": "queued", "input": body.input, "submitted_at": now}
    named = INTERACTION.search(body.input)
    if named:
        fields["interaction_id"] = named.group(1)
        generated = await r.get(f"fleet:generated:{named.group(1)}")
        if generated:  # a call made by /api/generate carries its own answer key
            call = json.loads(generated)
            fields["expected_disposition"] = call["expected"]["disposition"]
            fields["difficulty"] = call["difficulty"]
    await r.hset(key, mapping=fields)
    await r.xadd(TASKS, {"task_id": task_id, "input": body.input})
    await emit(r, "task.submitted", task_id)
    return {"task_id": task_id, "status": "queued"}


@app.get("/api/tasks", dependencies=[Depends(require_key)])
async def list_tasks(limit: int = 100, r: Any = Depends(get_redis)) -> list[dict[str, Any]]:
    rows = await scan_hashes(r, "fleet:task:*", "fleet:task:", "task_id")
    rows.sort(key=lambda t: float(t.get("submitted_at") or 0), reverse=True)
    for t in rows:
        t.pop("input", None)
        t["output"] = (t.get("output") or "")[:200]
    return rows[: max(1, min(limit, 500))]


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
    return {"task_id": task_id, **task, "events": events, "approval": approval or None, "got": got, "expected": expected}


@app.get("/api/agents", dependencies=[Depends(require_key)])
async def list_agents(r: Any = Depends(get_redis)) -> list[dict[str, Any]]:
    rows = await scan_hashes(r, "fleet:agent:*", "fleet:agent:", "name")

    def ordinal(a: dict[str, Any]) -> tuple[int, str]:
        tail = a["name"].rsplit("-", 1)[-1]
        return (int(tail) if tail.isdigit() else 10**6, a["name"])

    return sorted(rows, key=ordinal)


@app.get("/api/summary", dependencies=[Depends(require_key)])
async def summary(r: Any = Depends(get_redis)) -> dict[str, Any]:
    tasks = await scan_hashes(r, "fleet:task:*", "fleet:task:", "task_id")
    by_status: dict[str, int] = {}
    tokens = 0
    for t in tasks:
        by_status[t.get("status", "unknown")] = by_status.get(t.get("status", "unknown"), 0) + 1
        tokens += int(t.get("tokens_in") or 0) + int(t.get("tokens_out") or 0)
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
        "tasks": by_status,
        "tokens": tokens,
        "queue": {"waiting": waiting, "in_flight": in_flight},
        "approvals_pending": sum(a.get("status") == "pending" for a in approvals),
    }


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
    queued = 0
    for n in range(body.rounds):
        for c in calls:
            task_id = f"set-{run}-{n + 1}-{c['id']}"
            await r.hset(
                f"fleet:task:{task_id}",
                mapping={
                    "status": "queued", "input": c["transcript"], "submitted_at": f"{time.time():.3f}",
                    "interaction_id": c["id"], "expected_disposition": c["expected"]["disposition"],
                    "difficulty": c["difficulty"], "run": run,
                },
            )
            await r.xadd(TASKS, {"task_id": task_id, "input": c["transcript"]})
            queued += 1
    await emit(r, "dataset.queued", run=run, tasks=queued)
    return {"run": run, "queued": queued}


@app.get("/api/dataset/score", dependencies=[Depends(require_key)])
async def dataset_score(run: str = "", r: Any = Depends(get_redis)) -> dict[str, Any]:
    """Compares each finished review's disposition with the answer key."""
    tasks = [
        t for t in await scan_hashes(r, "fleet:task:*", "fleet:task:", "task_id")
        if t.get("expected_disposition") and t.get("run")
    ]
    if not run and tasks:
        # Default to the most recent run, so an earlier run never muddies the score.
        run = max(tasks, key=lambda t: float(t.get("submitted_at") or 0)).get("run", "")
    if run:
        tasks = [t for t in tasks if t.get("run") == run]
    done = [t for t in tasks if t.get("status") == "completed"]
    failed = [t for t in tasks if t.get("status") in ("failed", "dead")]
    wrong = []
    by_difficulty: dict[str, dict[str, int]] = {}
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
    return {
        "total": len(tasks),
        "scored": len(done),
        "correct": len(done) - len(wrong),
        "failed": len(failed),
        "failure_reasons": reasons,
        "unfinished": len(tasks) - len(done) - len(failed),
        "by_difficulty": by_difficulty,
        "wrong": wrong,
    }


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
