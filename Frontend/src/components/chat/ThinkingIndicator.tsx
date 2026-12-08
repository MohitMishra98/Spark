import React from "react";
import { Loader2 } from "lucide-react";

interface ThinkingIndicatorProps {
  message?: string;
}

export const ThinkingIndicator: React.FC<ThinkingIndicatorProps> = ({
  message,
}) => {
  return (
    <div className="flex items-center gap-2.5 px-3 py-2 rounded-lg bg-[#0d1420] border border-[#1d283b] text-xs text-zinc-300">
      <Loader2 className="w-3.5 h-3.5 text-blue-400 animate-spin shrink-0" />
      <span className="truncate font-mono text-[11px] text-zinc-300">
        {message || "Spark agent is working…"}
      </span>
    </div>
  );
};
