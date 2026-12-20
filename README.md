# Conductor

Conductor runs multi-step analysis workflows with a LangGraph supervisor, five specialized agents, durable checkpoints, operator approvals, and a live execution console. The built-in synthetic sales workspace exercises tools, parallel execution, recovery, and validation on a laptop.

![Conductor workflow console](docs/screenshots/live-workflow.png)

## Run the demo

Install Docker with Compose v2 and run `docker compose up --build` from this directory. PostgreSQL, pgvector, Redis, the API, worker, and console are provisioned automatically. The stack uses simulated model responses by default.

| Interface | Address |
| --- | --- |
| Dashboard | http://localhost:8090 |
| FastAPI Swagger | http://localhost:8020/docs |
| API metrics | http://localhost:8020/metrics |
| Worker metrics | http://localhost:9120/metrics |

The loopback demo token is `conductor-demo`. Set `DEMO=0`, a private `CONDUCTOR_TOKEN` and a private database password for a fresh private deployment. HTTP terminates locally. Use TLS and operator access controls if exposing an instance beyond loopback.

~~~bash
curl http://localhost:8020/api/workflows \
  -H 'Authorization: Bearer conductor-demo' \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: first-sales-run' \
  -d '{"objective":"Analyze company sales, compare regional performance and verify the findings against policy.","approval":true}'
~~~

## Demonstrations

1. **Business intelligence.** Use the sales preset in Workflow builder. Research cites matching policy excerpts, Data queries a seeded synthetic sales dataset, Document identifies supporting material, and Validation reconciles category and regional aggregates. Inspect the graph and click a task to see tools, timing, and output.
2. **Recovery.** Choose the schema mismatch simulation with structured feedback. Look for the schema failure, retry, and completed data task. Repeat under basic or zero feedback to see the exhausted-retry approval.
3. **Restart.** Enable approval in the sales workflow. When the Approval center shows a pending item, run `docker compose restart backend worker`. Approve after the API returns. The completed upstream branches stay in the event history. Use `python scripts/verify_restart.py` for an automated Compose check.
4. **Memory.** Save a preference in Memory Explorer. Restart the stack, then submit a related objective with retrieval enabled and inspect the memory event. Enable Save memory to store a finding and episode at successful completion. Delete either record in Memory Explorer.
5. **Parallel execution.** Run the same sales request at concurrency one and three. Compare recorded task timestamps. Agent work overlaps in the parallel run. Local timings also include queueing and database work.

## Architecture

~~~mermaid
flowchart LR
    Dashboard -->|REST + SSE| FastAPI
    FastAPI -->|Queue and decision writes| PG[(PostgreSQL + pgvector)]
    FastAPI -->|Wake-up signal| Redis
    Redis --> Worker
    PG -->|Leased job| Worker
    Worker --> Graph[LangGraph supervisor]
    Graph -->|Checkpoints| PG
    Graph -->|Parallel tasks| Agents
    Agents --> MCP[Scoped MCP session]
    Agents --> Model[Mock / Ollama / OpenAI-compatible]
~~~

The supervisor validates plan size, agent names, dependency references, and acyclicity. A scheduler emits LangGraph Send branches for eligible tasks, bounded by concurrency and remaining steps. Validated results merge at the next scheduler node. LangGraph interrupt and Command resume coordinate human approval. The queue uses PostgreSQL row locks and leases. Redis is a wake-up signal. The relational journal records task attempts and tool calls for inspection, and the separate checkpoint tables preserve graph state.

The local MCP client discovers tool schemas and applies an agent allowlist before invoking tools. Research and document tools read synthetic references or explicitly attached files. The Data agent uses predefined SELECT reports against a seeded SQLite connection with query-only enforcement. The Code agent performs static inspection under an explicitly authorized source root. There is no arbitrary shell, arbitrary SQL, or external write tool.

[System, state, delegation, approval, recovery, and database diagrams](docs/architecture.md)

## Model and embedding configuration

Copy `.env.example` to `.env` for Compose overrides. All planning, agent summarization, and synthesis use a common client. The console exposes sanitized runtime settings.

| Configuration | Variables |
| --- | --- |
| Deterministic defaults | `LLM_PROVIDER=mock` |
| Local Ollama | `LLM_PROVIDER=ollama`, `LLM_BASE_URL=http://host.docker.internal:11434`, `LLM_MODEL=qwen2.5:3b` |
| Existing Relay gateway | `LLM_PROVIDER=gateway`, `LLM_BASE_URL=http://host.docker.internal:8000/v1`, `LLM_API_KEY`, `LLM_MODEL` |
| Other compatible endpoint | `LLM_PROVIDER=openai`, endpoint including `/v1`, credential, and model |
| Ollama embeddings | `EMBEDDING_MODEL`, `OLLAMA_BASE_URL=http://host.docker.internal:11434` |

Run `ollama pull qwen2.5:3b` before selecting the model. Use an embedding model that supports 384-dimensional output, such as `nomic-embed-text`. Native services can use loopback instead of host.docker.internal. With Relay use a model that produces schema-valid JSON. Relay’s deterministic echo providers cannot satisfy the planner’s schema. Use a trusted endpoint because prompts and tool excerpts are sent to the configured model. Default hashed embeddings are deterministic and primarily match vocabulary. Keep the embedding backend consistent for a memory collection.

## Verification and evaluation

- Run `ruff check backend evaluation scripts`, then from backend run `python -m pytest -q`.
- From frontend run `npm ci`, `npm run typecheck`, and `npm run build`. Install Chromium with `npx playwright install chromium` and run `npm test` against the running stack. Use `CONDUCTOR_CHROME=1` for installed Chrome.
- Run `python scripts/verify_restart.py` from the repository root to verify approval resumption and vector memory through a Docker restart.
- Run `python evaluation/run.py` against a disposable or local demo instance. It creates real workflow history and writes measured results. All 32 scenarios matched their expected outcomes in the recorded mock run. The fixture conditions intentionally distinguish recovery policies.

[Evaluation method and measured results](evaluation/README.md) · [Résumé](docs/RESUME.md)

## Native development

Windows PowerShell from the repository root

~~~powershell
py -3.12 -m venv .venv
.venv/Scripts/python -m pip install -r backend/requirements.txt
Set-Location backend
../.venv/Scripts/alembic upgrade head
../.venv/Scripts/python -m uvicorn main:app --port 8020 --no-access-log
~~~

Linux and macOS

~~~bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r backend/requirements.txt
cd backend
alembic upgrade head
python -m uvicorn main:app --port 8020 --no-access-log
~~~

From a second terminal with the same environment and backend working directory, run `python -m worker`. From frontend run `npm ci` and `npm run dev`. Native defaults use SQLite for both the ledger and checkpoints, and omit Redis. Stop Compose first to free port 8020. If a workflow stays queued, check the worker process. If readiness fails, inspect `docker compose ps` and `docker compose logs backend worker`.

## Security and operating limits

- A single configured bearer token identifies the demo or private operator. Database operations and approval decisions are owner-scoped. There is no self-serve identity lifecycle.
- Workflows persist their objective, state, results, and event history. Explicit uploads persist extracted text. Use synthetic data for the public demo. Deleting a memory or document removes that record from future retrieval. Already generated results and checkpoint copies retain prior content. There is no automatic retention service.
- Automatic retries cover task failure. Manual retry starts a new checkpoint revision of the workflow. A lease takeover may repeat read-only work performed before a checkpoint. Approval replay with the same approval ID and decision is idempotent.
- Token limits are checked at scheduling boundaries on recorded agent usage. Concurrent in-flight attempts may overshoot. The approval wait has no deadline. Resumption starts a fresh bounded execution window.
- Model adapters were verified with simulated HTTP responses. The evaluation uses deterministic mock fault injection, with no live inference or commercial calls.
- Event records serve as the task and tool read model. The demo has no external side-effect execution, hosted authentication, or production retention policy.

Original code is MIT-licensed.
