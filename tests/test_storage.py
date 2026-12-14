"""Tests for the pluggable document storage layer.

The ones that exercise the FTP backend run against a real FTP server
(pyftpdlib) on localhost, so the ftplib code path, the staging, the atomic
upload and the writable clamp are all genuinely executed rather than mocked.
"""

from pathlib import Path

import pytest

import storage

# ---------------------------------------------------------------------------
# paths and policy -- no server needed
# ---------------------------------------------------------------------------

def test_normalise_makes_paths_absolute():
    assert storage._normalise("inbox/a.odt") == "/inbox/a.odt"
    assert storage._normalise("/work/./b.ods") == "/work/b.ods"
    assert storage._normalise("") == "/"


def test_normalise_clamps_traversal_into_the_store():
    """".." is resolved against the leading "/", so it cannot climb out."""
    assert storage._normalise("../../etc/passwd") == "/etc/passwd"
    assert storage._normalise("/inbox/../../../etc/passwd") == "/etc/passwd"


def test_normalise_collapses_interior_dotdot():
    assert storage._normalise("/work/sub/../a.odt") == "/work/a.odt"


def test_writable_clamp(monkeypatch):
    monkeypatch.setenv("MCP_LIBRE_STORAGE", "ftp")
    monkeypatch.setenv("MCP_LIBRE_WRITABLE", "/work,/outbox")
    storage.reset_backend()
    store = storage.backend()

    store.check_writable("/outbox/report.pdf")
    store.check_writable("/work/scratch/notes.odt")
    for forbidden in ("/archive/2024.ods", "/inbox/a.odt", "/outboxish/x.pdf"):
        with pytest.raises(storage.StorageError):
            store.check_writable(forbidden)
    storage.reset_backend()


def test_no_clamp_configured_allows_anything(monkeypatch):
    monkeypatch.setenv("MCP_LIBRE_STORAGE", "ftp")
    monkeypatch.delenv("MCP_LIBRE_WRITABLE", raising=False)
    storage.reset_backend()
    storage.backend().check_writable("/anywhere/at/all.odt")
    storage.reset_backend()


def test_staged_paths_do_not_collide(tmp_path):
    a = storage._staged_path(tmp_path, "/inbox/report.odt")
    b = storage._staged_path(tmp_path, "/archive/report.odt")
    assert a != b


def test_parse_list_line_handles_vsftpd_output():
    """vsftpd has no MLSD, so LIST output has to be parsed."""
    line = "-rw-rw-r--    1 1001     1002        12345 Dec 14 09:31 statement.csv"
    entry = storage._parse_list_line(line)
    assert entry == {
        "name": "statement.csv",
        "type": "file",
        "size": 12345,
        "modified": None,
    }

    directory = "drwxrwsr-x    2 0        1002         4096 Nov 15 20:02 inbox"
    assert storage._parse_list_line(directory)["type"] == "dir"


def test_local_backend_is_a_passthrough(monkeypatch, tmp_path):
    monkeypatch.delenv("MCP_LIBRE_STORAGE", raising=False)
    storage.reset_backend()

    @storage.backed(reads=["path"])
    def tool(path: str) -> str:
        return path

    local = str(tmp_path / "doc.odt")
    assert tool(local) == local
    storage.reset_backend()


# ---------------------------------------------------------------------------
# the wrapper, against a real FTP server
# ---------------------------------------------------------------------------

def test_read_is_staged_locally(ftp_store):
    (ftp_store / "inbox" / "note.txt").write_text("hello from the store")
    seen = {}

    @storage.backed(reads=["path"])
    def tool(path: str) -> str:
        seen["path"] = path
        seen["content"] = Path(path).read_text()
        return path

    returned = tool("/inbox/note.txt")

    assert seen["content"] == "hello from the store"
    assert seen["path"] != "/inbox/note.txt"  # it ran against a staged copy
    assert returned == "/inbox/note.txt"  # ...but the caller sees the real path


def test_write_lands_on_the_server(ftp_store):
    @storage.backed(writes=["path"])
    def tool(path: str) -> dict:
        Path(path).write_text("produced")
        return {"path": path}

    result = tool("/outbox/result.txt")

    assert (ftp_store / "outbox" / "result.txt").read_text() == "produced"
    assert result["path"] == "/outbox/result.txt"


def test_write_creates_missing_directories(ftp_store):
    @storage.backed(writes=["path"])
    def tool(path: str) -> None:
        Path(path).write_text("nested")

    tool("/work/2026-12/run-1/out.txt")
    assert (ftp_store / "work" / "2026-12" / "run-1" / "out.txt").read_text() == "nested"


def test_upload_leaves_no_partial_files(ftp_store):
    @storage.backed(writes=["path"])
    def tool(path: str) -> None:
        Path(path).write_text("x" * 4096)

    tool("/outbox/big.txt")
    leftovers = [p.name for p in (ftp_store / "outbox").iterdir() if ".part" in p.name]
    assert leftovers == []


def test_update_round_trips(ftp_store):
    (ftp_store / "work" / "doc.txt").write_text("first")

    @storage.backed(updates=["path"])
    def tool(path: str) -> None:
        p = Path(path)
        p.write_text(p.read_text() + " second")

    tool("/work/doc.txt")
    assert (ftp_store / "work" / "doc.txt").read_text() == "first second"


def test_list_valued_argument(ftp_store):
    (ftp_store / "inbox" / "a.txt").write_text("A")
    (ftp_store / "inbox" / "b.txt").write_text("B")

    @storage.backed(reads=["paths"], writes=["output"])
    def tool(paths, output: str) -> dict:
        joined = "".join(Path(p).read_text() for p in paths)
        Path(output).write_text(joined)
        return {"inputs": list(paths), "output": output}

    result = tool(["/inbox/a.txt", "/inbox/b.txt"], "/outbox/joined.txt")

    assert (ftp_store / "outbox" / "joined.txt").read_text() == "AB"
    assert result["inputs"] == ["/inbox/a.txt", "/inbox/b.txt"]


def test_directory_arguments(ftp_store):
    (ftp_store / "inbox" / "one.odt").write_bytes(b"one")
    (ftp_store / "inbox" / "two.odt").write_bytes(b"two")
    (ftp_store / "inbox" / "ignore.bin").write_bytes(b"not a document")

    @storage.backed(read_dirs=["source"], write_dirs=["target"])
    def tool(source: str, target: str) -> list:
        names = []
        for doc in sorted(Path(source).glob("*.odt")):
            (Path(target) / (doc.stem + ".txt")).write_bytes(doc.read_bytes())
            names.append(doc.name)
        return names

    tool("/inbox", "/outbox")

    assert (ftp_store / "outbox" / "one.txt").read_bytes() == b"one"
    assert (ftp_store / "outbox" / "two.txt").read_bytes() == b"two"
    assert not (ftp_store / "outbox" / "ignore.txt").exists()


def test_clamp_refuses_before_any_transfer(ftp_store, monkeypatch):
    monkeypatch.setenv("MCP_LIBRE_WRITABLE", "/work,/outbox")
    storage.reset_backend()

    called = []

    @storage.backed(writes=["path"])
    def tool(path: str) -> None:
        called.append(path)
        Path(path).write_text("should never happen")

    with pytest.raises(storage.StorageError, match="outside the writable area"):
        tool("/archive/2026.ods")

    assert called == []
    assert list((ftp_store / "archive").iterdir()) == []


def test_missing_source_is_reported_clearly(ftp_store):
    @storage.backed(reads=["path"])
    def tool(path: str) -> None:  # pragma: no cover - must not run
        raise AssertionError("tool should not have been called")

    with pytest.raises(storage.StorageError, match="cannot read /inbox/nope.odt"):
        tool("/inbox/nope.odt")


def test_oversized_file_is_refused(ftp_store, monkeypatch):
    (ftp_store / "inbox" / "big.txt").write_bytes(b"0" * 2048)
    monkeypatch.setenv("MCP_LIBRE_MAX_FILE_BYTES", "1024")
    storage.reset_backend()

    @storage.backed(reads=["path"])
    def tool(path: str) -> None:  # pragma: no cover - must not run
        raise AssertionError("tool should not have been called")

    with pytest.raises(storage.StorageError, match="over the 1024-byte limit"):
        tool("/inbox/big.txt")


def test_scratch_directory_is_cleaned_up(ftp_store, tmp_path):
    (ftp_store / "inbox" / "note.txt").write_text("x")

    @storage.backed(reads=["path"])
    def tool(path: str) -> None:
        pass

    tool("/inbox/note.txt")
    leftovers = list((tmp_path / "scratch").glob("call-*"))
    assert leftovers == []


def test_scratch_is_cleaned_up_after_a_failure(ftp_store, tmp_path):
    (ftp_store / "inbox" / "note.txt").write_text("x")

    @storage.backed(reads=["path"])
    def tool(path: str) -> None:
        raise ValueError("boom")

    with pytest.raises(ValueError):
        tool("/inbox/note.txt")
    assert list((tmp_path / "scratch").glob("call-*")) == []


def test_nested_tools_are_not_staged_twice(ftp_store):
    (ftp_store / "inbox" / "a.txt").write_text("A")

    @storage.backed(reads=["path"])
    def inner(path: str) -> str:
        return Path(path).read_text()

    @storage.backed(reads=["path"], writes=["output"])
    def outer(path: str, output: str) -> str:
        # inner receives an already-staged local path; the wrapper must step
        # aside rather than try to fetch it over FTP.
        Path(output).write_text(inner(path))
        return output

    assert outer("/inbox/a.txt", "/outbox/copy.txt") == "/outbox/copy.txt"
    assert (ftp_store / "outbox" / "copy.txt").read_text() == "A"


def test_result_rewriting_reaches_nested_structures(ftp_store):
    (ftp_store / "inbox" / "a.txt").write_text("A")

    @storage.backed(reads=["path"])
    def tool(path: str) -> dict:
        return {"file_info": {"path": path, "tags": [path]}}

    result = tool("/inbox/a.txt")
    assert result["file_info"]["path"] == "/inbox/a.txt"
    assert result["file_info"]["tags"] == ["/inbox/a.txt"]


def test_walk_finds_documents_in_subdirectories(ftp_store):
    (ftp_store / "work" / "2026").mkdir()
    (ftp_store / "work" / "2026" / "deep.odt").write_text("d")
    (ftp_store / "work" / "top.odt").write_text("t")

    store = storage.backend()
    with store.connect() as conn:
        found = sorted(store.walk(conn, "/work"))

    assert found == ["/work/2026/deep.odt", "/work/top.odt"]
