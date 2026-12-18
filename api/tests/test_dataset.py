import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "dataset"))
sys.path.insert(0, str(ROOT / "tools"))

import build  # noqa: E402
from test_api import KEY, client  # noqa: E402,F401

FILE = ROOT / "deploy/chart/agent-fleet/files/calls.json"


def test_committed_set_matches_the_builder():
    assert json.loads(FILE.read_text()) == build.build(), "run `python dataset/build.py` and commit the result"


def test_set_covers_every_combination_and_labels_follow_the_policy():
    calls = build.build()
    assert len(calls) == 40 and len({c["id"] for c in calls}) == 40
    assert len({(c["type"], c["outcome"], c["difficulty"]) for c in calls}) == 40
    for c in calls:
        misses, disposition, text = set(c["expected"]["misses"]), c["expected"]["disposition"], c["transcript"]
        assert f"Interaction ID: {c['id']}" in text
        if misses & {"identity verification", "out-of-policy promise"}:
            assert disposition == "escalate"
        elif misses:
            assert disposition == "follow-up needed"
        else:
            assert disposition == "resolved"
        said_before_account = text.split("account number")[0]
        assert ("recorded" in said_before_account) == ("recording disclosure" not in misses), c["id"]
        if "identity verification" in misses:
            assert c["meta"]["account_changed_on_call"], c["id"]
        assert "\nAgent:" in text and "\nCustomer:" in text
        assert not any(a.split(":")[0] == b.split(":")[0] for a, b in zip(text.splitlines()[2:], text.splitlines()[3:])), "one turn per speaker change"


async def test_queue_and_score_the_set(client, monkeypatch):  # noqa: F811
    c, r = client
    monkeypatch.setenv("DATASET_FILE", str(FILE))
    info = (await c.get("/api/dataset", headers=KEY)).json()
    assert info["calls"] == 40 and sum(info["expected"].values()) == 40

    res = (await c.post("/api/dataset/queue", headers=KEY, json={"rounds": 2})).json()
    assert res["queued"] == 80 and await r.xlen("fleet:tasks") == 80
    assert (await c.post("/api/dataset/queue", headers=KEY, json={"rounds": 11})).status_code == 422

    run = res["run"]
    right = f"set-{run}-1-INT-2001"   # expected: resolved
    wrong = f"set-{run}-1-INT-2005"   # expected: escalate
    silent = f"set-{run}-1-INT-2003"  # expected: follow-up needed
    await r.hset(f"fleet:task:{right}", mapping={"status": "completed", "output": "SUMMARY: ok\\nDISPOSITION: Resolved"})
    await r.hset(f"fleet:task:{wrong}", mapping={"status": "completed", "output": "DISPOSITION: follow-up needed"})
    await r.hset(f"fleet:task:{silent}", mapping={"status": "completed", "output": "I could not decide."})

    # Filed the right disposition but never wrote a DISPOSITION line: the action counts.
    filed = f"set-{run}-1-INT-2007"   # expected: escalate
    await r.hset("fleet:approval:APR-0000aaaa", mapping={"status": "pending", "disposition": "escalate"})
    await r.hset(f"fleet:task:{filed}", mapping={"status": "completed", "output": "Submitted for approval.", "approval_id": "APR-0000aaaa"})
    broke = f"set-{run}-1-INT-2009"
    await r.hset(f"fleet:task:{broke}", mapping={"status": "failed", "error": "timed out"})

    detail = (await c.get(f"/api/tasks/{filed}", headers=KEY)).json()
    assert detail["input"].startswith("[Synthetic call transcript")
    assert detail["approval"]["approval_id"] == "APR-0000aaaa" and detail["got"] == "escalate"
    assert detail["expected"]["disposition"] == "escalate" and detail["expected"]["misses"] == ["out-of-policy promise"]

    score = (await c.get(f"/api/dataset/score?run={run}", headers=KEY)).json()
    assert score["total"] == 80 and score["scored"] == 4 and score["correct"] == 2
    assert score["failed"] == 1 and score["failure_reasons"] == {"timed out": 1} and score["unfinished"] == 75
    runs = (await c.get("/api/dataset/runs", headers=KEY)).json()
    assert [x["run"] for x in runs] == [run] and runs[0]["correct"] == 2 and "wrong" not in runs[0]
    assert runs[0]["model"] == "agent-default"
    await r.hset("fleet:task:set-old000-1-INT-2001", mapping={"status": "failed", "error": "old run", "run": "old000", "expected_disposition": "resolved", "submitted_at": "1"})
    latest = (await c.get("/api/dataset/score", headers=KEY)).json()
    assert latest["total"] == 80 and latest["failed"] == 1, "with no run named, only the newest run is scored"
    assert [x["run"] for x in (await c.get("/api/dataset/runs", headers=KEY)).json()] == [run, "old000"], "newest run first"
    got = {w["interaction_id"]: (w["expected"], w["got"]) for w in score["wrong"]}
    assert got == {"INT-2005": ("escalate", "follow-up needed"), "INT-2003": ("follow-up needed", "no disposition given")}


async def test_tool_service_serves_interaction_records_from_the_set(monkeypatch):
    import fakeredis
    import server

    monkeypatch.setattr(server, "DATASET_FILE", str(FILE))
    record = json.loads(await server.get_interaction("INT-2017"))
    assert record["queue"] == "Billing" and record["interaction_id"] == "INT-2017"
    assert json.loads(await server.get_interaction("INT-1001"))["agent_name"] == "Dana"

    r = fakeredis.FakeAsyncRedis(decode_responses=True)
    monkeypatch.setattr(server, "_redis", r)
    monkeypatch.setattr(server, "REDIS_URL", "redis://fake")
    await r.set("fleet:generated:INT-95555", json.dumps({"meta": {"interaction_id": "INT-95555", "queue": "Moves"}}))
    assert json.loads(await server.get_interaction("INT-95555"))["queue"] == "Moves"
    assert (await server.get_interaction("INT-90000")).startswith("No interaction found")


def test_dispositions_are_read_however_the_model_spells_them():
    import app as api

    assert api.written_disposition("DISPOSITION: follow\u2011up needed") == "follow-up needed"   # non-breaking hyphen
    assert api.written_disposition("**Disposition** \u2013 Escalated to a supervisor") == "escalate"
    assert api.written_disposition("DISPOSITION: Follow up needed") == "follow-up needed"
    assert api.written_disposition("DISPOSITION:\nresolved") == "resolved"
    assert api.written_disposition("No verdict here") == ""
    assert api.canonical("Escalation") == "escalate" and api.canonical("unsure") == ""


async def test_generated_call_carries_its_answer_key_through_review(client):  # noqa: F811
    c, r = client
    opts = (await c.get("/api/generate/options", headers=KEY)).json()
    assert "payment-plan" in opts["types"] and "weak-verification" in opts["outcomes"]

    made = (await c.post("/api/generate", headers=KEY, json={"type": "payment-plan", "outcome": "weak-verification"})).json()
    assert made["type"] == "payment-plan" and f"Interaction ID: {made['interaction_id']}" in made["transcript"]
    assert "expected" not in made, "the answer key is not handed to the browser up front"
    assert (await c.post("/api/generate", headers=KEY, json={"type": "nonsense"})).status_code == 422

    task = (await c.post("/api/tasks", headers=KEY, json={"input": made["transcript"]})).json()["task_id"]
    detail = (await c.get(f"/api/tasks/{task}", headers=KEY)).json()
    assert detail["interaction_id"] == made["interaction_id"]
    assert detail["expected"] == {"disposition": "escalate", "misses": ["identity verification"], "type": "payment-plan", "difficulty": detail["difficulty"]}

    # A one-off never counts toward the sample-set score.
    assert (await c.get("/api/dataset/score", headers=KEY)).json()["total"] == 0

    # Two random calls differ.
    a = (await c.post("/api/generate", headers=KEY, json={})).json()
    b = (await c.post("/api/generate", headers=KEY, json={})).json()
    assert a["interaction_id"] != b["interaction_id"]
