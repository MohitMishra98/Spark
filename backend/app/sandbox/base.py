"""
Abstract interfaces for sandbox instances and sandbox lifecycle managers.
"""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from typing import Optional

from app.sandbox.models import (
    ExecHandle,
    SandboxToolResult,
    ToolCallRequest,
    WorkspaceFileEntry,
)


class SandboxInstance(ABC):
    """
    Abstract execution handle for a single 1:1 chat-bound sandbox.

    Supports start_tool / wait_tool / kill_process for cancellable execution,
    plus tar archive export/import and direct file access for WorkspaceStorage.
    """

    sandbox_id: str
    workspace_id: str
    status: str

    @abstractmethod
    async def start_tool(
        self,
        tool_call: ToolCallRequest,
        run_id: str,
        turn_index: int,
    ) -> ExecHandle:
        """Start executing a deferred tool call and return a cancellable ExecHandle."""

    @abstractmethod
    async def wait_tool(self, handle: ExecHandle) -> SandboxToolResult:
        """Await completion of an ExecHandle and return a SandboxToolResult."""

    @abstractmethod
    async def kill_process(self, handle: ExecHandle) -> None:
        """Terminate an in-flight tool execution immediately."""

    async def execute_tool(
        self,
        tool_call: ToolCallRequest,
        run_id: str,
        turn_index: int,
    ) -> SandboxToolResult:
        """Execute a tool call with cancellation cleanup."""
        handle = await self.start_tool(
            tool_call=tool_call,
            run_id=run_id,
            turn_index=turn_index,
        )
        try:
            return await self.wait_tool(handle)
        except asyncio.CancelledError:
            await self.kill_process(handle)
            raise

    @abstractmethod
    async def export_tar_bytes(self) -> bytes:
        """Export /workspace (excluding DEFAULT_IGNORED_DIRS) as gzipped tar bytes."""

    @abstractmethod
    async def import_tar_bytes(self, archive_bytes: bytes) -> None:
        """Hydrate /workspace from gzipped tar bytes."""

    @abstractmethod
    async def write_workspace_file(self, rel_path: str, content: str) -> None:
        """Write a file directly inside /workspace (used for WarmReady user edits)."""

    @abstractmethod
    async def read_workspace_file(self, rel_path: str) -> str:
        """Read a file directly from /workspace."""

    @abstractmethod
    async def list_workspace_files(self, rel_path: str = ".") -> list[WorkspaceFileEntry]:
        """List files inside /workspace."""

    @abstractmethod
    async def pause(self) -> None:
        """Pause the underlying sandbox while retaining state."""

    @abstractmethod
    async def kill(self) -> None:
        """Permanently destroy the sandbox."""


class SandboxManager(ABC):
    """Abstract lifecycle manager for provisioning, resuming, pausing, and destroying sandboxes."""

    @abstractmethod
    async def provision_or_resume_sandbox(
        self,
        chat_id: str,
        workspace_id: str,
        hint_sandbox_id: Optional[str] = None,
    ) -> SandboxInstance:
        """Provision a fresh sandbox or resume an existing paused sandbox and hydrate /workspace."""

    @abstractmethod
    async def get_or_resume_sandbox(
        self,
        chat_id: str,
        workspace_id: str,
        hint_sandbox_id: Optional[str] = None,
    ) -> SandboxInstance:
        """Return a live WarmReady sandbox, resuming from paused state or re-hydrating if needed."""

    @abstractmethod
    async def pause_sandbox(
        self,
        chat_id: str,
        workspace_id: str,
        sandbox_id: str,
    ) -> None:
        """Snapshot workspace state and pause the sandbox."""

    @abstractmethod
    async def destroy_sandbox(self, sandbox_id: str) -> None:
        """Terminate and remove the sandbox."""
