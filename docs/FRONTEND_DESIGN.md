# Frontend Architecture & UI Design Specification

## 1. Overview & Technology Choices

The Spark frontend is an interactive, multi-pane developer workspace designed as a single-page application (SPA). It provides users with full visibility into the AI agent's execution, task milestones, file changes, and live responses.

```
┌─────────────────────────────────────────────────────────────────────────────────┐
│                                SPARK WORKSPACE UI                               │
├────────────────────┬───────────────────────────────┬────────────────────────────┤
│ Left Panel (20%)   │ Center Panel (50%)            │ Right Panel (30%)          │
├────────────────────┼───────────────────────────────┼────────────────────────────┤
│ • Chat History List│ • Monaco Code Editor          │ • Conversational Timeline  │
│   (1 Chat = 1 WS)  │   (Read-Only During Runs)     │ • Dynamic Task Plan        │
│ • Chat File Tree   │ • Side-by-Side Diff Viewer    │ • Human Approval Banners   │
│ • Generated Assets │ • Full-Height File Inspector  │ • Chat Input Box           │
└────────────────────┴───────────────────────────────┴────────────────────────────┘
```

### Technology Rationale: Vite + React 19 vs. Next.js
1. **Application Nature:** Spark is a desktop-style workspace with dynamic state (Monaco code editor, task plan milestones, and real-time SSE streams). It requires no search engine optimization (SEO) or public Server-Side Rendering (SSR).
2. **Clean Separation of Concerns:** FastAPI serves as the sole, authoritative backend handling authentication, database transactions, Temporal workflows, and SSE event dispatch.
3. **Transparent Execution (Zero Terminal):** Code execution and shell environments are **completely transparent to the user**. Users never see or interact with a terminal.
4. **Chat-Centric 1:1 Workspace Model:** Users manage **Chats**, not standalone workspaces. Creating a chat creates a dedicated `1:1` workspace; switching chats switches both the conversation and its file tree; deleting a chat permanently removes both the conversation and its workspace.

---

## 2. Directory Structure

```
Frontend/src/
├── components/
│   ├── chat/
│   │   ├── ChatTimeline.tsx         # Per-turn message stream (renders distinct turn blocks)
│   │   ├── MessageBubble.tsx        # Individual user / assistant turn message
│   │   └── ThinkingIndicator.tsx    # Smooth indeterminate loading status
│   ├── plan/
│   │   ├── TaskPlanTimeline.tsx     # Dynamic milestones & plan progression
│   │   ├── MilestoneItem.tsx        # Step indicator (pending, active, completed)
│   │   └── ApprovalModal.tsx        # Human-in-the-loop action confirmation
│   ├── editor/
│   │   ├── MonacoWorkspace.tsx      # Monaco editor wrapper (read-only during active runs)
│   │   ├── DiffViewer.tsx           # Side-by-side diff viewer for file edits
│   │   └── EditorToolbar.tsx        # Save, format, and path breadcrumbs
│   ├── explorer/
│   │   ├── FileTree.tsx             # Chat-bound /workspace file tree (snapshot-backed)
│   │   └── FileNode.tsx             # Individual file/folder row
│   └── layout/
│       ├── Header.tsx               # Chat title, status pill, connection badge
│       ├── ResizablePanels.tsx      # Multi-pane drag-to-resize splitters
│       └── Sidebar.tsx              # Chat list (Create / Switch / Delete Chat)
├── hooks/
│   ├── useAgentStream.ts            # Auth-aware SSE consumer with stable [runId] lifecycle
│   └── useChatFiles.ts              # REST queries for /api/chats/{id}/files
├── store/
│   ├── useChatStore.ts              # Active chat, chat list, bound open file tabs
│   └── useAgentStore.ts             # Per-turn draft map, plan steps, pendingApproval
├── types/
│   ├── events.ts                    # Strongly typed SparkEvent interfaces
│   ├── chat.ts                      # Chat, file node, and artifact types
│   └── api.ts                       # REST request and response DTO types
├── App.tsx                          # Root chat & workspace container
└── main.tsx                         # Vite application entry point
```

---

## 3. Resilient, Auth-Aware SSE Stream Consumer (`useAgentStream`)

`useAgentStream` implements strict production invariants:
- **Stable `[runId]` Effect Dependencies:** `onCompleted` and `onError` callbacks are stored in refs (`onCompletedRef`, `onErrorRef`) so unmemoized parent callbacks never abort and restart the SSE stream on re-render.
- **Redis Stream ID Guard:** Only updates `lastEventIdRef.current = event.id` when `event.id` matches a real Redis Stream ID (`/^\d+-\d+$/`), ensuring synthetic fallback IDs such as `pg-fallback-*` are never sent back to FastAPI / Redis `XREAD`.
- **Turn-Scoped, Attempt-Safe & Flicker-Free Streaming:** Tracks draft blocks keyed by `turn_index` and `attempt` (`assistant.turn_started`, `assistant.delta`, `assistant.turn_completed`). If Temporal retries `run_llm_turn_activity` (`attempt > 1`), the store discards the failed attempt's partial text and replaces that turn cleanly. On `run.completed`, `activeTurnMap` is cleared atomically **after** the post-completion REST message refetch (`onCompleted`) commits, so the final assistant response never flickers or renders twice.
- **Stale HITL Modal Cleanup:** Clears `pendingApproval` upon receiving `approval.resolved` (preventing resolved approvals from reappearing when replaying from `"0"`) or upon any terminal `run.*` event.
- **WHATWG SSE Parser Compliance:** Strips at most one optional space after `data:` (`data:{...}` and `data: {...}` both parse), joins multi-line `data:` lines with `"\n"`, splits frames on `/\r?\n\r?\n/`, and treats premature EOF before a terminal event as a reconnectable disconnect.
- **Exponential Backoff with Jitter & Auth Refresh:** Retries network drops with `min(30000, 1000 * 2^attempt) + jitter` up to `MAX_RETRIES = 10`, refreshes tokens once on `401`, and aborts cleanly without retrying `401`/`403`/`404`.

```typescript
/**
 * Frontend/src/hooks/useAgentStream.ts
 * Production-grade SSE consumer with stable [runId] effect deps, Redis Stream ID guard,
 * WHATWG data: parsing, turn/attempt-aware deduplication, atomic post-refetch cleanup,
 * approval.resolved handling, and backoff + jitter.
 */

import { useEffect, useRef, useState } from "react";
import { SparkEvent } from "../types/events";
import { useAgentStore } from "../store/useAgentStore";
import { getAccessToken, refreshAccessToken } from "../services/auth";

interface UseAgentStreamOptions {
  runId: string | null; // Pass only while run status is non-terminal
  /** Refetches persisted chat messages; resolves once state has committed. */
  onCompleted?: () => Promise<void> | void;
  onError?: (err: Error) => void;
}

const MAX_RETRIES = 10;
const BASE_DELAY_MS = 1000;
const MAX_DELAY_MS = 30000;
const REDIS_STREAM_ID_RE = /^\d+-\d+$/;

export function useAgentStream({ runId, onCompleted, onError }: UseAgentStreamOptions) {
  const [isConnected, setIsConnected] = useState(false);
  const [isReconnecting, setIsReconnecting] = useState(false);

  const lastEventIdRef = useRef<string>("0");
  const retryAttemptRef = useRef<number>(0);
  const authRefreshedRef = useRef<boolean>(false);
  const abortControllerRef = useRef<AbortController | null>(null);
  const retryTimerRef = useRef<number | null>(null);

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
          s.setPlan(event.payload.steps);
          return false;

        case "tool.started":
          s.updateStatus("executing", `Running ${event.payload.tool}: ${event.payload.summary}`);
          return false;

        case "tool.completed":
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
          s.setRunStatus("completed");
          // Clear activeTurnMap atomically AFTER the post-run.completed REST message refetch commits,
          // guarded by `isMounted` and `runId` so switching to another chat with an active run
          // never wipes the new chat's live draft map.
          Promise.resolve(onCompletedRef.current?.()).finally(() => {
            if (isMounted) {
              useAgentStore.getState().resetActiveTurnMap(runId);
            }
          });
          return true;

        case "run.failed":
          s.clearApprovalRequired();
          s.setRunStatus("failed");
          onErrorRef.current?.(new Error(event.payload.error));
          return true;

        case "run.cancelled":
          s.clearApprovalRequired();
          s.setRunStatus("cancelled");
          return true;

        default:
          console.debug("Unhandled SSE event:", event);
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
          throw Object.assign(new Error(`Non-retryable HTTP ${response.status}`), { fatal: true });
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
            if (!reachedTerminal) {
              throw new Error("SSE stream ended before terminal event");
            }
            break;
          }

          buffer += decoder.decode(value, { stream: true });
          const blocks = buffer.split(/\r?\n\r?\n/);
          buffer = blocks.pop() || "";

          for (const block of blocks) {
            if (!block.trim() || block.startsWith(":")) continue;

            const dataLines: string[] = [];
            let eventId = "";

            for (const line of block.split(/\r?\n/)) {
              if (line.startsWith("data:")) {
                const raw = line.slice(5);
                // WHATWG SSE spec: strip at most one leading single space
                dataLines.push(raw.startsWith(" ") ? raw.slice(1) : raw);
              } else if (line.startsWith("id:")) {
                const rawId = line.slice(3);
                eventId = (rawId.startsWith(" ") ? rawId.slice(1) : rawId).trim();
              }
            }

            if (dataLines.length > 0) {
              const dataStr = dataLines.join("\n");
              try {
                const parsed: SparkEvent = JSON.parse(dataStr);
                if (eventId) parsed.id = eventId;
                reachedTerminal = handleEvent(parsed);
                if (reachedTerminal) break;
              } catch (e) {
                console.error("Failed to parse SSE JSON frame:", e, dataStr);
              }
            }
          }
        }
      } catch (err: any) {
        if (err.name === "AbortError" || !isMounted) return;

        setIsConnected(false);

        if (err.fatal || retryAttemptRef.current >= MAX_RETRIES) {
          setIsReconnecting(false);
          onErrorRef.current?.(err);
          return;
        }

        setIsReconnecting(true);
        const exponential = Math.min(MAX_DELAY_MS, BASE_DELAY_MS * 2 ** retryAttemptRef.current);
        const jitter = Math.floor(Math.random() * 1000);
        retryAttemptRef.current += 1;

        retryTimerRef.current = window.setTimeout(connectSSE, exponential + jitter);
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
```

---

## 4. Key UI Components & Interactions

### 1. Task Plan & Milestones Component (`TaskPlanTimeline.tsx`)
- Renders dynamic milestones updated via `agent.plan` SSE events (`Pending`, `Active / Executing`, `Completed`, `Failed`).

### 2. Code Editor with Active-Run Read-Only Lock (`MonacoWorkspace.tsx`)
- Embeds `@monaco-editor/react`.
- Refreshes active open file tabs automatically (and closes/flags deleted paths) upon `workspace.artifacts_synced` events.
- **Active-Run Edit Protection:** While an agent run is active in the current chat, Monaco locks into **`readOnly: true`** (matching the backend `409 Conflict` guard on `PUT /api/chats/{chat_id}/files/content`).

### 3. File Explorer & Instant Snapshot Browsing (`FileTree.tsx`)
- Displays files and generated artifacts from the active chat's `1:1` workspace (`/api/chats/{chat_id}/files`), removing entries reported in `workspace.artifacts_synced.deleted`. Whenever `workspace.artifacts_synced` arrives with `overflow_count > 0`, `notifyArtifactsSynced` triggers a full `GET /api/chats/{chat_id}/files` refetch so truncated paths stay in sync.
- **Zero Cold-Boot Browsing:** Opening a historical/idle chat loads the tree and Monaco content from `WorkspaceStorage` S3 snapshots without waking a microVM.
- **Zero Terminal Exposure:** No terminal emulator or command console exists anywhere in the UI.

### 4. Human Approval Modal (`ApprovalModal.tsx`)
- Triggered on `approval.required` and automatically dismissed on `approval.resolved` or any terminal `run.*` event (even across full-page reloads).
- Submits `POST /api/runs/{run_id}/input` with `{ action, approval_id, message }`.

### 5. Chat Lifecycle & Sequential Run Behavior (`Sidebar.tsx`)
- **Create Chat:** Calls `POST /api/chats`, initializing a chat paired `1:1` with an isolated workspace.
- **Sequential Turn Input:** Disables launching a second concurrent run while a run is active; offers **Cancel** (`POST /api/runs/{run_id}/cancel`) or **Send Guidance** (`POST /api/runs/{run_id}/input` with `{ action: "message", message }`).
- **Delete Chat:** Prompts confirmation that deletion permanently wipes the chat and its bound workspace, then executes `DELETE /api/chats/{chat_id}`.
