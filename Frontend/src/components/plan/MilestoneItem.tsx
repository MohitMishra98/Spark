import React from "react";
import { Check, Circle, Loader2, X } from "lucide-react";
import { PlanStepDTO } from "../../types/events";

interface MilestoneItemProps {
  step: PlanStepDTO;
}

export const MilestoneItem: React.FC<MilestoneItemProps> = ({ step }) => {
  const isCompleted = step.status === "completed";
  const isExecuting = step.status === "executing";
  const isFailed = step.status === "failed";

  return (
    <div className="flex items-start gap-2.5 text-xs">
      <div
        className={`w-5 h-5 rounded-full flex items-center justify-center shrink-0 mt-0.5 border ${
          isCompleted
            ? "bg-emerald-500/20 border-emerald-500/40 text-emerald-400"
            : isExecuting
              ? "bg-blue-500/20 border-blue-500/40 text-blue-400"
              : isFailed
                ? "bg-rose-500/20 border-rose-500/40 text-rose-400"
                : "bg-[#121824] border-[#243045] text-zinc-500"
        }`}
      >
        {isCompleted ? (
          <Check className="w-3 h-3 stroke-[2.5]" />
        ) : isExecuting ? (
          <Loader2 className="w-3 h-3 animate-spin" />
        ) : isFailed ? (
          <X className="w-3 h-3 stroke-[2.5]" />
        ) : (
          <Circle className="w-2 h-2 fill-current" />
        )}
      </div>

      <div className="flex-1 min-w-0">
        <div className="flex items-center justify-between gap-2">
          <span
            className={`leading-snug ${
              isCompleted
                ? "text-zinc-300"
                : isExecuting
                  ? "text-white font-medium"
                  : isFailed
                    ? "text-rose-300"
                    : "text-zinc-400"
            }`}
          >
            {step.description}
          </span>
          <span
            className={`text-[10px] font-mono shrink-0 px-1.5 py-0.2 rounded border ${
              isCompleted
                ? "text-emerald-300 bg-emerald-500/10 border-emerald-500/20"
                : isExecuting
                  ? "text-blue-300 bg-blue-500/10 border-blue-500/25"
                  : isFailed
                    ? "text-rose-300 bg-rose-500/10 border-rose-500/25"
                    : "text-zinc-500 bg-[#101622] border-[#1f2a3d]"
            }`}
          >
            {step.status}
          </span>
        </div>
      </div>
    </div>
  );
};
