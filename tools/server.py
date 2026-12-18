"""MCP tool service for the agent fleet.

Three tools, all scoped to the contact-center QA scenario:
  search_knowledge   read-only lookup over the rubric and policy documents
  get_interaction    read-only lookup against a mock CCaaS interaction record
  file_disposition   a write, which is never performed here: it becomes an
                     approval request that a human must accept
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from pathlib import Path

import redis.asyncio as aioredis
import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import JSONResponse

KNOWLEDGE_DIR = Path(os.environ.get("KNOWLEDGE_DIR", Path(__file__).parent / "knowledge"))
DATA_FILE = Path(os.environ.get("INTERACTIONS_FILE", Path(__file__).parent / "data" / "interactions.json"))
DATASET_FILE = os.environ.get("DATASET_FILE", "")
REDIS_URL = os.environ.get("REDIS_URL", "")
EVENTS = "fleet:events"
DISPOSITIONS = {"resolved", "follow-up needed", "escalate"}
WORD = re.compile(r"[a-z0-9]+")
DASHES = dict.fromkeys(map(ord, "\u2010\u2011\u2012\u2013\u2014\u2212"), "-")

server = MCPServer(
    "fleet-tools",
    instructions="Tools for contact-center QA: policy lookup, interaction records, and filing a disposition for approval.",
)

_redis = None


def redis_client():
    global _redis
    if _redis is None:
        _redis = aioredis.from_url(REDIS_URL, decode_responses=True)
    return _redis


def load_sections() -> list[dict]:
    sections = []
    for path in sorted(KNOWLEDGE_DIR.glob("*.md")):
        doc, title, lines = path.stem, None, []
        for line in path.read_text().splitlines() + ["## "]:
            if line.startswith("## "):
                if title and lines:
                    sections.append({"doc": doc, "title": title, "text": " ".join(lines).strip()})
                title, lines = line[3:].strip(), []
            elif line.startswith("# "):
                continue
            elif line.strip():
                lines.append(line.strip())
    return sections


def rank(query: str, sections: list[dict], k: int = 3) -> list[dict]:
    terms = set(WORD.findall(query.lower()))
    scored = []
    for s in sections:
        title_words = WORD.findall(s["title"].lower())
        body_words = WORD.findall(s["text"].lower())
        score = 3 * sum(w in terms for w in title_words) + sum(w in terms for w in body_words)
        if score:
            scored.append((score, s))
    scored.sort(key=lambda x: -x[0])
    return [s for _, s in scored[:k]]


@server.tool()
def search_knowledge(query: str) -> str:
    """Search the QA rubric and the compliance policy. Returns the most relevant sections."""
    hits = rank(query, load_sections())
    if not hits:
        return "No matching policy or rubric section."
    return "\n\n".join(f"[{h['doc']} / {h['title']}] {h['text']}" for h in hits)


@server.tool()
async def get_interaction(interaction_id: str) -> str:
    """Look up an interaction record (queue, agent, duration, holds, transfers) by its ID, for example INT-1001."""
    wanted = interaction_id.strip().upper()
    records = json.loads(DATA_FILE.read_text())
    if DATASET_FILE and Path(DATASET_FILE).exists():
        records.update({c["id"]: c["meta"] for c in json.loads(Path(DATASET_FILE).read_text())})
    record = records.get(wanted)
    if record is None and REDIS_URL:  # a call composed on demand by the control API
        generated = await redis_client().get(f"fleet:generated:{wanted}")
        record = json.loads(generated)["meta"] if generated else None
    if record is None:
        return f"No interaction found with ID {interaction_id}."
    return json.dumps(record)


@server.tool()
async def file_disposition(interaction_id: str, disposition: str, qa_score: int, notes: str) -> str:
    """File the QA result for an interaction. disposition is one of: resolved, follow-up needed, escalate. qa_score is 1 to 5. This submits the result for human approval; it is not final until approved."""
    disposition = disposition.translate(DASHES).strip().lower()
    if disposition.startswith("escalat"):
        disposition = "escalate"
    elif disposition.startswith("follow"):
        disposition = "follow-up needed"
    if disposition not in DISPOSITIONS:
        return f"Rejected: disposition must be one of {sorted(DISPOSITIONS)}."
    if not 1 <= int(qa_score) <= 5:
        return "Rejected: qa_score must be an integer from 1 to 5."
    if len(notes) > 600:
        return "Rejected: notes must be 600 characters or fewer."
    if re.search(r"\d{4}[- ]?\d{4}", notes):
        return "Rejected: notes appear to contain an account or card number. Remove identifiers and retry."
    if not REDIS_URL:
        return "Rejected: approval queue is not configured."

    approval_id = f"APR-{uuid.uuid4().hex[:8]}"
    request = {
        "status": "pending",
        "tool": "file_disposition",
        "interaction_id": interaction_id.strip().upper(),
        "disposition": disposition,
        "qa_score": int(qa_score),
        "notes": notes,
        "requested_at": f"{time.time():.3f}",
    }
    r = redis_client()
    await r.hset(f"fleet:approval:{approval_id}", mapping=request)
    await r.xadd(
        EVENTS,
        {"type": "approval.requested", "agent": "", "task_id": "", "ts": request["requested_at"],
         "data": json.dumps({"approval_id": approval_id, **{k: request[k] for k in ("interaction_id", "disposition", "qa_score")}})},
        maxlen=10000, approximate=True,
    )
    return f"Submitted for human approval as {approval_id}. The disposition is pending and has not been filed yet."


@server.custom_route("/healthz", methods=["GET"])
async def healthz(request):
    return JSONResponse({"ok": True, "sections": len(load_sections())})


def build_app():
    # Inside the cluster the Host header is the Service name, so the
    # localhost-only rebinding check is turned off; NetworkPolicy is what
    # restricts who can reach this port.
    return server.streamable_http_app(
        stateless_http=True,
        json_response=True,
        host="0.0.0.0",
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )


if __name__ == "__main__":
    uvicorn.run(build_app(), host="0.0.0.0", port=int(os.environ.get("PORT", "8000")), log_level="info")
