import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { renderHook, act, waitFor } from "@testing-library/react";
import { extractSseFrames, useAgentStream } from "../hooks/useAgentStream";
import { useAgentStore } from "../store/useAgentStore";
import * as authService from "../services/auth";

function createSseStream(chunks: string[], closeAtEnd = true): ReadableStream<Uint8Array> {
  const encoder = new TextEncoder();
  return new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) {
        controller.enqueue(encoder.encode(chunk));
      }
      if (closeAtEnd) {
        controller.close();
      }
    },
  });
}

describe("extractSseFrames (WHATWG parser)", () => {
  it("strips at most one optional leading space after data: and joins multi-line data", () => {
    const raw =
      'id: 1731751200000-0\ndata:{"a":1}\n\nid:1731751200000-1\ndata: {"b":\ndata:  2}\n\n: keepalive\n\npartial';
    const { frames, remainder } = extractSseFrames(raw);
    expect(frames).toHaveLength(2);
    expect(frames[0]).toEqual({
      eventId: "1731751200000-0",
      eventName: "",
      data: '{"a":1}',
    });
    expect(frames[1]).toEqual({
      eventId: "1731751200000-1",
      eventName: "",
      data: '{"b":\n 2}',
    });
    expect(remainder).toBe("partial");
  });

  it("handles CRLF frame delimiters", () => {
    const raw = 'id: 1-0\r\ndata: {"ok":true}\r\n\r\n';
    const { frames, remainder } = extractSseFrames(raw);
    expect(frames).toHaveLength(1);
    expect(frames[0].data).toBe('{"ok":true}');
    expect(remainder).toBe("");
  });
});

describe("useAgentStream", () => {
  beforeEach(() => {
    useAgentStore.getState().resetForChatSwitch();
    vi.restoreAllMocks();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("does not reconnect when parent callbacks change (stable [runId] deps)", async () => {
    const encoder = new TextEncoder();
    let streamController: ReadableStreamDefaultController<Uint8Array> | null = null;
    const fetchMock = vi.fn().mockImplementation(() => {
      const body = new ReadableStream<Uint8Array>({
        start(c) {
          streamController = c;
          c.enqueue(
            encoder.encode(
              `id: 1731751200000-0\ndata: ${JSON.stringify({
                id: "1731751200000-0",
                run_id: "run-1",
                type: "run.queued",
                timestamp: "2026-12-08T00:00:00Z",
                payload: { queued_at: "2026-12-08T00:00:00Z" },
              })}\n\n`
            )
          );
        },
      });
      return Promise.resolve(new Response(body, { status: 200 }));
    });
    vi.stubGlobal("fetch", fetchMock);

    const { rerender } = renderHook(
      ({ onDone }) => useAgentStream({ runId: "run-1", onCompleted: onDone }),
      { initialProps: { onDone: () => {} } }
    );

    await waitFor(() => {
      expect(fetchMock).toHaveBeenCalledTimes(1);
    });

    // Re-render with fresh callback references
    rerender({ onDone: () => {} });
    rerender({ onDone: () => {} });

    expect(fetchMock).toHaveBeenCalledTimes(1);

    // Cleanly terminate stream
    act(() => {
      streamController?.enqueue(
        encoder.encode(
          `id: 1731751200000-1\ndata: ${JSON.stringify({
            id: "1731751200000-1",
            run_id: "run-1",
            type: "run.completed",
            timestamp: "2026-12-08T00:00:05Z",
            payload: { summary: "Done" },
          })}\n\n`
        )
      );
      streamController?.close();
    });
  });

  it("handles turn/attempt retry deduplication and atomic post-refetch activeTurnMap cleanup", async () => {
    useAgentStore.getState().setActiveRun("run-retry", "executing");

    let resolveRefetch!: () => void;
    const refetchPromise = new Promise<void>((resolve) => {
      resolveRefetch = resolve;
    });
    const onCompleted = vi.fn(() => refetchPromise);

    const ssePayload = [
      {
        id: "100-0",
        run_id: "run-retry",
        type: "assistant.turn_started",
        timestamp: "2026-12-08T00:00:01Z",
        payload: { turn_index: 0, attempt: 1 },
      },
      {
        id: "100-1",
        run_id: "run-retry",
        type: "assistant.delta",
        timestamp: "2026-12-08T00:00:02Z",
        payload: { turn_index: 0, attempt: 1, text: "stale partial " },
      },
      {
        id: "100-2",
        run_id: "run-retry",
        type: "assistant.turn_started",
        timestamp: "2026-12-08T00:00:03Z",
        payload: { turn_index: 0, attempt: 2 },
      },
      {
        id: "100-3",
        run_id: "run-retry",
        type: "assistant.delta",
        timestamp: "2026-12-08T00:00:04Z",
        payload: { turn_index: 0, attempt: 2, text: "clean final" },
      },
      // Stale attempt=1 delta arriving late must be ignored
      {
        id: "100-4",
        run_id: "run-retry",
        type: "assistant.delta",
        timestamp: "2026-12-08T00:00:04Z",
        payload: { turn_index: 0, attempt: 1, text: "OLD" },
      },
      {
        id: "100-5",
        run_id: "run-retry",
        type: "assistant.turn_completed",
        timestamp: "2026-12-08T00:00:05Z",
        payload: { turn_index: 0, attempt: 2 },
      },
      {
        id: "100-6",
        run_id: "run-retry",
        type: "run.completed",
        timestamp: "2026-12-08T00:00:06Z",
        payload: { summary: "ok" },
      },
    ]
      .map((ev) => `id: ${ev.id}\ndata: ${JSON.stringify(ev)}\n\n`)
      .join("");

    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        new Response(createSseStream([ssePayload]), { status: 200 })
      )
    );

    renderHook(() =>
      useAgentStream({ runId: "run-retry", onCompleted })
    );

    await waitFor(() => {
      expect(onCompleted).toHaveBeenCalledTimes(1);
    });

    // While refetchPromise is still pending, activeTurnMap must NOT be cleared yet
    expect(useAgentStore.getState().activeTurnMap[0]).toEqual({
      turnIndex: 0,
      attempt: 2,
      text: "clean final",
      completed: true,
    });

    // Resolve refetch -> activeTurnMap clears atomically
    await act(async () => {
      resolveRefetch();
      await refetchPromise;
    });

    await waitFor(() => {
      expect(Object.keys(useAgentStore.getState().activeTurnMap)).toHaveLength(0);
    });
  });

  it("enforces Redis Stream ID guard on Last-Event-ID and retries premature EOF", async () => {
    vi.useFakeTimers();
    const fetchMock = vi
      .fn()
      // First connection: emits valid Redis Stream ID, then synthetic pg-fallback ID, then premature EOF
      .mockResolvedValueOnce(
        new Response(
          createSseStream([
            `id: 1731751200000-0\ndata: ${JSON.stringify({
              id: "1731751200000-0",
              run_id: "run-2",
              type: "agent.status",
              timestamp: "2026-12-08T00:00:01Z",
              payload: { status: "executing", message: "Working" },
            })}\n\n`,
            `id: pg-fallback-0\ndata: ${JSON.stringify({
              id: "pg-fallback-0",
              run_id: "run-2",
              type: "agent.status",
              timestamp: "2026-12-08T00:00:02Z",
              payload: { status: "executing", message: "Still working" },
            })}\n\n`,
          ]),
          { status: 200 }
        )
      )
      // Reconnect: receives terminal event
      .mockResolvedValueOnce(
        new Response(
          createSseStream([
            `id: 1731751200000-1\ndata: ${JSON.stringify({
              id: "1731751200000-1",
              run_id: "run-2",
              type: "run.completed",
              timestamp: "2026-12-08T00:00:03Z",
              payload: { summary: "Done" },
            })}\n\n`,
          ]),
          { status: 200 }
        )
      );

    vi.stubGlobal("fetch", fetchMock);

    renderHook(() => useAgentStream({ runId: "run-2" }));

    // Flush microtasks for first connection
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(fetchMock).toHaveBeenCalledTimes(1);

    // Advance timer past BASE_DELAY_MS + max jitter (1000 + 1000ms)
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2100);
    });

    expect(fetchMock).toHaveBeenCalledTimes(2);
    const secondCallHeaders = fetchMock.mock.calls[1][1].headers as Record<string, string>;
    // Must send the valid Redis Stream ID, NOT "pg-fallback-0"
    expect(secondCallHeaders["Last-Event-ID"]).toBe("1731751200000-0");
  });

  it("clears pendingApproval on approval.resolved and refreshes token once on 401", async () => {
    const refreshSpy = vi
      .spyOn(authService, "refreshAccessToken")
      .mockResolvedValue(true);

    const events = [
      {
        id: "200-0",
        run_id: "run-3",
        type: "approval.required",
        timestamp: "2026-12-08T00:00:01Z",
        payload: {
          approval_id: "app-1",
          step_id: 2,
          tool: "shell_exec",
          command: "rm -rf build",
          reason: "Clean build directory",
        },
      },
      {
        id: "200-1",
        run_id: "run-3",
        type: "approval.resolved",
        timestamp: "2026-12-08T00:00:02Z",
        payload: { approval_id: "app-1", decision: "approved" },
      },
      {
        id: "200-2",
        run_id: "run-3",
        type: "run.completed",
        timestamp: "2026-12-08T00:00:03Z",
        payload: { summary: "Done" },
      },
    ]
      .map((ev) => `id: ${ev.id}\ndata: ${JSON.stringify(ev)}\n\n`)
      .join("");

    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(new Response(null, { status: 401 }))
      .mockResolvedValueOnce(
        new Response(createSseStream([events]), { status: 200 })
      );
    vi.stubGlobal("fetch", fetchMock);

    renderHook(() => useAgentStream({ runId: "run-3" }));

    await waitFor(() => {
      expect(fetchMock).toHaveBeenCalledTimes(2);
    });

    expect(refreshSpy).toHaveBeenCalledTimes(1);
    await waitFor(() => {
      expect(useAgentStore.getState().runStatus).toBe("completed");
      expect(useAgentStore.getState().pendingApproval).toBeNull();
    });
  });

  it("guards resetActiveTurnMap(expectedRunId) against wiping a newly-switched active run", () => {
    const store = useAgentStore.getState();
    store.setActiveRun("run-B", "executing");
    store.startOrReplaceTurn(0, 1);
    store.appendTurnDelta(0, 1, "hello from B");

    // Stale cleanup from run-A must be ignored
    store.resetActiveTurnMap("run-A");
    expect(useAgentStore.getState().activeTurnMap[0]?.text).toBe("hello from B");

    // Matching runId cleanup succeeds
    store.resetActiveTurnMap("run-B");
    expect(Object.keys(useAgentStore.getState().activeTurnMap)).toHaveLength(0);
  });

  it("clears activeTurnMap after async onCompleted even when parent drops runId on terminal status", async () => {
    let resolveCompleted!: () => void;
    const onCompletedPromise = new Promise<void>((resolve) => {
      resolveCompleted = resolve;
    });

    const events = [
      {
        id: "300-0",
        run_id: "run-dup",
        type: "assistant.turn_started",
        timestamp: "2026-12-08T00:00:01Z",
        payload: { turn_index: 0, attempt: 1 },
      },
      {
        id: "300-1",
        run_id: "run-dup",
        type: "assistant.delta",
        timestamp: "2026-12-08T00:00:02Z",
        payload: { turn_index: 0, attempt: 1, text: "Hello from Spark" },
      },
      {
        id: "300-2",
        run_id: "run-dup",
        type: "assistant.turn_completed",
        timestamp: "2026-12-08T00:00:03Z",
        payload: { turn_index: 0, attempt: 1 },
      },
      {
        id: "300-3",
        run_id: "run-dup",
        type: "run.completed",
        timestamp: "2026-12-08T00:00:04Z",
        payload: { summary: "Done" },
      },
    ]
      .map((ev) => `id: ${ev.id}\ndata: ${JSON.stringify(ev)}\n\n`)
      .join("");

    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValueOnce(
        new Response(createSseStream([events]), { status: 200 })
      )
    );

    useAgentStore.getState().setActiveRun("run-dup", "executing");

    // Simulate SparkWorkspace passing `isStreamTargetActive ? activeRunId : null`
    const { rerender } = renderHook(
      ({ targetRunId }: { targetRunId: string | null }) =>
        useAgentStream({
          runId: targetRunId,
          onCompleted: () => onCompletedPromise,
        }),
      { initialProps: { targetRunId: "run-dup" as string | null } }
    );

    await waitFor(() => {
      expect(useAgentStore.getState().runStatus).toBe("completed");
    });

    // Parent re-renders with runId=null while onCompleted fetch is still in flight
    rerender({ targetRunId: null });
    expect(useAgentStore.getState().activeTurnMap[0]?.text).toBe("Hello from Spark");

    // Once onCompleted resolves, activeTurnMap must still be cleared
    await act(async () => {
      resolveCompleted();
      await onCompletedPromise;
    });

    await waitFor(() => {
      expect(Object.keys(useAgentStore.getState().activeTurnMap)).toHaveLength(0);
    });
  });
});
