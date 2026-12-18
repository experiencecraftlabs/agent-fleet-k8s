"""The agent against the real tool service, with only the model mocked."""

import asyncio
import json
import socket
import sys
from pathlib import Path

import fakeredis
import httpx
import pytest
import uvicorn

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "agent"))
sys.path.insert(0, str(ROOT / "tools"))

import server as tool_server  # noqa: E402
from test_worker import completion, events, make_worker  # noqa: E402
from worker import GROUP, TASKS  # noqa: E402


def tool_call(call_id: str, name: str, args: dict) -> dict:
    msg = completion("")
    msg["choices"][0]["finish_reason"] = "tool_calls"
    msg["choices"][0]["message"] = {
        "role": "assistant",
        "content": None,
        "tool_calls": [{"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}],
    }
    return msg


def scripted_model(steps: list[dict], seen: list[dict]):
    """A model that plays back a fixed sequence, recording what it was sent."""
    it = iter(steps)

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=next(it))

    return handler


@pytest.fixture
async def tools_url(monkeypatch):
    r = fakeredis.FakeAsyncRedis(decode_responses=True)
    monkeypatch.setattr(tool_server, "_redis", r)
    monkeypatch.setattr(tool_server, "REDIS_URL", "redis://fake")
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    srv = uvicorn.Server(uvicorn.Config(tool_server.build_app(), host="127.0.0.1", port=port, log_level="warning"))
    task = asyncio.create_task(srv.serve())
    for _ in range(100):
        if srv.started:
            break
        await asyncio.sleep(0.05)
    yield f"http://127.0.0.1:{port}/mcp", r
    srv.should_exit = True
    await task


async def test_agent_uses_tools_and_write_waits_for_approval(tools_url):
    url, shared = tools_url
    seen: list[dict] = []
    model = scripted_model(
        [
            tool_call("c1", "get_interaction", {"interaction_id": "INT-1001"}),
            tool_call("c2", "search_knowledge", {"query": "identity verification payment plan"}),
            tool_call("c3", "file_disposition", {"interaction_id": "INT-1001", "disposition": "escalate", "qa_score": 3, "notes": "Payment plan set up after partial verification."}),
            completion("DISPOSITION: escalate (pending approval)"),
        ],
        seen,
    )
    w = make_worker("agent-0", shared, model)
    w.s.tools_url = url
    w.s.profile["max_turns"] = 6
    await w.setup()
    await shared.xadd(TASKS, {"task_id": "t1", "input": "Interaction ID: INT-1001 ..."})

    assert await w.run_once() is True

    task = await shared.hgetall("fleet:task:t1")
    assert task["status"] == "completed", task
    assert task["tools_available"] == "3" and task["tool_calls"] == "3"

    offered = sorted(t["function"]["name"] for t in seen[0]["tools"])
    assert offered == ["file_disposition", "get_interaction", "search_knowledge"]
    def text(content):
        return content if isinstance(content, str) else "".join(part.get("text", "") for part in content)

    tool_results = [text(m["content"]) for m in seen[-1]["messages"] if m["role"] == "tool"]
    assert '"queue": "Billing"' in tool_results[0]
    assert "two factors" in tool_results[1]
    assert "Submitted for human approval as APR-" in tool_results[2]

    approvals = [k async for k in shared.scan_iter("fleet:approval:*")]
    assert len(approvals) == 1
    assert f"fleet:approval:{task['approval_id']}" == approvals[0], "task records which approval it filed"
    approval = await shared.hgetall(approvals[0])
    assert approval["status"] == "pending" and approval["disposition"] == "escalate"

    kinds = [e["type"] for e in await events(shared)]
    assert kinds.count("tool.started") == 3 and kinds.count("tool.finished") == 3
    assert "approval.requested" in kinds


async def test_tool_allowlist_hides_the_write_tool(tools_url):
    url, shared = tools_url
    seen: list[dict] = []
    w = make_worker("agent-7", shared, scripted_model([completion("read-only review")], seen))
    w.s.tools_url = url
    w.s.profile["tools"] = ["search_knowledge", "get_interaction"]
    await w.setup()
    await shared.xadd(TASKS, {"task_id": "t2", "input": "transcript"})
    await w.run_once()

    offered = sorted(t["function"]["name"] for t in seen[0]["tools"])
    assert offered == ["get_interaction", "search_knowledge"]
    assert (await shared.hgetall("fleet:task:t2"))["tools_available"] == "2"


async def test_write_tool_rejects_identifiers_in_notes(tools_url):
    out = await tool_server.file_disposition("INT-1001", "resolved", 4, "Customer account 4471-2209 confirmed.")
    assert out.startswith("Rejected") and "identifiers" in out


async def test_tool_service_down_hands_the_task_back():
    r = fakeredis.FakeAsyncRedis(decode_responses=True)
    w = make_worker("agent-0", r, lambda req: httpx.Response(200, json=completion("x")))
    w.s.tools_url = "http://127.0.0.1:9/mcp"
    await w.setup()
    await r.xadd(TASKS, {"task_id": "t3", "input": "transcript"})
    await w.run_once()
    assert (await r.hgetall("fleet:task:t3"))["status"] == "queued"
    assert (await r.xpending(TASKS, GROUP))["pending"] == 1
    assert "agent.blocked" in [e["type"] for e in await events(r)]


async def test_leaked_control_tokens_in_a_tool_name_are_repaired(tools_url):
    """Seen live: a provider returned 'search_knowledge<|channel|>commentary' as the tool name."""
    url, shared = tools_url
    seen: list[dict] = []
    model = scripted_model(
        [
            tool_call("c1", "search_knowledge<|channel|>commentary", {"query": "choosing the disposition"}),
            completion("DISPOSITION: resolved"),
        ],
        seen,
    )
    w = make_worker("agent-0", shared, model)
    w.s.tools_url = url
    await w.setup()
    await shared.xadd(TASKS, {"task_id": "t9", "input": "Interaction ID: INT-2001 ..."})
    await w.run_once()

    task = await shared.hgetall("fleet:task:t9")
    assert task["status"] == "completed", task
    assert task["tool_calls"] == "1" and task["repaired_tool_names"] == "1"
    results = [m for m in seen[-1]["messages"] if m["role"] == "tool"]
    assert len(results) == 1, "the repaired call reached the real tool"


async def test_write_tool_accepts_typographic_hyphens(tools_url):
    _, shared = tools_url
    out = await tool_server.file_disposition("INT-2003", "Follow\u2011up needed", 4, "Disclosure missing.")
    assert out.startswith("Submitted for human approval"), out
    keys = [k async for k in shared.scan_iter("fleet:approval:*")]
    assert (await shared.hgetall(keys[0]))["disposition"] == "follow-up needed"
