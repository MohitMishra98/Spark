import React from "react";
import { ArrowLeft, Cpu, LogIn, LogOut, Radio, WifiOff } from "lucide-react";
import { isActiveRunStatus, RunStatus } from "../../types/chat";
import { ModelTier } from "../../types/api";

interface HeaderProps {
  chatTitle: string | null;
  runStatus: RunStatus;
  isConnected: boolean;
  isReconnecting: boolean;
  modelTier: ModelTier;
  onChangeModelTier: (tier: ModelTier) => void;
  onBackToLanding: () => void;
  mobilePane: "chat" | "workspace";
  onChangeMobilePane: (pane: "chat" | "workspace") => void;
  promptTokens?: number;
  completionTokens?: number;
  userEmail?: string | null;
  onOpenAuth?: () => void;
  onSignOut?: () => void;
}

function getStatusBadgeClass(status: RunStatus): string {
  switch (status) {
    case "completed":
      return "bg-emerald-500/10 text-emerald-300 border-emerald-500/30";
    case "failed":
      return "bg-rose-500/10 text-rose-300 border-rose-500/30";
    case "cancelled":
      return "bg-zinc-700/40 text-zinc-300 border-zinc-600/50";
    case "waiting_for_approval":
      return "bg-amber-500/10 text-amber-300 border-amber-500/30";
    case "queued":
    case "initializing":
    case "executing":
      return "bg-blue-500/10 text-blue-300 border-blue-500/30";
    default:
      return "bg-[#111722] text-zinc-400 border-[#212b3d]";
  }
}

export const Header: React.FC<HeaderProps> = ({
  chatTitle,
  runStatus,
  isConnected,
  isReconnecting,
  modelTier,
  onChangeModelTier,
  onBackToLanding,
  mobilePane,
  onChangeMobilePane,
  promptTokens = 0,
  completionTokens = 0,
  userEmail,
  onOpenAuth,
  onSignOut,
}) => {
  const active = isActiveRunStatus(runStatus);

  return (
    <header className="h-13 px-4 border-b border-[#1b2230] bg-[#090d15] flex items-center justify-between gap-3 shrink-0">
      <div className="flex items-center gap-3 min-w-0">
        <button
          type="button"
          onClick={onBackToLanding}
          className="inline-flex items-center gap-2 text-zinc-300 hover:text-white transition-colors shrink-0"
          title="Back to Spark overview"
        >
          <div className="w-7 h-7 rounded-md bg-gradient-to-br from-blue-500 to-indigo-600 flex items-center justify-center shadow-sm shadow-blue-500/20">
            <svg
              className="w-4 h-4 text-white"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              strokeWidth="2.5"
              strokeLinecap="round"
              strokeLinejoin="round"
            >
              <polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2" />
            </svg>
          </div>
          <span className="text-sm font-bold tracking-tight text-white font-display hidden sm:inline">
            Spark
          </span>
          <ArrowLeft className="w-3.5 h-3.5 text-zinc-500" />
        </button>

        <div className="h-4 w-px bg-[#1f293b] hidden sm:block" />

        <h1 className="text-xs sm:text-sm font-semibold text-white truncate font-display">
          {chatTitle ?? "No chat selected"}
        </h1>

        <span
          className={`hidden md:inline-flex items-center gap-1.5 px-2 py-0.5 rounded-full border text-[10px] font-mono ${getStatusBadgeClass(
            runStatus
          )}`}
        >
          {active && (
            <span className="w-1.5 h-1.5 rounded-full bg-current animate-pulse" />
          )}
          <span>{runStatus}</span>
        </span>
      </div>

      {/* Mobile pane switch */}
      <div className="flex lg:hidden items-center p-0.5 rounded-lg bg-[#0d131f] border border-[#1d2738]">
        <button
          type="button"
          onClick={() => onChangeMobilePane("chat")}
          className={`px-2.5 py-1 rounded-md text-[11px] font-medium transition-colors ${
            mobilePane === "chat"
              ? "bg-blue-600 text-white"
              : "text-zinc-400 hover:text-white"
          }`}
        >
          Agent
        </button>
        <button
          type="button"
          onClick={() => onChangeMobilePane("workspace")}
          className={`px-2.5 py-1 rounded-md text-[11px] font-medium transition-colors ${
            mobilePane === "workspace"
              ? "bg-blue-600 text-white"
              : "text-zinc-400 hover:text-white"
          }`}
        >
          Files
        </button>
      </div>

      <div className="hidden sm:flex items-center gap-3 shrink-0">
        {(promptTokens > 0 || completionTokens > 0) && (
          <span className="text-[10px] font-mono text-zinc-400 px-2 py-0.5 rounded bg-[#101622] border border-[#1d2738]">
            {(promptTokens + completionTokens).toLocaleString()} tok
          </span>
        )}

        <label className="flex items-center gap-1.5 text-[11px] text-zinc-400">
          <Cpu className="w-3.5 h-3.5 text-zinc-500" />
          <select
            value={modelTier}
            disabled={active}
            onChange={(e) => onChangeModelTier(e.target.value as ModelTier)}
            className="bg-[#0e1420] border border-[#202b3e] rounded px-2 py-1 text-[11px] font-mono text-zinc-200 focus:outline-none focus:border-blue-500 disabled:opacity-50"
            aria-label="Model tier"
          >
            <option value="default">tier: default</option>
            <option value="reasoning">tier: reasoning</option>
            <option value="fast">tier: fast</option>
          </select>
        </label>

        <div
          className={`inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full border text-[10px] font-mono ${
            isConnected
              ? "bg-emerald-500/10 border-emerald-500/25 text-emerald-300"
              : isReconnecting
                ? "bg-amber-500/10 border-amber-500/25 text-amber-300"
                : "bg-[#101622] border-[#1f293b] text-zinc-400"
          }`}
        >
          {isConnected ? (
            <>
              <Radio className="w-3 h-3 animate-pulse" />
              <span>SSE Live</span>
            </>
          ) : isReconnecting ? (
            <>
              <WifiOff className="w-3 h-3" />
              <span>Reconnecting</span>
            </>
          ) : (
            <span>Stream Idle</span>
          )}
        </div>

        {userEmail ? (
          <div className="flex items-center gap-1.5 pl-2 border-l border-[#1f293b]">
            <span className="text-[11px] font-mono text-zinc-400 max-w-[130px] truncate">
              {userEmail}
            </span>
            {onSignOut && (
              <button
                type="button"
                onClick={onSignOut}
                className="p-1 rounded hover:bg-[#141b29] text-zinc-400 hover:text-white transition-colors"
                title="Sign out"
                aria-label="Sign out"
              >
                <LogOut className="w-3.5 h-3.5" />
              </button>
            )}
          </div>
        ) : (
          onOpenAuth && (
            <button
              type="button"
              onClick={onOpenAuth}
              className="inline-flex items-center gap-1 px-2.5 py-1 rounded bg-[#141b29] hover:bg-[#1c2638] border border-[#232e42] text-[11px] text-zinc-200 font-medium transition-colors"
            >
              <LogIn className="w-3 h-3 text-blue-400" />
              <span>Sign in</span>
            </button>
          )
        )}
      </div>
    </header>
  );
};
