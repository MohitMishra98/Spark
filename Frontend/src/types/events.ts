export type SparkEventType =
  | "run.queued"
  | "run.started"
  | "agent.status"
  | "agent.plan"
  | "assistant.turn_started"
  | "assistant.delta"
  | "assistant.turn_completed"
  | "tool.started"
  | "tool.completed"
  | "workspace.artifacts_synced"
  | "approval.required"
  | "approval.resolved"
  | "run.completed"
  | "run.failed"
  | "run.cancelled";

export type PlanStepStatus = "pending" | "executing" | "completed" | "failed";

export interface PlanStepDTO {
  id: number;
  description: string;
  status: PlanStepStatus;
}

export interface ApprovalRequiredPayload {
  approval_id: string;
  step_id: number | null;
  tool: string;
  command: string;
  reason: string;
}

export interface ApprovalResolvedPayload {
  approval_id: string;
  decision: "approved" | "rejected" | "timed_out" | "cancelled";
}

export interface RunQueuedPayload {
  queued_at: string;
}

export interface RunStartedPayload {
  started_at: string;
  worker_id: string;
}

export interface AgentStatusPayload {
  status: string;
  message: string;
}

export interface AgentPlanPayload {
  steps: PlanStepDTO[];
  revision: number;
}

export interface AssistantTurnPayload {
  turn_index: number;
  attempt: number;
}

export interface AssistantDeltaPayload {
  turn_index: number;
  attempt: number;
  text: string;
}

export interface ToolStartedPayload {
  tool: string;
  summary: string;
  tool_call_id?: string;
  turn_index?: number;
}

export interface ToolCompletedPayload {
  tool: string;
  exit_code: number | null;
  is_error: boolean;
  summary?: string;
  duration_ms?: number;
  tool_call_id?: string;
  turn_index?: number;
}

export interface WorkspaceArtifactsSyncedPayload {
  created: string[];
  modified: string[];
  deleted: string[];
  overflow_count: number;
}

export interface RunCompletedPayload {
  summary: string;
}

export interface RunFailedPayload {
  error: string;
}

export interface RunCancelledPayload {
  reason: string;
}

export interface SparkEventBase<TType extends SparkEventType, TPayload> {
  id: string;
  run_id: string;
  type: TType;
  timestamp: string;
  payload: TPayload;
}

export type SparkEvent =
  | SparkEventBase<"run.queued", RunQueuedPayload>
  | SparkEventBase<"run.started", RunStartedPayload>
  | SparkEventBase<"agent.status", AgentStatusPayload>
  | SparkEventBase<"agent.plan", AgentPlanPayload>
  | SparkEventBase<"assistant.turn_started", AssistantTurnPayload>
  | SparkEventBase<"assistant.delta", AssistantDeltaPayload>
  | SparkEventBase<"assistant.turn_completed", AssistantTurnPayload>
  | SparkEventBase<"tool.started", ToolStartedPayload>
  | SparkEventBase<"tool.completed", ToolCompletedPayload>
  | SparkEventBase<"workspace.artifacts_synced", WorkspaceArtifactsSyncedPayload>
  | SparkEventBase<"approval.required", ApprovalRequiredPayload>
  | SparkEventBase<"approval.resolved", ApprovalResolvedPayload>
  | SparkEventBase<"run.completed", RunCompletedPayload>
  | SparkEventBase<"run.failed", RunFailedPayload>
  | SparkEventBase<"run.cancelled", RunCancelledPayload>;
