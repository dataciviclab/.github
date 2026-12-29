"""Fixture condivise: fake GCS REST server locale per i test delle action."""

from __future__ import annotations

import http.server
import json
import threading
import urllib.parse
from pathlib import Path
from typing import Any

import pytest


class FakeGCS:
    def __init__(self, root: Path, calls: list[dict[str, Any]], api_base: str) -> None:
        self.root = root
        self.calls = calls
        self.api_base = api_base


@pytest.fixture
def fake_gcs(tmp_path: Path):
    root = tmp_path / "fake-gcs"
    calls: list[dict[str, Any]] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_POST(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            if not parsed.path.startswith("/upload/storage/v1/b/"):
                self._reply(404, {"error": {"message": "not found"}})
                return
            parts = parsed.path.split("/")
            if len(parts) < 7 or parts[-1] != "o":
                self._reply(404, {"error": {"message": "not found"}})
                return
            bucket = urllib.parse.unquote(parts[5])
            query = urllib.parse.parse_qs(parsed.query)
            name = query.get("name", [""])[0]
            precondition = query.get("ifGenerationMatch", [""])[0] == "0"
            length = int(self.headers.get("Content-Length", "0") or 0)
            body = self.rfile.read(length)
            auth = self.headers.get("Authorization", "")
            calls.append(
                {
                    "bucket": bucket,
                    "name": name,
                    "precondition": precondition,
                    "auth": auth,
                    "bytes": len(body),
                    "content_type": self.headers.get("Content-Type", ""),
                }
            )
            if not name or not auth.startswith("Bearer "):
                self._reply(400, {"error": {"message": "bad request"}})
                return
            target = root / bucket / name
            if precondition and target.exists():
                self._reply(412, {"error": {"message": "Precondition Failed"}})
                return
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(body)
            self._reply(200, {"bucket": bucket, "name": name, "size": len(body)})

        def _reply(self, code: int, payload: dict[str, Any]) -> None:
            data = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    try:
        yield FakeGCS(root=root, calls=calls, api_base=f"http://127.0.0.1:{port}")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
