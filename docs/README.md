# Spark Project Documentation

Welcome to the **Spark** architectural documentation suite. Spark is a multi-tenant, cloud-based autonomous AI agent platform inspired by Gemini Spark, Devin, and Manus. It empowers users to delegate complex, multi-step tasks to an AI agent capable of arbitrary code execution, shell commands, file manipulation, package installations, and iterative software development—with each chat owning a dedicated `1:1` isolated, persistent workspace.

---

## 🚀 Core Technology Stack

| Layer | Technology | Purpose & Architectural Role |
| :--- | :--- | :--- |
| **Durable Orchestration** | [Temporal](https://temporal.io) | Long-running workflow reliability, deterministic state machine, activity retries, crash recovery, durable timers, and human-in-the-loop approvals. |
| **Backend & API Gateway** | [FastAPI](https://fastapi.tiangolo.com) | Non-blocking async Python API server, user authentication, chat & 1:1 workspace lifecycle management, SSE streaming endpoints, and job initiation. |
| **Frontend UI** | [Vite + React + TS](https://vitejs.dev) | High-performance interactive single-page application (SPA), conversational interface, task plan milestones tracker, Monaco code editor, file tree explorer, and resilient event stream consumer. |
| **Event Streaming** | [Redis Streams](https://redis.io/docs/latest/develop/use-cases/streaming/) + [SSE](https://developer.mozilla.org/en-US/docs/Web/API/Server-sent_events) | Decoupled event pub/sub with append-only buffer storage. Powers Server-Sent Events (SSE) to the browser with automatic reconnect and event replay via `Last-Event-ID`. |
| **Agent Intelligence** | [Pydantic AI](https://ai.pydantic.dev) | Stateless type-safe agent core (`output_type`, `run_stream_events`), tool definitions (filesystem, search, shell, dynamic planning), and context compaction. |
| **Execution Sandboxes** | [E2B](https://e2b.dev) / gVisor / Firecracker | Multi-tenant isolated microVM/container runtimes running as non-root `sparkuser` with strict CPU, RAM, and egress boundaries. |
| **Persistent Storage** | PostgreSQL + `WorkspaceStorage` (S3 / CSI) | PostgreSQL for relational metadata, append-only UI messages & overwriteable `chat_agent_state` checkpoints; `WorkspaceStorage` for Phase 1 E2B pause/resume + S3 snapshots and Phase 2 CSI/block mounts. |

---

## 📚 Documentation Index

The documentation is organized into modular, deep-dive specifications covering every facet of the platform:

```
docs/
├── README.md                      # Documentation Hub & Executive Overview (this file)
├── ARCHITECTURE.md                # Master Architecture & System Design Blueprint
├── TEMPORAL_WORKFLOWS.md          # Temporal Orchestration, Workflows, Activities & Resilience
├── AGENT_PYDANTIC_AI.md           # Pydantic AI Agent, Harness, Tooling & Context Management
├── EVENT_STREAMING.md             # Redis Streams + SSE Streaming Protocol & Event Schemas
├── SANDBOX_AND_SECURITY.md        # Sandbox Isolation (E2B/Firecracker), 1:1 Workspaces & Cascade Cleanup
├── API_AND_DATABASE.md            # FastAPI REST & SSE Contracts, Database Schemas (PostgreSQL)
├── FRONTEND_DESIGN.md             # React + Vite Frontend Architecture, UI Components & State
├── chatgpt.chat.md                # Raw architectural chat transcript (ChatGPT)
└── gemini.chat.md                 # Raw architectural chat transcript (Gemini)
```

### Document Summaries

1. **[Master Architecture & System Design (`ARCHITECTURE.md`)](./ARCHITECTURE.md)**
   - High-level system topology and separation of concerns.
   - Decoupled lifecycles: Frontend, API Gateway, Agent Worker, Sandbox, and Storage.
   - End-to-end request lifecycle and sequence diagrams.
   - Core design principles, trade-offs, and scaling strategy.

2. **[Temporal Workflow Engine (`TEMPORAL_WORKFLOWS.md`)](./TEMPORAL_WORKFLOWS.md)**
   - Turn-by-turn durable `AgentWorkflow` (discrete LLM turns on `spark-agent-queue` and sandbox tools on `spark-sandbox-io-queue`) + `ChatTeardownWorkflow`.
   - Externalized PostgreSQL `chat_agent_state` / S3 `history_ref` continuity, deterministic `workflow.uuid4()`, idempotent absolute token/cost sync, dangling tool-call reconciliation, and bounded 24h HITL waits.
   - Retry-only idempotency keys `(run_id, turn_index, tool_call_id)`, Python `asyncio.create_task` + `task.cancel()` cancellation (including external `handle.cancel()`), protocol-safe live guidance, graceful teardown, and best-effort cleanup snapshots.

3. **[Pydantic AI Agent Architecture (`AGENT_PYDANTIC_AI.md`)](./AGENT_PYDANTIC_AI.md)**
   - Stateless agent factory (`create_spark_agent(model_name)`), `ExternalToolset` + `DeferredToolRequests` / `DeferredToolResults`, and config-driven models.
   - Unified `SandboxToolResult` envelope with recoverable vs. infrastructure error separation, `resolve_workspace_path` canonicalization, `DEFAULT_IGNORED_DIRS`, and created/modified/deleted manifest diffing.
   - Retry-safe `turn_index` / `attempt` token streaming via `agent.run_stream_events()`, collision-free `.spark/logs/{run_id}_t{turn_index}_{tool_call_id}.log` offloading, and automated context compaction.

4. **[Event Streaming with Redis & SSE (`EVENT_STREAMING.md`)](./EVENT_STREAMING.md)**
   - Isolated `redis_cmd` and `redis_sse` pools, short-lived DB sessions (zero pool starvation), synchronous `run.queued` emission before `start_workflow(...)`, and PostgreSQL fallback.
   - High-signal SSE Event Catalog (`assistant.turn_started`, `assistant.delta`, `assistant.turn_completed`, `workspace.artifacts_synced` with `created`/`modified`/`deleted`, `approval.required`, `approval.resolved`, `run.completed`, `run.failed`, `run.cancelled`).
   - Disconnection handling and event replay via `Last-Event-ID`.

5. **[Execution Sandboxes & Security Architecture (`SANDBOX_AND_SECURITY.md`)](./SANDBOX_AND_SECURITY.md)**
   - Sandbox runtime comparison: Docker vs. gVisor vs. Firecracker vs. E2B.
   - `WorkspaceStorage` abstraction: Phase 1 E2B pause/resume + S3 snapshots (with zero cold-boot suspended browsing, authoritative PostgreSQL `sandbox_id` lookups after HITL pauses, & paused-VM invalidation on `PUT`) vs. Phase 2 CSI/block mounts.
   - Unified non-root `sparkuser` restrictions, `realpath` path canonicalization, active-run edit lock (`409 Conflict`), and token/cost circuit breakers.
   - Safe `Lock & Mark -> Graceful Teardown -> Delete` ordering on chat deletion and `1:1` sequential run isolation.

6. **[API Specifications & Database Models (`API_AND_DATABASE.md`)](./API_AND_DATABASE.md)**
   - PostgreSQL relational schema DDL: `users`, `chats`, `workspaces` (1:1 with `chats`), `messages` (strictly append-only UI turns), `chat_agent_state` (overwriteable `history_ref` checkpoint), `agent_runs` (cost/token fields, `idx_one_active_run_per_chat`), `tool_executions`, `artifacts` (`UNIQUE (workspace_id, file_path)`).
   - FastAPI REST API endpoints with `SELECT ... FOR UPDATE` locks, `run.queued`-before-`start_workflow` ordering, `503` partial-failure recovery, and strict tenant AuthZ across all `/api/chats/*` and `/api/runs/*` routes.
   - Shared Pydantic DTO & event models (`ApprovalRequiredPayload`, `UserInputRequest`, `RunStatusResponse`).

7. **[Frontend Architecture & UI Design (`FRONTEND_DESIGN.md`)](./FRONTEND_DESIGN.md)**
   - React 19 + Vite + TypeScript setup and directory structure.
   - Auth-aware `useAgentStream` hook with stable `[runId]` effect deps, Redis Stream ID regex guard, WHATWG `data:` parser, turn/attempt draft deduplication, atomic post-refetch `activeTurnMap` cleanup, `approval.resolved` cleanup, and backoff + jitter.
   - Component hierarchy: Conversational Timeline, Dynamic Task Plan, Monaco Editor (read-only locked during active runs), Snapshot-backed File Tree (zero terminal UI).

---

## 🏛️ High-Level System Architecture Diagram

```mermaid
flowchart TD
    subgraph Client["Client Browser (React SPA)"]
        UI["React UI (Chat, Task Plan, Monaco Editor, File Tree)"]
        SSE_Client["Auth-Aware SSE Consumer (Last-Event-ID)"]
    end

    subgraph Gateway["API Gateway Layer (FastAPI)"]
        API["FastAPI App (AuthZ + redis_cmd Pool)"]
        SSE_Endpoint["SSE Endpoint /runs/{id}/events (redis_sse Pool)"]
    end

    subgraph StateAndCoordination["State & Durable Orchestration"]
        PG[("PostgreSQL\n(Users, Chats, 1:1 Workspaces, Runs, Agent State)")]
        RedisStreams[("Redis Streams\n(High-Signal Event Log)")]
        TemporalCluster["Temporal Server / Cluster\n(Durable Workflow State)"]
    end

    subgraph ExecutionLayer["Two-Queue Temporal Workers"]
        AgentWorker["Agent Worker (spark-agent-queue)"]
        SandboxWorker["Sandbox Worker (spark-sandbox-io-queue)"]
        PydanticAI["Stateless Pydantic AI\n(ExternalToolset + Compaction)"]
        LLM["Config-Driven LLM Provider"]
    end

    subgraph SandboxLayer["Isolated Sandbox Environment"]
        SandboxMgr["Sandbox Manager (E2B / Firecracker)"]
        IsolatedSandbox["Isolated Sandbox (non-root sparkuser)"]
        WorkspaceStore[("WorkspaceStorage\n(Phase 1: E2B+S3 / Phase 2: CSI+S3)")]
    end

    %% Client Interactions
    UI -->|1. POST /api/chats/id/runs| API
    UI -->|4. Connect SSE| SSE_Endpoint
    SSE_Endpoint -->|Events Stream| SSE_Client

    %% Gateway to Coordination
    API -->|SELECT FOR UPDATE + Sync| PG
    API -->|2. Sync run.queued| RedisStreams
    API -->|3. Start Workflow| TemporalCluster
    SSE_Endpoint -->|Isolated Pool XREAD| RedisStreams
    API -->|Read Suspended Snapshots| WorkspaceStore

    %% Workflow Orchestration
    TemporalCluster <-->|Agent Turns & State| AgentWorker
    TemporalCluster <-->|Sandbox Tools & Snapshots| SandboxWorker

    %% Worker Execution
    AgentWorker --> PydanticAI
    PydanticAI <-->|Prompt / Stream| LLM
    AgentWorker -->|Publish Events| RedisStreams
    AgentWorker -->|Idempotent Totals & Agent State| PG

    %% Tool & Code Execution
    SandboxWorker -->|Start/Wait/Kill Tool| SandboxMgr
    SandboxMgr --> IsolatedSandbox
    IsolatedSandbox <-->|Hydrate & Snapshot| WorkspaceStore
    SandboxWorker -->|Publish Batched Artifact & Tool Events| RedisStreams
```

---

## 🛠️ Incremental Development Roadmap

1. **Phase 1: Agent Core & Managed Sandbox (MVP)**
   - Implement FastAPI backend with isolated `redis_cmd`/`redis_sse` pools, short-lived DB sessions, tenant AuthZ checks, and PostgreSQL schema.
   - Build stateless Pydantic AI agent (`ExternalToolset`, `DeferredToolRequests`, `output_type`, `run_stream_events`) with path-canonicalized filesystem/search/shell tools inside an **E2B** non-root sandbox backed by S3 snapshots (`WorkspaceStorage`).
   - Configure Redis Streams and FastAPI SSE endpoint to stream high-signal events (`run.queued`, `assistant.turn_started`, `assistant.delta`, `agent.status`, `agent.plan`, `tool.started`, `tool.completed`, `workspace.artifacts_synced`).
   - Implement React frontend chat interface with resilient, auth-aware `useAgentStream` hook.

2. **Phase 2: Durable Execution & 1:1 Chat Workspace Persistence**
   - Integrate **Temporal** with explicit two-queue worker topology (`spark-agent-queue` & `spark-sandbox-io-queue`).
   - Decompose agent runs into turn-by-turn LLM and tool activities with externalized `history_ref` (`chat_agent_state`), retry-only idempotency, idempotent absolute usage totals, best-effort cleanup snapshots, and cost/turn circuit breakers.
   - Implement `1:1` chat-bound `WorkspaceStorage` snapshots (with zero cold-boot file browsing & paused-VM invalidation on `PUT`) and `ChatTeardownWorkflow` (`Lock & Mark -> Graceful Teardown -> Delete`).

3. **Phase 3: Human-in-the-Loop & Advanced Frontend**
   - Implement dynamic mid-execution HITL approvals (`approval.required` / `approval.resolved`, 24h timeout, `workflow.uuid4()`) and protocol-safe live user guidance injection alongside `DeferredToolResults`.
   - Integrate **Monaco Editor** with active-run read-only locking (`409 Conflict` backend guard) and side-by-side diffs.
   - Support Python `asyncio.create_task` + `task.cancel()` abortion, browser disconnection tolerance, and retry/reload-safe event replay via `Last-Event-ID`.

4. **Phase 4: Self-Hosted Production Infrastructure**
   - Transition or supplement E2B with self-hosted **gVisor** or **Firecracker** microVM clusters using CSI/EFS `WorkspaceStorage` mounts.
   - Deploy network egress filtering proxy with domain allowlisting and private subnet blacklisting.
   - Implement automated workspace snapshot retention and multi-region archival in S3.
