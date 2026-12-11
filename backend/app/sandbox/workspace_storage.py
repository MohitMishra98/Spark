"""
WorkspaceStorage abstraction and implementations (S3, Local disk, In-Memory).

Separates persistent workspace storage from ephemeral execution sandboxes:
- Phase 1: E2B pause/resume + S3 tar snapshots
- Zero cold-boot browsing: list_files / read_file serve directly from snapshot
- Suspended write invalidation: user PUT edits while suspended update the S3
  snapshot and invoke the paused-VM invalidation callback so stale paused VMs
  never overwrite user edits.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import posixpath
import shutil
import tarfile
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from app.sandbox.manifest import guess_mime_type
from app.sandbox.models import SandboxInfrastructureError, WorkspaceFileEntry
from app.sandbox.path_guard import (
    DEFAULT_IGNORED_DIRS,
    is_ignored_path,
    resolve_virtual_posix_path,
    resolve_workspace_path,
)

try:
    import boto3
    from botocore.exceptions import ClientError
except ImportError:  # pragma: no cover - optional in offline unit-test envs
    boto3 = None  # type: ignore[assignment]

    class ClientError(Exception):  # type: ignore[no-redef]
        pass


InvalidateSandboxCallback = Callable[[str], Awaitable[None]]


def _normalize_workspace_rel_path(raw_path: str) -> str:
    """Canonicalize a user-supplied path inside /workspace to a relative POSIX path."""
    if not raw_path or raw_path == ".":
        return "."
    virtual = resolve_virtual_posix_path(raw_path, workspace_root="/workspace")
    rel = virtual.as_posix()
    if rel == "/workspace":
        return "."
    if rel.startswith("/workspace/"):
        return rel[len("/workspace/") :]
    return rel


def create_tar_gz_from_dir(
    root_dir: Path,
    ignored_dirs: frozenset[str] = DEFAULT_IGNORED_DIRS,
) -> bytes:
    """Create a deterministic gzipped tarball of root_dir excluding ignored_dirs."""
    root = Path(os.path.realpath(root_dir))
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        if root.exists():
            for current_dir, dirnames, filenames in os.walk(root, followlinks=False):
                dirnames[:] = sorted(d for d in dirnames if d not in ignored_dirs)
                current_path = Path(current_dir)
                rel_dir = current_path.relative_to(root)
                if rel_dir != Path(".") and is_ignored_path(rel_dir, ignored_dirs):
                    dirnames[:] = []
                    continue
                for filename in sorted(filenames):
                    file_path = current_path / filename
                    if file_path.is_symlink() or not file_path.is_file():
                        continue
                    rel_path = file_path.relative_to(root).as_posix()
                    if is_ignored_path(rel_path, ignored_dirs):
                        continue
                    tar.add(file_path, arcname=rel_path, recursive=False)
    return buf.getvalue()


def extract_tar_gz_to_dir(
    archive_bytes: bytes,
    target_dir: Path,
    ignored_dirs: frozenset[str] = DEFAULT_IGNORED_DIRS,
) -> None:
    """
    Safely extract gzipped tar bytes into target_dir with tar-slip protection.
    """
    if not archive_bytes:
        return
    target_root = Path(os.path.realpath(target_dir))
    target_root.mkdir(parents=True, exist_ok=True)

    buf = io.BytesIO(archive_bytes)
    with tarfile.open(fileobj=buf, mode="r:gz") as tar:
        for member in tar.getmembers():
            # Reject symlinks, hardlinks, devices, or paths escaping target_dir
            if member.issym() or member.islnk() or member.isdev():
                continue
            member_name = posixpath.normpath(member.name.lstrip("/"))
            if member_name in ("", ".") or member_name.startswith("..") or "/../" in member_name:
                raise PermissionError(f"Unsafe tar member path rejected: '{member.name}'")
            if is_ignored_path(member_name, ignored_dirs):
                continue

            dest_path = resolve_workspace_path(member_name, workspace_root=target_root)
            if member.isdir():
                dest_path.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                dest_path.parent.mkdir(parents=True, exist_ok=True)
                extracted = tar.extractfile(member)
                if extracted is not None:
                    with extracted, dest_path.open("wb") as out:
                        shutil.copyfileobj(extracted, out)


def read_entries_from_tar_gz(
    archive_bytes: bytes,
    ignored_dirs: frozenset[str] = DEFAULT_IGNORED_DIRS,
) -> dict[str, bytes]:
    """Read all regular file entries from a gzipped tar archive into memory."""
    if not archive_bytes:
        return {}
    files: dict[str, bytes] = {}
    buf = io.BytesIO(archive_bytes)
    with tarfile.open(fileobj=buf, mode="r:gz") as tar:
        for member in tar.getmembers():
            if not member.isfile():
                continue
            rel_path = posixpath.normpath(member.name.lstrip("/"))
            if rel_path in ("", ".") or rel_path.startswith(".."):
                continue
            if is_ignored_path(rel_path, ignored_dirs):
                continue
            extracted = tar.extractfile(member)
            if extracted is not None:
                with extracted:
                    files[rel_path] = extracted.read()
    return files


def _manifest_from_open_tar(
    tar: tarfile.TarFile,
    ignored_dirs: frozenset[str] = DEFAULT_IGNORED_DIRS,
) -> dict[str, int]:
    """Extract {rel_path: size_bytes} from tar headers without reading file payloads."""
    file_sizes: dict[str, int] = {}
    for member in tar:
        if not member.isfile():
            continue
        rel_path = posixpath.normpath(member.name.lstrip("/"))
        if rel_path in ("", ".") or rel_path.startswith(".."):
            continue
        if is_ignored_path(rel_path, ignored_dirs):
            continue
        file_sizes[rel_path] = int(member.size)
    return file_sizes


def read_manifest_from_tar_gz(
    archive_bytes: bytes,
    ignored_dirs: frozenset[str] = DEFAULT_IGNORED_DIRS,
) -> dict[str, int]:
    """Read {rel_path: size_bytes} from in-memory gzipped tar headers."""
    if not archive_bytes:
        return {}
    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as tar:
        return _manifest_from_open_tar(tar, ignored_dirs=ignored_dirs)


def read_manifest_from_tar_gz_file(
    archive_path: Path,
    ignored_dirs: frozenset[str] = DEFAULT_IGNORED_DIRS,
) -> dict[str, int]:
    """Read {rel_path: size_bytes} from an on-disk gzipped tar archive."""
    if not archive_path.exists():
        return {}
    with tarfile.open(archive_path, mode="r:gz") as tar:
        return _manifest_from_open_tar(tar, ignored_dirs=ignored_dirs)


def read_single_entry_from_tar_gz_file(
    archive_path: Path,
    rel_path: str,
) -> bytes | None:
    """Read a single file's bytes from an on-disk gzipped tar archive."""
    if not archive_path.exists():
        return None
    target = posixpath.normpath(rel_path.lstrip("/"))
    with tarfile.open(archive_path, mode="r:gz") as tar:
        for member in tar:
            if not member.isfile():
                continue
            member_path = posixpath.normpath(member.name.lstrip("/"))
            if member_path == target:
                extracted = tar.extractfile(member)
                if extracted is None:
                    return None
                with extracted:
                    return extracted.read()
    return None


def build_tar_gz_from_entries(files: dict[str, bytes]) -> bytes:
    """Serialize a relative-path -> bytes mapping into a gzipped tarball."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for rel_path in sorted(files.keys()):
            data = files[rel_path]
            info = tarfile.TarInfo(name=rel_path)
            info.size = len(data)
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _filter_entries_for_directory(
    file_sizes: dict[str, int],
    rel_dir: str,
) -> list[WorkspaceFileEntry]:
    """Build direct child entries (files + directories) for a workspace directory."""
    prefix = "" if rel_dir == "." else rel_dir.rstrip("/") + "/"
    seen_dirs: set[str] = set()
    entries: list[WorkspaceFileEntry] = []

    for file_path, size_bytes in sorted(file_sizes.items()):
        if prefix and not file_path.startswith(prefix):
            continue
        remainder = file_path[len(prefix) :] if prefix else file_path
        if not remainder:
            continue
        if "/" in remainder:
            dir_name = remainder.split("/", 1)[0]
            dir_path = f"{prefix}{dir_name}" if prefix else dir_name
            if dir_path not in seen_dirs:
                seen_dirs.add(dir_path)
                entries.append(
                    WorkspaceFileEntry(path=dir_path, is_dir=True, size_bytes=0, mime_type=None)
                )
        else:
            entries.append(
                WorkspaceFileEntry(
                    path=file_path,
                    is_dir=False,
                    size_bytes=size_bytes,
                    mime_type=guess_mime_type(file_path),
                )
            )

    entries.sort(key=lambda e: (not e.is_dir, e.path))
    return entries


class WorkspaceStorage(ABC):
    """
    Persistent storage abstraction separating execution containers from workspace files.
    """

    @abstractmethod
    async def hydrate_sandbox(
        self,
        chat_id: str,
        workspace_id: str,
        sandbox: Any,
    ) -> None:
        """Restore the workspace's latest snapshot into sandbox /workspace."""

    @abstractmethod
    async def snapshot_from_sandbox(
        self,
        chat_id: str,
        workspace_id: str,
        sandbox: Any,
    ) -> str:
        """Persist /workspace from sandbox to durable storage and return storage_ref."""

    @abstractmethod
    async def list_files(
        self,
        workspace_id: str,
        path: str = ".",
    ) -> list[WorkspaceFileEntry]:
        """List files directly from stored snapshot without cold-booting a VM."""

    @abstractmethod
    async def read_file(
        self,
        workspace_id: str,
        path: str,
    ) -> str:
        """Read file content directly from stored snapshot without cold-booting a VM."""

    @abstractmethod
    async def write_file(
        self,
        workspace_id: str,
        path: str,
        content: str,
        sandbox: Any | None = None,
        invalidate_sandbox_cb: InvalidateSandboxCallback | None = None,
    ) -> None:
        """
        Save explicit user edits when no active run is executing.
        - If sandbox is WarmReady: writes to live VM and refreshes snapshot.
        - If sandbox is suspended/None: updates snapshot and invalidates paused VM.
        """

    @abstractmethod
    async def delete_workspace(
        self,
        workspace_id: str,
        storage_ref: str | None = None,
    ) -> None:
        """Permanently delete all snapshots and workspace data."""


class S3WorkspaceStorage(WorkspaceStorage):
    """
    Phase 1 S3-backed WorkspaceStorage storing gzipped tar snapshots + JSON manifests.
    """

    def __init__(
        self,
        bucket: str,
        prefix: str = "workspaces",
        s3_client: Any | None = None,
        region_name: str | None = None,
        endpoint_url: str | None = None,
    ) -> None:
        self.bucket = bucket
        self.prefix = prefix.strip("/")
        if s3_client is not None:
            self._s3 = s3_client
        else:
            if boto3 is None:
                raise RuntimeError(
                    "boto3 is required to instantiate S3WorkspaceStorage without a custom s3_client."
                )
            self._s3 = boto3.client(
                "s3",
                region_name=region_name,
                endpoint_url=endpoint_url,
            )

    def _archive_key(self, workspace_id: str) -> str:
        return f"{self.prefix}/{workspace_id}/latest.tar.gz"

    def _manifest_key(self, workspace_id: str) -> str:
        return f"{self.prefix}/{workspace_id}/manifest.json"

    def storage_uri(self, workspace_id: str) -> str:
        return f"s3://{self.bucket}/{self._archive_key(workspace_id)}"

    async def _get_object_bytes(self, key: str) -> bytes | None:
        def _fetch() -> bytes | None:
            try:
                resp = self._s3.get_object(Bucket=self.bucket, Key=key)
                body = resp["Body"]
                return body.read() if hasattr(body, "read") else bytes(body)
            except ClientError as exc:
                code = exc.response.get("Error", {}).get("Code", "") if hasattr(exc, "response") else ""
                if code in ("NoSuchKey", "404", "NotFound"):
                    return None
                raise SandboxInfrastructureError(f"S3 get_object failed for {key}: {exc}") from exc
            except KeyError:
                return None

        return await asyncio.to_thread(_fetch)

    async def _put_object_bytes(self, key: str, data: bytes, content_type: str) -> None:
        def _put() -> None:
            try:
                self._s3.put_object(
                    Bucket=self.bucket,
                    Key=key,
                    Body=data,
                    ContentType=content_type,
                )
            except Exception as exc:
                raise SandboxInfrastructureError(f"S3 put_object failed for {key}: {exc}") from exc

        await asyncio.to_thread(_put)

    async def hydrate_sandbox(
        self,
        chat_id: str,
        workspace_id: str,
        sandbox: Any,
    ) -> None:
        archive_bytes = await self._get_object_bytes(self._archive_key(workspace_id))
        if archive_bytes:
            await sandbox.import_tar_bytes(archive_bytes)

    async def snapshot_from_sandbox(
        self,
        chat_id: str,
        workspace_id: str,
        sandbox: Any,
    ) -> str:
        archive_bytes = await sandbox.export_tar_bytes()
        manifest = await asyncio.to_thread(read_manifest_from_tar_gz, archive_bytes)
        await self._put_object_bytes(
            self._archive_key(workspace_id),
            archive_bytes,
            "application/gzip",
        )
        await self._put_object_bytes(
            self._manifest_key(workspace_id),
            json.dumps(manifest).encode("utf-8"),
            "application/json",
        )
        return self.storage_uri(workspace_id)

    async def list_manifest(self, workspace_id: str) -> dict[str, int]:
        """Return filtered {rel_path: size_bytes} for the entire workspace in one pass."""
        manifest_bytes = await self._get_object_bytes(self._manifest_key(workspace_id))
        if manifest_bytes is not None:
            return {
                str(k): int(v)
                for k, v in json.loads(manifest_bytes.decode("utf-8")).items()
                if not is_ignored_path(str(k))
            }
        archive_bytes = await self._get_object_bytes(self._archive_key(workspace_id))
        if not archive_bytes:
            return {}
        return await asyncio.to_thread(read_manifest_from_tar_gz, archive_bytes)

    async def list_files(
        self,
        workspace_id: str,
        path: str = ".",
    ) -> list[WorkspaceFileEntry]:
        rel_dir = _normalize_workspace_rel_path(path)
        file_sizes = await self.list_manifest(workspace_id)
        return _filter_entries_for_directory(file_sizes, rel_dir)

    async def read_file_bytes(
        self,
        workspace_id: str,
        path: str,
    ) -> bytes:
        """Read raw bytes of a file from the S3 tar snapshot."""
        rel_path = _normalize_workspace_rel_path(path)
        if rel_path == ".":
            raise FileNotFoundError("Cannot read directory '.' as a file.")
        archive_bytes = await self._get_object_bytes(self._archive_key(workspace_id))
        if not archive_bytes:
            raise FileNotFoundError(f"File '{rel_path}' not found in workspace snapshot.")
        entries = await asyncio.to_thread(read_entries_from_tar_gz, archive_bytes)
        if rel_path not in entries:
            raise FileNotFoundError(f"File '{rel_path}' not found in workspace snapshot.")
        return entries[rel_path]

    async def read_file(
        self,
        workspace_id: str,
        path: str,
    ) -> str:
        data = await self.read_file_bytes(workspace_id, path)
        return data.decode("utf-8", errors="replace")

    async def write_file(
        self,
        workspace_id: str,
        path: str,
        content: str,
        sandbox: Any | None = None,
        invalidate_sandbox_cb: InvalidateSandboxCallback | None = None,
    ) -> None:
        rel_path = _normalize_workspace_rel_path(path)
        if rel_path == ".":
            raise IsADirectoryError("Cannot overwrite workspace root directory.")

        sandbox_status = getattr(sandbox, "status", None) if sandbox is not None else None
        if sandbox is not None and sandbox_status in ("warm_ready", "active", "WarmReady"):
            await sandbox.write_workspace_file(rel_path, content)
            await self.snapshot_from_sandbox("", workspace_id, sandbox)
            return

        # Suspended or no live sandbox: update S3 tarball directly and invalidate paused VM
        archive_bytes = await self._get_object_bytes(self._archive_key(workspace_id))

        def _update_tar() -> tuple[bytes, dict[str, int]]:
            entries = read_entries_from_tar_gz(archive_bytes) if archive_bytes else {}
            entries[rel_path] = content.encode("utf-8")
            return build_tar_gz_from_entries(entries), {k: len(v) for k, v in entries.items()}

        new_archive, manifest = await asyncio.to_thread(_update_tar)

        await self._put_object_bytes(
            self._archive_key(workspace_id),
            new_archive,
            "application/gzip",
        )
        await self._put_object_bytes(
            self._manifest_key(workspace_id),
            json.dumps(manifest).encode("utf-8"),
            "application/json",
        )
        if invalidate_sandbox_cb is not None:
            await invalidate_sandbox_cb(workspace_id)

    async def delete_workspace(
        self,
        workspace_id: str,
        storage_ref: str | None = None,
    ) -> None:
        prefix = f"{self.prefix}/{workspace_id}/"

        def _delete_all() -> None:
            try:
                if hasattr(self._s3, "list_objects_v2"):
                    resp = self._s3.list_objects_v2(Bucket=self.bucket, Prefix=prefix)
                    keys = [obj["Key"] for obj in resp.get("Contents", [])]
                else:
                    keys = [self._archive_key(workspace_id), self._manifest_key(workspace_id)]
                for key in keys:
                    self._s3.delete_object(Bucket=self.bucket, Key=key)
            except Exception as exc:
                raise SandboxInfrastructureError(
                    f"Failed to delete S3 workspace {workspace_id}: {exc}"
                ) from exc

        await asyncio.to_thread(_delete_all)


class LocalWorkspaceStorage(WorkspaceStorage):
    """
    Local disk WorkspaceStorage for development and tests without AWS S3.
    Stores snapshots under base_dir/{workspace_id}/latest.tar.gz.
    """

    def __init__(self, base_dir: Path | str) -> None:
        self.base_dir = Path(base_dir)
        self.base_dir.mkdir(parents=True, exist_ok=True)

    def _workspace_dir(self, workspace_id: str) -> Path:
        return resolve_workspace_path(workspace_id, workspace_root=self.base_dir)

    def _archive_path(self, workspace_id: str) -> Path:
        return self._workspace_dir(workspace_id) / "latest.tar.gz"

    def _manifest_path(self, workspace_id: str) -> Path:
        return self._workspace_dir(workspace_id) / "manifest.json"

    async def hydrate_sandbox(
        self,
        chat_id: str,
        workspace_id: str,
        sandbox: Any,
    ) -> None:
        archive_path = self._archive_path(workspace_id)
        archive_bytes = await asyncio.to_thread(
            lambda: archive_path.read_bytes() if archive_path.exists() else b""
        )
        if archive_bytes:
            await sandbox.import_tar_bytes(archive_bytes)

    async def snapshot_from_sandbox(
        self,
        chat_id: str,
        workspace_id: str,
        sandbox: Any,
    ) -> str:
        ws_dir = self._workspace_dir(workspace_id)
        archive_bytes = await sandbox.export_tar_bytes()
        archive_path = self._archive_path(workspace_id)
        manifest_path = self._manifest_path(workspace_id)

        def _persist() -> None:
            ws_dir.mkdir(parents=True, exist_ok=True)
            manifest = read_manifest_from_tar_gz(archive_bytes)
            archive_path.write_bytes(archive_bytes)
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        await asyncio.to_thread(_persist)
        return str(archive_path)

    async def list_manifest(self, workspace_id: str) -> dict[str, int]:
        """Return filtered {rel_path: size_bytes} using cached manifest.json without blocking."""
        archive_path = self._archive_path(workspace_id)
        manifest_path = self._manifest_path(workspace_id)

        def _load_manifest() -> dict[str, int]:
            if manifest_path.exists():
                try:
                    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
                    return {
                        str(k): int(v)
                        for k, v in raw.items()
                        if not is_ignored_path(str(k))
                    }
                except Exception:
                    pass
            if not archive_path.exists():
                return {}
            manifest = read_manifest_from_tar_gz_file(archive_path)
            manifest_path.parent.mkdir(parents=True, exist_ok=True)
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            return manifest

        return await asyncio.to_thread(_load_manifest)

    async def list_files(
        self,
        workspace_id: str,
        path: str = ".",
    ) -> list[WorkspaceFileEntry]:
        rel_dir = _normalize_workspace_rel_path(path)
        file_sizes = await self.list_manifest(workspace_id)
        return _filter_entries_for_directory(file_sizes, rel_dir)

    async def read_file_bytes(
        self,
        workspace_id: str,
        path: str,
    ) -> bytes:
        """Read raw bytes of a single file from the local tar snapshot."""
        rel_path = _normalize_workspace_rel_path(path)
        if rel_path == ".":
            raise FileNotFoundError("Cannot read directory '.' as a file.")
        archive_path = self._archive_path(workspace_id)
        data = await asyncio.to_thread(read_single_entry_from_tar_gz_file, archive_path, rel_path)
        if data is None:
            raise FileNotFoundError(f"File '{rel_path}' not found in workspace snapshot.")
        return data

    async def read_file(
        self,
        workspace_id: str,
        path: str,
    ) -> str:
        data = await self.read_file_bytes(workspace_id, path)
        return data.decode("utf-8", errors="replace")

    async def write_file(
        self,
        workspace_id: str,
        path: str,
        content: str,
        sandbox: Any | None = None,
        invalidate_sandbox_cb: InvalidateSandboxCallback | None = None,
    ) -> None:
        rel_path = _normalize_workspace_rel_path(path)
        if rel_path == ".":
            raise IsADirectoryError("Cannot overwrite workspace root directory.")

        sandbox_status = getattr(sandbox, "status", None) if sandbox is not None else None
        if sandbox is not None and sandbox_status in ("warm_ready", "active", "WarmReady"):
            await sandbox.write_workspace_file(rel_path, content)
            await self.snapshot_from_sandbox("", workspace_id, sandbox)
            return

        ws_dir = self._workspace_dir(workspace_id)
        archive_path = self._archive_path(workspace_id)
        manifest_path = self._manifest_path(workspace_id)

        def _update_local() -> None:
            ws_dir.mkdir(parents=True, exist_ok=True)
            entries = read_entries_from_tar_gz(archive_path.read_bytes()) if archive_path.exists() else {}
            entries[rel_path] = content.encode("utf-8")
            archive_path.write_bytes(build_tar_gz_from_entries(entries))
            manifest = {k: len(v) for k, v in entries.items()}
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        await asyncio.to_thread(_update_local)
        if invalidate_sandbox_cb is not None:
            await invalidate_sandbox_cb(workspace_id)

    async def delete_workspace(
        self,
        workspace_id: str,
        storage_ref: str | None = None,
    ) -> None:
        ws_dir = self._workspace_dir(workspace_id)
        await asyncio.to_thread(lambda: shutil.rmtree(ws_dir) if ws_dir.exists() else None)


class InMemoryWorkspaceStorage(WorkspaceStorage):
    """In-memory WorkspaceStorage fake for fast deterministic unit tests."""

    def __init__(self) -> None:
        self._snapshots: dict[str, bytes] = {}

    async def hydrate_sandbox(
        self,
        chat_id: str,
        workspace_id: str,
        sandbox: Any,
    ) -> None:
        archive = self._snapshots.get(workspace_id)
        if archive:
            await sandbox.import_tar_bytes(archive)

    async def snapshot_from_sandbox(
        self,
        chat_id: str,
        workspace_id: str,
        sandbox: Any,
    ) -> str:
        self._snapshots[workspace_id] = await sandbox.export_tar_bytes()
        return f"memory://workspaces/{workspace_id}/latest.tar.gz"

    async def list_manifest(self, workspace_id: str) -> dict[str, int]:
        """Return filtered {rel_path: size_bytes} from the in-memory archive."""
        archive = self._snapshots.get(workspace_id)
        if not archive:
            return {}
        return read_manifest_from_tar_gz(archive)

    async def list_files(
        self,
        workspace_id: str,
        path: str = ".",
    ) -> list[WorkspaceFileEntry]:
        rel_dir = _normalize_workspace_rel_path(path)
        file_sizes = await self.list_manifest(workspace_id)
        return _filter_entries_for_directory(file_sizes, rel_dir)

    async def read_file_bytes(
        self,
        workspace_id: str,
        path: str,
    ) -> bytes:
        """Read raw bytes of a file from the in-memory archive."""
        rel_path = _normalize_workspace_rel_path(path)
        if rel_path == ".":
            raise FileNotFoundError("Cannot read directory '.' as a file.")
        archive = self._snapshots.get(workspace_id)
        if not archive:
            raise FileNotFoundError(f"File '{rel_path}' not found in workspace snapshot.")
        entries = read_entries_from_tar_gz(archive)
        if rel_path not in entries:
            raise FileNotFoundError(f"File '{rel_path}' not found in workspace snapshot.")
        return entries[rel_path]

    async def read_file(
        self,
        workspace_id: str,
        path: str,
    ) -> str:
        data = await self.read_file_bytes(workspace_id, path)
        return data.decode("utf-8", errors="replace")

    async def write_file(
        self,
        workspace_id: str,
        path: str,
        content: str,
        sandbox: Any | None = None,
        invalidate_sandbox_cb: InvalidateSandboxCallback | None = None,
    ) -> None:
        rel_path = _normalize_workspace_rel_path(path)
        if rel_path == ".":
            raise IsADirectoryError("Cannot overwrite workspace root directory.")

        sandbox_status = getattr(sandbox, "status", None) if sandbox is not None else None
        if sandbox is not None and sandbox_status in ("warm_ready", "active", "WarmReady"):
            await sandbox.write_workspace_file(rel_path, content)
            await self.snapshot_from_sandbox("", workspace_id, sandbox)
            return

        archive = self._snapshots.get(workspace_id)
        entries = read_entries_from_tar_gz(archive) if archive else {}
        entries[rel_path] = content.encode("utf-8")
        self._snapshots[workspace_id] = build_tar_gz_from_entries(entries)
        if invalidate_sandbox_cb is not None:
            await invalidate_sandbox_cb(workspace_id)

    async def delete_workspace(
        self,
        workspace_id: str,
        storage_ref: str | None = None,
    ) -> None:
        self._snapshots.pop(workspace_id, None)
