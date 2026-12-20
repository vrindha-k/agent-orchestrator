"""Read-only tools exposed over an in-memory MCP transport."""

import ast
import asyncio
import csv
import io
import json
import os
import re
import sqlite3
import statistics
import time
from contextlib import closing
from pathlib import Path
from typing import Annotated

from jsonschema import validate
from mcp.server.fastmcp import FastMCP
from mcp.shared.memory import create_connected_server_and_client_session
from prometheus_client import Histogram
from pydantic import Field
from pypdf import PdfReader

TOOL_SECONDS = Histogram("conductor_tool_seconds", "MCP execution duration", ["tool"])
MAX_UPLOAD = 2_000_000
MAX_EXTRACT = 40_000

DEMO_DOCS = [
    {
        "name": "reporting-policy.md",
        "text": (
            "Reporting policy. Compare sales across like-for-like periods, cite each table or "
            "source, and report the absolute and percentage change. Separate observed sales "
            "from recommendations. Validate aggregation totals before releasing reports."
        ),
    },
    {
        "name": "regional-sales-guide.txt",
        "text": (
            "Sales runbook. The North, South and West divisions report in USD. Product "
            "categories are Hardware, Software and Services. Demo transactions cover 2024–2025. "
            "Investigate declines by region and category before recommending inventory changes."
        ),
    },
    {
        "name": "inventory-notes.md",
        "text": (
            "Inventory review. Hardware has the longest replenishment lead time. Software "
            "uses a recurring license cycle. Services bookings depend on available staff."
        ),
    },
]
REPORTS = {
    "category": "SELECT category, year, SUM(cents) AS cents FROM sales GROUP BY category, year ORDER BY category, year",
    "region": "SELECT region, year, SUM(cents) AS cents FROM sales GROUP BY region, year ORDER BY region, year",
    "total": "SELECT year, SUM(cents) AS cents FROM sales GROUP BY year ORDER BY year",
}


def seeded_rows(report):
    sql = REPORTS[report]
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute(
            "CREATE TABLE sales (category TEXT, region TEXT, year INT, quarter INT, cents INT)"
        )
        db.executemany(
            "INSERT INTO sales VALUES (?,?,?,?,?)",
            [
                (
                    category,
                    region,
                    year,
                    quarter,
                    100 * (base + r * 950 + quarter * 770 + (year - 2024) * change),
                )
                for category, base, change in (
                    ("Hardware", 9100, -1800),
                    ("Services", 7300, 1200),
                    ("Software", 12500, 2600),
                )
                for r, region in enumerate(("North", "South", "West"))
                for year in (2024, 2025)
                for quarter in range(1, 5)
            ],
        )
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.set_authorizer(
            lambda action, *_: (
                sqlite3.SQLITE_OK
                if action
                in {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION}
                else sqlite3.SQLITE_DENY
            )
        )
        start = time.monotonic()
        db.set_progress_handler(lambda: int(time.monotonic() - start > 0.25), 500)
        return [dict(row) for row in db.execute(sql).fetchmany(50)]


def search_text(documents, query, limit=5):
    terms = set(re.findall(r"[a-z0-9]{3,}", query.lower()))
    found = []
    for doc in documents:
        for index, line in enumerate(doc.get("text", "").splitlines(), 1):
            score = len(terms & set(re.findall(r"[a-z0-9]{3,}", line.lower())))
            if score:
                found.append(
                    (
                        score,
                        {"source": doc["name"], "line": index, "excerpt": line[:500]},
                    )
                )
    return [record for _, record in sorted(found, key=lambda pair: -pair[0])[:limit]]


def extract_file(filename, raw):
    if not raw or len(raw) > MAX_UPLOAD:
        raise ValueError("Upload must be between 1 byte and 2 MB")
    filename = filename.replace("\\", "/").split("/")[-1]
    if not filename or len(filename) > 150 or any(ord(char) < 32 for char in filename):
        raise ValueError("Invalid filename")
    suffix = Path(filename).suffix.lower()
    if suffix == ".pdf":
        if not raw.startswith(b"%PDF-"):
            raise ValueError("Invalid PDF signature")
        reader = PdfReader(io.BytesIO(raw), strict=True)
        if reader.is_encrypted or len(reader.pages) > 40:
            raise ValueError("PDF must be unencrypted and at most 40 pages")
        parts = []
        for index, page in enumerate(reader.pages, 1):
            contents = page.get_contents()
            if contents is not None and len(contents.get_data()) > 2 * MAX_UPLOAD:
                raise ValueError("PDF page stream limit exceeded")
            parts.append(
                f"[page {index}]\n" + (page.extract_text() or "")[:MAX_EXTRACT]
            )
            if sum(map(len, parts)) >= MAX_EXTRACT:
                break
        value = "\n".join(parts)
    elif suffix in {".txt", ".md", ".json", ".csv"}:
        value = raw.decode("utf-8-sig")
        if "\x00" in value:
            raise ValueError("Binary content is unsupported")
        if suffix == ".json":
            value = json.dumps(json.loads(value), indent=2, ensure_ascii=False)
        if suffix == ".csv":
            rows = list(csv.reader(io.StringIO(value), strict=True))
            if not rows:
                raise ValueError("CSV has no rows")
            value = "\n".join(" | ".join(row) for row in rows[:500])
    else:
        raise ValueError("Supported types are PDF, Markdown, CSV, JSON and text")
    if not value.strip():
        raise ValueError("No readable text")
    return filename, value[:MAX_EXTRACT]


def workspace_inspection(filename):
    root_setting = os.getenv("AUTHORIZED_WORKSPACE", "")
    if not root_setting:
        return {"status": "disabled", "findings": []}
    root = Path(root_setting).resolve()
    candidate = (root / filename).resolve()
    if not candidate.is_relative_to(root) or any(
        part.startswith(".") for part in candidate.relative_to(root).parts
    ):
        raise ValueError("File is outside the authorized workspace")
    if candidate.suffix != ".py" or candidate.stat().st_size > 80_000:
        raise ValueError("Only Python source up to 80 KB may be inspected")
    try:
        tree = ast.parse(candidate.read_text(encoding="utf-8"))
    except SyntaxError as exc:
        return {
            "status": "inspected",
            "findings": [
                {"line": exc.lineno, "summary": "Source contains a syntax error"}
            ],
        }
    findings = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler) and node.type is None:
            findings.append(
                {
                    "line": node.lineno,
                    "summary": "Bare except can suppress unexpected control-flow exceptions",
                }
            )
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
            isinstance(default, (ast.Dict, ast.List, ast.Set))
            for default in node.args.defaults + node.args.kw_defaults
        ):
            findings.append(
                {
                    "line": node.lineno,
                    "summary": "Mutable default argument is shared between calls",
                }
            )
    return {"status": "inspected", "findings": findings[:30]}


def local_server(documents):
    server = FastMCP("Conductor read-only demonstration tools")

    @server.tool(structured_output=True)
    def list_tables() -> dict[str, object]:
        """List the synthetic tables exposed to agents."""
        return {"tables": ["sales"]}

    @server.tool(structured_output=True)
    def get_schema() -> dict[str, object]:
        """Describe the synthetic sales table."""
        return {
            "sales": ["category", "region", "year", "quarter", "cents"],
            "currency": "USD",
        }

    @server.tool(structured_output=True)
    def run_readonly_query(report: str) -> dict[str, object]:
        """Run one predefined sales report: category, region or total."""
        return {"report": report, "rows": seeded_rows(report)}

    @server.tool(structured_output=True)
    def search_documents(
        query: Annotated[str, Field(max_length=2000)],
    ) -> dict[str, object]:
        """Search only the current workflow's authorized document collection."""
        return {"evidence": search_text(documents, query)}

    @server.tool(structured_output=True)
    def read_document(name: Annotated[str, Field(max_length=150)]) -> dict[str, object]:
        """Return a limited excerpt from an authorized source."""
        doc = next((doc for doc in documents if doc["name"] == name), None)
        if doc is None:
            return {"source": name, "available": False, "excerpt": ""}
        return {"source": name, "available": True, "excerpt": doc["text"][:1600]}

    @server.tool(structured_output=True)
    def calculate_statistics(
        values: Annotated[list[int], Field(min_length=1, max_length=50)],
    ) -> dict[str, object]:
        """Compute exact sum and count and descriptive mean."""
        return {
            "sum": sum(values),
            "count": len(values),
            "mean": statistics.mean(values),
        }

    @server.tool(structured_output=True)
    def inspect_workspace_file(
        filename: Annotated[str, Field(max_length=200)],
    ) -> dict[str, object]:
        """Read an explicitly enabled Python workspace file and return static findings."""
        return workspace_inspection(filename)

    return server


class ToolSession:
    def __init__(self, session, allowed, tools):
        self.session = session
        self.allowed = allowed
        self.schemas = {tool.name: tool.inputSchema for tool in tools}
        self.audit = []

    async def call(self, name, arguments):
        if name not in self.allowed or name not in self.schemas:
            self.audit.append({"tool": "unknown", "status": "denied", "ms": 0})
            raise PermissionError("Tool is outside the agent allowlist")
        start = time.perf_counter()
        status = "error"
        try:
            validate(arguments, {**self.schemas[name], "additionalProperties": False})
            async with asyncio.timeout(3):
                result = await self.session.call_tool(name, arguments)
            if result.isError or not isinstance(result.structuredContent, dict):
                raise ValueError("Tool returned no valid structured result")
            status = "ok"
            return result.structuredContent
        finally:
            dt = time.perf_counter() - start
            TOOL_SECONDS.labels(name).observe(dt)
            self.audit.append(
                {"tool": name, "status": status, "ms": round(dt * 1000, 2)}
            )


def connect(documents):
    return create_connected_server_and_client_session(
        local_server(documents), raise_exceptions=True
    )
