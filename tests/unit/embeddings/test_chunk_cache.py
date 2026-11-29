"""Unit tests for ChunkEmbeddingCache (persistent content-hash embedding cache)."""

import logging

import numpy as np
import pytest

from embeddings import chunk_cache as chunk_cache_module
from embeddings.chunk_cache import ChunkEmbeddingCache, PassKind


_PROV = "v1|device=cpu|dtype=fp32|backend=pytorch"


def _vec(dim: int, value: float) -> np.ndarray:
    return np.full(dim, value, dtype=np.float32)


class TestKeyFor:
    """key_for() must be a pure, deterministic hash of the assembled content."""

    def test_deterministic(self):
        content = "some assembled embedding content"
        assert ChunkEmbeddingCache.key_for(content) == ChunkEmbeddingCache.key_for(
            content
        )

    def test_different_content_different_key(self):
        assert ChunkEmbeddingCache.key_for("a") != ChunkEmbeddingCache.key_for("b")

    def test_key_is_32_hex_chars(self):
        # 128-bit truncated SHA-256 -> 32 hex chars.
        key = ChunkEmbeddingCache.key_for("anything")
        assert len(key) == 32
        int(key, 16)  # raises ValueError if not valid hex


class TestSaveLoadRoundTrip:
    def test_round_trip_bit_identical(self, tmp_path):
        cache_path = tmp_path / "chunk_embeddings.bin"
        cache = ChunkEmbeddingCache(
            cache_path, model_name="BAAI/bge-m3", dimension=4, provenance=_PROV
        )

        vectors = {
            "a" * 32: _vec(4, 1.0),
            "b" * 32: _vec(4, 2.5),
            "c" * 32: np.array([0.1, -0.2, 0.3, -0.4], dtype=np.float32),
        }
        for key, vec in vectors.items():
            cache.put(key, vec)
        cache.save(set(vectors.keys()), pass_kind=PassKind.FULL)

        reloaded = ChunkEmbeddingCache(
            cache_path, model_name="BAAI/bge-m3", dimension=4, provenance=_PROV
        )
        for key, vec in vectors.items():
            got = reloaded.get(key)
            assert got is not None
            assert np.array_equal(got, vec)

    def test_missing_file_starts_empty(self, tmp_path):
        cache_path = tmp_path / "does_not_exist.bin"
        cache = ChunkEmbeddingCache(
            cache_path, model_name="BAAI/bge-m3", dimension=4, provenance=_PROV
        )
        assert cache.get_stats()["cache_size"] == 0
        assert cache.get("anything" * 4) is None

    def test_model_name_mismatch_starts_empty(self, tmp_path):
        cache_path = tmp_path / "chunk_embeddings.bin"
        key = ChunkEmbeddingCache.key_for("some content")
        cache = ChunkEmbeddingCache(
            cache_path, model_name="model-a", dimension=4, provenance=_PROV
        )
        cache.put(key, _vec(4, 1.0))
        cache.save({key}, pass_kind=PassKind.FULL)

        reloaded = ChunkEmbeddingCache(
            cache_path, model_name="model-b", dimension=4, provenance=_PROV
        )
        assert reloaded.get_stats()["cache_size"] == 0

    def test_dimension_mismatch_starts_empty(self, tmp_path):
        cache_path = tmp_path / "chunk_embeddings.bin"
        key = ChunkEmbeddingCache.key_for("some content")
        cache = ChunkEmbeddingCache(
            cache_path, model_name="BAAI/bge-m3", dimension=4, provenance=_PROV
        )
        cache.put(key, _vec(4, 1.0))
        cache.save({key}, pass_kind=PassKind.FULL)

        reloaded = ChunkEmbeddingCache(
            cache_path, model_name="BAAI/bge-m3", dimension=8, provenance=_PROV
        )
        assert reloaded.get_stats()["cache_size"] == 0

    def test_corrupt_file_starts_empty_no_exception(self, tmp_path):
        cache_path = tmp_path / "chunk_embeddings.bin"
        cache_path.write_bytes(b"not a valid cache file at all")

        # Must not raise despite the garbage payload.
        cache = ChunkEmbeddingCache(
            cache_path, model_name="BAAI/bge-m3", dimension=4, provenance=_PROV
        )
        assert cache.get_stats()["cache_size"] == 0

    def test_truncated_file_starts_empty_no_exception(self, tmp_path):
        cache_path = tmp_path / "chunk_embeddings.bin"
        key = ChunkEmbeddingCache.key_for("some content")
        good = ChunkEmbeddingCache(
            cache_path, model_name="BAAI/bge-m3", dimension=4, provenance=_PROV
        )
        good.put(key, _vec(4, 1.0))
        good.save({key}, pass_kind=PassKind.FULL)

        # Truncate the saved file mid-record.
        data = cache_path.read_bytes()
        cache_path.write_bytes(data[: len(data) - 3])

        reloaded = ChunkEmbeddingCache(
            cache_path, model_name="BAAI/bge-m3", dimension=4, provenance=_PROV
        )
        assert reloaded.get_stats()["cache_size"] == 0

    def test_save_failure_does_not_raise(self, tmp_path, caplog):
        # Point the cache at a path whose parent cannot be created (a file,
        # not a directory), forcing save() to hit its except branch.
        blocker = tmp_path / "blocker"
        blocker.write_text("i am a file, not a directory")
        cache_path = blocker / "chunk_embeddings.bin"

        cache = ChunkEmbeddingCache(
            cache_path, model_name="BAAI/bge-m3", dimension=4, provenance=_PROV
        )
        cache.put("k" * 32, _vec(4, 1.0))
        with caplog.at_level(logging.WARNING):
            cache.save({"k" * 32}, pass_kind=PassKind.FULL)

        assert "Failed to save chunk embedding cache" in caplog.text
        assert not cache_path.exists()


class TestProvenance:
    """The header must record the numerics that produced its vectors."""

    def test_provenance_mismatch_starts_empty(self, tmp_path):
        cache_path = tmp_path / "chunk_embeddings.bin"
        key = ChunkEmbeddingCache.key_for("some content")
        cache = ChunkEmbeddingCache(
            cache_path, model_name="BAAI/bge-m3", dimension=4, provenance=_PROV
        )
        cache.put(key, _vec(4, 1.0))
        cache.save({key}, pass_kind=PassKind.FULL)

        reloaded = ChunkEmbeddingCache(
            cache_path,
            model_name="BAAI/bge-m3",
            dimension=4,
            provenance="v1|device=cuda|dtype=fp16|backend=pytorch",
        )
        assert reloaded.get_stats()["cache_size"] == 0

    def test_v1_header_rejected(self, tmp_path, caplog):
        import struct

        cache_path = tmp_path / "chunk_embeddings.bin"
        name_bytes = b"BAAI/bge-m3"
        # Hand-pack the pre-provenance v1 format: magic + <IIII> header
        # (version, dimension, entry_count, model_name_len) + model name,
        # zero records. v2 adds a fifth field (provenance_len) the v1 reader
        # never wrote.
        data = b"CHNK" + struct.pack("<IIII", 1, 4, 0, len(name_bytes)) + name_bytes
        cache_path.write_bytes(data)

        with caplog.at_level("INFO"):
            cache = ChunkEmbeddingCache(
                cache_path, model_name="BAAI/bge-m3", dimension=4, provenance=_PROV
            )
        assert cache.get_stats()["cache_size"] == 0
        assert "unsupported format version 1" in caplog.text


class TestEviction:
    def test_live_keys_always_survive(self, tmp_path):
        cache_path = tmp_path / "chunk_embeddings.bin"
        cache = ChunkEmbeddingCache(
            cache_path,
            model_name="BAAI/bge-m3",
            dimension=4,
            provenance=_PROV,
            max_entries=2,
        )
        cache.put("a" * 32, _vec(4, 1.0))
        cache.put("b" * 32, _vec(4, 2.0))
        cache.put("c" * 32, _vec(4, 3.0))

        # live_keys includes all 3, exceeding the cap of 2 -> cap is exceeded
        # rather than dropping a live key.
        live_keys = {"a" * 32, "b" * 32, "c" * 32}
        cache.save(live_keys, pass_kind=PassKind.FULL)

        reloaded = ChunkEmbeddingCache(
            cache_path,
            model_name="BAAI/bge-m3",
            dimension=4,
            provenance=_PROV,
            max_entries=2,
        )
        assert reloaded.get("a" * 32) is not None
        assert reloaded.get("b" * 32) is not None
        assert reloaded.get("c" * 32) is not None

    def test_non_live_lru_evicted_down_to_cap(self, tmp_path):
        cache_path = tmp_path / "chunk_embeddings.bin"
        cache = ChunkEmbeddingCache(
            cache_path,
            model_name="BAAI/bge-m3",
            dimension=4,
            provenance=_PROV,
            max_entries=2,
        )
        # Insert 3 keys, oldest first; only "c" is live this run.
        cache.put("a" * 32, _vec(4, 1.0))
        cache.put("b" * 32, _vec(4, 2.0))
        cache.put("c" * 32, _vec(4, 3.0))
        cache.save({"c" * 32}, pass_kind=PassKind.FULL)

        assert cache.get_stats()["cache_size"] <= 2
        reloaded = ChunkEmbeddingCache(
            cache_path,
            model_name="BAAI/bge-m3",
            dimension=4,
            provenance=_PROV,
            max_entries=2,
        )
        # "c" (live) must survive; "a" (oldest, non-live) should be the first evicted.
        assert reloaded.get("c" * 32) is not None
        assert reloaded.get("a" * 32) is None


class TestAutoEvictionCap:
    """max_entries=0 (the default) sizes the cap from live_keys, not a fixed floor.

    Each test monkeypatches the module constants to small values so the
    three branches of the formula (2x-live-keys, the entry floor, and the
    byte clamp) can each be forced to bind without allocating huge arrays.
    """

    def test_floor_dominates_when_live_keys_small(self, tmp_path, monkeypatch):
        monkeypatch.setattr(chunk_cache_module, "_AUTO_MIN_ENTRIES", 5)
        monkeypatch.setattr(chunk_cache_module, "_AUTO_MAX_BYTES", 10 * 1024 * 1024)
        cache_path = tmp_path / "chunk_embeddings.bin"
        cache = ChunkEmbeddingCache(
            cache_path, model_name="BAAI/bge-m3", dimension=4, provenance=_PROV
        )
        for i in range(10):
            cache.put(f"{i:032d}", _vec(4, float(i)))
        # 1 live key -> 2x-live (2) is below the floor (5).
        cache.save({f"{0:032d}"}, pass_kind=PassKind.FULL)
        assert cache.get_stats()["cache_size"] == 5

    def test_scales_with_live_keys_above_floor(self, tmp_path, monkeypatch):
        monkeypatch.setattr(chunk_cache_module, "_AUTO_MIN_ENTRIES", 2)
        monkeypatch.setattr(chunk_cache_module, "_AUTO_MAX_BYTES", 10 * 1024 * 1024)
        cache_path = tmp_path / "chunk_embeddings.bin"
        cache = ChunkEmbeddingCache(
            cache_path, model_name="BAAI/bge-m3", dimension=4, provenance=_PROV
        )
        for i in range(20):
            cache.put(f"{i:032d}", _vec(4, float(i)))
        live = {f"{i:032d}" for i in range(8)}
        # 2x-live (16) dominates the floor (2).
        cache.save(live, pass_kind=PassKind.FULL)
        assert cache.get_stats()["cache_size"] == 16

    def test_byte_clamp_binds_below_the_floor(self, tmp_path, monkeypatch):
        monkeypatch.setattr(chunk_cache_module, "_AUTO_MIN_ENTRIES", 2_000)
        # record_bytes = 16 + 4*4 = 32 -> clamp to 5 entries regardless of
        # the (much larger) floor.
        monkeypatch.setattr(chunk_cache_module, "_AUTO_MAX_BYTES", 5 * 32)
        cache_path = tmp_path / "chunk_embeddings.bin"
        cache = ChunkEmbeddingCache(
            cache_path, model_name="BAAI/bge-m3", dimension=4, provenance=_PROV
        )
        for i in range(20):
            cache.put(f"{i:032d}", _vec(4, float(i)))
        live = {f"{i:032d}" for i in range(10)}
        # The clamp is max(live_count, byte_budget) = max(10, 5) = 10, well
        # under max(2*live, floor) = 2000 -- live keys never get evicted.
        cache.save(live, pass_kind=PassKind.FULL)
        assert cache.get_stats()["cache_size"] == 10


class TestFullPassFlag:
    """save(..., pass_kind=PassKind.INCREMENTAL) must not apply the entries-based cap that is
    only sound when live_keys is the whole project's authoritative set (a
    full index) -- see _evict's docstring. A partial pass (incremental
    update, community-summary refresh) touches only a handful of chunks, and
    naively applying the same 2x-live-keys formula would collapse a cache
    built by prior full passes down to roughly twice that handful.
    """

    def test_partial_pass_preserves_cache_pass_kind_would_shrink(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(chunk_cache_module, "_AUTO_MIN_ENTRIES", 10)
        # record_bytes = 16 + 4*4 = 32; size the byte ceiling to exactly fit
        # the pre-populated 50-entry cache, so a pass_kind=PassKind.INCREMENTAL save is a no-op.
        monkeypatch.setattr(chunk_cache_module, "_AUTO_MAX_BYTES", 50 * 32)
        cache_path = tmp_path / "chunk_embeddings.bin"
        cache = ChunkEmbeddingCache(
            cache_path, model_name="BAAI/bge-m3", dimension=4, provenance=_PROV
        )
        for i in range(50):
            cache.put(f"{i:032d}", _vec(4, float(i)))
        # Only 2 keys are "live" this run -- a partial pass touching a
        # handful of chunks out of a much larger, previously-built cache.
        live = {f"{0:032d}", f"{1:032d}"}

        cache.save(live, pass_kind=PassKind.INCREMENTAL)
        assert cache.get_stats()["cache_size"] == 50  # byte cap only -> untouched

    def test_pass_kind_with_same_live_keys_shrinks_to_entries_cap(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(chunk_cache_module, "_AUTO_MIN_ENTRIES", 10)
        monkeypatch.setattr(chunk_cache_module, "_AUTO_MAX_BYTES", 50 * 32)
        cache_path = tmp_path / "chunk_embeddings.bin"
        cache = ChunkEmbeddingCache(
            cache_path, model_name="BAAI/bge-m3", dimension=4, provenance=_PROV
        )
        for i in range(50):
            cache.put(f"{i:032d}", _vec(4, float(i)))
        live = {f"{0:032d}", f"{1:032d}"}

        # Default pass_kind=PassKind.FULL applies the entries-based cap -- correct
        # only when live_keys really is the whole project, which the same
        # 2-key live set here is not; contrast with the partial-pass test above.
        cache.save(live, pass_kind=PassKind.FULL)
        assert cache.get_stats()["cache_size"] == 10  # min(max(2*2, floor=10), 50)

    def test_partial_pass_byte_cap_floored_at_loaded_size(self, tmp_path, monkeypatch):
        """Regression guard: a project big enough to hit the 32 MiB byte cap
        (e.g. 23,748 chunks at 1024d -> 8160-entry cap) must not have an
        incremental (pass_kind=PassKind.INCREMENTAL) run collapse its cache down to that
        cap. The cap only bounds *growth* beyond what was already on disk at
        load time -- it must never evict entries the last full pass wrote.
        """
        monkeypatch.setattr(chunk_cache_module, "_AUTO_MIN_ENTRIES", 10)
        cache_path = tmp_path / "chunk_embeddings.bin"
        cache = ChunkEmbeddingCache(
            cache_path, model_name="BAAI/bge-m3", dimension=4, provenance=_PROV
        )
        for i in range(50):
            cache.put(f"{i:032d}", _vec(4, float(i)))
        all_keys = {f"{i:032d}" for i in range(50)}
        cache.save(all_keys, pass_kind=PassKind.FULL)

        # Reopen (simulating the next indexing run), as an incremental pass
        # would: _loaded_count must reflect the 50 entries just persisted.
        cache = ChunkEmbeddingCache(
            cache_path, model_name="BAAI/bge-m3", dimension=4, provenance=_PROV
        )
        assert cache.get_stats()["cache_size"] == 50
        new_keys = {"a" * 32, "b" * 32}
        for key in new_keys:
            cache.put(key, _vec(4, 99.0))

        # Byte cap sized to only 20 records -- far below the 50 already on
        # disk. Without the loaded-size floor this collapses to 20.
        monkeypatch.setattr(chunk_cache_module, "_AUTO_MAX_BYTES", 20 * 32)
        cache.save(new_keys, pass_kind=PassKind.INCREMENTAL)

        assert cache.get_stats()["cache_size"] == 50, (
            "partial-pass byte cap must not evict below the size loaded from disk"
        )

        # Reload once more to confirm the newly-put keys actually survived
        # the eviction (not just that the count happens to match).
        cache = ChunkEmbeddingCache(
            cache_path, model_name="BAAI/bge-m3", dimension=4, provenance=_PROV
        )
        for key in new_keys:
            assert cache.get(key) is not None, f"{key} should survive the partial pass"

    def test_partial_pass_cap_prefers_project_entry_count_over_loaded_size(
        self, tmp_path, monkeypatch
    ):
        """project_entry_count, when supplied, floors the partial-pass byte
        cap instead of _loaded_count -- it's the more current source (e.g.
        CodeIndexManager.ntotal at cache-resolution time): a full pass
        between the load that set _loaded_count and this save can change
        the project's size, and _loaded_count alone could never reflect
        that. Deliberately set below the 50 entries on disk so the two
        floors disagree and this proves precedence, not just consistency.
        """
        monkeypatch.setattr(chunk_cache_module, "_AUTO_MIN_ENTRIES", 10)
        cache_path = tmp_path / "chunk_embeddings.bin"
        cache = ChunkEmbeddingCache(
            cache_path, model_name="BAAI/bge-m3", dimension=4, provenance=_PROV
        )
        for i in range(50):
            cache.put(f"{i:032d}", _vec(4, float(i)))
        all_keys = {f"{i:032d}" for i in range(50)}
        cache.save(all_keys, pass_kind=PassKind.FULL)

        cache = ChunkEmbeddingCache(
            cache_path,
            model_name="BAAI/bge-m3",
            dimension=4,
            provenance=_PROV,
            project_entry_count=30,
        )
        assert cache.get_stats()["cache_size"] == 50

        monkeypatch.setattr(chunk_cache_module, "_AUTO_MAX_BYTES", 5 * 32)
        live = {f"{0:032d}"}
        cache.save(live, pass_kind=PassKind.INCREMENTAL)

        assert cache.get_stats()["cache_size"] == 30, (
            "partial-pass cap should floor at project_entry_count (30), not "
            "the larger _loaded_count (50)"
        )


class TestGetStats:
    def test_hit_miss_counts(self, tmp_path):
        cache_path = tmp_path / "chunk_embeddings.bin"
        cache = ChunkEmbeddingCache(
            cache_path, model_name="BAAI/bge-m3", dimension=4, provenance=_PROV
        )
        cache.put("a" * 32, _vec(4, 1.0))

        assert cache.get("a" * 32) is not None
        assert cache.get("z" * 32) is None

        stats = cache.get_stats()
        assert stats["hits"] == 1
        assert stats["misses"] == 1
        assert stats["cache_size"] == 1

    def test_max_entries_zero_reports_auto(self, tmp_path):
        cache_path = tmp_path / "chunk_embeddings.bin"
        cache = ChunkEmbeddingCache(
            cache_path, model_name="BAAI/bge-m3", dimension=4, provenance=_PROV
        )
        assert cache.get_stats()["max_entries"] == "auto"


def _key(i: int) -> str:
    return f"{i:032x}"


def _write_lender(path, entries, *, model="BAAI/bge-m3", dimension=4, provenance=_PROV):
    """A cache file as another project's index run leaves it."""
    lender = ChunkEmbeddingCache(
        path, model_name=model, dimension=dimension, provenance=provenance
    )
    for key, vector in entries.items():
        lender.put(key, vector)
    lender.save(set(entries), pass_kind=PassKind.FULL)
    return path


class TestLenders:
    """Vectors copied from a cache lender (ADR-0094): read-only, bit-identical."""

    def _own(self, tmp_path, lenders, **kwargs):
        return ChunkEmbeddingCache(
            tmp_path / "own" / "chunk_embeddings.bin",
            model_name="BAAI/bge-m3",
            dimension=4,
            provenance=_PROV,
            lender_paths=lenders,
            **kwargs,
        )

    def test_borrowed_vector_is_identical_and_is_kept(self, tmp_path, monkeypatch):
        monkeypatch.setattr(chunk_cache_module, "_LENDER_MIN_MISSES", 2)
        vector = np.array([0.1, -0.2, 0.3, -0.4], dtype=np.float32)
        lender = _write_lender(
            tmp_path / "lender.bin", {_key(1): vector, _key(2): _vec(4, 2.0)}
        )
        own = self._own(tmp_path, [lender])
        assert own.get(_key(1)) is None
        assert own.get(_key(2)) is None

        found = own.borrow([_key(1), _key(2), _key(3)])

        assert sorted(found) == [_key(1), _key(2)]
        assert np.array_equal(found[_key(1)], vector)
        stats = own.get_stats()
        assert stats["borrowed"] == 2
        assert stats["hits"] == 2
        assert stats["misses"] == 0
        assert stats["lenders_opened"] == 1

        own.save({_key(1), _key(2)}, pass_kind=PassKind.FULL)
        alone = self._own(tmp_path, [])
        assert np.array_equal(alone.get(_key(1)), vector)

    def test_chunks_that_share_a_key_each_count_as_a_hit(self, tmp_path, monkeypatch):
        monkeypatch.setattr(chunk_cache_module, "_LENDER_MIN_MISSES", 1)
        lender = _write_lender(
            tmp_path / "lender.bin", {_key(1): _vec(4, 1.0), _key(2): _vec(4, 2.0)}
        )
        own = self._own(tmp_path, [lender])
        missed = [_key(1), _key(1), _key(2), _key(3)]
        for key in missed:
            assert own.get(key) is None

        found = own.borrow(missed)

        assert sorted(found) == [_key(1), _key(2)]
        stats = own.get_stats()
        assert (stats["hits"], stats["misses"], stats["borrowed"]) == (3, 1, 3)

    def test_lender_file_is_not_changed(self, tmp_path, monkeypatch):
        monkeypatch.setattr(chunk_cache_module, "_LENDER_MIN_MISSES", 1)
        lender = _write_lender(tmp_path / "lender.bin", {_key(1): _vec(4, 1.0)})
        before = (lender.read_bytes(), lender.stat().st_mtime_ns)
        own = self._own(tmp_path, [lender])

        own.borrow([_key(1)])
        own.save({_key(1)}, pass_kind=PassKind.FULL)

        assert (lender.read_bytes(), lender.stat().st_mtime_ns) == before

    def test_below_the_threshold_no_lender_is_opened(self, tmp_path, monkeypatch):
        monkeypatch.setattr(chunk_cache_module, "_LENDER_MIN_MISSES", 3)
        lender = _write_lender(tmp_path / "lender.bin", {_key(1): _vec(4, 1.0)})
        own = self._own(tmp_path, [lender])

        assert own.borrow([_key(1), _key(2)]) == {}
        assert own.get_stats()["lenders_opened"] == 0

    def test_second_lender_opens_only_for_what_the_first_lacks(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(chunk_cache_module, "_LENDER_MIN_MISSES", 1)
        first = _write_lender(tmp_path / "first.bin", {_key(1): _vec(4, 1.0)})
        second = _write_lender(
            tmp_path / "second.bin", {_key(1): _vec(4, 9.0), _key(2): _vec(4, 2.0)}
        )

        own = self._own(tmp_path, [first, second])
        assert sorted(own.borrow([_key(1)])) == [_key(1)]
        assert own.get_stats()["lenders_opened"] == 1

        own = self._own(tmp_path, [first, second])
        found = own.borrow([_key(1), _key(2)])
        assert own.get_stats()["lenders_opened"] == 2
        # The first lender that has a key supplies it.
        assert np.array_equal(found[_key(1)], _vec(4, 1.0))
        assert np.array_equal(found[_key(2)], _vec(4, 2.0))

    def test_unusable_lenders_are_skipped(self, tmp_path, monkeypatch):
        monkeypatch.setattr(chunk_cache_module, "_LENDER_MIN_MISSES", 1)
        entries = {_key(1): _vec(4, 1.0)}
        other_model = _write_lender(tmp_path / "m.bin", entries, model="other/model")
        other_prov = _write_lender(
            tmp_path / "p.bin", entries, provenance="v1|device=cpu|dtype=fp16"
        )
        other_dim = _write_lender(
            tmp_path / "d.bin", {_key(1): _vec(8, 1.0)}, dimension=8
        )
        truncated = _write_lender(tmp_path / "t.bin", entries)
        truncated.write_bytes(truncated.read_bytes()[:-3])
        missing = tmp_path / "missing.bin"
        good = _write_lender(tmp_path / "good.bin", entries)

        own = self._own(
            tmp_path, [other_model, other_prov, other_dim, truncated, missing, good]
        )

        assert sorted(own.borrow([_key(1)])) == [_key(1)]
        assert own.get_stats()["lenders_opened"] == 1

    def test_block_marker_stops_borrowing_until_a_full_save(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(chunk_cache_module, "_LENDER_MIN_MISSES", 1)
        lender = _write_lender(tmp_path / "lender.bin", {_key(1): _vec(4, 1.0)})
        marker = tmp_path / "own" / "chunk_cache_no_borrow.marker"
        marker.parent.mkdir(parents=True)
        marker.write_text("index clear\n", encoding="utf-8")

        own = self._own(tmp_path, [lender], borrow_block=marker)
        assert own.borrow([_key(1)]) == {}
        assert own.get_stats()["lenders_opened"] == 0

        own.save(set(), pass_kind=PassKind.INCREMENTAL)
        assert marker.exists()
        own.save(set(), pass_kind=PassKind.FULL)
        assert not marker.exists()

        again = self._own(tmp_path, [lender], borrow_block=marker)
        assert sorted(again.borrow([_key(1)])) == [_key(1)]

    @pytest.mark.parametrize(
        ("borrow", "expected"),
        [(True, ["lender.bin"]), (False, [])],
        ids=["borrow-on", "borrow-off"],
    )
    def test_resolver_passes_lenders_only_when_the_setting_is_on(
        self, tmp_path, monkeypatch, borrow, expected
    ):
        from unittest.mock import Mock

        from search.config import EmbeddingConfig

        cfg = Mock()
        cfg.embedding = EmbeddingConfig(chunk_cache_borrow=borrow)
        monkeypatch.setattr("search.config.get_search_config", lambda: cfg)
        asked: list[object] = []

        def fake_find(index_dir):
            asked.append(index_dir)
            return [tmp_path / "lender.bin"]

        monkeypatch.setattr("search.cache_lenders.find_cache_lenders", fake_find)
        embedder = Mock()
        embedder.get_embedding_provenance.return_value = _PROV

        cache = chunk_cache_module.resolve_chunk_cache(tmp_path, embedder)

        assert [p.name for p in cache._lender_paths] == expected
        assert asked == ([tmp_path] if borrow else [])
        assert cache._borrow_block == tmp_path / "chunk_cache_no_borrow.marker"

    def test_a_failed_full_save_keeps_the_block_marker(self, tmp_path, monkeypatch):
        marker = tmp_path / "chunk_cache_no_borrow.marker"
        marker.write_text("index clear\n", encoding="utf-8")
        blocker = tmp_path / "not_a_dir"
        blocker.write_text("x", encoding="utf-8")
        own = ChunkEmbeddingCache(
            blocker / "chunk_embeddings.bin",
            model_name="BAAI/bge-m3",
            dimension=4,
            provenance=_PROV,
            borrow_block=marker,
        )

        own.save(set(), pass_kind=PassKind.FULL)

        assert marker.exists()


class TestSaveWhileABorrowerReads:
    """On Windows ``os.replace`` fails while a borrower has the cache file open."""

    @staticmethod
    def _replace_that_fails(monkeypatch, failures):
        real_replace = chunk_cache_module.os.replace
        calls = []

        def replace(src, dst):
            calls.append(dst)
            if len(calls) <= failures:
                raise PermissionError(13, "The file is open in another process")
            real_replace(src, dst)

        monkeypatch.setattr(chunk_cache_module.os, "replace", replace)
        monkeypatch.setattr(chunk_cache_module.time, "sleep", lambda _secs: None)
        return calls

    def _cache(self, tmp_path):
        return ChunkEmbeddingCache(
            tmp_path / "chunk_embeddings.bin",
            model_name="BAAI/bge-m3",
            dimension=4,
            provenance=_PROV,
        )

    def test_save_waits_for_the_reader(self, tmp_path, monkeypatch):
        calls = self._replace_that_fails(monkeypatch, failures=3)
        cache = self._cache(tmp_path)
        cache.put(_key(1), _vec(4, 1.0))

        cache.save({_key(1)}, pass_kind=PassKind.FULL)

        assert len(calls) == 4
        assert np.array_equal(self._cache(tmp_path).get(_key(1)), _vec(4, 1.0))

    def test_save_gives_up_and_leaves_no_temporary_file(
        self, tmp_path, monkeypatch, caplog
    ):
        calls = self._replace_that_fails(monkeypatch, failures=1_000)
        cache = self._cache(tmp_path)
        cache.put(_key(1), _vec(4, 1.0))

        with caplog.at_level(logging.WARNING, logger=chunk_cache_module.__name__):
            cache.save({_key(1)}, pass_kind=PassKind.FULL)

        assert len(calls) == chunk_cache_module._REPLACE_TRIES
        assert list(tmp_path.iterdir()) == []
        assert "Failed to save chunk embedding cache" in caplog.text

    def test_clear_waits_for_the_reader_then_gives_up(self, tmp_path, monkeypatch):
        monkeypatch.setattr(chunk_cache_module.time, "sleep", lambda _secs: None)
        target = tmp_path / "chunk_embeddings.bin"
        target.write_bytes(b"x")
        real_unlink = type(target).unlink
        calls = []

        def unlink(self, *args, **kwargs):
            calls.append(self)
            if len(calls) <= failures:
                raise PermissionError(13, "The file is open in another process")
            real_unlink(self, *args, **kwargs)

        monkeypatch.setattr(type(target), "unlink", unlink)

        failures = 3
        chunk_cache_module.unlink_when_free(target)
        assert len(calls) == 4
        assert not target.exists()

        target.write_bytes(b"x")
        calls.clear()
        failures = 1_000
        with pytest.raises(PermissionError):
            chunk_cache_module.unlink_when_free(target)
        assert len(calls) == chunk_cache_module._REPLACE_TRIES
        assert target.exists()

    def test_another_error_is_not_tried_again(self, tmp_path, monkeypatch):
        calls = []

        def replace(src, dst):
            calls.append(dst)
            raise FileNotFoundError(2, "gone")

        monkeypatch.setattr(chunk_cache_module.os, "replace", replace)
        cache = self._cache(tmp_path)
        cache.put(_key(1), _vec(4, 1.0))

        cache.save({_key(1)}, pass_kind=PassKind.FULL)

        assert len(calls) == 1
