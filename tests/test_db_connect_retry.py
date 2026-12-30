"""One dropped connection must not fail a scheduled run (30 Dec 2026: reset while connecting to the database).

Only opening the connection is retried. A request that was already sent is not: it may have written something.
"""
import socket
import struct
import threading

import pytest

from aml_detection.repo import PostgrestRepo as JobRepo
from aml_detection.repo import RepoError as JobError
from api.aml_service.repo import PostgrestRepo as ApiRepo
from api.aml_service.repo import RepoError as ApiError

REPOS = [(JobRepo, JobError), (ApiRepo, ApiError)]


@pytest.mark.parametrize("repo_cls, error", REPOS)
def test_a_failed_connection_is_tried_again(repo_cls, error, monkeypatch):
    import httpcore

    real, calls = httpcore.SyncBackend.connect_tcp, []

    def flaky(self, *args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise httpcore.ConnectError("[Errno 104] Connection reset by peer")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", flaky)
    with socket.create_server(("127.0.0.1", 0)) as server:
        def answer():
            conn, _ = server.accept()
            with conn:
                request = b""
                while not request.endswith(b"{}"):  # headers and body can arrive separately
                    request += conn.recv(65536)
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n42")

        thread = threading.Thread(target=answer, daemon=True)
        thread.start()
        assert repo_cls(f"http://127.0.0.1:{server.getsockname()[1]}", "svc").call("aml_db_now", {}) == 42
        thread.join(5)
    assert len(calls) == 2


@pytest.mark.parametrize("repo_cls, error", REPOS)
def test_a_request_that_was_sent_is_not_repeated(repo_cls, error):
    seen = []
    with socket.create_server(("127.0.0.1", 0)) as server:
        server.settimeout(3)

        def reset_after_reading():
            while True:
                try:
                    conn, _ = server.accept()
                except OSError:
                    return
                seen.append(conn.recv(65536))
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("hh" if socket.os.name == "nt" else "ii", 1, 0))
                conn.close()

        thread = threading.Thread(target=reset_after_reading, daemon=True)
        thread.start()
        with pytest.raises(error) as exc:
            repo_cls(f"http://127.0.0.1:{server.getsockname()[1]}", "svc").call("aml_db_now", {})
        thread.join(5)
    assert exc.value.status == 503 and len(seen) == 1
