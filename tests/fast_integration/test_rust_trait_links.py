"""Links between a Rust trait and its implementations, from real files."""

import shutil
from pathlib import Path

import pytest

from chunking.multi_language_chunker import MultiLanguageChunker
from embeddings.embedder import CodeEmbedder
from graph.graph_queries import GraphQueryEngine
from graph.graph_storage import CodeGraphStorage
from search.graph_integration import GraphIntegration


_FILES = {
    "Cargo.toml": '[package]\nname = "app"\n',
    "src/lib.rs": "pub mod api;\npub mod local;\npub mod host;\npub mod other;\n",
    "src/api.rs": """\
pub trait Storage {
    /// Keeps the project.
    fn accept(&mut self, name: &str) -> bool;
    fn accept_all(&mut self) -> bool { self.accept("all") }
    fn close(&self);
}
""",
    # A second trait of that name, and a type that has the names of its methods.
    "src/other.rs": """\
use std::fmt::Display;

pub trait Storage { fn accept(&self); }
pub trait Display { fn show(&self); }
pub struct Loose;
impl Loose {
    pub fn accept(&self) {}
}
impl std::fmt::Display for Loose {
    fn show(&self) {}
}
""",
    "src/local.rs": """\
use crate::api::Storage;

pub struct Document;

impl Storage for Document {
    fn accept(&mut self, name: &str) -> bool { true }
    fn close(&self) {}
}
impl Document {
    fn helper(&self) {}
    fn accept_all(&self) {}
}
""",
    "src/host.rs": """\
use crate::api::Storage;

pub fn save<S: Storage>(storage: &mut S) -> bool {
    Storage::accept(storage, "a")
}
""",
}


class _Project:
    """Index files into one graph, all at once or one again."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.rows: dict[str, dict] = {}
        self.storage = CodeGraphStorage("traits", storage_dir=root / ".graph")
        self.graph = GraphIntegration.from_storage(self.storage)
        for file, text in _FILES.items():
            (root / file).parent.mkdir(parents=True, exist_ok=True)
            (root / file).write_text(text, encoding="utf-8")
        self.index(*(f for f in _FILES if f.endswith(".rs")))

    def index(self, *files: str) -> None:
        chunker = MultiLanguageChunker(root_path=str(self.root))
        for file in files:
            self.storage.remove_file_nodes(file)
            self.rows = {
                i: m for i, m in self.rows.items() if not i.startswith(f"{file}:")
            }
            for chunk in chunker.chunk_file(str(self.root / file)):
                chunk_id = CodeEmbedder._build_chunk_id(chunk)
                self.rows[chunk_id] = CodeEmbedder._build_chunk_metadata(chunk)
                self.graph.add_chunk(chunk_id, self.rows[chunk_id])
        self.graph.resolve_call_edges(self)

    def get_chunk_metadata(self, chunk_id: str) -> dict | None:
        return self.rows.get(chunk_id)

    def edit(self, file: str, old: str, new: str) -> None:
        path = self.root / file
        text = path.read_text(encoding="utf-8")
        assert old in text
        path.write_text(text.replace(old, new), encoding="utf-8")
        self.index(file)

    def links(self, key: str, source: str) -> set[tuple[str, str]]:
        """``(from, to)`` of the links whose source is a trait or an ``impl``."""
        return {
            (_short(a), _short(b))
            for a, b, k, d in self.storage.graph.edges(keys=True, data=True)
            if k == key
            and (d.get("resolver_source") == source or not source)
            and ".rs:" in b  # not a bare name
        }


def _short(chunk_id: str) -> str:
    file, _, kind, name = chunk_id.split(":", 3)
    return f"{file.removeprefix('src/')}:{kind}:{name}"


_DISPATCH = {
    ("api.rs:method:Storage.accept", "local.rs:method:Document.accept"),
    ("api.rs:method:Storage.close", "local.rs:method:Document.close"),
}
_IMPLEMENTS = {("local.rs:impl:Document", "api.rs:trait:Storage")}


@pytest.fixture
def project(tmp_path):
    yield _Project(tmp_path)
    shutil.rmtree(tmp_path, ignore_errors=True)


def test_implementation_is_linked_to_the_trait_that_it_names(project):
    """Not to the other `Storage`, and `std::fmt::Display` not to our `Display`."""
    assert project.links("implements", "") == _IMPLEMENTS
    assert project.links("calls", "trait_impl") == _DISPATCH


def test_implementation_has_the_callers_of_the_trait_method(project):
    engine = GraphQueryEngine(project.storage)
    (method,) = [i for i in project.rows if i.endswith(":method:Document.accept")]
    entries = engine.get_relationships(
        method, direction="inbound", relation_types=["calls"], max_depth=2
    )
    # The bare name is shared, so only links to the chunk itself count.
    assert {(_short(e.chunk_id), e.depth) for e in entries} == {
        ("api.rs:method:Storage.accept", 1),
        ("api.rs:method:Storage.accept_all", 2),
        ("host.rs:function:save", 2),
    }
    (caller,) = [i for i in project.rows if i.endswith(":function:save")]
    path = engine.find_path(caller, method, edge_types=["calls"])
    assert [_short(step["node"]["chunk_id"]) for step in path["path"]] == [
        "host.rs:function:save",
        "api.rs:method:Storage.accept",
        "local.rs:method:Document.accept",
    ]


@pytest.mark.parametrize(
    ("file", "old", "new"),
    [
        ("src/api.rs", "pub trait Storage", "\n\npub trait Storage"),
        ("src/local.rs", "pub struct Document;", "\n\npub struct Document;"),
        ("src/other.rs", "pub struct Loose;", "\n\npub struct Loose;"),
    ],
    ids=["trait-moves", "impl-moves", "other-file"],
)
def test_links_survive_a_reindex_of_one_file(project, file, old, new):
    project.edit(file, old, new)
    assert project.links("implements", "") == _IMPLEMENTS
    assert project.links("calls", "trait_impl") == _DISPATCH


def test_links_follow_the_trait_that_the_impl_names_after_an_edit(project):
    """The methods keep their names, so the graph moves their old links along."""
    project.edit("src/local.rs", "crate::api::Storage", "crate::other::Storage")
    assert project.links("implements", "") == {
        ("local.rs:impl:Document", "other.rs:trait:Storage")
    }
    assert project.links("calls", "trait_impl") == {
        ("other.rs:method:Storage.accept", "local.rs:method:Document.accept")
    }


def test_method_that_leaves_the_trait_loses_its_link(project):
    project.edit("src/api.rs", "    fn close(&self);\n", "")
    assert project.links("calls", "trait_impl") == {
        ("api.rs:method:Storage.accept", "local.rs:method:Document.accept")
    }


def test_every_variant_of_a_method_is_linked(project):
    """`fn close` for Unix and for Windows: neither may look unused."""
    project.edit(
        "src/local.rs",
        "    fn close(&self) {}\n",
        "    #[cfg(unix)]\n    fn close(&self) {}\n"
        "    #[cfg(windows)]\n    fn close(&self) {}\n",
    )
    closes = [
        b
        for _, b, k, d in project.storage.graph.edges(keys=True, data=True)
        if k == "calls"
        and d.get("resolver_source") == "trait_impl"
        and b.endswith(".close")
    ]
    assert len(closes) == 2


def test_trait_that_is_not_at_the_path_is_not_guessed(project):
    """A macro can write `gen::Close`. The only `Close` of the crate is another."""
    project.edit("src/lib.rs", "pub mod host;", "pub mod host;\npub mod gen;")
    (project.root / "src/gen.rs").write_text("make_traits!();\n", encoding="utf-8")
    project.edit(
        "src/api.rs", "pub trait Storage", "pub trait Close {}\npub trait Storage"
    )
    project.edit(
        "src/local.rs",
        "pub struct Document;",
        "pub struct Document;\nimpl crate::gen::Close for Document {}",
    )
    assert project.links("implements", "") == _IMPLEMENTS


def test_two_traits_at_one_path_give_no_link(project):
    """One for Unix, one for Windows: the index cannot tell which is meant."""
    text = (project.root / "src/api.rs").read_text(encoding="utf-8")
    project.edit("src/api.rs", text, f"#[cfg(unix)]\n{text}\n#[cfg(windows)]\n{text}")
    assert project.links("implements", "") == set()
    assert project.links("calls", "trait_impl") == set()


def test_function_of_another_library_is_no_chunk(tmp_path):
    (tmp_path / "a.rs").write_text(
        'extern "C" { fn open(); }\ntrait T { fn close(&self); }\n', encoding="utf-8"
    )
    chunks = MultiLanguageChunker(str(tmp_path)).chunk_file(str(tmp_path / "a.rs"))
    names = [c.name for c in chunks]
    assert "close" in names and "open" not in names
