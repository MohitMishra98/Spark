# Spark: Cloud-Native Autonomous AI Agent Platform

**Spark** is a multi-tenant, cloud-based autonomous AI agent platform designed for arbitrary code execution, multi-step software engineering, and interactive developer workflows. Inspired by platforms such as Gemini Spark, Devin, and Manus, Spark provides developers with an intelligent coding partner operating inside a dedicated `1:1` persistent workspace per chat.

---

## 🛠️ The Spark Technology Stack

Based on extensive architectural analysis and evaluation, Spark is built on five core pillars:

1. **[Temporal](https://temporal.io):** Durable turn-by-turn workflow orchestration (`spark-agent-queue` & `spark-sandbox-io-queue`), crash recovery, Python `asyncio` task cancellation, deterministic `workflow.uuid4()`, and bounded HITL approvals.
2. **[FastAPI](https://fastapi.tiangolo.com):** Asynchronous Python backend, tenant AuthZ + row locks (`SELECT ... FOR UPDATE`), isolated Redis pools (`redis_cmd`/`redis_sse`), short-lived DB sessions, and SSE streaming.
3. **[Vite + React 19 + TypeScript](https://vitejs.dev):** High-performance interactive single-page application (SPA) with Monaco code editor (read-only locked during active runs), dynamic task milestones, snapshot-backed file tree, and retry-safe SSE consumer.
4. **[Redis Streams](https://redis.io/docs/latest/develop/use-cases/streaming/) + [SSE](https://developer.mozilla.org/en-US/docs/Web/API/Server-sent_events):** High-signal, persistent event buffering with synchronous `run.queued` emission, PostgreSQL TTL fallback, and `Last-Event-ID` replay.
5. **[Pydantic AI](https://ai.pydantic.dev):** Stateless type-safe agent core (`ExternalToolset`, `DeferredToolRequests`, `output_type`), unified `SandboxToolResult` handling, dynamic replanning, and context compaction.

---

## 📖 Comprehensive Architectural Documentation

Complete technical specifications and system designs are available in the [`docs/`](./docs) directory:

- 📋 **[Documentation Hub & Executive Overview](./docs/README.md)** — High-level introduction, topology diagrams, and implementation roadmap.
- 🏛️ **[Master Architecture Blueprint (`ARCHITECTURE.md`)](./docs/ARCHITECTURE.md)** — Full system topology, decoupled lifecycles, externalized history, and sequence flows.
- ⏱️ **[Temporal Workflow Engine (`TEMPORAL_WORKFLOWS.md`)](./docs/TEMPORAL_WORKFLOWS.md)** — Turn-by-turn durable loop, two-queue routing, retry-only idempotency, `asyncio` cancellation, bounded HITL approvals, and `ChatTeardownWorkflow`.
- 🤖 **[Pydantic AI Agent Architecture (`AGENT_PYDANTIC_AI.md`)](./docs/AGENT_PYDANTIC_AI.md)** — Stateless agent factory, `ExternalToolset`, `SandboxToolResult`, recoverable error handling, `DEFAULT_IGNORED_DIRS`, and turn/attempt streaming.
- 📡 **[Redis Streams & SSE Streaming Protocol (`EVENT_STREAMING.md`)](./docs/EVENT_STREAMING.md)** — Isolated `redis_cmd`/`redis_sse` pools, short-lived DB checks, high-signal event catalog, `approval.resolved`, `run.cancelled`, and PostgreSQL fallback.
- 🔒 **[Sandbox Isolation & Security (`SANDBOX_AND_SECURITY.md`)](./docs/SANDBOX_AND_SECURITY.md)** — E2B/gVisor/Firecracker, `WorkspaceStorage` (Phase 1 E2B+S3 vs Phase 2 CSI), paused-VM invalidation on `PUT`, cost circuit breakers, and `Lock & Mark -> Teardown -> Delete`.
- 🗄️ **[API Contracts & Database Schemas (`API_AND_DATABASE.md`)](./docs/API_AND_DATABASE.md)** — PostgreSQL relational schema DDL, `SELECT ... FOR UPDATE` guards, `503` recovery, active-run edit lock (`409`), and shared Pydantic DTOs.
- 💻 **[Frontend Architecture & UI Design (`FRONTEND_DESIGN.md`)](./docs/FRONTEND_DESIGN.md)** — React 19 component layout, stable `[runId]` SSE hook, WHATWG `data:` parser, turn/attempt draft deduplication, and transparent terminal-free workspace.
- 💬 **Architectural Discussions:** [chatgpt.chat.md](./docs/chatgpt.chat.md) & [gemini.chat.md](./docs/gemini.chat.md).

---

## 🏗️ Quick Architectural Overview

```mermaid
flowchart LR
    Browser["React 19 SPA<br/>(Chat + Task Plan + Monaco)"]
    API["FastAPI Gateway<br/>(AuthZ + redis_cmd / redis_sse)"]
    Temporal["Temporal Cluster<br/>(Durable Workflows)"]
    AgentW["Agent Worker<br/>(spark-agent-queue)"]
    SandboxW["Sandbox Worker<br/>(spark-sandbox-io-queue)"]
    Redis[("Redis Streams<br/>(High-Signal Event Buffer)")]
    Postgres[("PostgreSQL<br/>(Chats, 1:1 Workspaces & History)")]
    Sandbox["Isolated Sandbox<br/>(E2B / Firecracker)"]
    Storage[("WorkspaceStorage<br/>(Phase 1: E2B+S3 / Phase 2: CSI)")]

    Browser -->|1. Submit Prompt| API
    Browser -->|3. SSE Stream via Last-Event-ID| API
    API -->|Sync run.queued| Redis
    API -->|2. Start Workflow| Temporal
    Temporal <-->|LLM Turns| AgentW
    Temporal <-->|Tool I/O| SandboxW
    SandboxW -->|Start / Wait / Kill| Sandbox
    Sandbox <-->|Hydrate & Snapshot| Storage
    AgentW -->|Publish Events| Redis
    SandboxW -->|Publish Batched Artifact & Tool Events| Redis
    Redis -->|Forward Events| API
    AgentW -->|Idempotent Totals & History| Postgres
```

---

## 🚀 Getting Started

### Prerequisites
- Python 3.12+
- Node.js 20+ & npm
- Docker / Docker Compose (for PostgreSQL, Redis, and Temporal development server)

### Running the Frontend
```bash
cd Frontend
npm install
npm run dev
```

For detailed backend setup, Temporal worker configuration, and sandbox provisioning, refer to the [System Architecture Guide](./docs/ARCHITECTURE.md).
