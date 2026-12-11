import React, { useState } from "react";
import { Check, Copy, Download, FileText, ImageIcon, Lock, Save, Loader2 } from "lucide-react";
import { OpenFileTab } from "../../types/chat";

interface EditorToolbarProps {
  tab: OpenFileTab;
  isReadOnly: boolean;
  isBinary?: boolean;
  isImage?: boolean;
  isPdf?: boolean;
  onSave: () => void;
}

export const EditorToolbar: React.FC<EditorToolbarProps> = ({
  tab,
  isReadOnly,
  isBinary = false,
  isImage = false,
  isPdf = false,
  onSave,
}) => {
  const [copied, setCopied] = useState(false);
  const isDirty = !isBinary && tab.content !== tab.savedContent;

  const handleCopy = async () => {
    try {
      await navigator.clipboard.writeText(tab.content);
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    } catch {
      // Ignore clipboard failures
    }
  };

  const downloadHref =
    isBinary && tab.content
      ? `data:${tab.mimeType || (isPdf ? "application/pdf" : "application/octet-stream")};base64,${tab.content}`
      : null;

  return (
    <div className="px-3 py-2 border-b border-[#1b2230] bg-[#0a0f18] flex items-center justify-between gap-3">
      <div className="flex items-center gap-2 min-w-0">
        {isImage && <ImageIcon className="w-3.5 h-3.5 text-blue-400 shrink-0" />}
        {isPdf && <FileText className="w-3.5 h-3.5 text-rose-400 shrink-0" />}
        <span className="text-xs font-mono text-zinc-300 truncate">
          {tab.path}
        </span>
        {isDirty && !isReadOnly && (
          <span className="text-[10px] font-mono px-1.5 py-0.2 rounded bg-amber-500/15 text-amber-300 border border-amber-500/30">
            unsaved
          </span>
        )}
        {tab.isDeleted && (
          <span className="text-[10px] font-mono px-1.5 py-0.2 rounded bg-rose-500/15 text-rose-300 border border-rose-500/30">
            deleted in workspace
          </span>
        )}
      </div>

      <div className="flex items-center gap-2 shrink-0">
        {isReadOnly && !isBinary && (
          <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded bg-amber-500/10 border border-amber-500/25 text-[10px] font-mono text-amber-300">
            <Lock className="w-3 h-3" />
            Read-only during active run
          </span>
        )}

        {isBinary ? (
          downloadHref && (
            <a
              href={downloadHref}
              download={tab.name}
              className="px-2.5 py-1 rounded bg-[#121926] hover:bg-[#192335] border border-[#222f46] text-[11px] text-zinc-200 inline-flex items-center gap-1 transition-colors"
              title="Download file"
            >
              <Download className="w-3 h-3" />
              <span>Download</span>
            </a>
          )
        ) : (
          <>
            <button
              type="button"
              onClick={handleCopy}
              className="px-2 py-1 rounded bg-[#121926] hover:bg-[#192335] border border-[#222f46] text-[11px] text-zinc-300 inline-flex items-center gap-1 transition-colors"
              title="Copy file content"
            >
              {copied ? (
                <>
                  <Check className="w-3 h-3 text-emerald-400" />
                  <span>Copied</span>
                </>
              ) : (
                <>
                  <Copy className="w-3 h-3" />
                  <span>Copy</span>
                </>
              )}
            </button>

            <button
              type="button"
              onClick={onSave}
              disabled={isReadOnly || !isDirty || tab.isSaving || tab.isDeleted}
              className="px-2.5 py-1 rounded bg-blue-600 hover:bg-blue-500 disabled:opacity-40 disabled:hover:bg-blue-600 text-white text-[11px] font-semibold inline-flex items-center gap-1 transition-colors"
              title={
                isReadOnly
                  ? "Editing locked while agent run is active"
                  : "Save file to workspace (Ctrl/Cmd+S)"
              }
            >
              {tab.isSaving ? (
                <Loader2 className="w-3 h-3 animate-spin" />
              ) : (
                <Save className="w-3 h-3" />
              )}
              <span>Save</span>
            </button>
          </>
        )}
      </div>
    </div>
  );
};
