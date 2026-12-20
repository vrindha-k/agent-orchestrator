import asyncio
import time

import pytest
from langgraph.checkpoint.memory import InMemorySaver

import agents
import orchestration as flow


def task(identifier, dependencies=(), agent="data"):
    return {
        "id": identifier,
        "agent": agent,
        "description": "Read data",
        "expected": "Data report",
        "dependencies": list(dependencies),
        "retries": 1,
    }


@pytest.mark.parametrize(
    "plan",
    [
        [task("a", ["b"]), task("b", ["a"])],
        [task("a", ["missing"])],
        [task("a"), task("a")],
        [task("x", agent="unknown")],
        [],
    ],
)
def test_dag_rejects_invalid_plan(plan):
    with pytest.raises(ValueError):
        flow.validate_plan(plan, ["data"], 10)


@pytest.mark.asyncio
async def test_parallel_dependency_and_resume(monkeypatch):
    plan_output = [
        task("first"),
        task("second"),
        task("verify", ["first", "second"], "validation"),
    ]
    executed = []
    seen = []

    async def plan(*args):
        return plan_output

    async def run(task, ctx, feedback):
        executed.append(task["id"])
        if task["id"] == "verify":
            assert set(ctx["results"]) == {"first", "second"}
        start = time.monotonic()
        await asyncio.sleep(0.025)
        seen.append((task["id"], start, time.monotonic()))
        return {"output": {"ok": True}, "tokens": 5, "tools": []}

    async def report(*args):
        return "verified"

    monkeypatch.setattr(agents, "plan", plan)
    monkeypatch.setattr(agents, "execute", run)
    monkeypatch.setattr(agents, "synthesize", report)
    monkeypatch.setattr(flow.store, "event", lambda *args: None)
    monkeypatch.setattr(flow.store, "get", lambda *args: {"status": "running"})
    monkeypatch.setattr(flow.store, "documents", lambda *args: [])
    saver = InMemorySaver()
    graph = flow.compile_graph(saver)
    opts = flow.Options(
        objective="Test parallel workflow",
        approval=True,
        use_memory=False,
        concurrency=2,
    ).model_dump()
    config = {"configurable": {"thread_id": "test"}}
    await graph.ainvoke(
        {"run": "test", "owner": "a", "options": opts, "deadline": time.time() + 10},
        config,
    )
    assert (await graph.aget_state(config)).interrupts
    assert executed == ["first", "second"]
    assert max(seen[0][1], seen[1][1]) < min(seen[0][2], seen[1][2])
    rebuilt = flow.compile_graph(saver)
    value = await rebuilt.ainvoke(
        flow.Command(resume={"action": "modify", "instructions": "Keep citations"}),
        config,
    )
    assert value["result"] == "verified"
    assert value["instructions"] == "Keep citations"
    assert executed == ["first", "second", "verify"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode,expected",
    [("none", "failed"), ("basic", "failed"), ("structured", "completed")],
)
async def test_recovery_modes(monkeypatch, mode, expected):
    async def run(*args):
        return {"output": {"ok": True}, "tokens": 4, "tools": []}

    monkeypatch.setattr(agents, "execute", run)
    monkeypatch.setattr(flow.store, "event", lambda *args: None)
    opts = flow.Options(
        objective="Inspect a dataset", scenario="schema", recovery=mode
    ).model_dump()
    result = await flow.branch(
        {
            "focus": task("a"),
            "options": opts,
            "run": "x",
            "owner": "a",
            "deadline": time.time() + 10,
            "steps": 0,
            "memory": [],
            "instructions": "",
        }
    )
    assert result["results"][0]["status"] == expected
    assert result["results"][0]["attempt"] == 2
