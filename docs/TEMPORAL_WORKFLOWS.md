# Temporal Workflow Engine Specification

## 1. Role of Temporal in Spark

**Temporal** serves as the durable execution backbone of the Spark platform. In autonomous AI agent systems, tasks frequently execute for anywhere from 10 seconds to several hours. During such long execution windows, servers can crash, network connections can drop, container pods can be rescheduled by Kubernetes, or external LLM APIs can rate-limit requests.

Traditional task runners (such as Celery or BullMQ) treat tasks as monolithic background jobs. If a worker terminates halfway through an execution, the job either fails completely or must be retried from the beginning—potentially re-running destructive shell commands, wasting expensive LLM tokens, and corrupting files.

**Temporal solves this by providing durable state machines through event sourcing:**
- Every LLM turn and tool execution is recorded as a discrete activity in Temporal's immutable event history.
- If a worker dies mid-run, another worker transparently reconstructs the exact workflow state by replaying history and resumes from the interrupted turn or tool call—without re-burning prior LLM turns or re-running completed commands.
- Workflows can pause durably for human approval (with bounded timeouts) without consuming worker CPU or memory.
- Active executions support immediate Python `asyncio` task cancellation across workflow and sandbox boundaries.

---

## 2. Core Separation: Turn-by-Turn Workflows vs. Activities

### Why Spark Uses Fine-Grained Turn & Tool Activities
Running an entire multi-turn `agent.run()` inside a single 30-minute step activity breaks crash recovery, forfeits context continuity across steps, prevents mid-execution HITL interception, and prevents two-queue worker isolation.

Instead, Spark decomposes each agent run into **atomic, fine-grained Temporal activities** separated across two specialized task queues:

```
┌────────────────────────────────────────────────────────────────────────────┐
│                     TEMPORAL WORKFLOW & QUEUE TOPOLOGY                     │
├───────────────────────────────┬──────────────────────┬─────────────────────┤
│ Component                     │ Responsibility       │ Assigned Task Queue │
├───────────────────────────────┼──────────────────────┼─────────────────────┤
│ AgentWorkflow (Deterministic) │ Turn loop, dynamic   │ spark-agent-queue   │
│                               │ HITL checks, budget  │                     │
│                               │ guardrails, signals  │                     │
├───────────────────────────────┼──────────────────────┼─────────────────────┤
│ LLM & State Activities        │ Single LLM inference │ spark-agent-queue   │
│ • run_llm_turn_activity       │ turn, DB state sync, │                     │
│ • update_run_state_activity   │ Redis SSE publishing,│                     │
│ • inject_tool_rejection_act.  │ history reconciliation│                    │
│ • reconcile_unresolved_...    │                      │                     │
├───────────────────────────────┼──────────────────────┼─────────────────────┤
│ Sandbox I/O Activities        │ MicroVM boot/resume, │ spark-sandbox-io-   │
│ • initialize_sandbox_activity │ shell/file/grep tools│ queue               │
│ • execute_sandbox_tool_act.   │ manifest diff + S3,  │                     │
│ • snapshot_workspace_activity │ teardown cleanup     │                     │
│ • destroy_chat_workspace_act. │                      │                     │
└───────────────────────────────┴──────────────────────┴─────────────────────┘
```

### Note on Pydantic AI's Native `TemporalAgent` / `TemporalDurability`
Pydantic AI provides native Temporal integration (`TemporalAgent` / `TemporalDurability` via `pydantic_ai.durable_exec.temporal`, `AgentPlugin`, and `DeferredToolRequests`).

Spark adopts an **explicit Turn-by-Turn `AgentWorkflow` activity orchestration pattern** built around Pydantic AI's `ExternalToolset` + `DeferredToolRequests` + `DeferredToolResults` because our platform additionally requires:
1. **Externalized `history_ref` (Payload & Event-History Control):** Full `ModelMessage` histories live in PostgreSQL (`chat_agent_state`) or S3 rather than being serialized into every Temporal event history frame, avoiding Temporal's 2MB payload and 50k event-history limits.
2. **Explicit Two-Queue Isolation:** LLM calls run on `spark-agent-queue` while heavy sandbox I/O runs exclusively on `spark-sandbox-io-queue`.
3. **Dynamic Mid-Execution Policy Inspection:** The workflow inspects every proposed tool call *before* dispatching it to `spark-sandbox-io-queue`, allowing dynamic `approval.required` pauses (with bounded 24h timeouts) on any dangerous command.
4. **Protocol-Safe Live Guidance & Cost Circuit Breakers:** Live user messages are passed alongside `DeferredToolResults` (never injected between `ToolCallPart` and `ToolReturnPart`), and cumulative token/cost totals are tracked deterministically.

---

## 3. Workflow Lifecycle State Machine

```mermaid
stateDiagram-v2
    [*] --> Queued: User Submits Prompt
    Queued --> Initializing: Worker Picks Up Workflow
    Initializing --> Executing: Sandbox Ready & History Loaded

    state Executing {
        [*] --> DrainGuidance
        DrainGuidance --> LLMTurn: Run Inference Turn (spark-agent-queue)
        LLMTurn --> UpdatePlan: Dynamic Plan Revision
        UpdatePlan --> CheckTools
        LLMTurn --> CheckTools: DeferredToolRequests Emitted
        CheckTools --> ApprovalCheck: Policy Inspection
        ApprovalCheck --> ExecuteTool: Safe Tool (spark-sandbox-io-queue)
        ExecuteTool --> BudgetCheck: Record Result & Artifacts
        BudgetCheck --> DrainGuidance: Within Turn & Cost Limits
    }

    Executing --> WaitingForApproval: Dangerous Tool Intercepted
    WaitingForApproval --> Executing: Approved or Rejected Feedback (Signal)
    WaitingForApproval --> Cancelled: Cancelled or 24h Timeout

    Executing --> Completed: Final Output Produced / Best-Effort Snapshot & DB Sync

    Executing --> Failed: Unrecoverable Error
    Executing --> Cancelled: asyncio Task Cancelled

    Completed --> [*]
    Failed --> [*]
    Cancelled --> [*]
```

### Lifecycle States (Synchronized to PostgreSQL)

| State | Description | Persistence & Transition |
| :--- | :--- | :--- |
| `queued` | Inserted in PostgreSQL by FastAPI (`run.queued` emitted synchronously before `start_workflow`). | Initial state. |
| `initializing` | Chat sandbox hydrated/resumed via `WorkspaceStorage`; full chat history loaded. | Persisted via `update_run_state_activity`. |
| `executing` | Iterative LLM turns (`spark-agent-queue`) and sandbox tools (`spark-sandbox-io-queue`). | Absolute cumulative tokens/cost & dynamic `plan` synced per turn. |
| `waiting_for_approval` | Workflow intercepts a sensitive tool call and emits `approval.required`. | Blocks via `workflow.wait_condition(..., timeout=timedelta(hours=24))`. |
| `completed` | Final output produced; best-effort S3 snapshot runs in `finally`, then terminal `status` and `finished_at` are written to PostgreSQL. | Releases chat for next run. |
| `failed` | Unrecoverable error; `finally` reconciles dangling tool calls and syncs `failed` + `finished_at` + `run.failed`. | Releases chat for next run. |
| `cancelled` | `asyncio` task cancelled (or approval timed out); `finally` reconciles dangling tool calls, snapshots best-effort, and syncs `cancelled`. | Releases chat for next run. |

---

## 4. Python Implementation: `AgentWorkflow` & `ChatTeardownWorkflow`

> [!NOTE]
> **Python `temporalio` SDK Patterns Enforced:**
> - Uses standard `asyncio.create_task(...)` and `task.cancel()` (never `workflow.CancellationScope`, which does not exist in Python's `temporalio` SDK).
> - Catches `asyncio.CancelledError` and `ActivityError` (verified via `is_cancelled_exception(exc)`). On external Temporal cancellation (`handle.cancel()`), explicitly cancels and awaits `self._active_task` (suppressing `CancelledError`) before entering `finally` so the child task cannot keep running while `finally` executes.
> - Reconciles any unresolved `tool_call_id`s in `finally` (and defensively in `HistoryStore.load()`) so mid-tool-loop cancellations or 24h timeouts never leave dangling `ToolCallPart`s that poison the next run.
> - Uses `workflow.uuid4()` for deterministic `approval_id` generation across replays.
> - Tracks cumulative tokens/cost in workflow state and writes idempotent absolute totals to PostgreSQL.

```python
"""
spark/workflows/agent_workflow.py
Turn-by-turn durable AgentWorkflow using idiomatic Python temporalio SDK patterns.
"""

import asyncio
from datetime import timedelta
from decimal import Decimal
from typing import List, Optional, Set
from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, is_cancelled_exception

with workflow.unsafe.imports_passed_through():
    from spark.models.api_schemas import ApprovalRequiredPayload, PlanStepDTO
    from spark.models.workflow_schemas import (
        ChatTeardownInput,
        LLMTurnResult,
        RunInput,
        RunResult,
        RunStateUpdate,
        SandboxInfo,
        ToolCallRequest,
    )
    from spark.policies.approval_policy import requires_human_approval
    from spark.workflows.activities import (
        append_assistant_message_activity,
        delete_chat_record_activity,
        destroy_chat_workspace_activity,
        execute_sandbox_tool_activity,
        initialize_sandbox_activity,
        inject_tool_rejection_activity,
        publish_event_activity,
        reconcile_unresolved_tool_calls_activity,
        run_llm_turn_activity,
        snapshot_workspace_activity,
        terminate_active_run_activity,
        update_run_state_activity,
    )

AGENT_TASK_QUEUE = "spark-agent-queue"
SANDBOX_TASK_QUEUE = "spark-sandbox-io-queue"
APPROVAL_TIMEOUT = timedelta(hours=24)


@workflow.defn
class AgentWorkflow:
    """
    Durable turn-by-turn workflow managing a single chat's active run.
    """

    def __init__(self) -> None:
        self.status: str = "queued"
        self.plan: List[PlanStepDTO] = []
        self.turn_index: int = 0
        self.cumulative_prompt_tokens: int = 0
        self.cumulative_completion_tokens: int = 0
        self.cumulative_cost_usd: Decimal = Decimal("0.0")
        self.pending_approval: Optional[ApprovalRequiredPayload] = None
        self.approval_decision: Optional[dict] = None
        self.user_message_queue: List[str] = []
        self.is_cancelled: bool = False
        self._active_task: Optional[asyncio.Task] = None
        self._sandbox_info: Optional[SandboxInfo] = None
        self._history_ref: Optional[str] = None
        self._pending_tool_calls: List[ToolCallRequest] = []
        self._resolved_tool_call_ids: Set[str] = set()

    @workflow.run
    async def run(self, run_input: RunInput) -> RunResult:
        run_id = run_input.run_id
        chat_id = run_input.chat_id
        workspace_id = run_input.workspace_id
        self._history_ref = run_input.history_ref

        final_status = "failed"
        final_summary: Optional[str] = None
        error_message: Optional[str] = None

        try:
            # Wrap active run body in an asyncio.Task so cancel_run can cancel it immediately
            self._active_task = asyncio.create_task(
                self._execute_run_loop(run_input)
            )
            final_status, final_summary = await self._active_task

        except (asyncio.CancelledError, ActivityError) as exc:
            if isinstance(exc, ActivityError) and not is_cancelled_exception(exc):
                error_message = str(exc)
                final_status = "failed"
                raise

            # External handle.cancel() raises CancelledError at `await self._active_task`
            # without automatically cancelling the child task; cancel and await it cleanly
            # before entering `finally` (suppressing cancellation ActivityError as well).
            if self._active_task is not None and not self._active_task.done():
                self._active_task.cancel()
                try:
                    await self._active_task
                except asyncio.CancelledError:
                    pass
                except ActivityError as inner_exc:
                    if not is_cancelled_exception(inner_exc):
                        error_message = str(inner_exc)
                        final_status = "failed"
                        raise

            self.is_cancelled = True
            final_status = "cancelled"
            final_summary = final_summary or "Run cancelled by user."

        except Exception as exc:
            error_message = str(exc)
            final_status = "failed"
            raise

        finally:
            # Reconcile any dangling ToolCallParts left by mid-tool-loop cancellation/timeout
            # so the next run in this chat never fails with an LLM 400 Bad Request.
            unresolved_calls = [
                tc
                for tc in self._pending_tool_calls
                if tc.tool_call_id not in self._resolved_tool_call_ids
            ]
            if self._history_ref is not None and unresolved_calls:
                try:
                    self._history_ref = await workflow.execute_activity(
                        reconcile_unresolved_tool_calls_activity,
                        args=[
                            chat_id,
                            run_id,
                            self._history_ref,
                            self.turn_index,
                            unresolved_calls,
                            final_summary or "Cancelled before execution.",
                        ],
                        task_queue=AGENT_TASK_QUEUE,
                        start_to_close_timeout=timedelta(seconds=15),
                    )
                except Exception as rec_exc:
                    workflow.logger.warning(
                        f"History reconciliation failed for run {run_id}: {rec_exc}"
                    )

            # Best-effort snapshot: MUST NOT raise and skip terminal DB cleanup
            if self._sandbox_info is not None and final_status in ("completed", "cancelled"):
                try:
                    await workflow.execute_activity(
                        snapshot_workspace_activity,
                        args=[chat_id, workspace_id],
                        task_queue=SANDBOX_TASK_QUEUE,
                        start_to_close_timeout=timedelta(minutes=2),
                    )
                except Exception as snap_exc:
                    workflow.logger.warning(f"Best-effort snapshot failed for run {run_id}: {snap_exc}")

            # Guaranteed terminal PostgreSQL sync (prevents idx_one_active_run_per_chat lockouts)
            self.status = final_status
            if self.pending_approval is not None:
                stale_id = str(self.pending_approval.approval_id)
                self.pending_approval = None
                await workflow.execute_activity(
                    publish_event_activity,
                    args=[run_id, "approval.resolved", {"approval_id": stale_id, "decision": final_status}],
                    task_queue=AGENT_TASK_QUEUE,
                    start_to_close_timeout=timedelta(seconds=10),
                )

            await workflow.execute_activity(
                update_run_state_activity,
                args=[
                    RunStateUpdate(
                        run_id=run_id,
                        status=final_status,
                        total_prompt_tokens=self.cumulative_prompt_tokens,
                        total_completion_tokens=self.cumulative_completion_tokens,
                        total_cost_usd=self.cumulative_cost_usd,
                        summary=final_summary or error_message,
                        clear_pending_approval=True,
                        mark_finished=True,
                    )
                ],
                task_queue=AGENT_TASK_QUEUE,
                start_to_close_timeout=timedelta(seconds=15),
            )

            terminal_event = (
                ("run.completed", {"summary": final_summary or ""})
                if final_status == "completed"
                else ("run.cancelled", {"reason": final_summary or "Cancelled by user."})
                if final_status == "cancelled"
                else ("run.failed", {"error": error_message or "Execution failed"})
            )
            await workflow.execute_activity(
                publish_event_activity,
                args=[run_id, terminal_event[0], terminal_event[1]],
                task_queue=AGENT_TASK_QUEUE,
                start_to_close_timeout=timedelta(seconds=10),
            )

        return RunResult(status=final_status, summary=final_summary or "")

    async def _execute_run_loop(self, run_input: RunInput) -> tuple[str, Optional[str]]:
        run_id = run_input.run_id
        chat_id = run_input.chat_id
        workspace_id = run_input.workspace_id
        history_ref = run_input.history_ref

        llm_retry = RetryPolicy(
            initial_interval=timedelta(seconds=2),
            backoff_coefficient=2.0,
            maximum_interval=timedelta(seconds=30),
            maximum_attempts=4,
            non_retryable_error_types=["AuthenticationError", "InvalidPromptError"],
        )
        tool_retry = RetryPolicy(
            initial_interval=timedelta(seconds=1),
            backoff_coefficient=2.0,
            maximum_interval=timedelta(seconds=15),
            maximum_attempts=3,
            non_retryable_error_types=["WorkspaceDeletingError"],
        )

        # 1. INITIALIZATION
        self.status = "initializing"
        await self._sync_state(run_id, "initializing", message="Preparing chat sandbox")

        sandbox_info = await workflow.execute_activity(
            initialize_sandbox_activity,
            args=[chat_id, workspace_id, run_id],
            task_queue=SANDBOX_TASK_QUEUE,
            start_to_close_timeout=timedelta(minutes=3),
            retry_policy=tool_retry,
        )
        self._sandbox_info = sandbox_info

        self.status = "executing"
        await self._sync_state(run_id, "executing", message="Reasoning over task")

        final_summary: Optional[str] = None

        # 2. TURN-BY-TURN AGENT LOOP (bounded by max_turns & max_cost_usd)
        while (
            not self.is_cancelled
            and self.turn_index < run_input.max_turns
            and self.cumulative_cost_usd < run_input.max_cost_usd
        ):
            # Drain live user guidance WITHOUT mutating message_history before deferred_results
            live_guidance: Optional[List[str]] = None
            if self.user_message_queue:
                live_guidance = list(self.user_message_queue)
                self.user_message_queue.clear()

            # Single LLM inference turn (Pydantic AI handles DeferredToolResults + live prompt cleanly)
            turn_result: LLMTurnResult = await workflow.execute_activity(
                run_llm_turn_activity,
                args=[
                    run_id,
                    chat_id,
                    workspace_id,
                    run_input.user_id,
                    run_input.model_name,
                    history_ref,
                    self.turn_index,
                    run_input.prompt if self.turn_index == 0 else None,
                    live_guidance,
                ],
                task_queue=AGENT_TASK_QUEUE,
                start_to_close_timeout=timedelta(minutes=3),
                retry_policy=llm_retry,
            )

            history_ref = turn_result.history_ref
            self._history_ref = history_ref
            self.cumulative_prompt_tokens += turn_result.prompt_tokens
            self.cumulative_completion_tokens += turn_result.completion_tokens
            self.cumulative_cost_usd += turn_result.turn_cost_usd

            if turn_result.updated_plan is not None:
                self.plan = turn_result.updated_plan
                await self._sync_state(
                    run_id,
                    self.status,
                    plan=self.plan,
                    iteration_count=self.turn_index + 1,
                )
                await workflow.execute_activity(
                    publish_event_activity,
                    args=[
                        run_id,
                        "agent.plan",
                        {"steps": [s.model_dump() for s in self.plan], "revision": self.turn_index},
                    ],
                    task_queue=AGENT_TASK_QUEUE,
                    start_to_close_timeout=timedelta(seconds=10),
                )
            else:
                await self._sync_state(run_id, self.status, iteration_count=self.turn_index + 1)

            if not turn_result.pending_tool_calls:
                self._pending_tool_calls = []
                self._resolved_tool_call_ids.clear()
                # If live guidance arrived while the final LLM turn was running,
                # continue to the next turn instead of silently dropping it.
                if self.user_message_queue:
                    self.turn_index += 1
                    continue
                final_summary = turn_result.final_text
                break

            # 3. TOOL EXECUTION WITH DYNAMIC MID-RUN HITL INTERCEPTION
            self._pending_tool_calls = list(turn_result.pending_tool_calls)
            self._resolved_tool_call_ids.clear()

            for tool_call in turn_result.pending_tool_calls:
                if self.is_cancelled:
                    return "cancelled", "Run cancelled by user."

                risk_reason = requires_human_approval(tool_call)
                if risk_reason is not None:
                    # Deterministic UUID via workflow.uuid4() (replay-safe)
                    approval_id = workflow.uuid4()
                    payload = ApprovalRequiredPayload(
                        approval_id=approval_id,
                        step_id=self._current_active_step_id(),
                        tool=tool_call.tool_name,
                        command=tool_call.display_command(),
                        reason=risk_reason,
                    )
                    self.pending_approval = payload
                    self.approval_decision = None
                    self.status = "waiting_for_approval"

                    await self._sync_state(
                        run_id,
                        "waiting_for_approval",
                        pending_approval=payload.model_dump(mode="json"),
                        message=f"Awaiting approval for {tool_call.tool_name}",
                    )
                    await workflow.execute_activity(
                        publish_event_activity,
                        args=[run_id, "approval.required", payload.model_dump(mode="json")],
                        task_queue=AGENT_TASK_QUEUE,
                        start_to_close_timeout=timedelta(seconds=10),
                    )

                    # Bounded durable wait (prevents abandoned approvals from bricking chat forever)
                    try:
                        await workflow.wait_condition(
                            lambda: self.approval_decision is not None or self.is_cancelled,
                            timeout=APPROVAL_TIMEOUT,
                        )
                    except asyncio.TimeoutError:
                        self.pending_approval = None
                        await workflow.execute_activity(
                            publish_event_activity,
                            args=[
                                run_id,
                                "approval.resolved",
                                {"approval_id": str(approval_id), "decision": "timed_out"},
                            ],
                            task_queue=AGENT_TASK_QUEUE,
                            start_to_close_timeout=timedelta(seconds=10),
                        )
                        return "cancelled", "Approval timed out after 24 hours."

                    self.pending_approval = None
                    if self.is_cancelled:
                        return "cancelled", "Run cancelled by user."

                    decision = self.approval_decision
                    self.approval_decision = None
                    decision_label = "approved" if decision["approved"] else "rejected"

                    await workflow.execute_activity(
                        publish_event_activity,
                        args=[
                            run_id,
                            "approval.resolved",
                            {"approval_id": str(approval_id), "decision": decision_label},
                        ],
                        task_queue=AGENT_TASK_QUEUE,
                        start_to_close_timeout=timedelta(seconds=10),
                    )

                    self.status = "executing"
                    await self._sync_state(run_id, "executing", pending_approval=None)

                    if not decision["approved"]:
                        history_ref = await workflow.execute_activity(
                            inject_tool_rejection_activity,
                            args=[
                                chat_id,
                                run_id,
                                history_ref,
                                self.turn_index,
                                tool_call,
                                decision.get("reason") or "Rejected by user.",
                            ],
                            task_queue=AGENT_TASK_QUEUE,
                            start_to_close_timeout=timedelta(seconds=15),
                        )
                        self._history_ref = history_ref
                        self._resolved_tool_call_ids.add(tool_call.tool_call_id)
                        continue

                # Execute sandbox tool activity on dedicated sandbox I/O queue
                history_ref = await workflow.execute_activity(
                    execute_sandbox_tool_activity,
                    args=[chat_id, workspace_id, run_id, self.turn_index, history_ref, sandbox_info, tool_call],
                    task_queue=SANDBOX_TASK_QUEUE,
                    start_to_close_timeout=timedelta(minutes=15),
                    heartbeat_timeout=timedelta(seconds=60),
                    cancellation_type=workflow.ActivityCancellationType.WAIT_CANCELLATION_COMPLETED,
                    retry_policy=tool_retry,
                )
                self._history_ref = history_ref
                self._resolved_tool_call_ids.add(tool_call.tool_call_id)

            self._pending_tool_calls = []
            self._resolved_tool_call_ids.clear()
            self.turn_index += 1

        if not self.is_cancelled and final_summary is None:
            final_summary = (
                f"Execution paused after reaching safety limits "
                f"({self.turn_index} turns, ${self.cumulative_cost_usd:.4f} estimated cost). "
                f"Review generated files or send a follow-up message to continue."
            )
            # Persist to `messages` so the post-run.completed REST refetch keeps it visible in chat
            await workflow.execute_activity(
                append_assistant_message_activity,
                args=[chat_id, run_id, self.turn_index, final_summary],
                task_queue=AGENT_TASK_QUEUE,
                start_to_close_timeout=timedelta(seconds=10),
            )

        return ("cancelled" if self.is_cancelled else "completed"), final_summary

    async def _sync_state(
        self,
        run_id: str,
        status: str,
        message: Optional[str] = None,
        plan: Optional[List[PlanStepDTO]] = None,
        pending_approval: Optional[dict] = None,
        iteration_count: Optional[int] = None,
    ) -> None:
        await workflow.execute_activity(
            update_run_state_activity,
            args=[
                RunStateUpdate(
                    run_id=run_id,
                    status=status,
                    plan=plan,
                    pending_approval=pending_approval,
                    clear_pending_approval=(pending_approval is None and status == "executing"),
                    iteration_count=iteration_count,
                    total_prompt_tokens=self.cumulative_prompt_tokens,
                    total_completion_tokens=self.cumulative_completion_tokens,
                    total_cost_usd=self.cumulative_cost_usd,
                )
            ],
            task_queue=AGENT_TASK_QUEUE,
            start_to_close_timeout=timedelta(seconds=10),
        )
        if message:
            await workflow.execute_activity(
                publish_event_activity,
                args=[run_id, "agent.status", {"status": status, "message": message}],
                task_queue=AGENT_TASK_QUEUE,
                start_to_close_timeout=timedelta(seconds=10),
            )

    def _current_active_step_id(self) -> Optional[int]:
        for step in self.plan:
            if step.status == "executing":
                return step.id
        return None

    # --- Signals for User Interaction & Native asyncio Cancellation ---

    @workflow.signal
    def approve_action(self, approval_id: str, message: Optional[str] = None) -> None:
        if self.pending_approval and str(self.pending_approval.approval_id) == approval_id:
            self.approval_decision = {"approved": True, "reason": message}

    @workflow.signal
    def reject_action(self, approval_id: str, message: Optional[str] = None) -> None:
        if self.pending_approval and str(self.pending_approval.approval_id) == approval_id:
            self.approval_decision = {"approved": False, "reason": message}

    @workflow.signal
    def cancel_run(self) -> None:
        """Cancels the active asyncio task, propagating cancellation to any running activity."""
        self.is_cancelled = True
        if self._active_task is not None and not self._active_task.done():
            self._active_task.cancel()

    @workflow.signal
    def user_message(self, message: str) -> None:
        """Live guidance injected alongside DeferredToolResults on the next LLM turn."""
        self.user_message_queue.append(message)

    @workflow.query
    def get_status(self) -> dict:
        return {
            "status": self.status,
            "turn_index": self.turn_index,
            "cumulative_cost_usd": str(self.cumulative_cost_usd),
            "pending_approval": self.pending_approval.model_dump(mode="json") if self.pending_approval else None,
            "is_cancelled": self.is_cancelled,
        }


@workflow.defn
class ChatTeardownWorkflow:
    """
    Durable deletion workflow ensuring cloud sandboxes and S3/volume storage are
    fully destroyed BEFORE deleting the PostgreSQL chats row.
    """

    @workflow.run
    async def run(self, payload: ChatTeardownInput) -> None:
        retry = RetryPolicy(initial_interval=timedelta(seconds=2), maximum_attempts=5)

        if payload.active_workflow_id:
            # Gracefully signal cancel_run and wait 15-30s before falling back to terminate()
            # so in-flight sandbox provisioning activities unwind cleanly.
            await workflow.execute_activity(
                terminate_active_run_activity,
                args=[payload.active_workflow_id],
                task_queue=AGENT_TASK_QUEUE,
                start_to_close_timeout=timedelta(seconds=60),
                retry_policy=retry,
            )

        # Re-reads latest sandbox_id & storage_ref directly from PostgreSQL to avoid stale args
        await workflow.execute_activity(
            destroy_chat_workspace_activity,
            args=[payload.chat_id, payload.workspace_id],
            task_queue=SANDBOX_TASK_QUEUE,
            start_to_close_timeout=timedelta(minutes=5),
            retry_policy=retry,
        )

        # Final step: DELETE FROM chats (cascades cleanly after cloud teardown succeeds)
        await workflow.execute_activity(
            delete_chat_record_activity,
            args=[payload.chat_id],
            task_queue=AGENT_TASK_QUEUE,
            start_to_close_timeout=timedelta(seconds=15),
            retry_policy=retry,
        )
```

---

## 5. Temporal Activities Implementation

Activities execute all non-deterministic operations: LLM turns (with attempt-aware streaming via `run_stream_events`), PostgreSQL idempotent state updates, sandbox provisioning with teardown guards, and cancellable sandbox tools returning a unified `SandboxToolResult` envelope.

```python
"""
spark/workflows/activities.py
Discrete Temporal Activities for LLM turns, idempotent state sync,
cancellable sandbox tools, history reconciliation, and safe chat teardown.
"""

import asyncio
import json
import time
from pydantic_ai import DeferredToolRequests
from temporalio import activity
from temporalio.exceptions import ApplicationError
from spark.agent.dependencies import SparkAgentDeps
from spark.agent.pydantic_agent import create_spark_agent, stream_agent_turn
from spark.core.pricing import estimate_cost_usd
from spark.core.temporal import get_temporal_client
from spark.models.workflow_schemas import (
    LLMTurnResult,
    RunStateUpdate,
    SandboxInfo,
    SandboxToolResult,
    ToolCallRequest,
)
from spark.services.history_store import HistoryStore
from spark.services.redis_streaming import RedisStreamPublisher
from spark.services.sandbox_manager import SandboxInfrastructureError, SandboxManager


@activity.defn
async def initialize_sandbox_activity(
    chat_id: str,
    workspace_id: str,
    run_id: str,
) -> SandboxInfo:
    """
    Provisions or resumes the chat's 1:1 sandbox and hydrates /workspace.
    Re-checks `workspaces.status == 'deleting'` right before saving `sandbox_id`
    to PostgreSQL so a concurrent ChatTeardownWorkflow never leaves an orphaned microVM.
    """
    store = HistoryStore()
    sandbox = await SandboxManager.provision_or_resume_sandbox(
        chat_id=chat_id,
        workspace_id=workspace_id,
    )

    # Guard against ChatTeardownWorkflow racing with an in-flight VM boot
    saved = await store.save_sandbox_id_if_not_deleting(
        workspace_id=workspace_id,
        sandbox_id=sandbox.sandbox_id,
    )
    if not saved:
        await SandboxManager.destroy_sandbox(sandbox.sandbox_id)
        raise ApplicationError(
            f"Workspace {workspace_id} entered deleting state during sandbox provisioning.",
            type="WorkspaceDeletingError",
            non_retryable=True,
        )

    return SandboxInfo(sandbox_id=sandbox.sandbox_id, workspace_id=workspace_id)


@activity.defn
async def run_llm_turn_activity(
    run_id: str,
    chat_id: str,
    workspace_id: str,
    user_id: str,
    model_name: str,
    history_ref: str,
    turn_index: int,
    initial_prompt: str | None,
    live_user_messages: list[str] | None = None,
) -> LLMTurnResult:
    """
    Executes ONE LLM inference turn via stateless Pydantic AI agent + ExternalToolset.
    - `HistoryStore.load(history_ref)` loads the overwriteable `chat_agent_state`
      checkpoint (or versioned S3 object) and defensively reconciles any dangling
      ToolCallParts (e.g. from a prior hard terminate) before inference.
    - Passes live_user_messages as the turn prompt alongside deferred_results so
      Pydantic AI orders ToolReturnParts BEFORE the UserPromptPart (avoiding 400 errors).
    - Emits assistant.turn_started, assistant.delta (with turn_index & attempt), and
      assistant.turn_completed via `agent.run_stream_events(...)` so retries never
      corrupt UI draft text and DeferredToolRequests turns stream cleanly.
    """
    attempt = activity.info().attempt
    publisher = RedisStreamPublisher.shared()
    history_store = HistoryStore()
    message_history, deferred_results = await history_store.load(
        history_ref,
        reconcile_dangling_calls=(turn_index == 0),
    )

    combined_prompt = initial_prompt
    if live_user_messages:
        guidance_text = "\n\n".join(live_user_messages)
        combined_prompt = f"{initial_prompt}\n\n{guidance_text}" if initial_prompt else guidance_text
        # Idempotent on (run_id, turn_index, role, seq) — safe across all retry attempts
        await history_store.append_ui_messages(
            chat_id=chat_id,
            run_id=run_id,
            turn_index=turn_index,
            role="user",
            texts=live_user_messages,
        )

    agent = create_spark_agent(model_name=model_name)
    deps = SparkAgentDeps(
        run_id=run_id,
        chat_id=chat_id,
        workspace_id=workspace_id,
        user_id=user_id,
        publisher=publisher,
        turn_index=turn_index,
        attempt=attempt,
    )

    output, all_messages, usage = await stream_agent_turn(
        agent=agent,
        prompt=combined_prompt,
        deps=deps,
        message_history=message_history,
        deferred_results=deferred_results,
    )

    pending_calls: list[ToolCallRequest] = []
    final_text: str | None = None
    if isinstance(output, DeferredToolRequests):
        pending_calls = [
            ToolCallRequest(
                tool_call_id=c.tool_call_id,
                tool_name=c.tool_name,
                args=c.args_as_dict(),
            )
            for c in output.calls
        ]
    else:
        final_text = str(output)
        if final_text:
            # Idempotent upsert on (run_id, turn_index, 'assistant', 0) so retries never drop or duplicate UI text
            await history_store.append_ui_messages(
                chat_id=chat_id,
                run_id=run_id,
                turn_index=turn_index,
                role="assistant",
                texts=[final_text],
            )

    # Atomically overwrites chat_agent_state.messages_json AND resets deferred_results_json = '{}'
    # in the same transaction so consumed tool results are never re-passed on subsequent turns.
    new_history_ref = await history_store.save_agent_state(
        chat_id=chat_id,
        run_id=run_id,
        messages=all_messages,
        clear_deferred_results=True,
    )
    return LLMTurnResult(
        history_ref=new_history_ref,
        pending_tool_calls=pending_calls,
        final_text=final_text,
        updated_plan=deps.updated_plan,
        prompt_tokens=usage.input_tokens or 0,
        completion_tokens=usage.output_tokens or 0,
        turn_cost_usd=estimate_cost_usd(model_name, usage),
    )


@activity.defn
async def execute_sandbox_tool_activity(
    chat_id: str,
    workspace_id: str,
    run_id: str,
    turn_index: int,
    history_ref: str,
    sandbox_info: SandboxInfo,
    tool_call: ToolCallRequest,
) -> str:
    """
    Executes ONE sandbox tool call uniformly on spark-sandbox-io-queue.
    - `SandboxManager.get_or_resume_sandbox()` checks PostgreSQL's current
      `workspaces.sandbox_id` FIRST before trusting `hint_sandbox_id`, since
      `sandbox_info` in `_execute_run_loop` is never refreshed after a >15m HITL pause.
    - Returns SandboxToolResult uniformly for shell, file, and search tools.
    - Infrastructure failures raise for Temporal retry; recoverable tool errors (non-zero exit,
      timeout, path traversal, edit mismatch) return structured error results for LLM self-correction.
    - Syncs created/modified/deleted manifest deltas to PostgreSQL and emits one batched
      `workspace.artifacts_synced` SSE event.
    """
    info = activity.info()
    redis = RedisStreamPublisher.shared_cmd_redis()
    idempotency_key = f"idempotency:{run_id}:{turn_index}:{tool_call.tool_call_id}"

    if info.attempt > 1:
        cached = await redis.get(idempotency_key)
        if cached:
            return json.loads(cached)["history_ref"]

    # Always checks PostgreSQL's current workspaces.sandbox_id before falling back to hint_sandbox_id
    sandbox = await SandboxManager.get_or_resume_sandbox(
        chat_id=chat_id,
        workspace_id=workspace_id,
        hint_sandbox_id=sandbox_info.sandbox_id,
    )
    publisher = RedisStreamPublisher.shared()
    exec_handle = None

    await publisher.publish(
        run_id=run_id,
        event_type="tool.started",
        payload={"tool": tool_call.tool_name, "summary": tool_call.summary()},
    )

    async def heartbeat_loop():
        while True:
            activity.heartbeat(f"Running {tool_call.tool_name} ({tool_call.tool_call_id})")
            await asyncio.sleep(15)

    heartbeat_task = asyncio.create_task(heartbeat_loop())

    started_at = time.monotonic()
    try:
        try:
            exec_handle = await sandbox.start_tool(
                tool_call=tool_call,
                run_id=run_id,
                turn_index=turn_index,
            )
            tool_result: SandboxToolResult = await sandbox.wait_tool(exec_handle)
        except SandboxInfrastructureError:
            # Transient infra/RPC failure -> raise so Temporal retries cleanly
            raise
        except Exception as tool_err:
            # Recoverable agent/tool error -> feed structured error back to LLM
            tool_result = SandboxToolResult(
                output={"error": str(tool_err)},
                exit_code=None,
                is_error=True,
                error_message=str(tool_err),
            )

        duration_ms = int((time.monotonic() - started_at) * 1000)
        exec_status = (
            "timed_out"
            if tool_result.is_error and tool_result.error_message and "timed out" in tool_result.error_message.lower()
            else "error"
            if tool_result.is_error
            else "success"
        )

        # Uniformly sync changed artifacts (upsert created/modified, delete removed) & emit one batched SSE event
        if tool_result.artifacts_changed:
            await HistoryStore().sync_artifacts(
                workspace_id=workspace_id,
                run_id=run_id,
                deltas=tool_result.artifacts_changed,
            )
            capped = tool_result.artifacts_changed[:50]
            overflow = max(0, len(tool_result.artifacts_changed) - 50)
            await publisher.publish(
                run_id=run_id,
                event_type="workspace.artifacts_synced",
                payload={
                    "created": [d.path for d in capped if d.action == "created"],
                    "modified": [d.path for d in capped if d.action == "modified"],
                    "deleted": [d.path for d in capped if d.action == "deleted"],
                    "overflow_count": overflow,
                },
            )

        # Persists both DeferredToolResults.calls[tool_call_id] and the `tool_executions` audit row
        # (idempotent upsert on UNIQUE (run_id, turn_index, tool_call_id) with measured duration_ms).
        new_history_ref = await HistoryStore().append_deferred_result(
            history_ref=history_ref,
            chat_id=chat_id,
            run_id=run_id,
            turn_index=turn_index,
            tool_call=tool_call,
            result=tool_result,
            exec_status=exec_status,
            duration_ms=duration_ms,
        )
        await redis.set(idempotency_key, json.dumps({"history_ref": new_history_ref}), ex=86400)

        await publisher.publish(
            run_id=run_id,
            event_type="tool.completed",
            payload={
                "tool": tool_call.tool_name,
                "exit_code": tool_result.exit_code,
                "is_error": tool_result.is_error,
            },
        )
        return new_history_ref

    except asyncio.CancelledError:
        if exec_handle is not None:
            await sandbox.kill_process(exec_handle)
        raise
    finally:
        heartbeat_task.cancel()


@activity.defn
async def inject_tool_rejection_activity(
    chat_id: str,
    run_id: str,
    history_ref: str,
    turn_index: int,
    tool_call: ToolCallRequest,
    reason: str,
) -> str:
    """
    Records a user HITL rejection in `DeferredToolResults.calls[tool_call_id]`
    using a structured payload (or `ModelRetry(reason)`). Tools declared via
    `ExternalToolset` (`kind="external"`) resolve under `.calls`, not `.approvals`,
    so `ToolDenied` (which belongs to `DeferredToolResults.approvals`) is not used.
    """
    return await HistoryStore().append_deferred_result(
        history_ref=history_ref,
        chat_id=chat_id,
        run_id=run_id,
        turn_index=turn_index,
        tool_call=tool_call,
        result={"status": "rejected_by_user", "reason": reason},
        exec_status="rejected",
        duration_ms=0,
    )


@activity.defn
async def reconcile_unresolved_tool_calls_activity(
    chat_id: str,
    run_id: str,
    history_ref: str,
    turn_index: int,
    unresolved_calls: list[ToolCallRequest],
    reason: str,
) -> str:
    """
    Appends synthetic 'Cancelled before execution' ToolReturnParts into `chat_agent_state`
    for any unresolved `tool_call_id`s left behind by mid-tool-loop cancellation or
    24h approval timeout so subsequent runs in this chat remain LLM-protocol valid.
    """
    return await HistoryStore().reconcile_unresolved_tool_calls(
        history_ref=history_ref,
        chat_id=chat_id,
        run_id=run_id,
        turn_index=turn_index,
        unresolved_calls=unresolved_calls,
        reason=reason,
    )


@activity.defn
async def update_run_state_activity(update: RunStateUpdate) -> None:
    """
    Idempotently writes absolute cumulative usage totals, status, plan, and
    pending_approval to PostgreSQL (safe under Temporal activity retries).
    """
    await HistoryStore().apply_run_state_update(update)


@activity.defn
async def append_assistant_message_activity(
    chat_id: str,
    run_id: str,
    turn_index: int,
    content: str,
) -> None:
    """
    Idempotently persists a synthetic assistant message (such as a safety-limit
    pause notice) into `messages` using UNIQUE (run_id, turn_index, role, seq).
    """
    await HistoryStore().append_ui_messages(
        chat_id=chat_id,
        run_id=run_id,
        turn_index=turn_index,
        role="assistant",
        texts=[content],
    )


@activity.defn
async def terminate_active_run_activity(active_workflow_id: str) -> None:
    """
    Gracefully stops an active AgentWorkflow during chat teardown:
    signals `cancel_run` (or calls `handle.cancel()`) and waits up to 20s for
    in-flight activities to unwind before falling back to `terminate()`.
    Note: Production workers may inject the Temporal `Client` (along with DB/Redis
    clients) via a `SparkActivities` class instance registered on `Worker(...)`,
    or retrieve the shared app-level client via `get_temporal_client()`.
    """
    client = await get_temporal_client()
    handle = client.get_workflow_handle(active_workflow_id)
    try:
        await handle.signal("cancel_run")
        await asyncio.wait_for(handle.result(), timeout=20.0)
    except asyncio.TimeoutError:
        await handle.terminate(reason="Chat teardown fallback after graceful cancel timeout.")
    except Exception:
        # Workflow already completed, cancelled, or not found
        pass


@activity.defn
async def destroy_chat_workspace_activity(chat_id: str, workspace_id: str) -> None:
    """
    Re-reads the authoritative sandbox_id and storage_ref from PostgreSQL inside
    the teardown activity (in case a run provisioned a VM right before deletion),
    then destroys the microVM, S3 snapshots/volumes, and Redis streams.
    """
    ws = await HistoryStore().get_workspace_for_teardown(workspace_id)
    if ws and ws.sandbox_id:
        await SandboxManager.destroy_sandbox(ws.sandbox_id)
    if ws and ws.storage_ref:
        await SandboxManager.delete_persistent_storage(workspace_id, ws.storage_ref)
```

---

## 6. Activity Timeouts, Sequential Runs & Idempotency Safeguards

### Single-Run-Per-Chat Guarantee
Because each chat owns a `1:1` dedicated workspace and processes at most one active `AgentWorkflow` at a time (enforced via `SELECT ... FOR UPDATE` on `chats` plus PostgreSQL partial unique index `idx_one_active_run_per_chat`), Temporal never executes concurrent workflows against the same workspace.

### Timeout Configuration Matrix

| Activity Type | Queue | Start-to-Close | Heartbeat Timeout |
| :--- | :--- | :--- | :--- |
| `run_llm_turn_activity` | `spark-agent-queue` | 3 minutes | N/A |
| `execute_sandbox_tool_activity` | `spark-sandbox-io-queue` | 15 minutes | 60 seconds |
| `update_run_state_activity` | `spark-agent-queue` | 10 seconds | N/A |
| `reconcile_unresolved_tool_calls_activity` | `spark-agent-queue` | 15 seconds | N/A |
| `terminate_active_run_activity` | `spark-agent-queue` | 60 seconds | N/A |
| `initialize_sandbox_activity` | `spark-sandbox-io-queue` | 3 minutes | N/A |
| `destroy_chat_workspace_activity` | `spark-sandbox-io-queue` | 5 minutes | N/A |

### Per-Invocation Idempotency Keys (Retries Only)
In iterative coding loops, the agent frequently invokes the exact same command with identical arguments across turns (e.g., `execute_command("pytest")` fails $\rightarrow$ agent fixes code $\rightarrow$ `execute_command("pytest")` runs again).

Spark enforces two strict rules:
1. **Deterministic Tool-Call Identity:** Every idempotency key uses the unique invocation identity:
   $$\text{IdempotencyKey} = \text{f"idempotency:\{run\_id\}:\{turn\_index\}:\{tool\_call\_id\}"}$$
2. **Retry-Attempt Guard (`attempt > 1`):** The cache is **only consulted when `activity.info().attempt > 1`**. Fresh tool calls on new turns always have a new `(turn_index, tool_call_id)` and `attempt == 1`, guaranteeing they always execute fresh.

---

## 7. Chat Deletion & Cascading Teardown Ordering

Deleting a chat follows a strict **Lock & Mark $\rightarrow$ Graceful Teardown $\rightarrow$ Delete** sequence:
1. `DELETE /api/chats/{chat_id}` opens a transaction with `SELECT ... FROM chats WHERE id = :chat_id AND user_id = :user_id FOR UPDATE`, atomically sets `chats.status = 'deleting'` and `workspaces.status = 'deleting'`, and starts `ChatTeardownWorkflow`.
2. `ChatTeardownWorkflow` signals `cancel_run` on any active `AgentWorkflow` and waits 15–30s before falling back to `terminate()`, while `initialize_sandbox_activity` independently re-checks `workspaces.status == 'deleting'` before saving `sandbox_id` (destroying any newly booted VM immediately if `deleting`). `destroy_chat_workspace_activity` then re-reads authoritative `sandbox_id`/`storage_ref` from PostgreSQL (destroying microVM + S3/volume storage + Redis streams), and finally `delete_chat_record_activity` executes `DELETE FROM chats WHERE id = :chat_id`.

---

## 8. Worker Fleet & Two-Queue Isolation

```
┌────────────────────────────────────────────────────────────────────────────┐
│                        TWO-QUEUE WORKER DEPLOYMENT                         │
├───────────────────────────┬────────────────────────────────────────────────┤
│ Queue Name                │ Registered Workflows & Activities              │
├───────────────────────────┼────────────────────────────────────────────────┤
│ spark-agent-queue         │ • Workflows: AgentWorkflow, ChatTeardownWorkflow│
│                           │ • Activities: run_llm_turn_activity,           │
│                           │   update_run_state_activity,                   │
│                           │   inject_tool_rejection_activity,              │
│                           │   reconcile_unresolved_tool_calls_activity,    │
│                           │   append_assistant_message_activity,           │
│                           │   publish_event_activity,                      │
│                           │   terminate_active_run_activity,               │
│                           │   delete_chat_record_activity                  │
├───────────────────────────┼────────────────────────────────────────────────┤
│ spark-sandbox-io-queue    │ • Activities: initialize_sandbox_activity,     │
│                           │   execute_sandbox_tool_activity,               │
│                           │   snapshot_workspace_activity,                 │
│                           │   destroy_chat_workspace_activity              │
└───────────────────────────┴────────────────────────────────────────────────┘
```
