"""
Path canonicalization and directory filtering rooted inside /workspace.

Enforces strict path canonicalization via os.path.realpath to reject '..'
traversal and symlink escapes outside the workspace root, and defines
DEFAULT_IGNORED_DIRS for manifest diffing and workspace snapshots.
"""

from __future__ import annotations

import os
import posixpath
from pathlib import Path, PurePosixPath

WORKSPACE_ROOT = Path(os.path.realpath("/workspace"))

DEFAULT_IGNORED_DIRS: frozenset[str] = frozenset(
    {
        "node_modules",
        ".venv",
        "venv",
        ".git",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".cache",
        ".local",
        ".config",
        ".npm",
        "target",
        "dist",
        "build",
        ".spark",
    }
)


def resolve_workspace_path(
    raw_path: str,
    workspace_root: Path | str = WORKSPACE_ROOT,
) -> Path:
    """
    Canonicalize a path (file, directory, or working_directory) inside workspace_root.

    Rejects NUL bytes, '..' traversal, and symlink escapes pointing outside
    workspace_root by raising PermissionError.
    """
    if "\x00" in raw_path:
        raise PermissionError("Path contains invalid NUL byte.")

    root = Path(os.path.realpath(workspace_root))
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        candidate = root / candidate

    resolved = Path(os.path.realpath(candidate))
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise PermissionError(
            f"Path '{raw_path}' resolves to '{resolved}', outside '{root}'."
        ) from exc
    return resolved


def resolve_virtual_posix_path(
    raw_path: str,
    workspace_root: str = "/workspace",
) -> PurePosixPath:
    """
    Lexically canonicalize a POSIX path for remote sandboxes (e.g. E2B) before RPC.

    Note: Remote sandboxes must also enforce realpath inside the guest OS to catch
    symlinks residing on the sandbox filesystem.
    """
    if "\x00" in raw_path:
        raise PermissionError("Path contains invalid NUL byte.")

    root_norm = posixpath.normpath(workspace_root)
    if raw_path.startswith("/"):
        joined = raw_path
    else:
        joined = posixpath.join(root_norm, raw_path)

    normalized = posixpath.normpath(joined)
    if normalized != root_norm and not normalized.startswith(root_norm.rstrip("/") + "/"):
        raise PermissionError(
            f"Path '{raw_path}' resolves to '{normalized}', outside '{root_norm}'."
        )
    return PurePosixPath(normalized)


def to_workspace_relative_path(
    resolved_path: Path,
    workspace_root: Path | str = WORKSPACE_ROOT,
) -> str:
    """Return a workspace-relative POSIX path string for a resolved path."""
    root = Path(os.path.realpath(workspace_root))
    rel = Path(os.path.realpath(resolved_path)).relative_to(root)
    posix = rel.as_posix()
    return "." if posix == "" else posix


def is_ignored_path(
    rel_path: str | Path,
    ignored_dirs: frozenset[str] = DEFAULT_IGNORED_DIRS,
) -> bool:
    """Return True if any segment of rel_path belongs to ignored_dirs."""
    parts = PurePosixPath(str(rel_path).replace("\\", "/")).parts
    return any(part in ignored_dirs for part in parts)
