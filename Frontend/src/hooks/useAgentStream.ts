/**
 * Frontend/src/hooks/useAgentStream.ts
 * Production-grade SSE consumer with stable [runId] effect deps, Redis Stream ID guard,
 * WHATWG data: parsing, turn/attempt-aware deduplication, atomic post-refetch cleanup,
 * approval.resolved handling, and exponential backoff + jitter.
 */

import { useEffect, useRef, useState } from "react";
import { SparkEvent } from "../types/events";
import { useAgentStore } from "../store/useAgentStore";
import { getAccessToken, refreshAccessToken } from "../services/auth";

export interface UseAgentStreamOptions {
  runId: string | null;
  /** Refetches persisted chat messages; resolves once state has committed. */
  onCompleted?: () => Promise<void> | void;
  onError?: (err: Error) => void;
}

export const MAX_RETRIES = 10;
export const BASE_DELAY_MS = 1000;
export const MAX_DELAY_MS = 30000;
export const REDIS_STREAM_ID_RE = /^\d+-\d+$/;

export interface ParsedSseFrame {
  eventId: string;
  eventName: string;
  data: string;
}

/**
 * Parses complete SSE blocks out of a streaming buffer according to the WHATWG spec:
 * - Splits frames on /\r?\n\r?\n/
 * - Strips at most ONE optional leading space after `data:` / `id:` / `event:`
 * - Joins multi-line `data:` fields with "\n"
 * - Ignores empty blocks and comment lines starting with `:`
 */
export function extractSseFrames(buffer: string): {
  frames: ParsedSseFrame[];
  remainder: string;
} {
  const blocks = buffer.split(/\r?\n\r?\n/);
  const remainder = blocks.pop() ?? "";
  const frames: ParsedSseFrame[] = [];

  for (const block of blocks) {
    if (!block.trim()) continue;

    const dataLines: string[] = [];
    let eventId = "";
    let eventName = "";

    for (const line of block.split(/\r?\n/)) {
      if (line.startsWith(":") || line === "") continue;
      if (line.startsWith("data:")) {
        const raw = line.slice(5);
        dataLines.push(raw.startsWith(" ") ? raw.slice(1) : raw);
      } else if (line.startsWith("id:")) {
        const rawId = line.slice(3);
        eventId = (rawId.startsWith(" ") ? rawId.slice(1) : rawId).trim();
      } else if (line.startsWith("event:")) {
        const rawEvent = line.slice(6);
        eventName = (rawEvent.startsWith(" ") ? rawEvent.slice(1) : rawEvent).trim();
      }
    }

    if (dataLines.length > 0) {
      frames.push({
        eventId,
        eventName,
        data: dataLines.join("\n"),
      });
    }
  }

  return { frames, remainder };
}

export function useAgentStream({
  runId,
  onCompleted,
  onError,
}: UseAgentStreamOptions) {
  const [isConnected, setIsConnected] = useState(false);
  const [isReconnecting, setIsReconnecting] = useState(false);

  const lastEventIdRef = useRef<string>("0");
  const retryAttemptRef = useRef<number>(0);
  const authRefreshedRef = useRef<boolean>(false);
  const abortControllerRef = useRef<AbortController | null>(null);
  const retryTimerRef = useRef<number | null>(null);
  const isComponentMountedRef = useRef<boolean>(true);

  useEffect(() => {
    isComponentMountedRef.current = true;
    return () => {
      isComponentMountedRef.current = false;
    };
  }, []);

  // Store callbacks in refs so parent re-renders never trigger SSE reconnects
  const onCompletedRef = useRef(onCompleted);
  const onErrorRef = useRef(onError);
  useEffect(() => {
    onCompletedRef.current = onCompleted;
    onErrorRef.current = onError;
  }, [onCompleted, onError]);

  useEffect(() => {
    const store = useAgentStore.getState();

    // Reset per-run replay cursors whenever runId changes
    lastEventIdRef.current = "0";
    retryAttemptRef.current = 0;
    authRefreshedRef.current = false;

    if (!runId) {
      setIsConnected(false);
      setIsReconnecting(false);
      return;
    }

    // Clear stale turn drafts only when attaching to a new active run
    store.resetActiveTurnMap();

    let isMounted = true;

    const handleEvent = (event: SparkEvent): boolean => {
      // Only persist real Redis Stream IDs so synthetic pg-fallback-* IDs are never sent to XREAD
      if (REDIS_STREAM_ID_RE.test(event.id)) {
        lastEventIdRef.current = event.id;
      }
      const s = useAgentStore.getState();

      switch (event.type) {
        case "run.queued":
          s.setRunStatus("queued", "Run queued");
          return false;

        case "run.started":
          s.setRunStatus("initializing", "Worker picked up run");
          return false;

        case "assistant.turn_started":
          s.startOrReplaceTurn(event.payload.turn_index, event.payload.attempt);
          return false;

        case "assistant.delta":
          s.appendTurnDelta(
            event.payload.turn_index,
            event.payload.attempt,
            event.payload.text
          );
          return false;

        case "assistant.turn_completed":
          s.completeTurn(event.payload.turn_index, event.payload.attempt);
          return false;

        case "agent.status":
          s.updateStatus(event.payload.status, event.payload.message);
          return false;

        case "agent.plan":
          s.setPlan(event.payload.steps, event.payload.revision);
          return false;

        case "tool.started":
          s.addToolStarted(
            event.payload.tool,
            event.payload.summary,
            event.timestamp,
            event.payload.tool_call_id
          );
          return false;

        case "tool.completed":
          s.completeTool(
            event.payload.tool,
            event.payload.exit_code,
            event.payload.is_error,
            event.timestamp,
            event.payload.summary,
            event.payload.duration_ms,
            event.payload.tool_call_id
          );
          return false;

        case "workspace.artifacts_synced":
          s.notifyArtifactsSynced(
            event.payload.created,
            event.payload.modified,
            event.payload.deleted,
            event.payload.overflow_count
          );
          return false;

        case "approval.required":
          s.setApprovalRequired({
            approvalId: event.payload.approval_id,
            stepId: event.payload.step_id,
            tool: event.payload.tool,
            command: event.payload.command,
            reason: event.payload.reason,
          });
          return false;

        case "approval.resolved":
          s.clearApprovalRequired(event.payload.approval_id);
          return false;

        case "run.completed":
          s.clearApprovalRequired();
          s.setRunStatus("completed", event.payload.summary || "Run completed");
          // Clear activeTurnMap atomically AFTER the post-run.completed REST message refetch commits.
          // Guard with isComponentMountedRef (not the runId effect's isMounted, which flips false
          // as soon as setRunStatus("completed") causes parent to pass runId=null) plus runId.
          Promise.resolve(onCompletedRef.current?.()).finally(() => {
            if (isComponentMountedRef.current) {
              useAgentStore.getState().resetActiveTurnMap(runId);
            }
          });
          return true;

        case "run.failed":
          s.clearApprovalRequired();
          s.setRunStatus("failed", event.payload.error);
          s.setLastError(event.payload.error);
          onErrorRef.current?.(new Error(event.payload.error));
          return true;

        case "run.cancelled":
          s.clearApprovalRequired();
          s.setRunStatus("cancelled", event.payload.reason || "Run cancelled");
          return true;

        default:
          return false;
      }
    };

    async function connectSSE() {
      if (!isMounted) return;
      abortControllerRef.current = new AbortController();

      try {
        // When replaying from the beginning (e.g. full page refresh), reset turn map cleanly
        if (lastEventIdRef.current === "0") {
          useAgentStore.getState().resetActiveTurnMap();
        }

        const headers: Record<string, string> = {
          Accept: "text/event-stream",
        };
        const token = getAccessToken();
        if (token) {
          headers["Authorization"] = `Bearer ${token}`;
        }
        if (lastEventIdRef.current !== "0") {
          headers["Last-Event-ID"] = lastEventIdRef.current;
        }

        const response = await fetch(`/api/runs/${runId}/events`, {
          headers,
          credentials: "include",
          signal: abortControllerRef.current.signal,
        });

        if (response.status === 401 && !authRefreshedRef.current) {
          authRefreshedRef.current = true;
          const refreshed = await refreshAccessToken();
          if (refreshed && isMounted) {
            return connectSSE();
          }
          throw Object.assign(new Error("Unauthorized"), { fatal: true });
        }

        if ([401, 403, 404].includes(response.status)) {
          throw Object.assign(
            new Error(`Non-retryable HTTP ${response.status}`),
            { fatal: true }
          );
        }

        if (!response.ok || !response.body) {
          throw new Error(`SSE failed with HTTP status ${response.status}`);
        }

        setIsConnected(true);
        setIsReconnecting(false);
        retryAttemptRef.current = 0;
        authRefreshedRef.current = false;

        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let buffer = "";
        let reachedTerminal = false;

        while (isMounted && !reachedTerminal) {
          const { done, value } = await reader.read();
          if (done) {
            // Flush any trailing block if the stream closed right after a frame without double newline
            buffer += decoder.decode();
            if (buffer.trim()) {
              const { frames } = extractSseFrames(buffer + "\n\n");
              for (const frame of frames) {
                try {
                  const parsed: SparkEvent = JSON.parse(frame.data);
                  if (frame.eventId) parsed.id = frame.eventId;
                  reachedTerminal = handleEvent(parsed);
                  if (reachedTerminal) break;
                } catch {
                  // Ignore trailing partial JSON on abrupt EOF
                }
              }
            }
            if (!reachedTerminal) {
              throw new Error("SSE stream ended before terminal event");
            }
            break;
          }

          buffer += decoder.decode(value, { stream: true });
          const { frames, remainder } = extractSseFrames(buffer);
          buffer = remainder;

          for (const frame of frames) {
            try {
              const parsed: SparkEvent = JSON.parse(frame.data);
              if (frame.eventId) parsed.id = frame.eventId;
              reachedTerminal = handleEvent(parsed);
              if (reachedTerminal) break;
            } catch (e) {
              console.error("Failed to parse SSE JSON frame:", e, frame.data);
            }
          }
        }

        if (reachedTerminal && isMounted) {
          setIsConnected(false);
          setIsReconnecting(false);
        }
      } catch (err: unknown) {
        const error = err instanceof Error ? err : new Error(String(err));
        if (error.name === "AbortError" || !isMounted) return;

        setIsConnected(false);

        const isFatal = Boolean((err as { fatal?: boolean })?.fatal);
        if (isFatal || retryAttemptRef.current >= MAX_RETRIES) {
          setIsReconnecting(false);
          onErrorRef.current?.(error);
          return;
        }

        setIsReconnecting(true);
        const exponential = Math.min(
          MAX_DELAY_MS,
          BASE_DELAY_MS * 2 ** retryAttemptRef.current
        );
        const jitter = Math.floor(Math.random() * 1000);
        retryAttemptRef.current += 1;

        retryTimerRef.current = window.setTimeout(
          connectSSE,
          exponential + jitter
        );
      }
    }

    connectSSE();

    return () => {
      isMounted = false;
      if (retryTimerRef.current !== null) {
        window.clearTimeout(retryTimerRef.current);
      }
      abortControllerRef.current?.abort();
    };
  }, [runId]); // Strictly depends ONLY on runId

  return { isConnected, isReconnecting };
}
