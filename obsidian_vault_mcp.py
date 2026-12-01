#!/usr/bin/env python3
"""Local stdio MCP server for an Obsidian vault."""

from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
import datetime as dt
import contextlib
import hashlib
import json
import logging
import os
import re
import secrets
import stat as statmod
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from functools import wraps
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable, Union
from urllib.parse import quote

try:
    import fcntl
except ImportError:  # Windows is deliberately unsupported on main.
    fcntl = None

from mcp import MCPError
from mcp.server import Server, ServerRequestContext
from mcp.server.stdio import stdio_server
from mcp.types import (
    INVALID_PARAMS,
    CallToolRequestParams,
    CallToolResult,
    ListToolsResult,
    PaginatedRequestParams,
    TextContent,
    Tool,
    ToolAnnotations,
)


LOGGER = logging.getLogger("obsidian-vault-mcp")
MAX_READ = 16_000
SKIP_DIRS = {".obsidian", ".trash", ".git", ".mcp-locks", ".mcp-open"}

Handler = Callable[["Vault", dict[str, Any]], Awaitable[Union[str, "ToolOutput"]]]


class ToolFailure(Exception):
    """A safe, actionable error that may be shown to the model."""


class DestinationExists(ToolFailure):
    """The destination already exists and the operation refuses to replace it."""


@dataclass(frozen=True)
class ToolOutput:
    text: str
    structured: dict[str, Any] | None = None


@dataclass(frozen=True)
class ToolSpec:
    name: str
    title: str
    description: str
    input_schema: dict[str, Any]
    handler: Handler
    write: bool = False
    dangerous: bool = False
    read_only: bool = True
    destructive: bool = False
    idempotent: bool = False
    open_world: bool = False
    output_schema: dict[str, Any] | None = None


def _secure_dir_fd_available() -> bool:
    required = (os.open, os.mkdir, os.rename, os.stat, os.link, os.unlink)
    return (
        os.name == "posix"
        and fcntl is not None
        and all(operation in os.supports_dir_fd for operation in required)
        and os.listdir in os.supports_fd
        and os.link in os.supports_follow_symlinks
        and hasattr(os, "O_NOFOLLOW")
        and hasattr(os, "O_DIRECTORY")
    )


def _serialize_vault_operation(method):
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        with self._mutation_lock:
            return method(self, *args, **kwargs)

    return wrapped


def _read_fd_bytes(file_fd: int) -> bytes:
    os.lseek(file_fd, 0, os.SEEK_SET)
    chunks = []
    while True:
        chunk = os.read(file_fd, 64 * 1024)
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)


def _write_fd_bytes(file_fd: int, content: bytes) -> None:
    os.lseek(file_fd, 0, os.SEEK_SET)
    view = memoryview(content)
    while view:
        written = os.write(file_fd, view)
        if written <= 0:
            raise OSError("file write made no progress")
        view = view[written:]


class Vault:
    """Operate through directory descriptors, never following vault symlinks."""

    def __init__(self, root: str | os.PathLike[str]):
        if not _secure_dir_fd_available():
            raise ToolFailure(
                "This build requires race-resistant directory operations; "
                "Windows support is being developed on the windows-support branch."
            )
        self.root = Path(root).expanduser().resolve()
        if not self.root.is_dir():
            raise ToolFailure(f"Vault is not a directory: {root}")
        self._mutation_lock = threading.RLock()

        self._directory_flags = (
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
        )
        self._file_flags = (
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
        )
        try:
            self._root_fd = os.open(self.root, self._directory_flags)
        except OSError as exc:
            raise ToolFailure(f"Cannot safely open vault directory: {root}") from exc

    def __del__(self):
        root_fd = getattr(self, "_root_fd", None)
        if root_fd is not None:
            try:
                os.close(root_fd)
            except OSError:
                pass

    def _parts(self, rel: str, *, allow_internal: bool = False) -> tuple[str, ...]:
        if not isinstance(rel, str) or not rel or len(rel) > 400 or "\x00" in rel:
            raise ToolFailure("A non-empty vault-relative path is required.")

        normalized = rel.replace("\\", "/")
        if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
            raise ToolFailure(f"Absolute paths are not allowed: {rel}")
        raw_parts = normalized.split("/")
        if any(part in ("", "..") for part in raw_parts):
            raise ToolFailure(f"Unsafe vault-relative path: {rel}")
        parts = tuple(part for part in raw_parts if part != ".")
        if not parts:
            raise ToolFailure("A file or folder path is required.")
        if not allow_internal and any(part.casefold() in SKIP_DIRS for part in parts):
            raise ToolFailure("Files cannot be created or changed inside internal vault folders.")
        return parts

    def resolve(self, rel: str) -> Path:
        """Return a lexical vault path for display; file access uses descriptor APIs."""
        return self.root.joinpath(*self._parts(rel))

    def same_path(self, left: str, right: str) -> bool:
        return self._parts(left) == self._parts(right)

    def same_file(self, left: str, right: str) -> bool:
        if self.same_path(left, right):
            return True
        try:
            left_stat = self._stat_file_sync(left)
            right_stat = self._stat_file_sync(right)
        except ToolFailure:
            return False
        return (
            left_stat.st_dev == right_stat.st_dev
            and left_stat.st_ino == right_stat.st_ino
        )

    def _open_directory(self, parts: tuple[str, ...], *, create: bool = False) -> int:
        current_fd = os.dup(self._root_fd)
        try:
            for part in parts:
                try:
                    next_fd = os.open(
                        part, self._directory_flags, dir_fd=current_fd
                    )
                except FileNotFoundError as exc:
                    if not create:
                        raise ToolFailure(f"Directory not found in vault: {part}") from exc
                    try:
                        os.mkdir(part, mode=0o777, dir_fd=current_fd)
                    except FileExistsError:
                        pass
                    next_fd = os.open(
                        part, self._directory_flags, dir_fd=current_fd
                    )
                except OSError as exc:
                    raise ToolFailure(
                        f"Cannot safely traverse vault directory: {part}"
                    ) from exc

                os.close(current_fd)
                current_fd = next_fd
            return current_fd
        except Exception:
            os.close(current_fd)
            raise

    def _open_parent(
        self, rel: str, *, create: bool = False, allow_internal: bool = False
    ) -> tuple[int, str]:
        parts = self._parts(rel, allow_internal=allow_internal)
        return self._open_directory(parts[:-1], create=create), parts[-1]

    def _lock_name(self, rel: str, *, allow_internal: bool = False) -> str:
        parts = self._parts(rel, allow_internal=allow_internal)
        return hashlib.sha256("/".join(parts).encode("utf-8")).hexdigest() + ".lock"

    @contextmanager
    def _file_lock(self, rel: str, *, allow_internal: bool = False):
        with self._mutation_lock:
            lock_dir_fd = self._open_directory((".mcp-locks",), create=True)
            lock_fd = None
            held = False
            try:
                lock_fd = os.open(
                    self._lock_name(rel, allow_internal=allow_internal),
                    os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
                    0o600,
                    dir_fd=lock_dir_fd,
                )
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
                held = True
                yield
            finally:
                if lock_fd is not None:
                    if held:
                        fcntl.flock(lock_fd, fcntl.LOCK_UN)
                    os.close(lock_fd)
                os.close(lock_dir_fd)

    @contextmanager
    def _file_locks(self, *paths: tuple[str, bool]):
        by_lock: dict[str, tuple[str, bool]] = {}
        for rel, allow_internal in paths:
            lock_name = self._lock_name(rel, allow_internal=allow_internal)
            by_lock.setdefault(lock_name, (rel, allow_internal))
        with contextlib.ExitStack() as stack:
            for lock_name in sorted(by_lock):
                rel, allow_internal = by_lock[lock_name]
                stack.enter_context(self._file_lock(rel, allow_internal=allow_internal))
            yield

    def _read_raw_sync(self, rel: str, *, allow_internal: bool = False) -> bytes | None:
        parent_fd, name = self._open_parent(rel, allow_internal=allow_internal)
        file_fd = None
        try:
            file_fd = os.open(name, self._file_flags, dir_fd=parent_fd)
            if not statmod.S_ISREG(os.fstat(file_fd).st_mode):
                raise ToolFailure(f"Not a regular file: {rel}")
            return _read_fd_bytes(file_fd)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise ToolFailure(f"Cannot safely read file: {rel}") from exc
        finally:
            if file_fd is not None:
                os.close(file_fd)
            os.close(parent_fd)

    def _write_atomic_sync(self, rel: str, data: bytes) -> None:
        parent_fd, name = self._open_parent(rel, create=True)
        temp_name = f".mcp-tmp-{secrets.token_hex(12)}"
        temp_fd = None
        try:
            temp_fd = os.open(
                temp_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                | getattr(os, "O_CLOEXEC", 0),
                0o666,
                dir_fd=parent_fd,
            )
            _write_fd_bytes(temp_fd, data)
            os.fsync(temp_fd)
            os.close(temp_fd)
            temp_fd = None
            os.replace(temp_name, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        except OSError as exc:
            try:
                os.unlink(temp_name, dir_fd=parent_fd)
            except OSError:
                pass
            raise ToolFailure(f"Cannot safely write file: {rel}") from exc
        finally:
            if temp_fd is not None:
                os.close(temp_fd)
            os.close(parent_fd)

    def _stat_sync(self, rel: str):
        parent_fd, name = self._open_parent(rel)
        try:
            return os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError as exc:
            raise ToolFailure(f"File not found: {rel}") from exc
        except OSError as exc:
            raise ToolFailure(f"Cannot safely inspect file: {rel}") from exc
        finally:
            os.close(parent_fd)

    def is_file(self, rel: str) -> bool:
        try:
            entry = self._stat_sync(rel)
        except ToolFailure as exc:
            if "not found" in str(exc).lower():
                return False
            raise
        return statmod.S_ISREG(entry.st_mode)

    def exists(self, rel: str) -> bool:
        try:
            self._stat_sync(rel)
            return True
        except ToolFailure as exc:
            if "not found" in str(exc).lower():
                return False
            raise

    def _read_sync(self, rel: str) -> str:
        data = self._read_raw_sync(rel)
        if data is None:
            raise ToolFailure(f"File not found: {rel}")
        return data.decode("utf-8", errors="replace")

    async def read(self, rel: str) -> str:
        return await asyncio.to_thread(self._read_sync, rel)

    def _read_strict_sync(self, rel: str) -> str:
        """Read UTF-8 strictly so rewriting tools never replace original bytes."""
        data = self._read_raw_sync(rel)
        if data is None:
            raise ToolFailure(f"File not found: {rel}")
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ToolFailure(
                f"File is not valid UTF-8; refusing to rewrite it: {rel}"
            ) from exc

    async def read_strict(self, rel: str) -> str:
        return await asyncio.to_thread(self._read_strict_sync, rel)

    @_serialize_vault_operation
    def stable_open_path(self, rel: str) -> Path:
        """Create a hidden hard link so a launcher opens the validated inode."""
        parts = self._parts(rel)
        parent_fd, name = self._open_parent(rel)
        open_dir_fd = None
        source_fd = None
        try:
            source_fd = os.open(name, self._file_flags, dir_fd=parent_fd)
            source_stat = os.fstat(source_fd)
            if not statmod.S_ISREG(source_stat.st_mode):
                raise ToolFailure(f"Not a regular file: {rel}")
            source_identity = (source_stat.st_dev, source_stat.st_ino)

            open_dir_fd = self._open_directory((".mcp-open",), create=True)
            now = int(time.time())
            for existing in os.listdir(open_dir_fd):
                try:
                    created = int(existing.split("-", 1)[0])
                except ValueError:
                    continue
                if now - created > 86_400:
                    try:
                        os.unlink(existing, dir_fd=open_dir_fd)
                    except OSError:
                        continue

            digest = hashlib.sha256("/".join(parts).encode("utf-8")).hexdigest()[:16]
            safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", parts[-1])[:80] or "note"
            link_name = f"{now}-{digest}-{secrets.token_hex(8)}-{safe_name}"
            os.link(
                name,
                link_name,
                src_dir_fd=parent_fd,
                dst_dir_fd=open_dir_fd,
                follow_symlinks=False,
            )
            linked_stat = os.stat(
                link_name, dir_fd=open_dir_fd, follow_symlinks=False
            )
            if (linked_stat.st_dev, linked_stat.st_ino) != source_identity:
                try:
                    os.unlink(link_name, dir_fd=open_dir_fd)
                except OSError:
                    pass
                raise ToolFailure(
                    f"Source changed while preparing it to open: {rel}"
                )
            return self.root / ".mcp-open" / link_name
        except OSError as exc:
            raise ToolFailure(f"Cannot prepare a stable file to open: {rel}") from exc
        finally:
            if source_fd is not None:
                os.close(source_fd)
            if open_dir_fd is not None:
                os.close(open_dir_fd)
            os.close(parent_fd)

    @_serialize_vault_operation
    def _write_sync(self, rel: str, content: str) -> None:
        with self._file_lock(rel):
            self._write_atomic_sync(rel, content.encode("utf-8"))

    async def write(self, rel: str, content: str) -> None:
        await asyncio.to_thread(self._write_sync, rel, content)

    @_serialize_vault_operation
    def _append_sync(
        self, rel: str, text: str, initial: str | None = None
    ) -> bool:
        with self._file_lock(rel):
            parent_fd, _ = self._open_parent(rel, create=True)
            os.close(parent_fd)
            current = self._read_raw_sync(rel)
            created = current is None
            if created:
                updated = (text if initial is None else initial).encode("utf-8")
            else:
                addition = text.encode("utf-8")
                if current.endswith(b"\r\n"):
                    separator = b""
                elif current.endswith(b"\n"):
                    separator = b""
                elif current.endswith(b"\r"):
                    separator = b"\r"
                else:
                    separator = b"\r\n" if b"\r\n" in current else b"\n"
                updated = current + separator + addition
            self._write_atomic_sync(rel, updated)
            return created

    async def append_text(
        self, rel: str, text: str, initial: str | None = None
    ) -> bool:
        return await asyncio.to_thread(self._append_sync, rel, text, initial)

    @_serialize_vault_operation
    def _create_sync(self, rel: str, data: bytes) -> Path:
        with self._file_lock(rel):
            parent_fd, name = self._open_parent(rel, create=True)
            temp_name = f".mcp-tmp-{secrets.token_hex(12)}"
            temp_fd = None
            try:
                temp_fd = os.open(
                    temp_name,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                    | getattr(os, "O_CLOEXEC", 0),
                    0o666,
                    dir_fd=parent_fd,
                )
                _write_fd_bytes(temp_fd, data)
                os.fsync(temp_fd)
                os.close(temp_fd)
                temp_fd = None
                try:
                    os.link(
                        temp_name,
                        name,
                        src_dir_fd=parent_fd,
                        dst_dir_fd=parent_fd,
                        follow_symlinks=False,
                    )
                except FileExistsError as exc:
                    raise DestinationExists(
                        f"Destination already exists: {rel}"
                    ) from exc
            except OSError as exc:
                raise ToolFailure(f"Cannot safely create file: {rel}") from exc
            finally:
                if temp_fd is not None:
                    os.close(temp_fd)
                try:
                    os.unlink(temp_name, dir_fd=parent_fd)
                except OSError:
                    pass
                os.close(parent_fd)
        return self.resolve(rel)

    async def create(self, rel: str, data: bytes) -> Path:
        return await asyncio.to_thread(self._create_sync, rel, data)

    @_serialize_vault_operation
    def _rename_no_replace_sync(
        self, src: str, dst: str, *, allow_internal_dst: bool = False
    ) -> bool:
        with self._file_locks((src, False), (dst, allow_internal_dst)):
            source_fd, source_name = self._open_parent(src)
            destination_fd = None
            destination_name = ""
            source_removed = False
            linked_identity = None
            try:
                try:
                    source_stat = os.stat(
                        source_name, dir_fd=source_fd, follow_symlinks=False
                    )
                except FileNotFoundError as exc:
                    raise ToolFailure(f"File not found: {src}") from exc
                if not statmod.S_ISREG(source_stat.st_mode):
                    raise ToolFailure(f"Not a regular file: {src}")
                source_identity = (source_stat.st_dev, source_stat.st_ino)
                destination_fd, destination_name = self._open_parent(
                    dst, create=True, allow_internal=allow_internal_dst
                )
                try:
                    os.link(
                        source_name,
                        destination_name,
                        src_dir_fd=source_fd,
                        dst_dir_fd=destination_fd,
                        follow_symlinks=False,
                    )
                except FileExistsError:
                    return False

                linked_stat = os.stat(
                    destination_name, dir_fd=destination_fd, follow_symlinks=False
                )
                linked_identity = (linked_stat.st_dev, linked_stat.st_ino)
                source_after_link = os.stat(
                    source_name, dir_fd=source_fd, follow_symlinks=False
                )
                if (
                    not statmod.S_ISREG(linked_stat.st_mode)
                    or linked_identity != source_identity
                    or (source_after_link.st_dev, source_after_link.st_ino)
                    != source_identity
                ):
                    raise ToolFailure(f"Source changed while moving: {src}")
                os.unlink(source_name, dir_fd=source_fd)
                source_removed = True
                return True
            except FileNotFoundError as exc:
                raise ToolFailure(f"File not found while moving: {src}") from exc
            except ToolFailure:
                raise
            except OSError as exc:
                raise ToolFailure(
                    f"Cannot move file without replacing destination: {src}"
                ) from exc
            finally:
                if (
                    destination_fd is not None
                    and linked_identity is not None
                    and not source_removed
                ):
                    try:
                        current_destination = os.stat(
                            destination_name,
                            dir_fd=destination_fd,
                            follow_symlinks=False,
                        )
                        if (
                            current_destination.st_dev,
                            current_destination.st_ino,
                        ) == linked_identity:
                            os.unlink(destination_name, dir_fd=destination_fd)
                    except OSError:
                        pass
                os.close(source_fd)
                if destination_fd is not None:
                    os.close(destination_fd)

    async def rename_no_replace(
        self, src: str, dst: str, *, allow_internal_dst: bool = False
    ) -> bool:
        return await asyncio.to_thread(
            self._rename_no_replace_sync,
            src,
            dst,
            allow_internal_dst=allow_internal_dst,
        )

    def _stat_file_sync(self, rel: str):
        parent_fd, name = self._open_parent(rel)
        file_fd = None
        try:
            file_fd = os.open(name, self._file_flags, dir_fd=parent_fd)
            result = os.fstat(file_fd)
            if not statmod.S_ISREG(result.st_mode):
                raise ToolFailure(f"Not a regular file: {rel}")
            return result
        except FileNotFoundError as exc:
            raise ToolFailure(f"File not found: {rel}") from exc
        except OSError as exc:
            raise ToolFailure(f"Cannot safely inspect file: {rel}") from exc
        finally:
            if file_fd is not None:
                os.close(file_fd)
            os.close(parent_fd)

    async def stat(self, rel: str):
        return await asyncio.to_thread(self._stat_file_sync, rel)

    def _walk(self, sub: str, *, directories: bool) -> list[str]:
        start_parts = self._parts(sub) if sub else ()
        try:
            start_fd = self._open_directory(start_parts)
        except ToolFailure:
            return []

        found: list[str] = []
        visited: set[tuple[int, int]] = set()

        def walk(directory_fd: int, relative: tuple[str, ...]) -> None:
            info = os.fstat(directory_fd)
            identity = (info.st_dev, info.st_ino)
            if identity in visited:
                return
            visited.add(identity)
            try:
                entries = sorted(os.listdir(directory_fd), key=str.lower)
            except OSError:
                return

            for entry in entries:
                if entry in SKIP_DIRS:
                    continue
                child = (*relative, entry)
                try:
                    child_stat = os.stat(
                        entry, dir_fd=directory_fd, follow_symlinks=False
                    )
                except OSError:
                    continue
                if statmod.S_ISDIR(child_stat.st_mode):
                    try:
                        child_fd = os.open(
                            entry, self._directory_flags, dir_fd=directory_fd
                        )
                    except OSError:
                        continue
                    try:
                        if directories:
                            found.append("/".join(child))
                        walk(child_fd, child)
                    finally:
                        os.close(child_fd)
                elif (
                    not directories
                    and statmod.S_ISREG(child_stat.st_mode)
                    and entry.lower().endswith(".md")
                ):
                    found.append("/".join(child))

        try:
            walk(start_fd, start_parts)
        finally:
            os.close(start_fd)
        return found

    async def walk_md(self, sub: str = "") -> list[str]:
        return await asyncio.to_thread(self._walk, sub, directories=False)

    async def folders(self, sub: str = "") -> list[str]:
        return await asyncio.to_thread(self._walk, sub, directories=True)

    @_serialize_vault_operation
    def mkdir(self, rel: str) -> None:
        parent_fd, name = self._open_parent(rel, create=True)
        try:
            os.mkdir(name, mode=0o777, dir_fd=parent_fd)
        except FileExistsError as exc:
            raise ToolFailure(f"Already exists: {rel}") from exc
        except OSError as exc:
            raise ToolFailure(f"Cannot safely create folder: {rel}") from exc
        finally:
            os.close(parent_fd)


def _obj(properties: dict[str, Any], required: Iterable[str] = ()) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


S = {"type": "string"}
I = {"type": "integer"}


def parse_frontmatter(content: str) -> dict[str, Any]:
    match = re.match(r"^---\r?\n([\s\S]*?)\r?\n---\r?\n?", content)
    if not match:
        return {"data": {}, "raw": None, "body": content}

    data: dict[str, Any] = {}
    lines = match.group(1).splitlines()
    index = 0
    while index < len(lines):
        line = lines[index]
        field = re.match(r"^([A-Za-z0-9_-]+):\s*(.*)$", line)
        if not field:
            index += 1
            continue
        value = field.group(2).strip()
        if value.startswith("[") and value.endswith("]"):
            value = [
                item.strip().strip("\"'")
                for item in value[1:-1].split(",")
                if item.strip()
            ]
        elif not value:
            items = []
            next_index = index + 1
            while next_index < len(lines):
                item_match = re.match(r"^\s+-\s*(.*?)\s*$", lines[next_index])
                if not item_match:
                    break
                items.append(item_match.group(1).strip("\"'"))
                next_index += 1
            if items:
                value = items
        elif re.match(r"^['\"].*['\"]$", value):
            value = value[1:-1]
        data[field.group(1)] = value
        index += 1
    return {"data": data, "raw": match.group(1), "body": content[match.end():]}


def parse_headings(content: str) -> list[dict[str, Any]]:
    body = parse_frontmatter(content)["body"]
    headings = []
    for line in body.splitlines():
        match = re.match(r"^(#{1,6})\s+(.*)$", line)
        if match:
            headings.append(
                {"level": len(match.group(1)), "heading": match.group(2).strip()}
            )
    return headings


def parse_links(content: str) -> list[str]:
    return [
        match.group(1).strip()
        for match in re.finditer(
            r"\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|[^\]]*)?\]\]", content
        )
    ]


def file_tags(content: str) -> set[str]:
    tags = set(re.findall(r"(?<![\w])#([\w/-]+)", content))
    frontmatter_tags = parse_frontmatter(content)["data"].get("tags")
    if isinstance(frontmatter_tags, list):
        tags.update(str(tag).lstrip("#") for tag in frontmatter_tags)
    elif isinstance(frontmatter_tags, str):
        tags.update(
            tag.lstrip("#")
            for tag in re.split(r"[,\s]+", frontmatter_tags)
            if tag
        )
    return tags


def section_range(lines: list[str], heading: str) -> dict[str, int] | None:
    wanted = heading.strip()
    start = None
    for index, line in enumerate(lines):
        match = re.match(r"^#{1,6}\s+(.*)$", line)
        if match and match.group(1).strip() == wanted:
            start = index
            break
    if start is None:
        return None

    level = len(re.match(r"^#+", lines[start]).group(0))
    end = len(lines)
    for index in range(start + 1, len(lines)):
        match = re.match(r"^(#{1,6})\s", lines[index])
        if match and len(match.group(1)) <= level:
            end = index
            break
    return {"start": start, "end": end}


def section_offsets(content: str, heading: str) -> dict[str, int] | None:
    lines = content.splitlines(keepends=True)
    section = section_range(lines, heading)
    if section is None:
        return None
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))
    return {
        "start": offsets[section["start"]],
        "end": offsets[section["end"]],
    }


def preferred_newline(content: str) -> str:
    match = re.search(r"\r\n|\n|\r", content)
    return match.group(0) if match else "\n"


def pick_split_level(lines: list[str]) -> int:
    counts: dict[int, int] = {}
    for line in lines:
        match = re.match(r"^(#{1,6})\s+\S", line)
        if match:
            level = len(match.group(1))
            counts[level] = counts.get(level, 0) + 1
    for level in range(1, 7):
        if counts.get(level, 0) >= 2:
            return level
    for level in range(1, 7):
        if counts.get(level, 0):
            return level
    return 1


def yaml_scalar(value: Any) -> str:
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, (int, float)):
        return str(value)
    if value is None:
        return "null"
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return json.dumps(str(value), ensure_ascii=False)


def ensure_md_ext(path: str) -> str:
    if not path:
        raise ToolFailure("A note path is required.")
    if re.search(r"\.(md|markdown|canvas|txt)$", path, re.I):
        return path
    return path + ".md"


def normalize_link(link: str) -> str:
    clean = link.split("#", 1)[0].strip()
    return clean if re.search(r"\.(md|markdown|canvas|txt)$", clean, re.I) else clean + ".md"


def iso_timestamp(timestamp: float) -> str:
    return dt.datetime.fromtimestamp(timestamp).astimezone().isoformat()


def open_with_default_app(path: str) -> None:
    if sys.platform == "darwin":
        command = ["open", path]
    elif sys.platform.startswith("linux"):
        command = ["xdg-open", path]
    else:
        raise ToolFailure("Safe default-app opening is unavailable on this platform.")
    try:
        subprocess.Popen(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError as exc:
        raise ToolFailure(f"Could not launch the default app: {exc}") from exc


async def insert_into_note(
    vault: Vault, rel: str, block: str, under_heading: str | None = None
) -> None:
    if vault.is_file(rel):
        current = await vault.read_strict(rel)
    else:
        current = ""
    if under_heading:
        section = section_offsets(current, under_heading)
        if not section:
            raise ToolFailure(f'Heading "{under_heading}" not found in {rel}')
        prefix = current[:section["end"]]
        suffix = current[section["end"]:]
        newline = preferred_newline(current)
        if prefix and not prefix.endswith(("\n", "\r")):
            prefix += newline
        if suffix and not block.endswith(("\n", "\r")):
            block += newline
        await vault.write(rel, prefix + block + suffix)
        return
    if not current:
        updated = block
    else:
        newline = preferred_newline(current)
        separator = (
            ""
            if current.endswith(newline * 2)
            else (newline if current.endswith(newline) else newline * 2)
        )
        updated = current + separator + block
    await vault.write(rel, updated)


async def _search_vault(vault: Vault, args: dict[str, Any]) -> str:
    query = str(args.get("query", "")).lower()
    if not query:
        raise ToolFailure("No query provided.")
    limit = min(max(int(args.get("limit") or 10), 1), 30)
    hits = []
    for rel in await vault.walk_md():
        if len(hits) >= limit:
            break
        try:
            content = await vault.read(rel)
        except (OSError, ToolFailure):
            continue
        index = content.lower().find(query)
        if index >= 0:
            snippet = re.sub(r"\s+", " ", content[max(0, index - 80):index + 160]).strip()
            hits.append(f"### {rel}\n…{snippet}…")
    return "\n\n".join(hits) if hits else f'No matches for "{args["query"]}".'


async def _read_note(vault: Vault, args: dict[str, Any]) -> str:
    rel = str(args.get("path", ""))
    content = await vault.read(rel)
    offset = max(0, int(args.get("offset") or 0))
    chunk = content[offset:offset + MAX_READ]
    next_offset = offset + MAX_READ
    more = next_offset < len(content)
    prefix = f"[{rel} — chars {offset}-{offset + len(chunk)} of {len(content)}"
    if more:
        prefix += f"; offset={next_offset} for more"
    return f"{prefix}]\n\n{chunk}"


async def _list_files(vault: Vault, args: dict[str, Any]) -> str:
    folder = str(args.get("folder", "")).strip("/")
    if folder:
        vault.resolve(folder)
    files = [
        file for file in await vault.walk_md()
        if not folder or file == folder or file.startswith(folder + "/")
    ]
    if not files:
        return "No files."
    shown = files[:800]
    text = "\n".join(shown)
    if len(files) > len(shown):
        text += f"\n... truncated at 800 of {len(files)}; refine with folder."
    return text


async def _list_folders(vault: Vault, args: dict[str, Any]) -> str:
    folders = await vault.folders()
    return "\n".join(folders) if folders else "No folders."


async def _get_metadata(vault: Vault, args: dict[str, Any]) -> str:
    rel = str(args.get("path", ""))
    content = await vault.read(rel)
    metadata = parse_frontmatter(content)["data"]
    headings = [
        "#" * item["level"] + " " + item["heading"]
        for item in parse_headings(content)
    ]
    stat = await vault.stat(rel)
    created = (
        iso_timestamp(stat.st_birthtime)
        if getattr(stat, "st_birthtime", None) is not None
        else None
    )
    return json.dumps(
        {
            "path": rel,
            "created": created,
            "modified": iso_timestamp(stat.st_mtime),
            "size": stat.st_size,
            "frontmatter": metadata,
            "tags": sorted(file_tags(content)),
            "outline": headings,
        },
        ensure_ascii=False,
        indent=2,
    )


async def _get_backlinks(vault: Vault, args: dict[str, Any]) -> str:
    target = normalize_link(str(args.get("path", "")))
    sources = []
    for rel in await vault.walk_md():
        try:
            content = await vault.read(rel)
        except (OSError, ToolFailure):
            continue
        if target in [normalize_link(link) for link in parse_links(content)]:
            sources.append(rel)
    return "\n".join(sources) if sources else f"No backlinks to {target}."


async def _get_outgoing_links(vault: Vault, args: dict[str, Any]) -> str:
    source = normalize_link(str(args.get("path", "")))
    if not vault.is_file(source):
        return f"No outgoing links from {source}."
    links = [
        normalize_link(link)
        for link in parse_links(await vault.read(source))
    ]
    return "\n".join(links) if links else f"No outgoing links from {source}."


async def _list_tags(vault: Vault, args: dict[str, Any]) -> str:
    counts: dict[str, int] = {}
    for rel in await vault.walk_md():
        try:
            content = await vault.read(rel)
        except (OSError, ToolFailure):
            continue
        for tag in file_tags(content):
            counts[tag] = counts.get(tag, 0) + 1
    entries = [f"{tag} ({count})" for tag, count in sorted(counts.items(), key=lambda item: -item[1])]
    return "\n".join(entries) if entries else "No tags."


async def _notes_by_tag(vault: Vault, args: dict[str, Any]) -> str:
    wanted = str(args.get("tag", "")).lstrip("#")
    matches = []
    for rel in await vault.walk_md():
        try:
            content = await vault.read(rel)
        except (OSError, ToolFailure):
            continue
        if wanted in file_tags(content):
            matches.append(rel)
    return "\n".join(matches) if matches else f"No notes tagged #{wanted}."


async def _recent_notes(vault: Vault, args: dict[str, Any]) -> str:
    raw_days = args.get("days")
    days = 7 if raw_days is None else max(0, int(raw_days))
    raw_limit = args.get("limit")
    limit = min(max(20 if raw_limit is None else int(raw_limit), 1), 100)
    cutoff = dt.datetime.now().timestamp() - days * 86_400
    items = []
    for rel in await vault.walk_md():
        try:
            stat = await vault.stat(rel)
            if stat.st_mtime >= cutoff:
                items.append((rel, stat.st_mtime))
        except (OSError, ToolFailure):
            continue
    items.sort(key=lambda item: -item[1])
    if not items:
        return f"No notes modified in the last {days} days."
    return "\n".join(f"{rel}  ({iso_timestamp(modified)[:10]})" for rel, modified in items[:limit])


async def _regex_search(vault: Vault, args: dict[str, Any]) -> str:
    flags = str(args.get("flags") or "i")
    re_flags = 0
    if "i" in flags:
        re_flags |= re.I
    if "m" in flags:
        re_flags |= re.M
    if "s" in flags:
        re_flags |= re.S
    try:
        pattern = re.compile(str(args.get("pattern", "")), re_flags)
    except re.error as exc:
        raise ToolFailure(f"Bad regex: {exc}") from exc
    limit = min(max(int(args.get("limit") or 20), 1), 50)
    matches = []
    for rel in await vault.walk_md():
        if len(matches) >= limit:
            break
        try:
            content = await vault.read(rel)
        except (OSError, ToolFailure):
            continue
        match = pattern.search(content)
        if match:
            matches.append(f"### {rel}\n{match.group(0)[:160]}")
    return "\n\n".join(matches) if matches else "No matches."


async def _find_orphans(vault: Vault, args: dict[str, Any]) -> str:
    files = await vault.walk_md()
    linked_to: set[str] = set()
    outgoing: dict[str, list[str]] = {}
    for rel in files:
        try:
            content = await vault.read(rel)
        except (OSError, ToolFailure):
            outgoing[rel] = []
            continue
        links = [normalize_link(link) for link in parse_links(content)]
        outgoing[rel] = links
        linked_to.update(links)
    orphans = [rel for rel in files if not outgoing.get(rel) and rel not in linked_to]
    if not orphans:
        return "No orphan notes."
    shown = orphans[:200]
    text = "\n".join(shown)
    if len(orphans) > len(shown):
        text += f"\n... truncated at 200 of {len(orphans)}; refine the vault or search."
    return text


async def _read_canvas(vault: Vault, args: dict[str, Any]) -> str:
    rel = str(args.get("path", ""))
    content = await vault.read(rel)
    return content[:MAX_READ]


async def _open_note(vault: Vault, args: dict[str, Any]) -> str:
    rel = str(args.get("path", ""))
    stable_path = await asyncio.to_thread(vault.stable_open_path, rel)
    await asyncio.to_thread(open_with_default_app, str(stable_path))
    return f"Opened {rel}"


async def _write_note(vault: Vault, args: dict[str, Any]) -> str:
    rel = ensure_md_ext(str(args.get("path", "")))
    content = str(args.get("content", ""))
    existed = vault.is_file(rel)
    await vault.write(rel, content)
    return f"Updated {rel}" if existed else f"Created {rel}"


async def _append_note(vault: Vault, args: dict[str, Any]) -> str:
    rel = ensure_md_ext(str(args.get("path", "")))
    text = str(args.get("text", ""))
    created = await vault.append_text(rel, text)
    return f"Created {rel}" if created else f"Appended to {rel}"


async def _insert_under_heading(vault: Vault, args: dict[str, Any]) -> str:
    rel = ensure_md_ext(str(args.get("path", "")))
    if not vault.is_file(rel):
        raise ToolFailure(f"Note not found: {rel}")
    heading = str(args.get("heading", "")).strip()
    text = str(args.get("text", ""))
    content = await vault.read_strict(rel)
    lines = content.splitlines(keepends=True)
    heading_index = next(
        (
            index for index, line in enumerate(lines)
            if re.match(r"^#{1,6}\s", line)
            and re.sub(r"^#{1,6}\s", "", line.rstrip("\r\n")).strip() == heading
        ),
        None,
    )
    if heading_index is None:
        raise ToolFailure(f'Heading "{heading}" not found in {rel}')
    level = len(re.match(r"^#+", lines[heading_index]).group(0))
    insertion_index = len(lines)
    for index in range(heading_index + 1, len(lines)):
        match = re.match(r"^(#{1,6})\s", lines[index])
        if match and len(match.group(1)) <= level:
            insertion_index = index
            break
    newline = preferred_newline(content)
    insertion = text if text.endswith(("\n", "\r")) else text + newline
    lines.insert(insertion_index, insertion)
    await vault.write(rel, "".join(lines))
    return f'Inserted under "{heading}" in {rel}'


async def _replace_in_note(vault: Vault, args: dict[str, Any]) -> str:
    rel = ensure_md_ext(str(args.get("path", "")))
    if not vault.is_file(rel):
        raise ToolFailure(f"Note not found: {rel}")
    find = str(args.get("find", ""))
    replacement = str(args.get("replace", ""))
    current = await vault.read_strict(rel)
    if find not in current:
        raise ToolFailure(f"Text not found in {rel}")
    await vault.write(rel, current.replace(find, replacement, 1))
    return f"Replaced in {rel}"


async def _set_frontmatter(vault: Vault, args: dict[str, Any]) -> str:
    rel = ensure_md_ext(str(args.get("path", "")))
    if not vault.is_file(rel):
        raise ToolFailure(f"Note not found: {rel}")
    key = str(args.get("key", ""))
    if not re.fullmatch(r"[A-Za-z0-9_-]+", key):
        raise ToolFailure("Frontmatter keys may contain only letters, numbers, '_' and '-'.")
    current = await vault.read_strict(rel)
    parsed = parse_frontmatter(current)
    lines = parsed["raw"].splitlines() if parsed["raw"] is not None else []
    value = args.get("value", "")
    field_line = f"{key}: {yaml_scalar(value)}"
    index = next(
        (i for i, line in enumerate(lines) if re.match(rf"^{re.escape(key)}\s*:", line)),
        None,
    )
    if index is None:
        lines.append(field_line)
    else:
        lines[index] = field_line
    newline = preferred_newline(current)
    body = parsed["body"] if parsed["raw"] is not None else current
    await vault.write(
        rel,
        f"---{newline}" + newline.join(lines) + f"{newline}---{newline}" + body,
    )
    return f"Set {key} on {rel}"


async def _modify_tags(vault: Vault, rel: str, change: Callable[[list[str]], None]) -> None:
    current = await vault.read_strict(rel)
    parsed = parse_frontmatter(current)
    raw, body = parsed["raw"], parsed["body"]
    raw_tags = parsed["data"].get("tags")
    tags = (
        [str(tag) for tag in raw_tags]
        if isinstance(raw_tags, list)
        else ([str(raw_tags)] if raw_tags else [])
    )
    change(tags)
    lines = []
    skip_tag_items = False
    for line in (raw or "").splitlines():
        if re.match(r"^tags\s*:", line):
            skip_tag_items = True
            continue
        if skip_tag_items and re.match(r"^\s+-\s", line):
            continue
        skip_tag_items = False
        lines.append(line)
    if tags:
        lines.append("tags:")
        lines.extend(f"  - {tag.lstrip('#')}" for tag in tags)
    newline = preferred_newline(current)
    new_body = body if raw is not None else current
    await vault.write(
        rel,
        f"---{newline}" + newline.join(lines) + f"{newline}---{newline}" + new_body,
    )


async def _add_tag(vault: Vault, args: dict[str, Any]) -> str:
    rel = ensure_md_ext(str(args.get("path", "")))
    if not vault.is_file(rel):
        raise ToolFailure(f"Note not found: {rel}")
    tag = str(args.get("tag", "")).lstrip("#")
    await _modify_tags(vault, rel, lambda current: current.append(tag) if tag not in current else None)
    return f"Added #{tag} to {rel}"


async def _remove_tag(vault: Vault, args: dict[str, Any]) -> str:
    rel = ensure_md_ext(str(args.get("path", "")))
    if not vault.is_file(rel):
        raise ToolFailure(f"Note not found: {rel}")
    tag = str(args.get("tag", "")).lstrip("#")

    def remove(tags: list[str]) -> None:
        if tag in tags:
            tags.remove(tag)

    await _modify_tags(vault, rel, remove)
    return f"Removed #{tag} from {rel}"


async def _append_to_daily_note(vault: Vault, args: dict[str, Any]) -> str:
    text = str(args.get("text", ""))
    today = dt.date.today().isoformat()
    rel = f"{today}.md"
    await vault.append_text(rel, text, initial=f"# {today}\n\n{text}")
    return f"Logged to {rel}"


async def _create_folder(vault: Vault, args: dict[str, Any]) -> str:
    rel = str(args.get("path", ""))
    await asyncio.to_thread(vault.mkdir, rel)
    return f"Created folder {rel}"


async def _move_note(vault: Vault, args: dict[str, Any]) -> str:
    source = str(args.get("from", ""))
    destination = ensure_md_ext(str(args.get("to", "")))
    if not await vault.rename_no_replace(source, destination):
        raise DestinationExists(
            f"Destination already exists (choose another path): {destination}"
        )
    return f"Moved {source} → {destination}"


async def _copy_note(vault: Vault, args: dict[str, Any]) -> str:
    source = str(args.get("from", ""))
    destination = ensure_md_ext(str(args.get("to", "")))
    content = await vault.read_strict(source)
    if args.get("overwrite") is True and vault.exists(destination):
        await vault.write(destination, content)
        return f"Copied {source} → {destination} (overwritten)"
    await vault.create(destination, content.encode("utf-8"))
    return f"Copied {source} → {destination}"


def _section_backup_path(source: str) -> str:
    source_path = Path(source.replace("\\", "/"))
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    token = secrets.token_hex(4)
    stem = re.sub(r"[^A-Za-z0-9._-]", "_", source_path.stem)[:60] or "note"
    name = f".{stem}.before-move-section-{stamp}-{token}.bak"
    parent = source_path.parent.as_posix()
    return name if parent == "." else f"{parent}/{name}"


async def _copy_or_move_section(
    vault: Vault, args: dict[str, Any], *, remove_source: bool
) -> str:
    source = str(args.get("from", ""))
    destination = ensure_md_ext(str(args.get("to", "")))
    heading = str(args.get("heading", "")).strip()
    content = await vault.read_strict(source)
    section = section_offsets(content, heading)
    if not section:
        raise ToolFailure(f'Heading "{heading}" not found in {source}')
    backup = None
    block = content[section["start"]:section["end"]]
    under_heading = str(args.get("under_heading") or "") or None
    if remove_source and vault.same_file(source, destination):
        if not vault.same_path(source, destination):
            raise ToolFailure(
                "move_section cannot target a hard-link alias; use the same path."
            )
        remaining = content[:section["start"]] + content[section["end"]:]
        target = section_offsets(remaining, under_heading) if under_heading else None
        if under_heading and target is None:
            raise ToolFailure(f'Heading "{under_heading}" not found in {destination}')
        if target:
            prefix = remaining[:target["end"]]
            suffix = remaining[target["end"]:]
            newline = preferred_newline(remaining)
            if prefix and not prefix.endswith(("\n", "\r")):
                prefix += newline
            moved_block = block
            if suffix and not moved_block.endswith(("\n", "\r")):
                moved_block += newline
            updated = prefix + moved_block + suffix
        else:
            updated = remaining
            if updated and not updated.endswith(("\n", "\r")):
                updated += preferred_newline(remaining)
            updated += block
        backup = _section_backup_path(source)
        await vault.create(backup, content.encode("utf-8"))
        await vault.write(source, updated)
        return (
            f'Moved section "{heading}" from {source} → {destination}'
            f"\nBackup: {backup} (compare and delete with delete_note)"
        )

    if remove_source and under_heading:
        destination_content = (
            await vault.read_strict(destination) if vault.exists(destination) else ""
        )
        if section_offsets(destination_content, under_heading) is None:
            raise ToolFailure(f'Heading "{under_heading}" not found in {destination}')
    if remove_source:
        backup = _section_backup_path(source)
        await vault.create(backup, content.encode("utf-8"))
    await insert_into_note(vault, destination, block, under_heading)
    if remove_source:
        await vault.write(
            source, content[:section["start"]] + content[section["end"]:]
        )
        return (
            f'Moved section "{heading}" from {source} → {destination}'
            f"\nBackup: {backup} (compare and delete with delete_note)"
        )
    return f'Copied section "{heading}" from {source} → {destination}'


async def _copy_section(vault: Vault, args: dict[str, Any]) -> str:
    return await _copy_or_move_section(vault, args, remove_source=False)


async def _move_section(vault: Vault, args: dict[str, Any]) -> str:
    return await _copy_or_move_section(vault, args, remove_source=True)


async def _split_note(vault: Vault, args: dict[str, Any]) -> str:
    rel = str(args.get("path", ""))
    content = await vault.read_strict(rel)
    lines = content.splitlines(keepends=True)
    level = min(max(int(args.get("level") or pick_split_level(lines)), 1), 6)
    destination = str(args.get("dest_folder") or "").rstrip("/")
    if not destination:
        destination = Path(rel).parent.as_posix()
        if destination == ".":
            destination = ""
    if destination:
        vault.resolve(destination)

    headings = []
    for index, line in enumerate(lines):
        match = re.match(r"^(#{1,6})\s+(.*?)(?:\r?\n)?$", line)
        if match and len(match.group(1)) == level:
            headings.append({"idx": index, "title": match.group(2).strip()})
    if not headings:
        raise ToolFailure(f"No level-{level} headings found in {rel}.")

    created, skipped = [], []
    used_names: set[str] = set()
    for index, heading in enumerate(headings):
        end = headings[index + 1]["idx"] if index + 1 < len(headings) else len(lines)
        start = 0 if index == 0 else heading["idx"]
        body = "".join(lines[start:end])
        filename = re.sub(r'[\\/:*?"<>|#^\[\]]', " ", heading["title"])
        filename = re.sub(r"\s+", " ", filename).strip()[:80] or f"section-{index + 1}"
        unique = filename
        counter = 2
        while unique.casefold() in used_names:
            unique = f"{filename} ({counter})"
            counter += 1
        used_names.add(unique.casefold())
        target = f"{destination + '/' if destination else ''}{unique}.md"
        try:
            await vault.create(target, body.encode("utf-8"))
        except DestinationExists:
            skipped.append(target)
            continue
        created.append(target)
    result = [f"- {path}" for path in created]
    extra = f"\nSkipped (already exist): {len(skipped)}" if skipped else ""
    return f"Split {rel} into {len(created)} file(s):\n" + "\n".join(result) + extra


async def _delete_note(vault: Vault, args: dict[str, Any]) -> str:
    rel = str(args.get("path", ""))
    if not vault.is_file(rel):
        raise ToolFailure(f"Note not found: {rel}")
    basename = Path(rel).name
    stem, suffix = Path(basename).stem, Path(basename).suffix
    for index in range(1000):
        destination = f".trash/{basename}" if index == 0 else f".trash/{stem} ({index}){suffix}"
        if await vault.rename_no_replace(rel, destination, allow_internal_dst=True):
            return f"Trashed {rel} → {destination}"
    raise ToolFailure(f"Could not find an unused trash name for {rel}")


async def _create_file(vault: Vault, args: dict[str, Any]) -> ToolOutput:
    rel = str(args.get("path", ""))
    filename = Path(rel.replace("\\", "/")).name.casefold()
    if filename.endswith((".md", ".markdown")):
        raise ToolFailure("create_file only accepts non-Markdown files.")
    resolved = vault.resolve(rel)
    if any(part.casefold() in SKIP_DIRS for part in resolved.relative_to(vault.root).parts):
        raise ToolFailure("Files cannot be created inside internal vault folders.")
    content = args.get("content")
    if not isinstance(content, str):
        raise ToolFailure("content must be a string.")
    encoding = args.get("encoding")
    if encoding == "utf-8":
        data = content.encode("utf-8")
    elif encoding == "base64":
        try:
            data = base64.b64decode(content, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ToolFailure("content is not valid Base64.") from exc
    else:
        raise ToolFailure('encoding must be either "utf-8" or "base64".')

    path = await vault.create(rel, data)
    vault_relative = path.relative_to(vault.root).as_posix()
    uri = f"obsidian://open?path={quote(str(path), safe='/')}"
    return ToolOutput(
        text=f"Created {vault_relative} ({len(data)} bytes)\n{uri}",
        structured={
            "path": vault_relative,
            "size_bytes": len(data),
            "uri": uri,
        },
    )


CREATE_FILE_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "path": {"type": "string"},
        "size_bytes": {"type": "integer"},
        "uri": {"type": "string"},
    },
    "required": ["path", "size_bytes", "uri"],
    "additionalProperties": False,
}


def _tool_specs() -> list[ToolSpec]:
    specs: list[ToolSpec] = [
        ToolSpec("search_vault", "Search vault", "Search Markdown note contents and return matching snippets.",
                 _obj({"query": S, "limit": I}, ["query"]), _search_vault),
        ToolSpec("read_note", "Read note", "Read a note by vault-relative path, in chunks of up to 16,000 characters.",
                 _obj({"path": S, "offset": I}, ["path"]), _read_note),
        ToolSpec("list_files", "List Markdown files", "List Markdown notes, optionally within a folder.",
                 _obj({"folder": S}), _list_files),
        ToolSpec("list_folders", "List folders", "List vault folders, excluding internal folders.",
                 _obj({}), _list_folders),
        ToolSpec("get_metadata", "Get note metadata", "Get frontmatter, tags, headings, timestamps, and size.",
                 _obj({"path": S}, ["path"]), _get_metadata),
        ToolSpec("get_backlinks", "Get backlinks", "List Markdown notes linking to the given note.",
                 _obj({"path": S}, ["path"]), _get_backlinks),
        ToolSpec("get_outgoing_links", "Get outgoing links", "List the Obsidian links found in a note.",
                 _obj({"path": S}, ["path"]), _get_outgoing_links),
        ToolSpec("list_tags", "List tags", "List all Markdown tags and their note counts.",
                 _obj({}), _list_tags),
        ToolSpec("notes_by_tag", "Find notes by tag", "List notes carrying the specified tag.",
                 _obj({"tag": S}, ["tag"]), _notes_by_tag),
        ToolSpec("recent_notes", "List recent notes", "List Markdown notes modified within the last number of days.",
                 _obj({"days": I, "limit": I}), _recent_notes),
        ToolSpec("regex_search", "Regex search", "Search Markdown contents with a Python regular expression.",
                 _obj({"pattern": S, "flags": S, "limit": I}, ["pattern"]), _regex_search),
        ToolSpec("find_orphans", "Find orphan notes", "Find Markdown notes with no incoming or outgoing links.",
                 _obj({}), _find_orphans),
        ToolSpec("read_canvas", "Read Canvas", "Read a .canvas file's raw JSON.",
                 _obj({"path": S}, ["path"]), _read_canvas),
        ToolSpec("open_note", "Open note", "Open a Markdown note in the system's default application.",
                 _obj({"path": S}, ["path"]), _open_note, read_only=False, open_world=True),
        ToolSpec("write_note", "Write note", "Create or overwrite a Markdown note.",
                 _obj({"path": S, "content": S}, ["path", "content"]), _write_note,
                 write=True, read_only=False, destructive=True),
        ToolSpec("append_note", "Append to note", "Append text to a note, creating it if needed.",
                 _obj({"path": S, "text": S}, ["path", "text"]), _append_note,
                 write=True, read_only=False),
        ToolSpec("insert_under_heading", "Insert under heading", "Insert text under a matching heading.",
                 _obj({"path": S, "heading": S, "text": S}, ["path", "heading", "text"]),
                 _insert_under_heading, write=True, read_only=False),
        ToolSpec("replace_in_note", "Replace note text", "Replace the first occurrence of literal text in a note.",
                 _obj({"path": S, "find": S, "replace": S}, ["path", "find", "replace"]),
                 _replace_in_note, write=True, read_only=False, destructive=True),
        ToolSpec("set_frontmatter", "Set frontmatter", "Set one YAML frontmatter field on a note.",
                 _obj({"path": S, "key": S, "value": {}}, ["path", "key", "value"]),
                 _set_frontmatter, write=True, read_only=False, destructive=True, idempotent=True),
        ToolSpec("add_tag", "Add tag", "Add a tag to a note's frontmatter.",
                 _obj({"path": S, "tag": S}, ["path", "tag"]), _add_tag,
                 write=True, read_only=False, idempotent=True),
        ToolSpec("remove_tag", "Remove tag", "Remove a tag from a note's frontmatter.",
                 _obj({"path": S, "tag": S}, ["path", "tag"]), _remove_tag,
                 write=True, read_only=False, destructive=True, idempotent=True),
        ToolSpec("append_to_daily_note", "Append to daily note", "Append text to today's root-level daily note.",
                 _obj({"text": S}, ["text"]), _append_to_daily_note,
                 write=True, read_only=False),
        ToolSpec("create_folder", "Create folder", "Create a vault-relative folder.",
                 _obj({"path": S}, ["path"]), _create_folder,
                 write=True, read_only=False),
        ToolSpec("move_note", "Move note", "Move or rename a Markdown note.",
                 _obj({"from": S, "to": S}, ["from", "to"]), _move_note,
                 write=True, read_only=False, destructive=True),
        ToolSpec("copy_note", "Copy note", "Copy a note without returning its body.",
                 _obj({"from": S, "to": S, "overwrite": {"type": "boolean"}}, ["from", "to"]),
                 _copy_note, write=True, read_only=False, destructive=True),
        ToolSpec("copy_section", "Copy note section", "Copy a heading section into another note.",
                 _obj({"from": S, "heading": S, "to": S, "under_heading": S}, ["from", "heading", "to"]),
                 _copy_section, write=True, read_only=False),
        ToolSpec("move_section", "Move note section", "Move a heading section into another note, keeping a hidden .bak backup of the original note and returning its path.",
                 _obj({"from": S, "heading": S, "to": S, "under_heading": S}, ["from", "heading", "to"]),
                 _move_section, write=True, read_only=False, destructive=True),
        ToolSpec("split_note", "Split note", "Split a Markdown note into files at the selected heading level.",
                 _obj({"path": S, "dest_folder": S, "level": I}, ["path"]), _split_note,
                 write=True, read_only=False),
        ToolSpec("delete_note", "Move note to trash", "Move a note into the vault's .trash folder.",
                 _obj({"path": S}, ["path"]), _delete_note, write=True, dangerous=True,
                 read_only=False, destructive=True),
        ToolSpec(
            "create_file",
            "Create non-Markdown file",
            "Create a non-Markdown file in the vault from UTF-8 text or Base64 bytes. Refuses overwrite.",
            _obj(
                {
                    "path": {**S, "description": "Vault-relative file path; .md and .markdown are refused."},
                    "content": {**S, "description": "UTF-8 text or Base64-encoded bytes."},
                    "encoding": {"type": "string", "enum": ["utf-8", "base64"]},
                },
                ["path", "content", "encoding"],
            ),
            _create_file,
            write=True,
            read_only=False,
            output_schema=CREATE_FILE_OUTPUT_SCHEMA,
        ),
    ]
    return specs


def create_server(
    vault_root: str,
    allow_writes: bool = False,
    allow_dangerous: bool = False,
    disabled: Iterable[str] = (),
) -> Server:
    vault = Vault(vault_root)
    disabled_tools = set(disabled)
    specs = _tool_specs()
    specs_by_name = {spec.name: spec for spec in specs}
    unknown = disabled_tools - set(specs_by_name)
    if unknown:
        raise ToolFailure(
            "Unknown --disable tool name(s): " + ", ".join(sorted(unknown))
        )

    def visible(spec: ToolSpec) -> bool:
        return (
            spec.name not in disabled_tools
            and (not spec.write or allow_writes)
            and (not spec.dangerous or (allow_writes and allow_dangerous))
        )

    async def list_tools(
        _ctx: ServerRequestContext, _params: PaginatedRequestParams | None
    ) -> ListToolsResult:
        tools = [
            Tool(
                name=spec.name,
                title=spec.title,
                description=spec.description,
                inputSchema=spec.input_schema,
                outputSchema=spec.output_schema,
                annotations=ToolAnnotations(
                    title=spec.title,
                    readOnlyHint=spec.read_only,
                    destructiveHint=spec.destructive,
                    idempotentHint=spec.idempotent,
                    openWorldHint=spec.open_world,
                ),
            )
            for spec in specs
            if visible(spec)
        ]
        return ListToolsResult(tools=tools)

    async def call_tool(
        _ctx: ServerRequestContext, params: CallToolRequestParams
    ) -> CallToolResult:
        spec = specs_by_name.get(params.name)
        if spec is None:
            raise MCPError(INVALID_PARAMS, f"Unknown tool: {params.name}")
        if not visible(spec):
            return CallToolResult(
                content=[TextContent(type="text", text=f'Tool "{params.name}" is disabled.')],
                isError=True,
            )

        try:
            result = await spec.handler(vault, params.arguments or {})
        except ToolFailure as exc:
            return CallToolResult(
                content=[TextContent(type="text", text=str(exc))],
                isError=True,
            )
        except Exception:
            LOGGER.exception("Tool %s failed unexpectedly", params.name)
            return CallToolResult(
                content=[TextContent(type="text", text="Internal error while executing tool.")],
                isError=True,
            )

        if isinstance(result, ToolOutput):
            return CallToolResult(
                content=[TextContent(type="text", text=result.text)],
                structuredContent=result.structured,
            )
        return CallToolResult(content=[TextContent(type="text", text=result)])

    return Server(
        "obsidian-vault",
        version="0.1.0",
        title="My Obsidian MCP",
        description="Local stdio tools for an Obsidian vault.",
        on_list_tools=list_tools,
        on_call_tool=call_tool,
    )


async def _run_stdio(server: Server) -> None:
    async with stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            server.create_initialization_options(),
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="OpenCode Obsidian vault MCP (stdio)")
    parser.add_argument("--vault", required=True, help="Path to the Obsidian vault folder")
    parser.add_argument("--allow-writes", action="store_true", help="Enable note/file write tools")
    parser.add_argument("--allow-dangerous", action="store_true", help="Enable dangerous tools such as delete_note")
    parser.add_argument("--disable", default="", help="Comma-separated tool names to hide")
    args = parser.parse_args(argv)

    try:
        server = create_server(
            args.vault,
            allow_writes=args.allow_writes,
            allow_dangerous=args.allow_dangerous,
            disabled=(name.strip() for name in args.disable.split(",") if name.strip()),
        )
    except ToolFailure as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    logging.basicConfig(stream=sys.stderr, level=logging.WARNING)
    asyncio.run(_run_stdio(server))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
