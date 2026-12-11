"""
Local filesystem SandboxInstance and SandboxManager for dev and pytest suites.

Provides full behavioral parity with E2B sandboxes without requiring an E2B API key:
- Path canonicalization via resolve_workspace_path (rejects traversal & symlink escapes)
- Filtered pre/post manifest diffing ignoring DEFAULT_IGNORED_DIRS
- Collision-free .spark/logs/{run_id}_t{turn_index}_{tool_call_id}.log offloading
- Subprocess timeout & process-group SIGKILL cancellation
- Integration with WorkspaceStorage for hydration, snapshots, and pause/resume
"""

from __future__ import annotations

import asyncio
import fnmatch
import os
import re
import shutil
import signal
import tempfile
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from app.sandbox.base import SandboxInstance, SandboxManager
from app.sandbox.log_offload import truncate_excerpt, write_command_log
from app.sandbox.manifest import (
    capture_workspace_manifest,
    diff_manifests,
    guess_mime_type,
)
from app.sandbox.models import (
    ArtifactDelta,
    EditFileArgs,
    ExecHandle,
    ExecuteCommandArgs,
    FindFilesArgs,
    GrepArgs,
    ListFilesArgs,
    ReadFileArgs,
    SandboxToolResult,
    ToolCallRequest,
    WorkspaceFileEntry,
    WriteFileArgs,
)
from app.sandbox.path_guard import (
    DEFAULT_IGNORED_DIRS,
    is_ignored_path,
    resolve_workspace_path,
    to_workspace_relative_path,
)
from app.sandbox.workspace_storage import (
    WorkspaceStorage,
    create_tar_gz_from_dir,
    extract_tar_gz_to_dir,
)

_SAFE_ENV_KEYS = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "TZ")
_MAX_GREP_MATCHES = 200
_MAX_FILE_READ_CHARS = 65536


def _map_workspace_arg(raw_path: str, workspace_root: Path) -> str:
    """
    Map virtual '/workspace' prefixes to the local sandbox root directory
    when running locally outside /workspace, while preserving '..' segments
    so resolve_workspace_path still rejects any escape attempts.
    """
    if raw_path == "/workspace":
        return str(workspace_root)
    if raw_path.startswith("/workspace/"):
        return str(workspace_root / raw_path[len("/workspace/") :])
    return raw_path


def _sanitized_sandbox_env(workspace_root: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    for key in _SAFE_ENV_KEYS:
        if key in os.environ:
            env[key] = os.environ[key]
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    env.setdefault("LANG", "C.UTF-8")
    env["HOME"] = str(workspace_root)
    env["WORKSPACE"] = str(workspace_root)
    env["USER"] = "sparkuser"
    cache_root = Path(tempfile.gettempdir()) / "spark_sandbox_cache"
    env.setdefault("PIP_CACHE_DIR", str(cache_root / "pip"))
    env.setdefault("MPLCONFIGDIR", str(cache_root / "matplotlib"))
    return env


class LocalSandboxInstance(SandboxInstance):
    """Isolated local-directory sandbox executing all 7 Spark tools."""

    def __init__(
        self,
        sandbox_id: str,
        workspace_id: str,
        workspace_root: Path,
        status: str = "warm_ready",
    ) -> None:
        self.sandbox_id = sandbox_id
        self.workspace_id = workspace_id
        self.workspace_root = Path(os.path.realpath(workspace_root))
        self.workspace_root.mkdir(parents=True, exist_ok=True)
        self.status = status
        self._tasks: dict[str, asyncio.Task[SandboxToolResult]] = {}
        self._processes: dict[str, asyncio.subprocess.Process] = {}

    def _resolve(self, raw_path: str) -> Path:
        mapped = _map_workspace_arg(raw_path, self.workspace_root)
        return resolve_workspace_path(mapped, workspace_root=self.workspace_root)

    async def start_tool(
        self,
        tool_call: ToolCallRequest,
        run_id: str,
        turn_index: int,
    ) -> ExecHandle:
        handle_id = f"{run_id}:{turn_index}:{tool_call.tool_call_id}:{uuid.uuid4().hex[:8]}"
        handle = ExecHandle(
            tool_call=tool_call,
            run_id=run_id,
            turn_index=turn_index,
            handle_id=handle_id,
        )
        task = asyncio.create_task(
            self._dispatch_tool(tool_call=tool_call, run_id=run_id, turn_index=turn_index, handle_id=handle_id)
        )
        self._tasks[handle_id] = task
        return handle

    async def wait_tool(self, handle: ExecHandle) -> SandboxToolResult:
        task = self._tasks.get(handle.handle_id)
        if task is None:
            return SandboxToolResult(
                output={"error": "Unknown execution handle."},
                exit_code=None,
                is_error=True,
                error_message="Unknown execution handle.",
            )
        try:
            return await task
        finally:
            self._tasks.pop(handle.handle_id, None)
            self._processes.pop(handle.handle_id, None)

    async def kill_process(self, handle: ExecHandle) -> None:
        proc = self._processes.get(handle.handle_id)
        if proc is not None and proc.returncode is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except Exception:
                proc.kill()
        task = self._tasks.get(handle.handle_id)
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def _dispatch_tool(
        self,
        tool_call: ToolCallRequest,
        run_id: str,
        turn_index: int,
        handle_id: str,
    ) -> SandboxToolResult:
        self.status = "busy"
        try:
            name = tool_call.tool_name
            args = tool_call.args or {}
            if name == "execute_command":
                parsed = ExecuteCommandArgs(**args)
                return await self._run_execute_command(
                    parsed, run_id=run_id, turn_index=turn_index, tool_call_id=tool_call.tool_call_id, handle_id=handle_id
                )
            if name == "read_file":
                return self._run_read_file(ReadFileArgs(**args))
            if name == "write_file":
                return self._run_write_file(WriteFileArgs(**args))
            if name == "edit_file":
                return self._run_edit_file(EditFileArgs(**args))
            if name == "list_files":
                return self._run_list_files(ListFilesArgs(**args))
            if name == "grep":
                return self._run_grep(GrepArgs(**args))
            if name == "find_files":
                return self._run_find_files(FindFilesArgs(**args))
            return SandboxToolResult(
                output={"error": f"Unknown tool '{name}'."},
                exit_code=None,
                is_error=True,
                error_message=f"Unknown tool '{name}'.",
            )
        except PermissionError as exc:
            return SandboxToolResult(
                output={"error": str(exc)},
                exit_code=None,
                is_error=True,
                error_message=str(exc),
            )
        except Exception as exc:
            return SandboxToolResult(
                output={"error": str(exc)},
                exit_code=None,
                is_error=True,
                error_message=str(exc),
            )
        finally:
            if self.status == "busy":
                self.status = "warm_ready"

    async def _run_execute_command(
        self,
        args: ExecuteCommandArgs,
        run_id: str,
        turn_index: int,
        tool_call_id: str,
        handle_id: str,
    ) -> SandboxToolResult:
        cwd = self._resolve(args.working_directory)
        if not cwd.exists() or not cwd.is_dir():
            return SandboxToolResult(
                output={"error": f"Working directory does not exist: {args.working_directory}"},
                exit_code=None,
                is_error=True,
                error_message=f"Working directory does not exist: {args.working_directory}",
            )

        before_manifest = capture_workspace_manifest(self.workspace_root, DEFAULT_IGNORED_DIRS)

        proc = await asyncio.create_subprocess_shell(
            args.command,
            cwd=str(cwd),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_sanitized_sandbox_env(self.workspace_root),
            start_new_session=True,
        )
        self._processes[handle_id] = proc

        timed_out = False
        stdout_bytes = b""
        stderr_bytes = b""
        try:
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                proc.communicate(),
                timeout=args.timeout_seconds,
            )
        except asyncio.TimeoutError:
            timed_out = True
            try:
                os.killpg(proc.pid, signal.SIGTERM)
                await asyncio.sleep(0.2)
                if proc.returncode is None:
                    os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            stdout_bytes, stderr_bytes = await proc.communicate()
        except asyncio.CancelledError:
            if proc.returncode is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except Exception:
                pass
            transport = getattr(proc, "_transport", None)
            if transport is not None:
                transport.close()
            raise

        stdout_text = stdout_bytes.decode("utf-8", errors="replace")
        stderr_text = stderr_bytes.decode("utf-8", errors="replace")
        exit_code = -1 if timed_out else (proc.returncode if proc.returncode is not None else 0)

        log_path = write_command_log(
            workspace_root=self.workspace_root,
            run_id=run_id,
            turn_index=turn_index,
            tool_call_id=tool_call_id,
            command=args.command,
            exit_code=exit_code,
            stdout=stdout_text,
            stderr=stderr_text,
        )

        after_manifest = capture_workspace_manifest(self.workspace_root, DEFAULT_IGNORED_DIRS)
        raw_deltas = diff_manifests(before_manifest, after_manifest)
        artifacts_changed = [
            ArtifactDelta(
                path=d.path,
                action=d.action,  # type: ignore[arg-type]
                size_bytes=d.size_bytes,
                mime_type=d.mime_type,
            )
            for d in raw_deltas
        ]

        stdout_excerpt = truncate_excerpt(stdout_text)
        stderr_excerpt = truncate_excerpt(stderr_text)
        if timed_out:
            err_msg = f"Command timed out after {args.timeout_seconds}s."
            is_error = True
        elif exit_code != 0:
            err_msg = stderr_excerpt or f"Command exited with non-zero status {exit_code}."
            is_error = True
        else:
            err_msg = None
            is_error = False

        return SandboxToolResult(
            output={
                "stdout_excerpt": stdout_excerpt,
                "stderr_excerpt": stderr_excerpt,
                "exit_code": exit_code,
                "log_path": log_path,
            },
            exit_code=exit_code,
            artifacts_changed=artifacts_changed,
            log_path=log_path,
            is_error=is_error,
            error_message=err_msg,
        )

    def _run_read_file(self, args: ReadFileArgs) -> SandboxToolResult:
        target = self._resolve(args.path)
        if not target.exists():
            msg = f"File not found: {args.path}"
            return SandboxToolResult(output={"error": msg}, exit_code=None, is_error=True, error_message=msg)
        if not target.is_file():
            msg = f"Path is not a file: {args.path}"
            return SandboxToolResult(output={"error": msg}, exit_code=None, is_error=True, error_message=msg)

        text = target.read_text(encoding="utf-8", errors="replace")
        lines = text.splitlines()
        start = (args.start_line - 1) if args.start_line is not None else 0
        end = args.end_line if args.end_line is not None else len(lines)
        if start < 0:
            start = 0
        if args.start_line is not None and args.end_line is not None and args.end_line < args.start_line:
            msg = f"Invalid line range: start_line={args.start_line} > end_line={args.end_line}."
            return SandboxToolResult(output={"error": msg}, exit_code=None, is_error=True, error_message=msg)

        sliced = lines[start:end]
        numbered = [f"{idx}: {line}" for idx, line in enumerate(sliced, start=start + 1)]
        content = "\n".join(numbered)
        if len(content) > _MAX_FILE_READ_CHARS:
            content = content[:_MAX_FILE_READ_CHARS] + "\n... [truncated; specify narrower start_line/end_line]"

        return SandboxToolResult(
            output={
                "path": to_workspace_relative_path(target, self.workspace_root),
                "total_lines": len(lines),
                "start_line": start + 1 if lines else 0,
                "end_line": min(end, len(lines)),
                "content": content,
            },
            exit_code=None,
            is_error=False,
        )

    def _run_write_file(self, args: WriteFileArgs) -> SandboxToolResult:
        target = self._resolve(args.path)
        existed = target.exists()
        target.parent.mkdir(parents=True, exist_ok=True)
        encoded = args.content.encode("utf-8")
        target.write_bytes(encoded)
        rel_path = to_workspace_relative_path(target, self.workspace_root)
        deltas: list[ArtifactDelta] = []
        if not is_ignored_path(rel_path, DEFAULT_IGNORED_DIRS):
            deltas.append(
                ArtifactDelta(
                    path=rel_path,
                    action="modified" if existed else "created",
                    size_bytes=len(encoded),
                    mime_type=guess_mime_type(rel_path),
                )
            )
        return SandboxToolResult(
            output={"path": rel_path, "bytes_written": len(encoded)},
            exit_code=None,
            artifacts_changed=deltas,
            is_error=False,
        )

    def _run_edit_file(self, args: EditFileArgs) -> SandboxToolResult:
        target_path = self._resolve(args.path)
        if not target_path.exists() or not target_path.is_file():
            msg = f"File not found: {args.path}"
            return SandboxToolResult(output={"error": msg}, exit_code=None, is_error=True, error_message=msg)
        if not args.target:
            msg = "Edit target must be a non-empty string."
            return SandboxToolResult(output={"error": msg}, exit_code=None, is_error=True, error_message=msg)

        original = target_path.read_text(encoding="utf-8", errors="replace")
        if args.target not in original:
            msg = f"Target block not found in {args.path}."
            return SandboxToolResult(output={"error": msg}, exit_code=None, is_error=True, error_message=msg)

        updated = original.replace(args.target, args.replacement, 1)
        encoded = updated.encode("utf-8")
        target_path.write_bytes(encoded)
        rel_path = to_workspace_relative_path(target_path, self.workspace_root)
        deltas: list[ArtifactDelta] = []
        if not is_ignored_path(rel_path, DEFAULT_IGNORED_DIRS):
            deltas.append(
                ArtifactDelta(
                    path=rel_path,
                    action="modified",
                    size_bytes=len(encoded),
                    mime_type=guess_mime_type(rel_path),
                )
            )
        return SandboxToolResult(
            output={"path": rel_path, "bytes_written": len(encoded)},
            exit_code=None,
            artifacts_changed=deltas,
            is_error=False,
        )

    def _run_list_files(self, args: ListFilesArgs) -> SandboxToolResult:
        base = self._resolve(args.directory)
        if not base.exists() or not base.is_dir():
            msg = f"Directory not found: {args.directory}"
            return SandboxToolResult(output={"error": msg}, exit_code=None, is_error=True, error_message=msg)

        entries: list[dict[str, Any]] = []
        if args.recursive:
            for current_dir, dirnames, filenames in os.walk(base, followlinks=False):
                dirnames[:] = sorted(d for d in dirnames if d not in DEFAULT_IGNORED_DIRS)
                curr = Path(current_dir)
                for d in dirnames:
                    rel = (curr / d).relative_to(self.workspace_root).as_posix()
                    entries.append({"path": rel, "type": "dir"})
                for f in sorted(filenames):
                    fp = curr / f
                    if fp.is_symlink():
                        try:
                            resolve_workspace_path(str(fp), self.workspace_root)
                        except PermissionError:
                            continue
                    rel = fp.relative_to(self.workspace_root).as_posix()
                    if not is_ignored_path(rel, DEFAULT_IGNORED_DIRS):
                        entries.append({"path": rel, "type": "file", "size_bytes": fp.stat().st_size})
        else:
            for child in sorted(base.iterdir(), key=lambda p: (not p.is_dir(), p.name)):
                if child.name in DEFAULT_IGNORED_DIRS:
                    continue
                if child.is_symlink():
                    try:
                        resolve_workspace_path(str(child), self.workspace_root)
                    except PermissionError:
                        continue
                rel = child.relative_to(self.workspace_root).as_posix()
                if child.is_dir():
                    entries.append({"path": rel, "type": "dir"})
                elif child.is_file():
                    entries.append({"path": rel, "type": "file", "size_bytes": child.stat().st_size})

        return SandboxToolResult(output={"entries": entries}, exit_code=None, is_error=False)

    def _run_grep(self, args: GrepArgs) -> SandboxToolResult:
        target = self._resolve(args.path)
        if not target.exists():
            msg = f"Path not found: {args.path}"
            return SandboxToolResult(output={"error": msg}, exit_code=None, is_error=True, error_message=msg)

        try:
            pattern = re.compile(args.pattern)
        except re.error:
            pattern = re.compile(re.escape(args.pattern))

        files_to_search: list[Path] = []
        if target.is_file():
            files_to_search.append(target)
        else:
            for current_dir, dirnames, filenames in os.walk(target, followlinks=False):
                dirnames[:] = sorted(d for d in dirnames if d not in DEFAULT_IGNORED_DIRS)
                curr = Path(current_dir)
                for fname in sorted(filenames):
                    if args.include_glob and not fnmatch.fnmatch(fname, args.include_glob):
                        continue
                    fp = curr / fname
                    if fp.is_symlink():
                        try:
                            resolve_workspace_path(str(fp), self.workspace_root)
                        except PermissionError:
                            continue
                    rel = fp.relative_to(self.workspace_root).as_posix()
                    if not is_ignored_path(rel, DEFAULT_IGNORED_DIRS) and fp.is_file():
                        files_to_search.append(fp)

        matches: list[dict[str, Any]] = []
        for fp in files_to_search:
            try:
                content = fp.read_text(encoding="utf-8", errors="strict")
            except UnicodeDecodeError:
                continue
            rel = fp.relative_to(self.workspace_root).as_posix()
            for lineno, line in enumerate(content.splitlines(), start=1):
                if pattern.search(line):
                    matches.append({"path": rel, "line": lineno, "text": line})
                    if len(matches) >= _MAX_GREP_MATCHES:
                        return SandboxToolResult(
                            output={"matches": matches, "truncated": True},
                            exit_code=None,
                            is_error=False,
                        )
        return SandboxToolResult(
            output={"matches": matches, "truncated": False},
            exit_code=None,
            is_error=False,
        )

    def _run_find_files(self, args: FindFilesArgs) -> SandboxToolResult:
        raw = args.glob_pattern.lstrip("/")
        if raw.startswith("..") or "/../" in raw or raw == "..":
            raise PermissionError(f"Glob pattern escapes workspace: '{args.glob_pattern}'")

        matched: list[str] = []
        for current_dir, dirnames, filenames in os.walk(self.workspace_root, followlinks=False):
            dirnames[:] = sorted(d for d in dirnames if d not in DEFAULT_IGNORED_DIRS)
            curr = Path(current_dir)
            for fname in sorted(filenames):
                fp = curr / fname
                rel = fp.relative_to(self.workspace_root).as_posix()
                if is_ignored_path(rel, DEFAULT_IGNORED_DIRS):
                    continue
                if fnmatch.fnmatch(rel, raw) or (raw.startswith("**/") and fnmatch.fnmatch(rel, raw[3:])):
                    matched.append(rel)
        return SandboxToolResult(output={"files": sorted(matched)}, exit_code=None, is_error=False)

    async def export_tar_bytes(self) -> bytes:
        return await asyncio.to_thread(create_tar_gz_from_dir, self.workspace_root, DEFAULT_IGNORED_DIRS)

    async def import_tar_bytes(self, archive_bytes: bytes) -> None:
        await asyncio.to_thread(extract_tar_gz_to_dir, archive_bytes, self.workspace_root, DEFAULT_IGNORED_DIRS)

    async def write_workspace_file(self, rel_path: str, content: str) -> None:
        target = self._resolve(rel_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    async def read_workspace_file(self, rel_path: str) -> str:
        target = self._resolve(rel_path)
        if not target.exists() or not target.is_file():
            raise FileNotFoundError(f"File not found: {rel_path}")
        return target.read_text(encoding="utf-8", errors="replace")

    async def list_workspace_files(self, rel_path: str = ".") -> list[WorkspaceFileEntry]:
        target = self._resolve(rel_path)
        if not target.exists() or not target.is_dir():
            return []
        entries: list[WorkspaceFileEntry] = []
        for child in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name)):
            if child.name in DEFAULT_IGNORED_DIRS:
                continue
            rel = child.relative_to(self.workspace_root).as_posix()
            if child.is_dir():
                entries.append(WorkspaceFileEntry(path=rel, is_dir=True))
            elif child.is_file():
                entries.append(
                    WorkspaceFileEntry(
                        path=rel,
                        is_dir=False,
                        size_bytes=child.stat().st_size,
                        mime_type=guess_mime_type(rel),
                    )
                )
        return entries

    async def pause(self) -> None:
        self.status = "suspended"

    async def kill(self) -> None:
        for handle_id in list(self._tasks.keys()):
            task = self._tasks.get(handle_id)
            if task and not task.done():
                task.cancel()
        self.status = "terminated"
        if self.workspace_root.exists():
            shutil.rmtree(self.workspace_root, ignore_errors=True)


LookupSandboxIdCallback = Callable[[str], Awaitable[Optional[str]]]


class LocalSandboxManager(SandboxManager):
    """
    Local SandboxManager backed by isolated per-workspace directories and WorkspaceStorage.
    """

    def __init__(
        self,
        base_dir: Path | str,
        storage: WorkspaceStorage,
        lookup_sandbox_id_cb: LookupSandboxIdCallback | None = None,
    ) -> None:
        self.base_dir = Path(base_dir)
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.storage = storage
        self.lookup_sandbox_id_cb = lookup_sandbox_id_cb
        self._sandboxes: dict[str, LocalSandboxInstance] = {}

    def _workspace_dir(self, workspace_id: str) -> Path:
        return resolve_workspace_path(workspace_id, workspace_root=self.base_dir)

    async def provision_or_resume_sandbox(
        self,
        chat_id: str,
        workspace_id: str,
        hint_sandbox_id: Optional[str] = None,
    ) -> LocalSandboxInstance:
        authoritative_id = (
            await self.lookup_sandbox_id_cb(workspace_id)
            if self.lookup_sandbox_id_cb is not None
            else hint_sandbox_id
        )
        if authoritative_id and authoritative_id in self._sandboxes:
            instance = self._sandboxes[authoritative_id]
            if instance.status != "terminated":
                instance.status = "warm_ready"
                return instance

        sandbox_id = f"local-{workspace_id[:8]}-{uuid.uuid4().hex[:8]}"
        ws_dir = self._workspace_dir(workspace_id)
        instance = LocalSandboxInstance(
            sandbox_id=sandbox_id,
            workspace_id=workspace_id,
            workspace_root=ws_dir,
            status="warm_ready",
        )
        await self.storage.hydrate_sandbox(chat_id=chat_id, workspace_id=workspace_id, sandbox=instance)
        self._sandboxes[sandbox_id] = instance
        return instance

    async def get_or_resume_sandbox(
        self,
        chat_id: str,
        workspace_id: str,
        hint_sandbox_id: Optional[str] = None,
    ) -> LocalSandboxInstance:
        authoritative_id = (
            await self.lookup_sandbox_id_cb(workspace_id)
            if self.lookup_sandbox_id_cb is not None
            else hint_sandbox_id
        )
        if authoritative_id and authoritative_id in self._sandboxes:
            instance = self._sandboxes[authoritative_id]
            if instance.status in ("warm_ready", "busy"):
                return instance
            if instance.status == "suspended":
                instance.status = "warm_ready"
                return instance

        return await self.provision_or_resume_sandbox(
            chat_id=chat_id,
            workspace_id=workspace_id,
            hint_sandbox_id=authoritative_id,
        )

    async def pause_sandbox(
        self,
        chat_id: str,
        workspace_id: str,
        sandbox_id: str,
    ) -> None:
        instance = self._sandboxes.get(sandbox_id)
        if instance is None:
            return
        await self.storage.snapshot_from_sandbox(
            chat_id=chat_id,
            workspace_id=workspace_id,
            sandbox=instance,
        )
        await instance.pause()

    async def destroy_sandbox(self, sandbox_id: str) -> None:
        instance = self._sandboxes.pop(sandbox_id, None)
        if instance is not None:
            await instance.kill()
