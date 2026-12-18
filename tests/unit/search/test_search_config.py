"""Tests for search configuration system."""

import json
import os
import tempfile
from unittest.mock import patch

from search.config import (
    RerankerConfig,
    SearchConfig,
    SearchConfigManager,
    get_search_config,
)


class TestSearchConfig:
    """Test SearchConfig class."""

    def test_default_values(self):
        """Test default configuration values."""
        config = SearchConfig()

        assert config.search_mode.default_mode == "hybrid"
        assert config.search_mode.enable_hybrid is True
        assert config.search_mode.bm25_weight == 0.35  # Benchmark-verified optimal
        assert config.search_mode.dense_weight == 0.65  # Benchmark-verified optimal
        assert config.performance.use_parallel_search is True

    def test_to_dict_conversion(self):
        """Test conversion to dictionary."""
        config = SearchConfig()
        config_dict = config.to_dict()

        assert isinstance(config_dict, dict)
        # Check nested structure (v0.8.0+)
        assert "search_mode" in config_dict
        assert isinstance(config_dict["search_mode"], dict)
        assert config_dict["search_mode"]["default_mode"] == "hybrid"
        assert config_dict["search_mode"]["enable_hybrid"] is True

    def test_from_dict_creation(self):
        """Test creation from dictionary."""
        data = {
            "default_search_mode": "semantic",
            "bm25_weight": 0.3,
            "dense_weight": 0.7,
        }

        config = SearchConfig.from_dict(data)
        assert config.search_mode.default_mode == "semantic"
        assert config.search_mode.bm25_weight == 0.3
        assert config.search_mode.dense_weight == 0.7
        assert config.search_mode.enable_hybrid is True  # Default value

    def test_from_dict_embedding_dimension_is_derived_not_configured(self):
        """embedding.dimension is not a real user-settable value - it is
        overwritten from MODEL_REGISTRY[model_name] by
        _apply_model_registry_dimension on every from_dict/save_config call
        (2026-08-06 config-liveness audit, D1). A hand-edited JSON value must
        never survive: feeding dimension=1 alongside a real registry model
        name must yield that model's true dimension, not 1.
        """
        data = {
            "embedding": {
                "model_name": "BAAI/bge-m3",  # registry dimension: 1024
                "dimension": 1,
            }
        }

        config = SearchConfig.from_dict(data)
        assert config.embedding.dimension == 1024

    def test_from_dict_embedding_dimension_unmodified_without_registry_model(self):
        """Negative control for the derivation above: an unrecognized
        model_name has no MODEL_REGISTRY entry, so
        _apply_model_registry_dimension is a no-op and the supplied value
        passes through unchanged - proving the previous test's override is
        the registry lookup firing, not from_dict discarding dimension
        unconditionally.
        """
        data = {
            "embedding": {
                "model_name": "not-a-registered-model",
                "dimension": 1,
            }
        }

        config = SearchConfig.from_dict(data)
        assert config.embedding.dimension == 1


class TestSearchConfigManager:
    """Test SearchConfigManager class."""

    def setup_method(self):
        """Set up test fixtures."""
        import search.config as config_module

        # Kept settings live at module level (they must survive manager
        # resets), so each test starts without any.
        config_module._last_file_layers.clear()
        self.temp_dir = tempfile.mkdtemp()
        self.config_file = os.path.join(self.temp_dir, "test_config.json")

    def test_load_default_config(self):
        """Test loading default configuration."""
        manager = SearchConfigManager(self.config_file)
        config = manager.load_config()

        assert isinstance(config, SearchConfig)
        assert config.search_mode.default_mode == "hybrid"

    def test_load_from_file(self):
        """Test loading configuration from file."""
        # Create test config file
        test_config = {
            "default_search_mode": "bm25",
            "bm25_weight": 0.5,
            "enable_hybrid_search": False,
        }

        with open(self.config_file, "w") as f:
            json.dump(test_config, f)

        # Load config
        manager = SearchConfigManager(self.config_file)
        config = manager.load_config()

        assert config.search_mode.default_mode == "bm25"
        assert config.search_mode.bm25_weight == 0.5
        assert config.search_mode.enable_hybrid is False

    def test_environment_overrides(self):
        """Test environment variable overrides."""
        with patch.dict(
            os.environ,
            {
                "CLAUDE_SEARCH_MODE": "semantic",
                "CLAUDE_ENABLE_HYBRID": "false",
                "CLAUDE_BM25_WEIGHT": "0.8",
            },
        ):
            manager = SearchConfigManager(self.config_file)
            config = manager.load_config()

            assert config.search_mode.default_mode == "semantic"
            assert config.search_mode.enable_hybrid is False
            assert config.search_mode.bm25_weight == 0.8

    def test_save_config(self):
        """Test saving configuration."""
        config = SearchConfig()
        config.search_mode.default_mode = "bm25"
        config.search_mode.bm25_weight = 0.7

        manager = SearchConfigManager(self.config_file)
        manager.save_config(config)

        # Verify file was created
        assert os.path.exists(self.config_file)

        # Verify content (nested structure v0.8.0+)
        with open(self.config_file) as f:
            saved_data = json.load(f)

        assert "search_mode" in saved_data
        assert isinstance(saved_data["search_mode"], dict)
        assert saved_data["search_mode"]["default_mode"] == "bm25"
        assert saved_data["search_mode"]["bm25_weight"] == 0.7

    def test_save_config_syncs_cache_mtime(self):
        """save_config must update _config_mtime so the next load_config() short-circuits."""
        manager = SearchConfigManager(self.config_file)
        config = manager.load_config()
        config.search_mode.bm25_weight = 0.99

        manager.save_config(config)

        # Cache mtime must match the on-disk mtime after save
        disk_mtime = os.path.getmtime(self.config_file)
        assert manager._config_mtime == disk_mtime, (
            "save_config must sync _config_mtime to the post-write disk mtime"
        )

        # And the next load_config() must return the cached object (no re-parse)
        second = manager.load_config()
        assert second is config, (
            "load_config after save_config should return the cached object, "
            "not a fresh parse from disk"
        )

    def test_vanished_config_file_keeps_last_loaded_settings(self, caplog):
        """A config file that disappears mid-session (e.g. a USB volume drop) must
        not silently revert the live settings to dataclass defaults."""
        model = "codefuse-ai/F2LLM-v2-0.6B"
        with open(self.config_file, "w") as f:
            json.dump({"embedding": {"model_name": model}}, f)
        manager = SearchConfigManager(self.config_file)
        assert manager.load_config().embedding.model_name == model

        os.remove(self.config_file)
        with caplog.at_level("WARNING", logger="search.config"):
            kept = manager.load_config()

        assert kept.embedding.model_name == model
        warnings = [r for r in caplog.records if r.levelname == "WARNING"]
        assert len(warnings) == 1
        assert "last-loaded" in warnings[0].getMessage()

        # The cache holds while the file stays gone: no repeated warning.
        caplog.clear()
        with caplog.at_level("WARNING", logger="search.config"):
            assert manager.load_config() is kept
        assert not caplog.records

    def test_config_file_reappearing_reloads(self):
        """When the vanished file returns, its contents win over the kept settings."""
        old_model = "codefuse-ai/F2LLM-v2-0.6B"
        new_model = "BAAI/bge-m3"
        with open(self.config_file, "w") as f:
            json.dump({"embedding": {"model_name": old_model}}, f)
        manager = SearchConfigManager(self.config_file)
        manager.load_config()
        os.remove(self.config_file)
        assert manager.load_config().embedding.model_name == old_model

        with open(self.config_file, "w") as f:
            json.dump({"embedding": {"model_name": new_model}}, f)
        os.utime(self.config_file, (1_700_000_000, 1_700_000_000))

        assert manager.load_config().embedding.model_name == new_model

    def test_vanished_config_survives_manager_reset(self, caplog, monkeypatch):
        """The kept settings must outlive the singleton reset that every
        switch_project / index_directory performs (invalidate_config_caches sets
        search.config._config_manager = None), or a drive drop after any project
        switch silently reverts the model to the default."""
        import search.config as config_module

        model = "codefuse-ai/F2LLM-v2-0.6B"
        with open(self.config_file, "w") as f:
            json.dump({"embedding": {"model_name": model}}, f)
        monkeypatch.setattr(config_module, "_config_manager", None)
        config_module.get_config_manager(self.config_file).load_config()

        monkeypatch.setattr(config_module, "_config_manager", None)
        os.remove(self.config_file)
        with caplog.at_level("WARNING", logger="search.config"):
            kept = config_module.get_config_manager(self.config_file).load_config()

        assert kept.embedding.model_name == model
        warnings = [r for r in caplog.records if r.levelname == "WARNING"]
        assert len(warnings) == 1
        assert "last-loaded" in warnings[0].getMessage()

    def test_vanished_config_after_save_keeps_saved_settings(self):
        """A file that vanishes after save_config must restore what was saved,
        not the settings loaded before the save."""
        loaded_model = "codefuse-ai/F2LLM-v2-0.6B"
        saved_model = "BAAI/bge-m3"
        with open(self.config_file, "w") as f:
            json.dump({"embedding": {"model_name": loaded_model}}, f)
        manager = SearchConfigManager(self.config_file)
        config = manager.load_config()
        config.embedding.model_name = saved_model
        manager.save_config(config)

        os.remove(self.config_file)
        fresh = SearchConfigManager(self.config_file).load_config()

        assert fresh.embedding.model_name == saved_model

    def test_vanished_config_after_first_save_keeps_saved_settings(self):
        """With no load before the save, a vanish must still restore the saved
        settings rather than the defaults."""
        saved_model = "codefuse-ai/F2LLM-v2-0.6B"
        config = SearchConfig()
        config.embedding.model_name = saved_model
        SearchConfigManager(self.config_file).save_config(config)

        os.remove(self.config_file)
        fresh = SearchConfigManager(self.config_file).load_config()

        assert fresh.embedding.model_name == saved_model

    def test_vanished_config_prefers_kept_settings_over_template(self, caplog):
        """When only the real file vanishes, the committed .example template next
        to it must not replace the kept settings without a word."""
        kept_model = "codefuse-ai/F2LLM-v2-0.6B"
        with open(self.config_file, "w") as f:
            json.dump({"embedding": {"model_name": kept_model}}, f)
        with open(self.config_file + ".example", "w") as f:
            json.dump({"embedding": {"model_name": "BAAI/bge-m3"}}, f)
        manager = SearchConfigManager(self.config_file)
        manager.load_config()

        os.remove(self.config_file)
        with caplog.at_level("WARNING", logger="search.config"):
            kept = manager.load_config()

        assert kept.embedding.model_name == kept_model
        warnings = [r for r in caplog.records if r.levelname == "WARNING"]
        assert len(warnings) == 1
        assert "last-loaded" in warnings[0].getMessage()

    def test_template_only_install_reloads_without_warning(self, caplog):
        """With no real file ever written, the template is the config: loading it
        again must not report a vanished file."""
        template_model = "codefuse-ai/F2LLM-v2-0.6B"
        with open(self.config_file + ".example", "w") as f:
            json.dump({"embedding": {"model_name": template_model}}, f)
        manager = SearchConfigManager(self.config_file)
        assert manager.load_config().embedding.model_name == template_model

        fresh = SearchConfigManager(self.config_file)
        with caplog.at_level("WARNING", logger="search.config"):
            assert fresh.load_config().embedding.model_name == template_model
        assert not [r for r in caplog.records if r.levelname == "WARNING"]

    def test_config_file_vanishing_between_exists_and_stat(self):
        """A file that disappears after exists() and before stat() must be
        treated as missing, not raise FileNotFoundError out of load_config."""
        from pathlib import Path

        model = "codefuse-ai/F2LLM-v2-0.6B"
        with open(self.config_file, "w") as f:
            json.dump({"embedding": {"model_name": model}}, f)
        manager = SearchConfigManager(self.config_file)
        manager.load_config()
        os.remove(self.config_file)

        target = Path(self.config_file)
        real_exists = Path.exists

        stale_checks = [True, True]

        def stale_exists(path, *args, **kwargs):
            # The file is gone, but the existence checks made before stat()
            # (template fallback, then mtime) still saw it.
            if path == target and stale_checks:
                return stale_checks.pop()
            return real_exists(path, *args, **kwargs)

        with patch.object(Path, "exists", stale_exists):
            kept = manager.load_config()

        assert kept.embedding.model_name == model

    def test_unreadable_config_path_falls_back_to_kept_settings(self):
        """A drive drop can make exists()/stat() raise errors other than "not
        found" (access denied, I/O, device not ready). Those must reach the
        kept-settings fallback, not escape load_config."""
        from pathlib import Path

        model = "codefuse-ai/F2LLM-v2-0.6B"
        with open(self.config_file, "w") as f:
            json.dump({"embedding": {"model_name": model}}, f)
        manager = SearchConfigManager(self.config_file)
        manager.load_config()

        target = Path(self.config_file)
        real_stat = Path.stat

        def denied_stat(path, *args, **kwargs):
            if path == target:
                raise PermissionError(13, "Access is denied", str(path))
            return real_stat(path, *args, **kwargs)

        with patch.object(Path, "stat", denied_stat):
            kept = manager.load_config()

        assert kept.embedding.model_name == model

    def test_config_that_stats_but_cannot_be_opened_keeps_settings(self, caplog):
        """stat() can succeed while open() is refused (a lock or ACL change);
        the kept settings apply, with one warning."""
        import builtins

        model = "codefuse-ai/F2LLM-v2-0.6B"
        with open(self.config_file, "w") as f:
            json.dump({"embedding": {"model_name": model}}, f)
        manager = SearchConfigManager(self.config_file)
        manager.load_config()
        os.utime(self.config_file, (1_700_000_000, 1_700_000_000))

        real_open = builtins.open
        target = os.path.abspath(self.config_file)

        def denied_open(file, *args, **kwargs):
            if os.path.abspath(str(file)) == target:
                raise PermissionError(13, "Access is denied", str(file))
            return real_open(file, *args, **kwargs)

        with (
            patch.object(builtins, "open", denied_open),
            caplog.at_level("WARNING", logger="search.config"),
        ):
            kept = manager.load_config()

        assert kept.embedding.model_name == model
        warnings = [r for r in caplog.records if r.levelname == "WARNING"]
        assert len(warnings) == 1
        assert "last-loaded" in warnings[0].getMessage()

    def test_cache_hit_does_not_resolve_the_config_path(self):
        """load_config runs per file and per query; its cache-hit path must stay
        a stat(), without a Path.resolve() (a CreateFile round trip on Windows)."""
        from pathlib import Path

        with open(self.config_file, "w") as f:
            json.dump({"embedding": {"model_name": "BAAI/bge-m3"}}, f)
        manager = SearchConfigManager(self.config_file)
        first = manager.load_config()

        with patch.object(Path, "resolve", autospec=True) as mock_resolve:
            assert manager.load_config() is first

        mock_resolve.assert_not_called()

    def test_kept_settings_are_per_config_file(self):
        """A manager for another config file never receives this file's kept
        settings: with no previous parse of its own it falls back to defaults."""
        model = "codefuse-ai/F2LLM-v2-0.6B"
        with open(self.config_file, "w") as f:
            json.dump({"embedding": {"model_name": model}}, f)
        SearchConfigManager(self.config_file).load_config()

        other_file = os.path.join(self.temp_dir, "other_config.json")
        loaded = SearchConfigManager(other_file).load_config()

        assert loaded.embedding.model_name == SearchConfig().embedding.model_name

    def test_auto_mode_detection(self):
        """Test automatic search mode detection."""
        # Create config with auto mode
        test_config = {"default_search_mode": "auto"}
        with open(self.config_file, "w") as f:
            json.dump(test_config, f)

        manager = SearchConfigManager(self.config_file)

        # Text-heavy query should suggest BM25
        mode = manager.get_search_mode_for_query("find error message text")
        assert mode == "bm25"

        # Code structure query should suggest semantic
        mode = manager.get_search_mode_for_query("find class definition")
        assert mode == "semantic"

        # Generic query should default to hybrid
        mode = manager.get_search_mode_for_query("database connection")
        assert mode == "hybrid"

    def test_explicit_mode_override(self):
        """Test explicit mode override."""
        # Create config with auto mode
        test_config = {"default_search_mode": "auto"}
        with open(self.config_file, "w") as f:
            json.dump(test_config, f)

        manager = SearchConfigManager(self.config_file)

        # Explicit mode should override auto-detection
        mode = manager.get_search_mode_for_query(
            "find error message", explicit_mode="semantic"
        )
        assert mode == "semantic"

        # Auto mode should fall back to detection
        mode = manager.get_search_mode_for_query(
            "find error message", explicit_mode="auto"
        )
        assert mode == "bm25"


class TestDefaultConfigPath:
    """Test default config path discovery."""

    def test_default_path_uses_claude_code_search(self):
        """Test that default path uses .claude_code_search directory."""
        # Create manager without explicit config_file
        mgr = SearchConfigManager()

        # Should use .claude_code_search, not .claude-context-mcp
        assert (
            ".claude_code_search" in mgr.config_file
            or "search_config.json" in mgr.config_file
        )
        assert ".claude-context-mcp" not in mgr.config_file

    def test_config_path_fallback_order(self, monkeypatch, tmp_path):
        """Test config path discovery fallback order.

        Candidates are anchored to the repo root (not process cwd) since 2026-07-09 --
        a cwd-relative resolution let ``search_config.json`` silently miss whenever the
        MCP server or a script was launched from outside the repo root, one of the
        contributing defects behind the EmbeddingGemma-fallback incident (see
        project_search_config_guard memory note). Patch ``CONFIG_PATH_CANDIDATES``
        itself to point at an isolated tmp dir so this test doesn't depend on (or
        pollute) the real repo's search_config.json, and to prove cwd no longer
        matters.
        """
        import search.config as config_module
        import search.config_paths as config_paths_module

        fake_repo_config = str(tmp_path / "search_config.json")
        monkeypatch.setattr(
            config_paths_module,
            "CONFIG_PATH_CANDIDATES",
            [
                fake_repo_config,
                str(tmp_path / ".search_config.json"),
                str(tmp_path / "storage" / "search_config.json"),
            ],
        )

        original_dir = os.getcwd()
        other_dir = tempfile.mkdtemp()
        try:
            # Reset global config manager to ensure clean state
            config_module._config_manager = None

            # No config files exist - should return first candidate
            mgr = SearchConfigManager()
            assert mgr.config_file == fake_repo_config

            # Create the repo-root candidate - should be preferred
            with open(fake_repo_config, "w") as f:
                json.dump({"default_search_mode": "bm25"}, f)

            # Reset manager to pick up new file
            config_module._config_manager = None
            mgr2 = SearchConfigManager()
            assert mgr2.config_file == fake_repo_config

            # Changing cwd must NOT change resolution -- this is the behavior the
            # repo-root anchoring guarantees.
            os.chdir(other_dir)
            config_module._config_manager = None
            mgr3 = SearchConfigManager()
            assert mgr3.config_file == fake_repo_config
        finally:
            os.chdir(original_dir)
            # Reset global state
            config_module._config_manager = None

    def test_config_persistence_to_storage_location(self, tmp_path):
        """Test saving config to storage directory."""

        # Use temporary storage path instead of production directory
        storage_path = tmp_path / "test_search_config.json"

        mgr = SearchConfigManager(config_file=str(storage_path))
        cfg = mgr.load_config()
        cfg.embedding.model_name = "BAAI/bge-m3"
        cfg.search_mode.default_mode = "semantic"
        mgr.save_config(cfg)

        # Verify file exists
        assert storage_path.exists()

        # Load in new manager
        mgr2 = SearchConfigManager(config_file=str(storage_path))
        cfg2 = mgr2.load_config()
        assert cfg2.embedding.model_name == "BAAI/bge-m3"
        assert cfg2.search_mode.default_mode == "semantic"

        # tmp_path cleanup is automatic via pytest fixture


def test_global_config_functions():
    """Test global configuration functions."""
    config = get_search_config()
    assert isinstance(config, SearchConfig)

    # Test helper functions
    from search.config import get_default_search_mode, is_hybrid_search_enabled

    assert isinstance(is_hybrid_search_enabled(), bool)
    assert get_default_search_mode() in ["hybrid", "semantic", "bm25", "auto"]


def test_graph_enhanced_config_round_trip():
    """Test GraphEnhancedConfig serialization and deserialization."""
    from search.config import GraphEnhancedConfig, SearchConfig

    # Create config with custom graph_enhanced settings
    graph_config = GraphEnhancedConfig(
        centrality_method="betweenness",
        centrality_alpha=0.5,
        centrality_annotation=False,
        centrality_reranking=True,
    )
    config = SearchConfig(graph_enhanced=graph_config)

    # Serialize to dict
    config_dict = config.to_dict()
    assert "graph_enhanced" in config_dict
    assert config_dict["graph_enhanced"]["centrality_method"] == "betweenness"
    assert config_dict["graph_enhanced"]["centrality_alpha"] == 0.5
    assert config_dict["graph_enhanced"]["centrality_annotation"] is False
    assert config_dict["graph_enhanced"]["centrality_reranking"] is True

    # Deserialize from dict (nested format)
    config2 = SearchConfig.from_dict(config_dict)
    assert config2.graph_enhanced.centrality_method == "betweenness"
    assert config2.graph_enhanced.centrality_alpha == 0.5
    assert config2.graph_enhanced.centrality_annotation is False
    assert config2.graph_enhanced.centrality_reranking is True


def test_graph_enhanced_config_legacy_keys():
    """Test GraphEnhancedConfig with legacy flat-key format."""
    from search.config import SearchConfig

    # Legacy flat format (pre-v0.8.0)
    legacy_dict = {
        "centrality_method": "degree",
        "centrality_alpha": 0.2,
        "centrality_annotation": False,
        "centrality_reranking": True,
        "embedding_model_name": "BAAI/bge-m3",  # Other legacy keys
    }

    config = SearchConfig.from_dict(legacy_dict)
    assert config.graph_enhanced.centrality_method == "degree"
    assert config.graph_enhanced.centrality_alpha == 0.2
    assert config.graph_enhanced.centrality_annotation is False
    assert config.graph_enhanced.centrality_reranking is True


# ---------------------------------------------------------------------------
# Regression tests added to lock in the de/serialization unification:
# - no defaults drift between SearchConfig() and from_dict({})
# - lossless to_dict → from_dict round-trip
# - env-var overrides apply over a nested config file
# ---------------------------------------------------------------------------


def test_defaults_consistency():
    """SearchConfig() and from_dict({}) must produce identical field values.

    Guards against defaults drift between the dataclass defaults and the
    (now-removed) hard-coded literals that were in from_dict.
    """
    import dataclasses

    from search.config import SearchConfig

    direct = SearchConfig()
    from_empty = SearchConfig.from_dict({})

    for sub_name in SearchConfig._SUBCONFIG_FIELDS:
        direct_sub = getattr(direct, sub_name)
        loaded_sub = getattr(from_empty, sub_name)
        assert dataclasses.asdict(direct_sub) == dataclasses.asdict(loaded_sub), (
            f"Defaults mismatch in sub-config '{sub_name}': "
            f"SearchConfig() != from_dict({{}})"
        )


def test_round_trip_lossless():
    """to_dict() → from_dict() must be identity for a fully-populated config.

    Verifies that to_dict includes every field (including previously-omitted ones
    like parent_retrieval, output.source_order_output, graph_enhanced boost block).
    """
    import dataclasses

    from search.config import SearchConfig

    original = SearchConfig()
    restored = SearchConfig.from_dict(original.to_dict())

    for sub_name in SearchConfig._SUBCONFIG_FIELDS:
        orig_sub = getattr(original, sub_name)
        rest_sub = getattr(restored, sub_name)
        assert dataclasses.asdict(orig_sub) == dataclasses.asdict(rest_sub), (
            f"Round-trip mismatch in sub-config '{sub_name}': "
            f"to_dict → from_dict produced different values"
        )


def test_to_dict_includes_all_subconfigs():
    """to_dict must include every sub-config, including parent_retrieval."""
    from search.config import SearchConfig

    result = SearchConfig().to_dict()

    for sub_name in SearchConfig._SUBCONFIG_FIELDS:
        assert sub_name in result, f"to_dict missing sub-config '{sub_name}'"
        assert isinstance(result[sub_name], dict), (
            f"to_dict['{sub_name}'] should be a dict"
        )

    # Previously-omitted specific fields
    assert "source_order_output" in result["output"]
    assert "centrality_bm25_boost" in result["graph_enhanced"]
    assert "enabled" in result["parent_retrieval"]


def test_env_override_applies_over_nested_file(tmp_path):
    """CLAUDE_* env overrides must apply over a nested JSON config file.

    Previously the flat env keys were silently ignored when the config file
    was in nested format (the nested branch never read flat keys).
    """
    import json
    import os
    from unittest.mock import patch

    from search.config import SearchConfigManager

    # Write a nested config file
    config_file = tmp_path / "search_config.json"
    config_file.write_text(json.dumps({"search_mode": {"default_mode": "hybrid"}}))

    with patch.dict(os.environ, {"CLAUDE_SEARCH_MODE": "bm25"}):
        manager = SearchConfigManager(config_file=str(config_file))
        config = manager.load_config()

    # Env must have overridden the file value
    assert config.search_mode.default_mode == "bm25"


def test_reranker_dedupe_split_blocks_default_and_flat_alias():
    """Q1 toggle: defaults to True; legacy flat key maps into the nested schema."""
    assert RerankerConfig().dedupe_split_blocks is True

    config = SearchConfig.from_dict({"reranker_dedupe_split_blocks": False})
    assert config.reranker.dedupe_split_blocks is False

    restored = SearchConfig.from_dict(config.to_dict())
    assert restored.reranker.dedupe_split_blocks is False


def test_reranker_single_pass_default_and_flat_alias():
    """Q3 toggle: defaults to False; flat key maps into the nested schema."""
    assert RerankerConfig().single_pass is False

    config = SearchConfig.from_dict({"reranker_single_pass": True})
    assert config.reranker.single_pass is True

    restored = SearchConfig.from_dict(config.to_dict())
    assert restored.reranker.single_pass is True


def test_reranker_instruction_default_and_flat_alias():
    """Defaults to ''; flat key maps into the nested schema and round-trips.

    Only GenerativeReranker reads this field — see search/neural_reranker.py.
    """
    assert RerankerConfig().instruction == ""

    config = SearchConfig.from_dict({"reranker_instruction": "custom instruction"})
    assert config.reranker.instruction == "custom instruction"

    restored = SearchConfig.from_dict(config.to_dict())
    assert restored.reranker.instruction == "custom instruction"


def test_reranker_instruction_env_override(tmp_path):
    """CLAUDE_RERANKER_INSTRUCTION must override the nested config value."""
    from search.config import SearchConfigManager

    config_file = tmp_path / "search_config.json"
    config_file.write_text(json.dumps({"reranker": {"instruction": ""}}))

    with patch.dict(os.environ, {"CLAUDE_RERANKER_INSTRUCTION": "env instruction"}):
        manager = SearchConfigManager(config_file=str(config_file))
        config = manager.load_config()

    assert config.reranker.instruction == "env instruction"


def test_reranker_doc_max_chars_default_and_flat_alias():
    """Defaults to 4000 (GenerativeReranker's pointwise budget); flat key round-trips."""
    assert RerankerConfig().doc_max_chars == 4000

    config = SearchConfig.from_dict({"reranker_doc_max_chars": 2500})
    assert config.reranker.doc_max_chars == 2500

    restored = SearchConfig.from_dict(config.to_dict())
    assert restored.reranker.doc_max_chars == 2500


def test_reranker_listwise_doc_max_chars_default_and_flat_alias():
    """Defaults to 1000 (JinaRerankerV3's shared-context budget); flat key round-trips."""
    assert RerankerConfig().listwise_doc_max_chars == 1000

    config = SearchConfig.from_dict({"reranker_listwise_doc_max_chars": 500})
    assert config.reranker.listwise_doc_max_chars == 500

    restored = SearchConfig.from_dict(config.to_dict())
    assert restored.reranker.listwise_doc_max_chars == 500


def test_reranker_listwise_dtype_default_and_flat_alias():
    """Defaults to "auto" (checkpoint bf16 — zero behavior change); flat key
    round-trips. "fp32" is the opt-in determinism setting."""
    assert RerankerConfig().listwise_dtype == "auto"

    config = SearchConfig.from_dict({"reranker_listwise_dtype": "fp32"})
    assert config.reranker.listwise_dtype == "fp32"

    restored = SearchConfig.from_dict(config.to_dict())
    assert restored.reranker.listwise_dtype == "fp32"


def test_reranker_listwise_dtype_choices_validation():
    """listwise_dtype carries a choices spec for validate_field_value."""
    from search.config import validate_field_value

    assert validate_field_value(RerankerConfig, "listwise_dtype", "fp32") is None
    error = validate_field_value(RerankerConfig, "listwise_dtype", "float64")
    assert error is not None and "listwise_dtype" in error


def test_reranker_listwise_attention_backend_default_and_flat_alias():
    """Defaults to "cudnn" (ADR-0088, the kernel the 2026-10-19 canon was
    measured on); flat key round-trips. "default" (torch's own dispatch) is
    the pre-10-19 canon kernel, kept selectable."""
    assert RerankerConfig().listwise_attention_backend == "cudnn"

    config = SearchConfig.from_dict({"reranker_listwise_attention_backend": "default"})
    assert config.reranker.listwise_attention_backend == "default"

    restored = SearchConfig.from_dict(config.to_dict())
    assert restored.reranker.listwise_attention_backend == "default"


def test_reranker_listwise_attention_backend_choices_validation():
    """Only the four SDPA arms are accepted; "flash" is not offered (absent on
    Windows builds, and never part of the A/B)."""
    from search.config import validate_field_value

    assert (
        validate_field_value(RerankerConfig, "listwise_attention_backend", "math")
        is None
    )
    error = validate_field_value(RerankerConfig, "listwise_attention_backend", "flash")
    assert error is not None and "listwise_attention_backend" in error


def test_query_expansion_defaults():
    """QueryExpansionConfig defaults: opt-in, BM25-only, 2 concepts, 0.5 discount."""
    from search.config import QueryExpansionConfig

    cfg = QueryExpansionConfig()
    assert cfg.enabled is False
    assert cfg.variants_path == ""
    assert cfg.max_variants == 2
    assert cfg.variant_weight_discount == 0.5
    assert cfg.apply_to_bm25 is True
    assert cfg.apply_to_dense is False


def test_query_expansion_flat_aliases_and_roundtrip():
    """Flat keys map into the nested query_expansion sub-config and round-trip."""
    config = SearchConfig.from_dict(
        {
            "query_expansion_enabled": True,
            "query_expansion_max_variants": 3,
            "query_expansion_weight_discount": 0.25,
            "query_expansion_apply_to_dense": True,
        }
    )
    assert config.query_expansion.enabled is True
    assert config.query_expansion.max_variants == 3
    assert config.query_expansion.variant_weight_discount == 0.25
    assert config.query_expansion.apply_to_dense is True

    restored = SearchConfig.from_dict(config.to_dict())
    assert restored.query_expansion.enabled is True
    assert restored.query_expansion.max_variants == 3
    assert restored.query_expansion.variant_weight_discount == 0.25
    assert restored.query_expansion.apply_to_dense is True


def test_query_expansion_in_to_dict():
    """to_dict() serializes the query_expansion sub-config automatically."""
    config_dict = SearchConfig().to_dict()
    assert "query_expansion" in config_dict
    assert config_dict["query_expansion"]["enabled"] is False


def test_reranker_doc_max_chars_env_override(tmp_path):
    """CLAUDE_RERANKER_DOC_MAX_CHARS must override the nested config value."""
    from search.config import SearchConfigManager

    config_file = tmp_path / "search_config.json"
    config_file.write_text(json.dumps({"reranker": {"doc_max_chars": 4000}}))

    with patch.dict(os.environ, {"CLAUDE_RERANKER_DOC_MAX_CHARS": "3000"}):
        manager = SearchConfigManager(config_file=str(config_file))
        config = manager.load_config()

    assert config.reranker.doc_max_chars == 3000


def test_reranker_listwise_doc_max_chars_env_override(tmp_path):
    """CLAUDE_RERANKER_LISTWISE_DOC_MAX_CHARS must override the nested config value."""
    from search.config import SearchConfigManager

    config_file = tmp_path / "search_config.json"
    config_file.write_text(json.dumps({"reranker": {"listwise_doc_max_chars": 1000}}))

    with patch.dict(os.environ, {"CLAUDE_RERANKER_LISTWISE_DOC_MAX_CHARS": "750"}):
        manager = SearchConfigManager(config_file=str(config_file))
        config = manager.load_config()

    assert config.reranker.listwise_doc_max_chars == 750


def test_reranker_listwise_dtype_env_override(tmp_path):
    """CLAUDE_RERANKER_LISTWISE_DTYPE must override the nested config value."""
    from search.config import SearchConfigManager

    config_file = tmp_path / "search_config.json"
    config_file.write_text(json.dumps({"reranker": {"listwise_dtype": "auto"}}))

    with patch.dict(os.environ, {"CLAUDE_RERANKER_LISTWISE_DTYPE": "fp32"}):
        manager = SearchConfigManager(config_file=str(config_file))
        config = manager.load_config()

    assert config.reranker.listwise_dtype == "fp32"


# ---------------------------------------------------------------------------
# Per-project overrides layer (ADR-0014): search_overrides.json in the active
# project's storage dir is deep-merged over the global file; env still wins.
# ---------------------------------------------------------------------------


def _write_overrides(storage_dir, overrides, **extra):
    """Write a search_overrides.json into *storage_dir* and return its path."""
    from search.config import PROJECT_OVERRIDES_FILENAME

    storage_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "probe_version": "1",
        "generated_at": "2026-07-29T00:00:00",
        "overrides": overrides,
        "reasons": {},
        "observations": [],
    }
    payload.update(extra)
    path = storage_dir / PROJECT_OVERRIDES_FILENAME
    path.write_text(json.dumps(payload))
    return path


class TestProjectOverrides:
    """search_overrides.json merge layer in SearchConfigManager.load_config."""

    def _manager(self, tmp_path, global_config=None):
        config_file = tmp_path / "search_config.json"
        config_file.write_text(json.dumps(global_config or {}))
        from search.config import SearchConfigManager

        return SearchConfigManager(config_file=str(config_file))

    def test_no_active_project_is_baseline(self, tmp_path, monkeypatch):
        """With no active project dir, load_config behaves exactly as before."""
        import search.config as config_module

        monkeypatch.setattr(config_module, "_active_project_storage_dir", None)
        manager = self._manager(tmp_path, {"performance": {"max_chunking_workers": 10}})
        config = manager.load_config()

        assert config.performance.max_chunking_workers == 10
        assert manager.get_active_overrides_meta() is None

    def test_overrides_merge_over_global_file(self, tmp_path, monkeypatch):
        import search.config as config_module

        storage = tmp_path / "project_storage"
        _write_overrides(
            storage,
            {
                "performance": {"max_chunking_workers": 12},
                "reranker": {"batch_size": 8},
            },
        )
        monkeypatch.setattr(config_module, "_active_project_storage_dir", str(storage))

        manager = self._manager(tmp_path, {"performance": {"max_chunking_workers": 8}})
        config = manager.load_config()

        assert config.performance.max_chunking_workers == 12
        assert config.reranker.batch_size == 8
        # Untouched sibling fields keep their global/default values
        assert config.performance.use_parallel_search is True

    def test_env_wins_over_project_overrides(self, tmp_path, monkeypatch):
        """Precedence: env > per-project overrides > global file > defaults."""
        import search.config as config_module

        storage = tmp_path / "project_storage"
        _write_overrides(storage, {"performance": {"max_chunking_workers": 12}})
        monkeypatch.setattr(config_module, "_active_project_storage_dir", str(storage))

        with patch.dict(os.environ, {"CLAUDE_MAX_CHUNKING_WORKERS": "3"}):
            config = self._manager(tmp_path).load_config()

        assert config.performance.max_chunking_workers == 3

    def test_overrides_meta_provenance(self, tmp_path, monkeypatch):
        import search.config as config_module

        storage = tmp_path / "project_storage"
        path = _write_overrides(
            storage,
            {
                "performance": {"max_chunking_workers": 12},
                "reranker": {"batch_size": 8},
            },
        )
        monkeypatch.setattr(config_module, "_active_project_storage_dir", str(storage))

        meta = self._manager(tmp_path).get_active_overrides_meta()

        assert meta is not None
        assert meta["path"] == str(path)
        assert meta["probe_version"] == "1"
        assert meta["generated_at"] == "2026-07-29T00:00:00"
        assert meta["keys"] == [
            "performance.max_chunking_workers",
            "reranker.batch_size",
        ]

    def test_hand_edit_hot_reloads_without_new_manager(self, tmp_path, monkeypatch):
        import search.config as config_module

        storage = tmp_path / "project_storage"
        path = _write_overrides(storage, {"performance": {"max_chunking_workers": 12}})
        monkeypatch.setattr(config_module, "_active_project_storage_dir", str(storage))

        manager = self._manager(tmp_path)
        assert manager.load_config().performance.max_chunking_workers == 12

        _write_overrides(storage, {"performance": {"max_chunking_workers": 6}})
        # Force a distinct mtime — same-second writes can otherwise collide.
        os.utime(path, (os.path.getmtime(path) + 10, os.path.getmtime(path) + 10))

        assert manager.load_config().performance.max_chunking_workers == 6

    def test_project_switch_invalidates_cache(self, tmp_path, monkeypatch):
        """Changing the active storage dir applies the new project's overrides."""
        import search.config as config_module

        storage_a = tmp_path / "project_a"
        storage_b = tmp_path / "project_b"
        _write_overrides(storage_a, {"performance": {"max_chunking_workers": 12}})
        _write_overrides(storage_b, {"performance": {"max_chunking_workers": 2}})

        monkeypatch.setattr(
            config_module, "_active_project_storage_dir", str(storage_a)
        )
        manager = self._manager(tmp_path)
        assert manager.load_config().performance.max_chunking_workers == 12

        config_module.set_active_project_storage_dir(storage_b)
        assert manager.load_config().performance.max_chunking_workers == 2

        # Detaching drops the layer entirely (back to global/defaults).
        config_module.set_active_project_storage_dir(None)
        assert manager.load_config().performance.max_chunking_workers != 2

    def test_env_escape_hatch_disables_layer(self, tmp_path, monkeypatch):
        import search.config as config_module

        storage = tmp_path / "project_storage"
        _write_overrides(storage, {"performance": {"max_chunking_workers": 12}})
        monkeypatch.setattr(config_module, "_active_project_storage_dir", str(storage))

        with patch.dict(os.environ, {"CLAUDE_DISABLE_PROJECT_OVERRIDES": "1"}):
            manager = self._manager(tmp_path)
            config = manager.load_config()
            meta = manager.get_active_overrides_meta()

        assert config.performance.max_chunking_workers == 8  # dataclass default
        assert meta is None

    def test_global_flag_escape_hatch_and_no_self_enable(self, tmp_path, monkeypatch):
        """performance.enable_project_overrides=false in the GLOBAL file disables
        the layer, and the overrides file cannot re-enable itself."""
        import search.config as config_module

        storage = tmp_path / "project_storage"
        _write_overrides(
            storage,
            {
                "performance": {
                    "max_chunking_workers": 12,
                    "enable_project_overrides": True,
                }
            },
        )
        monkeypatch.setattr(config_module, "_active_project_storage_dir", str(storage))

        manager = self._manager(
            tmp_path, {"performance": {"enable_project_overrides": False}}
        )

        assert manager.load_config().performance.max_chunking_workers == 8
        assert manager.get_active_overrides_meta() is None

    def test_malformed_overrides_file_recovered(self, tmp_path, monkeypatch):
        """Malformed overrides JSON: warn + skip the layer, global config loads."""
        import search.config as config_module
        from search.config import PROJECT_OVERRIDES_FILENAME

        storage = tmp_path / "project_storage"
        storage.mkdir()
        (storage / PROJECT_OVERRIDES_FILENAME).write_text("{not valid json")
        monkeypatch.setattr(config_module, "_active_project_storage_dir", str(storage))

        manager = self._manager(tmp_path, {"performance": {"max_chunking_workers": 10}})

        assert manager.load_config().performance.max_chunking_workers == 10
        assert manager.get_active_overrides_meta() is None

    def test_overrides_wrong_type_recovered(self, tmp_path, monkeypatch):
        """'overrides' being a non-object skips the layer instead of crashing."""
        import search.config as config_module
        from search.config import PROJECT_OVERRIDES_FILENAME

        storage = tmp_path / "project_storage"
        storage.mkdir()
        (storage / PROJECT_OVERRIDES_FILENAME).write_text(
            json.dumps({"probe_version": "1", "overrides": ["not", "a", "dict"]})
        )
        monkeypatch.setattr(config_module, "_active_project_storage_dir", str(storage))

        manager = self._manager(tmp_path)
        manager.load_config()

        assert manager.get_active_overrides_meta() is None

    def test_dotted_keys_flattening(self):
        from search.config import _dotted_keys

        assert _dotted_keys(
            {
                "performance": {"max_chunking_workers": 12, "enable_fp16": True},
                "output": {},
            }
        ) == [
            "output",
            "performance.enable_fp16",
            "performance.max_chunking_workers",
        ]

    def test_save_config_does_not_promote_override_into_global_file(
        self, tmp_path, monkeypatch
    ):
        """save_config must not write the active project's overridden field
        back into the global config file (Phase 1b, ADR-0018 follow-on).

        Every load_config() -> mutate -> save_config() handler (e.g.
        handle_configure_search_mode) would otherwise silently promote a
        per-project override into the global file the moment any *other*
        field is saved.
        """
        import search.config as config_module

        storage = tmp_path / "project_storage"
        _write_overrides(storage, {"search_mode": {"bm25_weight": 0.9}})
        monkeypatch.setattr(config_module, "_active_project_storage_dir", str(storage))

        manager = self._manager(tmp_path, {"search_mode": {"bm25_weight": 0.5}})
        config = manager.load_config()
        assert config.search_mode.bm25_weight == 0.9  # override applied in-memory

        # Mutate an unrelated field and save, mirroring what a config-writing
        # MCP handler does.
        config.performance.max_chunking_workers = 99
        manager.save_config(config)

        on_disk = json.loads((tmp_path / "search_config.json").read_text())
        assert on_disk["performance"]["max_chunking_workers"] == 99
        # The override must NOT have been promoted into the global file --
        # it keeps the global file's own pre-existing value.
        assert on_disk["search_mode"]["bm25_weight"] == 0.5

    def test_save_config_prunes_override_absent_from_global_file(
        self, tmp_path, monkeypatch
    ):
        """When the global file never set the overridden field at all, saving
        omits it entirely rather than writing the project-scoped value."""
        import search.config as config_module

        storage = tmp_path / "project_storage"
        _write_overrides(storage, {"search_mode": {"bm25_weight": 0.9}})
        monkeypatch.setattr(config_module, "_active_project_storage_dir", str(storage))

        # Global file has a search_mode section but never sets bm25_weight.
        manager = self._manager(tmp_path, {"search_mode": {"rrf_k_parameter": 60}})
        config = manager.load_config()
        assert config.search_mode.bm25_weight == 0.9

        manager.save_config(config)

        on_disk = json.loads((tmp_path / "search_config.json").read_text())
        assert "bm25_weight" not in on_disk["search_mode"]

    def test_save_config_unchanged_when_no_overrides_active(
        self, tmp_path, monkeypatch
    ):
        """With no active project overrides, save_config behaves exactly as
        before Phase 1b -- the pruning guard is a no-op."""
        import search.config as config_module

        monkeypatch.setattr(config_module, "_active_project_storage_dir", None)

        manager = self._manager(tmp_path, {"search_mode": {"bm25_weight": 0.5}})
        config = manager.load_config()
        assert manager.get_active_overrides_meta() is None

        config.search_mode.bm25_weight = 0.42
        manager.save_config(config)

        on_disk = json.loads((tmp_path / "search_config.json").read_text())
        assert on_disk["search_mode"]["bm25_weight"] == 0.42


# ---------------------------------------------------------------------------
# search_config.json.example must cover the full dataclass field surface --
# commit 84046622 claimed this but nothing enforced it, which is exactly how
# the missing performance.enable_project_overrides key went unnoticed.
# ---------------------------------------------------------------------------


# The two model fields are deliberately allowed to diverge in value between
# the dataclass default and search_config.json.example (ADR-0022 / Phase 2):
# .example is the portable template for arbitrary hardware, the dataclass
# default targets this workstation. Key presence is still required for both.
_MODEL_VALUE_EXEMPT_FIELDS = {
    ("embedding", "model_name"),
    ("reranker", "model_name"),
}


def test_example_config_covers_full_dataclass_surface():
    """search_config.json.example's keys and values must match the dataclass
    surface exactly, apart from the two model fields' values.

    Bidirectional (ADR-0022): a stray/renamed key in the example survives a
    one-directional 'missing' check just as easily as a field silently
    dropped from the example would -- the same class of gap that let
    'performance.enable_project_overrides' go missing from the shipped
    template despite being a real, load-bearing field. Value parity guards
    against the dataclass defaults quietly drifting away from the documented
    template (the exact divergence Phase 2 found and fixed for 19 fields).
    """
    import dataclasses
    import json

    from search.config import SearchConfig
    from search.config_paths import _REPO_ROOT

    example_path = _REPO_ROOT / "search_config.json.example"
    assert example_path.exists(), f"missing {example_path}"

    example = json.loads(example_path.read_text())

    # Every declared sub-config must have a top-level section in the example.
    assert set(SearchConfig._SUBCONFIG_FIELDS) == set(example.keys()), (
        "search_config.json.example top-level sections don't match "
        "SearchConfig._SUBCONFIG_FIELDS"
    )

    default_config = SearchConfig()
    value_mismatches = []

    for section_name in SearchConfig._SUBCONFIG_FIELDS:
        subconfig_type = SearchConfig._SUBCONFIG_TYPES[section_name]
        field_names = {f.name for f in dataclasses.fields(subconfig_type)}
        example_keys = set(example[section_name].keys())

        missing = field_names - example_keys
        stray = example_keys - field_names
        assert not missing and not stray, (
            f"search_config.json.example['{section_name}'] keys diverge from "
            f"{subconfig_type.__name__}'s fields -- missing {sorted(missing)}, "
            f"stray (renamed/removed?) {sorted(stray)}"
        )

        default_section = getattr(default_config, section_name)
        for field_name in field_names:
            if (section_name, field_name) in _MODEL_VALUE_EXEMPT_FIELDS:
                continue
            default_value = getattr(default_section, field_name)
            example_value = example[section_name][field_name]
            if default_value != example_value:
                value_mismatches.append(
                    f"  {section_name}.{field_name}: dataclass default "
                    f"{default_value!r} != example {example_value!r}"
                )

    assert not value_mismatches, (
        "search_config.json.example value(s) diverge from the dataclass "
        "default (see ADR-0022 / Phase 2 default alignment):\n"
        + "\n".join(value_mismatches)
    )


# ---------------------------------------------------------------------------
# SearchConfig.requires_rebuild (D7)
# ---------------------------------------------------------------------------

# tests/unit/evaluation/test_arm_overrides.py already exercises this predicate
# thoroughly (all 13 construction-baked keys, live-field negatives, mixed
# touched sets) via evaluation.arm_overrides.requires_rebuild, which is now a
# thin delegator to this staticmethod. These tests pin the predicate directly
# at its own layer -- SearchConfig -- so a future decoupling of that delegator
# (e.g. arm_overrides growing its own logic again) can't silently leave
# SearchConfig.requires_rebuild itself uncovered.


def test_requires_rebuild_true_for_construction_baked_key():
    assert SearchConfig.requires_rebuild({"reranker.doc_max_chars": 4000}) is True


def test_requires_rebuild_false_for_live_key():
    assert SearchConfig.requires_rebuild({"reranker.top_k_candidates": 50}) is False


def test_requires_rebuild_empty_is_false():
    assert SearchConfig.requires_rebuild({}) is False


def test_requires_rebuild_true_if_any_touched_key_is_baked():
    """A mix of live and baked keys must still trigger -- the caller (an MCP
    config handler) needs a rebuild if *any* touched field demands one, not
    only when every touched field does."""
    assert (
        SearchConfig.requires_rebuild(
            {"reranker.top_k_candidates": 50, "reranker.doc_max_chars": 4000}
        )
        is True
    )


def test_requires_rebuild_ignores_malformed_keys():
    """A key with no '.' (or an unrecognized section) never matches
    _CONSTRUCTION_BAKED_FIELDS -- requires_rebuild does not validate, per its
    own docstring; callers needing a hard failure on a bad key (e.g.
    arm_overrides.validate_overrides) do that separately, before calling
    this."""
    assert SearchConfig.requires_rebuild({"not_dotted": 1}) is False
    assert SearchConfig.requires_rebuild({"nonexistent_section.field": 1}) is False


class TestF2LLM1p7BRegistryEntry:
    """``codefuse-ai/F2LLM-v2-1.7B`` (2026-10-19): the first 2048-d entry.

    The benchmark legs select the embedder with ``CLAUDE_EMBEDDING_MODEL``
    alone, so everything downstream (dimension, per-model index dir, VRAM
    estimate) must derive from the registry row.
    """

    NAME = "codefuse-ai/F2LLM-v2-1.7B"

    def test_dimension_synced_from_registry_on_from_dict(self):
        config = SearchConfig.from_dict(
            {"embedding": {"model_name": self.NAME, "dimension": 1}}
        )
        assert config.embedding.dimension == 2048

    def test_model_slug_and_index_dir_are_distinct_from_the_0p6b(self):
        from search.config import get_model_slug
        from search.storage_layout import build_model_dir_name

        slug = get_model_slug(self.NAME)
        assert slug == "f2llm-v2-1.7b"
        dir_name = build_model_dir_name("proj", "deadbeef", slug, 2048)
        assert dir_name == "proj_deadbeef_f2llm-v2-1.7b_2048d"
        assert dir_name != build_model_dir_name(
            "proj", "deadbeef", get_model_slug("codefuse-ai/F2LLM-v2-0.6B"), 1024
        )

    def test_vram_estimate_parses_to_the_declared_3p5_gb(self):
        from embeddings.embedder import parse_vram_gb_from_registry

        assert parse_vram_gb_from_registry(self.NAME) == 3.5

    def test_env_var_selects_the_model_and_its_dimension(self, monkeypatch, tmp_path):
        monkeypatch.setenv("CLAUDE_EMBEDDING_MODEL", self.NAME)
        manager = SearchConfigManager(str(tmp_path / "search_config.json"))
        config = manager.load_config()
        assert config.embedding.model_name == self.NAME
        assert config.embedding.dimension == 2048


class TestLoadForStorage:
    """SearchConfigManager.load_for_storage: one project's config, no global state."""

    @staticmethod
    def _manager(tmp_path, global_config=None):
        from search.config import SearchConfigManager

        config_file = tmp_path / "search_config.json"
        if global_config is not None:
            config_file.write_text(json.dumps(global_config))
        return SearchConfigManager(config_file=str(config_file))

    def test_applies_that_storage_dirs_overrides(self, tmp_path):
        storage = tmp_path / "storage"
        _write_overrides(storage, {"call_graph": {"rust_scip": True}})
        manager = self._manager(tmp_path, {"call_graph": {"rust_scip": False}})

        assert manager.load_for_storage(storage).call_graph.rust_scip is True

    def test_matches_load_config_with_that_dir_active(self, tmp_path, monkeypatch):
        import search.config as config_module

        storage = tmp_path / "storage"
        _write_overrides(storage, {"performance": {"max_chunking_workers": 12}})
        manager = self._manager(tmp_path, {"performance": {"max_chunking_workers": 3}})

        loaded = manager.load_for_storage(storage)
        monkeypatch.setattr(config_module, "_active_project_storage_dir", str(storage))

        assert loaded.to_dict() == manager.load_config().to_dict()

    def test_leaves_the_active_project_alone(self, tmp_path, monkeypatch):
        import search.config as config_module

        monkeypatch.setattr(config_module, "_active_project_storage_dir", None)
        storage = tmp_path / "storage"
        _write_overrides(storage, {"call_graph": {"rust_scip": True}})
        manager = self._manager(tmp_path, {})

        manager.load_for_storage(storage)

        assert config_module.get_active_project_storage_dir() is None
        assert manager.get_active_overrides_meta() is None

    def test_empty_storage_dir_does_not_fall_back_to_the_active_project(
        self, tmp_path, monkeypatch
    ):
        import search.config as config_module

        active = tmp_path / "active"
        _write_overrides(active, {"call_graph": {"rust_scip": True}})
        monkeypatch.setattr(config_module, "_active_project_storage_dir", str(active))
        manager = self._manager(tmp_path, {})

        assert manager.load_for_storage("").call_graph.rust_scip is False

    def test_env_escape_hatch_disables_the_layer(self, tmp_path):
        storage = tmp_path / "storage"
        _write_overrides(storage, {"call_graph": {"rust_scip": True}})
        manager = self._manager(tmp_path, {})

        with patch.dict(os.environ, {"CLAUDE_DISABLE_PROJECT_OVERRIDES": "1"}):
            assert manager.load_for_storage(storage).call_graph.rust_scip is False

    def test_global_switch_disables_the_layer(self, tmp_path):
        storage = tmp_path / "storage"
        _write_overrides(storage, {"call_graph": {"rust_scip": True}})
        manager = self._manager(
            tmp_path, {"performance": {"enable_project_overrides": False}}
        )

        assert manager.load_for_storage(storage).call_graph.rust_scip is False

    def test_missing_config_file_falls_back_to_the_template(self, tmp_path):
        (tmp_path / "search_config.json.example").write_text(
            json.dumps({"call_graph": {"rust_scip": True}})
        )
        manager = self._manager(tmp_path)

        assert manager.load_for_storage(tmp_path / "none").call_graph.rust_scip is True

    def test_malformed_config_file_gives_defaults(self, tmp_path):
        config_file = tmp_path / "search_config.json"
        config_file.write_text("{not valid json")
        manager = self._manager(tmp_path)

        assert manager.load_for_storage(tmp_path / "none").call_graph.rust_scip is False
