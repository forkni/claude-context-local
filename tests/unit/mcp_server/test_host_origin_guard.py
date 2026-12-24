"""Unit tests for the Host/Origin check of the HTTP server.

tests/fast_integration/test_http_host_origin.py drives the same check through a
real server process, on every route.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest

from mcp_server.host_origin_guard import HostOriginGuard


PASSED = 200


async def _ok_app(scope: Any, receive: Any, send: Any) -> None:
    await send({"type": "http.response.start", "status": PASSED, "headers": []})
    await send({"type": "http.response.body", "body": b""})


def _status(headers: list[tuple[str, str]], bind_host: str = "localhost") -> int:
    """Status that a request with these headers gets from a guarded app."""
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Any) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/",
        "headers": [(k.encode("latin-1"), v.encode("latin-1")) for k, v in headers],
    }
    asyncio.run(HostOriginGuard(_ok_app, bind_host)(scope, receive, send))
    return sent[0]["status"]


class TestHostHeader:
    @pytest.mark.parametrize(
        "host",
        ["localhost", "localhost:8765", "LOCALHOST:1", "127.0.0.1:8766", "[::1]:8765"],
        ids=repr,
    )
    def test_loopback_host_passes_on_any_port(self, host: str) -> None:
        assert _status([("host", host)]) == PASSED

    @pytest.mark.parametrize(
        "host",
        [
            "evil.example",
            "evil.example:8765",
            "localhost.evil.example:8765",
            "127.0.0.1.evil.example",
            "localhost:8765@evil.example",
            "localhost:port",
            "192.168.1.20:8765",
            "",
        ],
        ids=repr,
    )
    def test_foreign_or_malformed_host_is_refused(self, host: str) -> None:
        assert _status([("host", host)]) == 421

    def test_missing_host_is_refused(self) -> None:
        assert _status([]) == 421

    def test_second_host_header_is_refused(self) -> None:
        assert _status([("host", "localhost"), ("host", "evil.example")]) == 421


class TestOriginHeader:
    @pytest.mark.parametrize(
        "origin",
        ["http://localhost:3000", "https://127.0.0.1", "http://[::1]:8765"],
        ids=repr,
    )
    def test_loopback_origin_passes(self, origin: str) -> None:
        assert _status([("host", "localhost"), ("origin", origin)]) == PASSED

    @pytest.mark.parametrize(
        "origin",
        [
            "http://evil.example",
            "http://localhost.evil.example",
            "http://localhost@evil.example",
            "chrome-extension://localhost",
            "localhost",
            "null",
            "",
        ],
        ids=repr,
    )
    def test_foreign_or_opaque_origin_is_refused(self, origin: str) -> None:
        assert _status([("host", "localhost"), ("origin", origin)]) == 403


class TestBindHost:
    @pytest.mark.parametrize(
        ("bind_host", "host"),
        [
            pytest.param("192.168.1.20", "192.168.1.20:8765", id="ipv4"),
            pytest.param("DevBox.lan", "devbox.lan:8765", id="name"),
            pytest.param("fd00:0::20", "[fd00::20]:8765", id="ipv6"),
        ],
    )
    def test_bind_host_passes_as_host_and_origin(
        self, bind_host: str, host: str
    ) -> None:
        headers = [("host", host), ("origin", f"http://{host}")]

        assert _status(headers, bind_host) == PASSED

    def test_loopback_still_passes_with_another_bind_host(self) -> None:
        assert _status([("host", "localhost:8765")], "192.168.1.20") == PASSED

    @pytest.mark.parametrize("bind_host", ["0.0.0.0", "::", ""], ids=repr)
    def test_wildcard_bind_allows_only_loopback_and_warns(
        self, bind_host: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING, logger="mcp_server.host_origin_guard"):
            assert _status([("host", "localhost:8765")], bind_host) == PASSED
            assert _status([("host", "192.168.1.20:8765")], bind_host) == 421
        assert "listens on every interface" in caplog.text


def test_lifespan_reaches_the_app() -> None:
    seen: list[str] = []

    async def app(scope: Any, receive: Any, send: Any) -> None:
        seen.append(scope["type"])

    async def unused(*_: Any) -> Any:
        raise AssertionError("the guard must not use the channel")

    asyncio.run(HostOriginGuard(app, "localhost")({"type": "lifespan"}, unused, unused))

    assert seen == ["lifespan"]
