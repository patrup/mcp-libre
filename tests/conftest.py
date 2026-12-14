"""Shared fixtures: a real FTP server over a temporary document store."""

import shutil
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import storage  # noqa: E402

pytest.importorskip("pyftpdlib")
from pyftpdlib.authorizers import DummyAuthorizer  # noqa: E402
from pyftpdlib.handlers import FTPHandler  # noqa: E402
from pyftpdlib.servers import FTPServer  # noqa: E402

HAS_LIBREOFFICE = any(
    shutil.which(name) for name in ("libreoffice", "soffice", "loffice")
)
needs_libreoffice = pytest.mark.skipif(
    not HAS_LIBREOFFICE, reason="LibreOffice is not installed"
)

USER, PASSWORD = "tester", "s3cret"


@pytest.fixture
def ftp_store(tmp_path, monkeypatch):
    """An FTP server over a temporary directory, with the usual store layout.

    Yields the local path the server serves, so a test can assert on what
    actually landed on disk at the far end.
    """
    root = tmp_path / "store"
    for name in ("inbox", "work", "outbox", "archive"):
        (root / name).mkdir(parents=True)

    authorizer = DummyAuthorizer()
    authorizer.add_user(USER, PASSWORD, str(root), perm="elradfmwMT")
    handler = FTPHandler
    handler.authorizer = authorizer
    server = FTPServer(("127.0.0.1", 0), handler)
    host, port = server.address

    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    monkeypatch.setenv("MCP_LIBRE_STORAGE", "ftp")
    monkeypatch.setenv("MCP_LIBRE_FTP_HOST", host)
    monkeypatch.setenv("MCP_LIBRE_FTP_PORT", str(port))
    monkeypatch.setenv("MCP_LIBRE_FTP_USER", USER)
    monkeypatch.setenv("MCP_LIBRE_FTP_PASSWORD", PASSWORD)
    monkeypatch.setenv("MCP_LIBRE_SCRATCH_DIR", str(tmp_path / "scratch"))
    storage.reset_backend()

    try:
        yield root
    finally:
        server.close_all()
        thread.join(timeout=5)
        storage.reset_backend()
