"""
Phase 1 Agent Executor implementing backend-api's Phase1RunExecutor protocol.

Orchestrates stateless Pydantic AI turns, sandbox tool execution, HITL approvals,
live user guidance, context compaction, dangling tool-call reconciliation,
manifest artifact syncing, and workspace snapshot persistence.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Optional

from pydantic_ai import DeferredToolRequests, DeferredToolResults
from pydantic_ai.messages import ModelMessage
from pydantic_ai.models import Model

from app.agent.approval_policy import requires_human_approval
from app.agent.compaction import (
    compact_message_history,
    deserialize_messages,
    reconcile_dangling_tool_calls,
    serialize_messages,
)
from app.agent.dependencies import SparkAgentDeps
from app.agent.pricing import estimate_cost_usd
from app.agent.pydantic_agent import create_spark_agent, stream_agent_turn
from app.sandbox.base import SandboxInstance, SandboxManager
from app.sandbox.local_sandbox import LocalSandboxManager
from app.sandbox.manifest import build_artifacts_synced_payload
from app.sandbox.models import (
    ExecHandle,
    SandboxInfrastructureError,
    SandboxToolResult,
    ToolCallRequest,
)
from app.sandbox.storage import SparkWorkspaceStorageAdapter
from app.sandbox.workspace_storage import LocalWorkspaceStorage, WorkspaceStorage

try:
    from app.config import settings as _app_settings  # type: ignore[import-not-found]
except ImportError:
    _app_settings = None

try:
    from app.schemas.api import ApprovalRequiredPayload  # type: ignore[import-not-found]
except ImportError:
    from pydantic import BaseModel

    class ApprovalRequiredPayload(BaseModel):  # type: ignore[no-redef]
        approval_id: uuid.UUID
        step_id: Optional[int] = None
        tool: str
        command: str
        reason: str


AgentFactory = Callable[[str | Model | None], Any]


def _extract_storage_and_manager(
    workspace_storage: Any | None,
    sandbox_manager: SandboxManager | None,
) -> tuple[WorkspaceStorage, SandboxManager]:
    """Resolve raw WorkspaceStorage and SandboxManager from adapter or defaults."""
    resolved_storage: WorkspaceStorage | None = None
    resolved_manager: SandboxManager | None = sandbox_manager

    if isinstance(workspace_storage, SparkWorkspaceStorageAdapter):
        resolved_storage = workspace_storage.backend_storage
        if resolved_manager is None:
            resolved_manager = workspace_storage.sandbox_manager
    elif isinstance(workspace_storage, WorkspaceStorage):
        resolved_storage = workspace_storage

    if resolved_storage is None:
        base = Path(tempfile.gettempdir()) / "spark_workspaces"
        resolved_storage = LocalWorkspaceStorage(base_dir=base / "snapshots")

    if resolved_manager is None:
        base = Path(tempfile.gettempdir()) / "spark_workspaces"
        resolved_manager = LocalSandboxManager(
            base_dir=base / "sandboxes",
            storage=resolved_storage,
        )

    return resolved_storage, resolved_manager


_MAX_MODEL_ARTIFACTS = 20


def _serialize_tool_result_for_model(
    result: SandboxToolResult,
    max_artifacts: int = _MAX_MODEL_ARTIFACTS,
) -> dict[str, Any]:
    """Convert SandboxToolResult into a concise JSON-serializable DeferredToolResults entry."""
    payload = result.model_dump(mode="json")
    artifacts = payload.get("artifacts_changed")
    if isinstance(artifacts, list) and len(artifacts) > max_artifacts:
        omitted = len(artifacts) - max_artifacts
        payload["artifacts_changed"] = artifacts[:max_artifacts]
        payload["artifacts_omitted_count"] = omitted
    return payload


def _truncate_audit_output(result: SandboxToolResult, max_chars: int = 8192) -> str:
    raw = json.dumps(result.model_dump(mode="json"), default=str)
    if len(raw) <= max_chars:
        return raw
    return raw[:max_chars] + "... [truncated]"


class Phase1AgentExecutor:
    """
    Phase 1 implementation of backend-api's Phase1RunExecutor protocol.
    """

    def __init__(
        self,
        workspace_storage: WorkspaceStorage | SparkWorkspaceStorageAdapter | None = None,
        sandbox_manager: SandboxManager | None = None,
        *,
        model_override: str | Model | None = None,
        agent_factory: AgentFactory = create_spark_agent,
        max_turns: int | None = None,
        max_cost_usd: Decimal | float | None = None,
        max_tokens_budget: int = 128000,
    ) -> None:
        self.storage, self.sandbox_manager = _extract_storage_and_manager(
            workspace_storage, sandbox_manager
        )
        self.model_override = model_override
        self.agent_factory = agent_factory
        default_turns = getattr(_app_settings, "RUN_MAX_TURNS", 50) if _app_settings else 50
        default_cost = getattr(_app_settings, "RUN_MAX_COST_USD", 5.0) if _app_settings else 5.0
        self.max_turns = max_turns if max_turns is not None else int(default_turns)
        self.max_cost_usd = Decimal(str(max_cost_usd if max_cost_usd is not None else default_cost))
        self.max_tokens_budget = max_tokens_budget

    async def execute_run(
        self,
        ctx: Any,
        input_queue: asyncio.Queue[Any],
        persistence: Any,
        publisher: Any,
    ) -> None:
        """
        Execute a full Phase 1 agent run until completion, failure, or cancellation.
        """
        run_id_str = str(ctx.run_id)
        chat_id_str = str(ctx.chat_id)
        workspace_id_str = str(ctx.workspace_id)
        user_id_str = str(ctx.user_id)

        sandbox: SandboxInstance | None = None
        active_exec_handle: ExecHandle | None = None
        message_history: list[ModelMessage] = []
        pending_approval_id: Optional[uuid.UUID] = None
        turn_index = 0
        cumulative_prompt_tokens = 0
        cumulative_completion_tokens = 0
        cumulative_cost_usd = Decimal("0.0")
        plan_revision = 0
        current_plan: list[Any] = []
        live_guidance_buffer: list[str] = []

        try:
            await persistence.mark_run_status(ctx.run_id, "initializing")
            await publisher.publish(
                ctx.run_id,
                "run.started",
                {
                    "started_at": datetime.now(timezone.utc).isoformat(),
                    "worker_id": f"phase1-worker-{os.getpid()}",
                },
            )
            await publisher.publish(
                ctx.run_id,
                "agent.status",
                {"status": "initializing", "message": "Preparing chat sandbox"},
            )

            sandbox = await self.sandbox_manager.provision_or_resume_sandbox(
                chat_id=chat_id_str,
                workspace_id=workspace_id_str,
                hint_sandbox_id=ctx.sandbox_id,
            )
            await persistence.update_workspace_sandbox(
                ctx.workspace_id,
                sandbox_id=sandbox.sandbox_id,
                status="active",
            )

            # Load prior conversation checkpoint and reconcile any dangling tool calls
            prior_state = await persistence.load_chat_agent_state(ctx.chat_id)
            deferred_results: DeferredToolResults | None = None
            if prior_state:
                message_history = deserialize_messages(prior_state.get("messages_json"))
                message_history = reconcile_dangling_tool_calls(
                    message_history,
                    reason="Previous run ended before tool execution completed.",
                )
                saved_deferred = prior_state.get("deferred_results_json") or {}
                if saved_deferred:
                    deferred_results = DeferredToolResults(calls=dict(saved_deferred))

            await persistence.mark_run_status(ctx.run_id, "executing")
            await publisher.publish(
                ctx.run_id,
                "agent.status",
                {"status": "executing", "message": "Reasoning over task"},
            )

            resolved_model = self.model_override if self.model_override is not None else ctx.model_name
            agent = self.agent_factory(resolved_model)
            final_summary: Optional[str] = None

            while turn_index < self.max_turns and cumulative_cost_usd < self.max_cost_usd:
                # Drain any queued live user guidance messages
                while not input_queue.empty():
                    sig = input_queue.get_nowait()
                    if getattr(sig, "action", None) == "message" and getattr(sig, "message", None):
                        live_guidance_buffer.append(str(sig.message))

                turn_prompt: Optional[str] = ctx.prompt if turn_index == 0 else None
                if live_guidance_buffer:
                    guidance_text = "\n\n".join(live_guidance_buffer)
                    live_guidance_buffer.clear()
                    turn_prompt = (
                        f"{turn_prompt}\n\n{guidance_text}" if turn_prompt else guidance_text
                    )

                compacted_history = await compact_message_history(
                    message_history,
                    max_tokens_budget=self.max_tokens_budget,
                )

                deps = SparkAgentDeps(
                    run_id=run_id_str,
                    chat_id=chat_id_str,
                    workspace_id=workspace_id_str,
                    user_id=user_id_str,
                    publisher=publisher,
                    turn_index=turn_index,
                    attempt=1,
                    max_tokens_budget=self.max_tokens_budget,
                    updated_plan=list(current_plan) if current_plan else None,
                    plan_revision=plan_revision,
                )

                output, all_messages, usage = await stream_agent_turn(
                    agent=agent,
                    prompt=turn_prompt,
                    deps=deps,
                    message_history=compacted_history,
                    deferred_results=deferred_results,
                )
                message_history = all_messages
                deferred_results = None
                plan_revision = deps.plan_revision

                cumulative_prompt_tokens += int(getattr(usage, "input_tokens", 0) or 0)
                cumulative_completion_tokens += int(getattr(usage, "output_tokens", 0) or 0)
                cumulative_cost_usd += estimate_cost_usd(str(ctx.model_name), usage)

                await persistence.update_run_telemetry(
                    ctx.run_id,
                    iteration_count=turn_index + 1,
                    prompt_tokens=cumulative_prompt_tokens,
                    completion_tokens=cumulative_completion_tokens,
                    estimated_cost_usd=cumulative_cost_usd,
                )

                if deps.updated_plan is not None:
                    current_plan = list(deps.updated_plan)
                    await persistence.update_run_plan(ctx.run_id, current_plan)
                    if not deps.plan_emitted_in_turn:
                        await publisher.publish(
                            ctx.run_id,
                            "agent.plan",
                            {
                                "steps": [
                                    s.model_dump(mode="json") if hasattr(s, "model_dump") else dict(s)
                                    for s in current_plan
                                ],
                                "revision": plan_revision,
                            },
                        )

                if not isinstance(output, DeferredToolRequests):
                    final_text = str(output)
                    if final_text:
                        await persistence.append_message(
                            ctx.chat_id,
                            "assistant",
                            final_text,
                            run_id=ctx.run_id,
                            turn_index=turn_index,
                            seq=0,
                        )
                    await persistence.save_chat_agent_state(
                        ctx.chat_id,
                        last_run_id=ctx.run_id,
                        messages_json=serialize_messages(message_history),
                        deferred_results_json={},
                        storage_ref=ctx.storage_ref,
                    )
                    if not input_queue.empty():
                        turn_index += 1
                        continue
                    final_summary = final_text
                    break

                # Persist checkpoint with pending tool calls
                await persistence.save_chat_agent_state(
                    ctx.chat_id,
                    last_run_id=ctx.run_id,
                    messages_json=serialize_messages(message_history),
                    deferred_results_json={},
                    storage_ref=ctx.storage_ref,
                )

                next_deferred_calls: dict[str, Any] = {}
                for call_part in output.calls:
                    tool_call = ToolCallRequest(
                        tool_call_id=call_part.tool_call_id,
                        tool_name=call_part.tool_name,
                        args=call_part.args_as_dict(),
                    )

                    risk_reason = requires_human_approval(tool_call)
                    if risk_reason is not None:
                        approval_id = uuid.uuid4()
                        pending_approval_id = approval_id
                        active_step_id = next(
                            (getattr(s, "id", None) for s in current_plan if getattr(s, "status", None) == "executing"),
                            None,
                        )
                        approval_payload = ApprovalRequiredPayload(
                            approval_id=approval_id,
                            step_id=active_step_id,
                            tool=tool_call.tool_name,
                            command=tool_call.display_command(),
                            reason=risk_reason,
                        )
                        await persistence.mark_run_status(
                            ctx.run_id,
                            "waiting_for_approval",
                            pending_approval=approval_payload.model_dump(mode="json"),
                        )
                        await publisher.publish(
                            ctx.run_id,
                            "approval.required",
                            approval_payload.model_dump(mode="json"),
                        )

                        approved = False
                        rejection_reason = "Rejected by user."
                        while True:
                            sig = await input_queue.get()
                            action = getattr(sig, "action", None)
                            if action == "message":
                                msg_text = getattr(sig, "message", None)
                                if msg_text:
                                    live_guidance_buffer.append(str(msg_text))
                                continue
                            sig_approval_id = getattr(sig, "approval_id", None)
                            if sig_approval_id is not None and sig_approval_id != approval_id:
                                continue
                            if action == "approve":
                                approved = True
                                break
                            if action == "reject":
                                approved = False
                                rejection_reason = getattr(sig, "message", None) or "Rejected by user."
                                break

                        pending_approval_id = None
                        await persistence.mark_run_status(
                            ctx.run_id,
                            "executing",
                            pending_approval=None,
                        )
                        await publisher.publish(
                            ctx.run_id,
                            "approval.resolved",
                            {
                                "approval_id": str(approval_id),
                                "decision": "approved" if approved else "rejected",
                            },
                        )

                        if not approved:
                            rejected_payload = {
                                "status": "rejected_by_user",
                                "reason": rejection_reason,
                            }
                            next_deferred_calls[tool_call.tool_call_id] = rejected_payload
                            await persistence.record_tool_execution(
                                ctx.run_id,
                                turn_index=turn_index,
                                tool_call_id=tool_call.tool_call_id,
                                tool_name=tool_call.tool_name,
                                input_params=tool_call.args,
                                output_result=json.dumps(rejected_payload),
                                log_path=None,
                                exit_code=None,
                                status="rejected",
                                duration_ms=0,
                            )
                            continue

                    await publisher.publish(
                        ctx.run_id,
                        "tool.started",
                        {
                            "tool": tool_call.tool_name,
                            "summary": tool_call.summary(),
                        },
                    )

                    started_at = time.monotonic()
                    try:
                        active_exec_handle = await sandbox.start_tool(
                            tool_call=tool_call,
                            run_id=run_id_str,
                            turn_index=turn_index,
                        )
                        tool_result = await sandbox.wait_tool(active_exec_handle)
                    except SandboxInfrastructureError:
                        raise
                    except asyncio.CancelledError:
                        if active_exec_handle is not None:
                            await sandbox.kill_process(active_exec_handle)
                        raise
                    except Exception as tool_err:
                        tool_result = SandboxToolResult(
                            output={"error": str(tool_err)},
                            exit_code=None,
                            is_error=True,
                            error_message=str(tool_err),
                        )
                    finally:
                        active_exec_handle = None

                    duration_ms = int((time.monotonic() - started_at) * 1000)
                    exec_status = (
                        "timed_out"
                        if tool_result.is_error
                        and tool_result.error_message
                        and "timed out" in tool_result.error_message.lower()
                        else "error"
                        if tool_result.is_error
                        else "success"
                    )

                    if tool_result.artifacts_changed:
                        await persistence.sync_artifacts(
                            ctx.workspace_id,
                            ctx.run_id,
                            tool_result.artifacts_changed,
                        )
                        await publisher.publish(
                            ctx.run_id,
                            "workspace.artifacts_synced",
                            build_artifacts_synced_payload(tool_result.artifacts_changed),
                        )

                    await persistence.record_tool_execution(
                        ctx.run_id,
                        turn_index=turn_index,
                        tool_call_id=tool_call.tool_call_id,
                        tool_name=tool_call.tool_name,
                        input_params=tool_call.args,
                        output_result=_truncate_audit_output(tool_result),
                        log_path=tool_result.log_path,
                        exit_code=tool_result.exit_code,
                        status=exec_status,
                        duration_ms=duration_ms,
                    )

                    await publisher.publish(
                        ctx.run_id,
                        "tool.completed",
                        {
                            "tool": tool_call.tool_name,
                            "exit_code": tool_result.exit_code,
                            "is_error": tool_result.is_error,
                        },
                    )

                    next_deferred_calls[tool_call.tool_call_id] = _serialize_tool_result_for_model(
                        tool_result
                    )

                deferred_results = DeferredToolResults(calls=next_deferred_calls)
                await persistence.save_chat_agent_state(
                    ctx.chat_id,
                    last_run_id=ctx.run_id,
                    messages_json=serialize_messages(message_history),
                    deferred_results_json=next_deferred_calls,
                    storage_ref=ctx.storage_ref,
                )
                turn_index += 1

            if final_summary is None:
                final_summary = (
                    f"Execution paused after reaching safety limits "
                    f"({turn_index} turns, ${cumulative_cost_usd:.4f} estimated cost). "
                    f"Review generated files or send a follow-up message to continue."
                )
                await persistence.append_message(
                    ctx.chat_id,
                    "assistant",
                    final_summary,
                    run_id=ctx.run_id,
                    turn_index=turn_index,
                    seq=0,
                )

            if sandbox is not None:
                try:
                    await self.storage.snapshot_from_sandbox(
                        chat_id=chat_id_str,
                        workspace_id=workspace_id_str,
                        sandbox=sandbox,
                    )
                except Exception:
                    pass

            await persistence.mark_run_status(
                ctx.run_id,
                "completed",
                summary=final_summary,
                pending_approval=None,
                finished_at=datetime.now(timezone.utc),
            )
            await publisher.publish(
                ctx.run_id,
                "run.completed",
                {"summary": final_summary},
            )

        except asyncio.CancelledError:
            if active_exec_handle is not None and sandbox is not None:
                try:
                    await sandbox.kill_process(active_exec_handle)
                except Exception:
                    pass

            if message_history:
                reconciled = reconcile_dangling_tool_calls(
                    message_history,
                    reason="Cancelled before execution.",
                )
                try:
                    await persistence.save_chat_agent_state(
                        ctx.chat_id,
                        last_run_id=ctx.run_id,
                        messages_json=serialize_messages(reconciled),
                        deferred_results_json={},
                        storage_ref=ctx.storage_ref,
                    )
                except Exception:
                    pass

            if sandbox is not None:
                try:
                    await self.storage.snapshot_from_sandbox(
                        chat_id=chat_id_str,
                        workspace_id=workspace_id_str,
                        sandbox=sandbox,
                    )
                except Exception:
                    pass

            if pending_approval_id is not None:
                try:
                    await publisher.publish(
                        ctx.run_id,
                        "approval.resolved",
                        {"approval_id": str(pending_approval_id), "decision": "cancelled"},
                    )
                except Exception:
                    pass

            reason = "Cancelled by user"
            await persistence.mark_run_status(
                ctx.run_id,
                "cancelled",
                summary=reason,
                pending_approval=None,
                finished_at=datetime.now(timezone.utc),
            )
            await publisher.publish(ctx.run_id, "run.cancelled", {"reason": reason})
            raise

        except Exception as exc:
            if message_history:
                reconciled = reconcile_dangling_tool_calls(
                    message_history,
                    reason=f"Run failed: {exc}",
                )
                try:
                    await persistence.save_chat_agent_state(
                        ctx.chat_id,
                        last_run_id=ctx.run_id,
                        messages_json=serialize_messages(reconciled),
                        deferred_results_json={},
                        storage_ref=ctx.storage_ref,
                    )
                except Exception:
                    pass

            err_msg = str(exc) or exc.__class__.__name__
            await persistence.mark_run_status(
                ctx.run_id,
                "failed",
                summary=err_msg,
                pending_approval=None,
                finished_at=datetime.now(timezone.utc),
            )
            await publisher.publish(ctx.run_id, "run.failed", {"error": err_msg})


def create_phase1_executor(
    workspace_storage: Any | None = None,
    *,
    sandbox_manager: SandboxManager | None = None,
    model_override: str | Model | None = None,
) -> Phase1AgentExecutor:
    """Factory wired by app.main._discover_agent_sandbox_components()."""
    return Phase1AgentExecutor(
        workspace_storage=workspace_storage,
        sandbox_manager=sandbox_manager,
        model_override=model_override,
    )
