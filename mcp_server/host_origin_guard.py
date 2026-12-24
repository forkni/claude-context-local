"""Host and Origin header check for the HTTP server (DNS rebinding protection).

The server listens on loopback and has no authentication. A web page can point
its own DNS name at 127.0.0.1 and then reach the server through the user's
browser. Such a request carries the page's name in ``Host`` and, for most
requests, in ``Origin``, so both headers must name this server.

The MCP SDK has the same check (``mcp.server.transport_security``), but it
covers only the SDK transports. This guard wraps the whole ASGI app, so the
plain routes (/cleanup, /switch_project, /reload_config) are covered too.
"""

import ipaddress
import logging
import re

from starlette.datastructures import Headers
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send


logger = logging.getLogger(__name__)

LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

# "name", "name:port", "[v6]" or "[v6]:port", and nothing else.
_AUTHORITY = re.compile(
    r"(?:\[(?P<v6>[0-9a-f:.]+)\]|(?P<name>[a-z0-9._-]+))(?::[0-9]+)?",
    re.IGNORECASE | re.ASCII,
)


def _normalize_host(host: str) -> str:
    """Return one spelling per host: lower case, canonical IP address."""
    host = host.strip("[]").lower()
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        return host


def _is_wildcard(host: str) -> bool:
    """True for a bind address that means "every interface"."""
    return _normalize_host(host) in ("", "0.0.0.0", "::")


def _authority_host(authority: str) -> str | None:
    """Host part of a ``host[:port]`` value, or None if it is malformed."""
    match = _AUTHORITY.fullmatch(authority)
    if match is None:
        return None
    return _normalize_host(match["v6"] or match["name"])


def _origin_host(origin: str) -> str | None:
    """Host part of an http(s) Origin, or None (also for the "null" origin)."""
    scheme, separator, authority = origin.partition("://")
    if not separator or scheme.lower() not in ("http", "https"):
        return None
    return _authority_host(authority)


class HostOriginGuard:
    """ASGI wrapper that refuses HTTP requests with a foreign Host or Origin.

    Loopback names and ``bind_host`` are allowed, on any port. A request
    without ``Origin`` passes, because only browsers send that header. The
    status codes are those of the MCP SDK: 421 for Host, 403 for Origin.
    """

    def __init__(self, app: ASGIApp, bind_host: str) -> None:
        self.app = app
        self.allowed_hosts = set(LOOPBACK_HOSTS)
        if _is_wildcard(bind_host):
            logger.warning(
                f"--host {bind_host} listens on every interface, but only requests "
                "to localhost are accepted. To serve other machines, set --host to "
                "the address or name that they use."
            )
        else:
            self.allowed_hosts.add(_normalize_host(bind_host))

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            refusal = self._refusal(Headers(scope=scope))
            if refusal is not None:
                await refusal(scope, receive, send)
                return
        await self.app(scope, receive, send)

    def _refusal(self, headers: Headers) -> PlainTextResponse | None:
        """Response that refuses the request, or None when it may pass."""
        hosts = headers.getlist("host")
        if len(hosts) != 1 or _authority_host(hosts[0]) not in self.allowed_hosts:
            logger.warning(f"[HTTP GUARD] Refused request: Host {hosts!r}")
            return PlainTextResponse("Invalid Host header", status_code=421)

        origins = headers.getlist("origin")
        if any(_origin_host(origin) not in self.allowed_hosts for origin in origins):
            logger.warning(f"[HTTP GUARD] Refused request: Origin {origins!r}")
            return PlainTextResponse("Invalid Origin header", status_code=403)

        return None
