"""Regression tests for CodeIndexManager.close() (ADR-0025).

close() used to null ``_metadata_store`` and re-wire ``_batch_ops`` around
it, while the ``metadata_store`` property is annotated ``-> MetadataStore``
and just returns the field -- so any metadata access after close() raised
``'NoneType' object has no attribute ...``. Under the stable-identity
invariant, close() only releases the SQLite handle; the object stays live
and lazily reopens on the next access, so no re-wiring is needed anywhere.
"""

import threading

from search.indexer import CodeIndexManager, probe_metadata_deletable


class TestCodeIndexManagerClose:
    def test_close_is_idempotent(self, tmp_path):
        storage_dir = tmp_path / "index"
        storage_dir.mkdir()
        manager = CodeIndexManager(storage_dir=str(storage_dir))

        manager.close()
        manager.close()  # must not raise
        assert manager.storage_dir == storage_dir

    def test_close_releases_metadata_lock_for_probe(self, tmp_path):
        """The manual check named in ADR-0025's plan: after close(),
        metadata.db must be deletable -- the real Windows file-lock guard.
        """
        storage_dir = tmp_path / "index"
        storage_dir.mkdir()
        manager = CodeIndexManager(storage_dir=str(storage_dir))
        manager.metadata_store.set(
            "file.py:1-10:function:foo", 0, {"relative_path": "file.py"}
        )
        manager.metadata_store.commit()

        manager.close()

        # Raises if the file is still locked/undeletable.
        deleting_path = probe_metadata_deletable(manager.metadata_path)
        assert deleting_path.exists()

    def test_close_then_metadata_access_lazily_reopens(self, tmp_path):
        """Identity stays stable per ADR-0025 -- the store is not replaced,
        so it reopens itself on the next access instead of raising.
        """
        storage_dir = tmp_path / "index"
        storage_dir.mkdir()
        manager = CodeIndexManager(storage_dir=str(storage_dir))
        chunk_id = "file.py:1-10:function:foo"
        manager.metadata_store.set(chunk_id, 0, {"relative_path": "file.py"})
        manager.metadata_store.commit()

        manager.close()

        assert manager.metadata_store.exists(chunk_id)

    def test_close_preserves_batch_ops_metadata_store_reference(self, tmp_path):
        """_batch_ops caches metadata_store at construction time; close()
        must not null it out from under that reference (ADR-0025 -- the
        repair site this used to require deletes itself).
        """
        storage_dir = tmp_path / "index"
        storage_dir.mkdir()
        manager = CodeIndexManager(storage_dir=str(storage_dir))

        manager.close()

        assert manager._batch_ops._metadata_store is manager.metadata_store

    def test_dropping_an_open_manager_never_waits_for_its_writer_thread(self, tmp_path):
        """The garbage collector can free a manager in any thread, also in a
        sqlitedict writer thread that holds the logging lock. A destructor that
        waits for the store's own writer thread then deadlocks (20-minute CI
        hangs, run 50991020558). The writer is held here, so any wait shows.
        """
        storage_dir = tmp_path / "index"
        storage_dir.mkdir()
        manager = CodeIndexManager(storage_dir=str(storage_dir))
        manager.metadata_store.set("file.py:1-10:function:foo", 0, {})
        release_writer = threading.Event()

        class HoldWriter:
            def __conform__(self, protocol: object) -> str:
                release_writer.wait()  # sqlite3 calls this in the writer thread
                return "{}"

        manager.metadata_store._db.conn.execute(
            'REPLACE INTO "unnamed" (key, value) VALUES (?, ?)', ("held", HoldWriter())
        )
        holder = [manager]
        del manager
        dropper = threading.Thread(target=holder.clear, daemon=True)
        try:
            dropper.start()
            dropper.join(timeout=5)
            waited = dropper.is_alive()
        finally:
            release_writer.set()  # let a waiting destructor finish
            dropper.join(timeout=5)

        assert not waited, "freeing a CodeIndexManager waited for its writer thread"
