"""Fast-integration test: extract -> persist -> reload -> resolve roundtrip.

Closes the one seam no other test covers end-to-end: real AST extraction
(``PythonCallGraphExtractor``, via ``MultiLanguageChunker``) -> the real
persisted ``ChunkMetadata`` shape (``CodeEmbedder._build_chunk_metadata``) ->
a real ``MetadataStore`` (SqliteDict, JSON-encoded, ``content`` stripped like
production) -> reload -> ``GraphIntegration.add_chunk`` and
``resolve_call_edges`` -> ``_resolve_call_target``.

This is the boundary the ``callee_qualified`` schema change rides (Part 1/2
of the call-graph-resolution deepening) and where the original
``_smart_dedent`` alias-blindness bug lived. Before this deepening, a bare
name defined in more than one module fans out to *every* same-named
candidate as an ``ambiguous`` edge, because ``CallEdge.callee_name`` alone
carries no import scope. ``callee_qualified`` lets scope-aware resolution
collapse that fan-out to the one edge the caller's own imports actually
point at.

No embedding model is required -- graph build works from persisted specs,
not vectors -- so this stays in ``fast_integration``.
"""

from pathlib import Path

import pytest

from chunking.multi_language_chunker import MultiLanguageChunker
from embeddings.embedder import CodeEmbedder
from graph.graph_queries import GraphQueryEngine
from graph.graph_storage import CodeGraphStorage, function_node
from search.graph_integration import (
    GraphIntegration,
    _innermost_name,
    _rust_locations,
)
from search.metadata import MetadataStore
from search.relationship_analyzer import SharedNameError, only_definition
from search.subgraph_extractor import SubgraphExtractor


class _RoundtripHarness:
    """Chunk real files on disk, persist metadata through a real
    ``MetadataStore``, reload it, and build the call graph from the reloaded
    data -- exercising the exact seam extract -> persist -> reload -> resolve.
    """

    def __init__(self, project_path: Path) -> None:
        self.project_path = project_path
        self.chunker = MultiLanguageChunker(root_path=str(project_path))
        db_dir = project_path / ".index"
        db_dir.mkdir(parents=True, exist_ok=True)
        self.store = MetadataStore(db_dir / "metadata.db")
        self.graph_storage = CodeGraphStorage(
            project_id="roundtrip", storage_dir=project_path / ".graph"
        )
        self.graph = GraphIntegration.from_storage(self.graph_storage)

    def index_file(self, relative_name: str) -> None:
        """Chunk one file and persist its chunks through the real metadata shape."""
        chunks = self.chunker.chunk_file(str(self.project_path / relative_name))
        for i, chunk in enumerate(chunks):
            chunk_id = CodeEmbedder._build_chunk_id(chunk)
            metadata = CodeEmbedder._build_chunk_metadata(chunk)
            # MetadataStore persistence strips full content -- only
            # content_preview survives on disk (#55). Mirror that here so the
            # reload step sees exactly what production sees.
            metadata.pop("content", None)
            self.store.set(chunk_id, i, metadata)
        self.store.commit()

    def reloaded_calls(self, chunk_id_suffix: str) -> list[dict]:
        """Return the persisted+reloaded ``calls`` list for one chunk_id,
        matched by suffix for test-fixture convenience."""
        matches = [
            chunk_id
            for chunk_id in self.store.keys()  # noqa: SIM118 -- MetadataStore has no __iter__
            if chunk_id.endswith(chunk_id_suffix)
        ]
        assert len(matches) == 1, (
            f"Expected exactly one persisted chunk ending in {chunk_id_suffix!r}, "
            f"got {matches}"
        )
        return self.store.get_chunk_metadata(matches[0])["calls"]

    def build_graph_from_persisted(self) -> None:
        """Reload every persisted chunk and rebuild the graph from it."""
        for chunk_id, entry in self.store.items():
            self.graph.add_chunk(chunk_id, entry["metadata"])
        self.graph.resolve_call_edges(self.store)

    def reindex_file(self, relative_name: str, text: str) -> None:
        """Index one changed file, as the incremental indexer handles it."""
        path = self.project_path / relative_name
        path.write_text(text, encoding="utf-8")
        stale = [c for c in self.store.keys() if c.startswith(f"{relative_name}:")]  # noqa: SIM118
        self.store.delete_batch(stale)
        self.graph_storage.remove_file_nodes(relative_name)
        for i, chunk in enumerate(self.chunker.chunk_file(str(path))):
            chunk_id = CodeEmbedder._build_chunk_id(chunk)
            metadata = CodeEmbedder._build_chunk_metadata(chunk)
            metadata.pop("content", None)
            self.store.set(chunk_id, 100 + i, metadata)
            self.graph.add_chunk(chunk_id, metadata)
        self.store.commit()
        self.graph.resolve_call_edges(self.store)

    def resolved_chunk_id(self, chunk_id_suffix: str) -> str:
        """Return the single node chunk_id ending in the given suffix."""
        matches = [
            node
            for node in self.graph_storage.graph.nodes
            if node.endswith(chunk_id_suffix)
        ]
        assert len(matches) == 1, (
            f"Expected exactly one graph node ending in {chunk_id_suffix!r}, "
            f"got {matches}"
        )
        return matches[0]

    def callees_of(self, chunk_id_suffix: str) -> list[str]:
        """Return callee chunk_ids/names for the caller matched by suffix."""
        caller_id = self.resolved_chunk_id(chunk_id_suffix)
        return list(self.graph_storage.get_callees(caller_id))

    def confidence(self, caller_suffix: str, callee_id: str) -> str | None:
        """Return the edge confidence tag for one resolved caller->callee pair."""
        caller_id = self.resolved_chunk_id(caller_suffix)
        data = self.graph_storage.get_edge_data(caller_id, callee_id)
        return data.get("confidence") if data else None

    def teardown(self) -> None:
        self.store.close()


def _make_harness(tmp_path: Path) -> _RoundtripHarness:
    return _RoundtripHarness(tmp_path)


class TestCrossModuleScopeDisambiguation:
    """The proof test the deepening unlocks: two same-named functions in
    different modules, imported (one aliased) into a third module, must
    resolve to the *correct* distinct definitions -- not an ambiguous
    fan-out to both.
    """

    def _write_fixtures(self, tmp_path: Path) -> None:
        (tmp_path / "a.py").write_text("def helper():\n    return 'a'\n")
        (tmp_path / "b.py").write_text("def helper():\n    return 'b'\n")
        (tmp_path / "c.py").write_text(
            "from a import helper\n"
            "from b import helper as h\n"
            "\n"
            "\n"
            "def caller():\n"
            "    helper()\n"
            "    h()\n"
        )

    def test_callee_qualified_survives_persist_reload(self, tmp_path):
        """Part 1/2: callee_qualified must round-trip through the exact
        persisted metadata shape (CallEdge.to_dict() -> MetadataStore ->
        SqliteDict/JSON -> reload) with no schema change required."""
        self._write_fixtures(tmp_path)
        h = _make_harness(tmp_path)
        try:
            h.index_file("a.py")
            h.index_file("b.py")
            h.index_file("c.py")

            calls = h.reloaded_calls(":function:caller")
            by_name_order = {c["line_number"]: c for c in calls}
            qualified_values = sorted(
                c.get("callee_qualified") for c in by_name_order.values()
            )
            assert qualified_values == ["a.helper", "b.helper"], (
                f"Expected callee_qualified for both calls, got: {calls}"
            )
        finally:
            h.teardown()

    def test_both_calls_resolve_to_correct_module_exact(self, tmp_path):
        self._write_fixtures(tmp_path)
        h = _make_harness(tmp_path)
        try:
            h.index_file("a.py")
            h.index_file("b.py")
            h.index_file("c.py")
            h.build_graph_from_persisted()

            a_helper_id = h.resolved_chunk_id("a.py:1-2:function:helper")
            b_helper_id = h.resolved_chunk_id("b.py:1-2:function:helper")

            callees = h.callees_of(":function:caller")
            assert a_helper_id in callees, (
                f"Expected {a_helper_id} among callees, got {callees}"
            )
            assert b_helper_id in callees, (
                f"Expected {b_helper_id} among callees, got {callees}"
            )

            caller_suffix = ":function:caller"
            assert h.confidence(caller_suffix, a_helper_id) == "exact"
            assert h.confidence(caller_suffix, b_helper_id) == "exact"
        finally:
            h.teardown()


class TestBareLocalSameFileResolution:
    """Regression: a bare (non-imported) call to a locally-defined function
    that shares its name with definitions in other modules must resolve via
    same-file preference, not fan out ambiguously. This is the same
    resolution machinery the `check_match` / `normalize_chunk_id` live case
    depends on (bare-local call, no import to carry a qualified name).
    """

    def test_bare_local_call_resolves_to_own_file_not_ambiguous(self, tmp_path):
        (tmp_path / "a.py").write_text("def helper():\n    return 'a'\n")
        (tmp_path / "b.py").write_text("def helper():\n    return 'b'\n")
        (tmp_path / "d.py").write_text(
            "def helper():\n"
            "    return 'd'\n"
            "\n"
            "\n"
            "def uses_local_helper():\n"
            "    helper()\n"
        )
        h = _make_harness(tmp_path)
        try:
            h.index_file("a.py")
            h.index_file("b.py")
            h.index_file("d.py")
            h.build_graph_from_persisted()

            d_helper_id = h.resolved_chunk_id("d.py:1-2:function:helper")
            callees = h.callees_of(":function:uses_local_helper")

            # One call: its bare-name edge and its resolved edge.
            assert set(callees) == {"helper", d_helper_id}, (
                f"Expected bare local call to resolve only to {d_helper_id}, "
                f"got {callees}"
            )
            assert h.confidence(":function:uses_local_helper", d_helper_id) == "exact"
        finally:
            h.teardown()


class TestCppQualifiedCalls:
    """A qualified C++ call binds only to a definition with that qualifier."""

    SOURCES = {
        "lib.h": (
            "#include <array>\n"
            "struct Buffer {\n    int array() { return 1; }\n    static int make();\n};\n"
        ),
        "lib.cpp": (
            "int Buffer::make() { return 2; }\n"
            "namespace outer::inner {\nint flat() { return 3; }\n}\n"
        ),
        "app.cpp": (
            "namespace in = outer::inner;\n"
            "void library() {\n    json::array();\n    array<int>();\n}\n"
            "void own() {\n    Buffer::make();\n    in::flat();\n"
            "    outer::inner::flat();\n}\n"
        ),
    }

    def test_only_a_matching_qualifier_resolves(self, tmp_path):
        for name, source in self.SOURCES.items():
            (tmp_path / name).write_text(source)
        h = _make_harness(tmp_path)
        try:
            for name in self.SOURCES:
                h.index_file(name)
            h.build_graph_from_persisted()

            library = set(h.callees_of(":function:library"))
            own = {c for c in h.callees_of(":function:own") if c.startswith("lib.")}

            # In a free function the bare array<int>() means neither the method
            # nor the #include.
            assert library == {"json::array", "array"}
            assert own == {
                h.resolved_chunk_id(":function:Buffer::make"),
                h.resolved_chunk_id(":function:outer::inner.flat"),
            }
        finally:
            h.teardown()


class TestCppCallInItsOwnFile:
    """A bare C++ call means the symbol of its own file before a namesake elsewhere."""

    OTHER = "bool parse(int n) { return n > 0; }\n"

    @pytest.mark.parametrize(
        ("header", "source", "expected"),
        [
            (
                "namespace p {\nint parse(int s) { return s; }\n"
                "int use(int s) { return parse(s); }\n}\n",
                OTHER,
                "own.h:2-2:function:p.parse",
            ),
            (
                "struct F {\n    static int parse(int s) { return s; }\n"
                "    int use(int s) { return parse(s); }\n};\n",
                OTHER,
                "own.h:2-2:method:F.parse",
            ),
            (
                "struct F {\n    int parse(int s);\n"
                "    int use(int s) { return parse(s); }\n};\n",
                "int F::parse(int s) { return s; }\n",
                "other.cpp:1-1:function:F::parse",
            ),
            (
                "int use(int s) { return parse(s); }\n",
                OTHER,
                "other.cpp:1-1:function:parse",
            ),
        ],
        ids=["namespace", "class", "declared-here", "only-elsewhere"],
    )
    def test_bare_call_binds_to(self, tmp_path, header, source, expected):
        h = _make_harness(tmp_path)
        try:
            for name, text in (("own.h", header), ("other.cpp", source)):
                (tmp_path / name).write_text(text)
                h.index_file(name)
            h.build_graph_from_persisted()

            caller = next(
                n
                for n in h.graph_storage.graph
                if n.split(":")[-1] in ("use", "p.use", "F.use")
            )
            bound = [c for c in h.callees_of(caller) if ":" in c]

            assert [(c, h.confidence(caller, c)) for c in bound] == [
                (expected, "exact")
            ]
        finally:
            h.teardown()


#: C++ fixtures of TestCppCallBinding: id -> (files, bound targets of `use`).
#: A target is ``(chunk id, confidence)``; no target means no project link.
_METHOD_ELSEWHERE = "struct Buffer {\n    int grow(int n) { return n; }\n};\n"
_A_DECLARED = "namespace a {\nint grow(int s);\n}\n"
_A_DEFINED = "int a::grow(int s) { return s; }\n"
_B_INLINE = "namespace b {\ninline int grow(int s) { return s + 1; }\n}\n"
_USE_GROW = "int use(int s) { return grow(s); }\n"
# Over the 100 lines at which a function is stored in pieces.
_LARGE_GROW = (
    "int grow(int s) {\n"
    + "".join(f"    if (s > {i}) {{ s -= {i} * s; }}\n" for i in range(200))
    + "    return leaf(s);\n}\n"
)

CPP_BINDING_CASES: dict[str, tuple[dict[str, str], list[tuple[str, str]]]] = {
    # Fault 2: the only candidate in a source file is not the definition of
    # another symbol. A method cannot be meant; the included header is.
    "included-header-not-a-method-elsewhere": (
        {
            "inc/tool.h": "inline int grow(int s) { return s; }\n",
            "other.cpp": _METHOD_ELSEWHERE,
            "app.cpp": '#include "tool.h"\n' + _USE_GROW,
        },
        [("inc/tool.h:1-1:function:grow", "exact")],
    ),
    # `tools/main.cpp` ends with `main.cpp`, and is another file.
    "namesake-file-in-the-parent-folder": (
        {
            "main.cpp": "int grow(int s) { return s; }\n",
            "other.cpp": "bool grow(int n) { return n > 0; }\n",
            "tools/main.cpp": _USE_GROW,
        },
        [
            ("main.cpp:1-1:function:grow", "ambiguous"),
            ("other.cpp:1-1:function:grow", "ambiguous"),
        ],
    ),
    "two-symbols-nothing-near": (
        {
            "a.h": _A_DECLARED,
            "a.cpp": _A_DEFINED,
            "b.h": _B_INLINE,
            "app.cpp": _USE_GROW,
        },
        [
            ("a.cpp:1-1:function:a::grow", "ambiguous"),
            ("a.h:2-2:function:a.grow", "ambiguous"),
            ("b.h:2-2:function:b.grow", "ambiguous"),
        ],
    ),
    "two-symbols-one-included": (
        {
            "a.h": _A_DECLARED,
            "a.cpp": _A_DEFINED,
            "b.h": _B_INLINE,
            "app.cpp": '#include "a.h"\n' + _USE_GROW,
        },
        [("a.cpp:1-1:function:a::grow", "exact")],
    ),
    "two-symbols-one-in-own-namespace": (
        {
            "a.h": _A_DECLARED,
            "a.cpp": _A_DEFINED,
            "b.h": _B_INLINE,
            "app.cpp": "namespace a {\n" + _USE_GROW + "}\n",
        },
        [("a.cpp:1-1:function:a::grow", "exact")],
    ),
    "declared-in-a-namespace-defined-qualified": (
        {
            "own.h": "namespace a {\nint grow(int s);\ninline " + _USE_GROW + "}\n",
            "a.cpp": _A_DEFINED,
            "b.h": _B_INLINE,
        },
        [("a.cpp:1-1:function:a::grow", "exact")],
    ),
    # C: the prototype of the included header gives the body in the `.c` file.
    "c-prototype-included": (
        {
            "util.h": "int grow(int s);\n",
            "util.c": "int grow(int s) { return s; }\n",
            "b.h": "static inline int grow(int s) { return s + 1; }\n",
            "app.c": '#include "util.h"\n' + _USE_GROW,
        },
        [("util.c:1-1:function:grow", "exact")],
    ),
    # Fault 3: a bare call in a free function is no call of a method.
    "free-function-not-the-method-beside-it": (
        {
            "util.h": "int grow(int s);\n",
            "util.cpp": "int grow(int s) { return s; }\n",
            "own.h": '#include "util.h"\nstruct F {\n    int grow(int s);\n};\n'
            "inline " + _USE_GROW,
        },
        [("util.cpp:1-1:function:grow", "exact")],
    ),
    "free-function-not-the-method-beside-it-no-include": (
        {
            "util.h": "int grow(int s);\n",
            "util.cpp": "int grow(int s) { return s; }\n",
            "own.h": "struct F {\n    int grow(int s);\n};\ninline " + _USE_GROW,
        },
        [("util.cpp:1-1:function:grow", "ambiguous")],
    ),
    "only-methods-elsewhere": (
        {"other.cpp": _METHOD_ELSEWHERE, "app.cpp": _USE_GROW},
        [],
    ),
    # ... but `Foo()` in a free function makes a Foo: constructors stay.
    "constructor-call": (
        {
            "own.h": "struct grow {\n    grow() {}\n    grow(int a) {}\n};\n"
            "inline int use(int s) { grow g = grow(s); return s; }\n",
        },
        [
            ("own.h:1-4:struct:grow", "ambiguous"),
            ("own.h:2-2:method:grow.grow", "ambiguous"),
            ("own.h:3-3:method:grow.grow", "ambiguous"),
        ],
    ),
    # The out-of-class definition of a class template's member is a `template` chunk.
    "template-class-member": (
        {
            "own.h": "template <typename T>\nstruct Foo {\n    int grow(int s);\n"
            "    " + _USE_GROW + "};\n",
            "foo.cpp": "template <typename T>\nint Foo<T>::grow(int s) { return s; }\n",
            "other.cpp": "int grow(int s) { return s; }\n",
        },
        [("foo.cpp:1-2:template:Foo<T>::grow", "exact")],
    ),
    "function-template": (
        {
            "tool.h": "template <class T>\nT grow(T s) { return s; }\n",
            "app.cpp": '#include "tool.h"\n' + _USE_GROW,
        },
        [("tool.h:1-2:template:grow", "exact")],
    ),
    "function-template-declared-in-one-header-defined-in-another": (
        {
            "tool.h": "template <class T>\nT grow(T s);\n",
            "tool_impl.h": "template <class T>\nT grow(T s) { return s; }\n",
            "app.cpp": '#include "tool.h"\n' + _USE_GROW,
        },
        [("tool_impl.h:1-2:template:grow", "exact")],
    ),
    "function-template-in-the-callers-file": (
        {
            "own.cpp": "template <class T>\nT grow(T s) { return s; }\n" + _USE_GROW,
            "other.cpp": "int grow(int s) { return s; }\n",
        },
        [("own.cpp:1-2:template:grow", "exact")],
    ),
    # A member template is a method: a bare call in a free function never means it.
    "member-template-elsewhere": (
        {
            "other.h": "struct F {\n    template <class T>\n    T grow(T s) { return s; }\n};\n",
            "app.cpp": _USE_GROW,
        },
        [],
    ),
    "call-in-a-function-template": (
        {
            "own.h": "inline int grow(int s) { return s; }\n"
            "template <class T>\nT use(T s) { return grow(s); }\n",
        },
        [("own.h:1-1:function:grow", "exact")],
    ),
    "call-in-a-member-template": (
        {
            "own.h": "struct F {\n    int grow(int s) { return s; }\n"
            "    template <class T>\n    T use(T s) { return grow(s); }\n};\n"
            "inline int grow(int s) { return s; }\n",
        },
        [("own.h:2-2:method:F.grow", "exact")],
    ),
    # A name lookup in C++ finds the template, never a specialization of it.
    "template-not-its-specialization": (
        {
            "own.cpp": "template <class T>\nT grow(T s) { return s; }\n"
            "template <>\nint grow<int>(int s) { return s + 1; }\n" + _USE_GROW,
        },
        [("own.cpp:1-2:template:grow", "exact")],
    ),
    "deduction-guide-is-no-function": (
        {
            "own.cpp": "template <class T>\ngrow(T) -> grow<T>;\n" + _USE_GROW,
        },
        [],
    ),
    "template-alias-is-no-function": (
        {
            "own.cpp": "template <class T>\nusing grow = Box<T>;\n" + _USE_GROW,
        },
        [],
    ),
    # Fault 4: two symbols in the caller's file; its own parent chooses.
    "own-namespace-not-the-class-beside-it": (
        {
            "own.h": "struct Reader {\n    int grow(int s);\n};\n"
            "namespace detail {\ninline int grow(int s) { return s; }\n"
            "inline " + _USE_GROW + "}\n",
            "reader.cpp": "int Reader::grow(int s) { return s; }\n",
        },
        [("own.h:5-5:function:detail.grow", "exact")],
    ),
    "own-class-not-the-namespace-beside-it": (
        {
            "own.h": "namespace detail {\ninline int grow(int s) { return s; }\n}\n"
            "struct Reader {\n    int grow(int s);\n    " + _USE_GROW + "};\n",
            "reader.cpp": "int Reader::grow(int s) { return s; }\n",
        },
        [("reader.cpp:1-1:function:Reader::grow", "exact")],
    ),
    # Overloads stay ambiguous, and the cap of 3 keeps those of the caller's
    # file, not the namesakes of a file that sorts before it.
    "own-file-overloads-first": (
        {
            "a.cpp": "struct Buffer {\n    int grow(int n) { return n; }\n"
            "    int grow(float n) { return 1; }\n};\n",
            "own.h": "struct F {\n    int grow(int s) { return s; }\n"
            "    int grow(float s) { return 1; }\n"
            "    int grow(char s) { return 2; }\n    " + _USE_GROW + "};\n",
        },
        [
            ("own.h:2-2:method:F.grow", "ambiguous"),
            ("own.h:3-3:method:F.grow", "ambiguous"),
            ("own.h:4-4:method:F.grow", "ambiguous"),
        ],
    ),
    # Overloads declared here and defined elsewhere: the definitions.
    "own-file-overloads-defined-elsewhere": (
        {
            "other.cpp": "int F::grow(int s) { return s; }\n"
            "int F::grow(float s) { return 1; }\nint F::grow(char s) { return 2; }\n",
            "own.h": "struct F {\n    int grow(int s);\n    int grow(float s);\n"
            "    int grow(char s);\n    " + _USE_GROW + "};\n",
        },
        [
            ("other.cpp:1-1:function:F::grow", "ambiguous"),
            ("other.cpp:2-2:function:F::grow", "ambiguous"),
            ("other.cpp:3-3:function:F::grow", "ambiguous"),
        ],
    ),
    # `#include "params.h"` is the file beside the caller, not its namesake.
    "header-beside-the-caller": (
        {
            "in/params.h": "namespace in {\nint grow(int s);\n}\n",
            "in/params.cpp": "int in::grow(int s) { return s; }\n",
            "out/params.h": "namespace out {\ninline int grow(int s) { return s; }\n}\n",
            "in/app.cpp": '#include "params.h"\n' + _USE_GROW,
        },
        [("in/params.cpp:1-1:function:in::grow", "exact")],
    ),
    # A local hides every function of its name.
    "local-lambda": (
        {
            "other.cpp": "int grow(int n) { return n; }\n",
            "app.cpp": "int use(int s) {\n    auto grow = [&](int n) { return n; };\n"
            "    return grow(s);\n}\n",
        },
        [],
    ),
    "parameter-and-pointer": (
        {
            "other.cpp": "int grow(int n) { return n; }\nint done(int n) { return n; }\n",
            "app.cpp": "int use(int s, int (*done)(int)) {\n"
            "    int (*grow)(int) = done;\n    return grow(s) + done(s);\n}\n",
        },
        [],
    ),
    # The parameter names of a prototype and of a function pointer hide nothing.
    "prototype-parameter": (
        {
            "other.cpp": "int grow(int n) { return n; }\n",
            "app.cpp": "int use(int s, int (*done)(int grow)) {\n"
            "    void helper(int grow);\n    return grow(s);\n}\n",
        },
        [("other.cpp:1-1:function:grow", "exact")],
    ),
    # Two functions with a body are two functions, whatever their names.
    "own-body-not-the-namesake-elsewhere": (
        {
            "own.h": "inline int grow(int s) { return s; }\ninline " + _USE_GROW,
            "other.cpp": "bool grow(int n) { return n > 0; }\n",
        },
        [("own.h:1-1:function:grow", "exact")],
    ),
    "included-body-not-the-namesake-elsewhere": (
        {
            "tool.h": "inline int grow(int s) { return s; }\n",
            "other.cpp": "bool grow(int n) { return n > 0; }\n",
            "app.cpp": '#include "tool.h"\n' + _USE_GROW,
        },
        [("tool.h:1-1:function:grow", "exact")],
    ),
    "declared-in-a-source-file-body-in-a-header": (
        {
            "app.cpp": "int grow(int s);\n",
            "body.h": "int grow(int s) { return s; }\n",
            "worker.h": "inline " + _USE_GROW,
        },
        [("body.h:1-1:function:grow", "exact")],
    ),
    # The cap keeps three candidates: the own overloads are among them.
    "own-overloads-before-those-of-another-source-file": (
        {
            "a.cpp": "static int grow(int s) { return s; }\n"
            "static int grow(float s) { return 1; }\n"
            "static int grow(char s) { return 2; }\n",
            "app.cpp": "static int grow(int s) { return s; }\n"
            "static int grow(float s) { return 1; }\n" + _USE_GROW,
        },
        [
            ("a.cpp:1-1:function:grow", "ambiguous"),
            ("app.cpp:1-1:function:grow", "ambiguous"),
            ("app.cpp:2-2:function:grow", "ambiguous"),
        ],
    ),
    # The body, and a stub of the same name in a test: nothing tells them apart.
    "declared-here-two-bodies-elsewhere": (
        {
            "app.cpp": "int grow(int s);\n" + _USE_GROW,
            "body.h": "int grow(int s) { return s; }\n",
            "stub_test.cpp": "int grow(int) { return 0; }\n",
        },
        [
            ("app.cpp:1-1:function:grow", "ambiguous"),
            ("body.h:1-1:function:grow", "ambiguous"),
            ("stub_test.cpp:1-1:function:grow", "ambiguous"),
        ],
    ),
    "declared-only": (
        {
            "tool.h": "int grow(int s);\n",
            "tool.cpp": "int grow(int s);\n",
            "app.cpp": '#include "tool.h"\n' + _USE_GROW,
        },
        [("tool.cpp:1-1:function:grow", "exact")],
    ),
    # A source file that only declares the function does not define it.
    "declared-in-a-source-file": (
        {
            "own.inl": "inline int grow(int s) { return s; }\ninline " + _USE_GROW,
            "app.cpp": "int grow(int s);\n",
        },
        [("own.inl:1-1:function:grow", "exact")],
    ),
    "forward-declared-in-the-own-source-file": (
        {
            "app.cpp": "static int grow(int s);\n"
            + _USE_GROW
            + "static int grow(int s) { return s; }\n",
            "other.cpp": "static int grow(int n) { return n + 1; }\n",
        },
        [("app.cpp:3-3:function:grow", "exact")],
    ),
    # One overload has its body here, the other in the source file.
    "overload-here-and-elsewhere": (
        {
            "own.h": "struct F {\n    int grow(int s);\n"
            "    int grow(float s) { return 1; }\n    " + _USE_GROW + "};\n",
            "other.cpp": "int F::grow(int s) { return s; }\n",
        },
        [
            ("other.cpp:1-1:function:F::grow", "ambiguous"),
            ("own.h:2-2:method:F.grow", "ambiguous"),
            ("own.h:3-3:method:F.grow", "ambiguous"),
        ],
    ),
    "local-declared-after-the-call": (
        {
            "other.cpp": "int grow(int n) { return n; }\n",
            "app.cpp": "int use(int s) {\n    int r = grow(s);\n"
            "    auto grow = [&](int n) { return n; };\n    return r;\n}\n",
        },
        [("other.cpp:1-1:function:grow", "exact")],
    ),
}


class TestCppCallBinding:
    """Which symbol a bare C++ call means when several have its name."""

    @pytest.mark.parametrize("case", sorted(CPP_BINDING_CASES))
    def test_use_binds_to(self, tmp_path, case):
        files, expected = CPP_BINDING_CASES[case]
        h = _make_harness(tmp_path)
        try:
            for name, text in files.items():
                (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
                (tmp_path / name).write_text(text)
                h.index_file(name)
            h.build_graph_from_persisted()

            caller = next(
                n
                for n in h.graph_storage.graph
                if n.rpartition(":")[2].replace("::", ".").split(".")[-1] == "use"
            )
            bound = sorted(
                (c, h.confidence(caller, c)) for c in h.callees_of(caller) if ":" in c
            )

            assert bound == expected
        finally:
            h.teardown()

    @staticmethod
    def _bound(h, caller_suffix=":function:use"):
        caller = h.resolved_chunk_id(caller_suffix)
        return sorted(
            (c, h.confidence(caller, c)) for c in h.callees_of(caller) if ":" in c
        )

    @pytest.mark.parametrize(
        ("files", "target_file"),
        [
            (
                {
                    "tool.h": "inline " + _LARGE_GROW,
                    "other.cpp": "bool grow(int n) { return n > 0; }\n",
                    "app.cpp": '#include "tool.h"\n' + _USE_GROW,
                },
                "tool.h",
            ),
            (
                {
                    "tool.h": "int grow(int s);\n",
                    "tool.cpp": _LARGE_GROW,
                    "app.cpp": '#include "tool.h"\n' + _USE_GROW,
                },
                "tool.cpp",
            ),
        ],
        ids=["large-body-in-the-header", "large-body-in-the-source-file"],
    )
    def test_split_function_is_one_target(self, tmp_path, files, target_file):
        """Its pieces are not several functions of one name."""
        h = _make_harness(tmp_path)
        try:
            for name, text in files.items():
                (tmp_path / name).write_text(text)
                h.index_file(name)
            h.build_graph_from_persisted()

            [(target, confidence)] = self._bound(h)
            first = min(
                (n for n in h.graph_storage.graph if n.endswith(":split_block:grow")),
                key=lambda n: int(n.split(":")[1].split("-")[0]),
            )
            assert (target, confidence) == (first, "exact")
            assert target.startswith(f"{target_file}:")
            # A path from `use` goes on to what the function calls at its end.
            assert "leaf" in {c.rpartition(":")[2] for c in h.callees_of(target)}
        finally:
            h.teardown()

    def test_middle_piece_finds_the_edges_of_its_function(self, tmp_path):
        """A search can return any piece; the first one has the edges."""
        h = _make_harness(tmp_path)
        try:
            for name, text in (
                ("tool.cpp", _LARGE_GROW + _LARGE_GROW.replace("int s", "float s", 1)),
                ("leaf.cpp", "int leaf(int s) { return s; }\n"),
                ("app.cpp", _USE_GROW),
            ):
                (tmp_path / name).write_text(text)
                h.index_file(name)
            h.build_graph_from_persisted()
            leaf = h.resolved_chunk_id(":function:leaf")
            use = h.resolved_chunk_id(":function:use")
            nodes = h.graph_storage.graph.nodes
            pieces = sorted(
                (n for n in nodes if ":split_block:" in n),
                key=lambda n: int(n.split(":")[1].split("-")[0]),
            )
            parts = [nodes[p]["split_part"] for p in pieces]
            second = parts.index("function", 1)
            assert parts[1] == parts[-1] == "rest"

            owners = [function_node(h.graph_storage, p) for p in pieces]
            assert owners == [pieces[0]] * second + [pieces[second]] * (
                len(pieces) - second
            )
            engine = GraphQueryEngine(h.graph_storage)
            found = {
                (e.direction, e.chunk_id)
                for e in engine.get_relationships(pieces[1], relation_types=["calls"])
            }
            assert {("inbound", use), ("outbound", leaf)} <= found
            assert engine.find_path(use, pieces[1]) is not None
            assert engine.find_path(pieces[-1], leaf) is not None
            assert {use, leaf} <= h.graph_storage.get_neighbors(pieces[1])
        finally:
            h.teardown()

    @pytest.mark.parametrize(
        ("source", "container"),
        [
            (f"struct Buffer {{\n{_LARGE_GROW}}};\n", ":struct:Buffer"),
            (f"namespace n {{\n{_LARGE_GROW}}}\n", ":namespace:n"),
        ],
        ids=["method", "in-a-namespace"],
    )
    def test_split_function_is_one_member_of_its_container(
        self, tmp_path, source, container
    ):
        """Every piece knows its container; the container holds the first one."""
        h = _make_harness(tmp_path)
        try:
            (tmp_path / "tool.h").write_text(source)
            h.index_file("tool.h")
            h.build_graph_from_persisted()
            parent = h.resolved_chunk_id(container)
            pieces = [c for c in h.store.keys() if ":split_block:" in c]  # noqa: SIM118

            assert len(pieces) > 1
            assert {
                h.store.get_chunk_metadata(p)["parent_chunk_id"] for p in pieces
            } == {parent}
            members = h.graph_storage.get_neighbors(parent, ["contains"])
            assert members == {function_node(h.graph_storage, pieces[-1])}
        finally:
            h.teardown()

    @pytest.mark.parametrize(
        ("source", "use"),
        [
            ("namespace {name} {{\n{body}}}\n", _USE_GROW),
            ("struct {name} {{\n{body}}};\n", "int use(T& t) { return t.grow(3); }\n"),
        ],
        ids=["functions", "methods"],
    )
    def test_two_large_functions_of_one_name_are_two_candidates(
        self, tmp_path, source, use
    ):
        """All candidates are pieces, but not pieces of one function."""
        h = _make_harness(tmp_path)
        try:
            for name, text in (
                ("a.cpp", source.format(name="A", body=_LARGE_GROW)),
                ("b.cpp", source.format(name="B", body=_LARGE_GROW)),
                ("app.cpp", use),
            ):
                (tmp_path / name).write_text(text)
                h.index_file(name)
            h.build_graph_from_persisted()

            bound = self._bound(h)
            assert {target.split(":")[0] for target, _ in bound} == {"a.cpp", "b.cpp"}
            assert {confidence for _, confidence in bound} == {"ambiguous"}
        finally:
            h.teardown()

    def test_two_large_overloads_are_two_symbols(self, tmp_path):
        """Their pieces share the file and name; one must not hide the other."""
        h = _make_harness(tmp_path)
        try:
            (tmp_path / "tool.cpp").write_text(
                _LARGE_GROW + _LARGE_GROW.replace("int s", "float s", 1)
            )
            h.index_file("tool.cpp")
            h.build_graph_from_persisted()
            nodes = h.graph_storage.graph.nodes
            pieces = [n for n in nodes if ":split_block:" in n]
            firsts = [n for n in pieces if nodes[n]["split_part"] == "function"]
            assert len(firsts) == 2

            with pytest.raises(SharedNameError) as shared:
                only_definition(pieces, h.graph_storage, None)

            assert sorted(shared.value.chunk_ids) == sorted(firsts)
        finally:
            h.teardown()

    def test_two_template_overloads_are_two_symbols(self, tmp_path):
        small = "template <class T>\nT grow(T s) { return s; }\n"
        h = _make_harness(tmp_path)
        try:
            (tmp_path / "tool.h").write_text(small + small.replace("T s", "T* s"))
            h.index_file("tool.h")
            h.build_graph_from_persisted()
            overloads = sorted(n for n in h.graph_storage.graph if ":template:" in n)
            assert len(overloads) == 2

            with pytest.raises(SharedNameError) as shared:
                only_definition(overloads, h.graph_storage, None)

            assert sorted(shared.value.chunk_ids) == overloads
        finally:
            h.teardown()

    def test_a_member_template_belongs_to_its_class(self, tmp_path):
        h = _make_harness(tmp_path)
        try:
            (tmp_path / "own.h").write_text(
                "struct F {\n    template <class T>\n    T grow(T s) { return s; }\n};\n"
            )
            h.index_file("own.h")
            h.build_graph_from_persisted()

            members = h.graph_storage.get_neighbors("own.h:1-4:struct:F", ["contains"])
            assert set(members) == {"own.h:2-3:template:F.grow"}
        finally:
            h.teardown()

    @pytest.mark.parametrize(
        "first_is_neighbor", [False, True], ids=["alone", "first-piece-is-ego-neighbor"]
    )
    def test_subgraph_shows_the_edges_on_the_piece_that_was_found(
        self, tmp_path, first_is_neighbor
    ):
        h = _make_harness(tmp_path)
        try:
            for name, text in (("tool.cpp", _LARGE_GROW), ("app.cpp", _USE_GROW)):
                (tmp_path / name).write_text(text)
                h.index_file(name)
            h.build_graph_from_persisted()
            use = h.resolved_chunk_id(":function:use")
            nodes = h.graph_storage.graph.nodes
            later = next(n for n in nodes if nodes[n].get("split_part") == "rest")
            first = function_node(h.graph_storage, later)
            neighbors = [first] if first_is_neighbor else []

            graph = SubgraphExtractor(h.graph_storage).extract_subgraph(
                [later, use], include_boundary_edges=True, ego_neighbor_ids=neighbors
            )

            edges = {(e.source, e.target, e.is_boundary) for e in graph.edges}
            assert {(use, later, False), (later, "leaf", True)} <= edges
            assert not any(first in (e.source, e.target) for e in graph.edges)
            assert sorted(graph.topology_order) == sorted([later, use, *neighbors])
        finally:
            h.teardown()

    @pytest.mark.parametrize(
        "prefix", ["", "template <class T>\n"], ids=["plain", "template"]
    )
    def test_split_method_is_no_target_of_a_free_function(self, tmp_path, prefix):
        """The id of a piece says `split_block`; the rule needs `method`."""
        h = _make_harness(tmp_path)
        try:
            for name, text in (
                ("other.h", f"struct Buffer {{\n{prefix}{_LARGE_GROW}}};\n"),
                ("app.cpp", _USE_GROW),
            ):
                (tmp_path / name).write_text(text)
                h.index_file(name)
            h.build_graph_from_persisted()

            assert self._bound(h) == []
        finally:
            h.teardown()

    @pytest.mark.parametrize("grows", [True, False], ids=["grows", "shrinks"])
    def test_function_that_crosses_the_split_limit_keeps_its_callers(
        self, tmp_path, grows
    ):
        small = "int grow(int s) { return s; }\n"
        before, after = (small, _LARGE_GROW) if grows else (_LARGE_GROW, small)
        h = _make_harness(tmp_path)
        try:
            for name, text in (("tool.cpp", before), ("app.cpp", _USE_GROW)):
                (tmp_path / name).write_text(text)
                h.index_file(name)
            h.build_graph_from_persisted()

            h.reindex_file("tool.cpp", after)

            [(target, confidence)] = self._bound(h)
            assert confidence == "exact"
            assert target.split(":")[2] == ("split_block" if grows else "function")
        finally:
            h.teardown()

    def test_partly_reindexed_old_index_finds_the_new_body(self, tmp_path):
        """Old nodes do not say if they have a body; the reindexed file does."""
        h = _make_harness(tmp_path)
        try:
            for name, text in (
                ("tool.h", "int grow(int s);\n"),
                ("tool.cpp", "int grow(int s) { return s; }\n"),
                ("app.cpp", '#include "tool.h"\n' + _USE_GROW),
            ):
                (tmp_path / name).write_text(text)
                h.index_file(name)
            for chunk_id, entry in list(h.store.items()):
                metadata = dict(entry["metadata"])
                metadata.pop("has_body", None)
                h.store.set(chunk_id, entry["index_id"], metadata)
            h.store.commit()
            h.build_graph_from_persisted()
            assert self._bound(h) == [("tool.cpp:1-1:function:grow", "exact")]

            h.reindex_file("tool.h", "inline int grow(int s) { return s; }\n")

            assert self._bound(h) == [("tool.h:1-1:function:grow", "exact")]
        finally:
            h.teardown()

    def test_removed_include_binds_like_a_full_index(self, tmp_path):
        files, _ = CPP_BINDING_CASES["two-symbols-one-included"]
        _, expected = CPP_BINDING_CASES["two-symbols-nothing-near"]
        h = _make_harness(tmp_path)
        try:
            for name, text in files.items():
                (tmp_path / name).write_text(text)
                h.index_file(name)
            h.build_graph_from_persisted()

            h.reindex_file("app.cpp", _USE_GROW)

            assert self._bound(h) == expected
        finally:
            h.teardown()

    def test_index_without_has_body_keeps_the_own_source_file(self, tmp_path):
        """A server update must not cost an old index its exact links."""
        h = _make_harness(tmp_path)
        try:
            for name, text in (
                ("app.cpp", "int grow(int s) { return s; }\n" + _USE_GROW),
                ("other.cpp", "bool grow(int n) { return n > 0; }\n"),
            ):
                (tmp_path / name).write_text(text)
                h.index_file(name)
            for chunk_id, entry in list(h.store.items()):
                metadata = dict(entry["metadata"])
                metadata.pop("has_body", None)
                h.store.set(chunk_id, entry["index_id"], metadata)
            h.store.commit()
            h.build_graph_from_persisted()

            caller = h.resolved_chunk_id(":function:use")
            bound = [
                (c, h.confidence(caller, c)) for c in h.callees_of(caller) if ":" in c
            ]
            assert bound == [("app.cpp:1-1:function:grow", "exact")]
        finally:
            h.teardown()

    def test_include_added_later_binds_like_a_full_index(self, tmp_path):
        """The rules read the caller's `#include` lines from the graph's own
        include nodes, so an incremental pass sees them too."""
        files, _ = CPP_BINDING_CASES["two-symbols-nothing-near"]
        _, expected = CPP_BINDING_CASES["two-symbols-one-included"]
        h = _make_harness(tmp_path)
        try:
            for name, text in files.items():
                (tmp_path / name).write_text(text)
                h.index_file(name)
            h.build_graph_from_persisted()

            h.reindex_file("app.cpp", '#include "a.h"\n' + _USE_GROW)

            caller = h.resolved_chunk_id(":function:use")
            bound = sorted(
                (c, h.confidence(caller, c)) for c in h.callees_of(caller) if ":" in c
            )
            assert bound == expected
        finally:
            h.teardown()

    @pytest.mark.parametrize(
        ("before", "after", "bound_to"),
        [
            ("int grow(int s);\n", "inline int grow(int s) { return s; }\n", "tool.h"),
            (
                "inline int grow(int s) { return s; }\n",
                "int grow(int s);\n",
                "tool.cpp",
            ),
        ],
        ids=["gains-a-body", "loses-its-body"],
    )
    def test_changed_header_moves_the_calls_of_other_files(
        self, tmp_path, before, after, bound_to
    ):
        """Only the header changes; its chunk keeps its lines, kind and name."""
        h = _make_harness(tmp_path)
        try:
            for name, text in (
                ("tool.h", before),
                ("tool.cpp", "int grow(int s) { return s; }\n"),
                ("app.cpp", '#include "tool.h"\n' + _USE_GROW),
            ):
                (tmp_path / name).write_text(text)
                h.index_file(name)
            h.build_graph_from_persisted()

            h.reindex_file("tool.h", after)

            caller = h.resolved_chunk_id(":function:use")
            bound = [
                (c, h.confidence(caller, c)) for c in h.callees_of(caller) if ":" in c
            ]
            assert bound == [(f"{bound_to}:1-1:function:grow", "exact")]
        finally:
            h.teardown()

    @pytest.mark.parametrize(
        ("chunk_id", "expected"),
        [
            ("v.h:5-5:method:Foo.run", ("Foo", "run")),
            ("v.cpp:9-20:function:ns.Foo<T>::run", ("Foo", "run")),
            ("v.cpp:9-20:function:F<Box<T>>::parse", ("F", "parse")),
            ("v.cpp:9-20:function:a::b.Map<K, Box<V>>::Node<K>::get", ("Node", "get")),
            ("v.cpp:1-3:function:parse", ("parse",)),
        ],
        ids=["declared", "templated-parent", "nested", "templated-scopes", "free"],
    )
    def test_symbol_of_a_chunk_ignores_template_arguments(self, chunk_id, expected):
        assert _innermost_name(chunk_id) == expected


class TestRustSplitFunction:
    """Its pieces stay one function in the call graph (ADR-0098)."""

    _BODY = "".join(
        f"        if value > {i} {{ value -= {i} * value; }}\n" for i in range(200)
    )
    _GROW = (
        f"    /// Grows.\n    pub fn grow(&mut self, mut value: i64) {{\n{_BODY}"
        "        self.leaf();\n    }\n    fn leaf(&self) {}\n"
    )
    _FILES = {
        "a.rs": f"pub struct A;\nimpl A {{\n{_GROW}"
        "    pub fn user(&mut self) { self.grow(1); }\n}\n",
        "b.rs": f"pub struct B;\nimpl B {{\n{_GROW}}}\n",
        "c.rs": "fn go(x: Thing) { x.grow(2); }\n",
    }

    @pytest.fixture
    def built(self, tmp_path):
        h = _make_harness(tmp_path)
        for name, text in self._FILES.items():
            (tmp_path / name).write_text(text)
            h.index_file(name)
        h.build_graph_from_persisted()
        yield h
        h.teardown()

    @staticmethod
    def _pieces(h, file):
        return sorted(
            (
                n
                for n in h.graph_storage.graph
                if n.startswith(f"{file}:") and ":split_block:" in n
            ),
            key=lambda n: int(n.split(":")[1].split("-")[0]),
        )

    def test_later_piece_finds_the_calls_of_its_own_method(self, built):
        engine = GraphQueryEngine(built.graph_storage)
        leaf_a = built.resolved_chunk_id(":method:A.leaf")
        leaf_b = built.resolved_chunk_id(":method:B.leaf")
        last_b = self._pieces(built, "b.rs")[-1]

        assert engine.find_path(last_b, leaf_b) is not None
        assert engine.find_path(last_b, leaf_a) is None

    def test_a_call_through_self_binds_to_the_first_piece(self, built):
        first, *others = self._pieces(built, "a.rs")
        user = built.resolved_chunk_id(":method:A.user")

        assert others
        edge = built.graph_storage.graph.edges[user, first, "calls"]
        assert edge["confidence"] == "exact"

    def test_two_large_methods_of_one_name_are_two_candidates(self, built):
        go = built.resolved_chunk_id(":function:go")
        targets = {
            (callee, edge["confidence"])
            for _, callee, edge in built.graph_storage.graph.out_edges(go, data=True)
            if ":split_block:" in callee
        }

        assert targets == {
            (self._pieces(built, "a.rs")[0], "ambiguous"),
            (self._pieces(built, "b.rs")[0], "ambiguous"),
        }

    def test_scip_can_find_the_method_by_the_line_of_its_name(self, built):
        """The name is above the body; ADR-0091 also needs to know it is a method."""
        locations = _rust_locations(built.graph._definitions())
        first, *others = self._pieces(built, "a.rs")
        _, start, end, kind = locations[first]
        name_line = (
            self._FILES["a.rs"]
            .split("\n")
            .index("    pub fn grow(&mut self, mut value: i64) {")
        )

        assert start <= name_line + 1 <= end
        assert kind == "method"
        assert not set(others) & set(locations)

    @pytest.mark.parametrize("grows", [True, False], ids=["grows", "shrinks"])
    def test_method_that_crosses_the_split_limit_keeps_its_callers(self, built, grows):
        large = self._FILES["a.rs"]
        small = large.replace(self._BODY, "")
        built.reindex_file("a.rs", small)
        if grows:
            built.reindex_file("a.rs", large)

        user = built.resolved_chunk_id(":method:A.user")
        [target] = [
            callee
            for _, callee, edge in built.graph_storage.graph.out_edges(user, data=True)
            if edge.get("confidence") == "exact"
        ]
        assert target.split(":")[2] == ("split_block" if grows else "method")


class TestPythonSplitFunction:
    def test_later_piece_finds_the_calls_of_its_function(self, tmp_path):
        """Both `grow` have pieces of one name; the enclosing class tells them apart."""
        body = "".join(
            f"        if s > {i}:\n            s -= {i}\n" for i in range(400)
        )
        grow = f"    def grow(self, s):\n{body}        return leaf(s)\n"
        h = _make_harness(tmp_path)
        try:
            for name, text in (
                ("leaf.py", "def leaf(s):\n    return s\n"),
                ("tool.py", f"class First:\n{grow}\n\nclass Second:\n{grow}"),
            ):
                (tmp_path / name).write_text(text)
                h.index_file(name)
            h.build_graph_from_persisted()
            leaf = h.resolved_chunk_id(":function:leaf")
            engine = GraphQueryEngine(h.graph_storage)

            for symbol in ("First.grow", "Second.grow"):
                pieces = sorted(
                    (n for n in h.graph_storage.graph if n.endswith(f":{symbol}")),
                    key=lambda n: int(n.split(":")[1].split("-")[0]),
                )
                assert len(pieces) > 1
                assert {function_node(h.graph_storage, p) for p in pieces} == {
                    pieces[0]
                }
                calls = engine.get_relationships(pieces[-1], relation_types=["calls"])
                assert ("outbound", leaf) in {(e.direction, e.chunk_id) for e in calls}
                # What a search adds stays that of the piece: measured in ADR-0098.
                assert leaf not in h.graph_storage.get_neighbors(pieces[-1])
        finally:
            h.teardown()

    def test_large_getter_and_setter_show_their_own_calls(self, tmp_path):
        body = "".join(
            f"        if s > {i}:\n            s -= {i}\n" for i in range(400)
        )
        getter = f"    @property\n    def x(self):\n        s = 1\n{body}        return one(s)\n"
        setter = f"    @x.setter\n    def x(self, s):\n{body}        two(s)\n"
        h = _make_harness(tmp_path)
        try:
            for name, text in (
                (
                    "lib.py",
                    "def one(s):\n    return s\n\n\ndef two(s):\n    return s\n",
                ),
                ("tool.py", f"class A:\n{getter}\n{setter}"),
            ):
                (tmp_path / name).write_text(text)
                h.index_file(name)
            h.build_graph_from_persisted()
            one, two = (h.resolved_chunk_id(f":function:{n}") for n in ("one", "two"))
            pieces = sorted(
                (n for n in h.graph_storage.graph if ":split_block:" in n),
                key=lambda n: int(n.split(":")[1].split("-")[0]),
            )
            engine = GraphQueryEngine(h.graph_storage)

            assert engine.find_path(pieces[1], one) is not None
            assert engine.find_path(pieces[1], two) is None
            assert engine.find_path(pieces[-1], two) is not None
            assert engine.find_path(pieces[-1], one) is None

            # A setter that calls nothing does not show the calls of the getter.
            silent = setter.replace("        two(s)\n", "")
            h.reindex_file("tool.py", f"class A:\n{getter}\n{silent}")
            last = max(
                (n for n in h.graph_storage.graph if ":split_block:" in n),
                key=lambda n: int(n.split(":")[1].split("-")[0]),
            )
            assert engine.find_path(last, one) is None
        finally:
            h.teardown()

    def test_the_first_piece_has_all_calls(self, tmp_path):
        """A piece that starts with a comment can be valid Python on its own."""
        steps = "".join(
            f"        # Step {i}.\n        s = step_{i % 3}(s, {i}) - {i} * other\n"
            for i in range(200)
        )
        h = _make_harness(tmp_path)
        try:
            (tmp_path / "tool.py").write_text(
                f"def grow(s):\n    with lock():\n{steps}    return leaf(s)\n"
            )
            h.index_file("tool.py")
            h.build_graph_from_persisted()
            pieces = [n for n in h.graph_storage.graph if ":split_block:" in n]
            calls = {n: set(h.graph_storage.get_callees(n)) for n in pieces}
            first = min(pieces, key=lambda n: int(n.split(":")[1].split("-")[0]))

            assert len(pieces) > 1
            assert calls.pop(first) == {"lock", "step_0", "step_1", "step_2", "leaf"}
            assert not any(calls.values())
        finally:
            h.teardown()

    def test_calls_use_the_imports_of_the_file(self, tmp_path):
        """A large function reads its calls with the file's imports, as a small one."""
        steps = "".join(f"    s = s * {i} - {i} * other\n" for i in range(400))
        h = _make_harness(tmp_path)
        try:
            (tmp_path / "tool.py").write_text(
                "import argparse\n\n\n"
                "def small():\n    return argparse.ArgumentParser()\n\n\n"
                f"def large(s):\n    p = argparse.ArgumentParser()\n{steps}    return p\n"
            )
            h.index_file("tool.py")
            h.build_graph_from_persisted()
            graph = h.graph_storage.graph
            calls = {
                name: {
                    c
                    for n in graph
                    if n.endswith(f":{name}")
                    for c in h.graph_storage.get_callees(n)
                }
                for name in ("small", "large")
            }

            assert any(":split_block:large" in n for n in graph)
            assert calls["large"] == calls["small"] == {"argparse.ArgumentParser"}
        finally:
            h.teardown()

    def test_a_file_with_a_byte_order_mark_has_calls(self, tmp_path):
        """Editors on Windows write the mark, and ast.parse refuses it in a string."""
        steps = "".join(f"    s = s * {i} - {i} * other\n" for i in range(400))
        h = _make_harness(tmp_path)
        try:
            h.reindex_file(
                "tool.py", f"\ufeffdef large(s):\n{steps}    return leaf(s)\n"
            )
            calls = {
                c
                for n in h.graph_storage.graph
                if n.endswith(":split_block:large")
                for c in h.graph_storage.get_callees(n)
            }

            assert calls == {"leaf"}
        finally:
            h.teardown()

    def test_a_changed_import_is_read_again(self, tmp_path):
        """One GraphIntegration serves many index runs, so it keeps no old imports."""
        body = "    p = codec.load(s)\n" + "".join(
            f"    s = s * {i} - {i} * other\n" for i in range(400)
        )
        text = f"import json as codec\n\n\ndef large(s):\n{body}    return p\n"
        h = _make_harness(tmp_path)
        try:
            h.reindex_file("tool.py", text)
            h.reindex_file("tool.py", text.replace("import json", "import yaml"))
            calls = {
                c
                for n in h.graph_storage.graph
                if n.endswith(":split_block:large")
                for c in h.graph_storage.get_callees(n)
            }

            assert calls == {"yaml.load"}
        finally:
            h.teardown()

    def test_two_large_methods_of_one_name_are_two_candidates(self, tmp_path):
        """All candidates are pieces, but not pieces of one method."""
        body = "".join(
            f"        if s > {i}:\n            s -= {i}\n" for i in range(400)
        )
        h = _make_harness(tmp_path)
        try:
            for name, text in (
                ("a.py", f"class A:\n    def grow(self, s):\n{body}"),
                ("b.py", f"class B:\n    def grow(self, s):\n{body}"),
                ("app.py", "def go(thing):\n    thing.grow(2)\n"),
            ):
                (tmp_path / name).write_text(text)
                h.index_file(name)
            h.build_graph_from_persisted()
            go = h.resolved_chunk_id(":function:go")

            targets = [
                (callee.split(":")[0], edge["confidence"])
                for _, callee, edge in h.graph_storage.graph.out_edges(go, data=True)
                if ":split_block:" in callee
            ]
            assert sorted(targets) == [("a.py", "ambiguous"), ("b.py", "ambiguous")]
        finally:
            h.teardown()

    @pytest.mark.parametrize(
        "small",
        [
            "@overload\ndef grow(s: int) -> int: ...\n",
            "def grow(s):\n    return s\n",
        ],
        ids=["overload-stub", "earlier-definition"],
    )
    def test_small_function_of_the_same_name_is_not_the_first_piece(
        self, tmp_path, small
    ):
        body = "".join(f"    if s > {i}:\n        s -= {i}\n" for i in range(400))
        h = _make_harness(tmp_path)
        try:
            (tmp_path / "tool.py").write_text(f"{small}\ndef grow(s):\n{body}")
            h.index_file("tool.py")
            h.build_graph_from_persisted()
            pieces = [n for n in h.graph_storage.graph if ":split_block:" in n]
            first = min(pieces, key=lambda n: int(n.split(":")[1].split("-")[0]))

            assert len(pieces) > 1
            assert {function_node(h.graph_storage, p) for p in pieces} == {first}
        finally:
            h.teardown()


class TestBuiltinFalsePositiveGuard:
    """Regression: calls to builtins/common stdlib methods must not produce a
    false 'recovered'/'ambiguous' edge to an unrelated project chunk."""

    def test_builtin_call_stays_phantom_not_ambiguous(self, tmp_path):
        (tmp_path / "e.py").write_text(
            "def uses_builtin():\n    return len([1, 2, 3])\n"
        )
        h = _make_harness(tmp_path)
        try:
            h.index_file("e.py")
            h.build_graph_from_persisted()

            callees = h.callees_of(":function:uses_builtin")
            assert callees == ["len"], (
                f"Expected only the phantom 'len' node, got {callees}"
            )
            conf = h.confidence(":function:uses_builtin", "len")
            assert conf != "ambiguous", f"builtin call falsely tagged ambiguous: {conf}"
        finally:
            h.teardown()


class TestPythonBareCall:
    """``close()`` never calls a method: only ``obj.close()`` does."""

    SESSION = """class Session:
    def close(self):
        return 1

    @property
    def size(self):
        return 2


def helper():
    return 3
"""

    def _build(self, tmp_path, use):
        (tmp_path / "session.py").write_text(self.SESSION, encoding="utf-8")
        (tmp_path / "use.py").write_text(use, encoding="utf-8")
        h = _make_harness(tmp_path)
        for name in ("session.py", "use.py"):
            h.index_file(name)
        h.build_graph_from_persisted()
        return h

    def _links(self, h, target):
        """(caller's callees, callers of *target*) as a query sees them."""
        engine = GraphQueryEngine(h.graph_storage)
        callers = engine.get_relationships(
            h.resolved_chunk_id(target), direction="inbound", relation_types=["calls"]
        )
        return h.callees_of(":function:use"), [c.chunk_id for c in callers]

    @pytest.mark.parametrize(
        ("use", "target"),
        [
            ("def use(close):\n    return close()\n", ":Session.close"),
            ("def use(size):\n    return size()\n", ":Session.size"),
        ],
        ids=["method", "property"],
    )
    def test_bare_call_is_no_call_of_a_method(self, tmp_path, use, target):
        h = self._build(tmp_path, use)
        try:
            callees, callers = self._links(h, target)
            assert h.resolved_chunk_id(target) not in callees
            assert callers == []
        finally:
            h.teardown()

    @pytest.mark.parametrize(
        ("use", "target"),
        [
            ("def use(s):\n    return s.close()\n", ":Session.close"),
            ("def use(s, close):\n    s.close()\n    close()\n", ":Session.close"),
            ("def use(s, close):\n    close()\n    s.close()\n", ":Session.close"),
            ("def use():\n    return helper()\n", ":function:helper"),
        ],
        ids=["method-call", "method-call-first", "bare-call-first", "function"],
    )
    def test_other_calls_keep_their_target(self, tmp_path, use, target):
        """Guards the rule: these held before it too."""
        h = self._build(tmp_path, use)
        try:
            callees, callers = self._links(h, target)
            assert h.resolved_chunk_id(target) in callees
            assert callers == [h.resolved_chunk_id(":function:use")]
        finally:
            h.teardown()

    @pytest.mark.parametrize(
        ("use", "caller", "target", "is_call"),
        [
            (
                "class Table:\n    def row():\n        return 1\n\n    ROWS = row()\n",
                ":class:Table",
                ":Table.row",
                True,
            ),
            (
                "def Session(close):\n    return close()\n",
                ":function:Session",
                ":Session.close",
                False,
            ),
            (
                "class Session:\n    CLOSED = close()\n",
                "use.py:1-2:class:Session",
                ":Session.close",
                False,
            ),
        ],
        ids=["own-class", "function-named-like-the-class", "namesake-in-another-file"],
    )
    def test_only_the_body_of_the_class_calls_its_functions_bare(
        self, tmp_path, use, caller, target, is_call
    ):
        """The own-class case guards the rule: its link was there before it."""
        h = self._build(tmp_path, use)
        try:
            called = h.resolved_chunk_id(target) in h.callees_of(caller)
            assert called is is_call
        finally:
            h.teardown()

    @pytest.mark.parametrize(
        "use",
        [
            "def use(helper):\n    return helper()\n",
            "def use(*helper):\n    return helper()\n",
            "def use(s):\n    helper = s.make\n    return helper()\n",
            "def use(s):\n    for helper in s:\n        helper()\n",
            "def use(s):\n    with s as helper:\n        helper()\n",
            "def use(s):\n    return [helper() for helper in s]\n",
            "def use():\n    def helper():\n        return 1\n\n    return helper()\n",
            "def use(helper):\n    return lambda: [helper() for _ in 'ab']\n",
            "def use(s):\n    return [x for helper in s for x in helper()]\n",
            "def use(s):\n    [(helper := x) for x in s]\n    return helper()\n",
            "def use(s):\n    try:\n        s()\n    except OSError as helper:\n        helper()\n",
            "def use(s):\n    match s:\n        case [helper]:\n            helper()\n",
            "def use(s):\n    match s:\n        case [_, *helper]:\n            helper()\n",
            "def use(s):\n    match s:\n        case {'a': 1, **helper}:\n            helper()\n",
        ],
        ids=[
            "parameter",
            "star-parameter",
            "variable",
            "loop",
            "with",
            "comprehension",
            "nested-function",
            "outer-parameter",
            "second-iterable",
            "walrus-in-a-comprehension",
            "except-as",
            "match-name",
            "match-star",
            "match-rest",
        ],
    )
    def test_a_local_name_is_no_function_of_the_project(self, tmp_path, use):
        h = self._build(tmp_path, use)
        try:
            callees, callers = self._links(h, ":function:helper")
            assert not [c for c in callees if "helper" in c]
            assert callers == []
        finally:
            h.teardown()

    @pytest.mark.parametrize(
        "use",
        [
            "def use():\n    from session import helper\n\n    return helper()\n",
            "def use(s):\n    s.helper = 1\n    return helper()\n",
            "def use(s):\n    [helper for helper in s]\n    return helper()\n",
            "def use():\n    def other(helper):\n        return 1\n\n    return helper()\n",
            "def use():\n    class A:\n        helper = 1\n\n    return helper()\n",
            "def use(a=helper()):\n    helper = 1\n    return helper\n",
            "def use(a=lambda helper: 1):\n    return helper()\n",
            "def use():\n    global helper\n    helper = helper()\n",
            "def use():\n    return [x for helper in helper() for x in helper]\n",
        ],
        ids=[
            "imported-here",
            "attribute",
            "name-of-a-comprehension",
            "parameter-of-a-nested-function",
            "name-in-a-class-body",
            "default-value",
            "lambda-as-default-value",
            "global",
            "first-iterable",
        ],
    )
    def test_a_name_of_another_scope_keeps_the_link(self, tmp_path, use):
        """Guards the rule: these held before it too."""
        h = self._build(tmp_path, use)
        try:
            callees, _ = self._links(h, ":function:helper")
            assert h.resolved_chunk_id(":function:helper") in callees
        finally:
            h.teardown()

    def test_a_function_keeps_callers_when_a_method_shares_its_name(self, tmp_path):
        """Guards the rule: "main" is App.main and a function at the same depth."""
        storage = CodeGraphStorage("t", storage_dir=tmp_path)
        target = "a.py:1-2:function:target"
        function, method = "b.rs:1-2:function:main", "c.py:3-4:method:App.main"
        caller = "d.py:1-2:function:start"
        for chunk_id, name, language in (
            (target, "target", "python"),
            (function, "main", ""),
            (method, "main", "python"),
            (caller, "start", "python"),
        ):
            path, _, kind = chunk_id.split(":")[:3]
            storage.add_node(chunk_id, name, kind, path, language)
        engine = GraphQueryEngine(storage)
        engine._bare_name_is_unambiguous = lambda name, chunk_id: True
        storage.add_call_edge(function, target, is_resolved=True)
        storage.add_call_edge(method, target, is_resolved=True)
        storage.add_call_edge(caller, "main", is_method_call=False)

        entries = engine.get_relationships(
            target, direction="inbound", relation_types=["calls"], max_depth=2
        )

        assert caller in [e.chunk_id for e in entries]

    @pytest.mark.parametrize(
        ("receiver", "is_foreign"),
        [
            ("Path(p)", True),
            ("pathlib.Path(p)", True),
            ("str(p)", True),
            ('f"{p}"', True),
            ("Session()", False),
            ("type(p)", False),
            ("make(p)", False),
            ("p", False),
        ],
        ids=[
            "path",
            "module-path",
            "str",
            "f-string",
            "project",
            "class-of-an-object",
            "function",
            "name",
        ],
    )
    def test_method_of_a_standard_type_is_no_project_method(
        self, tmp_path, receiver, is_foreign
    ):
        """The cases that keep their link guard the rule: they held before it."""
        use = (
            "import pathlib\nfrom pathlib import Path\n\n"
            "from session import Session\n\n\n"
            f"def use(p, make):\n    return {receiver}.close()\n"
        )
        h = self._build(tmp_path, use)
        try:
            callees, callers = self._links(h, ":Session.close")
            assert (h.resolved_chunk_id(":Session.close") in callees) is not is_foreign
            assert (callers == []) is is_foreign
        finally:
            h.teardown()
