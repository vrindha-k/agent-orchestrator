# Evaluation

The test runner submits HTTP requests to a local Compose deployment on a Windows laptop with an Intel Core i7-1255U and 16 GB RAM. One worker used Postgres and Redis. No commercial calls were made. The mock adapter uses deterministic structured outputs and an artificial model delay. Total client latency includes queueing, HTTP polling, LangGraph checkpoints, and database work.

Run `python evaluation/run.py` from the repository root with the backend Python dependencies installed. [Raw observations](results.json) contain each objective category, expected status, observed status, measured latency, retries, token estimates, tool-call counts, human approvals, and selected outcome checks.

All **32 of 32** scenarios matched expectations. The matrix includes successful agent paths, three injected fault classes, approval accept/reject/modify, retrieval enabled and disabled, invalid settings, attachment ownership, and a document containing injected instructions. Some scenarios check status only. The injected instructions check also checks recorded tool calls. Permissions, unsafe paths, calculation reconciliation, and MCP input validation have separate automated tests.

| Fault class | No feedback | Basic feedback | Structured feedback |
| --- | --- | --- | --- |
| Schema mismatch | Escalated, rejected | Escalated, rejected | Recovered after one retry |
| Temporary tool failure | Recovered | Recovered | Recovered |
| Attempt timeout | Recovered | Recovered | Recovered |

Each recovery comparison uses the same objective and fault. The schema fixture is designed to accept a structured repair description. These outcomes verify the control flow. They do not estimate how a local or commercial model will respond to feedback.

| Comparison | Observation |
| --- | --- |
| Sales workflow, concurrency 3 | Independent task intervals overlapped |
| Same workflow, concurrency 1 | Independent task intervals did not overlap |
| Same objective, data agent only | Completed with data evidence and narrower agent coverage |
| Same preference query with retrieval on or off | Memory event recorded only when enabled |

This run used a single sample per case and ran a cold parallel case before a warm serial case. The end-to-end durations do not establish a speedup. See the time stamps in the workflow trace to verify actual overlap.
