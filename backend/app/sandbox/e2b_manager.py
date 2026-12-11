"""
E2B MicroVM SandboxInstance and SandboxManager backed by S3 WorkspaceStorage.

All commands inside the E2B microVM run as non-root `sparkuser` inside
`/workspace` with strict remote `realpath` canonicalization, filtered
manifest diffing (DEFAULT_IGNORED_DIRS), and collision-free `.spark/logs/`
offloading.
"""

from __future__ import annotations

import asyncio
import fnmatch
import json
import os
import posixpath
import re
import shlex
import uuid
from typing import Any, Awaitable, Callable, Optional

from app.sandbox.base import SandboxInstance, SandboxManager
from app.sandbox.log_offload import (
    build_log_relative_path,
    format_log_contents,
    truncate_excerpt,
)
from app.sandbox.manifest import FileStatEntry, diff_manifests, guess_mime_type
from app.sandbox.models import (
    ArtifactDelta,
    EditFileArgs,
    ExecHandle,
    ExecuteCommandArgs,
    FindFilesArgs,
    GrepArgs,
    ListFilesArgs,
    ReadFileArgs,
    SandboxInfrastructureError,
    SandboxToolResult,
    ToolCallRequest,
    WorkspaceFileEntry,
    WriteFileArgs,
)
from app.sandbox.path_guard import (
    DEFAULT_IGNORED_DIRS,
    is_ignored_path,
    resolve_virtual_posix_path,
)
from app.sandbox.workspace_storage import WorkspaceStorage

E2B_WORKSPACE_ROOT = "/workspace"
E2B_SANDBOX_USER = "sparkuser"

try:
    from e2b import AsyncSandbox as _DefaultE2BAsyncSandbox  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - optional when e2b is not installed
    _DefaultE2BAsyncSandbox = None


LookupSandboxIdCallback = Callable[[str], Awaitable[Optional[str]]]


def _is_infra_exception(exc: Exception) -> bool:
    """Distinguish sandbox transport/VM failure from recoverable tool errors."""
    if isinstance(exc, (PermissionError, FileNotFoundError, IsADirectoryError, ValueError)):
        return False
    name = exc.__class__.__name__.lower()
    if any(token in name for token in ("timeout", "sandbox", "connection", "rpc", "http", "transport")):
        return True
    return isinstance(exc, (ConnectionError, OSError))


class E2BSandboxInstance(SandboxInstance):
    """
    SandboxInstance wrapping an E2B AsyncSandbox running as non-root `sparkuser`.
    """

    def __init__(
        self,
        e2b_sandbox: Any,
        workspace_id: str,
        sandbox_id: Optional[str] = None,
        status: str = "warm_ready",
        user: str = E2B_SANDBOX_USER,
        workspace_root: str = E2B_WORKSPACE_ROOT,
    ) -> None:
        self._sbx = e2b_sandbox
        self.sandbox_id = sandbox_id or str(getattr(e2b_sandbox, "sandbox_id", uuid.uuid4().hex))
        self.workspace_id = workspace_id
        self.status = status
        self.user = user
        self.workspace_root = workspace_root.rstrip("/") or "/workspace"
        self._tasks: dict[str, asyncio.Task[SandboxToolResult]] = {}
        self._remote_handles: dict[str, Any] = {}
        self._initialized: bool = False

    async def ensure_initialized(self) -> None:
        """
        Ensure `self.user` (e.g. `sparkuser`) and `self.workspace_root` (`/workspace`)
        exist and are writable inside the E2B microVM.

        Allows E2B's default base template (which ships only with `root` and `user`)
        to work out of the box when no custom `E2B_TEMPLATE` is configured.
        """
        if self._initialized:
            return

        check_cmd = (
            f"test -d {shlex.quote(self.workspace_root)} "
            f"&& test -w {shlex.quote(self.workspace_root)}"
        )
        try:
            code, _, _ = await self._run_cmd(check_cmd, cwd="/", timeout=15)
            if code == 0:
                self._initialized = True
                return
        except Exception:
            pass

        bootstrap_cmd = (
            f"id -u {shlex.quote(self.user)} >/dev/null 2>&1 "
            f"|| useradd -m -s /bin/bash {shlex.quote(self.user)}; "
            f"mkdir -p {shlex.quote(self.workspace_root)} && "
            f"chown -R {shlex.quote(self.user)}:{shlex.quote(self.user)} {shlex.quote(self.workspace_root)}"
        )
        try:
            res = await self._sbx.commands.run(
                bootstrap_cmd,
                cwd="/",
                user="root",
                timeout=30,
            )
            if int(getattr(res, "exit_code", 0)) == 0:
                self._initialized = True
                return
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

        # Fallback for templates that restrict root: create workspace as default `user`
        for candidate_user in ("user", None):
            try:
                kwargs: dict[str, Any] = {"cwd": "/", "timeout": 15}
                if candidate_user is not None:
                    kwargs["user"] = candidate_user
                res = await self._sbx.commands.run(
                    f"mkdir -p {shlex.quote(self.workspace_root)}",
                    **kwargs,
                )
                if int(getattr(res, "exit_code", 0)) == 0:
                    if candidate_user is not None:
                        self.user = candidate_user
                    self._initialized = True
                    return
            except asyncio.CancelledError:
                raise
            except Exception:
                continue

    async def _run_cmd(
        self,
        command: str,
        *,
        cwd: Optional[str] = None,
        timeout: int = 60,
    ) -> tuple[int, str, str]:
        try:
            res = await self._sbx.commands.run(
                command,
                cwd=cwd or self.workspace_root,
                user=self.user,
                timeout=timeout,
            )
            exit_code = int(getattr(res, "exit_code", 0))
            stdout = str(getattr(res, "stdout", "") or "")
            stderr = str(getattr(res, "stderr", "") or "")
            return exit_code, stdout, stderr
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Some E2B SDK versions raise CommandExitException on non-zero exit
            if hasattr(exc, "exit_code"):
                return (
                    int(getattr(exc, "exit_code")),
                    str(getattr(exc, "stdout", "") or ""),
                    str(getattr(exc, "stderr", "") or str(exc)),
                )
            if _is_infra_exception(exc):
                raise SandboxInfrastructureError(f"E2B command execution failed: {exc}") from exc
            raise

    async def _resolve_remote_path(self, raw_path: str) -> str:
        """
        Pre-validate lexically AND resolve realpath inside the guest microVM so
        symlinks residing on the sandbox filesystem cannot escape /workspace.
        """
        pre_checked = resolve_virtual_posix_path(raw_path, workspace_root=self.workspace_root)
        script = (
            "import os, sys\n"
            "root = os.path.realpath(sys.argv[1])\n"
            "resolved = os.path.realpath(sys.argv[2])\n"
            "if resolved != root and not resolved.startswith(root.rstrip('/') + '/'):\n"
            "    sys.stderr.write(f'OUTSIDE:{resolved}')\n"
            "    sys.exit(43)\n"
            "sys.stdout.write(resolved)\n"
        )
        cmd = f"python3 -c {shlex.quote(script)} {shlex.quote(self.workspace_root)} {shlex.quote(pre_checked.as_posix())}"
        exit_code, stdout, stderr = await self._run_cmd(cmd, cwd=self.workspace_root, timeout=15)
        if exit_code == 43:
            raise PermissionError(
                f"Path '{raw_path}' resolves to '{stderr.replace('OUTSIDE:', '')}', outside '{self.workspace_root}'."
            )
        if exit_code != 0:
            raise SandboxInfrastructureError(
                f"Failed resolving guest path '{raw_path}': {stderr or stdout}"
            )
        return stdout.strip() or pre_checked.as_posix()

    def _to_rel_path(self, resolved_abs: str) -> str:
        if resolved_abs == self.workspace_root:
            return "."
        prefix = self.workspace_root.rstrip("/") + "/"
        if resolved_abs.startswith(prefix):
            return resolved_abs[len(prefix) :]
        return resolved_abs.lstrip("/")

    async def _capture_remote_manifest(self) -> dict[str, FileStatEntry]:
        ignored = sorted(DEFAULT_IGNORED_DIRS)
        script = (
            "import hashlib, json, os, sys\n"
            "root = os.path.realpath(sys.argv[1])\n"
            "ignored = set(json.loads(sys.argv[2]))\n"
            "out = {}\n"
            "if os.path.exists(root):\n"
            "    for cur, dirs, files in os.walk(root, followlinks=False):\n"
            "        dirs[:] = sorted(d for d in dirs if d not in ignored)\n"
            "        for fn in sorted(files):\n"
            "            fp = os.path.join(cur, fn)\n"
            "            if os.path.islink(fp) or not os.path.isfile(fp):\n"
            "                continue\n"
            "            rel = os.path.relpath(fp, root).replace(os.sep, '/')\n"
            "            if any(p in ignored for p in rel.split('/')):\n"
            "                continue\n"
            "            st = os.stat(fp)\n"
            "            h = hashlib.sha256()\n"
            "            with open(fp, 'rb') as f:\n"
            "                for chunk in iter(lambda: f.read(65536), b''):\n"
            "                    h.update(chunk)\n"
            "            out[rel] = [st.st_size, st.st_mtime_ns, h.hexdigest()]\n"
            "sys.stdout.write(json.dumps(out))\n"
        )
        cmd = f"python3 -c {shlex.quote(script)} {shlex.quote(self.workspace_root)} {shlex.quote(json.dumps(ignored))}"
        exit_code, stdout, stderr = await self._run_cmd(cmd, cwd=self.workspace_root, timeout=30)
        if exit_code != 0:
            raise SandboxInfrastructureError(f"Failed capturing E2B manifest: {stderr}")
        raw = json.loads(stdout or "{}")
        return {
            path: FileStatEntry(size_bytes=vals[0], mtime_ns=vals[1], sha256=vals[2])
            for path, vals in raw.items()
        }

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
            self._dispatch_tool(
                tool_call=tool_call,
                run_id=run_id,
                turn_index=turn_index,
                handle_id=handle_id,
            )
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
            self._remote_handles.pop(handle.handle_id, None)

    async def kill_process(self, handle: ExecHandle) -> None:
        remote_handle = self._remote_handles.get(handle.handle_id)
        if remote_handle is not None and hasattr(remote_handle, "kill"):
            try:
                await remote_handle.kill()
            except Exception:
                pass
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
                return await self._run_execute_command(
                    ExecuteCommandArgs(**args),
                    run_id=run_id,
                    turn_index=turn_index,
                    tool_call_id=tool_call.tool_call_id,
                    handle_id=handle_id,
                )
            if name == "read_file":
                return await self._run_read_file(ReadFileArgs(**args))
            if name == "write_file":
                return await self._run_write_file(WriteFileArgs(**args))
            if name == "edit_file":
                return await self._run_edit_file(EditFileArgs(**args))
            if name == "list_files":
                return await self._run_list_files(ListFilesArgs(**args))
            if name == "grep":
                return await self._run_grep(GrepArgs(**args))
            if name == "find_files":
                return await self._run_find_files(FindFilesArgs(**args))
            return SandboxToolResult(
                output={"error": f"Unknown tool '{name}'."},
                exit_code=None,
                is_error=True,
                error_message=f"Unknown tool '{name}'.",
            )
        except SandboxInfrastructureError:
            raise
        except PermissionError as exc:
            return SandboxToolResult(
                output={"error": str(exc)},
                exit_code=None,
                is_error=True,
                error_message=str(exc),
            )
        except Exception as exc:
            if _is_infra_exception(exc):
                raise SandboxInfrastructureError(str(exc)) from exc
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
        resolved_cwd = await self._resolve_remote_path(args.working_directory)
        before_manifest = await self._capture_remote_manifest()

        timed_out = False
        try:
            exit_code, stdout_text, stderr_text = await asyncio.wait_for(
                self._run_cmd(args.command, cwd=resolved_cwd, timeout=args.timeout_seconds),
                timeout=args.timeout_seconds + 5,
            )
        except asyncio.TimeoutError:
            timed_out = True
            exit_code = -1
            stdout_text = ""
            stderr_text = f"Command timed out after {args.timeout_seconds}s."

        rel_log = build_log_relative_path(run_id, turn_index, tool_call_id)
        abs_log = f"{self.workspace_root}/{rel_log}"
        log_body = format_log_contents(
            command=args.command,
            exit_code=exit_code,
            stdout=stdout_text,
            stderr=stderr_text,
        )
        await self._sbx.files.write(abs_log, log_body, user=self.user)

        after_manifest = await self._capture_remote_manifest()
        deltas = [
            ArtifactDelta(
                path=d.path,
                action=d.action,  # type: ignore[arg-type]
                size_bytes=d.size_bytes,
                mime_type=d.mime_type,
            )
            for d in diff_manifests(before_manifest, after_manifest)
        ]

        stdout_excerpt = truncate_excerpt(stdout_text)
        stderr_excerpt = truncate_excerpt(stderr_text)
        is_error = timed_out or exit_code != 0
        err_msg = (
            f"Command timed out after {args.timeout_seconds}s."
            if timed_out
            else (stderr_excerpt or f"Command exited with non-zero status {exit_code}.")
            if exit_code != 0
            else None
        )

        return SandboxToolResult(
            output={
                "stdout_excerpt": stdout_excerpt,
                "stderr_excerpt": stderr_excerpt,
                "exit_code": exit_code,
                "log_path": abs_log,
            },
            exit_code=exit_code,
            artifacts_changed=deltas,
            log_path=abs_log,
            is_error=is_error,
            error_message=err_msg,
        )

    async def _run_read_file(self, args: ReadFileArgs) -> SandboxToolResult:
        resolved = await self._resolve_remote_path(args.path)
        try:
            text = await self._sbx.files.read(resolved, user=self.user)
        except Exception as exc:
            if _is_infra_exception(exc):
                raise SandboxInfrastructureError(str(exc)) from exc
            msg = f"File not found or unreadable: {args.path}"
            return SandboxToolResult(output={"error": msg}, exit_code=None, is_error=True, error_message=msg)

        if isinstance(text, bytes):
            text = text.decode("utf-8", errors="replace")
        lines = text.splitlines()
        start = (args.start_line - 1) if args.start_line is not None else 0
        end = args.end_line if args.end_line is not None else len(lines)
        if args.start_line is not None and args.end_line is not None and args.end_line < args.start_line:
            msg = f"Invalid line range: start_line={args.start_line} > end_line={args.end_line}."
            return SandboxToolResult(output={"error": msg}, exit_code=None, is_error=True, error_message=msg)

        numbered = [f"{idx}: {line}" for idx, line in enumerate(lines[start:end], start=start + 1)]
        return SandboxToolResult(
            output={
                "path": self._to_rel_path(resolved),
                "total_lines": len(lines),
                "start_line": start + 1 if lines else 0,
                "end_line": min(end, len(lines)),
                "content": "\n".join(numbered),
            },
            exit_code=None,
            is_error=False,
        )

    async def _run_write_file(self, args: WriteFileArgs) -> SandboxToolResult:
        resolved = await self._resolve_remote_path(args.path)
        rel_path = self._to_rel_path(resolved)

        check_cmd = f"test -e {shlex.quote(resolved)}"
        existed_code, _, _ = await self._run_cmd(check_cmd, timeout=10)
        existed = existed_code == 0

        parent_dir = posixpath.dirname(resolved)
        await self._run_cmd(f"mkdir -p {shlex.quote(parent_dir)}", timeout=10)
        await self._sbx.files.write(resolved, args.content, user=self.user)

        size_bytes = len(args.content.encode("utf-8"))
        deltas: list[ArtifactDelta] = []
        if not is_ignored_path(rel_path, DEFAULT_IGNORED_DIRS):
            deltas.append(
                ArtifactDelta(
                    path=rel_path,
                    action="modified" if existed else "created",
                    size_bytes=size_bytes,
                    mime_type=guess_mime_type(rel_path),
                )
            )
        return SandboxToolResult(
            output={"path": rel_path, "bytes_written": size_bytes},
            exit_code=None,
            artifacts_changed=deltas,
            is_error=False,
        )

    async def _run_edit_file(self, args: EditFileArgs) -> SandboxToolResult:
        resolved = await self._resolve_remote_path(args.path)
        if not args.target:
            msg = "Edit target must be a non-empty string."
            return SandboxToolResult(output={"error": msg}, exit_code=None, is_error=True, error_message=msg)
        try:
            original = await self._sbx.files.read(resolved, user=self.user)
        except Exception as exc:
            if _is_infra_exception(exc):
                raise SandboxInfrastructureError(str(exc)) from exc
            msg = f"File not found: {args.path}"
            return SandboxToolResult(output={"error": msg}, exit_code=None, is_error=True, error_message=msg)

        if isinstance(original, bytes):
            original = original.decode("utf-8", errors="replace")
        if args.target not in original:
            msg = f"Target block not found in {args.path}."
            return SandboxToolResult(output={"error": msg}, exit_code=None, is_error=True, error_message=msg)

        updated = original.replace(args.target, args.replacement, 1)
        await self._sbx.files.write(resolved, updated, user=self.user)
        rel_path = self._to_rel_path(resolved)
        size_bytes = len(updated.encode("utf-8"))
        deltas: list[ArtifactDelta] = []
        if not is_ignored_path(rel_path, DEFAULT_IGNORED_DIRS):
            deltas.append(
                ArtifactDelta(
                    path=rel_path,
                    action="modified",
                    size_bytes=size_bytes,
                    mime_type=guess_mime_type(rel_path),
                )
            )
        return SandboxToolResult(
            output={"path": rel_path, "bytes_written": size_bytes},
            exit_code=None,
            artifacts_changed=deltas,
            is_error=False,
        )

    async def _run_list_files(self, args: ListFilesArgs) -> SandboxToolResult:
        resolved = await self._resolve_remote_path(args.directory)
        ignored = sorted(DEFAULT_IGNORED_DIRS)
        script = (
            "import json, os, sys\n"
            "root = os.path.realpath(sys.argv[1])\n"
            "base = os.path.realpath(sys.argv[2])\n"
            "recursive = sys.argv[3] == '1'\n"
            "ignored = set(json.loads(sys.argv[4]))\n"
            "if not os.path.isdir(base):\n"
            "    sys.exit(2)\n"
            "entries = []\n"
            "if recursive:\n"
            "    for cur, dirs, files in os.walk(base, followlinks=False):\n"
            "        dirs[:] = sorted(d for d in dirs if d not in ignored)\n"
            "        for d in dirs:\n"
            "            entries.append({'path': os.path.relpath(os.path.join(cur, d), root).replace(os.sep, '/'), 'type': 'dir'})\n"
            "        for f in sorted(files):\n"
            "            fp = os.path.join(cur, f)\n"
            "            if not os.path.islink(fp):\n"
            "                entries.append({'path': os.path.relpath(fp, root).replace(os.sep, '/'), 'type': 'file', 'size_bytes': os.stat(fp).st_size})\n"
            "else:\n"
            "    for name in sorted(os.listdir(base)):\n"
            "        if name in ignored:\n"
            "            continue\n"
            "        fp = os.path.join(base, name)\n"
            "        rel = os.path.relpath(fp, root).replace(os.sep, '/')\n"
            "        if os.path.isdir(fp):\n"
            "            entries.append({'path': rel, 'type': 'dir'})\n"
            "        elif os.path.isfile(fp):\n"
            "            entries.append({'path': rel, 'type': 'file', 'size_bytes': os.stat(fp).st_size})\n"
            "sys.stdout.write(json.dumps(entries))\n"
        )
        cmd = (
            f"python3 -c {shlex.quote(script)} {shlex.quote(self.workspace_root)} "
            f"{shlex.quote(resolved)} {'1' if args.recursive else '0'} {shlex.quote(json.dumps(ignored))}"
        )
        exit_code, stdout, _ = await self._run_cmd(cmd, timeout=20)
        if exit_code == 2:
            msg = f"Directory not found: {args.directory}"
            return SandboxToolResult(output={"error": msg}, exit_code=None, is_error=True, error_message=msg)
        if exit_code != 0:
            raise SandboxInfrastructureError(f"Failed listing remote files in {args.directory}")
        return SandboxToolResult(output={"entries": json.loads(stdout or "[]")}, exit_code=None, is_error=False)

    async def _run_grep(self, args: GrepArgs) -> SandboxToolResult:
        resolved = await self._resolve_remote_path(args.path)
        ignored = sorted(DEFAULT_IGNORED_DIRS)
        script = (
            "import fnmatch, json, os, re, sys\n"
            "root = os.path.realpath(sys.argv[1])\n"
            "target = os.path.realpath(sys.argv[2])\n"
            "raw_pat = sys.argv[3]\n"
            "inc = sys.argv[4] or None\n"
            "ignored = set(json.loads(sys.argv[5]))\n"
            "if not os.path.exists(target):\n"
            "    sys.exit(2)\n"
            "try:\n"
            "    pat = re.compile(raw_pat)\n"
            "except re.error:\n"
            "    pat = re.compile(re.escape(raw_pat))\n"
            "files = [target] if os.path.isfile(target) else []\n"
            "if os.path.isdir(target):\n"
            "    for cur, dirs, fns in os.walk(target, followlinks=False):\n"
            "        dirs[:] = sorted(d for d in dirs if d not in ignored)\n"
            "        for fn in sorted(fns):\n"
            "            if inc and not fnmatch.fnmatch(fn, inc):\n"
            "                continue\n"
            "            fp = os.path.join(cur, fn)\n"
            "            if not os.path.islink(fp) and os.path.isfile(fp):\n"
            "                files.append(fp)\n"
            "matches = []\n"
            "truncated = False\n"
            "for fp in files:\n"
            "    try:\n"
            "        text = open(fp, 'r', encoding='utf-8').read()\n"
            "    except Exception:\n"
            "        continue\n"
            "    rel = os.path.relpath(fp, root).replace(os.sep, '/')\n"
            "    for idx, line in enumerate(text.splitlines(), 1):\n"
            "        if pat.search(line):\n"
            "            matches.append({'path': rel, 'line': idx, 'text': line})\n"
            "            if len(matches) >= 200:\n"
            "                truncated = True\n"
            "                break\n"
            "    if truncated:\n"
            "        break\n"
            "sys.stdout.write(json.dumps({'matches': matches, 'truncated': truncated}))\n"
        )
        cmd = (
            f"python3 -c {shlex.quote(script)} {shlex.quote(self.workspace_root)} "
            f"{shlex.quote(resolved)} {shlex.quote(args.pattern)} "
            f"{shlex.quote(args.include_glob or '')} {shlex.quote(json.dumps(ignored))}"
        )
        exit_code, stdout, _ = await self._run_cmd(cmd, timeout=30)
        if exit_code == 2:
            msg = f"Path not found: {args.path}"
            return SandboxToolResult(output={"error": msg}, exit_code=None, is_error=True, error_message=msg)
        if exit_code != 0:
            raise SandboxInfrastructureError(f"Failed grep in {args.path}")
        return SandboxToolResult(output=json.loads(stdout or "{}"), exit_code=None, is_error=False)

    async def _run_find_files(self, args: FindFilesArgs) -> SandboxToolResult:
        raw = args.glob_pattern.lstrip("/")
        if raw.startswith("..") or "/../" in raw or raw == "..":
            raise PermissionError(f"Glob pattern escapes workspace: '{args.glob_pattern}'")
        manifest = await self._capture_remote_manifest()
        matched = [
            rel
            for rel in sorted(manifest.keys())
            if fnmatch.fnmatch(rel, raw) or (raw.startswith("**/") and fnmatch.fnmatch(rel, raw[3:]))
        ]
        return SandboxToolResult(output={"files": matched}, exit_code=None, is_error=False)

    async def export_tar_bytes(self) -> bytes:
        excludes = " ".join(f"--exclude={shlex.quote(d)}" for d in sorted(DEFAULT_IGNORED_DIRS))
        tmp_archive = f"/tmp/spark_export_{uuid.uuid4().hex}.tar.gz"
        cmd = f"tar {excludes} -czf {shlex.quote(tmp_archive)} -C {shlex.quote(self.workspace_root)} ."
        exit_code, _, stderr = await self._run_cmd(cmd, timeout=120)
        if exit_code != 0:
            raise SandboxInfrastructureError(f"Failed creating E2B workspace snapshot: {stderr}")
        try:
            data = await self._sbx.files.read(tmp_archive, format="bytes", user=self.user)
            return bytes(data)
        finally:
            await self._run_cmd(f"rm -f {shlex.quote(tmp_archive)}", timeout=10)

    async def import_tar_bytes(self, archive_bytes: bytes) -> None:
        if not archive_bytes:
            return
        tmp_archive = f"/tmp/spark_import_{uuid.uuid4().hex}.tar.gz"
        await self._sbx.files.write(tmp_archive, archive_bytes, user=self.user)
        try:
            cmd = f"mkdir -p {shlex.quote(self.workspace_root)} && tar -xzf {shlex.quote(tmp_archive)} -C {shlex.quote(self.workspace_root)}"
            exit_code, _, stderr = await self._run_cmd(cmd, timeout=120)
            if exit_code != 0:
                raise SandboxInfrastructureError(f"Failed hydrating E2B workspace: {stderr}")
        finally:
            await self._run_cmd(f"rm -f {shlex.quote(tmp_archive)}", timeout=10)

    async def write_workspace_file(self, rel_path: str, content: str) -> None:
        resolved = await self._resolve_remote_path(rel_path)
        parent_dir = posixpath.dirname(resolved)
        await self._run_cmd(f"mkdir -p {shlex.quote(parent_dir)}", timeout=10)
        await self._sbx.files.write(resolved, content, user=self.user)

    async def read_workspace_file(self, rel_path: str) -> str:
        resolved = await self._resolve_remote_path(rel_path)
        data = await self._sbx.files.read(resolved, user=self.user)
        return data.decode("utf-8", errors="replace") if isinstance(data, bytes) else str(data)

    async def list_workspace_files(self, rel_path: str = ".") -> list[WorkspaceFileEntry]:
        res = await self._run_list_files(ListFilesArgs(directory=rel_path, recursive=False))
        if res.is_error:
            return []
        entries = []
        for item in res.output.get("entries", []):
            is_dir = item.get("type") == "dir"
            p = str(item["path"])
            entries.append(
                WorkspaceFileEntry(
                    path=p,
                    is_dir=is_dir,
                    size_bytes=int(item.get("size_bytes", 0)),
                    mime_type=None if is_dir else guess_mime_type(p),
                )
            )
        return entries

    async def pause(self) -> None:
        if hasattr(self._sbx, "pause"):
            await self._sbx.pause()
        elif hasattr(self._sbx, "beta_pause"):
            await self._sbx.beta_pause()
        self.status = "suspended"

    async def kill(self) -> None:
        for handle_id in list(self._tasks.keys()):
            task = self._tasks.get(handle_id)
            if task and not task.done():
                task.cancel()
        if hasattr(self._sbx, "kill"):
            await self._sbx.kill()
        self.status = "terminated"


class E2BSandboxManager(SandboxManager):
    """
    Phase 1 E2B SandboxManager paired with WorkspaceStorage (S3 snapshots).

    Always consults PostgreSQL's authoritative `workspaces.sandbox_id` via
    `lookup_sandbox_id_cb` before trusting a cached `hint_sandbox_id` so
    resume after >15m HITL pauses never connects to a stale/invalidated VM.
    """

    def __init__(
        self,
        storage: WorkspaceStorage,
        *,
        api_key: Optional[str] = None,
        template: Optional[str] = None,
        timeout_seconds: int = 900,
        sandbox_cls: Any | None = None,
        lookup_sandbox_id_cb: LookupSandboxIdCallback | None = None,
    ) -> None:
        self.storage = storage
        self.api_key = api_key or os.getenv("E2B_API_KEY")
        self.template = template or os.getenv("E2B_TEMPLATE")
        self.timeout_seconds = timeout_seconds
        self._sandbox_cls = sandbox_cls or _DefaultE2BAsyncSandbox
        self.lookup_sandbox_id_cb = lookup_sandbox_id_cb
        self._instances: dict[str, E2BSandboxInstance] = {}

    def _require_sandbox_cls(self) -> Any:
        if self._sandbox_cls is None:
            raise SandboxInfrastructureError(
                "e2b package is not installed; cannot provision E2B microVM."
            )
        return self._sandbox_cls

    async def _connect_or_resume_remote(self, sandbox_id: str) -> Any | None:
        sbx_cls = self._require_sandbox_cls()
        try:
            if hasattr(sbx_cls, "resume"):
                return await sbx_cls.resume(sandbox_id, api_key=self.api_key)
            if hasattr(sbx_cls, "connect"):
                return await sbx_cls.connect(sandbox_id, api_key=self.api_key)
        except Exception:
            return None
        return None

    async def _create_remote_sandbox(self, chat_id: str, workspace_id: str) -> Any:
        sbx_cls = self._require_sandbox_cls()
        kwargs: dict[str, Any] = {
            "timeout": self.timeout_seconds,
            "metadata": {"chat_id": chat_id, "workspace_id": workspace_id},
        }
        if self.api_key:
            kwargs["api_key"] = self.api_key
        if self.template:
            kwargs["template"] = self.template
        try:
            if hasattr(sbx_cls, "create"):
                return await sbx_cls.create(**kwargs)
            return await sbx_cls(**kwargs)
        except Exception as exc:
            raise SandboxInfrastructureError(f"Failed creating E2B sandbox: {exc}") from exc

    async def provision_or_resume_sandbox(
        self,
        chat_id: str,
        workspace_id: str,
        hint_sandbox_id: Optional[str] = None,
    ) -> E2BSandboxInstance:
        authoritative_id = (
            await self.lookup_sandbox_id_cb(workspace_id)
            if self.lookup_sandbox_id_cb is not None
            else hint_sandbox_id
        )

        if authoritative_id:
            if authoritative_id in self._instances and self._instances[authoritative_id].status != "terminated":
                inst = self._instances[authoritative_id]
                if inst.status == "suspended":
                    resumed = await self._connect_or_resume_remote(authoritative_id)
                    if resumed is not None:
                        inst._sbx = resumed
                        inst.status = "warm_ready"
                        return inst
                else:
                    return inst

            remote = await self._connect_or_resume_remote(authoritative_id)
            if remote is not None:
                inst = E2BSandboxInstance(
                    e2b_sandbox=remote,
                    workspace_id=workspace_id,
                    sandbox_id=str(getattr(remote, "sandbox_id", authoritative_id)),
                    status="warm_ready",
                )
                await inst.ensure_initialized()
                self._instances[inst.sandbox_id] = inst
                return inst

        remote = await self._create_remote_sandbox(chat_id=chat_id, workspace_id=workspace_id)
        inst = E2BSandboxInstance(
            e2b_sandbox=remote,
            workspace_id=workspace_id,
            sandbox_id=str(getattr(remote, "sandbox_id", f"e2b-{uuid.uuid4().hex[:8]}")),
            status="warm_ready",
        )
        await inst.ensure_initialized()
        await self.storage.hydrate_sandbox(chat_id=chat_id, workspace_id=workspace_id, sandbox=inst)
        self._instances[inst.sandbox_id] = inst
        return inst

    async def get_or_resume_sandbox(
        self,
        chat_id: str,
        workspace_id: str,
        hint_sandbox_id: Optional[str] = None,
    ) -> E2BSandboxInstance:
        return await self.provision_or_resume_sandbox(
            chat_id=chat_id,
            workspace_id=workspace_id,
            hint_sandbox_id=hint_sandbox_id,
        )

    async def pause_sandbox(
        self,
        chat_id: str,
        workspace_id: str,
        sandbox_id: str,
    ) -> None:
        inst = self._instances.get(sandbox_id)
        if inst is None:
            remote = await self._connect_or_resume_remote(sandbox_id)
            if remote is None:
                return
            inst = E2BSandboxInstance(e2b_sandbox=remote, workspace_id=workspace_id, sandbox_id=sandbox_id)
        await self.storage.snapshot_from_sandbox(chat_id=chat_id, workspace_id=workspace_id, sandbox=inst)
        await inst.pause()

    async def destroy_sandbox(self, sandbox_id: str) -> None:
        inst = self._instances.pop(sandbox_id, None)
        if inst is not None:
            try:
                await inst.kill()
            except Exception:
                pass
            return

        sbx_cls = self._sandbox_cls
        if sbx_cls is None:
            return
        try:
            if hasattr(sbx_cls, "kill"):
                await sbx_cls.kill(sandbox_id, api_key=self.api_key)
            else:
                remote = await self._connect_or_resume_remote(sandbox_id)
                if remote is not None and hasattr(remote, "kill"):
                    await remote.kill()
        except Exception:
            pass
