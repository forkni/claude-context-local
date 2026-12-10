"""Unit tests for MCP server functionality."""

import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest


class TestMCPServerImport:
    """Test that MCP server can be imported."""

    def test_mcp_server_can_import(self):
        """Test that MCP server module can be imported without errors."""
        try:
            import mcp_server.server  # noqa: F401

            assert True  # If we get here, import succeeded
        except ImportError as e:
            pytest.fail(f"Failed to import MCP server: {e}")

    def test_mcp_server_can_import_as_first_module(self):
        """mcp_server.server must import cleanly even as the very first mcp_server
        module imported in a fresh interpreter (e.g. a standalone script calling
        mcp_server.search_factory.get_searcher()).

        Runs in a subprocess because within the shared pytest process, other test
        modules collected earlier (e.g. test_index_handlers.py, alphabetically
        before this file) already import mcp_server.tools first, masking an
        ordering-dependent circular import: several mcp_server/tools/*.py modules
        used to eagerly import get_index_manager/get_searcher/
        _cleanup_previous_resources from mcp_server.server at module level, but
        those names are only bound in server.py via a re-export placed after the
        `from mcp_server.tools import responses` import that triggers the cycle.
        A fresh subprocess reproduces the true worst case regardless of
        collection order.
        """
        repo_root = Path(__file__).resolve().parents[3]
        result = subprocess.run(
            [sys.executable, "-c", "import mcp_server.server"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert result.returncode == 0, result.stderr


class TestGetterFunctions:
    """Test MCP server getter functions return proper values."""

    @patch("graph.graph_storage.CodeGraphStorage")
    @patch("search.indexer.CodeIndexManager")
    @patch("mcp_server.storage_manager.get_project_storage_dir")
    def test_get_index_manager_returns_value(
        self, mock_get_storage, mock_index_manager_class, mock_graph_storage
    ):
        """Test that get_index_manager() returns a CodeIndexManager instance.

        This is a regression test for a bug where get_index_manager() was missing
        a return statement, causing it to return None instead of the manager object.
        """
        # Import here after mocks are set up
        from mcp_server import search_factory as server

        # Set up mocks - create a proper Path mock with mkdir method
        mock_storage_dir = MagicMock(spec=Path)
        mock_storage_dir.name = "project_abc123_1024d"
        mock_index_dir = MagicMock(spec=Path)
        mock_index_dir.mkdir = MagicMock()  # Mock mkdir to avoid file operations
        mock_storage_dir.__truediv__ = MagicMock(
            return_value=mock_index_dir
        )  # Mock / operator

        mock_get_storage.return_value = mock_storage_dir

        # Mock CodeGraphStorage to prevent production directory pollution
        mock_graph_instance = MagicMock()
        mock_graph_storage.return_value = mock_graph_instance

        mock_manager_instance = MagicMock()
        mock_index_manager_class.return_value = mock_manager_instance

        # Call the function
        result = server.get_index_manager("/mock/project/path")

        # Verify it returns the manager instance, not None
        assert result is not None, "get_index_manager() must return a value, not None"
        assert result is mock_manager_instance, (
            "get_index_manager() must return the CodeIndexManager instance"
        )

        # Verify the manager was created with correct parameters
        mock_index_manager_class.assert_called_once()
        call_args = mock_index_manager_class.call_args
        assert "project_id" in call_args.kwargs, (
            "CodeIndexManager must be initialized with project_id"
        )


# Note: Most MCP server functionality is tested in integration tests
# where the actual tool handlers and MCP framework are working properly.
# Unit tests here would just be testing mocks, not real functionality.


class TestToolHandlers:
    """Test MCP tool handlers return correct data."""

    @pytest.mark.asyncio
    @patch("mcp_server.tools.status_handlers.get_config")
    async def test_get_search_config_includes_auto_reindex_fields(
        self, mock_get_search_config
    ):
        """Verify config status returns auto_reindex settings (Issue #3)."""
        from mcp_server.tool_specs import handle_get_search_config_status

        # Mock config with nested structure
        mock_config = MagicMock()
        # Create nested sub-configs
        mock_config.search_mode.default_mode = "hybrid"
        mock_config.search_mode.bm25_weight = 0.4
        mock_config.search_mode.dense_weight = 0.6
        mock_config.search_mode.rrf_k_parameter = 60
        mock_config.search_mode.bm25_use_stemming = True
        mock_config.performance.use_parallel_search = True
        mock_config.performance.enable_auto_reindex = True
        mock_config.performance.max_index_age_minutes = 5.0
        mock_config.embedding.model_name = "BAAI/bge-m3"
        mock_config.multi_hop.enabled = True
        mock_config.multi_hop.hop_count = 5
        mock_config.multi_hop.expansion = 0.2
        mock_get_search_config.return_value = mock_config

        # Call handler
        with patch("mcp_server.tools.status_handlers.get_state") as mock_get_state:
            mock_state = MagicMock()
            mock_get_state.return_value = mock_state

            result = await handle_get_search_config_status({})

        # Verify auto_reindex fields are present
        assert "auto_reindex_enabled" in result
        assert "max_index_age_minutes" in result
        assert isinstance(result["auto_reindex_enabled"], bool)
        assert isinstance(result["max_index_age_minutes"], (int, float))
        assert result["auto_reindex_enabled"] is True
        assert result["max_index_age_minutes"] == 5.0

    @pytest.mark.asyncio
    @patch("mcp_server.tools.status_handlers.SnapshotManager")
    @patch("mcp_server.tools.status_handlers.get_storage_dir")
    @patch("mcp_server.tools.status_handlers.get_config")
    @patch("mcp_server.tools.status_handlers.get_index_manager")
    @patch("mcp_server.tools.status_handlers.get_state")
    async def test_get_index_status_includes_last_indexed_time(
        self,
        mock_get_state,
        mock_get_index_manager,
        mock_get_search_config,
        mock_get_storage_dir,
        mock_snapshot_manager_class,
    ):
        """Verify get_index_status returns last_indexed_time from Merkle metadata (Issue #2)."""
        from mcp_server.tool_specs import handle_get_index_status

        # Mock state
        mock_state = MagicMock()
        mock_state.current_project = "/mock/project/path"
        mock_state.embedders = {"default": None}
        mock_get_state.return_value = mock_state

        # Mock index manager
        mock_manager = MagicMock()
        mock_manager.get_stats.return_value = {
            "total_chunks": 100,
            "index_size": 100,
            "embedding_dimension": 768,
        }
        mock_get_index_manager.return_value = mock_manager

        # Mock search config
        mock_config = MagicMock()
        mock_config.search_mode.enable_hybrid = False
        mock_get_search_config.return_value = mock_config

        # Mock storage dir
        mock_get_storage_dir.return_value = Path("/mock/storage")

        # Mock SnapshotManager
        mock_snapshot_mgr = MagicMock()
        mock_snapshot_mgr.load_metadata.return_value = {
            "last_snapshot": "2025-12-06T10:30:00",
            "project_path": "/mock/project/path",
        }
        mock_snapshot_manager_class.return_value = mock_snapshot_mgr

        # Call handler
        result = await handle_get_index_status({})

        # Verify last_indexed_time is present
        assert "last_indexed_time" in result
        assert result["last_indexed_time"] == "2025-12-06T10:30:00"
        assert "current_project" in result
        assert result["current_project"] == "/mock/project/path"

        # Verify SnapshotManager was called
        mock_snapshot_manager_class.assert_called_once()
        mock_snapshot_mgr.load_metadata.assert_called_once_with("/mock/project/path")

    @pytest.mark.asyncio
    @patch("mcp_server.tools.status_handlers.get_config")
    async def test_get_search_config_includes_multi_hop_and_stemming_fields(
        self, mock_get_search_config
    ):
        """Verify config status returns multi-hop and stemming settings."""
        from mcp_server.tool_specs import handle_get_search_config_status

        # Mock config with nested structure
        mock_config = MagicMock()
        # Create nested sub-configs
        mock_config.search_mode.default_mode = "hybrid"
        mock_config.search_mode.bm25_weight = 0.4
        mock_config.search_mode.dense_weight = 0.6
        mock_config.search_mode.rrf_k_parameter = 60
        mock_config.search_mode.bm25_use_stemming = True
        mock_config.performance.use_parallel_search = True
        mock_config.performance.enable_auto_reindex = True
        mock_config.performance.max_index_age_minutes = 5.0
        mock_config.embedding.model_name = "BAAI/bge-m3"
        mock_config.multi_hop.enabled = True
        mock_config.multi_hop.hop_count = 2
        mock_config.multi_hop.expansion = 0.3
        mock_get_search_config.return_value = mock_config

        # Call handler
        with patch("mcp_server.tools.status_handlers.get_state") as mock_get_state:
            mock_state = MagicMock()
            mock_get_state.return_value = mock_state

            result = await handle_get_search_config_status({})

        # Verify multi-hop and stemming fields are present
        assert "bm25_use_stemming" in result
        assert "multi_hop_enabled" in result
        assert "multi_hop_count" in result
        assert "multi_hop_expansion" in result
        assert isinstance(result["bm25_use_stemming"], bool)
        assert isinstance(result["multi_hop_enabled"], bool)
        assert isinstance(result["multi_hop_count"], int)
        assert isinstance(result["multi_hop_expansion"], float)
        assert result["bm25_use_stemming"] is True
        assert result["multi_hop_enabled"] is True
        assert result["multi_hop_count"] == 2
        assert result["multi_hop_expansion"] == 0.3

    @pytest.mark.asyncio
    @patch("search.config.get_config_manager")
    @patch("mcp_server.tools.status_handlers.get_config")
    async def test_get_search_config_includes_project_overrides_fields(
        self, mock_get_search_config, mock_get_config_manager
    ):
        """Config status surfaces per-project overrides provenance (ADR-0014)."""
        from mcp_server.tool_specs import handle_get_search_config_status

        mock_get_search_config.return_value = MagicMock()

        # Active overrides: meta dict flows through to the response fields.
        mock_manager = MagicMock()
        mock_manager.get_active_overrides_meta.return_value = {
            "path": "/storage/proj_abc/search_overrides.json",
            "probe_version": "1",
            "generated_at": "2026-07-29T00:00:00",
            "keys": ["performance.max_chunking_workers"],
        }
        mock_get_config_manager.return_value = mock_manager

        result = await handle_get_search_config_status({})

        assert result["project_overrides_active"] is True
        assert (
            result["project_overrides_path"]
            == "/storage/proj_abc/search_overrides.json"
        )
        assert result["project_overrides_probe_version"] == "1"
        assert result["project_overrides_generated_at"] == "2026-07-29T00:00:00"
        assert result["project_overrides_keys"] == ["performance.max_chunking_workers"]

        # Inactive overrides: fields present but null/empty.
        mock_manager.get_active_overrides_meta.return_value = None
        result = await handle_get_search_config_status({})

        assert result["project_overrides_active"] is False
        assert result["project_overrides_path"] is None
        assert result["project_overrides_probe_version"] is None
        assert result["project_overrides_generated_at"] is None
        assert result["project_overrides_keys"] == []

    @pytest.mark.asyncio
    @patch("mcp_server.tools.status_handlers.get_state")
    async def test_list_embedding_models_includes_vram(self, mock_get_state):
        """Verify list_embedding_models includes vram_gb field."""
        from mcp_server.tool_specs import handle_list_embedding_models

        # Mock state
        mock_state = MagicMock()
        mock_get_state.return_value = mock_state

        # Mock get_search_config
        with patch("mcp_server.tools.status_handlers.get_config") as mock_get_config:
            mock_config = MagicMock()
            mock_config.embedding.model_name = "BAAI/bge-m3"
            mock_get_config.return_value = mock_config

            # Call handler
            result = await handle_list_embedding_models({})

        # Verify vram_gb field is present in all models
        assert "models" in result
        assert len(result["models"]) > 0
        for model in result["models"]:
            assert "vram_gb" in model
            assert model["vram_gb"] is not None

    @pytest.mark.asyncio
    @patch("torch.cuda.is_available", return_value=True)
    @patch("torch.cuda.device_count", return_value=1)
    @patch("torch.cuda.memory_allocated", return_value=2147483648)
    @patch("torch.cuda.memory_reserved", return_value=3221225472)
    @patch("torch.cuda.get_device_name", return_value="NVIDIA GeForce RTX 4090")
    @patch("torch.cuda.get_device_properties")
    @patch("torch.cuda.get_device_capability", return_value=(8, 9))
    @patch("mcp_server.tools.status_handlers.get_state")
    async def test_get_memory_status_includes_gpu_details(
        self,
        mock_get_state,
        mock_capability,
        mock_properties,
        mock_device_name,
        mock_reserved,
        mock_allocated,
        mock_device_count,
        mock_cuda_available,
    ):
        """Verify memory status returns GPU hardware details."""
        from mcp_server.tool_specs import handle_get_memory_status

        # Mock GPU properties
        mock_props = MagicMock()
        mock_props.total_memory = 25769803776  # 24 GB
        mock_properties.return_value = mock_props

        # Mock state
        mock_state = MagicMock()
        mock_state.current_project = "/mock/project"
        mock_state.embedders = {}
        mock_get_state.return_value = mock_state

        # Call handler
        result = await handle_get_memory_status({})

        # Verify GPU hardware details are present
        assert "gpu_memory" in result
        gpu = result["gpu_memory"]
        assert "gpu_0" in gpu
        gpu_0 = gpu["gpu_0"]
        assert "device_name" in gpu_0
        assert "device_id" in gpu_0
        assert "total_vram_gb" in gpu_0
        assert "compute_capability" in gpu_0
        assert "utilization_percent" in gpu_0
        assert gpu_0["device_name"] == "NVIDIA GeForce RTX 4090"
        assert gpu_0["compute_capability"] == "8.9"

    @pytest.mark.asyncio
    @patch("mcp_server.tools.search_handlers.get_state")
    async def test_search_code_no_project_selected(self, mock_get_state):
        """Test search_code returns graceful error when no project is selected."""
        from mcp_server.tools.search_handlers import handle_search_code

        # Mock state with no project selected
        mock_state = MagicMock()
        mock_state.current_project = None
        mock_get_state.return_value = mock_state

        # Call handler
        result = await handle_search_code({"query": "test query", "k": 5})

        # Verify graceful error response
        assert "error" in result
        assert "No indexed project found" in result["error"]
        assert result["current_project"] is None
        assert "index_directory" in result["message"]

    @pytest.mark.asyncio
    @patch("mcp_server.tools.search_handlers.get_state")
    async def test_find_similar_code_no_project_selected(self, mock_get_state):
        """Test find_similar_code returns graceful error when no project is selected."""
        from mcp_server.tools.search_handlers import handle_find_similar_code

        # Mock state with no project selected
        mock_state = MagicMock()
        mock_state.current_project = None
        mock_get_state.return_value = mock_state

        # Call handler
        result = await handle_find_similar_code(
            {"chunk_id": "test.py:1-10:function:test_func"}
        )

        # Verify graceful error response
        assert "error" in result
        assert "No indexed project found" in result["error"]
        assert result["current_project"] is None
        assert "index_directory" in result["message"]

    @pytest.mark.asyncio
    @patch("mcp_server.tools.search_handlers.get_state")
    async def test_find_connections_no_project_selected(self, mock_get_state):
        """Test find_connections returns graceful error when no project is selected."""
        from mcp_server.tools.search_handlers import handle_find_connections

        # Mock state with no project selected
        mock_state = MagicMock()
        mock_state.current_project = None
        mock_get_state.return_value = mock_state

        # Call handler
        result = await handle_find_connections({"symbol_name": "TestClass"})

        # Verify graceful error response
        assert "error" in result
        assert "No indexed project found" in result["error"]
        assert result["current_project"] is None
        assert "index_directory" in result["message"]


class TestIsCarvedOutErrorShape:
    """Direct unit tests for _is_carved_out_error_shape (D5).

    Before this fix, handle_call_tool never set CallToolResult(is_error=True) for
    a handler's own error dicts -- only for exceptions that escaped the handler
    entirely (the try/except Exception at the bottom of handle_call_tool). This
    helper is the discriminator that lets handle_call_tool tell a genuine
    handler-level failure apart from the two shapes below, which carry a
    top-level "error" key despite the *call itself* having succeeded.
    """

    def test_failed_job_status_poll_is_carved_out(self):
        """Job.to_status_dict() (job_registry.py:52-53) on a failed job: the poll
        succeeded, it's reporting that the polled *job* failed."""
        from mcp_server.server import _is_carved_out_error_shape

        result = {
            "job_id": "abc123",
            "status": "error",
            "error": "indexing failed: disk full",
        }
        assert _is_carved_out_error_shape(result) is True

    def test_client_disconnected_is_carved_out(self):
        """responses.client_disconnected() (responses.py:67-69)."""
        from mcp_server.server import _is_carved_out_error_shape

        result = {"error": "Client disconnected", "status": "cancelled"}
        assert _is_carved_out_error_shape(result) is True

    def test_genuine_handler_error_without_status_key_is_not_carved_out(self):
        """The common shape (e.g. responses.error()'s "No indexed project found"):
        no sibling "status" key, so this must NOT be treated as a carve-out."""
        from mcp_server.server import _is_carved_out_error_shape

        result = {"error": "No indexed project found", "current_project": None}
        assert _is_carved_out_error_shape(result) is False

    def test_running_job_status_poll_is_also_carved_out(self):
        """status="running"/"done" are JobStatus values too (job_registry.py:24)
        -- included in the discriminator for completeness even though
        to_status_dict() only adds the "error" key when status=="error"
        (handle_call_tool only calls this helper once "error" in result)."""
        from mcp_server.server import _is_carved_out_error_shape

        result = {"job_id": "abc123", "status": "running", "error": "n/a"}
        assert _is_carved_out_error_shape(result) is True

    def test_busy_reply_is_carved_out(self):
        """responses.busy(): search_code reports server state, not a failure."""
        from mcp_server.server import _is_carved_out_error_shape
        from mcp_server.tools import responses

        assert _is_carved_out_error_shape(responses.busy("/p", [])) is True


class TestHandleCallToolErrorClassification:
    """End-to-end tests for handle_call_tool's is_error wiring (D5).

    Before this fix, an MCP client that only inspected CallToolResult.is_error
    (rather than parsing the response body for an "error" key) could never
    detect a handler-level failure -- is_error stayed False on every path except
    an escaped exception. These exercise the real dispatch path (TOOL_DISPATCH ->
    handler -> is_error classification), the layer the original plan flagged as
    having zero coverage.
    """

    @staticmethod
    def _params(name, arguments=None):
        from mcp.types import CallToolRequestParams

        return CallToolRequestParams(name=name, arguments=arguments or {})

    @staticmethod
    def _mock_output_config():
        mock_config = MagicMock()
        mock_config.output.format = "json"
        return mock_config

    @pytest.mark.asyncio
    async def test_genuine_handler_error_sets_is_error_true(self):
        from mcp_server.server import handle_call_tool

        async def fake_handler(arguments):
            return {"error": "No indexed project found", "current_project": None}

        with (
            patch.dict(
                "mcp_server.tool_specs.TOOL_DISPATCH",
                {"fake_tool": fake_handler},
                clear=True,
            ),
            patch(
                "search.config.get_search_config",
                return_value=self._mock_output_config(),
            ),
        ):
            result = await handle_call_tool(MagicMock(), self._params("fake_tool"))

        assert result.is_error is True

    @pytest.mark.asyncio
    async def test_missing_required_argument_is_named_in_error(self):
        """A wrong argument name returns the missing + accepted names, not a bare KeyError."""
        from mcp_server.server import handle_call_tool

        with patch(
            "search.config.get_search_config",
            return_value=self._mock_output_config(),
        ):
            result = await handle_call_tool(
                MagicMock(), self._params("switch_project", {"path": "/some/dir"})
            )

        assert result.is_error is True
        text = result.content[0].text
        assert "Missing required argument(s) for 'switch_project': project_path" in text
        assert "Accepted arguments: project_path" in text

    @pytest.mark.asyncio
    async def test_failed_job_status_poll_stays_is_error_false(self):
        """Carve-out 1: get_index_status(job_id=...) on a failed job."""
        from mcp_server.server import handle_call_tool

        async def fake_handler(arguments):
            return {
                "job_id": "abc123",
                "status": "error",
                "error": "indexing failed: disk full",
            }

        with (
            patch.dict(
                "mcp_server.tool_specs.TOOL_DISPATCH",
                {"fake_tool": fake_handler},
                clear=True,
            ),
            patch(
                "search.config.get_search_config",
                return_value=self._mock_output_config(),
            ),
        ):
            result = await handle_call_tool(MagicMock(), self._params("fake_tool"))

        assert result.is_error is False

    @pytest.mark.asyncio
    async def test_client_disconnected_stays_is_error_false(self):
        """Carve-out 2: responses.client_disconnected()."""
        from mcp_server.server import handle_call_tool
        from mcp_server.tools import responses

        async def fake_handler(arguments):
            return responses.client_disconnected()

        with (
            patch.dict(
                "mcp_server.tool_specs.TOOL_DISPATCH",
                {"fake_tool": fake_handler},
                clear=True,
            ),
            patch(
                "search.config.get_search_config",
                return_value=self._mock_output_config(),
            ),
        ):
            result = await handle_call_tool(MagicMock(), self._params("fake_tool"))

        assert result.is_error is False

    @pytest.mark.asyncio
    async def test_successful_result_stays_is_error_false(self):
        from mcp_server.server import handle_call_tool

        async def fake_handler(arguments):
            return {"results": [], "query": "test"}

        with (
            patch.dict(
                "mcp_server.tool_specs.TOOL_DISPATCH",
                {"fake_tool": fake_handler},
                clear=True,
            ),
            patch(
                "search.config.get_search_config",
                return_value=self._mock_output_config(),
            ),
        ):
            result = await handle_call_tool(MagicMock(), self._params("fake_tool"))

        assert result.is_error is False


class TestSubscriptionsListen:
    """Regression tests for MCP 2026-07-28 subscriptions/listen support.

    Antigravity IDE's MCP client negotiates protocol version 2026-07-28 via
    `server/discover` and immediately opens a `subscriptions/listen` SSE stream
    concurrently with `tools/list`. Without `on_subscriptions_listen` registered
    on the low-level `Server`, `subscriptions/listen` fails with JSON-RPC -32601
    (Method not found), which `_streamable_http_modern` maps to HTTP 404 Not Found,
    causing the client to abort with `session not found` and cancel `tools/list`.
    """

    def test_server_registers_subscriptions_listen_handler(self):
        """Low-level server must register a `subscriptions/listen` request handler."""
        from mcp_server.server import server

        assert "subscriptions/listen" in server._request_handlers

    @pytest.mark.asyncio
    async def test_subscriptions_listen_returns_sse_ack_instead_of_404(self):
        """POST /mcp with `subscriptions/listen` must open a 200 SSE stream and emit ack."""
        import json

        import httpx2
        from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

        from mcp_server.server import _listen_handler, server

        sm = StreamableHTTPSessionManager(
            app=server,
            event_store=None,
            json_response=True,
            stateless=False,
        )

        async def app_with_auto_close(scope, receive, send):
            async def wrapped_send(message):
                await send(message)
                if (
                    message.get("type") == "http.response.body"
                    and b"notifications/subscriptions/acknowledged"
                    in message.get("body", b"")
                ):
                    _listen_handler.close()

            await sm.handle_request(scope, receive, wrapped_send)

        transport = httpx2.ASGITransport(app=app_with_auto_close)
        headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "Mcp-Protocol-Version": "2026-07-28",
        }
        meta_2026 = {
            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
            "io.modelcontextprotocol/clientCapabilities": {},
        }

        async with (
            sm.run(),
            httpx2.AsyncClient(
                transport=transport, base_url="http://localhost:8765"
            ) as client,
        ):
            discover_resp = await client.post(
                "/mcp",
                headers={**headers, "Mcp-Method": "server/discover"},
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "server/discover",
                    "params": {"_meta": meta_2026},
                },
            )
            assert discover_resp.status_code == 200
            discover_data = discover_resp.json()
            assert "2026-07-28" in discover_data["result"]["supportedVersions"]
            assert (
                discover_data["result"]["capabilities"]["tools"]["listChanged"] is True
            )

            listen_resp = await client.post(
                "/mcp",
                headers={**headers, "Mcp-Method": "subscriptions/listen"},
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "subscriptions/listen",
                    "params": {
                        "notifications": {"toolsListChanged": True},
                        "_meta": meta_2026,
                    },
                },
            )
            assert listen_resp.status_code == 200
            assert listen_resp.headers["content-type"].startswith("text/event-stream")

            ack_payload = None
            for line in listen_resp.text.splitlines():
                if line.startswith("data: "):
                    ack_payload = json.loads(line[len("data: ") :])
                    break

            assert ack_payload is not None
            assert ack_payload["method"] == "notifications/subscriptions/acknowledged"
            assert (
                ack_payload["params"]["_meta"]["io.modelcontextprotocol/subscriptionId"]
                == 2
            )
