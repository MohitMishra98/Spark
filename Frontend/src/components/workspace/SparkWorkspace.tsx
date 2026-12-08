import React, { useCallback, useEffect, useState } from "react";
import { Loader2, Send, Square, Sparkles } from "lucide-react";
import {
  ApiError,
  cancelRun,
  createChat,
  createRun,
  deleteChat,
  getChat,
  getRunStatus,
  listChats,
  sendRunInput,
} from "../../services/api";
import {
  clearTokens,
  fetchCurrentUser,
  AuthUser,
} from "../../services/auth";
import { useAgentStore } from "../../store/useAgentStore";
import { useChatStore } from "../../store/useChatStore";
import { useAgentStream } from "../../hooks/useAgentStream";
import { useChatFiles } from "../../hooks/useChatFiles";
import { isActiveRunStatus, isTerminalRunStatus } from "../../types/chat";
import { ModelTier } from "../../types/api";
import { Header } from "../layout/Header";
import { Sidebar } from "../layout/Sidebar";
import { WorkspaceEditor } from "../editor/WorkspaceEditor";
import { TaskPlanTimeline } from "../plan/TaskPlanTimeline";
import { ApprovalModal } from "../plan/ApprovalModal";
import { ChatTimeline } from "../chat/ChatTimeline";
import { AuthModal } from "../auth/AuthModal";

interface SparkWorkspaceProps {
  onBackToLanding: () => void;
}

export const SparkWorkspace: React.FC<SparkWorkspaceProps> = ({
  onBackToLanding,
}) => {
  const chats = useChatStore((s) => s.chats);
  const activeChatId = useChatStore((s) => s.activeChatId);
  const activeChat = useChatStore((s) => s.activeChat);
  const messages = useChatStore((s) => s.messages);
  const fileTree = useChatStore((s) => s.fileTree);
  const openTabs = useChatStore((s) => s.openTabs);
  const activeTabPath = useChatStore((s) => s.activeTabPath);
  const isLoadingChats = useChatStore((s) => s.isLoadingChats);
  const isLoadingFiles = useChatStore((s) => s.isLoadingFiles);
  const chatError = useChatStore((s) => s.chatError);

  const activeRunId = useAgentStore((s) => s.activeRunId);
  const runStatus = useAgentStore((s) => s.runStatus);
  const statusMessage = useAgentStore((s) => s.statusMessage);
  const activeTurnMap = useAgentStore((s) => s.activeTurnMap);
  const planSteps = useAgentStore((s) => s.planSteps);
  const planRevision = useAgentStore((s) => s.planRevision);
  const toolCards = useAgentStore((s) => s.toolCards);
  const pendingApproval = useAgentStore((s) => s.pendingApproval);
  const lastError = useAgentStore((s) => s.lastError);
  const runTelemetry = useAgentStore((s) => s.runTelemetry);

  const [promptInput, setPromptInput] = useState("");
  const [modelTier, setModelTier] = useState<ModelTier>("default");
  const [isCreatingChat, setIsCreatingChat] = useState(false);
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [isCancelling, setIsCancelling] = useState(false);
  const [mobilePane, setMobilePane] = useState<"chat" | "workspace">("chat");
  const [isAuthOpen, setIsAuthOpen] = useState(false);
  const [currentUser, setCurrentUser] = useState<AuthUser | null>(null);

  const { fetchFiles, openFile, saveFile } = useChatFiles(activeChatId);

  const loadChatDetail = useCallback(async (chatId: string) => {
    const chatStore = useChatStore.getState();
    const agentStore = useAgentStore.getState();
    chatStore.setLoadingChatDetail(true);
    try {
      const detail = await getChat(chatId);
      if (useChatStore.getState().activeChatId !== chatId) return;

      chatStore.setActiveChatDetail(detail);

      if (detail.active_run_id) {
        try {
          const runDetail = await getRunStatus(detail.active_run_id);
          if (useChatStore.getState().activeChatId !== chatId) return;
          agentStore.hydrateFromRunStatus(runDetail);
        } catch {
          agentStore.setActiveRun(detail.active_run_id, "executing");
        }
      } else if (detail.active_run) {
        agentStore.hydrateFromRunStatus(detail.active_run);
      }
    } catch (err) {
      if (useChatStore.getState().activeChatId === chatId) {
        const msg =
          err instanceof Error ? err.message : "Failed to load chat details";
        chatStore.setChatError(msg);
      }
    } finally {
      if (useChatStore.getState().activeChatId === chatId) {
        useChatStore.getState().setLoadingChatDetail(false);
      }
    }
  }, []);

  const refreshWorkspaceSession = useCallback(async () => {
    const chatStore = useChatStore.getState();
    chatStore.setLoadingChats(true);
    chatStore.setChatError(null);
    try {
      const [user, list] = await Promise.all([
        fetchCurrentUser().catch(() => null),
        listChats(),
      ]);
      setCurrentUser(user);
      chatStore.setChats(list);
      const currentId = useChatStore.getState().activeChatId;
      if (!currentId && list.length > 0) {
        chatStore.setActiveChatId(list[0].id);
      }
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        setIsAuthOpen(true);
      } else {
        chatStore.setChatError(
          err instanceof Error ? err.message : "Failed to load chats"
        );
      }
    } finally {
      useChatStore.getState().setLoadingChats(false);
    }
  }, []);

  // Load chats on mount
  useEffect(() => {
    void refreshWorkspaceSession();
  }, [refreshWorkspaceSession]);

  // Load active chat detail when activeChatId changes
  useEffect(() => {
    useAgentStore.getState().resetForChatSwitch();
    if (activeChatId) {
      void loadChatDetail(activeChatId);
    }
  }, [activeChatId, loadChatDetail]);

  const handleRunCompleted = useCallback(async () => {
    const currentChatId = useChatStore.getState().activeChatId;
    const currentRunId = useAgentStore.getState().activeRunId;
    if (!currentChatId) return;

    const tasks: Promise<unknown>[] = [
      getChat(currentChatId).then((detail) => {
        if (useChatStore.getState().activeChatId === currentChatId) {
          useChatStore.getState().setActiveChatDetail(detail);
        }
      }),
      fetchFiles(),
    ];

    if (currentRunId) {
      tasks.push(
        getRunStatus(currentRunId)
          .then((runDetail) => {
            if (useAgentStore.getState().activeRunId === currentRunId) {
              useAgentStore.getState().hydrateFromRunStatus(runDetail);
            }
          })
          .catch(() => {})
      );
    }

    await Promise.all(tasks);
  }, [fetchFiles]);

  const handleStreamError = useCallback((err: Error) => {
    useAgentStore.getState().setLastError(err.message);
  }, []);

  const isStreamTargetActive =
    Boolean(activeRunId) && !isTerminalRunStatus(runStatus);

  const { isConnected, isReconnecting } = useAgentStream({
    runId: isStreamTargetActive ? activeRunId : null,
    onCompleted: handleRunCompleted,
    onError: handleStreamError,
  });

  // Also refresh messages/files if run transitions to failed or cancelled
  useEffect(() => {
    if (
      activeChatId &&
      (runStatus === "failed" || runStatus === "cancelled")
    ) {
      void loadChatDetail(activeChatId);
      void fetchFiles();
    }
  }, [activeChatId, runStatus, loadChatDetail, fetchFiles]);

  const handleCreateChat = async () => {
    setIsCreatingChat(true);
    useChatStore.getState().setChatError(null);
    try {
      const created = await createChat({ title: "New Chat" });
      const chatStore = useChatStore.getState();
      chatStore.upsertChat(created);
      chatStore.setActiveChatId(created.id);
    } catch (err) {
      useChatStore
        .getState()
        .setChatError(
          err instanceof Error ? err.message : "Failed to create chat"
        );
    } finally {
      setIsCreatingChat(false);
    }
  };

  const handleDeleteChat = async (chatId: string) => {
    await deleteChat(chatId);
    useChatStore.getState().removeChatFromList(chatId);
  };

  const handleSelectChat = (chatId: string) => {
    useChatStore.getState().setActiveChatId(chatId);
  };

  const handleSubmitPrompt = async (e: React.FormEvent) => {
    e.preventDefault();
    const text = promptInput.trim();
    if (!text || isSubmitting) return;

    const isRunActive = isActiveRunStatus(runStatus);

    setIsSubmitting(true);
    useChatStore.getState().setChatError(null);

    try {
      if (isRunActive && activeRunId) {
        // Send live guidance while run is active
        await sendRunInput(activeRunId, {
          action: "message",
          message: text,
        });
        setPromptInput("");
        return;
      }

      // Ensure a chat exists before launching a run
      let targetChatId = activeChatId;
      if (!targetChatId) {
        const created = await createChat({
          title: text.slice(0, 60) || "New Chat",
        });
        useChatStore.getState().upsertChat(created);
        useChatStore.getState().setActiveChatId(created.id);
        targetChatId = created.id;
      }

      // Optimistically render user prompt immediately
      useChatStore.getState().appendOptimisticMessage({
        id: `optimistic-${Date.now()}`,
        chat_id: targetChatId,
        run_id: null,
        turn_index: null,
        seq: 0,
        role: "user",
        content: text,
        created_at: new Date().toISOString(),
      });
      setPromptInput("");

      const run = await createRun(targetChatId, {
        prompt: text,
        model_tier: modelTier,
      });

      useAgentStore.getState().setActiveRun(run.run_id, "queued");
    } catch (err) {
      const msg =
        err instanceof Error ? err.message : "Failed to submit prompt";
      useChatStore.getState().setChatError(msg);
    } finally {
      setIsSubmitting(false);
    }
  };

  const handleCancelRun = async () => {
    if (!activeRunId || isCancelling) return;
    setIsCancelling(true);
    try {
      await cancelRun(activeRunId);
      useAgentStore.getState().setRunStatus("cancelled", "Cancellation requested");
    } catch (err) {
      useChatStore
        .getState()
        .setChatError(
          err instanceof Error ? err.message : "Failed to cancel run"
        );
    } finally {
      setIsCancelling(false);
    }
  };

  const handleApprovalDecision = async (
    action: "approve" | "reject",
    approvalId: string,
    message?: string
  ) => {
    if (!activeRunId) return;
    await sendRunInput(activeRunId, {
      action,
      approval_id: approvalId,
      message: message ?? null,
    });
    useAgentStore.getState().clearApprovalRequired(approvalId);
  };

  const isRunActive = isActiveRunStatus(runStatus);

  return (
    <div className="h-screen w-screen flex flex-col bg-[#07090e] text-[#e5e9f0] overflow-hidden">
      <Header
        chatTitle={activeChat?.title ?? (activeChatId ? "Loading…" : "Spark Workspace")}
        runStatus={runStatus}
        isConnected={isConnected}
        isReconnecting={isReconnecting}
        modelTier={modelTier}
        onChangeModelTier={setModelTier}
        onBackToLanding={onBackToLanding}
        mobilePane={mobilePane}
        onChangeMobilePane={setMobilePane}
        promptTokens={runTelemetry.promptTokens}
        completionTokens={runTelemetry.completionTokens}
        userEmail={currentUser?.email ?? null}
        onOpenAuth={() => setIsAuthOpen(true)}
        onSignOut={() => {
          clearTokens();
          setCurrentUser(null);
          useChatStore.getState().setChats([]);
          useChatStore.getState().setActiveChatId(null);
          useAgentStore.getState().resetForChatSwitch();
          setIsAuthOpen(true);
        }}
      />

      {chatError && (
        <div className="px-4 py-2 bg-rose-500/10 border-b border-rose-500/30 text-xs text-rose-300 flex items-center justify-between gap-2 shrink-0">
          <span>{chatError}</span>
          <button
            type="button"
            onClick={() => useChatStore.getState().setChatError(null)}
            className="text-[11px] font-mono underline hover:text-white"
          >
            Dismiss
          </button>
        </div>
      )}

      {/* Main 3-Pane Workspace */}
      <div className="flex-1 flex min-h-0 overflow-hidden">
        {/* Left Panel: Chat List + File Tree (20%) */}
        <div
          className={`${
            mobilePane === "workspace" ? "flex w-64" : "hidden"
          } lg:flex lg:w-[22%] lg:min-w-[230px] lg:max-w-[300px] flex-col min-h-0 shrink-0`}
        >
          <Sidebar
            chats={chats}
            activeChatId={activeChatId}
            isLoadingChats={isLoadingChats}
            isCreatingChat={isCreatingChat}
            fileTree={fileTree}
            selectedFilePath={activeTabPath}
            isLoadingFiles={isLoadingFiles}
            workspaceStatus={activeChat?.workspace_status}
            onCreateChat={() => void handleCreateChat()}
            onSelectChat={handleSelectChat}
            onDeleteChat={handleDeleteChat}
            onSelectFile={(path) => void openFile(path)}
            onRefreshFiles={() => void fetchFiles()}
          />
        </div>

        {/* Center Panel: Code Viewer / Editor (45%) */}
        <div
          className={`${
            mobilePane === "workspace" ? "flex flex-1" : "hidden"
          } lg:flex lg:flex-1 flex-col min-w-0 min-h-0 border-r border-[#1b2230]`}
        >
          <WorkspaceEditor
            openTabs={openTabs}
            activeTabPath={activeTabPath}
            isRunActive={isRunActive}
            onSelectTab={(path) => useChatStore.getState().openOrFocusTab(path)}
            onCloseTab={(path) => useChatStore.getState().closeTab(path)}
            onChangeContent={(path, content) =>
              useChatStore.getState().setTabContent(path, content, false)
            }
            onSaveFile={saveFile}
          />
        </div>

        {/* Right Panel: Task Plan + Conversational Timeline + Prompt Input (33%) */}
        <section
          className={`${
            mobilePane === "chat" ? "flex flex-1" : "hidden"
          } lg:flex lg:w-[35%] lg:min-w-[340px] lg:max-w-[520px] flex-col min-w-0 min-h-0 bg-[#080b12]`}
        >
          <TaskPlanTimeline steps={planSteps} revision={planRevision} />

          <ChatTimeline
            messages={messages}
            activeTurnMap={activeTurnMap}
            toolCards={toolCards}
            runStatus={runStatus}
            statusMessage={statusMessage}
            lastError={lastError}
          />

          <ApprovalModal
            approval={pendingApproval}
            onDecision={handleApprovalDecision}
          />

          {/* Prompt / Live Guidance / Cancel bar */}
          <form
            onSubmit={(e) => void handleSubmitPrompt(e)}
            className="p-3 border-t border-[#1b2230] bg-[#0a0e16] space-y-2 shrink-0"
          >
            <div className="relative">
              <textarea
                rows={2}
                value={promptInput}
                onChange={(e) => setPromptInput(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && !e.shiftKey) {
                    e.preventDefault();
                    void handleSubmitPrompt(e);
                  }
                }}
                placeholder={
                  isRunActive
                    ? "Send live guidance to the running agent..."
                    : activeChatId
                      ? "Describe a task for Spark in this workspace..."
                      : "Start a new task (creates a 1:1 workspace automatically)..."
                }
                className="w-full px-3 py-2 rounded-lg bg-[#070a10] border border-[#202b3e] text-xs text-white placeholder-zinc-500 focus:outline-none focus:border-blue-500 resize-none"
              />
            </div>

            <div className="flex items-center justify-between gap-2">
              <span className="text-[10px] font-mono text-zinc-500">
                {isRunActive
                  ? "Concurrent runs locked · Guidance or Cancel available"
                  : "Enter to send · Shift+Enter for newline"}
              </span>

              <div className="flex items-center gap-2">
                {isRunActive && (
                  <button
                    type="button"
                    disabled={isCancelling}
                    onClick={() => void handleCancelRun()}
                    className="px-3 py-1.5 rounded-md bg-rose-600/20 hover:bg-rose-600/35 border border-rose-500/40 text-rose-200 text-xs font-semibold inline-flex items-center gap-1.5 transition-colors disabled:opacity-50"
                  >
                    {isCancelling ? (
                      <Loader2 className="w-3.5 h-3.5 animate-spin" />
                    ) : (
                      <Square className="w-3 h-3 fill-current" />
                    )}
                    <span>Cancel</span>
                  </button>
                )}

                <button
                  type="submit"
                  disabled={isSubmitting || !promptInput.trim()}
                  className="px-3.5 py-1.5 rounded-md bg-blue-600 hover:bg-blue-500 disabled:opacity-40 text-white text-xs font-semibold inline-flex items-center gap-1.5 transition-colors shadow-sm shadow-blue-600/25"
                >
                  {isSubmitting ? (
                    <Loader2 className="w-3.5 h-3.5 animate-spin" />
                  ) : isRunActive ? (
                    <Send className="w-3.5 h-3.5" />
                  ) : (
                    <Sparkles className="w-3.5 h-3.5" />
                  )}
                  <span>{isRunActive ? "Send Guidance" : "Run Task"}</span>
                </button>
              </div>
            </div>
          </form>
        </section>
      </div>

      <AuthModal
        isOpen={isAuthOpen}
        onClose={() => setIsAuthOpen(false)}
        onAuthenticated={() => void refreshWorkspaceSession()}
      />
    </div>
  );
};
