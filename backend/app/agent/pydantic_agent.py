"""
Stateless Pydantic AI agent factory using ExternalToolset + DeferredToolRequests,
inline dynamic planning (update_plan -> agent.plan), and retry-safe token
streaming via run_stream_events().
"""

from __future__ import annotations

import asyncio
import os
from typing import Any, Sequence

from pydantic import Field
from pydantic_ai import (
    Agent,
    AgentRunResultEvent,
    DeferredToolRequests,
    DeferredToolResults,
    ExternalToolset,
    PartDeltaEvent,
    PartStartEvent,
    RunContext,
    ToolDefinition,
)
from pydantic_ai.exceptions import (
    ModelConnectionError,
    ModelHTTPError,
    ModelQuotaExceededError,
    ModelRateLimitError,
    ModelRequestTimeout,
    ModelServerError,
    ModelTimeoutError,
    ModelUnavailableError,
    RunCancelled,
)
from pydantic_ai.messages import ModelMessage, TextPart, TextPartDelta
from pydantic_ai.models import Model

from app.agent.dependencies import PlanStepDTO, SparkAgentDeps
from app.sandbox.models import (
    EditFileArgs,
    ExecuteCommandArgs,
    FindFilesArgs,
    GrepArgs,
    ListFilesArgs,
    ReadFileArgs,
    WriteFileArgs,
)

try:
    from app.config import settings as _app_settings  # type: ignore[import-not-found]
except ImportError:
    _app_settings = None

DEFAULT_MODEL = "anthropic:claude-sonnet-4-5"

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

SANDBOX_EXTERNAL_TOOLSET: ExternalToolset[SparkAgentDeps] = ExternalToolset(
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
            description="Search file contents inside /workspace using pattern matching.",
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


def _resolve_default_model() -> str:
    if _app_settings is not None and hasattr(_app_settings, "DEFAULT_MODEL"):
        return str(_app_settings.DEFAULT_MODEL)
    return os.getenv("DEFAULT_MODEL", DEFAULT_MODEL)


async def update_plan(
    ctx: RunContext[SparkAgentDeps],
    steps: list[PlanStepDTO] = Field(description="Updated list of task milestones."),
) -> str:
    """Dynamically sets or revises the user-visible milestone plan mid-execution."""
    normalized: list[PlanStepDTO] = [
        step if isinstance(step, PlanStepDTO) else PlanStepDTO.model_validate(step)
        for step in steps
    ]
    ctx.deps.updated_plan = normalized
    ctx.deps.plan_revision += 1
    ctx.deps.plan_emitted_in_turn = True

    if ctx.deps.publisher is not None:
        await ctx.deps.publisher.publish(
            run_id=ctx.deps.run_id,
            event_type="agent.plan",
            payload={
                "steps": [step.model_dump(mode="json") for step in normalized],
                "revision": ctx.deps.plan_revision,
            },
        )
    return f"Plan updated ({len(normalized)} milestones)."


def create_spark_agent(
    model_name: str | Model | None = None,
) -> Agent[SparkAgentDeps, str | DeferredToolRequests]:
    """
    Stateless factory returning a configured Pydantic AI Agent.

    Pass per-turn SparkAgentDeps into `stream_agent_turn(...)` or
    `agent.run_stream_events(..., deps=deps)`.
    """
    resolved_model: str | Model = model_name if model_name is not None else _resolve_default_model()

    agent: Agent[SparkAgentDeps, str | DeferredToolRequests] = Agent(
        model=resolved_model,
        deps_type=SparkAgentDeps,
        output_type=[str, DeferredToolRequests],
        toolsets=[SANDBOX_EXTERNAL_TOOLSET],
        system_prompt=SYSTEM_PROMPT,
    )
    agent.tool(update_plan)
    return agent


_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
_RETRYABLE_MESSAGE_MARKERS = (
    "service unavailable",
    "unavailable",
    "overloaded",
    "high demand",
    "rate limit",
    "rate_limit",
    "limit exceeded",
    "quota exceeded",
    "resource_exhausted",
    "too many requests",
)


def is_retryable_model_error(exc: BaseException) -> bool:
    """
    Return True when `exc` represents an upstream transient service-unavailable,
    overload, or rate-limit/quota-exceeded failure worth retrying.
    """
    if isinstance(exc, (asyncio.CancelledError, RunCancelled)):
        return False

    if isinstance(
        exc,
        (
            ModelUnavailableError,
            ModelRateLimitError,
            ModelQuotaExceededError,
            ModelServerError,
            ModelTimeoutError,
            ModelRequestTimeout,
            ModelConnectionError,
        ),
    ):
        return True

    if isinstance(exc, ModelHTTPError) and getattr(exc, "status_code", None) in _RETRYABLE_STATUS_CODES:
        return True

    status_code = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    if isinstance(status_code, int) and status_code in _RETRYABLE_STATUS_CODES:
        return True

    resp = getattr(exc, "response", None)
    if getattr(resp, "status_code", None) in _RETRYABLE_STATUS_CODES:
        return True

    msg = str(exc).lower()
    return any(marker in msg for marker in _RETRYABLE_MESSAGE_MARKERS)


async def _stream_agent_turn_once(
    agent: Agent[SparkAgentDeps, str | DeferredToolRequests],
    prompt: str | None,
    deps: SparkAgentDeps,
    message_history: Sequence[ModelMessage] | None = None,
    deferred_results: DeferredToolResults | None = None,
) -> tuple[str | DeferredToolRequests, list[ModelMessage], Any]:
    """Execute a single attempt of streaming inference via `agent.run_stream_events(...)`."""
    deps.plan_emitted_in_turn = False
    await deps.publisher.publish(
        run_id=deps.run_id,
        event_type="assistant.turn_started",
        payload={"turn_index": deps.turn_index, "attempt": deps.attempt},
    )

    final_result = None
    has_emitted_text = False
    pending_separator = False
    async with agent.run_stream_events(
        prompt,
        deps=deps,
        message_history=list(message_history) if message_history is not None else None,
        deferred_tool_results=deferred_results,
    ) as events:
        async for event in events:
            text_chunk: str | None = None
            if isinstance(event, PartStartEvent) and isinstance(event.part, TextPart):
                initial = event.part.content or ""
                if has_emitted_text:
                    if initial:
                        text_chunk = f"\n\n{initial}"
                        pending_separator = False
                    else:
                        pending_separator = True
                elif initial:
                    text_chunk = initial
            elif isinstance(event, PartDeltaEvent) and isinstance(event.delta, TextPartDelta):
                delta_text = event.delta.content_delta or ""
                if delta_text:
                    if pending_separator:
                        text_chunk = f"\n\n{delta_text}"
                        pending_separator = False
                    else:
                        text_chunk = delta_text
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

    # pydantic_ai >= 2.x exposes `result.usage` as a property (calling it is deprecated)
    usage_attr = getattr(type(final_result), "usage", None)
    usage = final_result.usage if isinstance(usage_attr, property) else final_result.usage()
    return final_result.output, list(final_result.all_messages()), usage


async def stream_agent_turn(
    agent: Agent[SparkAgentDeps, str | DeferredToolRequests],
    prompt: str | None,
    deps: SparkAgentDeps,
    message_history: Sequence[ModelMessage] | None = None,
    deferred_results: DeferredToolResults | None = None,
    *,
    max_retries: int | None = None,
    retry_delay_seconds: float | None = None,
) -> tuple[str | DeferredToolRequests, list[ModelMessage], Any]:
    """
    Execute one streaming inference turn via `agent.run_stream_events(...)`,
    retrying transient service-unavailable or rate-limit/quota errors up to
    `max_retries` times (default 10 retries, 10s apart) before failing.

    Emits:
    - `assistant.turn_started` ({turn_index, attempt})
    - `assistant.delta` ({turn_index, attempt, text})
    - `assistant.turn_completed` ({turn_index, attempt})
    """
    resolved_max_retries = (
        max_retries
        if max_retries is not None
        else int(getattr(_app_settings, "LLM_TRANSIENT_MAX_RETRIES", 10) if _app_settings else 10)
    )
    resolved_delay = (
        retry_delay_seconds
        if retry_delay_seconds is not None
        else float(
            getattr(_app_settings, "LLM_TRANSIENT_RETRY_DELAY_SECONDS", 10.0)
            if _app_settings
            else 10.0
        )
    )
    base_attempt = deps.attempt

    for retry_idx in range(resolved_max_retries + 1):
        deps.attempt = base_attempt + retry_idx
        try:
            return await _stream_agent_turn_once(
                agent=agent,
                prompt=prompt,
                deps=deps,
                message_history=message_history,
                deferred_results=deferred_results,
            )
        except Exception as exc:
            if not is_retryable_model_error(exc):
                raise
            if retry_idx >= resolved_max_retries:
                raise RuntimeError(
                    f"Service unavailable after {resolved_max_retries} retries: {exc}"
                ) from exc

            if deps.publisher is not None:
                delay_text = (
                    int(resolved_delay)
                    if float(resolved_delay).is_integer()
                    else round(resolved_delay, 2)
                )
                await deps.publisher.publish(
                    run_id=deps.run_id,
                    event_type="agent.status",
                    payload={
                        "status": "executing",
                        "message": (
                            f"Model service unavailable or limit exceeded; retrying in "
                            f"{delay_text}s (retry {retry_idx + 1}/{resolved_max_retries})..."
                        ),
                    },
                )
            await asyncio.sleep(resolved_delay)

    raise RuntimeError("Service unavailable: retry loop exited unexpectedly.")
