import { create } from "zustand";
import {
  ArtifactItem,
  ChatDetail,
  ChatMessage,
  ChatSummary,
  FileNode,
  OpenFileTab,
} from "../types/chat";

function removePathsFromTree(nodes: FileNode[], deletedSet: Set<string>): FileNode[] {
  const result: FileNode[] = [];
  for (const node of nodes) {
    if (deletedSet.has(node.path)) {
      continue;
    }
    if (node.children) {
      result.push({
        ...node,
        children: removePathsFromTree(node.children, deletedSet),
      });
    } else {
      result.push(node);
    }
  }
  return result;
}

function getBaseName(filePath: string): string {
  const parts = filePath.split("/");
  return parts[parts.length - 1] || filePath;
}

interface ChatStoreState {
  chats: ChatSummary[];
  activeChatId: string | null;
  activeChat: ChatDetail | null;
  messages: ChatMessage[];
  fileTree: FileNode[];
  openTabs: OpenFileTab[];
  activeTabPath: string | null;
  artifacts: ArtifactItem[];
  isLoadingChats: boolean;
  isLoadingChatDetail: boolean;
  isLoadingFiles: boolean;
  chatError: string | null;

  setChats: (chats: ChatSummary[]) => void;
  upsertChat: (chat: ChatSummary) => void;
  removeChatFromList: (chatId: string) => void;
  setActiveChatId: (chatId: string | null) => void;
  setActiveChatDetail: (detail: ChatDetail | null) => void;
  setMessages: (messages: ChatMessage[]) => void;
  appendOptimisticMessage: (message: ChatMessage) => void;
  setFileTree: (tree: FileNode[]) => void;
  applyDeletedPaths: (deletedPaths: string[]) => void;
  setArtifacts: (artifacts: ArtifactItem[]) => void;

  openOrFocusTab: (path: string) => void;
  setTabLoading: (path: string, isLoading: boolean) => void;
  setTabContent: (
    path: string,
    content: string,
    saved?: boolean,
    meta?: { mimeType?: string | null; encoding?: string }
  ) => void;
  setTabError: (path: string, error: string | null) => void;
  setTabSaving: (path: string, isSaving: boolean) => void;
  markTabSaved: (path: string, savedContent: string) => void;
  markPathsDeleted: (deletedPaths: string[]) => void;
  closeTab: (path: string) => void;

  setLoadingChats: (loading: boolean) => void;
  setLoadingChatDetail: (loading: boolean) => void;
  setLoadingFiles: (loading: boolean) => void;
  setChatError: (error: string | null) => void;
  resetWorkspaceFiles: () => void;
}

export const useChatStore = create<ChatStoreState>((set) => ({
  chats: [],
  activeChatId: null,
  activeChat: null,
  messages: [],
  fileTree: [],
  openTabs: [],
  activeTabPath: null,
  artifacts: [],
  isLoadingChats: false,
  isLoadingChatDetail: false,
  isLoadingFiles: false,
  chatError: null,

  setChats: (chats) => set({ chats }),

  upsertChat: (chat) =>
    set((state) => {
      const idx = state.chats.findIndex((c) => c.id === chat.id);
      if (idx === -1) {
        return { chats: [chat, ...state.chats] };
      }
      const next = [...state.chats];
      next[idx] = chat;
      return { chats: next };
    }),

  removeChatFromList: (chatId) =>
    set((state) => {
      const remaining = state.chats.filter((c) => c.id !== chatId);
      const isRemovingActive = state.activeChatId === chatId;
      return {
        chats: remaining,
        activeChatId: isRemovingActive ? remaining[0]?.id ?? null : state.activeChatId,
        activeChat: isRemovingActive ? null : state.activeChat,
        messages: isRemovingActive ? [] : state.messages,
        fileTree: isRemovingActive ? [] : state.fileTree,
        openTabs: isRemovingActive ? [] : state.openTabs,
        activeTabPath: isRemovingActive ? null : state.activeTabPath,
        artifacts: isRemovingActive ? [] : state.artifacts,
      };
    }),

  setActiveChatId: (chatId) =>
    set((state) => {
      if (state.activeChatId === chatId) return state;
      return {
        activeChatId: chatId,
        activeChat: null,
        messages: [],
        fileTree: [],
        openTabs: [],
        activeTabPath: null,
        artifacts: [],
        chatError: null,
      };
    }),

  setActiveChatDetail: (detail) =>
    set((state) => ({
      activeChat: detail,
      messages: detail?.messages ?? state.messages,
      chats: detail
        ? state.chats.map((c) =>
            c.id === detail.id
              ? {
                  ...c,
                  title: detail.title,
                  workspace_status: detail.workspace_status,
                  active_run_id: detail.active_run_id,
                  updated_at: detail.updated_at,
                }
              : c
          )
        : state.chats,
    })),

  setMessages: (messages) => set({ messages }),

  appendOptimisticMessage: (message) =>
    set((state) => ({
      messages: [...state.messages, message],
    })),

  setFileTree: (fileTree) => set({ fileTree }),

  applyDeletedPaths: (deletedPaths) =>
    set((state) => {
      if (deletedPaths.length === 0) return state;
      const deletedSet = new Set(deletedPaths);
      return {
        fileTree: removePathsFromTree(state.fileTree, deletedSet),
        openTabs: state.openTabs.map((tab) =>
          deletedSet.has(tab.path) ? { ...tab, isDeleted: true } : tab
        ),
      };
    }),

  setArtifacts: (artifacts) => set({ artifacts }),

  openOrFocusTab: (path) =>
    set((state) => {
      const existing = state.openTabs.find((t) => t.path === path);
      if (existing) {
        return { activeTabPath: path };
      }
      const nextTab: OpenFileTab = {
        path,
        name: getBaseName(path),
        content: "",
        savedContent: "",
        isLoading: true,
        isSaving: false,
        isDeleted: false,
        error: null,
      };
      return {
        openTabs: [...state.openTabs, nextTab],
        activeTabPath: path,
      };
    }),

  setTabLoading: (path, isLoading) =>
    set((state) => ({
      openTabs: state.openTabs.map((tab) =>
        tab.path === path ? { ...tab, isLoading } : tab
      ),
    })),

  setTabContent: (path, content, saved = false, meta) =>
    set((state) => ({
      openTabs: state.openTabs.map((tab) =>
        tab.path === path
          ? {
              ...tab,
              content,
              savedContent: saved ? content : tab.savedContent,
              mimeType: meta?.mimeType !== undefined ? meta.mimeType : tab.mimeType,
              encoding: meta?.encoding !== undefined ? meta.encoding : tab.encoding,
              isLoading: false,
              isDeleted: false,
              error: null,
            }
          : tab
      ),
    })),

  setTabError: (path, error) =>
    set((state) => ({
      openTabs: state.openTabs.map((tab) =>
        tab.path === path ? { ...tab, error, isLoading: false, isSaving: false } : tab
      ),
    })),

  setTabSaving: (path, isSaving) =>
    set((state) => ({
      openTabs: state.openTabs.map((tab) =>
        tab.path === path ? { ...tab, isSaving } : tab
      ),
    })),

  markTabSaved: (path, savedContent) =>
    set((state) => ({
      openTabs: state.openTabs.map((tab) =>
        tab.path === path
          ? {
              ...tab,
              content: savedContent,
              savedContent,
              isSaving: false,
              error: null,
            }
          : tab
      ),
    })),

  markPathsDeleted: (deletedPaths) =>
    set((state) => {
      const deletedSet = new Set(deletedPaths);
      return {
        openTabs: state.openTabs.map((tab) =>
          deletedSet.has(tab.path) ? { ...tab, isDeleted: true } : tab
        ),
      };
    }),

  closeTab: (path) =>
    set((state) => {
      const nextTabs = state.openTabs.filter((t) => t.path !== path);
      let nextActive = state.activeTabPath;
      if (state.activeTabPath === path) {
        nextActive = nextTabs.length > 0 ? nextTabs[nextTabs.length - 1].path : null;
      }
      return { openTabs: nextTabs, activeTabPath: nextActive };
    }),

  setLoadingChats: (isLoadingChats) => set({ isLoadingChats }),
  setLoadingChatDetail: (isLoadingChatDetail) => set({ isLoadingChatDetail }),
  setLoadingFiles: (isLoadingFiles) => set({ isLoadingFiles }),
  setChatError: (chatError) => set({ chatError }),
  resetWorkspaceFiles: () =>
    set({
      fileTree: [],
      openTabs: [],
      activeTabPath: null,
      artifacts: [],
    }),
}));
