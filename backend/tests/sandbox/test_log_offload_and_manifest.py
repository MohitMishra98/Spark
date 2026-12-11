"""Tests for collision-free log offloading and filtered manifest diffing."""

from __future__ import annotations

from pathlib import Path

from app.sandbox.log_offload import (
    MAX_EXCERPT_BYTES,
    build_log_relative_path,
    truncate_excerpt,
    write_command_log,
)
from app.sandbox.manifest import (
    ManifestDelta,
    build_artifacts_synced_payload,
    capture_workspace_manifest,
    diff_manifests,
)


def test_collision_free_log_paths_and_sanitization(tmp_path: Path) -> None:
    p1 = build_log_relative_path("run-123", 0, "call_a")
    p2 = build_log_relative_path("run-123", 0, "call_b")
    assert p1 != p2
    assert p1 == ".spark/logs/run-123_t0_call_a.log"
    assert p2 == ".spark/logs/run-123_t0_call_b.log"

    # Special characters or traversal attempts in tool_call_id are sanitized
    unsafe = build_log_relative_path("run/1", 2, "../../call:id#1")
    assert ".." not in unsafe
    assert unsafe.startswith(".spark/logs/run_1_t2_")

    log_path = write_command_log(
        workspace_root=tmp_path,
        run_id="run-1",
        turn_index=3,
        tool_call_id="tc-99",
        command="echo hello",
        exit_code=0,
        stdout="hello\n",
        stderr="",
    )
    assert log_path == "/workspace/.spark/logs/run-1_t3_tc-99.log"
    disk_file = tmp_path / ".spark/logs/run-1_t3_tc-99.log"
    assert disk_file.exists()
    content = disk_file.read_text(encoding="utf-8")
    assert "$ echo hello" in content
    assert "hello" in content


def test_truncate_excerpt_bounds_output() -> None:
    small = "short output"
    assert truncate_excerpt(small) == small

    huge = ("HEAD_" * 1500) + ("TAIL_" * 1500)
    excerpt = truncate_excerpt(huge, max_bytes=MAX_EXCERPT_BYTES)
    assert len(excerpt.encode("utf-8")) <= MAX_EXCERPT_BYTES
    assert "HEAD_" in excerpt
    assert "TAIL_" in excerpt
    assert "truncated" in excerpt


def test_manifest_diffing_tracks_created_modified_deleted_and_ignores_noisy_dirs(
    tmp_path: Path,
) -> None:
    (tmp_path / "keep.py").write_text("print(1)\n", encoding="utf-8")
    (tmp_path / "remove.txt").write_text("bye\n", encoding="utf-8")
    (tmp_path / "node_modules" / "pkg").mkdir(parents=True)
    (tmp_path / "node_modules" / "pkg" / "index.js").write_text("x", encoding="utf-8")

    before = capture_workspace_manifest(tmp_path)
    assert "keep.py" in before
    assert "remove.txt" in before
    assert "node_modules/pkg/index.js" not in before

    (tmp_path / "keep.py").write_text("print(2)\n", encoding="utf-8")
    (tmp_path / "remove.txt").unlink()
    (tmp_path / "added.json").write_text('{"ok": true}\n', encoding="utf-8")
    (tmp_path / ".venv" / "lib").mkdir(parents=True)
    (tmp_path / ".venv" / "lib" / "mod.py").write_text("ignored", encoding="utf-8")
    (tmp_path / ".spark" / "logs").mkdir(parents=True)
    (tmp_path / ".spark" / "logs" / "x.log").write_text("ignored", encoding="utf-8")
    (tmp_path / ".cache" / "pip").mkdir(parents=True)
    (tmp_path / ".cache" / "pip" / "wheel.whl").write_text("ignored", encoding="utf-8")
    (tmp_path / ".local" / "lib").mkdir(parents=True)
    (tmp_path / ".local" / "lib" / "site.py").write_text("ignored", encoding="utf-8")

    after = capture_workspace_manifest(tmp_path)
    deltas = diff_manifests(before, after)

    by_path = {d.path: d for d in deltas}
    assert set(by_path.keys()) == {"added.json", "keep.py", "remove.txt"}
    assert by_path["added.json"].action == "created"
    assert by_path["keep.py"].action == "modified"
    assert by_path["remove.txt"].action == "deleted"
    assert by_path["remove.txt"].size_bytes == 0


def test_build_artifacts_synced_payload_caps_at_50_with_overflow() -> None:
    deltas = [
        ManifestDelta(path=f"file_{i}.py", action="created", size_bytes=10)
        for i in range(62)
    ]
    payload = build_artifacts_synced_payload(deltas, max_paths=50)
    assert len(payload["created"]) == 50
    assert payload["modified"] == []
    assert payload["deleted"] == []
    assert payload["overflow_count"] == 12
