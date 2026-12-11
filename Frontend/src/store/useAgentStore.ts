import { create } from "zustand";
import { PlanStepDTO } from "../types/events";
import {
  ActiveTurnDraft,
  PendingApproval,
  RunStatus,
  RunStatusResponse,
  ToolActivityCard,
} from "../types/chat";

export interface ArtifactsSyncNotice {
  created: string[];
  modified: string[];
  deleted: string[];
  overflowCount: number;
  timestamp: string;
}

interface AgentStoreState {
  activeRunId: string | null;
  runStatus: RunStatus;
  statusMessage: string;
  activeTurnMap: Record<number, ActiveTurnDraft>;
  planSteps: PlanStepDTO[];
  planRevision: number;
  toolCards: ToolActivityCard[];
  pendingApproval: PendingApproval | null;
  artifactsRevision: number;
  lastSyncedArtifacts: ArtifactsSyncNotice | null;
  lastError: string | null;
  runTelemetry: {
    modelName: string | null;
    iterationCount: number;
    promptTokens: number;
    completionTokens: number;
    estimatedCostUsd: string | number;
  };

  setActiveRun: (runId: string | null, status?: RunStatus) => void;
  setRunStatus: (status: RunStatus, message?: string) => void;
  updateStatus: (status: string, message: string) => void;
  startOrReplaceTurn: (turnIndex: number, attempt: number) => void;
  appendTurnDelta: (turnIndex: number, attempt: number, text: string) => void;
  completeTurn: (turnIndex: number, attempt: number) => void;
  resetActiveTurnMap: (expectedRunId?: string) => void;
  setPlan: (steps: PlanStepDTO[], revision?: number) => void;
  addToolStarted: (
    tool: string,
    summary: string,
    timestamp: string,
    toolCallId?: string
  ) => void;
  completeTool: (
    tool: string,
    exitCode: number | null,
    isError: boolean,
    timestamp: string,
    summary?: string,
    durationMs?: number,
    toolCallId?: string
  ) => void;
  notifyArtifactsSynced: (
    created: string[],
    modified: string[],
    deleted: string[],
    overflowCount: number
  ) => void;
  setApprovalRequired: (approval: PendingApproval) => void;
  clearApprovalRequired: (approvalId?: string) => void;
  setLastError: (error: string | null) => void;
  hydrateFromRunStatus: (run: RunStatusResponse) => void;
  resetForChatSwitch: () => void;
}

const VALID_RUN_STATUSES = new Set<RunStatus>([
  "idle",
  "queued",
  "initializing",
  "executing",
  "waiting_for_approval",
  "completed",
  "failed",
  "cancelled",
]);

function normalizeRunStatus(status: string): RunStatus {
  return VALID_RUN_STATUSES.has(status as RunStatus)
    ? (status as RunStatus)
    : "executing";
}

export const useAgentStore = create<AgentStoreState>((set) => ({
  activeRunId: null,
  runStatus: "idle",
  statusMessage: "",
  activeTurnMap: {},
  planSteps: [],
  planRevision: 0,
  toolCards: [],
  pendingApproval: null,
  artifactsRevision: 0,
  lastSyncedArtifacts: null,
  lastError: null,
  runTelemetry: {
    modelName: null,
    iterationCount: 0,
    promptTokens: 0,
    completionTokens: 0,
    estimatedCostUsd: "0.0",
  },

  setActiveRun: (runId, status = "queued") =>
    set({
      activeRunId: runId,
      runStatus: runId ? status : "idle",
      statusMessage: runId ? "Run queued" : "",
      activeTurnMap: {},
      lastError: null,
      toolCards: [],
      pendingApproval: null,
    }),

  setRunStatus: (status, message) =>
    set((state) => ({
      runStatus: status,
      statusMessage: message ?? state.statusMessage,
    })),

  updateStatus: (status, message) =>
    set({
      runStatus: normalizeRunStatus(status),
      statusMessage: message,
    }),

  startOrReplaceTurn: (turnIndex, attempt) =>
    set((state) => {
      const existing = state.activeTurnMap[turnIndex];
      if (existing && existing.attempt > attempt) {
        return state;
      }
      return {
        activeTurnMap: {
          ...state.activeTurnMap,
          [turnIndex]: {
            turnIndex,
            attempt,
            text: "",
            completed: false,
          },
        },
      };
    }),

  appendTurnDelta: (turnIndex, attempt, text) =>
    set((state) => {
      const existing = state.activeTurnMap[turnIndex];
      if (existing && attempt < existing.attempt) {
        // Ignore stale deltas from an older retry attempt
        return state;
      }
      const nextText =
        existing && existing.attempt === attempt ? existing.text + text : text;
      return {
        activeTurnMap: {
          ...state.activeTurnMap,
          [turnIndex]: {
            turnIndex,
            attempt,
            text: nextText,
            completed: existing?.attempt === attempt ? existing.completed : false,
          },
        },
      };
    }),

  completeTurn: (turnIndex, attempt) =>
    set((state) => {
      const existing = state.activeTurnMap[turnIndex];
      if (existing && attempt < existing.attempt) {
        return state;
      }
      return {
        activeTurnMap: {
          ...state.activeTurnMap,
          [turnIndex]: {
            turnIndex,
            attempt,
            text: existing?.attempt === attempt ? existing.text : "",
            completed: true,
          },
        },
      };
    }),

  resetActiveTurnMap: (expectedRunId) =>
    set((state) => {
      // Guard against wiping a newly-selected chat's live draft map after switching chats
      if (expectedRunId !== undefined && state.activeRunId !== expectedRunId) {
        return state;
      }
      if (Object.keys(state.activeTurnMap).length === 0) {
        return state;
      }
      return { activeTurnMap: {} };
    }),

  setPlan: (steps, revision) =>
    set((state) => ({
      planSteps: steps,
      planRevision: revision ?? state.planRevision + 1,
    })),

  addToolStarted: (tool, summary, timestamp, toolCallId) =>
    set((state) => {
      const id =
        toolCallId || `${tool}-${timestamp}-${state.toolCards.length + 1}`;
      return {
        runStatus: "executing",
        statusMessage: `Running ${tool}: ${summary}`,
        toolCards: [
          ...state.toolCards,
          {
            id,
            tool,
            summary,
            status: "running",
            exitCode: null,
            startedAt: timestamp,
          },
        ],
      };
    }),

  completeTool: (tool, exitCode, isError, timestamp, summary, durationMs, toolCallId) =>
    set((state) => {
      const idx = [...state.toolCards].reverse().findIndex((card) => {
        if (toolCallId && card.id === toolCallId) return true;
        return card.tool === tool && card.status === "running";
      });

      if (idx === -1) {
        const id =
          toolCallId || `${tool}-${timestamp}-${state.toolCards.length + 1}`;
        return {
          toolCards: [
            ...state.toolCards,
            {
              id,
              tool,
              summary: summary || `${tool} ${isError ? "failed" : "completed"}`,
              status: isError ? "error" : "completed",
              exitCode,
              startedAt: timestamp,
              completedAt: timestamp,
              durationMs,
            },
          ],
        };
      }

      const targetIndex = state.toolCards.length - 1 - idx;
      const updated = [...state.toolCards];
      const existing = updated[targetIndex];
      updated[targetIndex] = {
        ...existing,
        summary: summary || existing.summary,
        status: isError ? "error" : "completed",
        exitCode,
        completedAt: timestamp,
        durationMs,
      };
      return { toolCards: updated };
    }),

  notifyArtifactsSynced: (created, modified, deleted, overflowCount) =>
    set((state) => ({
      artifactsRevision: state.artifactsRevision + 1,
      lastSyncedArtifacts: {
        created,
        modified,
        deleted,
        overflowCount,
        timestamp: new Date().toISOString(),
      },
    })),

  setApprovalRequired: (approval) =>
    set({
      pendingApproval: approval,
      runStatus: "waiting_for_approval",
      statusMessage: `Approval required for ${approval.tool}`,
    }),

  clearApprovalRequired: (approvalId) =>
    set((state) => {
      if (
        approvalId &&
        state.pendingApproval &&
        state.pendingApproval.approvalId !== approvalId
      ) {
        return state;
      }
      return { pendingApproval: null };
    }),

  setLastError: (error) => set({ lastError: error }),

  hydrateFromRunStatus: (run) =>
    set({
      activeRunId: run.run_id,
      runStatus: normalizeRunStatus(run.status),
      planSteps: run.plan ?? [],
      pendingApproval: run.pending_approval
        ? {
            approvalId: run.pending_approval.approval_id,
            stepId: run.pending_approval.step_id,
            tool: run.pending_approval.tool,
            command: run.pending_approval.command,
            reason: run.pending_approval.reason,
          }
        : null,
      runTelemetry: {
        modelName: run.model_name,
        iterationCount: run.iteration_count,
        promptTokens: run.prompt_tokens,
        completionTokens: run.completion_tokens,
        estimatedCostUsd: run.estimated_cost_usd,
      },
    }),

  resetForChatSwitch: () =>
    set({
      activeRunId: null,
      runStatus: "idle",
      statusMessage: "",
      activeTurnMap: {},
      planSteps: [],
      planRevision: 0,
      toolCards: [],
      pendingApproval: null,
      lastSyncedArtifacts: null,
      lastError: null,
      runTelemetry: {
        modelName: null,
        iterationCount: 0,
        promptTokens: 0,
        completionTokens: 0,
        estimatedCostUsd: "0.0",
      },
    }),
}));
