import React from "react";
import { FolderTree, Loader2, RefreshCw } from "lucide-react";
import { FileNode as FileNodeType } from "../../types/chat";
import { FileNode } from "./FileNode";

interface FileTreeProps {
  nodes: FileNodeType[];
  selectedPath: string | null;
  isLoading: boolean;
  workspaceStatus?: string;
  onSelectFile: (path: string) => void;
  onRefresh: () => void;
}

export const FileTree: React.FC<FileTreeProps> = ({
  nodes,
  selectedPath,
  isLoading,
  workspaceStatus,
  onSelectFile,
  onRefresh,
}) => {
  return (
    <div className="flex flex-col flex-1 min-h-0">
      <div className="px-3 py-2 border-b border-[#1b2230] flex items-center justify-between gap-2">
        <div className="flex items-center gap-1.5 min-w-0">
          <FolderTree className="w-3.5 h-3.5 text-blue-400 shrink-0" />
          <span className="text-[11px] font-semibold text-zinc-200 uppercase tracking-wider truncate">
            Workspace Files
          </span>
        </div>

        <div className="flex items-center gap-1.5 shrink-0">
          {workspaceStatus && (
            <span
              className={`px-1.5 py-0.2 rounded text-[10px] font-mono border ${
                workspaceStatus === "active"
                  ? "bg-emerald-500/10 text-emerald-300 border-emerald-500/25"
                  : "bg-zinc-800 text-zinc-400 border-zinc-700"
              }`}
              title={
                workspaceStatus === "suspended"
                  ? "Snapshot-backed browsing (no VM wake required)"
                  : "Live workspace"
              }
            >
              {workspaceStatus === "suspended" ? "snapshot" : workspaceStatus}
            </span>
          )}
          <button
            type="button"
            onClick={onRefresh}
            disabled={isLoading}
            className="p-1 rounded hover:bg-[#141b29] text-zinc-400 hover:text-white transition-colors disabled:opacity-40"
            title="Refresh workspace tree"
            aria-label="Refresh workspace tree"
          >
            {isLoading ? (
              <Loader2 className="w-3.5 h-3.5 animate-spin" />
            ) : (
              <RefreshCw className="w-3.5 h-3.5" />
            )}
          </button>
        </div>
      </div>

      <div className="flex-1 overflow-y-auto p-1.5 space-y-0.5">
        {isLoading && nodes.length === 0 ? (
          <div className="p-4 text-center text-[11px] text-zinc-500 font-mono">
            Loading files…
          </div>
        ) : nodes.length === 0 ? (
          <div className="p-4 text-center text-[11px] text-zinc-500 leading-relaxed">
            No files in `/workspace` yet. Run a task to generate artifacts.
          </div>
        ) : (
          nodes.map((node) => (
            <FileNode
              key={node.path}
              node={node}
              depth={0}
              selectedPath={selectedPath}
              onSelectFile={onSelectFile}
            />
          ))
        )}
      </div>
    </div>
  );
};
