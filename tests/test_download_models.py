from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from scripts import download_models as dm

PAYLOAD = bytes(range(256)) * 4  # 1024 байта


class _Server:
    def __init__(self) -> None:
        self.requests: list[str | None] = []
        payload = PAYLOAD
        requests = self.requests

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                rng = self.headers.get("Range")
                requests.append(rng)
                start = 0
                if rng and rng.startswith("bytes="):
                    start = int(rng.removeprefix("bytes=").split("-")[0])
                if start >= len(payload):
                    self.send_response(416)
                    self.end_headers()
                    return
                body = payload[start:]
                self.send_response(206 if start else 200)
                if start:
                    self.send_header(
                        "Content-Range", f"bytes {start}-{len(payload) - 1}/{len(payload)}"
                    )
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/big-lama.pt"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def test_download_resume_and_idempotent(tmp_path: Path) -> None:
    srv = _Server()
    try:
        dest = tmp_path / "weights" / "big-lama.pt"
        part = dest.with_suffix(".pt.part")
        dest.parent.mkdir(parents=True)
        part.write_bytes(PAYLOAD[:300])

        out = dm.download(srv.url, dest, min_size=len(PAYLOAD))
        assert out == dest
        assert dest.read_bytes() == PAYLOAD
        assert not part.exists()
        assert srv.requests == ["bytes=300-"]

        # Повторный вызов не ходит в сеть.
        assert dm.download(srv.url, dest, min_size=len(PAYLOAD)) == dest
        assert len(srv.requests) == 1

        # --force перекачивает с нуля.
        dm.download(srv.url, dest, force=True, min_size=len(PAYLOAD))
        assert len(srv.requests) == 2
        assert srv.requests[-1] is None
    finally:
        srv.close()


def test_download_rejects_truncated_file(tmp_path: Path) -> None:
    srv = _Server()
    try:
        dest = tmp_path / "big-lama.pt"
        with pytest.raises(RuntimeError, match="меньше ожидаемого"):
            dm.download(srv.url, dest, min_size=len(PAYLOAD) + 1)
        assert not dest.exists()
        assert dest.with_suffix(".pt.part").exists()
    finally:
        srv.close()


def test_default_destination_respects_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    target = tmp_path / "custom.pt"
    monkeypatch.setenv("LAMA_WEIGHTS", str(target))
    assert dm.default_destination() == target
    monkeypatch.delenv("LAMA_WEIGHTS")
    assert dm.default_destination().name == "big-lama.pt"
