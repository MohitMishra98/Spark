"""
WorkspaceStorage bridge and factory wired by app.main.create_app().

Implements backend-api's `WorkspaceStorageProtocol` on top of our Phase 1
`WorkspaceStorage` drivers (`S3WorkspaceStorage` or `LocalWorkspaceStorage`),
supporting zero-cold-boot snapshot browsing and suspended-VM invalidation on PUT.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any, Optional
from uuid import UUID

from app.sandbox.base import SandboxManager
from app.sandbox.e2b_manager import E2BSandboxManager
from app.sandbox.local_sandbox import LocalSandboxManager
from app.sandbox.manifest import guess_mime_type
from app.sandbox.models import WorkspaceFileEntry
from app.sandbox.path_guard import resolve_virtual_posix_path
from app.sandbox.workspace_storage import (
    LocalWorkspaceStorage,
    S3WorkspaceStorage,
    WorkspaceStorage,
)

try:
    from app.config import settings as _app_settings  # type: ignore[import-not-found]
except ImportError:
    _app_settings = None

try:
    from app.schemas.api import FileNodeDTO  # type: ignore[import-not-found]
except ImportError:
    from pydantic import BaseModel, Field

    class FileNodeDTO(BaseModel):  # type: ignore[no-redef]
        name: str
        path: str
        type: str
        size_bytes: Optional[int] = None
        mime_type: Optional[str] = None
        children: list["FileNodeDTO"] = Field(default_factory=list)


def _entries_to_file_nodes(
    entries: list[WorkspaceFileEntry],
    storage: WorkspaceStorage,
    workspace_id: str,
) -> list[FileNodeDTO]:
    """Convert flat WorkspaceFileEntry items into FileNodeDTOs."""
    nodes: list[FileNodeDTO] = []
    for entry in entries:
        name = PurePosixPath(entry.path).name
        if entry.is_dir:
            nodes.append(
                FileNodeDTO(
                    name=name,
                    path=entry.path,
                    type="directory",
                    children=[],
                )
            )
        else:
            nodes.append(
                FileNodeDTO(
                    name=name,
                    path=entry.path,
                    type="file",
                    size_bytes=entry.size_bytes,
                    mime_type=entry.mime_type or guess_mime_type(entry.path) or "text/plain",
                )
            )
    return nodes


class SparkWorkspaceStorageAdapter:
    """
    Adapter implementing backend-api's WorkspaceStorageProtocol using a
    Phase 1 WorkspaceStorage driver and optional SandboxManager.
    """

    def __init__(
        self,
        backend_storage: WorkspaceStorage,
        sandbox_manager: Optional[SandboxManager] = None,
    ) -> None:
        self.backend_storage = backend_storage
        self.sandbox_manager = sandbox_manager

    async def _build_tree_recursive(
        self,
        workspace_id: str,
        rel_dir: str,
    ) -> list[FileNodeDTO]:
        entries = await self.backend_storage.list_files(workspace_id, rel_dir)
        nodes = _entries_to_file_nodes(entries, self.backend_storage, workspace_id)
        for node in nodes:
            if node.type == "directory":
                node.children = await self._build_tree_recursive(workspace_id, node.path)
        return nodes

    async def list_files(
        self,
        workspace_id: UUID,
        storage_ref: str,
        sandbox_id: Optional[str],
        workspace_status: str,
        path: str = ".",
    ) -> list[FileNodeDTO]:
        """List files from stored snapshot without cold-booting suspended VMs."""
        resolve_virtual_posix_path(path or ".")
        return await self._build_tree_recursive(str(workspace_id), path or ".")

    async def read_file(
        self,
        workspace_id: UUID,
        storage_ref: str,
        sandbox_id: Optional[str],
        workspace_status: str,
        path: str,
    ) -> tuple[str, int, Optional[str]]:
        """Read file text from stored snapshot, returning (content, size_bytes, mime_type)."""
        resolve_virtual_posix_path(path)
        content = await self.backend_storage.read_file(str(workspace_id), path)
        size_bytes = len(content.encode("utf-8"))
        mime_type = guess_mime_type(path) or "text/plain"
        return content, size_bytes, mime_type

    async def write_file(
        self,
        workspace_id: UUID,
        storage_ref: str,
        sandbox_id: Optional[str],
        workspace_status: str,
        path: str,
        content: str,
    ) -> tuple[int, Optional[str], bool]:
        """
        Save direct user edits.
        - If WarmReady with an active sandbox: writes to live sandbox & updates snapshot.
        - If suspended: updates snapshot and returns invalidate_sandbox_id=True.
        """
        resolve_virtual_posix_path(path)
        ws_id = str(workspace_id)
        live_sandbox: Any | None = None
        invalidated = False

        if (
            self.sandbox_manager is not None
            and sandbox_id is not None
            and workspace_status in ("active", "warm_ready", "WarmReady")
        ):
            live_sandbox = await self.sandbox_manager.get_or_resume_sandbox(
                chat_id="",
                workspace_id=ws_id,
                hint_sandbox_id=sandbox_id,
            )

        async def _mark_invalidated(_: str) -> None:
            nonlocal invalidated
            invalidated = True
            if self.sandbox_manager is not None and sandbox_id is not None:
                await self.sandbox_manager.destroy_sandbox(sandbox_id)

        await self.backend_storage.write_file(
            workspace_id=ws_id,
            path=path,
            content=content,
            sandbox=live_sandbox,
            invalidate_sandbox_cb=_mark_invalidated if workspace_status == "suspended" and sandbox_id else None,
        )
        size_bytes = len(content.encode("utf-8"))
        mime_type = guess_mime_type(path) or "text/plain"
        invalidate_flag = invalidated or (workspace_status == "suspended" and sandbox_id is not None)
        return size_bytes, mime_type, invalidate_flag

    async def delete_workspace(
        self,
        workspace_id: UUID,
        storage_ref: str,
        sandbox_id: Optional[str],
    ) -> None:
        """Destroy any active/paused sandbox and wipe persistent workspace storage."""
        if sandbox_id and self.sandbox_manager is not None:
            await self.sandbox_manager.destroy_sandbox(sandbox_id)
        await self.backend_storage.delete_workspace(str(workspace_id), storage_ref=storage_ref)


def create_workspace_storage(
    *,
    local_root: Optional[Path | str] = None,
) -> SparkWorkspaceStorageAdapter:
    """
    Factory called by app.main._discover_agent_sandbox_components().

    Uses S3WorkspaceStorage + E2BSandboxManager when S3/E2B credentials are
    configured, and falls back to LocalWorkspaceStorage + LocalSandboxManager
    for local development without cloud credentials.
    """
    s3_bucket = getattr(_app_settings, "S3_BUCKET", None) or os.getenv("S3_BUCKET")
    s3_endpoint = getattr(_app_settings, "S3_ENDPOINT_URL", None) or os.getenv("S3_ENDPOINT_URL")
    aws_region = getattr(_app_settings, "AWS_REGION", None) or os.getenv("AWS_REGION", "us-east-1")
    has_aws_creds = bool(os.getenv("AWS_ACCESS_KEY_ID") or s3_endpoint)

    backend_storage: WorkspaceStorage
    if s3_bucket and has_aws_creds:
        backend_storage = S3WorkspaceStorage(
            bucket=s3_bucket,
            region_name=aws_region,
            endpoint_url=s3_endpoint,
        )
    else:
        base = Path(local_root) if local_root else Path(tempfile.gettempdir()) / "spark_workspaces"
        backend_storage = LocalWorkspaceStorage(base_dir=base / "snapshots")

    e2b_key = getattr(_app_settings, "E2B_API_KEY", None) or os.getenv("E2B_API_KEY")
    e2b_template = getattr(_app_settings, "E2B_TEMPLATE", None) or os.getenv("E2B_TEMPLATE")

    sandbox_manager: SandboxManager
    if e2b_key:
        sandbox_manager = E2BSandboxManager(
            storage=backend_storage,
            api_key=e2b_key,
            template=e2b_template,
        )
    else:
        sandbox_root = Path(local_root) if local_root else Path(tempfile.gettempdir()) / "spark_workspaces"
        sandbox_manager = LocalSandboxManager(
            base_dir=sandbox_root / "sandboxes",
            storage=backend_storage,
        )

    return SparkWorkspaceStorageAdapter(
        backend_storage=backend_storage,
        sandbox_manager=sandbox_manager,
    )
