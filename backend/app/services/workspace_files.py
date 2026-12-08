"""Workspace file access service, path canonicalization, and storage protocol."""

import mimetypes
import os
import posixpath
from pathlib import PurePosixPath
from typing import Optional, Protocol
from uuid import UUID

from app.schemas.api import FileNodeDTO

VIRTUAL_WORKSPACE_ROOT = "/workspace"


def canonicalize_workspace_path(raw_path: str, allow_root: bool = False) -> str:
    """
    Canonicalize a workspace path against /workspace and reject traversal or escapes.

    Returns a clean relative POSIX path (e.g. 'src/main.py', or '.' if allow_root=True).
    Raises PermissionError for paths escaping /workspace.
    Raises ValueError for empty or invalid paths.
    """
    if "\x00" in raw_path:
        raise PermissionError("Null bytes are not allowed in workspace paths.")

    cleaned = raw_path.strip().replace("\\", "/")
    if not cleaned:
        if allow_root:
            return "."
        raise ValueError("File path cannot be empty.")

    if cleaned in (".", "./", "/", VIRTUAL_WORKSPACE_ROOT, f"{VIRTUAL_WORKSPACE_ROOT}/"):
        if allow_root:
            return "."
        raise ValueError("File path must reference a file inside /workspace.")

    if cleaned.startswith(f"{VIRTUAL_WORKSPACE_ROOT}/"):
        candidate = cleaned
    elif cleaned.startswith("/"):
        raise PermissionError(
            f"Absolute path '{raw_path}' is outside '{VIRTUAL_WORKSPACE_ROOT}'."
        )
    else:
        candidate = posixpath.join(VIRTUAL_WORKSPACE_ROOT, cleaned)

    normalized = posixpath.normpath(candidate)
    if normalized != VIRTUAL_WORKSPACE_ROOT and not normalized.startswith(f"{VIRTUAL_WORKSPACE_ROOT}/"):
        raise PermissionError(
            f"Path '{raw_path}' resolves to '{normalized}', outside '{VIRTUAL_WORKSPACE_ROOT}'."
        )

    rel = normalized[len(VIRTUAL_WORKSPACE_ROOT) :].lstrip("/")
    if not rel:
        if allow_root:
            return "."
        raise ValueError("File path must reference a file inside /workspace.")
    return rel


class WorkspaceStorageProtocol(Protocol):
    """
    Storage interface consumed by FastAPI file routes and chat teardown.
    Implemented by InMemoryWorkspaceStorage for local/tests and by
    agent-sandbox's WorkspaceStorage driver for live E2B + S3 deployments.
    """

    async def list_files(
        self,
        workspace_id: UUID,
        storage_ref: str,
        sandbox_id: Optional[str],
        workspace_status: str,
        path: str = ".",
    ) -> list[FileNodeDTO]:
        """List workspace files/directories without cold-booting suspended VMs."""
        ...

    async def read_file(
        self,
        workspace_id: UUID,
        storage_ref: str,
        sandbox_id: Optional[str],
        workspace_status: str,
        path: str,
    ) -> tuple[str, int, Optional[str]]:
        """Read file content, returning (content, size_bytes, mime_type)."""
        ...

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
        Write file content directly from user editor.
        Returns (size_bytes, mime_type, invalidate_sandbox_id).
        """
        ...

    async def delete_workspace(
        self,
        workspace_id: UUID,
        storage_ref: str,
        sandbox_id: Optional[str],
    ) -> None:
        """Delete workspace snapshots/volumes during chat teardown."""
        ...


def build_file_tree(files: dict[str, str], base_path: str = ".") -> list[FileNodeDTO]:
    """Build a hierarchical FileNodeDTO tree from a flat {relative_path: content} mapping."""
    prefix = "" if base_path == "." else f"{base_path.rstrip('/')}/"
    root_children: dict[str, FileNodeDTO] = {}

    for rel_path in sorted(files.keys()):
        if prefix and not rel_path.startswith(prefix):
            continue
        sub_path = rel_path[len(prefix) :] if prefix else rel_path
        parts = PurePosixPath(sub_path).parts
        if not parts:
            continue

        current_map = root_children
        accumulated = prefix.rstrip("/")
        for idx, part in enumerate(parts):
            accumulated = f"{accumulated}/{part}" if accumulated else part
            is_last = idx == len(parts) - 1
            if is_last:
                content = files[rel_path]
                size_bytes = len(content.encode("utf-8"))
                mime_type, _ = mimetypes.guess_type(rel_path)
                current_map[part] = FileNodeDTO(
                    name=part,
                    path=rel_path,
                    type="file",
                    size_bytes=size_bytes,
                    mime_type=mime_type or "text/plain",
                )
            else:
                node = current_map.get(part)
                if node is None:
                    node = FileNodeDTO(
                        name=part,
                        path=accumulated,
                        type="directory",
                        children=[],
                    )
                    current_map[part] = node
                # Use a helper mapping on children via rebuild below
                current_map = _ensure_child_dict(node)

    return _finalize_tree(root_children)


def _ensure_child_dict(dir_node: FileNodeDTO) -> dict[str, FileNodeDTO]:
    child_dict = getattr(dir_node, "_child_dict", None)
    if child_dict is None:
        child_dict = {}
        object.__setattr__(dir_node, "_child_dict", child_dict)
    return child_dict


def _finalize_tree(node_map: dict[str, FileNodeDTO]) -> list[FileNodeDTO]:
    result: list[FileNodeDTO] = []
    for key in sorted(node_map.keys(), key=lambda k: (node_map[k].type != "directory", k)):
        node = node_map[key]
        child_dict = getattr(node, "_child_dict", None)
        if child_dict is not None:
            node.children = _finalize_tree(child_dict)
        result.append(node)
    return result


class InMemoryWorkspaceStorage:
    """
    Default in-memory WorkspaceStorageProtocol implementation for standalone API
    tests and local development without live E2B/S3 credentials.
    """

    def __init__(self) -> None:
        self._workspaces: dict[UUID, dict[str, str]] = {}

    def seed_file(self, workspace_id: UUID, path: str, content: str) -> None:
        rel = canonicalize_workspace_path(path)
        self._workspaces.setdefault(workspace_id, {})[rel] = content

    async def list_files(
        self,
        workspace_id: UUID,
        storage_ref: str,
        sandbox_id: Optional[str],
        workspace_status: str,
        path: str = ".",
    ) -> list[FileNodeDTO]:
        rel = canonicalize_workspace_path(path, allow_root=True)
        files = self._workspaces.get(workspace_id, {})
        return build_file_tree(files, base_path=rel)

    async def read_file(
        self,
        workspace_id: UUID,
        storage_ref: str,
        sandbox_id: Optional[str],
        workspace_status: str,
        path: str,
    ) -> tuple[str, int, Optional[str]]:
        rel = canonicalize_workspace_path(path)
        files = self._workspaces.get(workspace_id, {})
        if rel not in files:
            raise FileNotFoundError(f"File '{rel}' not found in workspace.")
        content = files[rel]
        size_bytes = len(content.encode("utf-8"))
        mime_type, _ = mimetypes.guess_type(rel)
        return content, size_bytes, mime_type or "text/plain"

    async def write_file(
        self,
        workspace_id: UUID,
        storage_ref: str,
        sandbox_id: Optional[str],
        workspace_status: str,
        path: str,
        content: str,
    ) -> tuple[int, Optional[str], bool]:
        rel = canonicalize_workspace_path(path)
        self._workspaces.setdefault(workspace_id, {})[rel] = content
        size_bytes = len(content.encode("utf-8"))
        mime_type, _ = mimetypes.guess_type(rel)
        # Invalidate paused VM sandbox_id when editing a suspended workspace
        invalidate_sandbox = workspace_status == "suspended" and sandbox_id is not None
        return size_bytes, mime_type or "text/plain", invalidate_sandbox

    async def delete_workspace(
        self,
        workspace_id: UUID,
        storage_ref: str,
        sandbox_id: Optional[str],
    ) -> None:
        self._workspaces.pop(workspace_id, None)
