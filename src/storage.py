"""Pluggable document storage for the LibreOffice MCP server.

By default the server works on the local filesystem exactly as it always has.
Set ``MCP_LIBRE_STORAGE=ftp`` and it works on documents that live on an FTP
server instead: each tool call fetches what it needs into a scratch directory,
runs LibreOffice against the local copy, and uploads anything it produced.

The point is to let the MCP server run somewhere other than where the
documents live -- a small application host serving several clients, with the
files on a separate storage host -- without every byte having to travel
through the model's context as base64.

Tools are not rewritten for this. Each one is wrapped by :func:`backed`,
which declares which of its arguments are paths and whether they are read,
written, or both. In local mode the wrapper is a no-op.

Configuration (all optional; storage is local unless ``MCP_LIBRE_STORAGE`` is
set):

====================================  =====================================
``MCP_LIBRE_STORAGE``                 ``local`` (default) or ``ftp``
``MCP_LIBRE_FTP_HOST``                FTP host (default ``127.0.0.1``)
``MCP_LIBRE_FTP_PORT``                FTP port (default ``21``)
``MCP_LIBRE_FTP_USER``                FTP username
``MCP_LIBRE_FTP_PASSWORD``            FTP password
``MCP_LIBRE_FTP_TLS``                 ``1`` to use FTPS (explicit TLS)
``MCP_LIBRE_FTP_TIMEOUT``             socket timeout in seconds (default 30)
``MCP_LIBRE_WRITABLE``                comma-separated path prefixes that may
                                      be written, e.g. ``/work,/outbox``.
                                      Empty (default) means anywhere.
``MCP_LIBRE_SCRATCH_DIR``             where copies are staged (default a
                                      ``mcp-libre`` directory under TMPDIR)
``MCP_LIBRE_MAX_FILE_BYTES``          refuse to fetch files larger than this
                                      (default 50 MB)
``MCP_LIBRE_MAX_SEARCH_FILES``        cap on documents a remote search will
                                      download (default 25)
====================================  =====================================
"""

from __future__ import annotations

import contextlib
import contextvars
import ftplib
import functools
import inspect
import os
import posixpath
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence

__all__ = ["backend", "backed", "is_remote", "StorageError"]


class StorageError(RuntimeError):
    """A storage operation failed in a way the caller should report."""


DOCUMENT_EXTENSIONS = {
    ".odt", ".ods", ".odp", ".odg", ".doc", ".docx",
    ".xls", ".xlsx", ".ppt", ".pptx", ".rtf", ".txt", ".csv",
}


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


# ---------------------------------------------------------------------------
# backends
# ---------------------------------------------------------------------------

class LocalBackend:
    """The original behaviour: paths are filesystem paths, nothing is staged."""

    remote = False

    def describe(self) -> str:
        return "local filesystem"


class FtpBackend:
    """Documents live on an FTP server; tools run against staged copies."""

    remote = True

    def __init__(self) -> None:
        self.host = os.environ.get("MCP_LIBRE_FTP_HOST", "127.0.0.1")
        self.port = int(os.environ.get("MCP_LIBRE_FTP_PORT", "21"))
        self.user = os.environ.get("MCP_LIBRE_FTP_USER", "")
        self.password = os.environ.get("MCP_LIBRE_FTP_PASSWORD", "")
        self.timeout = int(os.environ.get("MCP_LIBRE_FTP_TIMEOUT", "30"))
        self.tls = _env_flag("MCP_LIBRE_FTP_TLS")
        self.max_bytes = int(
            os.environ.get("MCP_LIBRE_MAX_FILE_BYTES", str(50 * 1024 * 1024))
        )
        self.writable = tuple(
            _normalise(p)
            for p in os.environ.get("MCP_LIBRE_WRITABLE", "").split(",")
            if p.strip()
        )

    def describe(self) -> str:
        where = f"ftp://{self.host}:{self.port}"
        if self.writable:
            return f"{where} (writable: {', '.join(self.writable)})"
        return where

    # -- connection --------------------------------------------------------

    @contextlib.contextmanager
    def connect(self) -> Iterator[ftplib.FTP]:
        if not self.user or not self.password:
            raise StorageError(
                "FTP storage is selected but no credentials are configured: "
                "set MCP_LIBRE_FTP_USER and MCP_LIBRE_FTP_PASSWORD"
            )
        conn = ftplib.FTP_TLS() if self.tls else ftplib.FTP()
        try:
            conn.connect(self.host, self.port, timeout=self.timeout)
            conn.login(self.user, self.password)
            if self.tls:
                conn.prot_p()
            conn.set_pasv(True)
            # ftplib opens in ASCII mode, and a standards-strict server
            # refuses SIZE there ("550 SIZE not allowed in ASCII mode").
            # Every transfer here is binary. Listings flip the mode back, so
            # listdir() restores it -- see the note there.
            conn.voidcmd("TYPE I")
            yield conn
        finally:
            try:
                conn.quit()
            except Exception:
                with contextlib.suppress(Exception):
                    conn.close()

    # -- queries -----------------------------------------------------------

    def exists(self, conn: ftplib.FTP, path: str) -> bool:
        try:
            conn.size(path)
            return True
        except ftplib.error_perm:
            pass
        # size() fails on directories; fall back to trying to cd into it.
        here = conn.pwd()
        try:
            conn.cwd(path)
            return True
        except ftplib.error_perm:
            return False
        finally:
            with contextlib.suppress(Exception):
                conn.cwd(here)

    def listdir(self, conn: ftplib.FTP, path: str) -> list[dict]:
        """List one directory, as ``{name, type, size, modified}`` entries.

        MLSD is tried first because it is unambiguous, but it is not
        universal -- vsftpd, for one, answers "500 Unknown command" -- so
        there is a fallback that parses Unix ``ls``-style LIST output.

        Both go through ftplib's retrlines(), which switches the connection
        to ASCII and leaves it there. A later SIZE would then be refused by
        a standards-strict server, so binary mode is restored on the way out.
        """
        try:
            return [
                {
                    "name": name,
                    "type": "dir" if facts.get("type") in ("dir", "cdir", "pdir") else "file",
                    "size": int(facts.get("size", 0) or 0),
                    "modified": _mlsd_time(facts.get("modify")),
                }
                for name, facts in conn.mlsd(path)
                if name not in (".", "..")
            ]
        except (ftplib.error_perm, ftplib.error_proto):
            pass
        finally:
            with contextlib.suppress(Exception):
                conn.voidcmd("TYPE I")

        try:
            lines: list[str] = []
            conn.retrlines(f"LIST {path}", lines.append)
            entries = []
            for line in lines:
                entry = _parse_list_line(line)
                if entry and entry["name"] not in (".", ".."):
                    entries.append(entry)
            return entries
        finally:
            with contextlib.suppress(Exception):
                conn.voidcmd("TYPE I")

    def walk(self, conn: ftplib.FTP, root: str, max_depth: int = 8) -> Iterator[str]:
        """Yield every file path under ``root``, depth-first."""
        stack = [(root, 0)]
        while stack:
            current, depth = stack.pop()
            try:
                entries = self.listdir(conn, current)
            except ftplib.error_perm:
                continue
            for entry in entries:
                child = posixpath.join(current, entry["name"])
                if entry["type"] == "dir":
                    if depth < max_depth:
                        stack.append((child, depth + 1))
                else:
                    yield child

    # -- transfers ---------------------------------------------------------

    def fetch(self, conn: ftplib.FTP, remote: str, local: Path) -> None:
        try:
            size = conn.size(remote)
        except ftplib.error_perm as exc:
            raise StorageError(f"cannot read {remote}: {exc}") from exc
        if size is not None and size > self.max_bytes:
            raise StorageError(
                f"{remote} is {size} bytes, over the {self.max_bytes}-byte limit"
            )
        local.parent.mkdir(parents=True, exist_ok=True)
        with open(local, "wb") as fh:
            conn.retrbinary(f"RETR {remote}", fh.write)

    def store(self, conn: ftplib.FTP, local: Path, remote: str) -> None:
        """Upload ``local`` to ``remote``, via a temporary name.

        Writing straight to the destination leaves a truncated file behind if
        the transfer dies halfway -- and a truncated .xlsx in an outbox looks
        exactly like a finished deliverable. Upload beside it and rename into
        place, which is atomic on the server.
        """
        self.check_writable(remote)
        parent = posixpath.dirname(remote) or "/"
        self.makedirs(conn, parent)

        staged = f"{remote}.part-{os.getpid()}"
        with open(local, "rb") as fh:
            try:
                conn.storbinary(f"STOR {staged}", fh)
            except ftplib.error_perm as exc:
                raise StorageError(f"cannot write {remote}: {exc}") from exc
        try:
            conn.rename(staged, remote)
        except ftplib.error_perm as exc:
            # Some servers refuse RNTO onto an existing name. Removing the
            # partial upload is the only deletion this server ever performs:
            # it is a file we created moments ago, under a name nobody else
            # uses.
            with contextlib.suppress(Exception):
                conn.delete(staged)
            raise StorageError(f"cannot replace {remote}: {exc}") from exc

    def makedirs(self, conn: ftplib.FTP, path: str) -> None:
        if path in ("", "/"):
            return
        parts = [p for p in path.strip("/").split("/") if p]
        here = ""
        for part in parts:
            here = f"{here}/{part}"
            with contextlib.suppress(ftplib.error_perm):
                conn.mkd(here)

    # -- policy ------------------------------------------------------------

    def check_writable(self, remote: str) -> None:
        """Refuse writes outside the configured prefixes.

        This is the whole access-control story for a deployment that points
        the server at a shared file store: reads may range over everything,
        writes are confined to the directories that exist to receive them.
        """
        if not self.writable:
            return
        target = _normalise(remote)
        for prefix in self.writable:
            if target == prefix or target.startswith(prefix.rstrip("/") + "/"):
                return
        raise StorageError(
            f"{target} is outside the writable area "
            f"({', '.join(self.writable)}); nothing was written"
        )


def _normalise(path: str) -> str:
    """Absolute, normalised remote path, refusing anything that climbs out."""
    cleaned = (path or "/").strip()
    normalised = posixpath.normpath("/" + cleaned.lstrip("/"))
    if normalised == ".." or normalised.startswith("../"):
        raise StorageError(f"path escapes the document store: {path!r}")
    return normalised


def _mlsd_time(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return (
            datetime.strptime(value[:14], "%Y%m%d%H%M%S")
            .replace(tzinfo=timezone.utc)
            .isoformat()
        )
    except ValueError:
        return None


def _parse_list_line(line: str) -> dict | None:
    """Parse one Unix ``ls``-style LIST line.

    Fields: perms links owner group size Mon DD time-or-year name
    """
    parts = line.split(maxsplit=8)
    if len(parts) < 9 or not parts[0]:
        return None
    perms, name = parts[0], parts[8]
    if perms[0] == "l":
        kind = "file"
        name = name.split(" -> ", 1)[0]
    elif perms[0] == "d":
        kind = "dir"
    else:
        kind = "file"
    try:
        size = int(parts[4])
    except ValueError:
        size = 0
    return {"name": name, "type": kind, "size": size, "modified": None}


# ---------------------------------------------------------------------------
# backend selection
# ---------------------------------------------------------------------------

_BACKEND: LocalBackend | FtpBackend | None = None


def backend() -> LocalBackend | FtpBackend:
    """The configured backend, built once from the environment."""
    global _BACKEND
    if _BACKEND is None:
        kind = os.environ.get("MCP_LIBRE_STORAGE", "local").strip().lower()
        if kind in ("", "local", "file"):
            _BACKEND = LocalBackend()
        elif kind == "ftp":
            _BACKEND = FtpBackend()
        else:
            raise StorageError(
                f"unknown MCP_LIBRE_STORAGE: {kind!r} (expected 'local' or 'ftp')"
            )
    return _BACKEND


def reset_backend() -> None:
    """Forget the cached backend. For tests that change the environment."""
    global _BACKEND
    _BACKEND = None


def is_remote() -> bool:
    return backend().remote


def require_local(feature: str) -> None:
    """Refuse a tool that cannot mean anything against remote storage."""
    if is_remote():
        raise StorageError(
            f"{feature} needs a LibreOffice running on the documents' own "
            f"machine, which remote storage does not provide "
            f"(MCP_LIBRE_STORAGE={os.environ.get('MCP_LIBRE_STORAGE')})"
        )


def scratch_root() -> Path:
    configured = os.environ.get("MCP_LIBRE_SCRATCH_DIR")
    root = Path(configured) if configured else Path(tempfile.gettempdir()) / "mcp-libre"
    root.mkdir(parents=True, exist_ok=True)
    return root


def max_search_files() -> int:
    return int(os.environ.get("MCP_LIBRE_MAX_SEARCH_FILES", "25"))


# ---------------------------------------------------------------------------
# the wrapper
# ---------------------------------------------------------------------------

# Several tools call other tools -- merge_text_documents reads and then
# creates, batch_convert_documents converts in a loop. The inner call already
# holds staged local paths, so the wrapper has to step aside for it rather
# than try to fetch "/tmp/mcp-libre/.../x.odt" over FTP.
_INSIDE: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "mcp_libre_inside_backed_call", default=False
)


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value]
    return [str(value)]


def _staged_path(scratch: Path, remote: str) -> Path:
    """Mirror the remote layout under the scratch directory.

    Flattening to basenames would collide the moment a tool is handed
    /inbox/report.odt and /archive/report.odt in the same call.
    """
    return scratch / _normalise(remote).lstrip("/")


def _rewrite(value: Any, mapping: dict[str, str]) -> Any:
    """Put remote paths back into a result in place of staged ones.

    Tools report the paths they worked on, and without this a caller would be
    told about scratch directories it has no way to act on.
    """
    if isinstance(value, str):
        for local, remote in mapping.items():
            if local in value:
                value = value.replace(local, remote)
        return value
    if isinstance(value, dict):
        return {k: _rewrite(v, mapping) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        rewritten = [_rewrite(v, mapping) for v in value]
        return type(value)(rewritten) if isinstance(value, tuple) else rewritten
    model_copy = getattr(value, "model_copy", None)
    if callable(model_copy) and hasattr(value, "model_dump"):
        updates = {
            name: _rewrite(getattr(value, name), mapping)
            for name in type(value).model_fields
        }
        return model_copy(update=updates)
    return value


def backed(
    reads: Sequence[str] = (),
    writes: Sequence[str] = (),
    updates: Sequence[str] = (),
    read_dirs: Sequence[str] = (),
    write_dirs: Sequence[str] = (),
) -> Callable:
    """Run a path-taking tool against staged copies of remote documents.

    Args:
        reads: parameters naming documents to fetch before the call. May be
            a single path or a list of them.
        writes: parameters naming documents the tool produces, uploaded
            afterwards if they were created.
        updates: parameters read before and written after -- a tool that
            edits a document in place.
        read_dirs: parameters naming directories whose documents are fetched.
        write_dirs: parameters naming directories whose contents are uploaded
            afterwards.

    In local mode this returns the function unchanged.
    """

    def decorate(fn: Callable) -> Callable:
        signature = inspect.signature(fn)

        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            store = backend()
            if not store.remote or _INSIDE.get():
                return fn(*args, **kwargs)

            bound = signature.bind(*args, **kwargs)
            bound.apply_defaults()

            # Fail before touching the network if a write is out of bounds.
            for name in list(writes) + list(updates) + list(write_dirs):
                for remote in _as_list(bound.arguments.get(name)):
                    store.check_writable(remote)

            scratch = Path(tempfile.mkdtemp(dir=scratch_root(), prefix="call-"))
            mapping: dict[str, str] = {}
            uploads: list[tuple[Path, str]] = []
            dir_uploads: list[tuple[Path, str]] = []

            def stage(remote: str) -> Path:
                local = _staged_path(scratch, remote)
                mapping[str(local.resolve())] = _normalise(remote)
                return local

            try:
                with store.connect() as conn:
                    for name in list(reads) + list(updates):
                        staged = []
                        for remote in _as_list(bound.arguments.get(name)):
                            local = stage(remote)
                            store.fetch(conn, _normalise(remote), local)
                            staged.append(str(local))
                            if name in updates:
                                uploads.append((local, _normalise(remote)))
                        bound.arguments[name] = _unwrap(
                            staged, bound.arguments.get(name)
                        )

                    for name in writes:
                        staged = []
                        for remote in _as_list(bound.arguments.get(name)):
                            local = stage(remote)
                            local.parent.mkdir(parents=True, exist_ok=True)
                            staged.append(str(local))
                            uploads.append((local, _normalise(remote)))
                        bound.arguments[name] = _unwrap(
                            staged, bound.arguments.get(name)
                        )

                    for name in read_dirs:
                        remote = _normalise(str(bound.arguments.get(name)))
                        local = stage(remote)
                        local.mkdir(parents=True, exist_ok=True)
                        for found in store.walk(conn, remote):
                            if Path(found).suffix.lower() in DOCUMENT_EXTENSIONS:
                                store.fetch(conn, found, _staged_path(scratch, found))
                        bound.arguments[name] = str(local)

                    for name in write_dirs:
                        remote = _normalise(str(bound.arguments.get(name)))
                        local = stage(remote)
                        local.mkdir(parents=True, exist_ok=True)
                        bound.arguments[name] = str(local)
                        dir_uploads.append((local, remote))

                token = _INSIDE.set(True)
                try:
                    result = fn(*bound.args, **bound.kwargs)
                finally:
                    _INSIDE.reset(token)

                pending = [(l, r) for l, r in uploads if l.is_file()]
                for local_dir, remote_dir in dir_uploads:
                    for produced in sorted(local_dir.rglob("*")):
                        if produced.is_file():
                            relative = produced.relative_to(local_dir).as_posix()
                            pending.append(
                                (produced, posixpath.join(remote_dir, relative))
                            )

                if pending:
                    with store.connect() as conn:
                        for local, remote in pending:
                            store.store(conn, local, remote)

                return _rewrite(result, mapping)
            finally:
                shutil.rmtree(scratch, ignore_errors=True)

        return wrapper

    return decorate


def _unwrap(staged: list[str], original: Any) -> Any:
    """Give an argument back the shape it arrived in."""
    if isinstance(original, (list, tuple)):
        return type(original)(staged) if isinstance(original, tuple) else staged
    return staged[0] if staged else original
