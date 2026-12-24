"""End-to-end check that the HTTP server refuses foreign Host/Origin headers.

A web page can rebind its own DNS name to 127.0.0.1 and send requests to the
local server through the user's browser. The request then carries the page's
name in Host (and usually Origin), so those headers are what the server must
check. The HTTP app is built inside the CLI entry point, so this test drives a
real server process on its own port with its own storage folder.
"""

import http.client
import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest


PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
STARTUP_TIMEOUT_SECONDS = 90

_INITIALIZE = json.dumps(
    {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "host-origin-test", "version": "0"},
        },
    }
)

# (method, path, body, status of an accepted request). /switch_project without
# a project_path and /messages/ without a session answer 400: that proves the
# request reached the handler, and it changes nothing.
ROUTES = [
    pytest.param("POST", "/mcp", _INITIALIZE, 200, id="mcp"),
    pytest.param("GET", "/sse", None, 200, id="sse-get"),
    pytest.param("POST", "/sse", _INITIALIZE, 200, id="sse-post"),
    pytest.param("POST", "/messages/", "{}", 400, id="messages"),
    pytest.param("POST", "/cleanup", None, 200, id="cleanup"),
    pytest.param("POST", "/switch_project", "{}", 400, id="switch-project"),
    pytest.param("POST", "/reload_config", None, 200, id="reload-config"),
]


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture(scope="module")
def server_port(tmp_path_factory: pytest.TempPathFactory) -> Iterator[int]:
    """Port of a real HTTP server that runs for the duration of the module."""
    tmp = tmp_path_factory.mktemp("http_host_origin")
    port = _free_port()
    env = {
        **os.environ,
        "CODE_SEARCH_STORAGE": str(tmp / "storage"),
        "MCP_PRELOAD_MODEL": "false",
        "PYTHONPATH": str(PROJECT_ROOT),
    }
    log_path = tmp / "server.log"
    with log_path.open("wb") as log:
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "mcp_server.server",
                "--transport",
                "http",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
            ],
            cwd=str(PROJECT_ROOT),
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            deadline = time.monotonic() + STARTUP_TIMEOUT_SECONDS
            while True:
                try:
                    socket.create_connection(("127.0.0.1", port), timeout=1).close()
                    break
                except OSError:
                    if process.poll() is not None or time.monotonic() > deadline:
                        output = log_path.read_text(encoding="utf-8", errors="replace")
                        pytest.fail(f"server did not start:\n{output}")
                    time.sleep(0.2)
            yield port
        finally:
            process.kill()
            process.wait(timeout=30)


def _status(
    port: int,
    method: str,
    path: str,
    body: str | None,
    *,
    host: str,
    origin: str | None = None,
) -> int:
    """Send one request with the given headers; return the response status."""
    headers = {
        "Host": host,
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    if origin is not None:
        headers["Origin"] = origin
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    try:
        connection.request(method, path, body=body, headers=headers)
        # Only the status line: GET /sse never ends its body.
        return connection.getresponse().status
    finally:
        connection.close()


@pytest.mark.parametrize(("method", "path", "body", "accepted"), ROUTES)
class TestHostOriginCheck:
    def test_foreign_host_is_refused(
        self, server_port: int, method: str, path: str, body: str | None, accepted: int
    ) -> None:
        host = f"evil.example:{server_port}"

        assert _status(server_port, method, path, body, host=host) == 421

    def test_foreign_origin_is_refused(
        self, server_port: int, method: str, path: str, body: str | None, accepted: int
    ) -> None:
        host = f"localhost:{server_port}"
        origin = "http://evil.example"

        status = _status(server_port, method, path, body, host=host, origin=origin)

        assert status == 403

    def test_loopback_without_origin_is_accepted(
        self, server_port: int, method: str, path: str, body: str | None, accepted: int
    ) -> None:
        host = f"localhost:{server_port}"

        assert _status(server_port, method, path, body, host=host) == accepted

    def test_loopback_origin_is_accepted(
        self, server_port: int, method: str, path: str, body: str | None, accepted: int
    ) -> None:
        host = f"127.0.0.1:{server_port}"
        origin = "http://localhost:3000"

        status = _status(server_port, method, path, body, host=host, origin=origin)

        assert status == accepted
