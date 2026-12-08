# Spark System Architecture: Master Technical Blueprint

## 1. Executive Summary & Platform Vision

**Spark** is an enterprise-grade, multi-tenant autonomous AI agent platform designed for complex software development, arbitrary code execution, and data workflows. Inspired by platforms such as Gemini Spark, Devin, and Manus, Spark provides users with an intelligent coding partner capable of:

- Translating high-level user instructions into comprehensive, multi-step engineering plans.
- Executing arbitrary shell commands, compiling code, running scripts (Python, Node.js, Bash, Rust, Go), and installing packages.
- Creating, reading, editing, and managing persistent project files within an isolated workspace.
- Operating reliably across runs that take anywhere from **5 seconds to several hours**.
- Streaming live thoughts, plans, file changes, and assistant responses to the user in real time.
- Allowing users to safely disconnect, close browser tabs, and reconnect hours later without interrupting execution or losing state.

To fulfill these requirements at cloud scale, Spark strictly avoids monolithic designs and adopts an architecture based on **five decoupled lifecycles**:

1. **Client UI Lifecycle:** Transient, event-driven observer and control panel.
2. **API Gateway Lifecycle:** Stateless, high-throughput, non-blocking HTTP/SSE router.
3. **Durable Orchestration Lifecycle:** Resilient, stateful workflow coordinator surviving server restarts.
4. **Agent Worker Lifecycle:** Compute workers running the agent's LLM reasoning and decision loop.
5. **Sandbox & Workspace Lifecycle:** Hardware-isolated, persistent environments running untrusted user code.

---

## 2. Selected Technology Stack & Architectural Justification

Following comprehensive architectural analysis (detailed in [gemini.chat.md](./gemini.chat.md) and [chatgpt.chat.md](./chatgpt.chat.md)), the following technology stack has been established:

```
┌─────────────────────────────────────────────────────────────────────────────────┐
│                                SPARK TECH STACK                                 │
├──────────────────────┬──────────────────────────────────────────────────────────┤
│ Durable Engine       │ Temporal (Python SDK)                                    │
│ API Gateway          │ FastAPI (Python 3.12+, Uvicorn, AsyncIO)                │
│ Frontend Client      │ Vite + React 19 + TypeScript + Tailwind CSS              │
│ Event Streaming      │ Redis Streams + Server-Sent Events (SSE)                 │
│ Agent Intelligence   │ Pydantic AI + Pydantic AI Harness                        │
│ Code Sandbox         │ E2B (Phase 1) / gVisor & Firecracker microVMs (Phase 2)  │
│ Database             │ PostgreSQL 16+ (SQLModel / SQLAlchemy Async)             │
│ Workspace Storage    │ WorkspaceStorage (Phase 1: E2B+S3; Phase 2: CSI/EFS+S3)  │
│ Observability        │ OpenTelemetry + Logfire / Jaeger                         │
└──────────────────────┴──────────────────────────────────────────────────────────┘
```

### Architectural Rationale

1. **Why Temporal over Celery / BullMQ:**
   Traditional task queues (Celery, BullMQ, RQ) are designed for short, fire-and-forget background jobs. When an agent run lasts 45 minutes, invokes 30 tool calls, and crashes mid-execution, a traditional queue requires writing bespoke state machines, custom checkpointing, and brittle manual recovery logic. Temporal provides **durable execution**: its deterministic event log records every activity completion. If an Agent Worker process crashes or the node terminates, another worker picks up the execution and replays history to resume exactly where it stopped. Temporal also natively handles durable timers, activity retries with exponential backoff, heartbeats, and human-in-the-loop approvals (via Signals).

2. **Why FastAPI:**
   FastAPI provides asynchronous, non-blocking I/O ideal for high-concurrency API gateways. It natively integrates with Python's async ecosystem, supports Server-Sent Events via `EventSourceResponse`, enforces Pydantic validation on all requests and responses, and shares the same language runtime as Temporal workers and Pydantic AI.

3. **Why React (Vite) over Next.js:**
   Spark is an authenticated, dynamic desktop-style web application featuring multi-pane code editors (Monaco), structured task plan progress indicators, file trees, and real-time SSE streams. It does not require Server-Side Rendering (SSR) or search engine optimization (SEO). Using Next.js would introduce a redundant Node.js backend layer on top of the FastAPI backend. A pure Vite + React SPA keeps the architecture clean: FastAPI is the single authoritative backend.

4. **Why Redis Streams + SSE (and Completely Transparent Sandboxing):**
   - **Redis Streams vs. Pub/Sub:** Redis Pub/Sub is "fire-and-forget" with no memory. If a browser disconnects during a network hiccup, all events published during that window are permanently lost. Redis Streams provides an ordered, append-only event log with persistent stream IDs (`<timestamp>-<seq>`).
   - **SSE vs. WebSockets:** Server-Sent Events operates over standard HTTP, natively supports automatic browser reconnection, and works seamlessly with reverse proxies and corporate firewalls. Clients supply a `Last-Event-ID` header upon reconnecting to replay any missed events from the Redis Stream without custom sync protocols.
   - **Transparent Execution Model:** Sandboxes and shell execution are **entirely transparent to the user**. The user never interacts with a terminal or shell. There is no terminal component in the UI. All command executions are invoked autonomously by the Pydantic AI agent inside background sandboxes, and users track progress solely through high-level milestones and code artifacts.

5. **Why Pydantic AI:**
   Pydantic AI is built specifically for generative AI agent applications in Python, offering first-class Pydantic schema validation for tool parameters and structured LLM outputs. Combined with **Pydantic AI Harness**, it provides battle-tested primitives for coding agents: planning, filesystem operations, shell execution, subagent delegation, and context window compaction.

---

## 3. System Architecture Topology

The following diagram illustrates the complete architectural layout of Spark, showing network boundaries, data flows, and component responsibilities:

```mermaid
flowchart TB
    subgraph PublicClient["Client Tier (User Browser)"]
        Browser["React 19 SPA (Vite)"]
        ChatUI["Chat Timeline & Instructions"]
        Editor["Monaco Code Editor & Diff Viewer"]
        PlanTimeline["Task Plan & Milestone Roadmap"]
        FileExplorer["Workspace File Explorer"]
        SSEConsumer["SSE Consumer (EventSource)"]
    end

    subgraph IngressGateway["Ingress & API Gateway (FastAPI)"]
        Nginx["Reverse Proxy / SSL / Ingress"]
        FastAPI_App["FastAPI Server"]
        AuthMiddleware["JWT / Session Auth"]
        SSE_Service["SSE Streaming Service\n(EventSourceResponse)"]
        Policy["Strict Agent-Only Execution\n(Zero Direct User Shell Endpoints)"]
    end

    subgraph DurableCoordination["Coordination & Durable Storage Tier"]
        TemporalServer["Temporal Server Cluster\n(Frontend, History, Matching, DB)"]
        Postgres[("PostgreSQL 16+\n(Users, Chats, 1:1 Workspaces, Runs)")]
        RedisCore[("Redis Cluster\n(Streams, Cache)")]
    end

    subgraph AgentWorkerTier["Agent Execution Tier (Two-Queue Temporal Workers)"]
        AgentQueueWorker["Agent Queue Worker (spark-agent-queue)"]
        SandboxQueueWorker["Sandbox I/O Worker (spark-sandbox-io-queue)"]
        WorkflowDef["Turn-by-Turn AgentWorkflow"]
        PydanticAIEngine["Stateless Pydantic AI Core"]
        Harness["Pydantic AI Harness\n(Coder, Dynamic Plan, Compaction)"]
        LLMProvider["Config-Driven LLMs\n(Claude Sonnet, GPT-4.1, Gemini 2.5 Pro)"]
    end

    subgraph SandboxTier["Isolated Execution Sandbox Tier"]
        SandboxController["Sandbox Manager (E2B / Firecracker)"]
        
        subgraph ChatA["Chat A (Dedicated 1:1 Sandbox)"]
            VM_A["MicroVM / gVisor Container A\n(non-root sparkuser)"]
            Mount_A["/workspace (Chat A Workspace)"]
        end

        subgraph ChatB["Chat B (Dedicated 1:1 Sandbox)"]
            VM_B["MicroVM / gVisor Container B\n(non-root sparkuser)"]
            Mount_B["/workspace (Chat B Workspace)"]
        end
        
        ObjectStore[("Object Storage (S3 / MinIO)\n(Phase 1 Snapshots & Idle File Browsing)")]
        StoragePool[("CSI / NFS / Ceph Volumes\n(Phase 2 Direct Mounts)")]
    end

    %% Client communication
    Browser -->|HTTPS REST| Nginx
    Browser -->|SSE Connection| Nginx
    Nginx --> FastAPI_App
    FastAPI_App --> AuthMiddleware
    AuthMiddleware --> SSE_Service
    AuthMiddleware --> Policy

    %% Gateway to Coordination
    FastAPI_App -->|Write Metadata & Sync Run Status| Postgres
    FastAPI_App -->|Publish run.queued & Read SSE| RedisCore
    FastAPI_App -->|Start Workflow Execution| TemporalServer
    SSE_Service -->|Dedicated redis_sse Pool XREAD| RedisCore

    %% Durable Workflow Execution
    TemporalServer <-->|Poll spark-agent-queue| AgentQueueWorker
    TemporalServer <-->|Poll spark-sandbox-io-queue| SandboxQueueWorker
    AgentQueueWorker --> WorkflowDef
    WorkflowDef --> PydanticAIEngine
    PydanticAIEngine --> Harness
    Harness <-->|Prompts / Streaming Completions| LLMProvider
    
    %% Worker to Coordination & Sandboxes
    AgentQueueWorker -->|Publish Typed Events: XADD| RedisCore
    AgentQueueWorker -->|Sync Run State, Cost, History| Postgres
    SandboxQueueWorker -->|RPC: Execute Tool / Manifest Diff| SandboxController

    %% Sandbox Management
    SandboxController --> VM_A
    SandboxController --> VM_B
    VM_A <-->|WorkspaceStorage Hydrate & Snapshot| ObjectStore
    VM_B <-->|WorkspaceStorage Hydrate & Snapshot| ObjectStore
    Mount_A -.->|Phase 2 Mount| StoragePool
    Mount_B -.->|Phase 2 Mount| StoragePool
    FastAPI_App -->|Read-Only File Tree When Suspended| ObjectStore
```

---

## 4. End-to-End Execution Flow

When a user submits a prompt (e.g., *"Download the sales CSV, clean it, write a Python script to compute moving averages, and generate charts"*), execution moves across decoupled services through a turn-by-turn durable loop:

```mermaid
sequenceDiagram
    autonumber
    actor User as User Browser (React)
    participant API as FastAPI Gateway
    participant DB as PostgreSQL
    participant Redis as Redis Streams
    participant Temporal as Temporal Cluster
    participant AgentW as Agent Worker (spark-agent-queue)
    participant SandboxW as Sandbox Worker (spark-sandbox-io-queue)
    participant Sandbox as Execution Sandbox

    User->>API: POST /api/chats/{chat_id}/runs (prompt)
    Note over API: SELECT ... FOR UPDATE on chats,<br/>ensure no active run & resolve 1:1 workspace
    API->>DB: INSERT INTO agent_runs (status='queued')
    API->>Redis: XADD run:run_abc123:events {type: "run.queued"}
    API->>Temporal: StartWorkflow(AgentWorkflow) [try/except -> mark failed + XADD run.failed + 503]
    API-->>User: HTTP 202 Accepted { run_id: "run_abc123" }

    User->>API: GET /api/runs/run_abc123/events (SSE via dedicated redis_sse pool)
    Redis-->>API: XREAD returns queued & live events
    API-->>User: SSE: data: {"type": "run.queued"}

    Temporal->>AgentW: Start AgentWorkflow & sync DB status='initializing'
    AgentW->>SandboxW: Dispatch initialize_sandbox_activity (spark-sandbox-io-queue)
    SandboxW->>Sandbox: Hydrate /workspace from WorkspaceStorage
    SandboxW-->>AgentW: Sandbox ready

    rect rgb(240, 248, 255)
        Note over AgentW,Sandbox: Turn 1: Inference -> Dynamic Plan -> Safe Tool
        AgentW->>DB: Load history & pending DeferredToolResults via history_ref
        AgentW->>AgentW: run_llm_turn_activity (assistant.turn_started/delta/turn_completed, update_plan)
        AgentW->>Redis: XADD run:run_abc123:events {type: "agent.plan"}
        AgentW->>DB: Idempotent absolute totals (prompt/completion tokens & cost_usd)
        AgentW->>AgentW: Inspect tool policy (requires_human_approval?)
        AgentW->>SandboxW: Dispatch execute_sandbox_tool_activity (spark-sandbox-io-queue)
        SandboxW->>Redis: XADD {type: "tool.started"}
        SandboxW->>Sandbox: Run command (stdout/stderr offloaded to .spark/logs/)
        SandboxW->>Sandbox: Filtered manifest diff (created/modified/deleted; ignores node_modules/.venv/.git/.spark)
        SandboxW->>DB: Sync artifacts (upsert/delete) & record tool_executions
        SandboxW->>Redis: XADD {type: "workspace.artifacts_synced"} & {type: "tool.completed"}
    end

    rect rgb(255, 250, 240)
        Note over AgentW,Sandbox: Turn 2: Code Writing & Analysis (Full Context Continuity)
        AgentW->>DB: Load updated history_ref (includes Turn 1 DeferredToolResults)
        AgentW->>AgentW: run_llm_turn_activity -> write_file & execute_command("python analyze.py")
        AgentW->>SandboxW: Execute tool activities + filtered manifest diff
        SandboxW->>DB: Sync charts/moving_avg.png in artifacts
        SandboxW->>Redis: XADD {type: "workspace.artifacts_synced", created: ["charts/moving_avg.png"], modified: [], deleted: []}
    end

    rect rgb(255, 245, 255)
        Note over AgentW,User: Final Turn: Best-Effort Snapshot & Guaranteed DB Sync
        AgentW->>AgentW: run_llm_turn_activity -> stream final assistant.delta
        AgentW->>SandboxW: Best-effort snapshot_workspace_activity (try/except)
        AgentW->>DB: UPDATE agent_runs (status='completed', finished_at=NOW())
        AgentW->>Redis: XADD run:run_abc123:events {type: "run.completed"}
        Redis-->>API: Forward event
        API-->>User: SSE: data: {"type": "run.completed"}
    end
```

---

## 5. The Three Tiers of State

A fundamental insight from the Spark architecture design is that **Chat Memory**, **Execution State**, and **Workspace Persistence** must never be conflated. They represent three distinct lifecycles and require different storage mechanisms:

```
┌─────────────────────────────────────────────────────────────────────────────┐
│                          SPARK STATE ARCHITECTURE                           │
├───────────────────────┬──────────────────────────┬──────────────────────────┤
│ State Category        │ Concrete Examples        │ Authoritative Store      │
├───────────────────────┼──────────────────────────┼──────────────────────────┤
│ 1. Chat Memory &      │ Append-only UI messages, │ PostgreSQL (messages +   │
│    Agent Checkpoint   │ overwriteable ModelMsgs  │ chat_agent_state) + S3   │
├───────────────────────┼──────────────────────────┼──────────────────────────┤
│ 2. Agent Execution    │ Active turn loop, signals│ Temporal Workflow History│
│    State              │ approvals, retry state   │ + PostgreSQL Sync        │
├───────────────────────┼──────────────────────────┼──────────────────────────┤
│ 3. Workspace State    │ Downloaded files, git    │ WorkspaceStorage         │
│    (1:1 per Chat)     │ repos, packages, scripts │ (Phase 1: E2B+S3; P2:CSI)│
└───────────────────────┴──────────────────────────┴──────────────────────────┘
```

1. **Chat Memory & Externalized `history_ref` (PostgreSQL + S3):**
   Stores chats, user profiles, append-only UI-visible `messages`, and overwriteable `chat_agent_state` checkpoints (full `ModelMessage` + `DeferredToolResults` histories, avoiding $O(N^2)$ duplication in `messages`). Temporal passes only lightweight `history_ref` pointers between activities, keeping Temporal payloads compact while preserving full context across sequential turns.
2. **Agent Execution State (Temporal + PostgreSQL Sync):**
   Temporal manages durable turn/activity replay, `asyncio` task cancellation (`task.cancel()`), and bounded HITL pauses (24h timeout), while dedicated activities idempotently write cumulative status, `plan`, `pending_approval`, and absolute token/cost totals to PostgreSQL (with best-effort snapshots in `finally` ensuring DB cleanup always executes).
3. **Workspace State (`WorkspaceStorage`, 1:1 per Chat):**
   Stores the physical filesystem files created inside a chat. In Phase 1 (E2B), workspaces combine E2B sandbox pause/resume with S3 snapshots (allowing read-only UI file browsing while suspended with zero cold boot, and discarding paused VMs if users edit files via Monaco while suspended); in Phase 2, self-hosted sandboxes attach CSI/Ceph/EFS volumes backed by S3 snapshots.

---

## 6. 1:1 Chat-to-Workspace Isolation & Sequential Execution

Spark is built around a strict **Chat-Owned 1:1 Workspace** domain model:

```
User
 ├── Chat A ──(1:1)──► Workspace A (Sandbox A + Storage Volume A)
 └── Chat B ──(1:1)──► Workspace B (Sandbox B + Storage Volume B)
```

### A. Strict 1:1 Ownership & Safe Deletion Ordering
- Every chat owns **one single dedicated workspace** strongly bound to that chat (`workspaces.chat_id UNIQUE NOT NULL REFERENCES chats(id) ON DELETE CASCADE`).
- **No Shared Workspaces:** Multiple chats can never access or share the same workspace. Even two chats created by the same user operate inside completely separate sandboxes and storage spaces.
- **Ordered Cloud Teardown (`Lock & Mark -> Teardown -> Delete`):** When a user deletes a chat (`DELETE /api/chats/{chat_id}`), FastAPI locks the chat row (`SELECT ... FOR UPDATE`), marks `chats.status = 'deleting'` and `workspaces.status = 'deleting'`, and launches `ChatTeardownWorkflow`—which gracefully signals `cancel_run` (waiting 15–30s before falling back to `terminate()`), re-reads authoritative `sandbox_id`/`storage_ref` from PostgreSQL, destroys the sandbox/S3/volume storage, and executes `DELETE FROM chats` **only as the final activity**.

### B. Sequential Execution Per Chat (Zero Lock Contention)
- Within any single chat, execution is strictly sequential: **at most one active run operates on a chat at a time** (enforced by PostgreSQL's `idx_one_active_run_per_chat` unique partial index on non-terminal `agent_runs`).
- Because a workspace is bound `1:1` to a single chat and never runs multiple concurrent jobs, concurrent runs targeting the same workspace **cannot occur**—eliminating distributed Redis workspace locks, fencing tokens, and copy-on-write branching.

---

## 7. Transparent Execution Architecture & Zero-Terminal UI

A foundational design tenet of Spark is that **code execution and shell environments are completely transparent to the user**. The user never sees a terminal window, CLI prompt, or raw command stream, and cannot interact with execution environments in any way.

### Architectural Rules & Safeguards:
1. **Zero Terminal in the UI:** Spark completely omits terminal emulators (`xterm.js`). There is no terminal tab, panel, or CLI widget in the user interface.
2. **Transparent Code Execution:** When the agent runs shell scripts, installs packages, compiles code, or executes Python scripts, it does so autonomously inside the backend isolated sandbox. The user is entirely shielded from low-level terminal mechanics, escape codes, and noisy command logs.
3. **High-Level Milestone Progress:** Progress is communicated through structured, human-friendly milestones (`agent.plan` and `agent.status`) in the UI, such as *"Analyzing CSV structure"*, *"Writing calculation script"*, and *"Generating visual charts"*.
4. **Agent-Mediated Sandbox Access Only:** Sandboxes accept execution requests exclusively from internal Temporal activity workers running Pydantic AI. No direct execution endpoints exist for users.
5. **Declarative User Interaction:** The user's role is strictly declarative:
   - Requesting goals and tasks through natural language prompts.
   - Reviewing created files, diffs, and artifacts in the Monaco code editor.
   - Granting or denying binary approvals (`POST /api/runs/{id}/input`) for sensitive actions proposed by the agent.

---

## 8. Disconnection Resilience: The Offline-First Model

A primary user requirement is that browser tabs are completely decoupled from agent runs:

1. **Fire-and-Observe:** The browser sends `POST /api/chats/{chat_id}/runs`, gets a `run_id`, and opens an SSE stream.
2. **Client Disconnection:** If the user closes the laptop lid or suffers network loss, the FastAPI SSE connection closes cleanly. The Temporal workflow and Agent Worker continue running completely unaware of the browser's absence.
3. **Event Buffering:** All emitted events are appended to the Redis Stream `run:<run_id>:events` with retention policies (e.g., 24 hours).
4. **Client Reconnection:** When the user reopens the app:
   - The React frontend makes a fast REST call `GET /api/runs/{run_id}` to check current status.
   - The frontend establishes an SSE stream passing the HTTP header:
     `Last-Event-ID: 1731751200000-0`
   - FastAPI issues an `XREAD` query against Redis Streams starting strictly *after* that event ID, immediately replaying all missed events to the frontend before seamlessly transitioning to live events.

---

## 9. Summary of Architectural Subsystems

Detailed specifications for each component are located in the referenced documents:

- **[Temporal Workflow Architecture](./TEMPORAL_WORKFLOWS.md):** Deep-dive on workflow definitions, activity timeouts, idempotency keys, and human-in-the-loop approvals.
- **[Pydantic AI Agent Architecture](./AGENT_PYDANTIC_AI.md):** System prompt structures, type-safe tools, Pydantic AI Harness integration, and context compaction.
- **[Redis Streams & SSE Streaming Protocol](./EVENT_STREAMING.md):** Stream key topology, consumer logic, typed event schemas, and reconnect protocols.
- **[Sandbox Isolation & Security](./SANDBOX_AND_SECURITY.md):** E2B, gVisor, Firecracker comparisons, network egress filtering, transparent execution boundary, 1:1 chat-to-workspace isolation, and cascade deletion.
- **[API Contracts & Database Schemas](./API_AND_DATABASE.md):** Complete PostgreSQL relational schema, FastAPI routes, and Pydantic DTO models.
- **[Frontend Architecture](./FRONTEND_DESIGN.md):** React 19 component hierarchy, custom SSE stream hooks, Monaco code editor, task plan milestones, and transparent terminal-free workspace.
