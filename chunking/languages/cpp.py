"""C++-specific chunker using tree-sitter."""

import re
from typing import Any

from tree_sitter import Language

from ._c_family import (
    _CFamilyChunker,
    blank_preserving_layout,
    declarator_is_function_shaped,
    extract_call_sites,
    extract_include_metadata,
    extract_inheritance_relationships,
    extract_instantiation_relationships,
    unwrap_declarator_name,
)


def _anonymous_typedef_name(node: Any) -> Any | None:
    """Recover a name for an anonymous class/struct/union/enum specifier.

    `type_definition` is not in cpp's `splittable_node_types` (unlike C's),
    so `typedef struct { ... } Vec3;` only chunks its anonymous inner
    specifier -- the alias name `Vec3` is a direct child of the *parent*
    `type_definition`, not of `node` itself. Returns None if `node`'s parent
    isn't a `type_definition` (i.e. this specifier isn't part of a typedef
    at all) or has no name child.
    """
    parent = node.parent
    if parent is None or parent.type != "type_definition":
        return None
    for child in reversed(parent.children):
        if child.type in ("type_identifier", "identifier"):
            return child
    return None


def _templated(node: Any) -> Any | None:
    """What a `template_declaration` declares, below all its `template <...>` lines."""
    while node is not None and node.type == "template_declaration":
        # A comment can stand between the class and its `;`.
        declared = [c for c in node.named_children if c.type != "comment"]
        node = declared[-1] if declared else None
    return node


def _is_deduction_guide(declaration: Any) -> bool:
    """True for `Foo(T) -> Foo<T>;`: a `->` type with no `auto` before the name."""
    declarator = declaration.child_by_field_name("declarator")
    return declaration.child_by_field_name("type") is None and any(
        child.type == "trailing_return_type" for child in declarator.children
    )


class CppChunker(_CFamilyChunker):
    """C++-specific chunker using tree-sitter.

    Inherits `_CFamilyChunker`'s `_neutralize`/`preprocess_source_for_parse`
    composition (_c_family.py) unchanged. `CudaChunker` below overrides
    `_neutralize` to layer its own, also-textual CUDA rewrites in ahead of
    the base's preprocessor-conditional blanking, while still inheriting
    the parse-dependent macro repair unchanged.
    """

    def __init__(self, language: Language | None = None) -> None:
        super().__init__("cpp", language)

    # ------------------------------------------------------------------
    # Container seam (v0.24 header parity)
    # ------------------------------------------------------------------

    #: Beyond the base default (class_definition/class_declaration, which
    #: C++ never produces), C++ needs its own container types so traversal
    #: continues into a chunked container's children to pick up members as
    #: separate chunks. Before this override, `namespace_definition` and
    #: `class_specifier`/`struct_specifier`/`union_specifier` were chunked
    #: as one opaque blob each -- e.g. a whole namespace with 18 function
    #: definitions inside produced a single unnamed chunk.
    _CONTAINER_NODE_TYPES: frozenset[str] = frozenset(
        {
            "class_specifier",
            "struct_specifier",
            "union_specifier",
            "namespace_definition",
        }
    )

    # ------------------------------------------------------------------
    # Adaptive-sizing profiler support
    # ------------------------------------------------------------------

    @property
    def function_node_types(self) -> frozenset[str]:
        """Only `function_definition` counts as a function for profiling.

        The base class's default derivation (splittable minus
        `_CLASS_LEVEL_NODE_TYPES`) would still include `union_specifier`,
        `namespace_definition`, `template_declaration`, `concept_definition`,
        and the newly-added `field_declaration`/`declaration`/
        `alias_declaration` -- none of which are functions, and mixing them
        into the size-percentile baseline the adaptive splitter uses would
        skew it. Mirrors `GLSLChunker.function_node_types`.
        """
        return frozenset({"function_definition"})

    # ------------------------------------------------------------------
    # Chunk-granularity gate
    # ------------------------------------------------------------------

    def should_chunk_node(self, node: Any) -> bool:
        """Narrow header-only declarations; unwrap templated classes.

        Two special cases beyond the base default (`node.type in
        splittable_node_types`):

        1. `field_declaration` / `declaration` -- these were added to
           `splittable_node_types` to catch header-only method declarations
           (`int m();`, `virtual void pure() = 0;`) and constructor/
           destructor declarations (`Foo();`, `~Foo();`). Both node types
           are also how *data members* parse (`int x;` is a
           `field_declaration` too), so only chunk the ones whose
           declarator ultimately wraps a `function_declarator` --
           `declarator_is_function_shaped` walks the same pointer/reference
           unwrap chain `unwrap_declarator_name` uses for the name itself.
           `declaration` also naturally covers free-standing function
           prototypes at namespace/global scope (`void foo(int);` in a
           header) -- intentional, not just an incidental side effect: it
           makes header prototype indexing work the same way member
           declarations do.
        2. `template_declaration` wrapping a class/struct/union -- return
           False so traversal falls through to the wrapped container
           directly. The container then gets its own name and its members
           split out individually, instead of one flat, larger blob under
           `template_declaration` (the template parameter list prefix is
           dropped from the resulting chunk -- an accepted trade-off).
           A `template_declaration` wrapping a free function is unaffected
           and still chunks as one unit (unchanged from before).

        Args:
            node: Tree-sitter node.

        Returns:
            True if node should become its own chunk.
        """
        if node.type in ("field_declaration", "declaration"):
            return declarator_is_function_shaped(
                node.child_by_field_name("declarator")
            ) and not _is_deduction_guide(node)
        if node.type == "template_declaration":
            templated = _templated(node)
            if templated is not None and templated.type in (
                "class_specifier",
                "struct_specifier",
                "union_specifier",
            ):
                return False
        return super().should_chunk_node(node)

    # ------------------------------------------------------------------
    # Metadata
    # ------------------------------------------------------------------

    def extract_metadata(self, node: Any, source: bytes) -> dict[str, Any]:
        """Extract C++-specific metadata."""
        metadata: dict[str, Any] = {"node_type": node.type, "relationships": []}

        def get_text(n: Any) -> str:
            return self.get_node_text(n, source)

        if node.type in ("function_definition", "field_declaration", "declaration"):
            name = unwrap_declarator_name(
                node.child_by_field_name("declarator"),
                lambda n: self.get_node_text(n, source),
            )
            if name is not None:
                metadata["name"] = name
            # Only a function has a `has_body`. Under a `template <...>`, a
            # `declaration` can also be a variable or a deduction guide.
            # `= default` and `= delete` count: no other body can exist.
            if node.type == "function_definition":
                metadata["has_body"] = True
            elif declarator_is_function_shaped(
                node.child_by_field_name("declarator")
            ) and not _is_deduction_guide(node):
                metadata["has_body"] = False

        elif node.type in ("class_specifier", "struct_specifier", "union_specifier"):
            for child in node.children:
                # qualified_identifier: a nested class defined outside its
                # enclosing class (`class Outer::Inner {`), named in full like
                # an out-of-class `Foo::getPtr` definition.
                if child.type in (
                    "type_identifier",
                    "identifier",
                    "qualified_identifier",
                ):
                    metadata["name"] = self.get_node_text(child, source)
                    break
            if node.type in ("class_specifier", "struct_specifier"):
                # union_specifier never has a base_class_clause -- unions
                # cannot inherit in C++ -- so this is narrowed to the two
                # node types that can actually carry one.
                extract_inheritance_relationships(node, get_text, metadata)
            if "name" not in metadata:
                # Anonymous specifier, e.g. `typedef struct { ... } Vec3;` --
                # unlike C (where `type_definition` is itself splittable and
                # picks up its own trailing type_identifier), C++'s
                # splittable_node_types has no `type_definition` entry, so
                # only this anonymous inner specifier chunks. Its name lives
                # one level up, as a direct child of the parent
                # `type_definition`. A *named* `typedef struct Point {...}
                # Point_t;` never reaches here -- the scan above already
                # found `Point`.
                name = _anonymous_typedef_name(node)
                if name is not None:
                    metadata["name"] = self.get_node_text(name, source)

        elif node.type == "namespace_definition":
            # `namespace math {}`'s name child is `namespace_identifier` --
            # neither `identifier` nor `type_identifier` (both of those are
            # only ever a MISSING placeholder here) -- so this required its
            # own scan rather than sharing the class/struct/union branch.
            name_node = node.child_by_field_name("name")
            if name_node is None:
                name_node = next(
                    (c for c in node.children if c.type == "namespace_identifier"),
                    None,
                )
            if name_node is not None:
                metadata["name"] = self.get_node_text(name_node, source)

        elif node.type == "enum_specifier":
            # Covers both plain enums and `enum class` -- the grammar uses
            # the same node type for both, distinguished by an optional
            # "class"/"struct" keyword child that doesn't affect the name.
            name_node = node.child_by_field_name("name")
            if name_node is None:
                name_node = next(
                    (c for c in node.children if c.type == "type_identifier"), None
                )
            if name_node is None:
                # Anonymous `typedef enum { ... } Color;` -- same rationale
                # as the class/struct/union branch above.
                name_node = _anonymous_typedef_name(node)
            if name_node is not None:
                metadata["name"] = self.get_node_text(name_node, source)

        elif node.type == "alias_declaration":
            # `using X = Y;`
            name_node = node.child_by_field_name("name")
            if name_node is not None:
                metadata["name"] = self.get_node_text(name_node, source)

        elif node.type == "preproc_include":
            extract_include_metadata(node, get_text, metadata)

        elif node.type in ("preproc_def", "preproc_function_def"):
            # Multi-line macro chunk (ADR-0087).
            name_node = node.child_by_field_name("name")
            if name_node is not None:
                metadata["name"] = get_text(name_node)

        if node.type == "function_definition":
            # A separate `if`, not folded into the name-extraction elif-chain
            # above: `field_declaration`/`declaration` (also in that chain)
            # are header-only prototypes with no body to walk for calls.
            metadata["calls"] = extract_call_sites(node, get_text)
            extract_instantiation_relationships(node, get_text, metadata)

        # Check for template parameters (only reached for a
        # template_declaration wrapping a free function, header-only
        # prototype, or alias -- should_chunk_node returns False for one
        # wrapping a class/struct/union, so that case never produces a chunk
        # here; the container itself gets its own chunk and name directly
        # instead. `class_specifier`/`struct_specifier`/`union_specifier`
        # were in this tuple until PR #57 review flagged them as dead code:
        # a template_declaration reaching this point can never wrap one of
        # those three types, so branches for them were unreachable).
        # `declaration` covers a templated header-only prototype
        # (`template<typename T> void proto(T v);`), `alias_declaration`
        # covers a templated alias (`template<class T> using Ptr = T*;`) --
        # both previously fell through this scan unmatched and chunked
        # nameless despite `extract_metadata` already having working
        # handlers for both node types. `template_declaration` is the second
        # `template <...>` line of a class template's member template.
        if node.type == "template_declaration":
            metadata["is_template"] = True
            for child in node.children:
                if child.type in (
                    "function_definition",
                    "declaration",
                    "alias_declaration",
                    "template_declaration",
                ):
                    child_metadata = self.extract_metadata(child, source)
                    if "name" in child_metadata:
                        metadata["name"] = child_metadata["name"]
                    if "has_body" in child_metadata:
                        metadata["has_body"] = child_metadata["has_body"]
                    if "calls" in child_metadata:
                        # Propagates a templated function's calls up to the
                        # template_declaration chunk itself -- the walk above
                        # only ever fires on `function_definition` nodes, and
                        # a templated function's *chunk* node is the wrapping
                        # `template_declaration`, not the inner
                        # `function_definition` (should_chunk_node only
                        # returns False for a template wrapping a
                        # class/struct/union, not a function).
                        metadata["calls"] = child_metadata["calls"]
                    if child_metadata.get("relationships"):
                        # Same rationale as the "calls" propagation just
                        # above, for a templated function's `new_expression`
                        # INSTANTIATES edges (extract_instantiation_relationships
                        # only ever fires on the inner function_definition).
                        metadata["relationships"] = child_metadata["relationships"]
                    break

        # A doc comment is a sibling of the node it documents, as in GLSL;
        # fold it into the CodeChunk.docstring channel (ADR-0087). A templated
        # class chunks without its template_declaration wrappers, and the
        # siblings of the outermost one hold the comment.
        anchor = node
        while (
            anchor.parent is not None and anchor.parent.type == "template_declaration"
        ):
            anchor = anchor.parent
        docstring = self._extract_sibling_comment_docstring(anchor, source)
        if docstring:
            metadata["docstring"] = docstring

        return metadata


# -----------------------------------------------------------------------------
# CUDA (.cu / .cuh) -- routed to the cpp grammar, no new tree-sitter dependency
# -----------------------------------------------------------------------------

#: CUDA kernel-launch triple-chevron syntax, e.g. `kernel<<<grid, block>>>(args);`.
#: Not valid C++ token syntax at all -- tree-sitter-cpp has no grammar rule
#: for `<<<`/`>>>` as a unit (each `<`/`>` lexes as a comparison/shift
#: operator instead), so an unblanked launch expression reliably desyncs the
#: parser. `[^>]*` can span multiple lines for a multi-argument launch config
#: split across lines, so this match is fed through the same
#: `blank_preserving_layout` byte-for-byte blanker the preprocessor-
#: conditional blanker uses -- a naive `b" " * len(match)` would silently
#: corrupt newline positions for every line after a wrapped launch config.
#: A `>` that does not open the closing `>>>` is legal inside the config
#: (`n > 0 ? n : 1`, `x >> 2`), so the body admits any byte except a `>`
#: that starts `>>>`. Nested templates deeper than two levels inside a
#: launch config (`f<g<h<int>>>`) still terminate early -- accepted.
_LAUNCH_CFG = re.compile(rb"<<<(?:[^>]|>(?!>>))*>>>")


class CudaChunker(CppChunker):
    """CUDA (.cu/.cuh) chunker -- the cpp grammar plus CUDA-specific blanking.

    No new tree-sitter grammar: `.cu`/`.cuh` route to the existing
    `tree_sitter_cpp` parser (`chunking/language_registry.py`'s
    `EXT_TO_LANGUAGE`), which parses ordinary CUDA C++ cleanly. Only two CUDA
    extensions to plain C++ syntax break it -- execution-space attributes and
    the `<<<...>>>` launch configuration. The attributes are blanked by the
    shared `_CFamilyChunker._neutralize` (they also appear in plain `.hpp`
    headers, see `_c_family._CUDA_ATTRS`); the launch config is handled here.

    Deliberately keeps `language_name == "cpp"` (inherited, unchanged) rather
    than registering a `"cuda"` language: see
    `docs/adr/0054-route-cuda-extensions-to-cpp-grammar.md` for the full
    rationale (no `LANGUAGE_SPECS` entry needed, `EXPECTED_LANGUAGES` in
    `tests/unit/chunking/test_language_spec_ownership.py` stays untouched).

    Measured: CUDA source parsed as plain cpp (no CUDA-specific blanking) has
    62 ERROR lines (3.0%); with both `_CUDA_ATTRS` and `_LAUNCH_CFG` blanked
    ahead of the inherited preprocessor-conditional neutralization, 0 ERROR
    lines (0.0%).

    Accepted limitation, distinct from the preprocessor-conditional case in
    `_c_family.py`: a blanked execution-space attribute (`__global__`,
    `__device__`, `__constant__`, ...) sits *before* the declaration node it
    modifies, not nested inside a larger enclosing chunk, so tree-sitter's
    node span for that declaration starts after the blanked bytes -- the
    attribute keyword itself is not part of any emitted chunk's `content`.
    The declaration's real name, body, and line numbers are unaffected; only
    the leading annotation keyword's literal text is invisible in the index.
    This mirrors `GLSLChunker`'s own qualifier-neutralization precedent
    (`glsl.py`'s `_neutralize_anon_layout_qualifiers`, which comments out
    rather than preserves the original qualifier arguments) and is within
    the workstream's scope: the success criteria are ERROR-line elimination
    and correct definition names/line numbers, not attribute-token recall.
    """

    def _neutralize(self, source_bytes: bytes) -> bytes:
        """Blank launch configs after the shared C-family rewrites.

        Overrides `_CFamilyChunker._neutralize`, not
        `preprocess_source_for_parse` -- the rewrite here is purely textual
        (no reparse), so it stays in the textual half of the pipeline and the
        inherited `preprocess_source_for_parse` still runs the parse-dependent
        repairs last, after this. `super()` first keeps the launch-config
        rule scoped to bytes that have already had `#if`/`#ifdef`/...
        directive lines blanked.

        Args:
            source_bytes: UTF-8-encoded original source.

        Returns:
            Source bytes with launch configs, CUDA specifiers, and
            preprocessor conditionals all blanked. Identical in total length
            and newline positions to `source_bytes`.
        """
        rewritten = super()._neutralize(source_bytes)
        return _LAUNCH_CFG.sub(blank_preserving_layout, rewritten)
