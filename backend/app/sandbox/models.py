"""
Unified sandbox tool schemas, SandboxToolResult envelope, and infrastructure exceptions.

Imports canonical shared DTOs from app.schemas.sandbox when available (merged
backend), with identical Pydantic definitions as fallback for standalone usage.
Separates recoverable tool errors (is_error=True in SandboxToolResult so the LLM
can inspect error_message and self-correct) from genuine SandboxInfrastructureError
failures (dead VM, unreachable E2B daemon, S3 transport failures).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Optional
from pydantic import BaseModel, Field


class SandboxInfrastructureError(RuntimeError):
    """
    Raised when the sandbox runtime or storage backend itself is unreachable
    or corrupted (distinct from recoverable user/agent tool errors).
    """


try:
    from app.schemas.sandbox import (  # type: ignore[import-not-found]
        ArtifactDelta,
        EditFileArgs,
        ExecuteCommandArgs,
        FindFilesArgs,
        GrepArgs,
        ListFilesArgs,
        ReadFileArgs,
        SandboxToolResult,
        WriteFileArgs,
    )
except ImportError:

    class ArtifactDelta(BaseModel):  # type: ignore[no-redef]
        """Single filesystem mutation returned by sandbox tools."""

        path: str
        action: Literal["created", "modified", "deleted"]
        size_bytes: int = 0
        mime_type: Optional[str] = None

    class SandboxToolResult(BaseModel):  # type: ignore[no-redef]
        """
        Unified return envelope for ALL sandbox tools (shell, file ops, search).

        - Non-shell tools set exit_code=None.
        - Recoverable errors (PermissionError, FileNotFoundError, non-zero exit,
          timeout, edit mismatch) set is_error=True so Pydantic AI passes the
          error back to the LLM for self-correction.
        """

        output: Any = None
        exit_code: Optional[int] = None
        artifacts_changed: list[ArtifactDelta] = Field(default_factory=list)
        log_path: Optional[str] = None
        is_error: bool = False
        error_message: Optional[str] = None

    class ExecuteCommandArgs(BaseModel):  # type: ignore[no-redef]
        command: str = Field(description="Shell command to execute inside /workspace.")
        timeout_seconds: int = Field(
            default=120,
            ge=1,
            le=900,
            description="Max execution time in seconds.",
        )
        working_directory: str = Field(
            default="/workspace",
            description="Working directory inside /workspace.",
        )

    class ReadFileArgs(BaseModel):  # type: ignore[no-redef]
        path: str = Field(description="Path inside /workspace to read.")
        start_line: Optional[int] = Field(
            default=None,
            ge=1,
            description="Start line (1-indexed).",
        )
        end_line: Optional[int] = Field(
            default=None,
            ge=1,
            description="End line (inclusive).",
        )

    class WriteFileArgs(BaseModel):  # type: ignore[no-redef]
        path: str = Field(description="Path inside /workspace to create or overwrite.")
        content: str = Field(description="Full text contents to write.")

    class EditFileArgs(BaseModel):  # type: ignore[no-redef]
        path: str = Field(description="Path inside /workspace to edit.")
        target: str = Field(description="Exact contiguous block to find and replace.")
        replacement: str = Field(description="Replacement block.")

    class ListFilesArgs(BaseModel):  # type: ignore[no-redef]
        directory: str = Field(default=".", description="Directory relative to /workspace.")
        recursive: bool = Field(default=False, description="Recurse into subdirectories.")

    class GrepArgs(BaseModel):  # type: ignore[no-redef]
        pattern: str = Field(description="Regex or literal text pattern to search for.")
        path: str = Field(default=".", description="Subdirectory or file inside /workspace.")
        include_glob: Optional[str] = Field(
            default=None,
            description="Optional filename filter (e.g. '*.py').",
        )

    class FindFilesArgs(BaseModel):  # type: ignore[no-redef]
        glob_pattern: str = Field(
            description="Glob pattern relative to /workspace (e.g. '**/*.ts')."
        )


class ToolCallRequest(BaseModel):
    """Normalized deferred tool call emitted by Pydantic AI ExternalToolset."""

    tool_call_id: str
    tool_name: str
    args: dict[str, Any] = Field(default_factory=dict)

    def summary(self) -> str:
        """Concise human-readable summary for tool.started SSE events."""
        if self.tool_name == "execute_command":
            cmd = str(self.args.get("command", "")).strip()
            short = cmd[:80] + ("..." if len(cmd) > 80 else "")
            return f"Running command: {short}"
        if self.tool_name in ("read_file", "write_file", "edit_file"):
            return f"{self.tool_name.replace('_', ' ').title()}: {self.args.get('path', '')}"
        if self.tool_name == "list_files":
            return f"Listing files in {self.args.get('directory', '.')}"
        if self.tool_name == "grep":
            return f"Searching for '{self.args.get('pattern', '')}' in {self.args.get('path', '.')}"
        if self.tool_name == "find_files":
            return f"Finding files matching '{self.args.get('glob_pattern', '*')}'"
        return f"Executing {self.tool_name}"

    def display_command(self) -> str:
        """Readable command or action label for approval prompts."""
        if self.tool_name == "execute_command":
            return str(self.args.get("command", ""))
        return f"{self.tool_name}({self.args})"


class SandboxInfo(BaseModel):
    """Metadata describing an initialized sandbox instance."""

    sandbox_id: str
    workspace_id: str
    status: str = "warm_ready"


@dataclass
class WorkspaceFileEntry:
    """File or directory entry returned from sandbox or snapshot browsing."""

    path: str
    is_dir: bool = False
    size_bytes: int = 0
    mime_type: Optional[str] = None


@dataclass
class ExecHandle:
    """Handle representing an in-flight sandbox tool execution."""

    tool_call: ToolCallRequest
    run_id: str
    turn_index: int
    handle_id: str
    metadata: dict[str, Any] = field(default_factory=dict)
