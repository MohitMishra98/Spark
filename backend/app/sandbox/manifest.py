"""
Filtered workspace file manifest capture and created/modified/deleted diffing.

Ignores DEFAULT_IGNORED_DIRS (node_modules, .venv, .git, etc.) so package
installs or git clones never flood PostgreSQL artifacts or Redis Streams.
"""

from __future__ import annotations

import hashlib
import mimetypes
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Sequence

from app.sandbox.path_guard import DEFAULT_IGNORED_DIRS, is_ignored_path


@dataclass(frozen=True)
class FileStatEntry:
    """Snapshot metadata for a single workspace file."""

    size_bytes: int
    mtime_ns: int
    sha256: str


@dataclass(frozen=True)
class ManifestDelta:
    """Internal file change representation convertible to ArtifactDelta."""

    path: str
    action: str  # "created" | "modified" | "deleted"
    size_bytes: int = 0
    mime_type: str | None = None


_EXTRA_MIME_TYPES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
    ".bmp": "image/bmp",
    ".ico": "image/x-icon",
    ".avif": "image/avif",
    ".pdf": "application/pdf",
}


def guess_mime_type(file_path: str) -> str | None:
    """Infer MIME type for a workspace file path."""
    ext = Path(file_path).suffix.lower()
    if ext in _EXTRA_MIME_TYPES:
        return _EXTRA_MIME_TYPES[ext]
    mime, _ = mimetypes.guess_type(file_path)
    return mime


def _hash_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def capture_workspace_manifest(
    workspace_root: Path | str,
    ignored_dirs: frozenset[str] = DEFAULT_IGNORED_DIRS,
) -> dict[str, FileStatEntry]:
    """
    Walk workspace_root and return a map of relative POSIX paths -> FileStatEntry,
    pruning ignored_dirs during traversal.
    """
    root = Path(os.path.realpath(workspace_root))
    if not root.exists():
        return {}

    manifest: dict[str, FileStatEntry] = {}
    for current_dir, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in ignored_dirs)
        current_path = Path(current_dir)
        rel_dir = current_path.relative_to(root)

        if rel_dir != Path(".") and is_ignored_path(rel_dir, ignored_dirs):
            dirnames[:] = []
            continue

        for filename in sorted(filenames):
            file_path = current_path / filename
            if file_path.is_symlink():
                # Skip symlinks pointing outside workspace or dangling symlinks
                resolved = Path(os.path.realpath(file_path))
                try:
                    resolved.relative_to(root)
                except ValueError:
                    continue
                if not resolved.is_file():
                    continue
            elif not file_path.is_file():
                continue

            rel_path = file_path.relative_to(root).as_posix()
            if is_ignored_path(rel_path, ignored_dirs):
                continue

            stat = file_path.stat()
            manifest[rel_path] = FileStatEntry(
                size_bytes=stat.st_size,
                mtime_ns=stat.st_mtime_ns,
                sha256=_hash_file(file_path),
            )
    return manifest


def diff_manifests(
    before: Mapping[str, FileStatEntry],
    after: Mapping[str, FileStatEntry],
) -> list[ManifestDelta]:
    """
    Compute sorted created/modified/deleted ManifestDelta entries between
    pre-execution and post-execution workspace manifests.
    """
    deltas: list[ManifestDelta] = []
    all_paths = sorted(set(before.keys()) | set(after.keys()))

    for path in all_paths:
        prev = before.get(path)
        curr = after.get(path)
        if prev is None and curr is not None:
            deltas.append(
                ManifestDelta(
                    path=path,
                    action="created",
                    size_bytes=curr.size_bytes,
                    mime_type=guess_mime_type(path),
                )
            )
        elif prev is not None and curr is None:
            deltas.append(
                ManifestDelta(
                    path=path,
                    action="deleted",
                    size_bytes=0,
                    mime_type=guess_mime_type(path),
                )
            )
        elif prev is not None and curr is not None:
            if prev.size_bytes != curr.size_bytes or prev.sha256 != curr.sha256:
                deltas.append(
                    ManifestDelta(
                        path=path,
                        action="modified",
                        size_bytes=curr.size_bytes,
                        mime_type=guess_mime_type(path),
                    )
                )
    return deltas


def build_artifacts_synced_payload(
    deltas: Sequence[ManifestDelta | object],
    max_paths: int = 50,
) -> dict[str, object]:
    """
    Format changed artifacts into the canonical `workspace.artifacts_synced` SSE payload,
    capping total listed paths at max_paths (default 50) + overflow_count.
    """
    total = len(deltas)
    capped = list(deltas[:max_paths])
    overflow_count = max(0, total - max_paths)

    created: list[str] = []
    modified: list[str] = []
    deleted: list[str] = []
    for delta in capped:
        action = getattr(delta, "action")
        path = getattr(delta, "path")
        if action == "created":
            created.append(path)
        elif action == "modified":
            modified.append(path)
        elif action == "deleted":
            deleted.append(path)

    return {
        "created": created,
        "modified": modified,
        "deleted": deleted,
        "overflow_count": overflow_count,
    }
