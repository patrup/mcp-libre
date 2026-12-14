"""End-to-end tests: the real MCP tools, real LibreOffice, documents on FTP.

These are the ones that prove the thing works. A document is put on the FTP
server, a tool is called with its remote path, and the assertion is made
against what landed back on the server -- no staging path is involved in
either end of the test.
"""

import shutil

import pytest

import libremcp
import storage

needs_libreoffice = pytest.mark.skipif(
    not any(shutil.which(n) for n in ("libreoffice", "soffice", "loffice")),
    reason="LibreOffice is not installed",
)


@needs_libreoffice
def test_create_document_lands_on_the_server(ftp_store):
    info = libremcp.create_document("/outbox/report.odt", "writer", "Quarterly numbers.")

    assert (ftp_store / "outbox" / "report.odt").is_file()
    # The caller is told the remote path, not the scratch copy it ran on.
    assert info.path == "/outbox/report.odt"
    assert info.filename == "report.odt"


@needs_libreoffice
def test_read_document_text_from_the_server(ftp_store):
    libremcp.create_document("/work/note.odt", "writer", "Hello from the store.")

    content = libremcp.read_document_text("/work/note.odt")

    assert "Hello from the store." in content.content
    assert content.word_count == 4


@needs_libreoffice
def test_convert_document_across_directories(ftp_store):
    libremcp.create_document("/work/source.odt", "writer", "Convert me.")

    result = libremcp.convert_document("/work/source.odt", "/outbox/source.pdf", "pdf")

    assert result.success, result.error_message
    produced = ftp_store / "outbox" / "source.pdf"
    assert produced.is_file()
    assert produced.read_bytes().startswith(b"%PDF")
    assert result.source_path == "/work/source.odt"
    assert result.target_path == "/outbox/source.pdf"


@needs_libreoffice
def test_edit_in_place_round_trips(ftp_store):
    libremcp.create_document("/work/draft.odt", "writer", "First line.")

    libremcp.insert_text_at_position("/work/draft.odt", "Second line.", "end")

    assert "Second line." in libremcp.read_document_text("/work/draft.odt").content


@needs_libreoffice
def test_merge_documents_from_several_directories(ftp_store):
    libremcp.create_document("/inbox/a.odt", "writer", "Alpha content.")
    libremcp.create_document("/work/b.odt", "writer", "Bravo content.")

    libremcp.merge_text_documents(
        ["/inbox/a.odt", "/work/b.odt"], "/outbox/merged.odt"
    )

    merged = libremcp.read_document_text("/outbox/merged.odt").content
    assert "Alpha content." in merged
    assert "Bravo content." in merged
    assert (ftp_store / "outbox" / "merged.odt").is_file()


@needs_libreoffice
def test_batch_convert_a_whole_directory(ftp_store):
    libremcp.create_document("/inbox/one.odt", "writer", "One.")
    libremcp.create_document("/inbox/two.odt", "writer", "Two.")

    results = libremcp.batch_convert_documents("/inbox", "/outbox", "pdf")

    assert len(results) == 2
    assert all(r.success for r in results), [r.error_message for r in results]
    assert (ftp_store / "outbox" / "one.pdf").is_file()
    assert (ftp_store / "outbox" / "two.pdf").is_file()


@needs_libreoffice
def test_statistics_report_the_remote_path(ftp_store):
    libremcp.create_document("/work/stats.odt", "writer", "One two three four five.")

    stats = libremcp.get_document_statistics("/work/stats.odt")

    assert stats["file_info"]["path"] == "/work/stats.odt"
    assert stats["content_stats"]["word_count"] >= 5


@needs_libreoffice
def test_writable_clamp_stops_a_real_conversion(ftp_store, monkeypatch):
    libremcp.create_document("/work/source.odt", "writer", "Not for the archive.")
    monkeypatch.setenv("MCP_LIBRE_WRITABLE", "/work,/outbox")
    storage.reset_backend()

    with pytest.raises(storage.StorageError, match="outside the writable area"):
        libremcp.convert_document("/work/source.odt", "/archive/source.pdf", "pdf")

    assert list((ftp_store / "archive").iterdir()) == []


def test_search_requires_a_directory_when_remote(ftp_store):
    with pytest.raises(ValueError, match="search_path is required"):
        libremcp.search_documents("anything")


@needs_libreoffice
def test_search_a_remote_directory(ftp_store):
    libremcp.create_document("/work/hit.odt", "writer", "contains the needle here")
    libremcp.create_document("/work/miss.odt", "writer", "nothing of interest")

    results = libremcp.search_documents("needle", "/work")

    paths = [r["path"] for r in results]
    assert "/work/hit.odt" in paths
    assert "/work/miss.odt" not in paths


def test_search_reports_when_it_stops_early(ftp_store, monkeypatch):
    for i in range(4):
        (ftp_store / "work" / f"doc{i}.txt").write_text("needle")
    monkeypatch.setenv("MCP_LIBRE_MAX_SEARCH_FILES", "2")
    storage.reset_backend()

    results = libremcp.search_documents("needle", "/work")

    assert any(r.get("truncated") for r in results)


def test_listing_documents_walks_the_remote_store(ftp_store):
    (ftp_store / "inbox" / "a.odt").write_text("a")
    (ftp_store / "work" / "nested").mkdir()
    (ftp_store / "work" / "nested" / "b.xlsx").write_text("b")
    (ftp_store / "work" / "notes.md").write_text("not a document")

    found = libremcp.list_documents()

    assert found == ["/inbox/a.odt", "/work/nested/b.xlsx"]


@pytest.mark.parametrize(
    "tool",
    [
        "open_document_in_libreoffice",
        "refresh_document_in_libreoffice",
        "watch_document_changes",
        "create_live_editing_session",
    ],
)
def test_gui_tools_say_why_they_cannot_run(ftp_store, tool):
    with pytest.raises(storage.StorageError, match="documents' own"):
        getattr(libremcp, tool)("/work/anything.odt")


def test_unknown_backend_is_rejected(monkeypatch):
    monkeypatch.setenv("MCP_LIBRE_STORAGE", "s3")
    storage.reset_backend()
    with pytest.raises(storage.StorageError, match="unknown MCP_LIBRE_STORAGE"):
        storage.backend()
    storage.reset_backend()
