import json
import sys
from pathlib import Path

import fakeredis
import httpx
import openai
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from worker import EVENTS, GROUP, TASKS, Settings, Worker, load_profile  # noqa: E402


def completion(text: str) -> dict:
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "created": 0,
        "model": "agent-default",
        "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": text}}],
        "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
    }


def gateway(handler) -> openai.AsyncOpenAI:
    return openai.AsyncOpenAI(
        base_url="http://gateway.test/v1",
        api_key="sk-test",
        max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


def make_worker(name: str, r, handler, **overrides) -> Worker:
    s = Settings(
        name=name,
        redis_url="redis://unused",
        gateway_url="http://gateway.test/v1",
        gateway_key="sk-test",
        profile={"model": "agent-default", "max_turns": 3, "task_timeout_seconds": 10, "instructions": "Score the call."},
        block_ms=10,
        blocked_backoff_seconds=0.01,
        **overrides,
    )
    return Worker(s, redis_client=r, openai_client=gateway(handler))


async def events(r) -> list[dict]:
    return [f for _, f in await r.xrange(EVENTS)]


@pytest.fixture
def r():
    return fakeredis.FakeAsyncRedis(decode_responses=True)


async def test_task_is_completed_and_acknowledged(r):
    seen = {}

    def ok(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers["authorization"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=completion("QA score: 4/5"))

    w = make_worker("agent-0", r, ok)
    await w.setup()
    await r.xadd(TASKS, {"task_id": "t1", "input": "Agent: hello. Customer: hi."})

    assert await w.run_once() is True

    task = await r.hgetall("fleet:task:t1")
    assert task["status"] == "completed"
    assert task["agent"] == "agent-0"
    assert task["output"] == "QA score: 4/5"
    assert task["tokens_in"] == "11" and task["tokens_out"] == "7"
    assert [e["type"] for e in await events(r)] == ["task.started", "task.completed"]
    assert (await r.xpending(TASKS, GROUP))["pending"] == 0
    assert seen["auth"] == "Bearer sk-test"
    assert seen["body"]["model"] == "agent-default"
    assert (await r.hgetall("fleet:agent:agent-0"))["state"] == "idle"


async def test_idle_queue_returns_false(r):
    w = make_worker("agent-0", r, lambda req: httpx.Response(500))
    await w.setup()
    assert await w.run_once() is False


async def test_refused_agent_leaves_task_for_another(r):
    def refused(request):
        return httpx.Response(401, json={"error": {"message": "Budget has been exceeded", "type": "budget_exceeded"}})

    def ok(request):
        return httpx.Response(200, json=completion("done by the other agent"))

    blocked = make_worker("agent-3", r, refused)
    await blocked.setup()
    await r.xadd(TASKS, {"task_id": "t2", "input": "transcript"})
    await blocked.run_once()

    assert (await r.hgetall("fleet:task:t2"))["status"] == "queued"
    assert (await r.xpending(TASKS, GROUP))["pending"] == 1, "task must stay claimable"
    assert "agent.blocked" in [e["type"] for e in await events(r)]

    healthy = make_worker("agent-4", r, ok, claim_idle_ms=0)
    assert await healthy.run_once() is True
    task = await r.hgetall("fleet:task:t2")
    assert task["status"] == "completed" and task["agent"] == "agent-4"
    assert (await r.xpending(TASKS, GROUP))["pending"] == 0


async def test_abandoned_task_is_adopted(r):
    """A pod killed mid-task never acknowledges; a peer must pick the task up."""
    dead = make_worker("agent-1", r, lambda req: httpx.Response(200, json=completion("x")))
    await dead.setup()
    await r.xadd(TASKS, {"task_id": "t3", "input": "transcript"})
    assert await dead.next_task() is not None  # delivered, then the pod dies

    peer = make_worker("agent-2", r, lambda req: httpx.Response(200, json=completion("recovered")), claim_idle_ms=0)
    assert await peer.run_once() is True
    task = await r.hgetall("fleet:task:t3")
    assert task["status"] == "completed" and task["agent"] == "agent-2" and task["attempt"] == "2"


async def test_model_error_fails_the_task_without_retry_loop(r):
    w = make_worker("agent-0", r, lambda req: httpx.Response(500, json={"error": {"message": "upstream broke"}}))
    await w.setup()
    await r.xadd(TASKS, {"task_id": "t4", "input": "transcript"})
    await w.run_once()
    assert (await r.hgetall("fleet:task:t4"))["status"] == "failed"
    assert (await r.xpending(TASKS, GROUP))["pending"] == 0


async def test_delivery_limit_dead_letters(r):
    w = make_worker("agent-0", r, lambda req: httpx.Response(200, json=completion("x")), claim_idle_ms=0, max_deliveries=1)
    await w.setup()
    await r.xadd(TASKS, {"task_id": "t5", "input": "transcript"})
    assert await w.next_task() is not None  # delivery 1, never acknowledged
    await w.run_once()  # delivery 2 exceeds the limit
    assert (await r.hgetall("fleet:task:t5"))["status"] == "dead"
    assert (await r.xpending(TASKS, GROUP))["pending"] == 0


def test_profile_overrides_apply_per_agent(tmp_path):
    f = tmp_path / "profiles.json"
    f.write_text(json.dumps({"default": {"instructions": "base", "max_turns": 4}, "overrides": {"agent-3": {"max_turns": 2}}}))
    assert load_profile("agent-0", str(f))["max_turns"] == 4
    three = load_profile("agent-3", str(f))
    assert three["max_turns"] == 2 and three["instructions"] == "base" and three["model"] == "agent-default"


async def test_a_task_can_name_its_own_model(r):
    seen = {}

    def ok(request: httpx.Request) -> httpx.Response:
        seen["model"] = json.loads(request.content)["model"]
        return httpx.Response(200, json=completion("ok"))

    w = make_worker("agent-0", r, ok)
    await w.setup()
    await r.xadd(TASKS, {"task_id": "t7", "input": "transcript", "model": "haiku-4.5"})
    await w.run_once()
    assert seen["model"] == "haiku-4.5"
    assert (await r.hgetall("fleet:task:t7"))["model"] == "haiku-4.5"
    assert (await r.hgetall("fleet:agent:agent-0"))["model"] == "haiku-4.5"


async def test_crash_on_request_leaves_the_task_for_a_peer(r):
    """The operator's crash note kills the agent mid-task; a peer finishes the work."""
    await r.xadd(TASKS, {"task_id": "t-crash", "input": "call"})
    doomed = make_worker("agent-0", r, lambda req: httpx.Response(200, json=completion("unused")))
    await doomed.setup()
    msg_id, fields = await doomed.next_task()
    doomed.current_msg, doomed.current_task, doomed.state = msg_id, "t-crash", "working"

    died = []
    doomed.die = lambda: died.append(True)
    await doomed.crash_if_told()
    assert not died, "no note, no crash"

    await r.set("fleet:crash:agent-0", "1")
    await doomed.crash_if_told()
    assert died and await r.get("fleet:crash:agent-0") is None
    assert (await r.hget("fleet:agent:agent-0", "state")) == "crashed"
    assert any(e["type"] == "agent.crashed" and e["task_id"] == "t-crash" for e in await events(r))

    peer = make_worker("agent-1", r, lambda req: httpx.Response(200, json=completion("DISPOSITION: resolved")), claim_idle_ms=0)
    assert await peer.run_once()
    task = await r.hgetall("fleet:task:t-crash")
    assert task["status"] == "completed" and task["agent"] == "agent-1" and task["attempt"] == "2"
    assert (await r.xpending(TASKS, GROUP))["pending"] == 0


async def test_a_working_agent_renews_its_lease(r):
    """Heartbeats keep a live agent's claim fresh, so a peer does not adopt work still in hand."""
    import asyncio

    await r.xadd(TASKS, {"task_id": "t-lease", "input": "call"})
    owner = make_worker("agent-0", r, lambda req: httpx.Response(200, json=completion("x")))
    await owner.setup()
    msg_id, _ = await owner.next_task()
    owner.current_msg = msg_id
    await asyncio.sleep(0.08)
    await owner.beat()
    idle = (await r.xpending_range(TASKS, GROUP, min=msg_id, max=msg_id, count=1))[0]
    assert idle["time_since_delivered"] < 60 and idle["times_delivered"] == 1
    assert (await r.hget("fleet:agent:agent-0", "since")) is not None

    peer = make_worker("agent-1", r, lambda req: httpx.Response(200, json=completion("x")), claim_idle_ms=60)
    assert await peer.next_task() is None


async def test_clean_shutdown_finishes_then_gives_up_its_seat(r):
    """Asked to stop (scale-down, rollout), an agent completes its call and removes its heartbeat."""
    await r.xadd(TASKS, {"task_id": "t-last", "input": "call"})
    w = make_worker("agent-9", r, lambda req: httpx.Response(200, json=completion("DISPOSITION: resolved")))
    w.stopping.set()
    original = w.run_once

    async def one_more() -> bool:  # the call already in hand when the signal arrived
        return await original()

    await w.setup()
    await one_more()
    await w.run()
    assert (await r.hget("fleet:task:t-last", "status")) == "completed"
    assert not await r.exists("fleet:agent:agent-9")
    assert [e["type"] for e in await events(r)][-1] == "agent.offline"
    assert (await r.xpending(TASKS, GROUP))["pending"] == 0
