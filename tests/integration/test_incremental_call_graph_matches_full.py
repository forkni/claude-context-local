"""An incremental pass must leave the same call edges as a full index.

Every case indexes a small project, edits it, runs one incremental pass, and
compares the call edges with those of a fresh full index of the edited files.
The full index is the oracle: no expected edge is written by hand, so a case
cannot encode the wrong answer.

The resolver pipeline (pyan/LibCST/LSP) is off in every case: it does not run
on an incremental pass by default (ADR-0044). These tests cover only the edges
the graph builder resolves itself (ADR-0096).
"""

from __future__ import annotations

import copy
from collections.abc import Callable, Iterator
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

from chunking.multi_language_chunker import MultiLanguageChunker
from embeddings.embedder import CodeEmbedder
from merkle import SnapshotManager
from search.config import SearchConfigManager, get_search_config
from search.hybrid_searcher import HybridSearcher
from search.incremental_indexer import IncrementalIndexer
from search.indexer import CodeIndexManager


@pytest.fixture(autouse=True)
def _mock_model_load():
    """Prevent real model downloads, as the sibling integration tests do."""

    class _FakeEmbeddingModel:
        max_seq_length = 512
        device = "cpu"

        def encode(self, sentences, **_kwargs):
            n = 1 if isinstance(sentences, str) else len(sentences)
            return np.zeros((n, 768), dtype=np.float32)

        def get_sentence_embedding_dimension(self):
            return 768

    with patch(
        "embeddings.model_loader.ModelLoader.load",
        return_value=(_FakeEmbeddingModel(), "cpu"),
    ):
        yield


@pytest.fixture(autouse=True)
def _builder_edges_only(monkeypatch):
    """Turn the resolver pipeline off and the Rust use-path rules on.

    ``load_config`` is replaced, not the loaded object: a pass can reload the
    config (another test may have changed the active project), and a reload
    would turn the pipeline on again.
    """
    config = copy.deepcopy(get_search_config())
    config.call_graph.resolvers = []
    config.call_graph.lsp_enabled = False
    config.call_graph.rust_use_paths = True
    monkeypatch.setattr(SearchConfigManager, "load_config", lambda _self: config)


Indexer = HybridSearcher | CodeIndexManager


OpenIndex = Callable[..., tuple[IncrementalIndexer, Indexer]]


@pytest.fixture
def open_index(tmp_path) -> Iterator[OpenIndex]:
    """Open an index of a project; close every opened index at teardown.

    An open metadata store holds a live thread, which would keep the test
    process from exiting.
    """
    opened: list[Indexer] = []

    def _open(
        project: Path, name: str, *, hybrid: bool = True
    ) -> tuple[IncrementalIndexer, Indexer]:
        embedder = CodeEmbedder()
        index_class = HybridSearcher if hybrid else CodeIndexManager
        index = index_class(
            storage_dir=str(tmp_path / name / "index"),
            embedder=embedder,
            project_id="edges_test",
        )
        opened.append(index)
        runner = IncrementalIndexer(
            indexer=index,
            embedder=embedder,
            chunker=MultiLanguageChunker.for_project(str(project)),
            snapshot_manager=SnapshotManager(storage_dir=tmp_path / name / "snapshots"),
        )
        return runner, index

    yield _open
    for index in opened:
        if isinstance(index, HybridSearcher):
            index.shutdown()
        else:
            index.close()


def _run_pass(runner: IncrementalIndexer, project: Path) -> None:
    result = runner.incremental_index(str(project), "edges_test")
    assert result.success, result.error


def _call_edges(index: Indexer) -> dict[tuple[str, str], tuple]:
    """``(caller, callee) -> (is_resolved, confidence, resolution, line)``."""
    return {
        (caller, callee): (
            attrs.get("is_resolved"),
            attrs.get("confidence"),
            attrs.get("resolution"),
            attrs.get("line"),
        )
        for caller, callee, key, attrs in index.graph_storage.graph.edges(
            keys=True, data=True
        )
        if key == "calls"
    }


def _resolved(edges: dict[tuple[str, str], tuple]) -> set[tuple[str, str]]:
    return {pair for pair, attrs in edges.items() if attrs[0]}


def _write(project: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


HELPER = "def helper_x(value):\n    return value + 1\n"
CALLER = "from a import helper_x\n\n\ndef run_it():\n    return helper_x(1)\n"
UNSCOPED_CALLER = "def run_it(helper_x):\n    return helper_x(1)\n"
SHIFT = "# a comment that moves every line\n\n\n"

LONG_CALLER = (
    "from a import helper_x\n\n\n"
    "class Worker:\n"
    "    def process(self, items):\n"
    "        total = 0\n"
    + "".join(
        f"        if total >= {i}:  # padding block {i}\n"
        f"            total = total + helper_x(items[{i} % len(items)])\n"
        for i in range(120)
    )
    + "        return total\n"
)

RUST_PROJECT = {
    "Cargo.toml": '[package]\nname = "demo"\nversion = "0.1.0"\nedition = "2021"\n',
    "src/lib.rs": "pub mod a;\npub mod b;\npub mod c;\n",
    "src/a.rs": "pub fn build(x: u32) -> u32 {\n    x + 1\n}\n",
    "src/b.rs": "use crate::a::build;\n\npub fn run_it() -> u32 {\n    build(1)\n}\n",
    "src/c.rs": "pub fn build(x: u32) -> u32 {\n    x + 2\n}\n",
}

Edit = Callable[[Path], None]


def _shift(*names: str) -> Edit:
    def edit(project: Path) -> None:
        for name in names:
            path = project / name
            comment = SHIFT.replace("#", "//") if name.endswith(".rs") else SHIFT
            path.write_text(
                comment + path.read_text(encoding="utf-8"), encoding="utf-8"
            )

    return edit


CASES = [
    pytest.param(
        {"a.py": HELPER, "b.py": CALLER}, _shift("a.py"), id="definition-edited"
    ),
    pytest.param({"a.py": HELPER, "b.py": CALLER}, _shift("b.py"), id="caller-edited"),
    pytest.param(
        {"a.py": HELPER, "c.py": HELPER, "b.py": UNSCOPED_CALLER},
        _shift("b.py", "c.py"),
        id="caller-and-one-of-two-definitions-edited",
    ),
    pytest.param(
        {"a.py": HELPER, "c.py": HELPER, "b.py": UNSCOPED_CALLER},
        lambda project: (project / "c.py").unlink(),
        id="one-of-two-definitions-removed",
    ),
    pytest.param(
        {"a.py": HELPER, "b.py": UNSCOPED_CALLER},
        lambda project: _write(project, {"c.py": HELPER}),
        id="second-definition-added",
    ),
    pytest.param(
        {"a.py": HELPER, "b.py": LONG_CALLER},
        _shift("a.py"),
        id="definition-of-split-caller-edited",
    ),
    pytest.param(RUST_PROJECT, _shift("src/a.rs"), id="rust-use-path-definition"),
    pytest.param(RUST_PROJECT, _shift("src/b.rs"), id="rust-use-path-caller"),
]


@pytest.mark.parametrize(("files", "edit"), CASES)
def test_incremental_pass_leaves_the_full_index_call_edges(
    tmp_path, open_index, files, edit
):
    project = tmp_path / "project"
    _write(project, files)
    runner, index = open_index(project, "incremental")
    _run_pass(runner, project)
    before = _resolved(_call_edges(index))
    assert before, "the full index resolved no call; the case tests nothing"

    edit(project)
    _run_pass(runner, project)
    fresh_runner, fresh_index = open_index(project, "fresh")
    _run_pass(fresh_runner, project)

    assert _call_edges(index) == _call_edges(fresh_index)


def test_calls_are_resolved_with_hybrid_search_off(tmp_path, open_index):
    """The dense-only index resolves the same calls as the hybrid one."""
    project = tmp_path / "project"
    _write(project, {"a.py": HELPER, "b.py": CALLER})
    dense_runner, dense_index = open_index(project, "dense", hybrid=False)
    _run_pass(dense_runner, project)
    hybrid_runner, hybrid_index = open_index(project, "hybrid")
    _run_pass(hybrid_runner, project)

    edges = _call_edges(hybrid_index)
    assert _resolved(edges)
    assert _call_edges(dense_index) == edges
