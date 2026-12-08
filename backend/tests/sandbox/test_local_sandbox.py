"""Tests for LocalSandboxInstance tools, error handling, cancellation, and env isolation."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from app.sandbox.local_sandbox import LocalSandboxInstance
from app.sandbox.models import ToolCallRequest


@pytest.mark.asyncio
async def test_local_sandbox_file_and_search_tools(tmp_path: Path) -> None:
    sbx = LocalSandboxInstance(
        sandbox_id="local-1",
        workspace_id="ws-1",
        workspace_root=tmp_path / "ws",
    )

    # write_file -> created
    res_write = await sbx.execute_tool(
        ToolCallRequest(
            tool_call_id="c1",
            tool_name="write_file",
            args={"path": "src/hello.py", "content": "def greet():\n    return 'hi'\n"},
        ),
        run_id="r1",
        turn_index=0,
    )
    assert not res_write.is_error
    assert res_write.exit_code is None
    assert len(res_write.artifacts_changed) == 1
    assert res_write.artifacts_changed[0].path == "src/hello.py"
    assert res_write.artifacts_changed[0].action == "created"

    # edit_file -> modified
    res_edit = await sbx.execute_tool(
        ToolCallRequest(
            tool_call_id="c2",
            tool_name="edit_file",
            args={
                "path": "/workspace/src/hello.py",
                "target": "return 'hi'",
                "replacement": "return 'hello world'",
            },
        ),
        run_id="r1",
        turn_index=0,
    )
    assert not res_edit.is_error
    assert res_edit.artifacts_changed[0].action == "modified"

    # read_file with line range
    res_read = await sbx.execute_tool(
        ToolCallRequest(
            tool_call_id="c3",
            tool_name="read_file",
            args={"path": "src/hello.py", "start_line": 2, "end_line": 2},
        ),
        run_id="r1",
        turn_index=0,
    )
    assert not res_read.is_error
    assert "hello world" in res_read.output["content"]

    # list_files recursive
    res_list = await sbx.execute_tool(
        ToolCallRequest(
            tool_call_id="c4",
            tool_name="list_files",
            args={"directory": ".", "recursive": True},
        ),
        run_id="r1",
        turn_index=0,
    )
    assert not res_list.is_error
    paths = [e["path"] for e in res_list.output["entries"]]
    assert "src/hello.py" in paths

    # grep
    res_grep = await sbx.execute_tool(
        ToolCallRequest(
            tool_call_id="c5",
            tool_name="grep",
            args={"pattern": "hello world", "path": "src", "include_glob": "*.py"},
        ),
        run_id="r1",
        turn_index=0,
    )
    assert not res_grep.is_error
    assert len(res_grep.output["matches"]) == 1
    assert res_grep.output["matches"][0]["line"] == 2

    # find_files
    res_find = await sbx.execute_tool(
        ToolCallRequest(
            tool_call_id="c6",
            tool_name="find_files",
            args={"glob_pattern": "**/*.py"},
        ),
        run_id="r1",
        turn_index=0,
    )
    assert not res_find.is_error
    assert res_find.output["files"] == ["src/hello.py"]


@pytest.mark.asyncio
async def test_local_sandbox_recoverable_errors(tmp_path: Path) -> None:
    sbx = LocalSandboxInstance(
        sandbox_id="local-err",
        workspace_id="ws-err",
        workspace_root=tmp_path / "ws",
    )

    # Path escape -> recoverable error
    res_escape = await sbx.execute_tool(
        ToolCallRequest(
            tool_call_id="e1",
            tool_name="read_file",
            args={"path": "../../etc/passwd"},
        ),
        run_id="r1",
        turn_index=0,
    )
    assert res_escape.is_error
    assert res_escape.exit_code is None
    assert "outside" in (res_escape.error_message or "")

    # Edit mismatch -> recoverable error
    await sbx.write_workspace_file("a.txt", "alpha\n")
    res_mismatch = await sbx.execute_tool(
        ToolCallRequest(
            tool_call_id="e2",
            tool_name="edit_file",
            args={"path": "a.txt", "target": "nonexistent", "replacement": "beta"},
        ),
        run_id="r1",
        turn_index=0,
    )
    assert res_mismatch.is_error
    assert "not found" in (res_mismatch.error_message or "").lower()

    # Non-zero exit -> recoverable error with log_path
    res_cmd = await sbx.execute_tool(
        ToolCallRequest(
            tool_call_id="e3",
            tool_name="execute_command",
            args={"command": "echo oops >&2 && exit 7"},
        ),
        run_id="r1",
        turn_index=0,
    )
    assert res_cmd.is_error
    assert res_cmd.exit_code == 7
    assert res_cmd.log_path == "/workspace/.spark/logs/r1_t0_e3.log"


@pytest.mark.asyncio
async def test_local_sandbox_execute_command_manifest_env_timeout_and_cancel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SPARK_HOST_SECRET", "super-secret-value")
    sbx = LocalSandboxInstance(
        sandbox_id="local-cmd",
        workspace_id="ws-cmd",
        workspace_root=tmp_path / "ws",
    )

    # Command creating/deleting files + checking host secret is stripped
    res = await sbx.execute_tool(
        ToolCallRequest(
            tool_call_id="cmd-1",
            tool_name="execute_command",
            args={
                "command": (
                    "mkdir -p node_modules/x && echo ignored > node_modules/x/a.js && "
                    "echo out > result.txt && echo \"SECRET=${SPARK_HOST_SECRET:-none}\""
                )
            },
        ),
        run_id="run-x",
        turn_index=1,
    )
    assert not res.is_error
    assert res.exit_code == 0
    assert "SECRET=none" in res.output["stdout_excerpt"]
    changed_paths = [d.path for d in res.artifacts_changed]
    assert changed_paths == ["result.txt"]

    # Timeout handling
    res_timeout = await sbx.execute_tool(
        ToolCallRequest(
            tool_call_id="cmd-to",
            tool_name="execute_command",
            args={"command": "sleep 5", "timeout_seconds": 1},
        ),
        run_id="run-x",
        turn_index=1,
    )
    assert res_timeout.is_error
    assert res_timeout.exit_code == -1
    assert "timed out" in (res_timeout.error_message or "").lower()

    # Process cancellation via kill_process
    handle = await sbx.start_tool(
        ToolCallRequest(
            tool_call_id="cmd-cancel",
            tool_name="execute_command",
            args={"command": "sleep 30"},
        ),
        run_id="run-x",
        turn_index=2,
    )
    await asyncio.sleep(0.1)
    await sbx.kill_process(handle)
    assert sbx.status == "warm_ready"
