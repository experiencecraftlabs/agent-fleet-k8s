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
    assert (await c.get("/api/info")).status_code == 401
    for path in ("/api/tasks", "/api/agents", "/api/summary", "/api/approvals", "/api/events/stream"):
        assert (await c.get(path)).status_code == 401, path
    assert (await c.post("/api/tasks", json={"input": "x"})).status_code == 401
    assert (await c.get("/api/agents", headers={"Authorization": "Bearer wrong"})).status_code == 401


async def test_submit_puts_task_on_the_queue(client):
    c, r = client
    res = await c.post("/api/tasks", headers=KEY, json={"input": "Agent: hello", "task_id": "t1"})
    assert res.status_code == 202 and res.json() == {"task_id": "t1", "status": "queued"}
    queued = await r.xrange(api.TASKS)
    assert queued[0][1] == {"task_id": "t1", "input": "Agent: hello", "model": "agent-default"}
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
    done = (await c.get("/api/summary", headers=KEY)).json()
    assert done["filed"] == 1 and done["rejected"] == 1 and done["approvals_pending"] == 0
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


CATALOG = [
    {"id": "agent-default", "name": "Configured in .env", "route": "openrouter/anthropic/claude-haiku-4.5"},
    {"id": "small", "name": "Small model", "route": "openrouter/x/small", "input_per_m": 0.03, "output_per_m": 0.14, "plus": "cheap", "minus": "weak"},
    {"id": "haiku-4.5", "name": "Claude Haiku 4.5", "route": "openrouter/anthropic/claude-haiku-4.5", "input_per_m": 1.0, "output_per_m": 5.0, "plus": "accurate", "minus": "pricier"},
]


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    import json

    f = tmp_path / "catalog.json"
    f.write_text(json.dumps(CATALOG))
    monkeypatch.setenv("CATALOG_FILE", str(f))


async def test_model_can_be_chosen_and_new_tasks_use_it(client, catalog):
    c, r = client
    listed = (await c.get("/api/models", headers=KEY)).json()
    assert listed["current"] == "agent-default"
    hand = next(m for m in listed["models"] if m["id"] == "agent-default")
    assert hand["name"] == "Claude Haiku 4.5" and hand["input_per_m"] == 1.0, "a hand-configured alias borrows the listed price for its route"

    assert (await c.post("/api/models/current", headers=KEY, json={"id": "nope"})).status_code == 422
    assert (await c.post("/api/models/current", headers=KEY, json={"id": "small"})).json() == {"current": "small"}
    await c.post("/api/tasks", headers=KEY, json={"input": "x", "task_id": "m1"})
    assert (await r.xrange(api.TASKS))[0][1]["model"] == "small"
    assert (await r.hgetall("fleet:task:m1"))["model"] == "small"


async def test_cost_is_tokens_times_list_price(client, catalog):
    c, r = client
    await r.hset("fleet:task:a", mapping={"status": "completed", "agent": "agent-0", "model": "haiku-4.5", "tokens_in": 10000, "tokens_out": 1000, "seconds": 6, "tool_calls": 4, "submitted_at": 2})
    await r.hset("fleet:task:b", mapping={"status": "completed", "agent": "agent-1", "model": "small", "tokens_in": 10000, "tokens_out": 1000, "seconds": 4, "tool_calls": 2, "submitted_at": 1})
    await r.hset("fleet:task:c", mapping={"status": "failed", "agent": "agent-1", "model": "small", "error": "timed out"})

    await r.hset("fleet:approval:APR-7", mapping={"status": "pending", "disposition": "Escalated"})
    await r.hset("fleet:task:a", mapping={"approval_id": "APR-7", "expected_disposition": "escalate"})
    await r.hset("fleet:task:b", mapping={"output": "DISPOSITION: resolved", "expected_disposition": "escalate"})
    tasks = {t["task_id"]: t for t in (await c.get("/api/tasks", headers=KEY)).json()}
    assert tasks["a"]["decision"] == "escalate" and tasks["a"]["agrees"] is True
    assert tasks["b"]["decision"] == "resolved" and tasks["b"]["agrees"] is False
    assert tasks["c"]["decision"] == "" and tasks["c"]["agrees"] is None
    assert tasks["a"]["cost_usd"] == 0.015 and tasks["a"]["model_name"] == "Claude Haiku 4.5"
    assert tasks["b"]["cost_usd"] == 0.00044
    assert (await c.get("/api/summary", headers=KEY)).json()["cost_usd"] == 0.01544

    stats = (await c.get("/api/agents/stats", headers=KEY)).json()
    assert [s["agent"] for s in stats] == ["agent-0", "agent-1"]
    assert stats[0]["cost_usd"] == 0.015 and stats[0]["avg_seconds"] == 6.0 and stats[0]["avg_tool_calls"] == 4.0
    assert stats[1]["reviews"] == 1 and stats[1]["failed"] == 1


async def test_reset_clears_results_but_keeps_the_fleet(client, catalog):
    c, r = client
    await c.post("/api/models/current", headers=KEY, json={"id": "small"})
    await c.post("/api/tasks", headers=KEY, json={"input": "x", "task_id": "z1"})
    await r.xgroup_create(api.TASKS, api.GROUP, id="0", mkstream=True)
    await r.hset("fleet:approval:APR-1", mapping={"status": "pending"})
    await r.hset("fleet:agent:agent-0", mapping={"state": "idle"})

    assert (await c.post("/api/reset", headers=KEY)).json()["removed"] == 2
    assert (await c.get("/api/tasks", headers=KEY)).json() == []
    assert (await c.get("/api/approvals", headers=KEY)).json() == []
    assert await r.xlen(api.TASKS) == 0 and len(await r.xinfo_groups(api.TASKS)) == 1, "the queue is emptied, its consumer group kept"
    assert len((await c.get("/api/agents", headers=KEY)).json()) == 1
    assert (await c.get("/api/models", headers=KEY)).json()["current"] == "small"


async def test_crash_request_leaves_a_note_for_a_reporting_agent(client):
    c, r = client
    assert (await c.post("/api/agents/agent-3/crash")).status_code == 401
    assert (await c.post("/api/agents/agent-3/crash", headers=KEY)).status_code == 404
    await r.hset("fleet:agent:agent-3", mapping={"state": "working"})
    assert (await c.post("/api/agents/agent-3/crash", headers=KEY)).status_code == 202
    assert await r.get("fleet:crash:agent-3") == "1" and 0 < await r.ttl("fleet:crash:agent-3") <= 30


async def test_info_reports_where_it_runs_and_the_scaling_range(client, monkeypatch):
    c, _ = client
    assert (await c.get("/api/info", headers=KEY)).json() == {"environment": "an unnamed cluster", "min_agents": 0, "max_agents": 0}
    monkeypatch.setenv("FLEET_ENVIRONMENT", "k3d")
    monkeypatch.setenv("FLEET_MIN_AGENTS", "3")
    monkeypatch.setenv("FLEET_MAX_AGENTS", "10")
    assert (await c.get("/api/info", headers=KEY)).json() == {"environment": "k3d", "min_agents": 3, "max_agents": 10}
