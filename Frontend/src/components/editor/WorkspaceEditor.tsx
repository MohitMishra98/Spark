import React from "react";
import { Code2, Lock, X } from "lucide-react";
import { OpenFileTab } from "../../types/chat";
import { EditorToolbar } from "./EditorToolbar";

interface WorkspaceEditorProps {
  openTabs: OpenFileTab[];
  activeTabPath: string | null;
  isRunActive: boolean;
  onSelectTab: (path: string) => void;
  onCloseTab: (path: string) => void;
  onChangeContent: (path: string, nextContent: string) => void;
  onSaveFile: (path: string, content: string) => Promise<boolean>;
}

export const WorkspaceEditor: React.FC<WorkspaceEditorProps> = ({
  openTabs,
  activeTabPath,
  isRunActive,
  onSelectTab,
  onCloseTab,
  onChangeContent,
  onSaveFile,
}) => {
  const activeTab = openTabs.find((t) => t.path === activeTabPath) ?? null;

  if (openTabs.length === 0 || !activeTab) {
    return (
      <div className="flex-1 flex flex-col items-center justify-center p-8 text-center bg-[#080c13]">
        <div className="w-12 h-12 rounded-xl bg-[#0e1522] border border-[#1f293b] flex items-center justify-center mb-3">
          <Code2 className="w-6 h-6 text-blue-400" />
        </div>
        <h3 className="text-sm font-semibold text-white font-display mb-1">
          Workspace Code Inspector
        </h3>
        <p className="text-xs text-zinc-400 max-w-sm leading-relaxed">
          Select any file from the workspace tree on the left to inspect or edit code. Files load directly from workspace snapshots without booting an idle VM.
        </p>
        {isRunActive && (
          <div className="mt-4 inline-flex items-center gap-1.5 px-3 py-1 rounded-full bg-amber-500/10 border border-amber-500/25 text-[11px] font-mono text-amber-300">
            <Lock className="w-3 h-3" />
            <span>Editor locked read-only while run is active</span>
          </div>
        )}
      </div>
    );
  }

  const lines = activeTab.content.split("\n");
  const isReadOnly = isRunActive || Boolean(activeTab.isDeleted);

  const handleKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "s") {
      e.preventDefault();
      if (!isReadOnly && activeTab.content !== activeTab.savedContent) {
        void onSaveFile(activeTab.path, activeTab.content);
      }
      return;
    }
    if (e.key === "Tab" && !isReadOnly) {
      e.preventDefault();
      const target = e.currentTarget;
      const start = target.selectionStart;
      const end = target.selectionEnd;
      const updated =
        activeTab.content.slice(0, start) +
        "  " +
        activeTab.content.slice(end);
      onChangeContent(activeTab.path, updated);
      requestAnimationFrame(() => {
        target.selectionStart = target.selectionEnd = start + 2;
      });
    }
  };

  return (
    <div className="flex-1 flex flex-col min-w-0 min-h-0 bg-[#080c13]">
      {/* Tab bar */}
      <div className="flex items-center overflow-x-auto border-b border-[#1b2230] bg-[#0a0e16]">
        {openTabs.map((tab) => {
          const isActive = tab.path === activeTab.path;
          const isDirty = tab.content !== tab.savedContent;
          return (
            <div
              key={tab.path}
              className={`group flex items-center gap-2 px-3 py-2 border-r border-[#1b2230] text-xs cursor-pointer shrink-0 transition-colors ${
                isActive
                  ? "bg-[#080c13] text-white border-t-2 border-t-blue-500"
                  : "text-zinc-400 hover:text-zinc-200 hover:bg-[#0e141f]"
              }`}
              onClick={() => onSelectTab(tab.path)}
            >
              <span className="font-mono text-[11px] truncate max-w-[140px]">
                {tab.name}
              </span>
              {isDirty && (
                <span
                  className="w-1.5 h-1.5 rounded-full bg-amber-400"
                  title="Unsaved changes"
                />
              )}
              <button
                type="button"
                onClick={(e) => {
                  e.stopPropagation();
                  onCloseTab(tab.path);
                }}
                className="text-zinc-500 hover:text-white p-0.5 rounded"
                aria-label={`Close ${tab.name}`}
              >
                <X className="w-3 h-3" />
              </button>
            </div>
          );
        })}
      </div>

      {/* Toolbar */}
      <EditorToolbar
        tab={activeTab}
        isReadOnly={isReadOnly}
        onSave={() => void onSaveFile(activeTab.path, activeTab.content)}
      />

      {activeTab.error && (
        <div className="px-3 py-2 bg-rose-500/10 border-b border-rose-500/30 text-xs text-rose-300">
          {activeTab.error}
        </div>
      )}

      {/* Content body */}
      {activeTab.isLoading ? (
        <div className="flex-1 flex items-center justify-center text-xs font-mono text-zinc-400">
          Loading {activeTab.path}…
        </div>
      ) : (
        <div className="flex-1 flex min-h-0 overflow-hidden">
          {/* Line gutter */}
          <div
            aria-hidden="true"
            className="py-3 px-2.5 bg-[#070a10] border-r border-[#161e2b] text-right font-mono text-[11px] leading-5 text-zinc-600 select-none overflow-hidden shrink-0"
          >
            {lines.map((_, idx) => (
              <div key={idx}>{idx + 1}</div>
            ))}
          </div>

          <textarea
            value={activeTab.content}
            readOnly={isReadOnly}
            aria-label={`Code editor for ${activeTab.path}`}
            spellCheck={false}
            onChange={(e) => onChangeContent(activeTab.path, e.target.value)}
            onKeyDown={handleKeyDown}
            className={`flex-1 w-full h-full p-3 bg-[#080c13] font-mono text-xs leading-5 text-zinc-200 resize-none focus:outline-none overflow-auto ${
              isReadOnly ? "cursor-default text-zinc-300" : ""
            }`}
          />
        </div>
      )}

      {/* Footer status bar */}
      <div className="px-3 py-1 border-t border-[#1b2230] bg-[#0a0e16] flex items-center justify-between text-[10px] font-mono text-zinc-500">
        <span>{lines.length} lines</span>
        <span>{isReadOnly ? "LOCKED (READ-ONLY)" : "EDITABLE"}</span>
      </div>
    </div>
  );
};
