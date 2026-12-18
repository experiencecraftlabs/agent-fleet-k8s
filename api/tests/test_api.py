import sys
from pathlib import Path

import fakeredis
import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as api  # noqa: E402

KEY = {"Authorization": "Bearer test-key"}


@pytest.fixture
async def client(monkeypatch):
    monkeypatch.setenv("CONTROL_API_KEY", "test-key")
    r = fakeredis.FakeAsyncRedis(decode_responses=True)
    api.app.state.redis = r
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="http://api") as c:
        yield c, r


async def test_every_api_route_needs_the_key(client):
    c, _ = client
    assert (await c.get("/healthz")).status_code == 200
    for path in ("/api/tasks", "/api/agents", "/api/summary", "/api/approvals", "/api/events/stream"):
        assert (await c.get(path)).status_code == 401, path
    assert (await c.post("/api/tasks", json={"input": "x"})).status_code == 401
    assert (await c.get("/api/agents", headers={"Authorization": "Bearer wrong"})).status_code == 401


async def test_submit_puts_task_on_the_queue(client):
    c, r = client
    res = await c.post("/api/tasks", headers=KEY, json={"input": "Agent: hello", "task_id": "t1"})
    assert res.status_code == 202 and res.json() == {"task_id": "t1", "status": "queued"}
    queued = await r.xrange(api.TASKS)
    assert queued[0][1] == {"task_id": "t1", "input": "Agent: hello"}
    assert (await c.post("/api/tasks", headers=KEY, json={"input": "again", "task_id": "t1"})).status_code == 409

    await r.hset("fleet:task:t1", mapping={"status": "completed", "agent": "agent-2", "output": "QA SCORE: 4"})
    listed = (await c.get("/api/tasks", headers=KEY)).json()
    assert listed[0]["task_id"] == "t1" and listed[0]["status"] == "completed" and "input" not in listed[0]
    detail = (await c.get("/api/tasks/t1", headers=KEY)).json()
    assert detail["input"] == "Agent: hello" and detail["events"][0]["type"] == "task.submitted"
    assert (await c.get("/api/tasks/nope", headers=KEY)).status_code == 404


async def test_agents_are_listed_in_ordinal_order(client):
    c, r = client
    for n in ("agent-10", "agent-2", "agent-0"):
        await r.hset(f"fleet:agent:{n}", mapping={"state": "idle", "model": "agent-default"})
    names = [a["name"] for a in (await c.get("/api/agents", headers=KEY)).json()]
    assert names == ["agent-0", "agent-2", "agent-10"]


async def test_approval_files_the_write_once(client):
    c, r = client
    await r.hset("fleet:approval:APR-1", mapping={"status": "pending", "interaction_id": "INT-1001", "disposition": "escalate", "qa_score": "3", "notes": "n", "requested_at": "1"})
    await r.hset("fleet:approval:APR-2", mapping={"status": "pending", "interaction_id": "INT-1002", "disposition": "resolved", "qa_score": "5", "notes": "n", "requested_at": "2"})

    assert (await c.get("/api/summary", headers=KEY)).json()["approvals_pending"] == 2
    assert await r.hlen(api.FILED) == 0, "nothing is filed before a human decides"

    assert (await c.post("/api/approvals/APR-1/approve", headers=KEY)).json()["status"] == "approved"
    assert "INT-1001" in await r.hgetall(api.FILED)
    assert (await c.post("/api/approvals/APR-1/approve", headers=KEY)).status_code == 409

    assert (await c.post("/api/approvals/APR-2/reject", headers=KEY)).json()["status"] == "rejected"
    assert "INT-1002" not in await r.hgetall(api.FILED), "a rejected write is never filed"
    assert (await c.post("/api/approvals/APR-9/approve", headers=KEY)).status_code == 404
    kinds = [f["type"] for _, f in await r.xrange(api.EVENTS)]
    assert kinds == ["approval.approved", "approval.rejected"]


async def test_event_stream_replays_then_follows(client):
    _, r = client
    await api.emit(r, "task.submitted", "t1")
    gen = api.event_stream(r, block_ms=50)
    first = await gen.__anext__()
    assert '"type": "task.submitted"' in first and first.startswith("id: ")
    await api.emit(r, "task.completed", "t1", seconds=1.5)
    nxt = await gen.__anext__()
    assert '"type": "task.completed"' in nxt and '"seconds": 1.5' in nxt
    await gen.aclose()
