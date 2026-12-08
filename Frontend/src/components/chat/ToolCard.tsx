import React from "react";
import {
  CheckCircle2,
  FileCode2,
  FolderTree,
  Loader2,
  Search,
  Wrench,
  XCircle,
} from "lucide-react";
import { ToolActivityCard } from "../../types/chat";

interface ToolCardProps {
  card: ToolActivityCard;
}

function getToolIcon(toolName: string) {
  const lower = toolName.toLowerCase();
  if (lower.includes("read") || lower.includes("write") || lower.includes("edit") || lower.includes("file")) {
    return <FileCode2 className="w-3.5 h-3.5 text-blue-400" />;
  }
  if (lower.includes("list") || lower.includes("tree")) {
    return <FolderTree className="w-3.5 h-3.5 text-indigo-400" />;
  }
  if (lower.includes("search") || lower.includes("grep")) {
    return <Search className="w-3.5 h-3.5 text-cyan-400" />;
  }
  return <Wrench className="w-3.5 h-3.5 text-zinc-300" />;
}

export const ToolCard: React.FC<ToolCardProps> = ({ card }) => {
  return (
    <div className="flex items-center justify-between gap-3 px-3 py-2 rounded-lg border border-[#1d2738] bg-[#0b1019] text-xs">
      <div className="flex items-center gap-2.5 min-w-0">
        <div className="w-6 h-6 rounded-md bg-[#121a28] border border-[#202c41] flex items-center justify-center shrink-0">
          {getToolIcon(card.tool)}
        </div>
        <div className="min-w-0">
          <div className="flex items-center gap-2">
            <span className="font-mono text-[11px] font-medium text-zinc-200">
              {card.tool}
            </span>
            {card.exitCode !== null && (
              <span
                className={`px-1.5 py-0.2 rounded text-[10px] font-mono border ${
                  card.exitCode === 0
                    ? "bg-emerald-500/10 text-emerald-300 border-emerald-500/25"
                    : "bg-rose-500/10 text-rose-300 border-rose-500/25"
                }`}
              >
                exit {card.exitCode}
              </span>
            )}
            {typeof card.durationMs === "number" && (
              <span className="text-[10px] font-mono text-zinc-500">
                {card.durationMs}ms
              </span>
            )}
          </div>
          <p className="text-[11px] text-zinc-400 truncate mt-0.5">
            {card.summary}
          </p>
        </div>
      </div>

      <div className="shrink-0">
        {card.status === "running" ? (
          <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full bg-blue-500/10 border border-blue-500/25 text-[10px] font-mono text-blue-300">
            <Loader2 className="w-3 h-3 animate-spin" />
            Running
          </span>
        ) : card.status === "error" ? (
          <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full bg-rose-500/10 border border-rose-500/25 text-[10px] font-mono text-rose-300">
            <XCircle className="w-3 h-3" />
            Failed
          </span>
        ) : (
          <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full bg-emerald-500/10 border border-emerald-500/25 text-[10px] font-mono text-emerald-300">
            <CheckCircle2 className="w-3 h-3" />
            Done
          </span>
        )}
      </div>
    </div>
  );
};
