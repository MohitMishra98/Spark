"""Shared sandbox tool and artifact delta schemas matching docs/AGENT_PYDANTIC_AI.md."""

from typing import Any, Literal, Optional

from pydantic import BaseModel, Field


class ArtifactDelta(BaseModel):
    """Single filesystem mutation returned by sandbox tools."""

    path: str
    action: Literal["created", "modified", "deleted"]
    size_bytes: int = 0
    mime_type: Optional[str] = None


class SandboxToolResult(BaseModel):
    """Unified return envelope for all sandbox tools."""

    output: Any = None
    exit_code: Optional[int] = None
    artifacts_changed: list[ArtifactDelta] = Field(default_factory=list)
    log_path: Optional[str] = None
    is_error: bool = False
    error_message: Optional[str] = None


class ExecuteCommandArgs(BaseModel):
    command: str = Field(description="Shell command to execute inside /workspace.")
    timeout_seconds: int = Field(default=120, ge=1, le=900, description="Max execution time in seconds.")
    working_directory: str = Field(default="/workspace", description="Working directory inside /workspace.")


class ReadFileArgs(BaseModel):
    path: str = Field(description="Path inside /workspace to read.")
    start_line: Optional[int] = Field(default=None, ge=1, description="Start line (1-indexed).")
    end_line: Optional[int] = Field(default=None, ge=1, description="End line (inclusive).")


class WriteFileArgs(BaseModel):
    path: str = Field(description="Path inside /workspace to create or overwrite.")
    content: str = Field(description="Full text contents to write.")


class EditFileArgs(BaseModel):
    path: str = Field(description="Path inside /workspace to edit.")
    target: str = Field(description="Exact contiguous block to find and replace.")
    replacement: str = Field(description="Replacement block.")


class ListFilesArgs(BaseModel):
    directory: str = Field(default=".", description="Directory relative to /workspace.")
    recursive: bool = Field(default=False, description="Recurse into subdirectories.")


class GrepArgs(BaseModel):
    pattern: str = Field(description="Regex or literal text pattern to search for.")
    path: str = Field(default=".", description="Subdirectory or file inside /workspace.")
    include_glob: Optional[str] = Field(default=None, description="Optional filename filter (e.g. '*.py').")


class FindFilesArgs(BaseModel):
    glob_pattern: str = Field(description="Glob pattern relative to /workspace (e.g. '**/*.ts').")
