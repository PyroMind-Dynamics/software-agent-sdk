"""Install immutable archive files inside an owner's existing Storage mount."""

from __future__ import annotations

import base64
import hashlib
import json
import re
from collections.abc import Callable
from functools import lru_cache
from importlib.resources import files
from pathlib import PurePosixPath
from uuid import UUID

from pyromind_runtime.domain.storage_paths import to_storage_api_path
from pyromind_runtime.ports.lineage_storage import ArchiveConflict, ArchiveRejected


MAX_DOCUMENT = 2 * 1024 * 1024
_MAX_FILE = 64 * 1024 * 1024
_CHUNK_SIZE = 32 * 1024

# This program runs inside the bound mount. Directory FDs keep symlink swaps
# out of traversal; link(2) publishes without ever replacing another writer.
_INSTALL = r"""
import base64, errno, hashlib, io, json, os, re, stat, sys, uuid
from contextlib import ExitStack

mount, archive, target, operation, arg, expected, limit = sys.argv[1:]
limit = int(limit)


class Conflict(Exception):
    pass


class Unsafe(Exception):
    pass


def directory(parts, create):
    parent = root
    for part in parts:
        if part in ("", ".", ".."):
            raise Unsafe
        if create:
            try:
                os.mkdir(part, 0o700, dir_fd=parent)
            except FileExistsError:
                pass
        parent = os.open(
            part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent
        )
        stack.callback(os.close, parent)
    return parent


def fopen(parent, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
        os.close(fd)
        raise Unsafe
    return os.fdopen(fd, "rb")


def transfer(src, out=None):
    h, count = hashlib.sha256(), 0
    for part in iter(lambda: src.read(131072), b""):
        count += len(part)
        if count > limit:
            raise Unsafe
        h.update(part)
        if out is not None:
            out.write(part)
    return h.hexdigest(), count


def verify_source(src, path):
    suffix = path.rsplit(".", 1)[-1].lower()
    if suffix in ("jpg", "jpeg", "webp", "png"):
        signature = src.read(12)
        signatures = {
            "png": signature.startswith(b"\x89PNG\r\n\x1a\n"),
            "jpg": signature.startswith(b"\xff\xd8\xff"),
            "jpeg": signature.startswith(b"\xff\xd8\xff"),
            "webp": signature.startswith(b"RIFF") and signature[8:12] == b"WEBP",
        }
        if not signatures[suffix]:
            raise Unsafe
    else:
        if suffix not in ("py", "sh", "jsonl", "json", "html", "htm", "csv",
                          "md", "txt", "yaml", "yml", "toml"):
            raise Unsafe
        try:
            if suffix == "jsonl":
                for row in src:
                    validate_archive_document(json.loads(row))
            else:
                text = src.read().decode("utf-8")
                document = json.loads(text) if suffix == "json" else text
                validate_archive_document(document)
        except (UnicodeError, ValueError, RecursionError):
            raise Unsafe
    src.seek(0)


try:
    with ExitStack() as stack:
        root = os.open(mount, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        stack.callback(os.close, root)
        dest = (archive + "/" + target).split("/")
        dstfd = directory(dest[:-1], True)
        name, tmp = dest[-1], ".upload-" + uuid.uuid4().hex
        if name in ("", ".", ".."):
            raise Unsafe
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=dstfd)
        try:
            with os.fdopen(fd, "wb") as out:
                if operation == "copy":
                    parts = arg.split("/")
                    with fopen(directory(parts[:-1], False), parts[-1]) as src:
                        verify_source(src, parts[-1])
                        digest, size = transfer(src, out)
                        first = os.fstat(src.fileno())
                        src.seek(0)
                        if transfer(src) != (digest, size):
                            raise Conflict
                        current = os.stat(
                            parts[-1],
                            dir_fd=directory(parts[:-1], False),
                            follow_symlinks=False,
                        )
                        if (first.st_dev, first.st_ino) != (
                            current.st_dev,
                            current.st_ino,
                        ):
                            raise Conflict
                elif operation == "assemble":
                    partfd = directory(
                        [*archive.split("/"), ".staging", expected], False
                    )
                    for i in range(int(arg)):
                        with fopen(partfd, str(i)) as src:
                            transfer(src, out)
                    digest, size = "", out.tell()
                    if size > limit:
                        raise Unsafe
                elif operation == "put":
                    digest, size = transfer(
                        io.BytesIO(base64.b64decode(arg, validate=True)), out
                    )
                else:
                    raise Unsafe
                out.flush()
                os.fsync(out.fileno())
            with fopen(dstfd, tmp) as staged:
                if operation == "copy":
                    verify_source(staged, parts[-1])
                material = transfer(staged)
            if expected and expected != material[0]:
                raise Conflict
            if digest and material != (digest, size):
                raise Conflict
            try:
                os.link(
                    tmp, name, src_dir_fd=dstfd, dst_dir_fd=dstfd, follow_symlinks=False
                )
            except FileExistsError:
                pass
            with fopen(dstfd, name) as stored:
                if transfer(stored) != material:
                    raise Conflict
            os.fsync(dstfd)
            result = {"sha256": material[0], "size_bytes": material[1]}
            if operation == "assemble":
                for i in range(int(arg)):
                    try:
                        os.unlink(str(i), dir_fd=partfd)
                    except FileNotFoundError:
                        pass
        finally:
            os.unlink(tmp, dir_fd=dstfd)
except Conflict:
    result = {"error": "conflict"}
except (Unsafe, IsADirectoryError, NotADirectoryError):
    result = {"error": "unarchivable"}
except FileNotFoundError:
    result = {"error": "missing"}
except OSError as exc:
    result = {"error": "unarchivable" if exc.errno == errno.ELOOP else "unavailable"}
print(json.dumps(result))
"""


def archive_path(value: str) -> str:
    path = PurePosixPath(value)
    if (
        not path.parts
        or path.is_absolute()
        or path.as_posix() != value
        or len(value) > 2048
        or any(not re.fullmatch(r"[\w-][\w.~-]{0,254}", part) for part in path.parts)
    ):
        raise ValueError("Invalid archive relative path")
    return value


def scoped_source(value: str, conversation_id: str) -> str:
    source = PurePosixPath(to_storage_api_path(value))
    allowed = PurePosixPath("/.pyromind-agent", UUID(conversation_id).hex)
    if allowed not in source.parents or any(
        part.startswith(".") for part in source.relative_to(allowed).parts
    ):
        raise ArchiveRejected("Source is outside the assigned conversation")
    return str(source)


@lru_cache(maxsize=1)
def _copy_program() -> str:
    validator = files("pyromind_runtime.domain").joinpath("lineage_evidence.py")
    return validator.read_text(encoding="utf-8") + "\n" + _INSTALL


class MountedLineageWriter:
    def __init__(
        self,
        execute: Callable[[list[str]], str],
        mount_root: str,
        project_id: str,
        conversation_id: str,
    ) -> None:
        self._execute = execute
        self._mount = mount_root
        self._root = f".pyromind-agent/projects/{UUID(project_id)}"
        self._conversation = conversation_id

    def _install(
        self, target: str, operation: str, arg: str, expected: str, limit: int
    ) -> tuple[str, int]:
        result = json.loads(
            self._execute(
                [
                    "python3",
                    "-c",
                    _copy_program() if operation == "copy" else _INSTALL,
                    self._mount,
                    self._root,
                    target,
                    operation,
                    arg,
                    expected,
                    str(limit),
                ]
            )
        )
        if result.get("error") == "conflict":
            raise ArchiveConflict("Archive content conflicts with stored evidence")
        if result.get("error") == "unarchivable":
            raise ArchiveRejected("Object cannot be safely preserved")
        if result.get("error") == "missing":
            raise FileNotFoundError("Archive source unavailable")
        if "error" in result:
            raise OSError("Archive object unavailable")
        digest, size = result["sha256"], result["size_bytes"]
        if not re.fullmatch("[0-9a-f]{64}", digest) or not 0 <= size <= limit:
            raise OSError("Invalid Storage verification result")
        return digest, size

    def put(self, relative_path: str, payload: bytes) -> tuple[str, int]:
        target = archive_path(relative_path)
        if len(payload) > MAX_DOCUMENT:
            raise ArchiveRejected("Archive document exceeds limit")
        digest = hashlib.sha256(payload).hexdigest()
        if len(payload) <= _CHUNK_SIZE:
            encoded = base64.b64encode(payload).decode()
            return self._install(target, "put", encoded, digest, MAX_DOCUMENT)
        parts = range(0, len(payload), _CHUNK_SIZE)
        for index, offset in enumerate(parts):
            part = payload[offset : offset + _CHUNK_SIZE]
            self._install(
                f".staging/{digest}/{index}",
                "put",
                base64.b64encode(part).decode(),
                hashlib.sha256(part).hexdigest(),
                _CHUNK_SIZE,
            )
        return self._install(target, "assemble", str(len(parts)), digest, MAX_DOCUMENT)

    def copy(
        self, relative_path: str, source: str, expected_sha256: str | None
    ) -> tuple[str, int]:
        return self._install(
            archive_path(relative_path),
            "copy",
            scoped_source(source, self._conversation).removeprefix("/"),
            expected_sha256 or "",
            _MAX_FILE,
        )
