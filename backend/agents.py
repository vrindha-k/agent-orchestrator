"""Planner, specialized workers, and synthesis for the Conductor graph."""

import asyncio
import csv
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from pypdf.errors import PyPdfError

from model_client import complete, embed, model, provider
from safe_tools import DEMO_DOCS, ToolSession, connect, extract_file, search_text

__all__ = ["REGISTRY", "embed", "execute", "plan", "search", "synthesize", "upload"]

AgentName = Literal["research", "data", "document", "code", "validation"]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PlannedTask(Strict):
    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,30}$")
    agent: AgentName
    description: str = Field(min_length=1, max_length=800)
    dependencies: list[str] = Field(default_factory=list, max_length=15)
    expected: str = Field(min_length=1, max_length=300)
    retries: int = Field(default=2, ge=0, le=3)
    approval: bool = False


class Plan(Strict):
    tasks: list[PlannedTask] = Field(min_length=1, max_length=16)


class Research(Strict):
    evidence: list[dict]
    missing: bool


class Data(Strict):
    tables: dict[str, list[dict]]
    changes: list[dict]


class Document(Strict):
    sources: list[dict]


class Code(Strict):
    status: str
    findings: list[dict]


class Validation(Strict):
    checks: list[dict]
    passed: bool


class Narrative(Strict):
    summary: str = Field(min_length=1, max_length=2500)


SCHEMAS = {
    "research": Research,
    "data": Data,
    "document": Document,
    "code": Code,
    "validation": Validation,
}
TASK_TYPE = {
    "research": (
        "Evidence research",
        "Find policy excerpts and cite original documents",
        ["search_documents"],
    ),
    "data": (
        "Sales analysis",
        "Calculate annual sales and year-over-year changes",
        ["list_tables", "get_schema", "run_readonly_query", "calculate_statistics"],
    ),
    "document": (
        "Document review",
        "Extract authorized source excerpts with locations",
        ["read_document"],
    ),
    "code": (
        "Code inspection",
        "Inspect Python syntax and defensive maintainability findings",
        ["inspect_workspace_file"],
    ),
    "validation": (
        "Output validation",
        "Cross-check aggregates and source completeness",
        ["calculate_statistics"],
    ),
}
REGISTRY = {
    key: {
        "id": key,
        "name": name,
        "description": description,
        "task_types": [key],
        "tools": tools,
        "input_schema": PlannedTask.model_json_schema(),
        "output_schema": SCHEMAS[key].model_json_schema(),
        "timeout": 45,
        "retries": 2,
        "approval": False,
        "model": model(),
        "provider": provider(),
    }
    for key, (name, description, tools) in TASK_TYPE.items()
}


async def plan(objective, enabled, memory):
    allowed = set(enabled) & REGISTRY.keys()
    if not allowed:
        raise ValueError("No active agents")
    lower = objective.lower()
    business = bool(
        re.search(
            r"\bsales\b|\bregional performance\b|\bbusiness intelligence\b", lower
        )
    )
    selected = {
        "research": business or bool(re.search(r"policy|evidence|research", lower)),
        "data": business or bool(re.search(r"dataset|data\b|analys|statistics", lower)),
        "document": business
        or bool(re.search(r"document|pdf|attachment|summari", lower)),
        "code": bool(re.search(r"workspace|code|\.py\b|architecture", lower)),
        "validation": business or bool(re.search(r"validat|verify|check", lower)),
    }
    chosen = [agent for agent in REGISTRY if agent in allowed and selected[agent]]
    if not chosen:
        chosen = [agent for agent in REGISTRY if agent in allowed][:1]
    tasks = []
    for agent in chosen:
        _, description, _ = TASK_TYPE[agent]
        deps = [prior["id"] for prior in tasks] if agent == "validation" else []
        tasks.append(
            {
                "id": agent,
                "agent": agent,
                "description": description,
                "expected": SCHEMAS[agent].__name__,
                "dependencies": deps,
            }
        )
    result, _ = await complete(
        "You are a workflow supervisor. Split the objective into a DAG with independent "
        "tasks where possible. Use only listed agents. Put validation after work it verifies. "
        "Tasks are read-only. Propose approval for requested elevated or external actions, "
        "but assign only supported read-only work.",
        {
            "objective": objective,
            "enabled": {a: REGISTRY[a]["description"] for a in sorted(allowed)},
            "memory": memory,
        },
        Plan,
        {"tasks": tasks},
    )
    if any(task.agent not in allowed for task in result.tasks):
        raise ValueError("Plan selected unavailable agent")
    return [task.model_dump() for task in result.tasks]


def sales_changes(rows):
    totals = {}
    for row in rows:
        key = row.get("category") or row.get("region")
        totals.setdefault(key, {})[row["year"]] = row["cents"]
    return [
        {
            "group": name,
            "baseline_cents": by_year[2024],
            "latest_cents": by_year[2025],
            "change_cents": by_year[2025] - by_year[2024],
            "change_pct": round(
                100 * (by_year[2025] - by_year[2024]) / by_year[2024], 2
            ),
        }
        for name, by_year in totals.items()
        if by_year.get(2024) and 2025 in by_year
    ]


def agent_documents(ctx):
    documents = [
        doc
        for doc in ctx.get("documents", [])
        if isinstance(doc, dict) and "text" in doc and "name" in doc
    ]
    return documents + DEMO_DOCS


async def execute(task, ctx, feedback):
    agent = task["agent"]
    documents = agent_documents(ctx)
    objective = ctx["objective"]
    async with connect(documents) as session:
        session_tools = await session.list_tools()
        tools = ToolSession(session, REGISTRY[agent]["tools"], session_tools.tools)
        if agent == "research":
            evidence = await tools.call("search_documents", {"query": objective[:1800]})
            if not evidence["evidence"]:
                evidence = await tools.call(
                    "search_documents", {"query": "sales reporting policy"}
                )
            output = {
                "evidence": evidence["evidence"],
                "missing": not evidence["evidence"],
            }
        elif agent == "data":
            await tools.call("list_tables", {})
            await tools.call("get_schema", {})
            rows = {}
            for report in ("category", "region", "total"):
                result = await tools.call("run_readonly_query", {"report": report})
                rows[report] = result["rows"]
            if not rows["category"]:
                raise ValueError("Sales report has no records")
            output = {
                "tables": rows,
                "changes": sales_changes(rows["category"])
                + sales_changes(rows["region"]),
            }
        elif agent == "document":
            selected = documents[:4]
            output = {
                "sources": [
                    await tools.call("read_document", {"name": doc["name"]})
                    for doc in selected
                ]
            }
        elif agent == "code":
            path = re.search(r"(?:[a-zA-Z0-9_.-]+/)*[a-zA-Z0-9_.-]+\.py\b", objective)
            output = (
                await tools.call("inspect_workspace_file", {"filename": path.group(0)})
                if path
                else {"status": "no Python file named", "findings": []}
            )
        else:
            checks = []
            for result in ctx.get("results", {}).values():
                output = (
                    result.get("output", result) if isinstance(result, dict) else {}
                )
                if not isinstance(output, dict):
                    continue
                tables = output.get("tables", {})
                for total in tables.get("total", []):
                    year = total["year"]
                    for grouping in ("category", "region"):
                        values = [
                            r["cents"] for r in tables[grouping] if r["year"] == year
                        ]
                        if values:
                            reported = await tools.call(
                                "calculate_statistics", {"values": values}
                            )
                            checks.append(
                                {
                                    "check": f"{grouping} {year} reconciles",
                                    "passed": reported["sum"] == total["cents"],
                                }
                            )
                if "evidence" in output:
                    known = {d["name"] for d in documents}
                    checks.append(
                        {
                            "check": "Evidence cites authorized documents",
                            "passed": all(
                                e["source"] in known for e in output["evidence"]
                            )
                            and bool(output["evidence"]),
                        }
                    )
                if "sources" in output:
                    checks.append(
                        {
                            "check": "Sources were readable",
                            "passed": bool(output["sources"])
                            and all(s["available"] for s in output["sources"]),
                        }
                    )
            output = {
                "checks": checks,
                "passed": bool(checks) and all(check["passed"] for check in checks),
            }
        payload = SCHEMAS[agent].model_validate(output).model_dump()
        missing = payload.get("missing") or (
            agent == "validation" and not payload["passed"]
        )
        default_summary = TASK_TYPE[agent][1] + (
            " · evidence incomplete" if missing else " · evidence collected"
        )
        summary, tokens = await complete(
            "You are the "
            + TASK_TYPE[agent][0]
            + " specialist. Interpret the bounded tool "
            "results for the objective. Cite only provided sources and flag missing inputs. "
            "Preserve figures as given. Follow the structured repair hint if applicable.",
            {
                "objective": objective,
                "task": task["description"],
                "tool_data": payload,
                "feedback": feedback,
                "operator_instructions": ctx.get("instructions", ""),
            },
            Narrative,
            {"summary": default_summary},
        )
        payload["summary"] = summary.summary
        return {
            "output": payload,
            "tokens": tokens,
            "tools": tools.audit,
            "model": model(),
            "provider": provider(),
        }


def deterministic_report(results, memory):
    lines = ["## Workflow report"]
    declines = []
    for task_id, result in results.items():
        if not isinstance(result, dict):
            continue
        output = result.get("output", result)
        if not isinstance(output, dict):
            continue
        lines.append(f"\n### {task_id}\n" + output.get("summary", "Task inspected"))
        for row in output.get("changes", []):
            lines.append(
                f"- {row['group']}: ${row['baseline_cents'] / 100:,.2f} → ${row['latest_cents'] / 100:,.2f} ({row['change_pct']:+.2f}%)"
            )
            if row["change_cents"] < 0:
                declines.append(row["group"])
        for record in output.get("evidence", []):
            lines.append(
                f"- {record['source']} line {record['line']}: {record['excerpt']}"
            )
        for record in output.get("sources", []):
            lines.append(
                f"- {record['source']}: {'available' if record['available'] else 'unavailable'}"
            )
        for check in output.get("checks", []):
            status = "pass" if check["passed"] else "review"
            lines.append(f"- {check['check']}: {status}")
    if declines:
        lines.append(
            "\n### Recommended follow-up\nInvestigate demand and order volume for "
            + ", ".join(declines)
            + " before adjusting inventory or staffing."
        )
    if memory:
        lines.append(
            f"\nPrior memory records supplied to the supervisor: {len(memory)}."
        )
    return "\n".join(lines)


class Report(Strict):
    summary: str = Field(min_length=1, max_length=9000)


async def synthesize(objective, results, memory):
    deterministic = deterministic_report(results, memory)
    report, _ = await complete(
        "Write an evidence-based final report using only available outputs. "
        "Include concrete figures and actionable recommendations where supported. "
        "Distinguish missing evidence and failed tasks.",
        {"objective": objective, "results": results, "memory": memory},
        Report,
        {"summary": deterministic[:9000]},
    )
    return report.summary


async def upload(owner, filename, data):
    from store import document_put

    try:
        name, text = await asyncio.wait_for(
            asyncio.to_thread(extract_file, filename, data), 5
        )
    except (ValueError, OSError, TimeoutError, PyPdfError, RecursionError, csv.Error):
        raise ValueError("Could not safely parse the supplied document") from None
    return await asyncio.to_thread(document_put, owner, name, text)


async def search(owner, q):
    from store import documents

    owned = await asyncio.to_thread(documents, owner)
    return search_text(owned + DEMO_DOCS, q)
