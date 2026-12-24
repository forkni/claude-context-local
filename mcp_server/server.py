"""Low-level MCP server for Claude Code integration.

Built directly on the official MCP SDK's low-level `Server` (not FastMCP) for:
- Explicit lifecycle management
- Predictable state initialization
- Better production reliability

Handlers are registered via SDK v2's constructor-kwarg pattern
(`Server(..., on_call_tool=handle_call_tool, ...)`) rather than v1's
`@server.call_tool()` decorators - see ADR-0017.
"""

import argparse
import asyncio
import contextlib
import hashlib
import json
import logging
import logging.handlers
import os
import platform
import socket
import sys
import time
from collections.abc import AsyncGenerator
from datetime import datetime
from pathlib import Path
from typing import Any, get_args


_MAX_NATIVE_THREADS = 8


def _limit_native_threads() -> None:
    """Cap the OpenMP/OpenBLAS thread pools, unless the user set a size.

    numpy, scipy and faiss each commit a work buffer (about 125 MB) per thread
    and never release it. With one thread per CPU, a 28-CPU machine committed
    over 6 GB of buffers that stay outside RAM but count against the Windows
    commit limit. Eight threads are as fast for the flat FAISS search.

    The libraries read the variable once, when they load, so this must run
    before the first import that pulls in numpy, faiss or torch. Child
    processes inherit the value.
    """
    if os.environ.get("OMP_NUM_THREADS"):
        return
    os.environ["OMP_NUM_THREADS"] = str(
        min(_MAX_NATIVE_THREADS, os.cpu_count() or _MAX_NATIVE_THREADS)
    )


_limit_native_threads()

import anyio  # noqa: E402


# Add project root to path
sys.path.insert(0, str(Path(__file__).parent.parent))
PROJECT_ROOT = Path(__file__).parent.parent.resolve()

# Official MCP SDK imports
from mcp.server import ServerRequestContext  # noqa: E402
from mcp.server.lowlevel import Server  # noqa: E402
from mcp.server.subscriptions import (  # noqa: E402
    InMemorySubscriptionBus,
    ListenHandler,
)
from mcp.shared.exceptions import MCPError  # noqa: E402
from mcp.types import (  # noqa: E402
    INVALID_PARAMS,
    CallToolRequestParams,
    CallToolResult,
    GetPromptRequestParams,
    GetPromptResult,
    ListPromptsResult,
    ListResourcesResult,
    ListToolsResult,
    PaginatedRequestParams,
    Prompt,
    PromptMessage,
    ReadResourceRequestParams,
    ReadResourceResult,
    Resource,
    TextContent,
    TextResourceContents,
)

# Project imports
from mcp_server.model_pool_manager import (  # noqa: E402
    get_embedder,
)

# Output formatting
from mcp_server.output_formatter import format_response  # noqa: E402
from mcp_server.tools import responses  # noqa: E402
from utils.console_colors import ColorFormatter  # noqa: E402


# Configure logging - dual-handler: console (colored) + rotating file (plain)
debug_mode = os.getenv("MCP_DEBUG", "").lower() in ("1", "true", "yes")
log_level = logging.DEBUG if debug_mode else logging.INFO
console_format = (
    "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
    if debug_mode
    else "%(asctime)s - %(message)s"
)
file_format = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"

_log_dir = PROJECT_ROOT / "logs"
_log_path = _log_dir / "mcp_server.log"
_SESSION_START = datetime.now().strftime("%m%d%y%H%M%S")


def _enable_windows_ansi() -> None:
    """Enable ANSI Virtual Terminal Processing on Windows CMD."""
    if platform.system() != "Windows":
        return
    try:
        import ctypes

        # STD_OUTPUT_HANDLE=-11, STD_ERROR_HANDLE=-12; ENABLE_VIRTUAL_TERMINAL_PROCESSING=0x0004
        kernel32 = ctypes.windll.kernel32
        for std_handle in (-11, -12):
            handle = kernel32.GetStdHandle(std_handle)
            mode = ctypes.c_ulong(0)
            if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                kernel32.SetConsoleMode(handle, mode.value | 0x0004)
    except Exception:  # noqa: BLE001 - cosmetic: best-effort ANSI console support
        pass


class _SafeRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """RotatingFileHandler that tolerates Windows file locks during rollover.

    Windows keeps an exclusive lock on an open file, so both halves of
    rollover -- the rename in ``rotate()`` and the reopen in ``doRollover()``
    -- can raise ``OSError`` while another process (or this one, mid-
    ``emit``) still holds the handle. A prior version only guarded the
    rename: on a failed rename it left ``self.stream = None`` forever (the
    reopen was gated on ``if not self.delay``, which is never true here), so
    the very next ``emit()`` raised the same error again -- every record for
    the rest of the process, printing a full traceback to stderr on each one
    (load-bearing output under ``--transport stdio``).

    The ``_rollover_failed`` latch is deliberately permanent for the process
    lifetime, not cleared on the next successful ``emit()``: a transient lock
    (e.g. an antivirus scan) disables rotation for the rest of the run and
    the base file grows past ``maxBytes``. That is the accepted trade against
    printing a traceback to stderr on every subsequent record.

    ``utils/progress.py``'s ``configure_child_logging`` documents the same
    Windows file-lock hazard from the other side and answers it differently:
    avoidance (child processes log to stderr and never touch the shared
    file) rather than tolerance. This handler only covers the single-process
    case -- another process, or thread, holding the file open (an editor, a
    `tail`, an antivirus scan) -- not multiple processes rotating it.

    Backup files are named ``mcp_server_<mmddyyhhmmss>_<n>.log``: the
    timestamp is fixed at session start, ``<n>`` is a per-instance rollover
    counter. A fixed, counter-less name (the prior scheme) collided with
    itself on a second rollover in one session -- ``os.rename`` raised
    ``FileExistsError``, suppressed, so the base file could never rotate
    again for the rest of that session.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._rollover_failed = False
        self._rollover_count = 0

    def rotate(self, source: str, dest: str) -> None:
        try:
            super().rotate(source, dest)
        except OSError:
            self._rollover_failed = True

    def shouldRollover(self, record: logging.LogRecord) -> bool:  # noqa: N802
        if self._rollover_failed:
            return False
        return bool(super().shouldRollover(record))

    def doRollover(self) -> None:  # noqa: N802
        if self.stream:
            self.stream.close()
            self.stream = None  # pyrefly: ignore [bad-assignment]  # stdlib sets stream=None during rollover; typeshed stub is non-optional
        self._rollover_count += 1
        stem = Path(self.baseFilename).stem  # "mcp_server"
        dfn = str(
            Path(self.baseFilename).parent
            / f"{stem}_{_SESSION_START}_{self._rollover_count}.log"
        )
        self.rotate(self.baseFilename, dfn)  # sets _rollover_failed on failure
        with contextlib.suppress(OSError):
            self.stream = self._open()
        if not self._rollover_failed:
            self._prune_backups()

    def _prune_backups(self) -> None:
        """Honor backupCount by deleting the oldest backups beyond the
        configured count. The stdlib's own pruning
        (BaseRotatingHandler.getFilesToDelete) is keyed to its numeric-suffix
        naming convention and never runs here, since doRollover is fully
        overridden with a different naming scheme above."""
        if self.backupCount <= 0:
            return
        stem = Path(self.baseFilename).stem
        parent = Path(self.baseFilename).parent
        backups = sorted(
            (p for p in parent.glob(f"{stem}_*.log") if p != Path(self.baseFilename)),
            key=lambda p: p.stat().st_mtime,
        )
        excess = len(backups) - self.backupCount
        for old in backups[:excess]:
            with contextlib.suppress(OSError):
                old.unlink()

    def handleError(self, record: logging.LogRecord) -> None:  # noqa: N802
        exc_type = sys.exc_info()[0]
        if exc_type is not None and issubclass(exc_type, OSError):
            return
        super().handleError(record)


class _CurrentStderrHandler(logging.StreamHandler):
    """A ``StreamHandler`` that writes to ``sys.stderr`` as it is at emit time.

    A plain ``StreamHandler()`` keeps the stream it saw when it was made, so
    while a rich spinner draws (``utils.console.phase_spinner``) log lines
    would bypass rich's ``sys.stderr`` redirect and break the spinner line.
    Looking the stream up per write lets rich print each line above it.
    """

    def __init__(self) -> None:
        super().__init__(sys.stderr)

    @property  # type: ignore[override]
    def stream(self) -> Any:
        return sys.stderr

    @stream.setter
    def stream(self, value: Any) -> None:
        """Ignored: the stream is always the current ``sys.stderr``."""


def _configure_logging() -> None:
    """Configure root-logger handlers exactly once regardless of how many times this
    module body executes (guards against the -m double-import trap)."""
    root = logging.getLogger()
    if getattr(root, "_code_search_logging_configured", False):
        return

    _enable_windows_ansi()

    console_handler = _CurrentStderrHandler()
    console_handler.setLevel(log_level)
    console_handler.setFormatter(ColorFormatter(console_format, datefmt="%H:%M:%S"))

    _log_dir.mkdir(parents=True, exist_ok=True)
    file_handler = _SafeRotatingFileHandler(
        _log_path, maxBytes=5_000_000, backupCount=3, encoding="utf-8", delay=True
    )
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(logging.Formatter(file_format, datefmt="%H:%M:%S"))

    root.setLevel(logging.DEBUG)
    root.addHandler(console_handler)
    root.addHandler(file_handler)
    root._code_search_logging_configured = True  # type: ignore[attr-defined]
    # Suppress per-attempt DEBUG spam from the filelock library (bge-m3 blob
    # locks generate hundreds of lines per cold load; WARNING+ is sufficient).
    logging.getLogger("filelock").setLevel(logging.WARNING)
    # Suppress empty TorchDynamo frame-trace dumps that land on every reindex
    # (#reindex-log-audit-2026-07-30); tests/conftest.py silences this for the
    # test session, this is the production counterpart.
    logging.getLogger("torch._dynamo").setLevel(logging.WARNING)
    # The Windows faiss-cpu wheel ships only the generic build, so faiss.loader logs
    # "Could not load library with AVX2 support" at INFO and falls back -- expected.
    logging.getLogger("faiss.loader").setLevel(logging.WARNING)


_configure_logging()

logger = logging.getLogger(__name__)
logger.info("File logging -> %s", _log_path)

if debug_mode:
    logging.getLogger("mcp").setLevel(logging.DEBUG)
else:
    logging.getLogger("mcp").setLevel(logging.WARNING)
    logging.getLogger("asyncio").setLevel(logging.WARNING)

# Known-benign uvicorn.error messages, filtered out in app_lifespan (HTTP transport only).
_BENIGN_UVICORN_ERROR_SUBSTRINGS = (
    "Unexpected ASGI message",  # secondary error after a client BrokenResourceError
    "ASGI callable returned without completing response",  # standalone SSE stream
    # cancelled mid-flight when uvicorn shuts down (Ctrl+C) - cosmetic, not a bug.
)


def _drop_benign_uvicorn_errors(record: logging.LogRecord) -> bool:
    """uvicorn.error filter: drop known-benign shutdown/disconnect noise.

    Both messages are cosmetic: 'Unexpected ASGI message' follows a client
    BrokenResourceError, and 'ASGI callable returned without completing response'
    fires when a long-lived standalone SSE stream is cancelled at server shutdown.
    """
    msg = record.getMessage()
    return not any(s in msg for s in _BENIGN_UVICORN_ERROR_SUBSTRINGS)


def _find_port_conflict(host: str, port: int) -> str | None:
    """Return a description of what's blocking (host, port), or None if free.

    Probes every address `host` resolves to (e.g. "localhost" resolves to both
    "::1" and "127.0.0.1" on this machine), matching what asyncio's
    create_server() binds. Deliberately does NOT set SO_REUSEADDR on the probe
    socket: on Windows that option lets a bind succeed against an
    already-listening socket, which would mask the very conflict this function
    exists to detect.
    """
    try:
        addrinfos = socket.getaddrinfo(
            host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP
        )
    except socket.gaierror as exc:
        return f"host {host!r} could not be resolved: {exc}"

    for family, socktype, proto, _canonname, sockaddr in addrinfos:
        probe = socket.socket(family, socktype, proto)
        try:
            probe.bind(sockaddr)
        except OSError as exc:
            return f"{sockaddr[0]}:{sockaddr[1]} is already in use ({exc})"
        finally:
            probe.close()
    return None


def _describe_port_owner(port: int) -> str:
    """Best-effort description of the process listening on `port`.

    Uses psutil (already a direct dependency) when available, matching the
    established idiom in chunking/relationships/lsp_call_graph.py
    (_kill_process_tree) and mcp_server/tools/status_handlers.py: import
    inside the function, catch the specific psutil exceptions, and fall back
    to a manual-lookup hint rather than raising.
    """
    try:
        import psutil

        for conn in psutil.net_connections(kind="tcp"):
            if (
                conn.laddr
                and conn.laddr.port == port
                and conn.status == psutil.CONN_LISTEN
                and conn.pid
            ):
                try:
                    proc = psutil.Process(conn.pid)
                    return f"PID {conn.pid} ({proc.name()})"
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    return f"PID {conn.pid} (name unavailable)"
    except Exception as exc:  # noqa: BLE001 - best-effort diagnostic, never block on it
        logger.debug(f"Could not identify port owner via psutil: {exc}")

    if platform.system() == "Windows":
        return f"an unknown process (run: netstat -ano | findstr :{port})"
    return f"an unknown process (run: lsof -i :{port})"


# Multi-model pool configuration imported from search.config


# ============================================================================
# HELPER FUNCTIONS - Now imported from dedicated modules
# ============================================================================

# Import resource management functions from resource_manager.py
from mcp_server.resource_manager import (  # noqa: E402, F401 - Re-exported for backward compatibility
    _cleanup_previous_resources,
    close_project_resources,
    initialize_server_state,
)

# Import search factory functions from search_factory.py
from mcp_server.search_factory import (  # noqa: E402, F401 - Re-exported for backward compatibility
    get_index_manager,
    get_searcher,
)


# ============================================================================
# Explicit lifecycle management
# ============================================================================
# Server instance will be created without custom lifespan
# Global state initialization happens in Starlette app_lifespan below


def _get_server_version() -> str:
    """Resolve the project version for the MCP `initialize` response.

    Without an explicit version, mcp.server.lowlevel.Server falls back to the
    MCP SDK's own package version (see create_initialization_options()), which
    misrepresents this server's version to clients. Read the installed
    distribution's version (kept in sync with pyproject.toml [project.version]
    by the build backend); fall back to a literal if the package metadata is
    unavailable (e.g. running from a source checkout without an editable install).
    """
    from importlib.metadata import PackageNotFoundError
    from importlib.metadata import version as _pkg_version

    try:
        return _pkg_version("claude-context-local")
    except PackageNotFoundError:
        return "0.26.0"


# Import tool specs
from mcp_server.tool_specs import build_tool_list  # noqa: E402


# ============================================================================
# SERVER HANDLERS
# ============================================================================
#
# SDK v2 handlers take a uniform (ctx, params) signature and are wired into
# the server via constructor kwargs below (v1 used @server.*() decorators).
# `ctx: ServerRequestContext` is unused by every handler here - none of them
# need session/lifespan state beyond the module-level globals already
# managed by resource_manager.py / search_factory.py - but the SDK dispatches
# positionally, so it must still be accepted.


async def handle_list_tools(
    ctx: ServerRequestContext, params: PaginatedRequestParams | None
) -> ListToolsResult:
    """List all available tools."""
    tools = build_tool_list()
    logger.debug(f"Listing {len(tools)} tools")
    return ListToolsResult(tools=tools)


def _hash_arguments(arguments: dict[str, Any] | None) -> str:
    """Stable one-way digest of a tool call's arguments, for log correlation.

    Hashes key+value pairs (not just keys) so repeated/identical calls can be
    matched across log lines - but the digest is one-way, so raw argument
    values are never written to logs or error responses (see the keys-only
    echo in the `except Exception` branch of handle_call_tool, #62).
    """
    try:
        canonical = json.dumps(arguments or {}, sort_keys=True, default=str)
    except (TypeError, ValueError):
        canonical = str(arguments)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]


def _is_carved_out_error_shape(result: dict[str, Any]) -> bool:
    """True if *result* carries a top-level ``"error"`` key that must NOT
    translate to ``CallToolResult(is_error=True)`` (D5).

    Two carve-outs, both cases where the *tool call itself* succeeded even
    though its payload happens to include an ``"error"`` key -- discriminated
    by the sibling ``"status"`` key, which no genuine error envelope sets
    (``responses.error()`` never adds a ``status=`` context field today):

    - Async-job status polls (``get_index_status(job_id=...)`` ->
      ``Job.to_status_dict()``, job_registry.py:52-53): when the polled job
      failed, the status dict carries ``"status": "error"`` alongside
      ``"error": <message>`` -- but polling succeeded; it's reporting that
      the *job* failed, not that this call did.
    - ``responses.client_disconnected()`` (responses.py:67-69), shaped
      ``{"error": "Client disconnected", "status": "cancelled"}`` -- mirrors
      the ``asyncio.CancelledError`` branch below, which logs
      ``status=cancelled`` rather than ``status=error`` and never reaches
      this function at all (it re-raises). Treating a client-initiated
      disconnect as a server-side tool failure would misclassify it.
    - ``responses.busy()``, shaped ``{"error": "Server busy", "status":
      "busy", ...}``: ``search_code`` could not get the project's reindex lock
      in time. The call worked; it reports server state (what is running,
      progress, when to retry), so the agent must not treat it as a failure.
    """
    from mcp_server.tools.job_registry import JobStatus

    status = result.get("status")
    return status is not None and status in (
        *get_args(JobStatus),
        "cancelled",
        "busy",
    )


async def handle_call_tool(
    ctx: ServerRequestContext, params: CallToolRequestParams
) -> CallToolResult:
    """Dispatch tool calls to appropriate handlers."""
    name = params.name
    arguments: dict[str, Any] = dict(params.arguments) if params.arguments else {}
    logger.info(f"[TOOL_CALL] {name}")
    _start = time.monotonic()
    _input_hash = _hash_arguments(arguments)

    try:
        from mcp_server.tool_specs import TOOL_DISPATCH

        handler = TOOL_DISPATCH.get(name)
        if handler is None:
            raise ValueError(f"Unknown tool: {name}")

        # Fail with the missing argument names instead of a bare KeyError text
        # (e.g. "'project_path'") raised from deep inside the handler.
        from mcp_server.tool_specs import TOOL_INPUT_SCHEMAS

        schema = TOOL_INPUT_SCHEMAS.get(name, {})
        missing = [a for a in schema.get("required", ()) if a not in arguments]
        if missing:
            accepted = ", ".join(schema.get("properties", {}))
            raise ValueError(
                f"Missing required argument(s) for '{name}': {', '.join(missing)}. "
                f"Accepted arguments: {accepted}"
            )

        # Extract output_format BEFORE dispatch so handlers never receive the
        # key (all current handlers ignore it, but future ones might not) (#36).
        from search.config import get_search_config

        config = get_search_config()
        default_format = config.output.format

        output_format = (
            arguments.pop("output_format", default_format)
            if isinstance(arguments, dict)
            else default_format
        )

        # Call handler (arguments dict no longer contains output_format)
        result = await handler(arguments)
        is_error = (
            isinstance(result, dict)
            and "error" in result
            and not _is_carved_out_error_shape(result)
        )
        formatted_result = (
            format_response(
                result,
                output_format,
                sparse_threshold=config.output.sparse_threshold,
            )
            if isinstance(result, dict)
            else result
        )

        # Use compact JSON (no indent) for compact/ultra, pretty-printed JSON
        # for verbose. json.dumps runs inline on the event loop (#60). For
        # typical search/index responses this is negligible (<1 ms). The only
        # concern would be very large subgraph responses (find_connections
        # with max_depth=5 on a dense graph); if that ever becomes a
        # bottleneck, size-gate on len(result_text) and offload via
        # asyncio.to_thread for payloads above ~1 MB.
        if output_format in ("compact", "ultra"):
            result_text = (
                json.dumps(formatted_result, separators=(",", ":"))
                if isinstance(formatted_result, dict)
                else str(formatted_result)
            )
        else:  # "verbose" (the default): pretty-printed JSON
            result_text = (
                json.dumps(formatted_result, indent=2)
                if isinstance(formatted_result, dict)
                else str(formatted_result)
            )

        # Per-call observability (Section VII-D): one structured line per dispatch with
        # name, input hash, latency, and output size - independent of whether
        # OTel tracing (utils/observability.py) is enabled.
        _elapsed_ms = round((time.monotonic() - _start) * 1000, 1)
        _out_bytes = len(result_text.encode("utf-8"))
        logger.info(
            f"[TOOL_DONE] name={name} input_hash={_input_hash} ms={_elapsed_ms} "
            f"out_bytes={_out_bytes} status={'error' if is_error else 'ok'}"
        )

        # Return both content (backward compat) and structured_content (native JSON, no double encoding)
        # structured_content is attached ONLY for verbose: compact/ultra clients (e.g. Claude Code UI)
        # pretty-print the dict regardless, making the response appear as full/indented output and
        # defeating the token-reduction goal. For compact/ultra the content text is canonical.
        return CallToolResult(
            is_error=is_error,
            content=[TextContent(type="text", text=result_text)],
            structured_content=(
                formatted_result
                if output_format == "verbose" and isinstance(formatted_result, dict)
                else None
            ),
        )

    except asyncio.CancelledError:
        # Don't catch CancelledError - let it propagate for proper cleanup
        _elapsed_ms = round((time.monotonic() - _start) * 1000, 1)
        logger.info(f"[TOOL_CANCELLED] {name} was cancelled by client")
        logger.info(
            f"[TOOL_DONE] name={name} input_hash={_input_hash} ms={_elapsed_ms} "
            f"out_bytes=0 status=cancelled"
        )
        raise
    except Exception as e:
        _elapsed_ms = round((time.monotonic() - _start) * 1000, 1)
        logger.error(f"[TOOL_ERROR] {name}: {e}", exc_info=True)
        # Echo only argument keys (not values) to keep error payloads compact and avoid
        # doubling log noise - exc_info=True above already captures full context (#62).
        error_response = responses.error(
            str(e),
            tool=name,
            arguments_keys=list((arguments or {}).keys()),
        )
        _error_text = json.dumps(error_response, indent=2)
        logger.info(
            f"[TOOL_DONE] name={name} input_hash={_input_hash} ms={_elapsed_ms} "
            f"out_bytes={len(_error_text.encode('utf-8'))} status=error "
            f"err_type={type(e).__name__}"
        )
        return CallToolResult(
            is_error=True, content=[TextContent(type="text", text=_error_text)]
        )


# ============================================================================
# RESOURCE HANDLERS
# ============================================================================


async def handle_list_resources(
    ctx: ServerRequestContext, params: PaginatedRequestParams | None
) -> ListResourcesResult:
    """List all available resources."""
    return ListResourcesResult(
        resources=[
            Resource(
                uri="search://stats",
                name="Search Statistics",
                description="Detailed search index statistics",
                mime_type="application/json",
            )
        ]
    )


async def handle_read_resource(
    ctx: ServerRequestContext, params: ReadResourceRequestParams
) -> ReadResourceResult:
    """Read a resource by URI."""
    uri = params.uri
    logger.info(f"[RESOURCE_READ] {uri}")

    if uri == "search://stats":
        try:
            index_manager = get_index_manager()
            stats = index_manager.get_stats()
            text = json.dumps(stats, indent=2)
        except Exception as e:  # noqa: BLE001 - api-boundary: convert to structured error response
            text = json.dumps(
                responses.error(f"Failed to get statistics: {str(e)}"), indent=2
            )
    else:
        text = json.dumps(responses.error(f"Unknown resource URI: {uri}"), indent=2)

    return ReadResourceResult(
        contents=[
            TextResourceContents(uri=uri, mime_type="application/json", text=text)
        ]
    )


# ============================================================================
# PROMPT HANDLERS
# ============================================================================


async def handle_list_prompts(
    ctx: ServerRequestContext, params: PaginatedRequestParams | None
) -> ListPromptsResult:
    """List all available prompts."""
    return ListPromptsResult(
        prompts=[
            Prompt(
                name="search_help",
                description="Get help on how to use the code search tools effectively",
                arguments=[],
            )
        ]
    )


async def handle_get_prompt(
    ctx: ServerRequestContext, params: GetPromptRequestParams
) -> GetPromptResult:
    """Get a prompt by name."""
    name = params.name
    logger.info(f"[PROMPT_GET] {name}")

    if name == "search_help":
        help_text = """# Code Search Tool Help

This tool provides semantic search capabilities for codebases using AI embeddings.

## Quick Start

1. Index your project:
   ```
   index_directory("/path/to/project")
   ```

2. Search for code:
   ```
   search_code("authentication functions", k=10)
   ```

## Available Tools

- **search_code**: Natural language code search
- **index_directory**: Index a project for search
- **find_similar_code**: Find similar code to a reference chunk
- **get_index_status**: Check index statistics

## Search Tips

1. Use natural language descriptions
2. Include technical terms for better results
3. Use filters (file_pattern, chunk_type) to narrow results

For more information, see the project documentation.
"""
        return GetPromptResult(
            description="Help documentation for code search tools",
            messages=[
                PromptMessage(
                    role="user", content=TextContent(type="text", text=help_text)
                )
            ],
        )
    else:
        raise MCPError(INVALID_PARAMS, f"Unknown prompt: {name}")


# ============================================================================
# CREATE SERVER INSTANCE
# ============================================================================
# SDK v2 wires handlers in via constructor kwargs (v1 used @server.*()
# decorators after the fact) - must come after every handle_* def above.
# `on_subscriptions_listen` is required for MCP 2026-07-28 clients (e.g.
# Antigravity IDE) that negotiate 2026-07-28 via `server/discover` and
# immediately open a `subscriptions/listen` SSE stream.

_subscription_bus = InMemorySubscriptionBus()
_listen_handler = ListenHandler(_subscription_bus)

server = Server(
    "Code Search",
    version=_get_server_version(),
    on_list_tools=handle_list_tools,
    on_call_tool=handle_call_tool,
    on_list_resources=handle_list_resources,
    on_read_resource=handle_read_resource,
    on_list_prompts=handle_list_prompts,
    on_get_prompt=handle_get_prompt,
    on_subscriptions_listen=_listen_handler,
)


# ============================================================================
# MAIN ENTRY POINT
# ============================================================================

if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Code Search MCP Server (Low-Level SDK)"
    )
    parser.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    parser.add_argument("--host", default="localhost")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()

    # Enable MCP debug logging
    logging.getLogger("mcp").setLevel(logging.DEBUG)
    logging.getLogger("mcp.server").setLevel(logging.DEBUG)

    logger.info("=" * 60)
    logger.info("MCP Server Starting (Low-Level SDK)")
    logger.info("=" * 60)
    if debug_mode:
        # pyrefly: ignore [unknown-name]
        global _startup_time
        _startup_time = time.perf_counter()
        logger.info(f"[DEBUG] Startup timer started at {time.strftime('%H:%M:%S')}")
    logger.info(f"Transport: {args.transport}")
    if args.transport == "http":
        logger.info(f"HTTP endpoint: http://{args.host}:{args.port}/mcp")

    try:
        if args.transport == "stdio":
            from mcp.server.stdio import stdio_server

            async def run_stdio_server() -> None:
                """Run stdio server with proper lifecycle management."""
                # Initialize global state BEFORE starting server
                logger.info("=" * 60)
                logger.info("SERVER STARTUP: Initializing global state")
                logger.info("=" * 60)

                # Use shared initialization logic from resource_manager
                initialize_server_state()

                logger.info("=" * 60)
                logger.info("SERVER READY - Accepting connections")
                if debug_mode:
                    startup_duration = time.perf_counter() - _startup_time
                    logger.info(
                        f"[DEBUG] Startup completed in {startup_duration:.2f} seconds"
                    )
                logger.info("=" * 60)

                # Run server using stdio transport (OFFICIAL MCP SDK PATTERN)
                async with stdio_server() as (read_stream, write_stream):
                    await server.run(
                        read_stream,
                        write_stream,
                        server.create_initialization_options(),
                    )

                # Cleanup after server stops
                logger.info("=" * 60)
                logger.info("SERVER SHUTDOWN: Cleaning up")
                logger.info("=" * 60)
                _cleanup_previous_resources()
                logger.info("[SHUTDOWN] Cleanup complete")

            # Run the async function
            asyncio.run(run_stdio_server())
        elif args.transport == "http":
            # Pre-flight port check: fail fast, before loading anything, instead
            # of letting uvicorn discover the conflict after the embedding model
            # has already been loaded and an "APPLICATION READY" banner logged.
            # See ADR discussion / diagnose session 2026-08-01.
            conflict = _find_port_conflict(args.host, args.port)
            if conflict is not None:
                owner = _describe_port_owner(args.port)
                logger.error(
                    f"Port {args.port} is already in use by {owner} on {args.host} "
                    f"({conflict})."
                )
                logger.error(
                    "Stop that process, or start this server with --port <other>."
                )
                sys.exit(3)

            # StreamableHTTP transport using Starlette + StreamableHTTPSessionManager + uvicorn
            import uvicorn
            from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
            from starlette.applications import Starlette
            from starlette.responses import JSONResponse
            from starlette.routing import Route

            from mcp_server.host_origin_guard import HostOriginGuard

            # Create StreamableHTTP session manager (stateless: one transport per request,
            # no mcp-session-id bookkeeping; json_response: plain JSON body, no SSE framing)
            session_manager = StreamableHTTPSessionManager(
                app=server,
                event_store=None,
                json_response=True,
                stateless=True,
            )

            # ASGI adapter - session_manager.handle_request requires run() task group
            async def handle_mcp(scope: Any, receive: Any, send: Any) -> None:
                await session_manager.handle_request(scope, receive, send)

            # Legacy SSE transport (GET /sse + POST /messages/) served alongside
            # /mcp for clients that only speak legacy SSE. StreamableHTTP clients
            # (including Claude Code and Antigravity's Go MCP connector) connect
            # to /mcp (or POST /sse fallback). Both transports share this process,
            # so the embedding model and index state are loaded once.
            from mcp.server.sse import SseServerTransport

            sse_transport = SseServerTransport("/messages/")

            async def handle_sse(scope: Any, receive: Any, send: Any) -> None:
                async with sse_transport.connect_sse(scope, receive, send) as (
                    read_stream,
                    write_stream,
                ):
                    await server.run(
                        read_stream,
                        write_stream,
                        server.create_initialization_options(),
                    )

            # Cleanup endpoint - trigger resource cleanup via HTTP
            async def handle_cleanup(request: Any) -> JSONResponse:
                """HTTP endpoint to trigger resource cleanup.

                Releases GPU memory and cached resources in the running server process.
                """

                try:
                    logger.info(
                        "[HTTP CLEANUP] Resource cleanup requested via /cleanup endpoint"
                    )
                    # _cleanup_previous_resources() blocks (gc, CUDA ops, sleep) -
                    # offload so the uvicorn event loop stays responsive.
                    await asyncio.to_thread(_cleanup_previous_resources)
                    logger.info("[HTTP CLEANUP] Resources cleaned up successfully")
                    return JSONResponse(
                        {
                            "success": True,
                            "message": "Resources cleaned up successfully",
                        }
                    )
                except Exception as e:
                    logger.error(f"[HTTP CLEANUP] Cleanup failed: {e}", exc_info=True)
                    return JSONResponse(
                        {"success": False, "error": str(e)}, status_code=500
                    )

            # Config reload endpoint - reload search_config.json
            async def handle_reload_config(request: Any) -> JSONResponse:
                """HTTP endpoint to reload config from search_config.json.

                Allows UI config changes to sync with running server.
                """
                try:
                    logger.info("[HTTP CONFIG] Config reload requested")

                    # Reload config from file into the shared singleton so
                    # get_search_config() consumers across the running server
                    # pick up the change.
                    from search.config import get_config_manager

                    config_manager = get_config_manager()
                    config = config_manager.load_config()  # Re-reads search_config.json

                    logger.info(
                        f"[HTTP CONFIG] Reloaded: mode={config.search_mode.default_mode}, "
                        f"entity_tracking={config.performance.enable_entity_tracking}"
                    )

                    return JSONResponse(
                        {
                            "success": True,
                            "config": {
                                "search_mode": config.search_mode.default_mode,
                                "bm25_weight": config.search_mode.bm25_weight,
                                "dense_weight": config.search_mode.dense_weight,
                                "entity_tracking": config.performance.enable_entity_tracking,
                                "reranker_enabled": config.reranker.enabled,
                            },
                        }
                    )
                except Exception as e:
                    logger.error(f"[HTTP CONFIG] Reload failed: {e}", exc_info=True)
                    return JSONResponse({"error": str(e)}, status_code=500)

            # Project switch endpoint - switch active project
            async def handle_switch_project_http(request: Any) -> JSONResponse:
                """HTTP endpoint for UI project switching.

                Allows UI project switch to sync with running server.
                """
                try:
                    body = await request.json()
                    project_path = body.get("project_path")

                    if not project_path:
                        return JSONResponse(
                            {"error": "project_path required"}, status_code=400
                        )

                    logger.info(
                        f"[HTTP SWITCH] Project switch requested: {project_path}"
                    )

                    from mcp_server.tool_specs import TOOL_DISPATCH

                    result = await TOOL_DISPATCH["switch_project"](
                        {"project_path": project_path}
                    )
                    assert isinstance(result, dict), (
                        "handle_switch_project always returns dict"
                    )

                    logger.info(
                        f"[HTTP SWITCH] Switch complete: {result.get('project')}"
                    )
                    return JSONResponse(result)

                except Exception as e:
                    logger.error(f"[HTTP SWITCH] Failed: {e}", exc_info=True)
                    return JSONResponse({"error": str(e)}, status_code=500)

            # Starlette app with lifespan integration
            @contextlib.asynccontextmanager
            async def app_lifespan(app: Any) -> AsyncGenerator[None, None]:
                """Application lifecycle - initialize global state ONCE before accepting connections."""
                logger.info("=" * 60)
                logger.info("APPLICATION STARTUP: Initializing global state")
                logger.info("=" * 60)

                try:
                    # Use shared initialization logic from resource_manager
                    initialize_server_state()

                    # Optional: Pre-load embedding model
                    # Default: true for HTTP mode (long-running servers benefit from pre-warming)
                    if os.getenv("MCP_PRELOAD_MODEL", "true").lower() in (
                        "true",
                        "1",
                        "yes",
                    ):
                        logger.info("[INIT] Pre-loading embedding model...")
                        try:
                            embedder = get_embedder()
                            _ = embedder.model
                            logger.info("[INIT] Embedding model pre-loaded")
                        except Exception as e:  # noqa: BLE001 - resilience: optional pre-warm, model loads lazily on first use
                            logger.warning(
                                f"[INIT] Model pre-load failed (non-critical): {e}"
                            )

                    logger.info(
                        "[INIT] Global state initialized; binding HTTP socket..."
                    )
                    # NOTE: The "APPLICATION READY" banner is intentionally NOT logged
                    # here. uvicorn calls this lifespan's startup() BEFORE it binds the
                    # listening socket(s) (see uvicorn/server.py Server.startup()), so
                    # logging readiness at this point would be a lie whenever the bind
                    # subsequently fails (e.g. port already in use). The real banner is
                    # logged by _ReadyAfterBindServer below, once the bind has actually
                    # succeeded.

                    # Suppress noisy-but-benign uvicorn.error messages (disconnected
                    # clients, SSE streams cancelled at shutdown) - see
                    # _drop_benign_uvicorn_errors for the full rationale.
                    logging.getLogger("uvicorn.error").addFilter(
                        _drop_benign_uvicorn_errors
                    )

                    # session_manager.run() creates the task group required by handle_request
                    async with session_manager.run():
                        try:
                            yield  # Application runs
                        finally:
                            _listen_handler.close()

                finally:
                    logger.info("=" * 60)
                    logger.info("APPLICATION SHUTDOWN: Cleaning up")
                    logger.info("=" * 60)
                    _cleanup_previous_resources()
                    logger.info("[SHUTDOWN] Cleanup complete")

            # Define routes: POST /cleanup + POST /reload_config + POST /switch_project
            # NOTE: /mcp is intentionally NOT in the Starlette routes list.
            # Mount("/mcp", ...) causes Starlette's redirect_slashes Router logic to
            # issue a 307 on exact "POST /mcp" (no trailing slash), because the Mount
            # regex /mcp/{path:path} requires trailing content. We bypass this by
            # intercepting /mcp at the ASGI level in asgi_app below.
            routes = [
                Route("/cleanup", endpoint=handle_cleanup, methods=["POST"]),
                Route(
                    "/reload_config", endpoint=handle_reload_config, methods=["POST"]
                ),
                Route(
                    "/switch_project",
                    endpoint=handle_switch_project_http,
                    methods=["POST"],
                ),
            ]

            starlette_app = Starlette(routes=routes, lifespan=app_lifespan)

            # Top-level ASGI app: routes /mcp directly to StreamableHTTP before
            # Starlette routing sees it (avoids the 307 redirect described above).
            # The legacy SSE paths are dispatched the same way for the same reason.
            # Lifespan events fall through to starlette_app which owns the context.
            async def asgi_app(scope: Any, receive: Any, send: Any) -> None:
                if scope.get("type") == "http":
                    path = scope.get("path", "")
                    if path == "/mcp" or path.startswith("/mcp/"):
                        await handle_mcp(scope, receive, send)
                        return
                    if path == "/sse":
                        # If a client sends POST to /sse, it is speaking StreamableHTTP
                        # with an endpoint configured as /sse. Route to handle_mcp.
                        if scope.get("method") == "POST":
                            await handle_mcp(scope, receive, send)
                            return
                        await handle_sse(scope, receive, send)
                        return
                    if path in ("/messages", "/messages/"):
                        await sse_transport.handle_post_message(scope, receive, send)
                        return
                await starlette_app(scope, receive, send)

            # Run server with Windows-specific event loop handling
            logger.info(f"Starting HTTP server on {args.host}:{args.port}")
            logger.info(f"HTTP endpoint: http://{args.host}:{args.port}/mcp")
            logger.info(f"Legacy SSE endpoint: http://{args.host}:{args.port}/sse")
            logger.info(f"Cleanup endpoint: http://{args.host}:{args.port}/cleanup")
            logger.info(
                f"Config reload endpoint: http://{args.host}:{args.port}/reload_config"
            )
            logger.info(
                f"Project switch endpoint: http://{args.host}:{args.port}/switch_project"
            )

            # Uvicorn config (explicit asyncio loop, not uvloop)
            config = uvicorn.Config(
                # Every route, SDK transports included, sits behind the guard.
                HostOriginGuard(asgi_app, args.host),
                host=args.host,
                port=args.port,
                timeout_keep_alive=120,  # 2 minutes (default: 5s)
                log_level="info",
                loop="asyncio",  # Force asyncio (fixes uvicorn 0.36+ regression)
            )

            class _ReadyAfterBindServer(uvicorn.Server):
                """uvicorn.Server that logs readiness only after the socket binds.

                uvicorn's own Server.startup() runs the ASGI lifespan (our
                app_lifespan, including the embedding-model preload) BEFORE it
                attempts to bind the listening socket(s), and sys.exit(3)s if
                the bind fails. Logging "APPLICATION READY" from inside the
                lifespan therefore lies whenever the bind subsequently fails.
                Overriding startup() to log after super().startup() returns
                means the banner only appears once a live socket exists.
                """

                async def startup(
                    self, sockets: list[socket.socket] | None = None
                ) -> None:
                    await super().startup(sockets=sockets)
                    logger.info("=" * 60)
                    logger.info("APPLICATION READY - Accepting connections")
                    if debug_mode:
                        startup_duration = time.perf_counter() - _startup_time
                        logger.info(
                            f"[DEBUG] Startup completed in {startup_duration:.2f} seconds"
                        )
                    logger.info("=" * 60)

            uvi_server = _ReadyAfterBindServer(config)

            # Windows: Use SelectorEventLoop to prevent WinError 64
            # (uvicorn 0.36+ ignores asyncio.set_event_loop_policy when using uvicorn.run)
            if platform.system() == "Windows":
                asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)

                # Set exception handler for residual socket errors
                def handle_win_socket_error(loop: Any, context: dict[str, Any]) -> None:
                    exc = context.get("exception")
                    # Swallow common transient SSE-disconnect codes; these are
                    # normal client disconnects, not server faults.
                    _transient_winerrors = {
                        64,  # The specified network name is no longer available
                        995,  # Operation aborted
                        10053,  # Connection aborted by software
                        10054,  # Connection reset by peer
                    }
                    if (
                        isinstance(exc, OSError)
                        and getattr(exc, "winerror", None) in _transient_winerrors
                    ):
                        logger.debug(
                            f"Client disconnect (WinError {exc.winerror}): {context.get('message', '')}"
                        )
                        return
                    # Handle anyio stream errors (client disconnections)
                    if isinstance(
                        exc, (anyio.BrokenResourceError, anyio.ClosedResourceError)
                    ):
                        logger.debug(f"HTTP stream closed: {exc}")
                        return
                    loop.default_exception_handler(context)

                loop.set_exception_handler(handle_win_socket_error)

                logger.info(
                    "Windows: Using SelectorEventLoop for HTTP (uvicorn 0.36+ fix)"
                )
                try:
                    loop.run_until_complete(uvi_server.serve())
                finally:
                    loop.close()
            else:
                asyncio.run(uvi_server.serve())

    except KeyboardInterrupt:
        logger.info("\nShutting down gracefully...")
        sys.exit(0)
    except Exception as e:
        logger.error(f"Server error: {e}", exc_info=True)
        sys.exit(1)
