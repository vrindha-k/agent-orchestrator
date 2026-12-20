# Conductor architecture and decisions

## 1. Deployment boundaries

~~~mermaid
flowchart LR
  UI[Browser] --> N[nginx + React]
  N --> A[FastAPI]
  Client[API client] --> A
  A --> DB[(PostgreSQL + pgvector)]
  A -->|Wake signal| R[(Redis)]
  W[Worker] -->|Wait for signal| R
  W -->|Claim and checkpoint| DB
  W --> G[LangGraph]
  G --> Tools[Local MCP tools]
  G --> Adapter[Model adapter]
  Adapter --> Mock[Deterministic demo]
  Adapter -. optional .-> LLM[Configured inference server]
~~~

Only the frontend and API publish loopback ports. The API and worker share a database and use separate processes. Each worker advances one workflow at a time. Within that workflow, independent tasks can execute concurrently. Increasing worker count increases workflow capacity. It also multiplies potential load on the model endpoint.

## 2. Submission and delivery

~~~mermaid
sequenceDiagram
  participant Client
  participant API
  participant SQL
  participant Redis
  participant Worker
  Client->>API: POST workflow with idempotency key
  API->>SQL: Insert workflow and queued event
  SQL-->>API: Commit
  API->>Redis: Push bounded wake signal
  API-->>Client: Workflow ID
  Worker->>Redis: Blocking pop with timeout
  Worker->>SQL: Claim oldest eligible row
  SQL-->>Worker: Options, revision and decision
  loop While running
    Worker->>SQL: Renew lease and append events
    Client->>API: Stream from cursor
    API->>SQL: Read events after sequence
    API-->>Client: SSE frames
  end
  Worker->>SQL: Commit result and terminal event
~~~

A unique owner and idempotency key pair collapses duplicate submissions. Reusing that pair for different options returns a conflict. A request without a key creates a new run. The SQL row is the durable queue entry. Redis carries a constant signal with no workflow content. A worker rechecks SQL after a one-second blocking timeout. Lost signals therefore affect pickup latency. Without Redis the worker polls every 250 ms.

PostgreSQL workers skip locked candidates. The default lease lasts 120 seconds and renews every ten seconds. Keep that interval well below the lease. A replacement worker can reclaim expired work. Ownership checks fence late journal updates and terminal transitions across worker processes. This provides at-least-once execution. A crash between a tool action and a checkpoint can repeat that action. External writes would need their own idempotency keys. Lease time depends on synchronized host clocks.

## 3. Workflow state and retry

~~~mermaid
stateDiagram-v2
  [*] --> queued
  queued --> running: claimed
  running --> running: expired lease reclaimed
  running --> awaiting_approval: interrupt
  awaiting_approval --> queued: review recorded
  running --> completed: report saved
  running --> failed: execution error
  failed --> queued: manual retry
  queued --> cancelled
  awaiting_approval --> cancelled
  running --> cancelled
~~~

The checkpoint thread ID combines the workflow UUID and revision. Lease recovery and human review reuse that thread. Manual retry increments the revision, preserving prior journal entries while starting a new execution from the original options. Cancellation prevents later status writes. Already dispatched work may still finish.

## 4. Graph execution

~~~mermaid
flowchart TD
  Plan[Supervisor plan] --> Validate[Check task identifiers and dependencies]
  Validate --> Schedule[Evaluate ready tasks and budgets]
  Schedule -->|Independent work| Fan[Bounded parallel dispatch]
  Fan --> Agent[Agent and authorized tools]
  Agent --> Check{Valid output?}
  Check -->|Retry allowed| Agent
  Check -->|Completed or exhausted| Merge[Merge task outcomes]
  Merge --> Schedule
  Schedule -->|Review required| Gate[Interrupt]
  Gate -->|Approved or modified| Schedule
  Gate -->|Rejected| Cancel[Cancelled]
  Schedule -->|Finished| Report[Synthesis]
  Schedule -->|Limit reached| Fail[Failed]
~~~

The supervisor controls fan-out and execution budgets. Failed dependencies can block downstream tasks. The journal stores plans, task attempts and recovery events. A projection needs the most recent plan for the current revision. An event sequence is a cursor with possible gaps across workflows.

## 5. Human review

~~~mermaid
sequenceDiagram
  participant Graph
  participant Store
  participant Reviewer
  Graph->>Store: Persist interrupt checkpoint
  Graph->>Store: Create pending approval and pause
  Reviewer->>Store: Inspect reason, alternatives and consequences
  Reviewer->>Store: Submit action and approval ID
  Store->>Store: Verify owner, workflow, pending gate
  Store->>Store: Persist decision and enqueue atomically
  Store-->>Graph: Resume same revision with decision
  Graph->>Graph: Continue, modify instructions or stop
~~~

Supply the review UUID in approval_id. An identical replay succeeds without enqueuing twice. A changed decision for that review conflicts. An older review cannot approve a subsequent gate. Legacy callers omitting the UUID address whichever gate is pending and should avoid automatic replay. The single configured bearer token identifies one operator. Ownership filters are enforced in application queries. A multi-user deployment needs separate identities, roles and credential rotation.

## 6. Relational storage and retrieval

~~~mermaid
erDiagram
  WORKFLOWS ||--o{ EVENTS : journals
  WORKFLOWS ||--o{ APPROVALS : requests
  WORKFLOWS o|--o{ MEMORIES : contributes
  WORKFLOWS {
    string id PK
    string owner
    int revision
    string status
    float lease
    string worker
  }
  EVENTS {
    int seq PK
    string workflow FK
    string kind
    json data
  }
  APPROVALS {
    string id PK
    string workflow FK
    json decision
  }
  MEMORIES {
    string id PK
    string owner
    string category
    vector embedding
  }
  DOCUMENTS {
    string id PK
    string owner
    string text
  }
  AGENTS {
    string owner
    string name
    boolean enabled
  }
~~~

Workflow options contain document IDs. Agent switches and uploaded text are scoped by owner. LangGraph maintains its own checkpoint tables. For opt-in memory, synthesis stores a finding and an episode. PostgreSQL computes exact cosine distance over owner-filtered 384-dimensional vectors. SQLite compares normalized vectors in Python. The default lexical hash representation captures word overlap. Optional Ollama embeddings can capture semantic similarity. Re-embed or isolate prior memories when changing embedding models.

Inputs, uploaded text, results, checkpoints and memories can contain private information. Use synthetic documents for the public demo. Protect the database and backups. Deleting a document or memory does not purge historical checkpoints, event data or model responses.
