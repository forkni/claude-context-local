"""Characterization tests for the Rust call-graph Wall-1 walk.

`RustChunker._extra_metadata`/`_extract_call_and_related_metadata`
(chunking/languages/rust.py) walk a `function_item`'s body via
`_dispatch_call_site`, and `EDGE_EMISSION_SPECS["rust"]`
(chunking/relationships/edge_specs.py) materializes the results into
`chunk.calls`/`chunk.relationships` -- the same `materialize_call_edges`/
`materialize_relationship_edges` seam GLSL and C-family flow through (see
`test_glsl_relationships.py`, `test_c_family_relationships.py`, whose
`_rels` helper and per-edge assertion style this file mirrors).

This file pins the full Wall-1 walk's target shapes: plain calls,
`self.`-receiver method calls (the exactness lever -- `qualified` is set to
`"ImplType::method"`, unlike C-family which has no receiver-type info at
all), other-receiver method calls (name-only, `qualified=None`),
`Type::method`/`Self::method`/`mod::fn` scoped calls, `std::`/`core::`/
`alloc::`-qualified calls (dropped), generic (turbofish) calls, struct-
literal INSTANTIATES, `impl Trait for Type` IMPLEMENTS, trait supertrait
INHERITS, and both function-nested and mod-level `use` IMPORTS (plain and
aliased; grouped/glob skipped). `macro_invocation` (e.g. `format!(...)`)
is never a `call_expression`, so it needs no explicit assertion beyond
"absent from `chunk.calls`" -- there is no code path that could add it.
"""

from pathlib import Path

import pytest

from chunking.multi_language_chunker import MultiLanguageChunker
from chunking.relationships.relationship_types import RelationshipType


# Fixture exercising every call/relationship shape the Rust Wall-1 walk
# targets. Line numbers below are asserted directly in relationship tests,
# so any edit to this constant must keep line numbers in sync.
_RUST_FIXTURE_SOURCE = """\
fn helper() -> i32 {
    1
}

fn identity<T>(value: T) -> T {
    value
}

fn free_function_calls() -> i32 {
    let a = helper();
    identity::<i32>(a)
}

fn drops_std_qualified_call() -> i32 {
    std::mem::drop(0);
    5
}

struct Point {
    x: f64,
    y: f64,
}

struct Helper;

impl Helper {
    fn compute(&self) -> i32 {
        1
    }
}

impl Point {
    fn new(x: f64, y: f64) -> Self {
        Point { x, y }
    }

    fn combined(&self) -> f64 {
        let a = self.helper_method();
        let b = Point::static_helper();
        let c = Self::other_static();
        a + b + c
    }

    fn helper_method(&self) -> f64 {
        self.x
    }

    fn static_helper() -> f64 {
        1.0
    }

    fn other_static() -> f64 {
        2.0
    }
}

fn other_receiver_call(h: &Helper) -> i32 {
    h.compute()
}

struct Circle {
    radius: f64,
}

impl Display for Circle {
    fn fmt(&self) -> String {
        format!("Circle")
    }
}

trait Shape {
    fn area(&self) -> f64;
}

trait Named: Shape + std::fmt::Display {
    fn name(&self) -> String;
}

fn uses_nested_import() -> i32 {
    use std::cmp::max;
    max(1, 2)
}

mod geometry {
    use super::Point;
    use super::Helper as H;
    use std::collections::{HashMap, HashSet};
    use std::io::*;

    pub fn unit_length() -> f64 {
        1.0
    }
}

fn mod_call() -> f64 {
    geometry::unit_length()
}
"""


_ITEMS_SOURCE = """\
static RUNNING: LazyLock<bool> =
    LazyLock::new(|| spawn(|may| monitor(may)).is_ok());

fn plain() { in_function(); }

thread_local! { static BUFFER: RefCell<u8> = RefCell::new(first()); }

mod inner {
    static NEXT: LazyLock<u8> = LazyLock::new(|| second());
    fn nested() { in_nested(); }
}

impl Limits {
    const TOP: Limits = Limits::limit(Self::cap(), Point { x: 1 });
    const PLAIN: usize = 4;
    fn method(&self) { in_method(); }
}

trait Sized {
    const SIZE: usize = third();
    fn size(&self) -> usize { in_default() }
}
"""


def test_calls_of_statics_and_constants_belong_to_the_enclosing_chunk(tmp_path):
    (tmp_path / "a.rs").write_text(_ITEMS_SOURCE, encoding="utf-8")
    chunks = MultiLanguageChunker(str(tmp_path)).chunk_file(str(tmp_path / "a.rs"))
    calls = {
        (chunk.chunk_type, chunk.start_line): sorted(
            call.callee_qualified or call.callee_name for call in chunk.calls
        )
        for chunk in chunks
        if chunk.calls
    }
    assert calls == {
        ("module_preamble", 1): ["LazyLock::new", "is_ok", "monitor", "spawn"],
        ("function", 4): ["in_function"],
        ("module_preamble", 6): ["first", "new"],
        ("module", 8): ["LazyLock::new", "second"],
        ("function", 10): ["in_nested"],
        ("impl", 13): ["Limits::cap", "Limits::limit"],
        ("method", 16): ["in_method"],
        ("trait", 19): ["third"],
        ("method", 21): ["in_default"],
    }
    limits = next(c for c in chunks if c.start_line == 13)
    assert [
        r.target_name
        for r in limits.relationships
        if r.relationship_type.value == "instantiates"
    ] == ["Point"]
    macro = next(c for c in chunks if c.start_line == 6)
    assert all(call.in_macro for call in macro.calls)


@pytest.mark.parametrize(
    "source",
    [
        "const N: usize = 4;",
        "static F: fn() -> bool = monitor;",
        "macro_rules! check { () => { monitor() } }",
    ],
    ids=["no-call", "function-as-value", "macro-definition"],
)
def test_statics_without_a_call_keep_a_plain_chunk(tmp_path, source):
    """Guards what was already right: naming a function does not call it."""
    (tmp_path / "a.rs").write_text(source + "\n", encoding="utf-8")
    (chunk,) = MultiLanguageChunker(str(tmp_path)).chunk_file(str(tmp_path / "a.rs"))
    assert not chunk.calls and not chunk.relationships


def _calls_by_type(tmp_path, source: bytes) -> dict[str, list[str]]:
    (tmp_path / "a.rs").write_bytes(source)
    chunks = MultiLanguageChunker(str(tmp_path)).chunk_file(str(tmp_path / "a.rs"))
    return {
        chunk.chunk_type: [call.callee_name for call in chunk.calls]
        for chunk in chunks
        if chunk.calls
    }


def test_item_inside_a_constant_keeps_its_own_calls(tmp_path):
    """`helper` has a chunk, so `work` is no call of the module too."""
    source = b"mod m { const _: () = { fn helper() { work(); } helper(); }; }"
    assert _calls_by_type(tmp_path, source) == {
        "module": ["helper"],
        "function": ["work"],
    }


def test_statics_on_the_line_of_a_function_keep_all_calls(tmp_path):
    """Both runs of statics become one chunk, as they share a line."""
    source = (
        b"static A: u8 = a();\nstatic B: u8 = b();\nconst C: u8 = 0; "
        b"fn mid() {} static D: u8 = d();\n"
    )
    assert _calls_by_type(tmp_path, source) == {"module_preamble": ["a", "b", "d"]}


def test_static_after_a_byte_order_mark_and_other_letters(tmp_path):
    source = "\ufeff// \u00e9\u00e9\r\nstatic A: u8 =\r\n    first();\r\n"
    assert _calls_by_type(tmp_path, source.encode()) == {"module_preamble": ["first"]}


@pytest.fixture
def rust_chunks(tmp_path: Path):
    """Chunk `_RUST_FIXTURE_SOURCE` through the real MultiLanguageChunker -> RustChunker path."""
    file_path = tmp_path / "fixture.rs"
    file_path.write_text(_RUST_FIXTURE_SOURCE, encoding="utf-8")

    chunker = MultiLanguageChunker(root_path=str(tmp_path))
    return chunker.chunk_file(str(file_path))


def _chunk(
    chunks, name: str, chunk_type: str | None = None, parent_name: str | None = None
):
    """Find a chunk by `.name`, disambiguating same-named nodes (a struct and
    its own `impl` block both surface a chunk named after the struct, e.g.
    `struct Point` + `impl Point`) by `.chunk_type`, and same-named members
    by `.parent_name`."""
    for c in chunks:
        if (
            c.name == name
            and (chunk_type is None or c.chunk_type == chunk_type)
            and (parent_name is None or c.parent_name == parent_name)
        ):
            return c
    raise AssertionError(
        f"no chunk named {name!r} (chunk_type={chunk_type!r}, parent_name={parent_name!r})"
    )


def _rels(chunk, rel_type: RelationshipType):
    """Filter `chunk.relationships` to one edge type. Mirrors `test_glsl_relationships.py`."""
    return [r for r in (chunk.relationships or []) if r.relationship_type == rel_type]


# ===== plain / generic / std-qualified calls =====


def test_free_function_plain_and_generic_calls(rust_chunks):
    """`helper()` (plain `identifier`) and `identity::<i32>(a)` (`generic_function`
    wrapping an `identifier`, peeled by the recursive re-dispatch) are both
    recognized as unqualified, non-method calls."""
    chunk = _chunk(rust_chunks, "free_function_calls")
    assert chunk.chunk_type == "function"
    assert [
        (c.callee_name, c.is_method_call, c.callee_qualified) for c in chunk.calls
    ] == [("helper", False, None), ("identity", False, None)]
    assert not chunk.relationships


def test_std_qualified_call_is_dropped(rust_chunks):
    """`std::mem::drop(0)` is a `scoped_identifier` whose full text starts with
    `std::` -- `_is_rust_std_qualified` drops it at parse time, so it never
    reaches `chunk.calls` at all (the Rust analogue of C-family's `std::sort`
    filter, checked before any `Self::` rewrite logic)."""
    chunk = _chunk(rust_chunks, "drops_std_qualified_call")
    assert chunk.calls == []


# ===== self-receiver / other-receiver / Type:: / Self:: method calls =====


def test_self_receiver_and_scoped_calls_carry_qualified_names(rust_chunks):
    """`combined` is the exactness-lever test: `self.helper_method()` (bare-`self`
    receiver) resolves `callee_qualified` to `"Point::helper_method"` --
    type-scoped at parse time, unlike C++'s receiver-blind method calls.
    `Point::static_helper()` (`scoped_identifier`, plain type path) and
    `Self::other_static()` (`scoped_identifier`, `Self` rewritten to the
    enclosing impl's type by text) both land on the identical
    `"Point::<method>"` spelling -- the key Wall-2's qualified-first lookup
    needs, whether or not the call site literally spelled out the type name.
    """
    chunk = _chunk(rust_chunks, "combined", parent_name="Point")
    assert chunk.chunk_type == "method"
    assert [
        (c.callee_name, c.is_method_call, c.callee_qualified) for c in chunk.calls
    ] == [
        ("helper_method", True, "Point::helper_method"),
        ("static_helper", False, "Point::static_helper"),
        ("other_static", False, "Point::other_static"),
    ]


def test_field_access_without_call_is_not_a_call_site(rust_chunks):
    """`self.x` (bare field access, never wrapped in a `call_expression`) must
    never appear in `chunk.calls` -- only `self.<method>()` shapes do."""
    chunk = _chunk(rust_chunks, "helper_method", parent_name="Point")
    assert chunk.calls == []


def test_other_receiver_method_call_is_unqualified(rust_chunks):
    """`h.compute()` -- receiver `h` is an ordinary identifier, not a bare `self`
    node, so this is a method call (`is_method_call=True`) but stays
    `callee_qualified=None`: the ambiguous case Wall-2 downgrades to
    `"ambiguous"` confidence, same as every C-family method call."""
    chunk = _chunk(rust_chunks, "other_receiver_call")
    assert [
        (c.callee_name, c.is_method_call, c.callee_qualified) for c in chunk.calls
    ] == [("compute", True, None)]


# ===== INSTANTIATES =====


def test_struct_literal_emits_instantiates_relationship(rust_chunks):
    """`Point { x, y }` inside `Point::new` -> one INSTANTIATES edge, the struct's
    own bare type name via `_peel_type_name`."""
    chunk = _chunk(rust_chunks, "new", parent_name="Point")
    edges = _rels(chunk, RelationshipType.INSTANTIATES)
    assert len(edges) == 1
    edge = edges[0]
    assert edge.target_name == "Point"
    assert edge.line_number == 34
    assert edge.metadata == {}


# ===== IMPLEMENTS =====


def test_trait_impl_emits_implements_relationship(rust_chunks):
    """`impl Display for Circle` -> one IMPLEMENTS edge naming the trait, read
    off the impl's `trait` field directly (unambiguous regardless of the
    trait-vs-Self-type document-order trap `_extra_metadata`'s docstring
    describes). `Circle::fmt`'s own `format!(...)` is a `macro_invocation`,
    never a `call_expression`, so it stays absent from `chunk.calls`."""
    impl_chunk = _chunk(rust_chunks, "Circle", chunk_type="impl")
    edges = _rels(impl_chunk, RelationshipType.IMPLEMENTS)
    assert len(edges) == 1
    edge = edges[0]
    assert edge.target_name == "Display"
    assert edge.line_number == 65
    assert edge.metadata == {}

    fmt_chunk = _chunk(rust_chunks, "fmt", parent_name="Circle")
    assert fmt_chunk.chunk_type == "method"
    assert fmt_chunk.calls == []


def test_inherent_impl_has_no_implements_relationship(rust_chunks):
    """`impl Point { ... }` (no `trait` field) must never emit an IMPLEMENTS
    edge -- distinguishes an inherent impl from a trait impl."""
    impl_chunk = _chunk(rust_chunks, "Point", chunk_type="impl")
    assert _rels(impl_chunk, RelationshipType.IMPLEMENTS) == []


# ===== INHERITS =====


def test_trait_supertrait_bounds_emit_inherits_relationships(rust_chunks):
    """`trait Named: Shape + std::fmt::Display` -> two INHERITS edges, one per
    `+`-separated bound: a plain `type_identifier` (`Shape`) and a
    `scoped_type_identifier` peeled to its last segment (`Display`), both
    read directly off the trait's own `bounds` field (never a subtree walk,
    so it can't double-count against anything nested deeper)."""
    chunk = _chunk(rust_chunks, "Named", chunk_type="trait")
    edges = _rels(chunk, RelationshipType.INHERITS)
    assert [(e.target_name, e.line_number, e.metadata) for e in edges] == [
        ("Shape", 75, {}),
        ("Display", 75, {}),
    ]


def test_trait_without_supertrait_bounds_has_no_inherits_relationship(rust_chunks):
    """`trait Shape { ... }` has no `bounds` field at all -> no INHERITS edges."""
    chunk = _chunk(rust_chunks, "Shape", chunk_type="trait")
    assert _rels(chunk, RelationshipType.INHERITS) == []


# ===== IMPORTS =====


def test_use_nested_in_function_body_emits_imports_relationship(rust_chunks):
    """`use std::cmp::max;` written inside a function body -> one IMPORTS edge,
    found by the same combined stack walk that collects calls (Rust has no
    separate relationship-extraction pass). `max(1, 2)` itself is a plain
    unqualified call, since the `use` brings the bare name into scope."""
    chunk = _chunk(rust_chunks, "uses_nested_import")
    edges = _rels(chunk, RelationshipType.IMPORTS)
    assert len(edges) == 1
    edge = edges[0]
    assert edge.target_name == "std::cmp::max"
    assert edge.line_number == 80
    assert edge.metadata == {}
    assert [
        (c.callee_name, c.is_method_call, c.callee_qualified) for c in chunk.calls
    ] == [("max", False, None)]


def test_mod_direct_use_declarations_emit_imports_and_skip_grouped_glob(rust_chunks):
    """A `mod`'s own top-level `use` statements -> IMPORTS edges for the plain
    (`use super::Point;`) and aliased (`use super::Helper as H;`, alias
    discarded) forms, scanned from `body`'s direct children only. The
    grouped (`use std::collections::{HashMap, HashSet};`) and glob
    (`use std::io::*;`) forms are skipped entirely -- neither parses as a
    bare `identifier`/`scoped_identifier`."""
    chunk = _chunk(rust_chunks, "geometry", chunk_type="module")
    edges = _rels(chunk, RelationshipType.IMPORTS)
    assert [(e.target_name, e.line_number, e.metadata) for e in edges] == [
        ("super::Point", 85, {}),
        ("super::Helper", 86, {}),
    ]


def test_mod_scoped_call_carries_qualified_name(rust_chunks):
    """`geometry::unit_length()` -- a `scoped_identifier` naming a module path,
    not a type -- is recognized the same as `Type::method`: name-only
    resolution stays available even though nothing rewrites `mod::` the way
    `Self::` is rewritten (there is no enclosing impl type to rewrite it to)."""
    chunk = _chunk(rust_chunks, "mod_call")
    assert [
        (c.callee_name, c.is_method_call, c.callee_qualified) for c in chunk.calls
    ] == [("unit_length", False, "geometry::unit_length")]


# ===== call-site line: the line of the called name (F1) =====

_MULTILINE_CALLS_SOURCE = """\
fn chained(builder: Builder) {
    builder
        .width(3)
        .height(4)
        .build();
}

fn split_path() {
    crate::geometry::
        unit_length(1.0);
}

fn generic_method(items: Items) {
    items
        .collect::<Vec<u8>>();
}
"""


@pytest.fixture
def multiline_chunks(tmp_path: Path):
    """Chunks of a file whose calls span several lines."""
    file_path = tmp_path / "multiline.rs"
    file_path.write_text(_MULTILINE_CALLS_SOURCE, encoding="utf-8", newline="\n")
    chunker = MultiLanguageChunker(root_path=str(tmp_path))
    return chunker.chunk_file(str(file_path))


def _call_lines(chunk) -> list[tuple[str, int]]:
    return sorted((c.callee_name, c.line_number) for c in chunk.calls)


def test_chained_method_calls_record_the_method_name_line(multiline_chunks):
    """Each call in a chain gets the line of its method name, not the line of
    `builder` where the whole expression starts. SCIP records the name's line,
    so the SCIP tier can only match a call at that line."""
    chunk = _chunk(multiline_chunks, "chained")
    assert _call_lines(chunk) == [("build", 5), ("height", 4), ("width", 3)]


def test_path_call_split_over_lines_records_the_name_line(multiline_chunks):
    """A path call whose final segment is on the next line gets that line."""
    chunk = _chunk(multiline_chunks, "split_path")
    assert _call_lines(chunk) == [("unit_length", 10)]


def test_generic_method_records_the_method_name_line(multiline_chunks):
    """`x\n.collect::<T>()` is peeled through `generic_function` and still
    gets the line of `collect`."""
    chunk = _chunk(multiline_chunks, "generic_method")
    assert _call_lines(chunk) == [("collect", 15)]


# ===== macro call candidates (F2) =====

_MACRO_CALLS_SOURCE = """\
fn checks(v: Values) {
    assert!(ready(v));
    let s = format!("{}", label(1));
    assert_eq!(v.total(), vec![seed(2)]);
    println!("plain text");
}

fn generated() {
    macro_rules! twice {
        ($x:expr) => { helper($x) };
    }
    make! { fn produced(a: u8) {} }
}
"""


@pytest.fixture
def macro_chunks(tmp_path: Path):
    """Chunks of a file whose calls are written inside macro arguments."""
    file_path = tmp_path / "macros.rs"
    file_path.write_text(_MACRO_CALLS_SOURCE, encoding="utf-8", newline="\n")
    chunker = MultiLanguageChunker(root_path=str(tmp_path))
    return chunker.chunk_file(str(file_path))


def _macro_calls(chunk) -> list[tuple[str, int, bool]]:
    return sorted(
        (c.callee_name, c.line_number, c.is_method_call)
        for c in chunk.calls
        if c.in_macro
    )


def test_calls_inside_macro_arguments_are_candidates(macro_chunks):
    """A name followed by `(` inside a macro's arguments is a macro call
    candidate, including a method (`v.total()`) and a call nested in a second
    macro (`vec![seed(2)]`). The macros themselves (`format!`, `vec!`) are not."""
    chunk = _chunk(macro_chunks, "checks")
    assert _macro_calls(chunk) == [
        ("label", 3, False),
        ("ready", 2, False),
        ("seed", 4, False),
        ("total", 4, True),
    ]
    assert not any(c.in_macro for c in chunk.calls if c.callee_name == "format")


def test_macro_rules_body_and_generated_fn_are_skipped(macro_chunks):
    """`helper($x)` in a `macro_rules!` body is a template, not a call, and
    `fn produced(` inside a macro defines a function."""
    chunk = _chunk(macro_chunks, "generated")
    assert _macro_calls(chunk) == []
    assert all(
        c.callee_name != "helper" for ch in macro_chunks for c in (ch.calls or ())
    )


def test_ordinary_call_edge_serializes_without_the_macro_flag():
    """Only candidates carry `in_macro`, so stored metadata of every other
    call is unchanged."""
    from chunking.relationships.call_graph_extractor import CallEdge

    plain = CallEdge(caller_id="a", callee_name="f", line_number=1)
    assert "in_macro" not in plain.to_dict()
    flagged = CallEdge(caller_id="a", callee_name="f", line_number=1, in_macro=True)
    assert flagged.to_dict()["in_macro"] is True
    assert CallEdge.from_dict(flagged.to_dict()).in_macro is True
    assert CallEdge.from_dict(plain.to_dict()).in_macro is False


@pytest.mark.parametrize(
    "body",
    [
        "let round = |v: f64| v; round(1.0);",
        "let (a, mut round) = pair; round();",
        "let Some(round) = o else { return }; round();",
        "if let Some(round) = o { round(); }",
        "if ready && let Holder { round } = h { round(); }",
        "while let Some(round) = next { round(); }",
        "match o { Some(round) if round() => 1, _ => 2 };",
        "match h { Holder { round: other, .. } | Two(other) => other(), };",
        "for round in all { round(); }",
        "let each = |round, x: f64| round(x);",
        "fn round() {} round();",
        "round::<u8>(); fn round<T>() {}",
    ],
    ids=str,
)
def test_call_of_a_local_name_is_no_project_call(tmp_path, body):
    assert _bare_calls(tmp_path, f"fn caller() {{ {body} }}") == []


def test_local_name_called_in_a_macro_is_no_candidate(tmp_path):
    """`x.round()` and `m::round()` are other functions, so they stay."""
    source = (
        "fn caller() { fn round() {} assert!(round()); }\n"
        "fn other() { let round = 1; assert!(x.round() == m::round()); }\n"
    )
    assert _bare_calls(tmp_path, source) == ["round", "round"]


def test_local_names_after_a_byte_order_mark_and_other_letters(tmp_path):
    """The scopes are byte ranges: a letter of two bytes must not move them."""
    source = (
        "\ufeff// \u00e9\u00e9\u00e9\u00e9\u00e9\u00e9\r\nfn caller() {\r\n"
        '    { let round = |v| v; let s = "\u00e9\u00e9\u00e9"; round(1.0); }\r\n'
        "    round(2.0);\r\n}\r\n"
    )
    assert _bare_calls(tmp_path, source) == ["round"]


def test_call_of_a_parameter_is_no_project_call(tmp_path):
    source = "fn caller(round: impl Fn(f64) -> f64) { round(1.0); }"
    assert _bare_calls(tmp_path, source) == []


@pytest.mark.parametrize(
    "body",
    [
        "let round = round(1.0);",
        "for round in [round(1.0)] { }",
        "{ let round = |v| v; } round(1.0);",
        "if let Some(round) = o { } else { round(1.0); }",
        "match o { Some(round) => 1, _ => round(2.0) };",
        "let each = |round| 1; round(1.0);",
        "let x = Holder { round: 1 }; round(1.0);",
        "let round = 1; fn inner() { round(1.0); }",
        "{ fn round() {} } round(1.0);",
        "match r { round::MAX => round(1.0), };",
    ],
    ids=str,
)
def test_call_outside_the_scope_of_a_local_name_stays(tmp_path, body):
    """Guards calls that were already right: a local name must not hide these."""
    assert _bare_calls(tmp_path, f"fn caller() {{ {body} }}") == ["round"]


def test_constructor_in_a_pattern_hides_no_function(tmp_path):
    """Guards the rule, as does the test above."""
    source = "fn caller() { match o { Limit => Limit(1), Some(_) => Some(2) }; }"
    assert sorted(_bare_calls(tmp_path, source)) == ["Limit", "Some"]


def _bare_calls(tmp_path: Path, source: str) -> list[str]:
    (tmp_path / "a.rs").write_text(source, encoding="utf-8")
    chunks = MultiLanguageChunker(str(tmp_path)).chunk_file(str(tmp_path / "a.rs"))
    return [call.callee_name for chunk in chunks for call in chunk.calls or []]
