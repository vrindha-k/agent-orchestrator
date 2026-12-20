# Conductor | Agent orchestration platform

A supervisor-worker system that executes dependency-aware workflows over a synthetic company dataset using scoped tools, persistent memory, and operator approval.

## AI Engineering

- Built a LangGraph supervisor that validates structured task plans and dispatches five specialized agents across dependency-aware parallel branches.
- Integrated MCP tool discovery and schema validation with scoped SQL reports, document evidence extraction, and deterministic reconciliation of sales figures.
- Evaluated three retry feedback policies across schema, tool, and timeout failures as part of a 32-scenario deterministic evaluation suite.

## Software Engineering

- Implemented a PostgreSQL job queue with worker leases and Redis wake-up signals, plus PostgreSQL LangGraph checkpoints for durable execution.
- Verified an approval pause across API and worker restarts, replay-safe approval decisions, completed task preservation, and persistent pgvector retrieval.
- Built a React and XYFlow operations console for live SSE task events, approval history, memory management, and execution inspection, verified with Playwright.

## Verified stack

Python 3.12, FastAPI, Pydantic, AsyncIO, HTTPX, LangGraph, MCP Python SDK, SQLAlchemy, Alembic, PostgreSQL, pgvector, Redis, Docker Compose, Prometheus, OpenTelemetry instrumentation, React, Vite, TypeScript, Tailwind, XYFlow, Recharts, pytest, Ruff, and Playwright. All 32 mock evaluation scenarios matched expected outcomes. Ollama and OpenAI-compatible model contracts were tested with mocked HTTP responses.
