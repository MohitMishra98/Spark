"""
Collision-free command log offloading and bounded excerpt formatting.

Full stdout/stderr from execute_command is written to:
    /workspace/.spark/logs/{run_id}_t{turn_index}_{sanitized_tool_call_id}.log
so parallel shell calls in the same turn never overwrite each other.
"""

from __future__ import annotations

import re
from pathlib import Path

from app.sandbox.path_guard import WORKSPACE_ROOT

MAX_EXCERPT_BYTES = 8192
_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_.-]")


def sanitize_log_component(value: str) -> str:
    """Sanitize an identifier for safe use inside a log filename."""
    cleaned = _SAFE_ID_RE.sub("_", str(value)).strip("._")
    return cleaned or "unknown"


def build_log_relative_path(
    run_id: str,
    turn_index: int,
    tool_call_id: str,
) -> str:
    """Build the workspace-relative log path under .spark/logs/."""
    safe_run = sanitize_log_component(run_id)
    safe_call = sanitize_log_component(tool_call_id)
    return f".spark/logs/{safe_run}_t{int(turn_index)}_{safe_call}.log"


def build_log_absolute_path(
    run_id: str,
    turn_index: int,
    tool_call_id: str,
    workspace_root: Path | str = WORKSPACE_ROOT,
) -> Path:
    """Build the absolute filesystem path for an offloaded command log."""
    root = Path(workspace_root)
    return root / build_log_relative_path(run_id, turn_index, tool_call_id)


def format_log_contents(command: str, exit_code: int | None, stdout: str, stderr: str) -> str:
    """Format full command execution output for persistent log storage."""
    parts = [
        f"$ {command}",
        f"exit_code: {exit_code}",
        "--- STDOUT ---",
        stdout or "",
        "--- STDERR ---",
        stderr or "",
    ]
    return "\n".join(parts) + "\n"


def truncate_excerpt(text: str, max_bytes: int = MAX_EXCERPT_BYTES) -> str:
    """
    Return a bounded head/tail excerpt up to max_bytes UTF-8 bytes.

    Preserves both the beginning (command context/initial errors) and end
    (final summary/stacktrace) when output exceeds max_bytes.
    """
    if not text:
        return ""
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) <= max_bytes:
        return text

    marker = "\n... [truncated; full output saved to log_path] ...\n"
    marker_bytes = len(marker.encode("utf-8"))
    remaining = max(0, max_bytes - marker_bytes)
    head_budget = remaining // 2
    tail_budget = remaining - head_budget

    head = encoded[:head_budget].decode("utf-8", errors="ignore")
    tail = encoded[-tail_budget:].decode("utf-8", errors="ignore") if tail_budget > 0 else ""
    return f"{head}{marker}{tail}"


def write_command_log(
    workspace_root: Path | str,
    run_id: str,
    turn_index: int,
    tool_call_id: str,
    command: str,
    exit_code: int | None,
    stdout: str,
    stderr: str,
) -> str:
    """
    Write full command stdout/stderr to .spark/logs/ and return the workspace-relative log path.
    """
    rel_path = build_log_relative_path(run_id, turn_index, tool_call_id)
    abs_path = Path(workspace_root) / rel_path
    abs_path.parent.mkdir(parents=True, exist_ok=True)
    abs_path.write_text(
        format_log_contents(command=command, exit_code=exit_code, stdout=stdout, stderr=stderr),
        encoding="utf-8",
    )
    return f"/workspace/{rel_path}"
