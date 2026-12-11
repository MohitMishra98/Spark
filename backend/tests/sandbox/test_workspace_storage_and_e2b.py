"""Tests for S3/Local/InMemory WorkspaceStorage, E2BSandboxManager, and storage adapter."""

from __future__ import annotations

import io
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.sandbox.e2b_manager import E2BSandboxInstance, E2BSandboxManager
from app.sandbox.local_sandbox import LocalSandboxManager
from app.sandbox.models import SandboxInfrastructureError, ToolCallRequest
from app.sandbox.storage import SparkWorkspaceStorageAdapter, create_workspace_storage
from app.sandbox.workspace_storage import (
    InMemoryWorkspaceStorage,
    LocalWorkspaceStorage,
    S3WorkspaceStorage,
)


class FakeClientError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class FakeS3Client:
    """In-memory boto3 S3 client double."""

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], bytes] = {}

    def get_object(self, Bucket: str, Key: str) -> dict[str, Any]:
        if (Bucket, Key) not in self.objects:
            raise KeyError(Key)
        return {"Body": io.BytesIO(self.objects[(Bucket, Key)])}

    def put_object(self, Bucket: str, Key: str, Body: bytes, ContentType: str = "") -> None:
        self.objects[(Bucket, Key)] = bytes(Body)

    def list_objects_v2(self, Bucket: str, Prefix: str) -> dict[str, Any]:
        return {
            "Contents": [
                {"Key": key}
                for (bucket, key) in sorted(self.objects.keys())
                if bucket == Bucket and key.startswith(Prefix)
            ]
        }

    def delete_object(self, Bucket: str, Key: str) -> None:
        self.objects.pop((Bucket, Key), None)


class FakeE2BFiles:
    def __init__(self, fs: dict[str, bytes]) -> None:
        self.fs = fs

    async def read(self, path: str, format: str = "text", user: str = "sparkuser") -> Any:
        assert user == "sparkuser"
        if path not in self.fs:
            raise FileNotFoundError(path)
        data = self.fs[path]
        return data if format == "bytes" else data.decode("utf-8")

    async def write(self, path: str, data: str | bytes, user: str = "sparkuser") -> None:
        assert user == "sparkuser"
        self.fs[path] = data.encode("utf-8") if isinstance(data, str) else bytes(data)


class FakeE2BCommands:
    def __init__(self, fs: dict[str, bytes], fail_transport: bool = False) -> None:
        self.fs = fs
        self.fail_transport = fail_transport
        self.calls: list[dict[str, Any]] = []

    async def run(
        self,
        command: str,
        cwd: str = "/workspace",
        user: str = "sparkuser",
        timeout: int = 60,
    ) -> Any:
        self.calls.append({"command": command, "cwd": cwd, "user": user, "timeout": timeout})
        assert user == "sparkuser"
        if self.fail_transport:
            raise ConnectionError("E2B RPC socket closed")

        # Handle _resolve_remote_path python snippet
        if "OUTSIDE:" in command:
            # Extract last quoted arg as candidate path
            import shlex

            parts = shlex.split(command)
            candidate = parts[-1]
            import posixpath

            norm = posixpath.normpath(candidate)
            if norm != "/workspace" and not norm.startswith("/workspace/"):
                return SimpleNamespace(exit_code=43, stdout="", stderr=f"OUTSIDE:{norm}")
            return SimpleNamespace(exit_code=0, stdout=norm, stderr="")

        # Handle _capture_remote_manifest python snippet
        if "hashlib.sha256" in command:
            import hashlib
            import json

            out = {}
            for abs_path, content in sorted(self.fs.items()):
                if not abs_path.startswith("/workspace/"):
                    continue
                rel = abs_path[len("/workspace/") :]
                if any(seg in {"node_modules", ".venv", ".spark", ".git"} for seg in rel.split("/")):
                    continue
                out[rel] = [len(content), 1, hashlib.sha256(content).hexdigest()]
            return SimpleNamespace(exit_code=0, stdout=json.dumps(out), stderr="")

        if command.startswith("test -e "):
            import shlex

            target = shlex.split(command)[-1]
            return SimpleNamespace(exit_code=0 if target in self.fs else 1, stdout="", stderr="")

        if "tar " in command and "-czf " in command:
            import shlex
            from app.sandbox.workspace_storage import build_tar_gz_from_entries

            parts = shlex.split(command)
            archive_path = parts[parts.index("-czf") + 1]
            entries = {
                k[len("/workspace/") :]: v
                for k, v in self.fs.items()
                if k.startswith("/workspace/") and not k.startswith("/workspace/.spark/")
            }
            self.fs[archive_path] = build_tar_gz_from_entries(entries)
            return SimpleNamespace(exit_code=0, stdout="", stderr="")

        if "tar -xzf " in command:
            import shlex
            from app.sandbox.workspace_storage import read_entries_from_tar_gz

            parts = shlex.split(command)
            archive_path = parts[parts.index("-xzf") + 1]
            entries = read_entries_from_tar_gz(self.fs[archive_path])
            for rel, content in entries.items():
                self.fs[f"/workspace/{rel}"] = content
            return SimpleNamespace(exit_code=0, stdout="", stderr="")

        if command.startswith("mkdir -p "):
            return SimpleNamespace(exit_code=0, stdout="", stderr="")

        if command.startswith("rm -f "):
            import shlex

            target = shlex.split(command)[-1]
            self.fs.pop(target, None)
            return SimpleNamespace(exit_code=0, stdout="", stderr="")

        if command == "echo build_ok":
            self.fs["/workspace/dist_out.txt"] = b"ok\n"
            return SimpleNamespace(exit_code=0, stdout="build_ok\n", stderr="")

        return SimpleNamespace(exit_code=0, stdout="", stderr="")


class FakeAsyncSandbox:
    registry: dict[str, "FakeAsyncSandbox"] = {}
    created_count: int = 0

    def __init__(self, sandbox_id: str) -> None:
        self.sandbox_id = sandbox_id
        self.fs: dict[str, bytes] = {}
        self.commands = FakeE2BCommands(self.fs)
        self.files = FakeE2BFiles(self.fs)
        self.paused = False
        self.killed = False

    @classmethod
    async def create(cls, **kwargs: Any) -> "FakeAsyncSandbox":
        cls.created_count += 1
        sbx = cls(f"e2b-fake-{cls.created_count}")
        cls.registry[sbx.sandbox_id] = sbx
        return sbx

    @classmethod
    async def resume(cls, sandbox_id: str, **kwargs: Any) -> "FakeAsyncSandbox":
        sbx = cls.registry.get(sandbox_id)
        if sbx is None or sbx.killed:
            raise RuntimeError("Sandbox not found")
        sbx.paused = False
        return sbx

    async def pause(self) -> None:
        self.paused = True

    async def kill(self) -> None:
        self.killed = True
        self.registry.pop(self.sandbox_id, None)


@pytest.mark.asyncio
async def test_s3_workspace_storage_snapshot_hydrate_and_suspended_invalidation(
    tmp_path: Path,
) -> None:
    fake_s3 = FakeS3Client()
    storage = S3WorkspaceStorage(bucket="test-bucket", s3_client=fake_s3)
    mgr = LocalSandboxManager(base_dir=tmp_path / "sbx", storage=storage)

    sbx1 = await mgr.provision_or_resume_sandbox("chat-1", "ws-1")
    await sbx1.write_workspace_file("app/main.py", "print('v1')\n")
    await mgr.pause_sandbox("chat-1", "ws-1", sbx1.sandbox_id)

    # Zero cold-boot browsing while suspended
    entries = await storage.list_files("ws-1", "app")
    assert [e.path for e in entries] == ["app/main.py"]
    assert await storage.read_file("ws-1", "app/main.py") == "print('v1')\n"

    # Suspended user edit updates S3 snapshot and invokes paused-VM invalidation callback
    invalidated_ids: list[str] = []

    async def on_invalidate(ws_id: str) -> None:
        invalidated_ids.append(ws_id)

    await storage.write_file(
        workspace_id="ws-1",
        path="app/main.py",
        content="print('v2-user-edit')\n",
        sandbox=None,
        invalidate_sandbox_cb=on_invalidate,
    )
    assert invalidated_ids == ["ws-1"]

    # Fresh sandbox hydrates from updated S3 snapshot
    sbx2 = await mgr.provision_or_resume_sandbox("chat-1", "ws-1")
    assert await sbx2.read_workspace_file("app/main.py") == "print('v2-user-edit')\n"

    await storage.delete_workspace("ws-1")
    assert await storage.list_files("ws-1") == []


@pytest.mark.asyncio
async def test_e2b_manager_authoritative_db_lookup_and_nonroot_tools() -> None:
    FakeAsyncSandbox.registry.clear()
    FakeAsyncSandbox.created_count = 0

    storage = InMemoryWorkspaceStorage()
    db_sandbox_ids: dict[str, str | None] = {"ws-e2b": None}

    async def lookup_sandbox_id(ws_id: str) -> str | None:
        return db_sandbox_ids.get(ws_id)

    mgr = E2BSandboxManager(
        storage=storage,
        sandbox_cls=FakeAsyncSandbox,
        lookup_sandbox_id_cb=lookup_sandbox_id,
    )

    inst1 = await mgr.provision_or_resume_sandbox("chat-e2b", "ws-e2b")
    db_sandbox_ids["ws-e2b"] = inst1.sandbox_id

    # Write + execute_command as sparkuser
    res_w = await inst1.execute_tool(
        ToolCallRequest(
            tool_call_id="w1",
            tool_name="write_file",
            args={"path": "hello.py", "content": "print('hi')\n"},
        ),
        run_id="r1",
        turn_index=0,
    )
    assert not res_w.is_error
    assert res_w.artifacts_changed[0].action == "created"

    res_cmd = await inst1.execute_tool(
        ToolCallRequest(
            tool_call_id="c1",
            tool_name="execute_command",
            args={"command": "echo build_ok"},
        ),
        run_id="r1",
        turn_index=0,
    )
    assert not res_cmd.is_error
    assert res_cmd.exit_code == 0
    assert res_cmd.log_path == "/workspace/.spark/logs/r1_t0_c1.log"
    assert [d.path for d in res_cmd.artifacts_changed] == ["dist_out.txt"]

    # Pause & simulate user PUT invalidating paused VM in DB (sandbox_id -> None)
    await mgr.pause_sandbox("chat-e2b", "ws-e2b", inst1.sandbox_id)
    await storage.write_file("ws-e2b", "hello.py", "print('edited-while-suspended')\n")
    db_sandbox_ids["ws-e2b"] = None

    # Even if caller passes stale hint_sandbox_id=inst1.sandbox_id, manager checks DB first
    # and provisions + hydrates fresh VM instead of resuming stale paused VM
    inst2 = await mgr.get_or_resume_sandbox(
        "chat-e2b", "ws-e2b", hint_sandbox_id=inst1.sandbox_id
    )
    assert inst2.sandbox_id != inst1.sandbox_id
    assert await inst2.read_workspace_file("hello.py") == "print('edited-while-suspended')\n"

    # Transport error raises SandboxInfrastructureError while traversal returns is_error=True
    res_escape = await inst2.execute_tool(
        ToolCallRequest(
            tool_call_id="esc1",
            tool_name="read_file",
            args={"path": "/etc/passwd"},
        ),
        run_id="r1",
        turn_index=1,
    )
    assert res_escape.is_error

    inst2._sbx.commands.fail_transport = True
    with pytest.raises(SandboxInfrastructureError):
        await inst2.execute_tool(
            ToolCallRequest(
                tool_call_id="inf1",
                tool_name="execute_command",
                args={"command": "ls"},
            ),
            run_id="r1",
            turn_index=1,
        )


@pytest.mark.asyncio
async def test_workspace_storage_adapter_protocol_and_local_factory(tmp_path: Path) -> None:
    adapter = create_workspace_storage(local_root=tmp_path)
    assert isinstance(adapter, SparkWorkspaceStorageAdapter)
    ws_id = uuid.uuid4()

    size, mime, invalidated = await adapter.write_file(
        workspace_id=ws_id,
        storage_ref="local://ws",
        sandbox_id="paused-vm-1",
        workspace_status="suspended",
        path="src/index.ts",
        content="export const x = 1;\n",
    )
    assert size == len(b"export const x = 1;\n")
    assert invalidated is True

    tree = await adapter.list_files(ws_id, "local://ws", None, "suspended", ".")
    assert len(tree) == 1
    assert tree[0].name == "src"
    assert tree[0].type == "directory"
    assert tree[0].children[0].path == "src/index.ts"

    content, read_size, _ = await adapter.read_file(ws_id, "local://ws", None, "suspended", "src/index.ts")
    assert content == "export const x = 1;\n"
    assert read_size == size

    await adapter.delete_workspace(ws_id, "local://ws", None)
    assert await adapter.list_files(ws_id, "local://ws", None, "suspended", ".") == []


@pytest.mark.asyncio
async def test_local_workspace_storage_single_pass_manifest_and_backfill(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Verify list_files builds the nested tree in a single list_manifest pass
    (without O(N_dirs) tar decompression) and backfills missing manifest.json.
    """
    adapter = create_workspace_storage(local_root=tmp_path)
    ws_id = uuid.uuid4()

    await adapter.write_file(ws_id, "local://ws", None, "suspended", "a/b/c.py", "print(1)\n")
    await adapter.write_file(ws_id, "local://ws", None, "suspended", "a/d.txt", "hello\n")
    await adapter.write_file(ws_id, "local://ws", None, "suspended", "README.md", "# hi\n")

    manifest_file = tmp_path / "snapshots" / str(ws_id) / "manifest.json"
    assert manifest_file.exists()

    # Delete manifest.json to simulate a legacy snapshot, then verify backfill via tar headers
    manifest_file.unlink()
    list_manifest_calls = 0
    orig_list_manifest = adapter.backend_storage.list_manifest

    async def counting_list_manifest(workspace_id: str) -> dict[str, int]:
        nonlocal list_manifest_calls
        list_manifest_calls += 1
        return await orig_list_manifest(workspace_id)

    monkeypatch.setattr(adapter.backend_storage, "list_manifest", counting_list_manifest)

    tree = await adapter.list_files(ws_id, "local://ws", None, "suspended", ".")
    assert list_manifest_calls == 1
    assert manifest_file.exists()
    assert [n.name for n in tree] == ["a", "README.md"]
    assert [c.name for c in tree[0].children] == ["b", "d.txt"]
    assert [c.path for c in tree[0].children[0].children] == ["a/b/c.py"]

    # Subtree listing also works cleanly
    sub_tree = await adapter.list_files(ws_id, "local://ws", None, "suspended", "./a")
    assert [n.name for n in sub_tree] == ["b", "d.txt"]

    content, _, _ = await adapter.read_file(ws_id, "local://ws", None, "suspended", "a/b/c.py")
    assert content == "print(1)\n"


@pytest.mark.asyncio
async def test_e2b_manager_bootstraps_sparkuser_and_workspace_on_default_template() -> None:
    """
    Verify E2BSandboxManager bootstraps `sparkuser` and `/workspace` as root when
    running on E2B's default base template (where neither exists initially).
    """

    class BaseTemplateCommands:
        def __init__(self) -> None:
            self.users = {"root", "user"}
            self.dirs = {"/", "/tmp", "/home/user"}

        async def run(
            self,
            command: str,
            cwd: str = "/home/user",
            user: str = "user",
            timeout: int = 60,
        ) -> Any:
            if user not in self.users:
                raise RuntimeError(f"user '{user}' does not exist")
            if cwd not in self.dirs:
                raise RuntimeError(f"cwd '{cwd}' does not exist")

            if "test -d /workspace" in command:
                return SimpleNamespace(
                    exit_code=0 if "/workspace" in self.dirs else 1,
                    stdout="",
                    stderr="",
                )
            if "useradd" in command and user == "root":
                self.users.add("sparkuser")
                self.dirs.add("/workspace")
                return SimpleNamespace(exit_code=0, stdout="", stderr="")
            if "OUTSIDE:" in command:
                return SimpleNamespace(exit_code=0, stdout="/workspace/generate_plot.py", stderr="")
            if "test -e " in command:
                return SimpleNamespace(exit_code=1, stdout="", stderr="")
            return SimpleNamespace(exit_code=0, stdout="", stderr="")

    class BaseTemplateSandbox:
        def __init__(self) -> None:
            self.sandbox_id = "e2b-base-1"
            self.fs: dict[str, bytes] = {}
            self.commands = BaseTemplateCommands()
            self.files = FakeE2BFiles(self.fs)

        @classmethod
        async def create(cls, **kwargs: Any) -> "BaseTemplateSandbox":
            return cls()

    storage = InMemoryWorkspaceStorage()
    mgr = E2BSandboxManager(storage=storage, sandbox_cls=BaseTemplateSandbox)
    inst = await mgr.provision_or_resume_sandbox("chat-base", "ws-base")

    assert "sparkuser" in inst._sbx.commands.users
    assert "/workspace" in inst._sbx.commands.dirs

    res = await inst.execute_tool(
        ToolCallRequest(
            tool_call_id="w-base",
            tool_name="write_file",
            args={"path": "generate_plot.py", "content": "print('ok')\n"},
        ),
        run_id="r-base",
        turn_index=0,
    )
    assert not res.is_error
    assert res.output["bytes_written"] == len(b"print('ok')\n")
