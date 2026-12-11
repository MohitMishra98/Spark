import { useCallback, useEffect, useRef } from "react";
import {
  ApiError,
  getChatFiles,
  getFileContent,
  saveFileContent,
} from "../services/api";
import { useAgentStore } from "../store/useAgentStore";
import { useChatStore } from "../store/useChatStore";

export function useChatFiles(chatId: string | null) {
  const artifactsRevision = useAgentStore((s) => s.artifactsRevision);
  const lastSyncedArtifacts = useAgentStore((s) => s.lastSyncedArtifacts);
  const lastProcessedRevisionRef = useRef<number>(0);

  const fetchFiles = useCallback(async () => {
    if (!chatId) return;
    const chatStore = useChatStore.getState();
    chatStore.setLoadingFiles(true);
    try {
      const tree = await getChatFiles(chatId);
      if (useChatStore.getState().activeChatId === chatId) {
        chatStore.setFileTree(tree);
      }
    } catch (err) {
      if (useChatStore.getState().activeChatId === chatId) {
        const message =
          err instanceof Error ? err.message : "Failed to load workspace files";
        chatStore.setChatError(message);
      }
    } finally {
      if (useChatStore.getState().activeChatId === chatId) {
        useChatStore.getState().setLoadingFiles(false);
      }
    }
  }, [chatId]);

  const openFile = useCallback(
    async (filePath: string) => {
      if (!chatId) return;
      const chatStore = useChatStore.getState();
      chatStore.openOrFocusTab(filePath);
      chatStore.setTabLoading(filePath, true);
      try {
        const res = await getFileContent(chatId, filePath);
        if (useChatStore.getState().activeChatId === chatId) {
          useChatStore.getState().setTabContent(filePath, res.content, true, {
            mimeType: res.mime_type,
            encoding: res.encoding,
          });
        }
      } catch (err) {
        if (useChatStore.getState().activeChatId === chatId) {
          const message =
            err instanceof Error ? err.message : "Failed to read file";
          useChatStore.getState().setTabError(filePath, message);
        }
      }
    },
    [chatId]
  );

  const saveFile = useCallback(
    async (filePath: string, content: string): Promise<boolean> => {
      if (!chatId) return false;
      const chatStore = useChatStore.getState();
      chatStore.setTabSaving(filePath, true);
      try {
        await saveFileContent(chatId, { path: filePath, content });
        if (useChatStore.getState().activeChatId === chatId) {
          useChatStore.getState().markTabSaved(filePath, content);
        }
        return true;
      } catch (err) {
        if (useChatStore.getState().activeChatId === chatId) {
          const message =
            err instanceof ApiError && err.status === 409
              ? "Cannot edit file while an agent run is active (409 Conflict)."
              : err instanceof Error
                ? err.message
                : "Failed to save file";
          useChatStore.getState().setTabError(filePath, message);
        }
        return false;
      }
    },
    [chatId]
  );

  useEffect(() => {
    lastProcessedRevisionRef.current = 0;
    if (chatId) {
      void fetchFiles();
    }
  }, [chatId, fetchFiles]);

  // React to workspace.artifacts_synced SSE events
  useEffect(() => {
    if (!chatId || !lastSyncedArtifacts) return;
    if (artifactsRevision === lastProcessedRevisionRef.current) return;
    lastProcessedRevisionRef.current = artifactsRevision;

    const chatStore = useChatStore.getState();
    const { created, modified, deleted, overflowCount } = lastSyncedArtifacts;

    if (deleted.length > 0) {
      chatStore.applyDeletedPaths(deleted);
    }

    if (
      overflowCount > 0 ||
      created.length > 0 ||
      modified.length > 0 ||
      deleted.length > 0
    ) {
      void fetchFiles();
    }

    // Refresh any open unmodified tabs that were updated by the agent
    const changedSet = new Set([...created, ...modified]);
    for (const tab of chatStore.openTabs) {
      const isDirty = tab.content !== tab.savedContent;
      if (changedSet.has(tab.path) && !isDirty) {
        void getFileContent(chatId, tab.path)
          .then((res) => {
            if (useChatStore.getState().activeChatId === chatId) {
              useChatStore.getState().setTabContent(tab.path, res.content, true, {
                mimeType: res.mime_type,
                encoding: res.encoding,
              });
            }
          })
          .catch(() => {
            // Keep existing content if transient read fails
          });
      }
    }
  }, [chatId, artifactsRevision, lastSyncedArtifacts, fetchFiles]);

  return {
    fetchFiles,
    openFile,
    saveFile,
  };
}
