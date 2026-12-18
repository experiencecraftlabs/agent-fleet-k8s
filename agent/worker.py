"""Agent worker. One process per pod.

Pulls tasks from a Redis Stream consumer group, runs them through the OpenAI
Agents SDK against the model gateway using this pod's own gateway key, and
reports what it is doing as events and a heartbeat. It holds no database
credentials: the control API turns events into durable state.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import signal
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import openai
import redis.asyncio as aioredis
from redis.exceptions import ResponseError

from agents import Agent, OpenAIChatCompletionsModel, RunHooks, Runner, set_tracing_disabled
from agents.mcp import MCPServerStreamableHttp, create_static_tool_filter

TASKS = "fleet:tasks"
EVENTS = "fleet:events"
GROUP = "agents"

log = logging.getLogger("agent")

DEFAULT_PROFILE: dict[str, Any] = {
    "model": "agent-default",
    "max_turns": 8,
    "task_timeout_seconds": 120,
    "instructions": "You are a helpful assistant.",
    # Names of the tools this agent may use. None means every tool the tool
    # service offers; an empty list means none.
    "tools": None,
}


class ToolsUnavailable(Exception):
    """The tool service could not be reached. The task is not at fault."""


@dataclass
class Settings:
    name: str
    redis_url: str
    gateway_url: str
    gateway_key: str
    tools_url: str = ""
    profile: dict[str, Any] = field(default_factory=dict)
    block_ms: int = 5000
    claim_idle_ms: int = 60000
    max_deliveries: int = 3
    blocked_backoff_seconds: float = 30.0
    heartbeat_seconds: float = 5.0

    @classmethod
    def from_env(cls) -> "Settings":
        name = os.environ.get("POD_NAME") or os.uname().nodename
        key = Path(os.environ.get("GATEWAY_KEY_FILE", "/run/agent/key")).read_text().strip()
        return cls(
            name=name,
            redis_url=os.environ["REDIS_URL"],
            gateway_url=os.environ["GATEWAY_URL"],
            gateway_key=key,
            tools_url=os.environ.get("TOOLS_URL", ""),
            profile=load_profile(name, os.environ.get("PROFILES_FILE", "/etc/agent/profiles.json")),
            claim_idle_ms=int(os.environ.get("CLAIM_IDLE_MS", "60000")),
        )


def load_profile(name: str, path: str) -> dict[str, Any]:
    """Fleet-wide defaults, overlaid with this agent's own overrides if any."""
    profile = dict(DEFAULT_PROFILE)
    p = Path(path)
    if p.exists():
        doc = json.loads(p.read_text())
        profile.update(doc.get("default", {}))
        profile.update(doc.get("overrides", {}).get(name, {}))
    return profile


def is_blocking(exc: BaseException) -> bool:
    """True when the gateway refused this agent rather than this task.

    Budget exhausted, key rejected, rate limited: another agent may still be
    able to do the work, so the task must go back to the queue.
    """
    if isinstance(exc, (ToolsUnavailable, openai.AuthenticationError, openai.PermissionDeniedError, openai.RateLimitError)):
        return True
    text = str(exc).lower()
    return "budget" in text and "exceed" in text


class TolerantModel(OpenAIChatCompletionsModel):
    """Repairs one known kind of malformed model output before the SDK sees it.

    Some providers leak the model's internal control tokens into the tool
    name, for example "search_knowledge<|channel|>commentary". The intent is
    unambiguous, so the name is trimmed back to the real tool rather than
    failing the whole task. Every repair is counted so it stays visible.
    """

    repairs = 0

    async def get_response(self, *args: Any, **kwargs: Any) -> Any:
        response = await super().get_response(*args, **kwargs)
        for item in getattr(response, "output", []):
            name = getattr(item, "name", None)
            if getattr(item, "type", "") == "function_call" and isinstance(name, str) and "<|" in name:
                item.name = name.split("<|", 1)[0].strip()
                TolerantModel.repairs += 1
                log.warning("repaired malformed tool name %r -> %r", name, item.name)
        return response


class ToolEvents(RunHooks):
    """Reports each tool call as it happens, so the dashboard can show it live."""

    def __init__(self, worker: "Worker", task_id: str, counts: dict[str, int]):
        self.worker, self.task_id, self.counts = worker, task_id, counts

    async def on_tool_start(self, context: Any, agent: Any, tool: Any) -> None:
        self.counts["tool_calls"] += 1
        await self.worker.emit("tool.started", self.task_id, tool=getattr(tool, "name", "unknown"))

    async def on_tool_end(self, context: Any, agent: Any, tool: Any, result: Any) -> None:
        # Tie the approval request to this task, so the review can be judged on
        # what the agent actually filed rather than on how it worded its reply.
        filed = re.search(r"APR-[0-9a-f]{8}", str(result))
        if filed:
            await self.worker.r.hset(f"fleet:task:{self.task_id}", "approval_id", filed.group(0))
        await self.worker.emit(
            "tool.finished", self.task_id, tool=getattr(tool, "name", "unknown"), result=str(result)[:300]
        )


class Worker:
    def __init__(self, settings: Settings, redis_client: Any = None, openai_client: Any = None):
        self.s = settings
        self.r = redis_client or aioredis.from_url(settings.redis_url, decode_responses=True)
        self.client = openai_client or openai.AsyncOpenAI(
            base_url=settings.gateway_url, api_key=settings.gateway_key, max_retries=1
        )
        set_tracing_disabled(True)
        self.last_model = settings.profile["model"]
        self.state = "idle"
        self.current_task = ""
        self.current_msg = ""
        self.started_at = time.time()
        self.stopping = asyncio.Event()  # asked to stop: finish the task in hand, take no more
        self.finished = asyncio.Event()  # the task loop has ended

    async def setup(self) -> None:
        try:
            await self.r.xgroup_create(TASKS, GROUP, id="0", mkstream=True)
        except ResponseError as e:
            if "BUSYGROUP" not in str(e):
                raise

    async def emit(self, kind: str, task_id: str = "", **data: Any) -> None:
        await self.r.xadd(
            EVENTS,
            {"type": kind, "agent": self.s.name, "task_id": task_id, "ts": f"{time.time():.3f}", "data": json.dumps(data)},
            maxlen=10000,
            approximate=True,
        )

    async def beat(self) -> None:
        key = f"fleet:agent:{self.s.name}"
        await self.r.hset(
            key,
            mapping={
                "state": self.state,
                "task_id": self.current_task,
                "model": self.last_model,
                "since": f"{self.started_at:.3f}",
                "ts": f"{time.time():.3f}",
            },
        )
        await self.r.expire(key, int(self.s.heartbeat_seconds * 4))
        if self.current_msg:
            # Renew the lease on the task in hand. A live agent's claim never
            # goes idle, so peers only adopt work whose owner has stopped beating.
            await self.r.xclaim(TASKS, GROUP, self.s.name, min_idle_time=0, message_ids=[self.current_msg], justid=True)

    async def crash_if_told(self) -> None:
        """Fault injection for demonstrations: the operator can ask this agent to die.

        The exit is abrupt on purpose. Nothing is acknowledged or cleaned up, so
        what follows is what a real crash would cause: the container is
        restarted and a peer adopts the task once its lease lapses.
        """
        if not await self.r.getdel(f"fleet:crash:{self.s.name}"):
            return
        await self.emit("agent.crashed", self.current_task)
        await self.r.hset(f"fleet:agent:{self.s.name}", mapping={"state": "crashed", "ts": f"{time.time():.3f}"})
        log.error("crashing on operator request, task in hand: %s", self.current_task or "none")
        self.die()

    def die(self) -> None:
        os._exit(1)

    async def control_loop(self) -> None:
        while not self.finished.is_set():
            try:
                await self.crash_if_told()
            except Exception:
                log.exception("control check failed")
            try:
                await asyncio.wait_for(self.finished.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                pass

    async def heartbeat_loop(self) -> None:
        # Runs until the task loop ends, not until shutdown is requested: an
        # agent finishing its last call must keep that call's lease alive.
        while not self.finished.is_set():
            try:
                await self.beat()
            except Exception:  # a missed beat must never stop the worker
                log.exception("heartbeat failed")
            try:
                await asyncio.wait_for(self.finished.wait(), timeout=self.s.heartbeat_seconds)
            except asyncio.TimeoutError:
                pass

    async def set_state(self, state: str, task_id: str = "") -> None:
        self.state, self.current_task = state, task_id
        await self.beat()

    async def next_task(self) -> tuple[str, dict[str, str]] | None:
        # First adopt work another agent took and never finished (its pod died).
        claimed = await self.r.xautoclaim(
            TASKS, GROUP, self.s.name, min_idle_time=self.s.claim_idle_ms, start_id="0-0", count=1
        )
        messages = claimed[1]
        if messages and messages[0][1]:
            return messages[0]
        fresh = await self.r.xreadgroup(GROUP, self.s.name, {TASKS: ">"}, count=1, block=self.s.block_ms)
        if fresh and fresh[0][1]:
            return fresh[0][1][0]
        return None

    async def execute(self, task_id: str, text: str, model_alias: str) -> tuple[Any, dict[str, int]]:
        """Run one task. Tools are connected per task, so a restarted tool
        service never leaves this agent holding a dead session."""
        counts = {"tools_available": 0, "tool_calls": 0, "repaired_tool_names": 0}
        repairs_before = TolerantModel.repairs
        hooks = ToolEvents(self, task_id, counts)
        max_turns = int(self.s.profile["max_turns"])
        allowed = self.s.profile.get("tools")
        # The gateway alias to call. A task may name its own; the agent never
        # sees a provider model ID, only an alias its key is allowed to use.
        model = TolerantModel(model=model_alias, openai_client=self.client)

        if not self.s.tools_url or allowed == []:
            agent = Agent(name=self.s.name, instructions=self.s.profile["instructions"], model=model)
            return await Runner.run(agent, text, max_turns=max_turns, hooks=hooks), counts

        tools = MCPServerStreamableHttp(
            params={"url": self.s.tools_url, "timeout": 10},
            name="fleet-tools",
            cache_tools_list=True,
            client_session_timeout_seconds=20,
            tool_filter=create_static_tool_filter(allowed_tool_names=allowed) if allowed else None,
        )
        try:
            await tools.connect()
        except Exception as exc:
            try:
                await tools.cleanup()
            except Exception:
                pass
            raise ToolsUnavailable(str(exc) or type(exc).__name__) from exc
        try:
            agent = Agent(
                name=self.s.name, instructions=self.s.profile["instructions"], model=model, mcp_servers=[tools]
            )
            offered = await tools.list_tools()
            counts["tools_available"] = len([t for t in offered if not allowed or t.name in allowed])
            result = await Runner.run(agent, text, max_turns=max_turns, hooks=hooks)
            counts["repaired_tool_names"] = TolerantModel.repairs - repairs_before
            return result, counts
        finally:
            await tools.cleanup()

    async def deliveries(self, msg_id: str) -> int:
        rows = await self.r.xpending_range(TASKS, GROUP, min=msg_id, max=msg_id, count=1)
        return int(rows[0]["times_delivered"]) if rows else 1

    async def handle(self, msg_id: str, fields: dict[str, str]) -> None:
        task_id = fields.get("task_id") or msg_id
        task_key = f"fleet:task:{task_id}"

        attempt = await self.deliveries(msg_id)
        if attempt > self.s.max_deliveries:
            await self.r.hset(task_key, mapping={"status": "dead", "error": "delivery limit reached"})
            await self.emit("task.dead", task_id, attempts=attempt)
            await self.r.xack(TASKS, GROUP, msg_id)
            return

        model_alias = fields.get("model") or self.s.profile["model"]
        self.last_model = model_alias
        self.current_msg = msg_id
        await self.set_state("working", task_id)
        started = time.time()
        await self.r.hset(
            task_key, mapping={"status": "running", "agent": self.s.name, "attempt": attempt, "model": model_alias}
        )
        await self.emit("task.started", task_id, attempt=attempt)

        try:
            result, counts = await asyncio.wait_for(
                self.execute(task_id, fields.get("input", ""), model_alias),
                timeout=float(self.s.profile["task_timeout_seconds"]),
            )
        except Exception as exc:
            if is_blocking(exc):
                # Leave the message unacknowledged: after claim_idle_ms another
                # agent adopts it. This agent steps back before trying again.
                await self.r.hset(task_key, mapping={"status": "queued", "agent": ""})
                await self.emit("agent.blocked", task_id, reason=type(exc).__name__, detail=str(exc)[:300])
                self.current_msg = ""
                await self.set_state("blocked", "")
                try:
                    await asyncio.wait_for(self.stopping.wait(), timeout=self.s.blocked_backoff_seconds)
                except asyncio.TimeoutError:
                    pass
                await self.set_state("idle")
                return
            detail = "timed out" if isinstance(exc, asyncio.TimeoutError) else str(exc)[:500]
            await self.r.hset(task_key, mapping={"status": "failed", "error": detail})
            await self.emit("task.failed", task_id, reason=type(exc).__name__, detail=detail)
            await self.r.xack(TASKS, GROUP, msg_id)
            self.current_msg = ""
            await self.set_state("idle")
            return

        usage = getattr(getattr(result, "context_wrapper", None), "usage", None)
        tokens_in = int(getattr(usage, "input_tokens", 0) or 0)
        tokens_out = int(getattr(usage, "output_tokens", 0) or 0)
        output = str(result.final_output)
        seconds = round(time.time() - started, 2)
        await self.r.hset(
            task_key,
            mapping={
                "status": "completed",
                "agent": self.s.name,
                "output": output,
                "tokens_in": tokens_in,
                "tokens_out": tokens_out,
                "seconds": seconds,
                **counts,
            },
        )
        await self.emit(
            "task.completed", task_id, tokens_in=tokens_in, tokens_out=tokens_out, seconds=seconds, **counts
        )
        await self.r.xack(TASKS, GROUP, msg_id)
        self.current_msg = ""
        await self.set_state("idle")

    async def run_once(self) -> bool:
        task = await self.next_task()
        if task is None:
            return False
        await self.handle(task[0], task[1])
        return True

    async def run(self) -> None:
        await self.setup()
        await self.emit("agent.online", model=self.s.profile["model"])
        beat = asyncio.create_task(self.heartbeat_loop())
        control = asyncio.create_task(self.control_loop())
        try:
            while not self.stopping.is_set():
                try:
                    await self.run_once()
                except Exception:
                    log.exception("worker loop error")
                    await asyncio.sleep(2)
        finally:
            self.stopping.set()
            self.finished.set()
            await beat
            await control
            # A clean exit (scale-down, rollout) removes the seat at once
            # instead of leaving a stale heartbeat to expire.
            await self.r.delete(f"fleet:agent:{self.s.name}")
            await self.emit("agent.offline")


async def main() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(message)s")
    worker = Worker(Settings.from_env())
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, worker.stopping.set)
    log.info("agent %s starting, model alias %s", worker.s.name, worker.s.profile["model"])
    await worker.run()


if __name__ == "__main__":
    asyncio.run(main())
