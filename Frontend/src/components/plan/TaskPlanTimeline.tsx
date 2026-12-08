import React, { useState } from "react";
import { ChevronDown, ChevronRight, ListChecks } from "lucide-react";
import { PlanStepDTO } from "../../types/events";
import { MilestoneItem } from "./MilestoneItem";

interface TaskPlanTimelineProps {
  steps: PlanStepDTO[];
  revision: number;
}

export const TaskPlanTimeline: React.FC<TaskPlanTimelineProps> = ({
  steps,
  revision,
}) => {
  const [collapsed, setCollapsed] = useState(false);

  if (steps.length === 0) {
    return null;
  }

  const completedCount = steps.filter((s) => s.status === "completed").length;

  return (
    <div className="border-b border-[#1b2230] bg-[#0a0f18]">
      <button
        type="button"
        onClick={() => setCollapsed((v) => !v)}
        className="w-full px-4 py-2.5 flex items-center justify-between text-left hover:bg-[#0e1522] transition-colors"
      >
        <div className="flex items-center gap-2">
          {collapsed ? (
            <ChevronRight className="w-3.5 h-3.5 text-zinc-400" />
          ) : (
            <ChevronDown className="w-3.5 h-3.5 text-zinc-400" />
          )}
          <ListChecks className="w-3.5 h-3.5 text-blue-400" />
          <span className="text-xs font-semibold text-white font-display">
            Task Plan
          </span>
          {revision > 0 && (
            <span className="text-[10px] font-mono text-zinc-500">
              v{revision}
            </span>
          )}
        </div>
        <span className="text-[11px] font-mono text-zinc-400">
          {completedCount}/{steps.length} done
        </span>
      </button>

      {!collapsed && (
        <div className="px-4 pb-3 space-y-2 max-h-48 overflow-y-auto">
          {steps.map((step) => (
            <MilestoneItem key={step.id} step={step} />
          ))}
        </div>
      )}
    </div>
  );
};
