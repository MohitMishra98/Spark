import React, { useState } from "react";
import {
  Loader2,
  MessageSquarePlus,
  MessagesSquare,
  Trash2,
} from "lucide-react";
import { ChatSummary, FileNode } from "../../types/chat";
import { FileTree } from "../explorer/FileTree";

interface SidebarProps {
  chats: ChatSummary[];
  activeChatId: string | null;
  isLoadingChats: boolean;
  isCreatingChat: boolean;
  fileTree: FileNode[];
  selectedFilePath: string | null;
  isLoadingFiles: boolean;
  workspaceStatus?: string;
  onCreateChat: () => void;
  onSelectChat: (chatId: string) => void;
  onDeleteChat: (chatId: string) => Promise<void>;
  onSelectFile: (path: string) => void;
  onRefreshFiles: () => void;
}

export const Sidebar: React.FC<SidebarProps> = ({
  chats,
  activeChatId,
  isLoadingChats,
  isCreatingChat,
  fileTree,
  selectedFilePath,
  isLoadingFiles,
  workspaceStatus,
  onCreateChat,
  onSelectChat,
  onDeleteChat,
  onSelectFile,
  onRefreshFiles,
}) => {
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null);
  const [deletingId, setDeletingId] = useState<string | null>(null);

  const handleConfirmDelete = async (chatId: string) => {
    setDeletingId(chatId);
    try {
      await onDeleteChat(chatId);
      setConfirmDeleteId(null);
    } finally {
      setDeletingId(null);
    }
  };

  return (
    <aside className="flex flex-col h-full bg-[#090d15] border-r border-[#1b2230] min-h-0">
      {/* Chats section */}
      <div className="flex flex-col max-h-[46%] min-h-[180px] border-b border-[#1b2230]">
        <div className="px-3 py-2.5 border-b border-[#1b2230] flex items-center justify-between gap-2">
          <div className="flex items-center gap-1.5 min-w-0">
            <MessagesSquare className="w-3.5 h-3.5 text-blue-400 shrink-0" />
            <span className="text-[11px] font-semibold text-zinc-200 uppercase tracking-wider truncate">
              Chats (1:1 WS)
            </span>
          </div>

          <button
            type="button"
            onClick={onCreateChat}
            disabled={isCreatingChat}
            className="inline-flex items-center gap-1 px-2 py-1 rounded bg-blue-600 hover:bg-blue-500 disabled:opacity-50 text-white text-[11px] font-semibold transition-colors shrink-0"
          >
            {isCreatingChat ? (
              <Loader2 className="w-3 h-3 animate-spin" />
            ) : (
              <MessageSquarePlus className="w-3 h-3" />
            )}
            <span>New</span>
          </button>
        </div>

        <div className="flex-1 overflow-y-auto p-1.5 space-y-1">
          {isLoadingChats && chats.length === 0 ? (
            <div className="p-3 text-center text-[11px] text-zinc-500 font-mono">
              Loading chats…
            </div>
          ) : chats.length === 0 ? (
            <div className="p-3 text-center text-[11px] text-zinc-500 leading-relaxed">
              Create a chat to provision a dedicated 1:1 workspace.
            </div>
          ) : (
            chats.map((chat) => {
              const isSelected = chat.id === activeChatId;
              const isConfirming = confirmDeleteId === chat.id;
              return (
                <div
                  key={chat.id}
                  className={`rounded-lg border transition-colors ${
                    isSelected
                      ? "bg-[#111928] border-blue-500/40 text-white"
                      : "bg-transparent border-transparent hover:bg-[#0e1420] text-zinc-300"
                  }`}
                >
                  <div className="flex items-center justify-between gap-1 px-2.5 py-2">
                    <button
                      type="button"
                      onClick={() => onSelectChat(chat.id)}
                      className="flex-1 min-w-0 text-left flex items-center gap-2"
                    >
                      <span
                        className={`w-1.5 h-1.5 rounded-full shrink-0 ${
                          chat.active_run_id
                            ? "bg-blue-400 animate-pulse"
                            : "bg-zinc-600"
                        }`}
                      />
                      <span className="text-xs font-medium truncate">
                        {chat.title}
                      </span>
                    </button>

                    <button
                      type="button"
                      onClick={(e) => {
                        e.stopPropagation();
                        setConfirmDeleteId(isConfirming ? null : chat.id);
                      }}
                      className="p-1 rounded text-zinc-500 hover:text-rose-400 hover:bg-rose-500/10 transition-colors shrink-0"
                      title="Delete chat and bound workspace"
                      aria-label={`Delete ${chat.title}`}
                    >
                      <Trash2 className="w-3.5 h-3.5" />
                    </button>
                  </div>

                  {isConfirming && (
                    <div className="px-2.5 pb-2 pt-1 border-t border-[#1e2738] text-[11px] space-y-1.5">
                      <p className="text-rose-300 leading-snug">
                        Delete chat & permanently wipe its 1:1 workspace?
                      </p>
                      <div className="flex items-center gap-1.5">
                        <button
                          type="button"
                          disabled={deletingId === chat.id}
                          onClick={() => void handleConfirmDelete(chat.id)}
                          className="px-2 py-0.5 rounded bg-rose-600 hover:bg-rose-500 text-white font-semibold text-[10px]"
                        >
                          {deletingId === chat.id ? "Deleting…" : "Confirm"}
                        </button>
                        <button
                          type="button"
                          onClick={() => setConfirmDeleteId(null)}
                          className="px-2 py-0.5 rounded bg-[#161f30] text-zinc-300 hover:text-white text-[10px]"
                        >
                          Cancel
                        </button>
                      </div>
                    </div>
                  )}
                </div>
              );
            })
          )}
        </div>
      </div>

      {/* File Tree section */}
      {activeChatId ? (
        <FileTree
          nodes={fileTree}
          selectedPath={selectedFilePath}
          isLoading={isLoadingFiles}
          workspaceStatus={workspaceStatus}
          onSelectFile={onSelectFile}
          onRefresh={onRefreshFiles}
        />
      ) : (
        <div className="flex-1 flex items-center justify-center p-4 text-center text-[11px] text-zinc-500">
          Select or create a chat to browse `/workspace`.
        </div>
      )}
    </aside>
  );
};
