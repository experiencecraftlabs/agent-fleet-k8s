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
import time
import uuid
from typing import Any, AsyncIterator

import redis.asyncio as aioredis
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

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
    await r.hset(key, mapping={"status": "queued", "input": body.input, "submitted_at": now})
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
    return {"task_id": task_id, **task, "events": events}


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
