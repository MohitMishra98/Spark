"""Tests for workspace path canonicalization and DEFAULT_IGNORED_DIRS."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.sandbox.path_guard import (
    DEFAULT_IGNORED_DIRS,
    is_ignored_path,
    resolve_virtual_posix_path,
    resolve_workspace_path,
    to_workspace_relative_path,
)


def test_default_ignored_dirs_contains_expected_entries() -> None:
    expected = {
        "node_modules",
        ".venv",
        "venv",
        ".git",
        "__pycache__",
        ".pytest_cache",
        "target",
        "dist",
        "build",
        ".spark",
    }
    assert expected.issubset(DEFAULT_IGNORED_DIRS)


def test_resolve_workspace_path_allows_nested_paths(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    resolved = resolve_workspace_path("src/app.py", workspace_root=ws)
    assert resolved == ws.resolve() / "src" / "app.py"
    assert to_workspace_relative_path(resolved, workspace_root=ws) == "src/app.py"

    root_resolved = resolve_workspace_path(".", workspace_root=ws)
    assert root_resolved == ws.resolve()
    assert to_workspace_relative_path(root_resolved, workspace_root=ws) == "."


def test_resolve_workspace_path_rejects_traversal_and_absolute_escape(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()

    with pytest.raises(PermissionError):
        resolve_workspace_path("../etc/passwd", workspace_root=ws)

    with pytest.raises(PermissionError):
        resolve_workspace_path("/etc/passwd", workspace_root=ws)

    with pytest.raises(PermissionError):
        resolve_workspace_path("src/../../outside.txt", workspace_root=ws)

    with pytest.raises(PermissionError):
        resolve_workspace_path("bad\x00path.py", workspace_root=ws)


def test_resolve_workspace_path_rejects_symlink_escape(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    outside_file = tmp_path / "secret.txt"
    outside_file.write_text("top-secret", encoding="utf-8")

    escape_link = ws / "leak.txt"
    escape_link.symlink_to(outside_file)

    with pytest.raises(PermissionError):
        resolve_workspace_path("leak.txt", workspace_root=ws)

    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    dir_link = ws / "escape_dir"
    dir_link.symlink_to(outside_dir)

    with pytest.raises(PermissionError):
        resolve_workspace_path("escape_dir/new_file.txt", workspace_root=ws)


def test_resolve_virtual_posix_path_canonicalizes_and_rejects_escapes() -> None:
    assert resolve_virtual_posix_path("src/main.py").as_posix() == "/workspace/src/main.py"
    assert resolve_virtual_posix_path("/workspace/a/../b.py").as_posix() == "/workspace/b.py"

    with pytest.raises(PermissionError):
        resolve_virtual_posix_path("/workspace/../etc/passwd")

    with pytest.raises(PermissionError):
        resolve_virtual_posix_path("/workspace-evil/file.py")

    with pytest.raises(PermissionError):
        resolve_virtual_posix_path("../../secret")


def test_is_ignored_path() -> None:
    assert is_ignored_path("node_modules/pkg/index.js")
    assert is_ignored_path("frontend/node_modules/react/index.js")
    assert is_ignored_path(".venv/lib/python3.12/site.py")
    assert is_ignored_path(".spark/logs/run_t0_call1.log")
    assert not is_ignored_path("src/main.py")
