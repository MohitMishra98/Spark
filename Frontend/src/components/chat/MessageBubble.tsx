import React from "react";
import { Bot, User, Info } from "lucide-react";

interface MessageBubbleProps {
  role: "user" | "assistant" | "system";
  content: string;
  timestamp?: string;
  isStreaming?: boolean;
  attempt?: number;
}

function renderInlineSegments(text: string): React.ReactNode[] {
  // Split inline code (`...`) and bold (**...**) safely without dangerouslySetInnerHTML
  const parts = text.split(/(`[^`]+`|\*\*[^*]+\*\*)/g);
  return parts.map((part, idx) => {
    if (part.startsWith("`") && part.endsWith("`") && part.length >= 2) {
      return (
        <code
          key={idx}
          className="px-1.5 py-0.5 rounded bg-[#141b29] border border-[#232f46] text-blue-300 font-mono text-[11px]"
        >
          {part.slice(1, -1)}
        </code>
      );
    }
    if (part.startsWith("**") && part.endsWith("**") && part.length >= 4) {
      return (
        <strong key={idx} className="font-semibold text-white">
          {part.slice(2, -2)}
        </strong>
      );
    }
    return <React.Fragment key={idx}>{part}</React.Fragment>;
  });
}

function renderFormattedContent(content: string): React.ReactNode {
  if (!content) return null;
  const blocks = content.split(/```/g);
  return blocks.map((block, index) => {
    if (index % 2 === 1) {
      const firstNewline = block.indexOf("\n");
      const lang =
        firstNewline > -1 ? block.slice(0, firstNewline).trim() : "";
      const code =
        firstNewline > -1 ? block.slice(firstNewline + 1) : block;
      return (
        <div
          key={index}
          className="my-2 rounded-lg border border-[#1f293b] bg-[#06090f] overflow-hidden"
        >
          {lang && (
            <div className="px-3 py-1 border-b border-[#1b2333] text-[10px] font-mono text-zinc-400 bg-[#0b1019]">
              {lang}
            </div>
          )}
          <pre className="p-3 overflow-x-auto text-[11px] leading-relaxed font-mono text-zinc-200">
            <code>{code}</code>
          </pre>
        </div>
      );
    }

    const lines = block.split("\n");
    return (
      <div key={index} className="space-y-1.5">
        {lines.map((line, lineIdx) => {
          if (!line.trim()) {
            return <div key={lineIdx} className="h-1" />;
          }
          if (line.startsWith("### ")) {
            return (
              <h4
                key={lineIdx}
                className="text-xs font-semibold text-white pt-1 font-display"
              >
                {renderInlineSegments(line.slice(4))}
              </h4>
            );
          }
          if (line.startsWith("## ") || line.startsWith("# ")) {
            const offset = line.startsWith("## ") ? 3 : 2;
            return (
              <h3
                key={lineIdx}
                className="text-sm font-semibold text-white pt-1 font-display"
              >
                {renderInlineSegments(line.slice(offset))}
              </h3>
            );
          }
          if (/^\s*[-*]\s+/.test(line)) {
            const clean = line.replace(/^\s*[-*]\s+/, "");
            return (
              <div key={lineIdx} className="flex items-start gap-2 pl-1">
                <span className="text-blue-400 mt-1 text-[10px]">•</span>
                <span className="flex-1">{renderInlineSegments(clean)}</span>
              </div>
            );
          }
          return (
            <p key={lineIdx} className="leading-relaxed">
              {renderInlineSegments(line)}
            </p>
          );
        })}
      </div>
    );
  });
}

export const MessageBubble: React.FC<MessageBubbleProps> = ({
  role,
  content,
  timestamp,
  isStreaming = false,
  attempt,
}) => {
  const isUser = role === "user";
  const isSystem = role === "system";

  return (
    <div
      className={`flex items-start gap-2.5 ${
        isUser ? "flex-row-reverse" : "flex-row"
      }`}
    >
      <div
        className={`w-7 h-7 rounded-lg flex items-center justify-center shrink-0 mt-0.5 border ${
          isUser
            ? "bg-blue-600/20 border-blue-500/40 text-blue-300"
            : isSystem
              ? "bg-amber-500/15 border-amber-500/30 text-amber-300"
              : "bg-[#121926] border-[#222f46] text-emerald-400"
        }`}
      >
        {isUser ? (
          <User className="w-3.5 h-3.5" />
        ) : isSystem ? (
          <Info className="w-3.5 h-3.5" />
        ) : (
          <Bot className="w-3.5 h-3.5" />
        )}
      </div>

      <div
        className={`max-w-[88%] rounded-xl px-3.5 py-2.5 text-xs border ${
          isUser
            ? "bg-blue-600/15 border-blue-500/30 text-zinc-100"
            : isSystem
              ? "bg-amber-500/10 border-amber-500/25 text-amber-100"
              : "bg-[#0e141f] border-[#1d2738] text-zinc-200"
        }`}
      >
        <div className="flex items-center justify-between gap-3 mb-1">
          <span className="text-[10px] font-mono uppercase tracking-wider text-zinc-400">
            {isUser ? "You" : isSystem ? "System" : "Spark Agent"}
            {attempt && attempt > 1 ? ` · Retry #${attempt}` : ""}
          </span>
          <div className="flex items-center gap-2">
            {isStreaming && (
              <span className="inline-flex items-center gap-1 text-[10px] font-mono text-blue-400">
                <span className="w-1.5 h-1.5 rounded-full bg-blue-400 animate-pulse" />
                streaming
              </span>
            )}
            {timestamp && (
              <span className="text-[10px] font-mono text-zinc-500">
                {new Date(timestamp).toLocaleTimeString([], {
                  hour: "2-digit",
                  minute: "2-digit",
                })}
              </span>
            )}
          </div>
        </div>

        <div className="text-xs break-words">
          {content ? (
            renderFormattedContent(content)
          ) : isStreaming ? (
            <span className="text-zinc-400 italic">Thinking…</span>
          ) : null}
        </div>
      </div>
    </div>
  );
};
