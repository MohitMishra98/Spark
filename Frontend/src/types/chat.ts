import { ApprovalRequiredPayload, PlanStepDTO } from "./events";

export type RunStatus =
  | "idle"
  | "queued"
  | "initializing"
  | "executing"
  | "waiting_for_approval"
  | "completed"
  | "failed"
  | "cancelled";

export function isTerminalRunStatus(status: string | null | undefined): boolean {
  return status === "completed" || status === "failed" || status === "cancelled";
}

export function isActiveRunStatus(status: string | null | undefined): boolean {
  return Boolean(status && status !== "idle" && !isTerminalRunStatus(status));
}

export interface ChatMessage {
  id: string;
  chat_id: string;
  run_id: string | null;
  turn_index: number | null;
  seq: number;
  role: "user" | "assistant" | "system";
  content: string;
  metadata?: Record<string, unknown>;
  created_at: string;
}

export interface ChatSummary {
  id: string;
  title: string;
  status?: string;
  workspace_id: string;
  workspace_status: string;
  active_run_id: string | null;
  created_at: string;
  updated_at: string;
}

export interface ChatDetail extends ChatSummary {
  messages: ChatMessage[];
  active_run?: RunStatusResponse | null;
}

export interface FileNode {
  name: string;
  path: string;
  type: "file" | "directory";
  size?: number;
  mime_type?: string | null;
  children?: FileNode[];
}

export interface ArtifactItem {
  id: string;
  run_id: string | null;
  workspace_id: string;
  file_path: string;
  file_size_bytes: number;
  mime_type: string | null;
  storage_url: string | null;
  created_at: string;
  updated_at: string;
}

export interface OpenFileTab {
  path: string;
  name: string;
  content: string;
  savedContent: string;
  mimeType?: string | null;
  encoding?: string;
  isLoading: boolean;
  isSaving: boolean;
  isDeleted?: boolean;
  error?: string | null;
}

export interface ActiveTurnDraft {
  turnIndex: number;
  attempt: number;
  text: string;
  completed: boolean;
}

export interface ToolActivityCard {
  id: string;
  tool: string;
  summary: string;
  status: "running" | "completed" | "error";
  exitCode: number | null;
  startedAt: string;
  completedAt?: string;
  durationMs?: number;
}

export interface PendingApproval {
  approvalId: string;
  stepId: number | null;
  tool: string;
  command: string;
  reason: string;
}

export interface RunStatusResponse {
  run_id: string;
  chat_id: string;
  status: RunStatus;
  model_name: string;
  prompt: string;
  plan: PlanStepDTO[];
  pending_approval: ApprovalRequiredPayload | null;
  iteration_count: number;
  prompt_tokens: number;
  completion_tokens: number;
  estimated_cost_usd: number | string;
  summary: string | null;
  created_at: string;
  finished_at: string | null;
}
