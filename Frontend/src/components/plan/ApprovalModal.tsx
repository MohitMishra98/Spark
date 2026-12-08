import React, { useState } from "react";
import { Check, Loader2, ShieldAlert, X } from "lucide-react";
import { PendingApproval } from "../../types/chat";

interface ApprovalModalProps {
  approval: PendingApproval | null;
  onDecision: (
    action: "approve" | "reject",
    approvalId: string,
    message?: string
  ) => Promise<void>;
}

export const ApprovalModal: React.FC<ApprovalModalProps> = ({
  approval,
  onDecision,
}) => {
  const [note, setNote] = useState("");
  const [submitting, setSubmitting] = useState<"approve" | "reject" | null>(
    null
  );

  if (!approval) return null;

  const handleAction = async (action: "approve" | "reject") => {
    setSubmitting(action);
    try {
      await onDecision(
        action,
        approval.approvalId,
        note.trim() || undefined
      );
      setNote("");
    } finally {
      setSubmitting(null);
    }
  };

  return (
    <div className="mx-4 my-2 p-3.5 rounded-xl bg-amber-500/10 border border-amber-500/35 shadow-lg">
      <div className="flex items-center justify-between gap-2 mb-1.5">
        <div className="flex items-center gap-2">
          <ShieldAlert className="w-4 h-4 text-amber-400 shrink-0" />
          <span className="text-xs font-semibold text-amber-200">
            Approval required · {approval.tool}
          </span>
        </div>
        {approval.stepId !== null && (
          <span className="text-[10px] font-mono text-amber-300/80">
            Step #{approval.stepId}
          </span>
        )}
      </div>

      <p className="text-xs text-zinc-200 leading-relaxed mb-2">
        {approval.reason}
      </p>

      <div className="px-2.5 py-1.5 rounded-md bg-[#080c13] border border-[#1f293b] font-mono text-[11px] text-amber-100 overflow-x-auto mb-3">
        {approval.command}
      </div>

      <input
        type="text"
        value={note}
        onChange={(e) => setNote(e.target.value)}
        placeholder="Optional note for the agent..."
        className="w-full px-2.5 py-1.5 rounded-md bg-[#080c13] border border-[#212c3f] text-xs text-white placeholder-zinc-500 focus:outline-none focus:border-amber-400 mb-2.5"
      />

      <div className="flex items-center gap-2">
        <button
          type="button"
          disabled={submitting !== null}
          onClick={() => handleAction("approve")}
          className="flex-1 py-1.5 px-3 rounded-md bg-emerald-600 hover:bg-emerald-500 disabled:opacity-50 text-white text-xs font-semibold transition-colors inline-flex items-center justify-center gap-1.5"
        >
          {submitting === "approve" ? (
            <Loader2 className="w-3.5 h-3.5 animate-spin" />
          ) : (
            <Check className="w-3.5 h-3.5" />
          )}
          <span>Approve</span>
        </button>
        <button
          type="button"
          disabled={submitting !== null}
          onClick={() => handleAction("reject")}
          className="flex-1 py-1.5 px-3 rounded-md bg-rose-600/80 hover:bg-rose-500 disabled:opacity-50 text-white text-xs font-semibold transition-colors inline-flex items-center justify-center gap-1.5"
        >
          {submitting === "reject" ? (
            <Loader2 className="w-3.5 h-3.5 animate-spin" />
          ) : (
            <X className="w-3.5 h-3.5" />
          )}
          <span>Reject</span>
        </button>
      </div>
    </div>
  );
};
