"""LangGraph supervisor with durable branch results and approval interrupts."""

import asyncio
import operator
import os
import random
import time
from contextlib import asynccontextmanager
from typing import Annotated, Literal, TypedDict

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, Send, interrupt
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import ConsoleSpanExporter, SimpleSpanProcessor
from prometheus_client import Counter, Histogram
from pydantic import BaseModel, ConfigDict, Field

import agents
import store

trace_provider = TracerProvider()
if os.getenv("TRACE_CONSOLE") == "1":
    trace_provider.add_span_processor(SimpleSpanProcessor(ConsoleSpanExporter()))
tracer = trace_provider.get_tracer("conductor")
agent_time = Histogram("conductor_agent_seconds", "Agent elapsed time", ["agent"])
agent_attempts = Counter("conductor_attempts", "Agent attempts", ["agent", "outcome"])
model_tokens = Counter("conductor_tokens", "Observed agent tokens", ["agent"])
background = asyncio.to_thread


class Task(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,48}$")
    agent: str
    description: str = Field(min_length=1, max_length=3000)
    dependencies: list[str] = Field(default_factory=list)
    expected: str = Field(min_length=1, max_length=1000)
    retries: int = Field(default=1, ge=0, le=3)
    approval: bool = False


class Options(BaseModel):
    model_config = ConfigDict(extra="forbid")
    objective: str = Field(min_length=3, max_length=6000)
    agents: list[str] = Field(
        default_factory=lambda: list(agents.REGISTRY), min_length=1, max_length=20
    )
    documents: list[str] = Field(default_factory=list, max_length=10)
    concurrency: int = Field(default=3, ge=1, le=5)
    max_tasks: int = Field(default=12, ge=1, le=20)
    max_steps: int = Field(default=40, ge=1, le=100)
    max_tokens: int = Field(default=12000, ge=1, le=100000)
    timeout: int = Field(default=120, ge=2, le=600)
    approval: bool = False
    use_memory: bool = True
    save_memory: bool = False
    recovery: Literal["none", "basic", "structured"] = "structured"
    scenario: Literal["normal", "schema", "tool", "timeout"] = "normal"


class WorkflowState(TypedDict, total=False):
    run: str
    owner: str
    options: dict
    plan: list[dict]
    results: Annotated[list[dict], operator.add]
    memory: list[dict]
    deadline: float
    steps: int
    approved: list[str]
    instructions: str
    gate: dict
    status: str
    result: str
    focus: dict


def validate_plan(plan, enabled, max_tasks):
    tasks = [Task.model_validate(item) for item in plan]
    if not 1 <= len(tasks) <= max_tasks:
        raise ValueError("Plan exceeds the configured task count")
    ids = {task.id for task in tasks}
    if len(ids) != len(tasks) or any(
        task.agent not in enabled or not set(task.dependencies) <= ids for task in tasks
    ):
        raise ValueError(
            "Plan has duplicate identifiers, unavailable agents or missing dependencies"
        )
    done = set()
    while len(done) < len(tasks):
        ready = {task.id for task in tasks if set(task.dependencies) <= done} - done
        if not ready:
            raise ValueError("Plan contains a dependency cycle")
        done.update(ready)
    return [item.model_dump() for item in tasks]


async def emit(state, kind, data):
    await background(store.event, state["run"], kind, data)


async def plan(state):
    options = state["options"]
    await emit(state, "status", {"status": "planning"})
    memory = []
    if options["use_memory"]:
        try:
            vector = await asyncio.wait_for(agents.embed(options["objective"]), 12)
            memory = (await background(store.memories, state["owner"], vector))[:5]
        except (TimeoutError, ValueError):
            await emit(state, "memory", {"reason": "Embedding unavailable"})
        else:
            if memory:
                await emit(
                    state,
                    "memory",
                    {
                        "records": [
                            {"id": x["id"], "category": x["category"]} for x in memory
                        ]
                    },
                )
    for _ in range(2):
        try:
            raw = await asyncio.wait_for(
                agents.plan(options["objective"], options["agents"], memory), 30
            )
            tasks = validate_plan(raw, options["agents"], options["max_tasks"])
            break
        except (TimeoutError, ValueError, RuntimeError, TypeError):
            await emit(
                state,
                "planning_error",
                {"reason": "Planner could not produce an executable plan"},
            )
    else:
        return {
            "status": "failed",
            "result": "The supervisor could not produce a valid plan.",
        }
    await emit(state, "plan", {"tasks": tasks})
    await emit(state, "status", {"status": "running"})
    return {
        "plan": tasks,
        "memory": memory,
        "steps": 0,
        "approved": [],
        "instructions": "",
    }


def outcome(state):
    return {row["id"]: row for row in state.get("results", [])}


def feedback_for(mode, code, task):
    if mode == "none":
        return None
    if mode == "basic":
        return "The previous attempt failed. Try again."
    return {
        "code": code,
        "task": task["id"],
        "expected": task["expected"],
        "instruction": "Regenerate a complete, schema-valid output using the assigned tools.",
    }


class SimulatedFailure(RuntimeError):
    pass


async def branch(state):
    task = state["focus"]
    opts = state["options"]
    started = time.time()
    code = None
    attempts = 0
    row = {}
    department = task["agent"]
    max_attempts = min(task["retries"] + 1, max(1, opts["max_steps"] - state["steps"]))
    for attempt in range(1, max_attempts + 1):
        attempts = attempt
        remaining = state["deadline"] - time.time()
        if remaining <= 0:
            code = "deadline"
            break
        await emit(
            state,
            "task",
            {
                "id": task["id"],
                "agent": department,
                "status": "running" if attempt == 1 else "retrying",
                "attempt": attempt,
                "started": started,
            },
        )
        feedback = feedback_for(opts["recovery"], code, task) if code else None
        call_start = time.monotonic()
        try:
            with tracer.start_as_current_span(
                "agent.execute",
                attributes={"workflow.id": state["run"], "agent": department},
                record_exception=False,
                set_status_on_exception=False,
            ):
                scenario = opts["scenario"] if department == "data" else "normal"
                if scenario == "timeout" and attempt == 1:
                    await asyncio.sleep(0.08)
                    raise TimeoutError
                if scenario == "tool" and attempt == 1:
                    raise SimulatedFailure
                if scenario == "schema" and (
                    attempt == 1 or not isinstance(feedback, dict)
                ):
                    row = {"output": None, "tokens": 0, "tools": []}
                else:
                    documents = (
                        [
                            doc
                            for doc in await background(store.documents, state["owner"])
                            if doc["id"] in opts.get("documents", [])
                        ]
                        if department in ("research", "document", "validation")
                        else []
                    )
                    context = {
                        "owner": state["owner"],
                        "workflow": state["run"],
                        "objective": opts["objective"],
                        "results": outcome(state),
                        "documents": documents,
                        "memory": state["memory"],
                        "instructions": state["instructions"],
                    }
                    row = await asyncio.wait_for(
                        agents.execute(task, context, feedback), min(remaining, 30)
                    )
                if not isinstance(row.get("output"), dict) or not row["output"]:
                    raise ValueError
                code = None
        except TimeoutError:
            code = "timeout"
        except (TypeError, KeyError, ValueError):
            code = "schema"
        except SimulatedFailure:
            code = "tool"
        except Exception:
            code = "agent_error"
        finally:
            agent_time.labels(department).observe(time.monotonic() - call_start)
        agent_attempts.labels(department, code or "completed").inc()
        if code is None:
            break
        await emit(
            state,
            "recovery",
            {
                "id": task["id"],
                "agent": department,
                "code": code,
                "attempt": attempt,
                "strategy": opts["recovery"],
            },
        )
        if attempt < max_attempts:
            await asyncio.sleep(
                min(
                    max(0, state["deadline"] - time.time()),
                    random.uniform(0.025, 0.05) * 2 ** (attempt - 1),
                )
            )
    result = {
        "id": task["id"],
        "agent": department,
        "status": "failed" if code else "completed",
        "error": code,
        "attempt": attempts,
        "started": started,
        "ended": time.time(),
        "ms": round((time.time() - started) * 1000, 2),
        "output": row.get("output") if not code else None,
        "tokens": row.get("tokens", 0),
        "tools": row.get("tools", []),
    }
    model_tokens.labels(department).inc(max(0, result["tokens"]))
    await emit(state, "task", result)
    return {"results": [result]}


async def schedule(state):
    if state.get("status") in ("failed", "cancelled"):
        return {}
    run = await background(store.get, state["owner"], state["run"])
    if not run or run["status"] == "cancelled":
        return {"status": "cancelled"}
    rows = outcome(state)
    steps = sum(row["attempt"] for row in state.get("results", []))
    tokens = sum(row["tokens"] for row in state.get("results", []))
    opts = state["options"]
    if len(rows) == len(state["plan"]):
        if (
            any(row["status"] == "failed" for row in rows.values())
            and "failure" not in state["approved"]
        ):
            return {
                "gate": {
                    "id": "failure",
                    "agent": "supervisor",
                    "action": "Accept partial results",
                    "reason": "One or more tasks failed after bounded retries",
                    "context": [
                        key for key, row in rows.items() if row["status"] == "failed"
                    ],
                    "consequences": "Final output can omit evidence",
                    "alternatives": [
                        "Reject and inspect execution logs",
                        "Approve partial output",
                    ],
                },
                "steps": steps,
            }
        return {"gate": {}, "steps": steps}
    if (
        time.time() >= state["deadline"]
        or steps >= opts["max_steps"]
        or tokens >= opts["max_tokens"]
    ):
        return {
            "status": "failed",
            "result": "A workflow execution limit was reached.",
            "gate": {},
        }
    blocked = []
    for task in state["plan"]:
        if task["id"] not in rows and any(
            rows.get(dep, {}).get("status") in ("failed", "blocked")
            for dep in task["dependencies"]
        ):
            blocked.append(
                {
                    "id": task["id"],
                    "agent": task["agent"],
                    "status": "blocked",
                    "attempt": 0,
                    "tokens": 0,
                    "error": "dependency",
                }
            )
    if blocked:
        for row in blocked:
            await emit(state, "task", row)
        return {"results": blocked, "gate": {}, "steps": steps}
    ready = eligible(state)
    gate_id = next(
        (t["id"] for t in ready if t["approval"] and t["id"] not in state["approved"]),
        None,
    )
    if (
        opts["approval"]
        and "review" not in state["approved"]
        and (rows or len(ready) == 1)
    ):
        gate_id = "review"
    if gate_id:
        return {
            "gate": {
                "id": gate_id,
                "agent": "supervisor",
                "action": "Continue the read-only execution plan",
                "reason": "Workflow approval policy",
                "context": [task["description"] for task in ready],
                "consequences": "Approved tasks may consume inference capacity",
                "alternatives": ["Modify instructions", "Reject the workflow"],
            },
            "steps": steps,
        }
    return {"gate": {}, "steps": steps}


def eligible(state):
    done = {x["id"] for x in outcome(state).values() if x["status"] == "completed"}
    return [
        task
        for task in state["plan"]
        if task["id"] not in outcome(state) and set(task["dependencies"]) <= done
    ]


def route(state):
    if state.get("status") in ("failed", "cancelled"):
        return END
    if state.get("gate"):
        return "approval"
    if len(outcome(state)) == len(state["plan"]):
        return "synthesize"
    tasks = eligible(state)
    if not tasks:
        return "schedule"
    available = max(1, state["options"]["max_steps"] - state["steps"])
    selected = tasks[: min(state["options"]["concurrency"], available)]
    return [
        Send(
            "agent",
            {
                **state,
                "focus": {
                    **task,
                    "retries": min(task["retries"], available // len(selected) - 1),
                },
            },
        )
        for task in selected
    ]


def approve(state):
    decision = interrupt(state["gate"])
    if decision["action"] == "reject":
        return {"status": "cancelled", "result": "Execution declined by the reviewer."}
    return {
        "approved": [*state["approved"], state["gate"]["id"]],
        "instructions": decision.get("instructions", ""),
        "gate": {},
        "deadline": time.time() + state["options"]["timeout"],
    }


async def synthesize(state):
    opts = state["options"]
    rows = outcome(state)
    try:
        report = await asyncio.wait_for(
            agents.synthesize(opts["objective"], rows, state["memory"]),
            max(0.1, min(30, state["deadline"] - time.time())),
        )
    except Exception:
        return {"status": "failed", "result": "Final synthesis could not be completed."}
    if opts["save_memory"]:
        vector = await agents.embed(report[:5000])
        await background(
            store.memory_put,
            state["owner"],
            report[:5000],
            "finding",
            state["run"],
            vector,
        )
        agents_used = ", ".join(row["agent"] for row in rows.values())
        retries = sum(max(0, row["attempt"] - 1) for row in rows.values())
        episode = f"{opts['objective']}\nAgents: {agents_used}. Retries: {retries}.\n{report[:1500]}"
        await background(
            store.memory_put,
            state["owner"],
            episode,
            "episode",
            state["run"],
            await agents.embed(episode),
        )
    return {"status": "completed", "result": report}


def compile_graph(checkpointer):
    graph = StateGraph(WorkflowState)
    for name, fn in (
        ("plan", plan),
        ("schedule", schedule),
        ("agent", branch),
        ("approval", approve),
        ("synthesize", synthesize),
    ):
        graph.add_node(name, fn)
    graph.add_edge(START, "plan")
    graph.add_conditional_edges(
        "plan", lambda s: END if s.get("status") == "failed" else "schedule"
    )
    graph.add_conditional_edges("schedule", route)
    graph.add_edge("agent", "schedule")
    graph.add_edge("approval", "schedule")
    graph.add_edge("synthesize", END)
    return graph.compile(checkpointer=checkpointer)


@asynccontextmanager
async def checkpoint():
    database = os.getenv("DATABASE_URL", "")
    if database.startswith("postgresql"):
        async with AsyncPostgresSaver.from_conn_string(
            database.replace("postgresql+psycopg://", "postgresql://")
        ) as saver:
            await saver.setup()
            yield saver
    else:
        async with AsyncSqliteSaver.from_conn_string(
            os.getenv("CHECKPOINT_FILE", "checkpoints.sqlite")
        ) as saver:
            await saver.setup()
            yield saver


async def advance(graph, job):
    identifier = job["id"]
    config = {
        "configurable": {"thread_id": f"{identifier}:{job.get('revision', 0)}"},
        "recursion_limit": 256,
    }
    snap = await graph.aget_state(config)
    decision = job.get("decision")
    if not snap.values:
        value = {
            "run": identifier,
            "owner": job["owner"],
            "options": {**job["options"], "objective": job["objective"]},
            "deadline": time.time() + job["options"]["timeout"],
        }
    elif snap.interrupts and decision:
        value = Command(resume=decision)
    elif snap.interrupts:
        await background(store.approval, identifier, snap.interrupts[0].value)
        return
    else:
        value = None
    finished = await graph.ainvoke(value, config)
    snap = await graph.aget_state(config)
    if snap.interrupts:
        await background(store.approval, identifier, snap.interrupts[0].value)
    else:
        await background(
            store.set_status,
            identifier,
            finished.get("status", "failed"),
            finished.get("result"),
        )
