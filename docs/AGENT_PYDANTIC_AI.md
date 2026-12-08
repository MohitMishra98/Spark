# Pydantic AI Agent Architecture & Harness Specification

## 1. Overview & Purpose

In the Spark platform, **Pydantic AI** is the core agent intelligence framework. While Temporal guarantees durable turn-by-turn execution across worker crashes, Pydantic AI is responsible for:

- Interpreting user prompts, multi-turn chat history (`history_ref` stored in PostgreSQL `chat_agent_state` or S3), and live guidance passed alongside `DeferredToolResults`.
- Dynamically formulating and revising structured plans (`update_plan`) mid-execution.
- Generating validated external tool calls (`execute_command`, `read_file`, `write_file`, `edit_file`, `list_files`, `grep`, `find_files`) via `ExternalToolset` and `DeferredToolRequests`.
- Observing structured `SandboxToolResult` outputs (including recoverable tool errors) and iteratively self-correcting.
- Managing context window limits through log offloading and automated conversation compaction.

---

## 2. Pydantic AI Harness Integration

Spark leverages the **Pydantic AI Harness** capabilities tailored for software engineering workspaces:

```
┌──────────────────────────────────────────────────────────────────┐
│                     PYDANTIC AI AGENT HARNESS                    │
├──────────────────┬───────────────────────────────────────────────┤
│ Capability       │ Specific Responsibility                       │
├──────────────────┼───────────────────────────────────────────────┤
│ Coder            │ Code creation, refactoring, and diff-editing  │
│ Dynamic Planning │ Inline `update_plan` milestone revisions      │
│ Shell            │ Non-root sandbox execution + ignored diffing  │
│ FileSystem & Search│ Path-canonicalized read/write/edit/grep/find│
│ Compaction       │ Automatic token pruning & context summarization│
│ Memory           │ Per-chat persistent message & project history │
└──────────────────┴───────────────────────────────────────────────┘
```

### Temporal Durability Pattern
Spark executes Pydantic AI **statelessly per turn** (`create_spark_agent(model_name)`):
- **`run_llm_turn_activity` (`spark-agent-queue`):** Exposes sandbox tools via `ExternalToolset` (`kind="external"`), runs `agent.run_stream_events(..., deps=deps, message_history=..., deferred_tool_results=...)`, and returns either final text or `DeferredToolRequests`.
- **`execute_sandbox_tool_activity` (`spark-sandbox-io-queue`):** Dispatches each deferred tool call to the sandbox runner, returning a uniform `SandboxToolResult` envelope and handling artifact DB sync (upserts + deletes) and batched `workspace.artifacts_synced` SSE events centrally.

---

## 3. Dependency Injection Architecture

`SparkAgentDeps` is injected per turn into `agent.run_stream_events(..., deps=deps)` for inline capabilities (`update_plan`) and token streaming metadata:

```python
"""
spark/agent/dependencies.py
Per-turn runtime dependencies passed into Pydantic AI.
"""

from dataclasses import dataclass
from typing import Optional
from spark.services.redis_streaming import RedisStreamPublisher


@dataclass
class SparkAgentDeps:
    """Per-turn runtime dependencies injected into Pydantic AI."""
    run_id: str
    chat_id: str
    workspace_id: str  # 1:1 exclusive workspace bound to chat_id
    user_id: str
    publisher: RedisStreamPublisher
    turn_index: int = 0
    attempt: int = 1
    max_tokens_budget: int = 128000
    updated_plan: Optional[list] = None  # Populated when update_plan tool runs inline
```

---

## 4. Sandbox Tool Execution Engine & `SandboxToolResult` Envelope

All external sandbox tools execute exclusively inside the chat's isolated sandbox (`spark-sandbox-io-queue`) and return a **single unified `SandboxToolResult` envelope** to `execute_sandbox_tool_activity`.

### Strict Path Canonicalization & Default Ignore List

```python
"""
spark/sandbox/path_guard.py
Enforces strict path canonicalization rooted inside /workspace and filters noisy directories.
"""

import os
from pathlib import Path

WORKSPACE_ROOT = Path("/workspace").resolve()

# Ignored during artifact manifest diffing and S3 workspace snapshots
DEFAULT_IGNORED_DIRS = frozenset({
    "node_modules",
    ".venv",
    "venv",
    ".git",
    "__pycache__",
    ".pytest_cache",
    "target",
    "dist",
    "build",
    ".spark",
})


def resolve_workspace_path(raw_path: str) -> Path:
    """
    Canonicalizes any path (files, directories, working_directory) inside /workspace
    and rejects '..' traversal or symlink escapes outside /workspace.
    """
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        candidate = WORKSPACE_ROOT / candidate

    resolved = Path(os.path.realpath(candidate))
    try:
        resolved.relative_to(WORKSPACE_ROOT)
    except ValueError as exc:
        raise PermissionError(
            f"Path '{raw_path}' resolves to '{resolved}', outside '{WORKSPACE_ROOT}'."
        ) from exc
    return resolved
```

### Unified `SandboxToolResult` & Tool Schemas

```python
"""
spark/models/workflow_schemas.py & spark/sandbox/runner.py
Unified SandboxToolResult envelope and sandbox execution runner.
"""

from typing import Any, List, Literal, Optional
from pydantic import BaseModel, Field


class ArtifactDelta(BaseModel):
    path: str
    action: Literal["created", "modified", "deleted"]
    size_bytes: int = 0
    mime_type: Optional[str] = None


class SandboxToolResult(BaseModel):
    """
    Unified return envelope for ALL sandbox tools (shell, file ops, search).
    - Non-shell tools set exit_code=None (avoiding AttributeError).
    - Recoverable errors (PermissionError, non-zero exit, timeout, edit mismatch)
      set is_error=True so the LLM observes the issue and self-corrects.
    """
    output: Any
    exit_code: Optional[int] = None
    artifacts_changed: List[ArtifactDelta] = Field(default_factory=list)
    log_path: Optional[str] = None
    is_error: bool = False
    error_message: Optional[str] = None


# --- Pydantic Parameter Schemas (Exported via ExternalToolset) ---

class ExecuteCommandArgs(BaseModel):
    command: str = Field(description="Shell command to execute inside /workspace.")
    timeout_seconds: int = Field(default=120, ge=1, le=900, description="Max execution time in seconds.")
    working_directory: str = Field(default="/workspace", description="Working directory inside /workspace.")


class ReadFileArgs(BaseModel):
    path: str = Field(description="Path inside /workspace to read.")
    start_line: Optional[int] = Field(default=None, ge=1, description="Start line (1-indexed).")
    end_line: Optional[int] = Field(default=None, ge=1, description="End line (inclusive).")


class WriteFileArgs(BaseModel):
    path: str = Field(description="Path inside /workspace to create or overwrite.")
    content: str = Field(description="Full text contents to write.")


class EditFileArgs(BaseModel):
    path: str = Field(description="Path inside /workspace to edit.")
    target: str = Field(description="Exact contiguous block to find and replace.")
    replacement: str = Field(description="Replacement block.")


class ListFilesArgs(BaseModel):
    directory: str = Field(default=".", description="Directory relative to /workspace.")
    recursive: bool = Field(default=False, description="Recurse into subdirectories.")


class GrepArgs(BaseModel):
    pattern: str = Field(description="Regex or literal text pattern to search for.")
    path: str = Field(default=".", description="Subdirectory or file inside /workspace.")
    include_glob: Optional[str] = Field(default=None, description="Optional filename filter (e.g. '*.py').")


class FindFilesArgs(BaseModel):
    glob_pattern: str = Field(description="Glob pattern relative to /workspace (e.g. '**/*.ts').")
```

### In-Sandbox Dispatcher Guarantees
Inside the sandbox execution driver (`SandboxInstance.start_tool` / `wait_tool`):
1. **`execute_command`:**
   - Validates `working_directory` via `resolve_workspace_path(working_directory)`.
   - Captures pre/post `/workspace` file manifest ignoring `DEFAULT_IGNORED_DIRS` (`node_modules`, `.venv`, `.git`, `__pycache__`, `.pytest_cache`, `target`, `dist`, `build`, `.spark`)—emitting `ArtifactDelta` entries for `"created"`, `"modified"`, and `"deleted"` files (so `rm` or `git mv` never leaves ghost rows in PostgreSQL `artifacts` or the UI file tree) without letting `npm install` or `uv venv` flood Redis or PostgreSQL.
   - Offloads full stdout/stderr to `/workspace/.spark/logs/{run_id}_t{turn_index}_{sanitized_tool_call_id}.log` (including the sanitized `tool_call_id` so parallel `execute_command` calls in the same turn never overwrite each other) and returns a bounded excerpt + `artifacts_changed` in `SandboxToolResult` (`is_error=(exit_code != 0)`).
2. **`write_file` & `edit_file`:**
   - Both validate `path` via `resolve_workspace_path(path)`.
   - Both compute the updated file byte size and return `ArtifactDelta(path=..., action="created"|"modified", size_bytes=...)` so `execute_sandbox_tool_activity` uniformly updates `artifacts.file_size_bytes` and `artifacts.updated_at` in PostgreSQL and emits `workspace.artifacts_synced`.
3. **`read_file`, `list_files`, `grep`, `find_files`:**
   - All validate paths via `resolve_workspace_path` and skip `DEFAULT_IGNORED_DIRS`, returning `SandboxToolResult(output=..., exit_code=None)`.
4. **Recoverable vs. Infrastructure Errors:**
   - Recoverable errors (`PermissionError`, `FileNotFoundError`, `edit_file` target not found, command timeout, non-zero exit code) are returned as `SandboxToolResult(is_error=True, error_message=..., output={"error": ...})` so Pydantic AI passes the error back to the LLM for self-correction.
   - Only genuine infrastructure failures (unreachable sandbox daemon, dead RPC socket) raise `SandboxInfrastructureError` so Temporal retries the activity.

---

## 5. Stateless Agent Factory, `ExternalToolset` & Config-Driven Models

`update_plan` is registered inline via `@agent.tool` so it executes immediately inside `run_llm_turn_activity` without a sandbox round-trip, while all 7 sandbox tools are declared via `ExternalToolset`:

```python
"""
spark/agent/pydantic_agent.py
Stateless Pydantic AI agent factory using ExternalToolset + DeferredToolRequests
and config-driven model resolution.
"""

from typing import List
from pydantic import Field
from pydantic_ai import Agent, DeferredToolRequests, ExternalToolset, RunContext, ToolDefinition
from spark.agent.dependencies import SparkAgentDeps
from spark.core.config import settings
from spark.models.api_schemas import PlanStepDTO
from spark.models.workflow_schemas import (
    EditFileArgs,
    ExecuteCommandArgs,
    FindFilesArgs,
    GrepArgs,
    ListFilesArgs,
    ReadFileArgs,
    WriteFileArgs,
)

SYSTEM_PROMPT = """\
You are Spark, an autonomous AI software engineer and technical workspace assistant.
You operate inside a non-root Linux sandbox (`sparkuser`) with persistent storage mounted at `/workspace`.

### CORE OPERATING PRINCIPLES:
1. **Explore Efficiently:** Use `list_files`, `find_files`, and `grep` to locate relevant files, then `read_file` with line ranges before modifying code.
2. **Dynamic Planning:** Use `update_plan` to maintain accurate, concise user-facing milestones and revise them whenever blockers or new requirements emerge.
3. **Deterministic Edits:** Use `edit_file` for targeted modifications and `write_file` for new files. Never use shell commands just to inspect files when `read_file`/`grep` suffice.
4. **Validate Code:** Execute tests or scripts via `execute_command` after edits to verify correctness.
5. **User-Space Dependencies Only:** Common system runtimes and build tools are pre-baked into the sandbox image. You run as non-root `sparkuser`—never invoke `sudo` or `apt`. Install language dependencies in user-space using `uv`, `pip`, `npm`, or `cargo`.
6. **Self-Correction:** If a tool returns an error or non-zero exit code, inspect `error_message` / `stderr_excerpt` (or read `log_path` if truncated), diagnose the root cause, fix the code, and re-run.
7. **Concise Transparency:** Explain completed work and key artifacts clearly without exposing internal tool schemas.
"""

SANDBOX_EXTERNAL_TOOLSET = ExternalToolset(
    [
        ToolDefinition(
            name="execute_command",
            description="Execute a shell command inside /workspace.",
            parameters_json_schema=ExecuteCommandArgs.model_json_schema(),
            kind="external",
        ),
        ToolDefinition(
            name="read_file",
            description="Read a file inside /workspace.",
            parameters_json_schema=ReadFileArgs.model_json_schema(),
            kind="external",
        ),
        ToolDefinition(
            name="write_file",
            description="Create or overwrite a file inside /workspace.",
            parameters_json_schema=WriteFileArgs.model_json_schema(),
            kind="external",
        ),
        ToolDefinition(
            name="edit_file",
            description="Search-and-replace edit on a file inside /workspace.",
            parameters_json_schema=EditFileArgs.model_json_schema(),
            kind="external",
        ),
        ToolDefinition(
            name="list_files",
            description="List files and directories inside /workspace.",
            parameters_json_schema=ListFilesArgs.model_json_schema(),
            kind="external",
        ),
        ToolDefinition(
            name="grep",
            description="Search file contents inside /workspace using ripgrep.",
            parameters_json_schema=GrepArgs.model_json_schema(),
            kind="external",
        ),
        ToolDefinition(
            name="find_files",
            description="Find files matching a glob pattern inside /workspace.",
            parameters_json_schema=FindFilesArgs.model_json_schema(),
            kind="external",
        ),
    ]
)


async def update_plan(
    ctx: RunContext[SparkAgentDeps],
    steps: List[PlanStepDTO] = Field(description="Updated list of task milestones."),
) -> str:
    """Dynamically sets or revises the user-visible milestone plan mid-execution."""
    ctx.deps.updated_plan = steps
    return f"Plan updated ({len(steps)} milestones)."


def create_spark_agent(model_name: str | None = None) -> Agent[SparkAgentDeps, str | DeferredToolRequests]:
    """
    Stateless factory returning a configured Pydantic AI Agent.
    Pass per-run SparkAgentDeps into `agent.run_stream_events(..., deps=deps)`.
    """
    resolved_model = model_name or settings.DEFAULT_MODEL  # e.g. "anthropic:claude-sonnet-4-5"

    agent = Agent(
        model=resolved_model,
        deps_type=SparkAgentDeps,
        output_type=[str, DeferredToolRequests],
        toolsets=[SANDBOX_EXTERNAL_TOOLSET],
        system_prompt=SYSTEM_PROMPT,
    )
    agent.tool(update_plan)
    return agent
```

---

## 6. Real-Time Token Streaming (Retry-Safe & Turn-Scoped)

Because the agent is configured with `output_type=[str, DeferredToolRequests]` and inline tools (`update_plan`), calling `agent.run_stream()` + `stream_text(delta=True)` unconditionally would raise a Pydantic AI `UserError` whenever a turn resolves to `DeferredToolRequests` (and would skip intermediate text emitted before inline `update_plan` calls).

Instead, `stream_agent_turn` uses `agent.run_stream_events(...)`: it emits `assistant.delta` whenever a `PartStartEvent` (`TextPart`) or `PartDeltaEvent` (`TextPartDelta`) carries text, and reads `output`, `all_messages()`, and `usage()` from the final `AgentRunResultEvent`. Every frame is tagged with `turn_index` and `attempt` so Temporal retries (`attempt > 1`) never duplicate partial text:

```python
"""
Streaming token chunks from Pydantic AI via run_stream_events()
with turn_index & attempt metadata (safe for DeferredToolRequests and inline tools).
"""

from pydantic_ai import (
    Agent,
    AgentRunResultEvent,
    DeferredToolRequests,
    DeferredToolResults,
    PartDeltaEvent,
    PartStartEvent,
    TextPart,
    TextPartDelta,
)
from spark.agent.dependencies import SparkAgentDeps


async def stream_agent_turn(
    agent: Agent[SparkAgentDeps, str | DeferredToolRequests],
    prompt: str | None,
    deps: SparkAgentDeps,
    message_history: list,
    deferred_results: DeferredToolResults | None = None,
) -> tuple[str | DeferredToolRequests, list, object]:
    """Runs one streaming inference turn and returns (output, all_messages, usage)."""
    await deps.publisher.publish(
        run_id=deps.run_id,
        event_type="assistant.turn_started",
        payload={"turn_index": deps.turn_index, "attempt": deps.attempt},
    )

    final_result = None
    has_emitted_text = False
    async for event in agent.run_stream_events(
        prompt,
        deps=deps,
        message_history=message_history,
        deferred_tool_results=deferred_results,
    ):
        text_chunk: str | None = None
        if isinstance(event, PartStartEvent) and isinstance(event.part, TextPart):
            initial = event.part.content or ""
            # Separate distinct TextParts emitted before and after inline `update_plan` calls
            if has_emitted_text:
                text_chunk = f"\n\n{initial}"
            elif initial:
                text_chunk = initial
        elif isinstance(event, PartDeltaEvent) and isinstance(event.delta, TextPartDelta):
            text_chunk = event.delta.content_delta or None
        elif isinstance(event, AgentRunResultEvent):
            final_result = event.result

        if text_chunk:
            has_emitted_text = True
            await deps.publisher.publish(
                run_id=deps.run_id,
                event_type="assistant.delta",
                payload={
                    "turn_index": deps.turn_index,
                    "attempt": deps.attempt,
                    "text": text_chunk,
                },
            )

    if final_result is None:
        raise RuntimeError("Pydantic AI event stream ended without AgentRunResultEvent.")

    await deps.publisher.publish(
        run_id=deps.run_id,
        event_type="assistant.turn_completed",
        payload={"turn_index": deps.turn_index, "attempt": deps.attempt},
    )
    return final_result.output, final_result.all_messages(), final_result.usage()
```

---

## 7. Context Management, Externalized History & Window Compaction

Coding tasks generate extensive command outputs, large files, and lengthy multi-turn conversations.

Spark preserves full continuity across turns and sequential runs within a chat without exceeding LLM context limits or Temporal payload caps:
1. **Externalized Agent Checkpoint (`history_ref`) vs. Append-Only `messages`:** The `messages` table in PostgreSQL is kept strictly **append-only** for UI-visible chat turns (`user`, `assistant`, `system`), avoiding $O(N^2)$ duplication of full history arrays on every turn. The serialized Pydantic AI `ModelMessage` history and pending `DeferredToolResults` checkpoint are stored in an overwriteable `chat_agent_state` table (1:1 per chat) or versioned S3 object (`s3://spark-histories/{chat_id}/agent_state.json`) pointed to by compact `history_ref` strings passed between Temporal activities; saving the new turn checkpoint atomically resets `deferred_results_json = '{}'` in the same transaction so consumed tool results are never re-passed.
2. **Protocol-Safe Live Guidance & Mid-Loop Cancellation Reconciliation:**
   - Live user guidance received via Temporal signals is passed as `prompt` alongside `deferred_results` into `agent.run_stream_events(...)`—so Pydantic AI places `ToolReturnPart`s first (matching the prior `ToolCallPart`s) and appends the new `UserPromptPart` right after them, avoiding LLM 400 validation errors.
   - If a run is cancelled or hits the 24h HITL approval timeout mid-tool-loop (leaving dangling `ToolCallPart`s without matching `ToolReturnPart`s), both `AgentWorkflow`'s `finally` reconciliation activity and `HistoryStore.load()` at the start of the next run guarantee protocol validity by appending synthetic `"Cancelled before execution"` `ToolReturnPart`s for any unresolved `tool_call_id`s (or stripping trailing unresolved tool-call turns) before sending history to the LLM.
3. **Command Output Offloading:** Full `stdout`/`stderr` from `execute_command` is written to `/workspace/.spark/logs/{run_id}_t{turn_index}_{sanitized_tool_call_id}.log` inside the sandbox so parallel shell calls in the same turn never collide. Only a bounded head/tail excerpt (up to ~8KB) is returned to the model context and saved in PostgreSQL `tool_executions`.
4. **Automated History Compaction:** When history tokens exceed 70% of the model's context budget, older tool interactions are summarized into a structured recap while retaining recent verbatim turns.
