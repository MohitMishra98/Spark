import React, { useEffect, useRef } from "react";
import { Sparkles } from "lucide-react";
import {
  ActiveTurnDraft,
  ChatMessage,
  isActiveRunStatus,
  RunStatus,
  ToolActivityCard,
} from "../../types/chat";
import { MessageBubble } from "./MessageBubble";
import { ToolCard } from "./ToolCard";
import { ThinkingIndicator } from "./ThinkingIndicator";

interface ChatTimelineProps {
  messages: ChatMessage[];
  activeTurnMap: Record<number, ActiveTurnDraft>;
  toolCards: ToolActivityCard[];
  runStatus: RunStatus;
  statusMessage: string;
  lastError: string | null;
}

export const ChatTimeline: React.FC<ChatTimelineProps> = ({
  messages,
  activeTurnMap,
  toolCards,
  runStatus,
  statusMessage,
  lastError,
}) => {
  const bottomRef = useRef<HTMLDivElement | null>(null);

  const activeTurns = Object.values(activeTurnMap).sort(
    (a, b) => a.turnIndex - b.turnIndex
  );
  const isRunning = isActiveRunStatus(runStatus);

  useEffect(() => {
    if (typeof bottomRef.current?.scrollIntoView === "function") {
      bottomRef.current.scrollIntoView({ behavior: "smooth" });
    }
  }, [messages.length, activeTurns.length, toolCards.length, statusMessage]);

  if (
    messages.length === 0 &&
    activeTurns.length === 0 &&
    toolCards.length === 0 &&
    !isRunning
  ) {
    return (
      <div className="flex-1 flex flex-col items-center justify-center p-6 text-center">
        <div className="w-10 h-10 rounded-xl bg-blue-500/10 border border-blue-500/25 flex items-center justify-center mb-3">
          <Sparkles className="w-5 h-5 text-blue-400" />
        </div>
        <h3 className="text-sm font-semibold text-white font-display mb-1">
          Start a task in this workspace
        </h3>
        <p className="text-xs text-zinc-400 max-w-xs leading-relaxed">
          Describe what you want Spark to build, analyze, or refactor. Every chat owns an isolated workspace and streams progress here.
        </p>
      </div>
    );
  }

  return (
    <div className="flex-1 overflow-y-auto p-4 space-y-3">
      {messages.map((msg) => (
        <MessageBubble
          key={msg.id}
          role={msg.role}
          content={msg.content}
          timestamp={msg.created_at}
        />
      ))}

      {toolCards.length > 0 && (
        <div className="space-y-1.5 pt-1">
          {toolCards.map((card) => (
            <ToolCard key={card.id} card={card} />
          ))}
        </div>
      )}

      {activeTurns.map((turn) => (
        <MessageBubble
          key={`draft-${turn.turnIndex}-${turn.attempt}`}
          role="assistant"
          content={turn.text}
          isStreaming={!turn.completed}
          attempt={turn.attempt}
        />
      ))}

      {isRunning && <ThinkingIndicator message={statusMessage} />}

      {lastError && runStatus === "failed" && (
        <div className="p-3 rounded-lg bg-rose-500/10 border border-rose-500/30 text-xs text-rose-200">
          <span className="font-semibold">Run failed:</span> {lastError}
        </div>
      )}

      <div ref={bottomRef} />
    </div>
  );
};
