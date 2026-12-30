"""Shared parse-recovery helpers for the C-family chunkers (C, C++).

Two independent concerns live here, both scoped to the C family only:

1. Declarator-name unwrapping. Both grammars wrap a declaration's name
   inside nested declarator nodes -- `pointer_declarator`,
   `reference_declarator`, `function_declarator` -- so a bare scan of a
   node's direct children for an `identifier` (the pre-v0.24 approach in
   both `c.py` and `cpp.py`) misses the name on anything but the simplest
   declarations: pointer-returning functions, reference-returning methods
   (`T& operator=`), and out-of-class qualified definitions
   (`int* Foo::getPtr()`) all silently returned ``name=None``.

   Modeled on `GLSLChunker._unwrap_declarator_name`
   (chunking/languages/glsl.py) but generalized for the C-family's wider
   declarator vocabulary -- GLSL's narrower copy is intentionally left
   untouched since its own snapshot must stay byte-identical. Verified
   against tree-sitter-cpp's and tree-sitter-c's actual grammar output
   (not just their published grammar.js) -- see
   `docs/adr/0037-decline-index-version-bump-for-cpp-parity.md` and
   `docs/adr/0038-cpp-only-container-traversal-seam.md` for the chunking
   capability this unlocked.

2. Preprocessor-conditional neutralization. Neither grammar implements the
   preprocessor -- `#if`/`#ifdef`/.../`#endif` are parsed as literal
   tokens, and an unbalanced or macro-heavy conditional routinely desyncs
   the parser into an ERROR node that swallows every definition until the
   next recovery point. `neutralize_preprocessor_conditionals` blanks
   those directive lines before parsing, via the
   `LanguageChunker.preprocess_source_for_parse` seam GLSL already uses
   for its own, unrelated parse-error case.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, Any

from ._brace_body import BraceBodyChunker
from .base import TreeSitterChunk, node_line_span


if TYPE_CHECKING:
    from chunking.repo_profiler import RepoProfile
    from chunking.sizing import SizePolicy
    from search.config import ChunkingConfig


#: A tree-sitter `Parser.parse`-shaped callable: bytes in, a parsed tree out.
#: `repair_macro_wrapped_declarations` only needs `.root_node`, so any
#: `tree_sitter.Parser.parse` bound method satisfies this without importing
#: the `tree_sitter` package here.
_ParseFn = Callable[[bytes], Any]


#: Terminal node types that carry a declarator's name directly.
#: qualified_identifier: out-of-class definitions (`Foo::getPtr`).
#: destructor_name: `~Foo`. operator_name: `operator=`, `operator+`, etc.
_TERMINAL_DECLARATOR_TYPES = frozenset(
    {
        "identifier",
        "field_identifier",
        "qualified_identifier",
        "destructor_name",
        "operator_name",
    }
)

#: Wrapper node types this unwraps through via their `declarator` field.
#: parenthesized_declarator: the grouping parens around a function-pointer's
#: name, e.g. `void (*cb)(int);` parses as
#: `function_declarator -> parenthesized_declarator -> pointer_declarator ->
#: field_identifier "cb"`. Like `reference_declarator`, it has no
#: `declarator` *field* -- the existing None-field fallback to the first
#: named child already peels it correctly, so no fallback logic changed.
#: pointer_type_declarator: only ever seen inside the MISSING-`::`
#: error-recovery shape handled by `_scope_is_missing` below -- an
#: unrecognized macro (e.g. an unknown export attribute) is absorbed as the
#: return type, and tree-sitter recovers by synthesizing a bogus
#: `qualified_identifier` whose tail is `pointer_type_declarator ->
#: function_declarator -> type_identifier`.
_WRAPPER_DECLARATOR_TYPES = frozenset(
    {
        "pointer_declarator",
        "reference_declarator",
        "function_declarator",
        "parenthesized_declarator",
        "pointer_type_declarator",
    }
)


def _scope_is_missing(node: Any) -> bool:
    """True if `node` (a `qualified_identifier`) has a MISSING `::` child.

    tree-sitter-cpp synthesizes this shape as error recovery when an
    unrecognized macro (e.g. an unknown export/visibility attribute like
    `CITO_PLUGIN_EXPORT`) is absorbed as the declaration's return type: the
    parser then treats what follows as a bogus namespace-qualified name,
    e.g. `AudioEnginePluginListV1*\\ncito_plugin_list_v1(void)` instead of
    the real name `cito_plugin_list_v1`. A real qualified name (`Foo::bar`)
    always has a present `::` token, so this check never fires for one.

    Args:
        node: A `qualified_identifier` node.

    Returns:
        True if `node` has a `::` child flagged `is_missing`.
    """
    return any(child.type == "::" and child.is_missing for child in node.children)


def _next_declarator(node: Any) -> Any | None:
    """Descend one level through a wrapper declarator to its inner declarator.

    Tries the `declarator` field first, falling back to the first named
    child when the field lookup returns None. `reference_declarator` and
    `parenthesized_declarator` have no `declarator` *field* in
    tree-sitter-cpp's grammar -- `child_by_field_name("declarator")` returns
    None for both, even though the inner declarator is present as an
    ordinary (unnamed-field) child. The fallback is load-bearing, not
    defensive: without it, `T& operator=`, reference-returning fluent-API
    methods, and function-pointer members/typedefs (`void (*cb)(int);`) all
    resolve to a dead end. Shared by `unwrap_declarator_name` (which needs
    the terminal name) and `declarator_is_function_shaped` (which only needs
    to know whether a `function_declarator` appears in the chain).

    Args:
        node: A wrapper declarator node (`pointer_declarator`,
            `reference_declarator`, `function_declarator`, or
            `parenthesized_declarator`).

    Returns:
        The inner declarator node, or None if `node` has no named children.
    """
    inner = node.child_by_field_name("declarator")
    if inner is None:
        inner = next((child for child in node.children if child.is_named), None)
    return inner


def unwrap_declarator_name(
    node: Any | None,
    get_text: Callable[[Any], str],
    extra_terminals: frozenset[str] = frozenset(),
) -> str | None:
    """Recursively unwrap a declarator to its identifier name.

    Peels `pointer_declarator` / `reference_declarator` / `function_declarator`
    / `parenthesized_declarator` wrappers via `_next_declarator` until
    reaching a terminal name node (`_TERMINAL_DECLARATOR_TYPES`, widened by
    `extra_terminals` for this call). See `_next_declarator`'s docstring for
    why the field-lookup fallback it performs is load-bearing.

    Args:
        node: The declarator node to unwrap (may itself already be terminal).
        get_text: Callable that slices node text from source, e.g.
            ``lambda n: self.get_node_text(n, source)``.
        extra_terminals: Additional terminal node types to accept for this
            call, unioned with `_TERMINAL_DECLARATOR_TYPES`. Used by typedef
            unwrapping, where the name terminal is `type_identifier` (e.g.
            `typedef void (*Callback)(int);`) -- a type not accepted as a
            terminal in the general case, since it would incorrectly treat a
            declaration's *type* as its name for shapes where `type_identifier`
            appears earlier in the chain.

    Returns:
        The unwrapped name, or None if no terminal name node is reached, or
        the terminal is a MISSING error-recovery placeholder.
    """
    terminals = (
        _TERMINAL_DECLARATOR_TYPES
        if not extra_terminals
        else _TERMINAL_DECLARATOR_TYPES | extra_terminals
    )
    while node is not None and node.type not in terminals:
        if node.type not in _WRAPPER_DECLARATOR_TYPES:
            return None
        node = _next_declarator(node)
    if (
        node is not None
        and node.type == "qualified_identifier"
        and _scope_is_missing(node)
    ):
        # Error-recovery artifact (see `_scope_is_missing`), not a real
        # qualified name -- descend into its last named child and keep
        # unwrapping, accepting `type_identifier` as a terminal on this
        # branch only. Widening `type_identifier` globally would mistake a
        # declaration's *type* for its name (see the `extra_terminals`
        # docstring above); it's safe here because this branch only runs
        # once a MISSING `::` has already proven the parse is a recovery
        # artifact, not a genuine declaration.
        candidates = [child for child in node.children if child.is_named]
        inner = candidates[-1] if candidates else None
        return unwrap_declarator_name(
            inner, get_text, extra_terminals=extra_terminals | {"type_identifier"}
        )
    if node is not None and not node.is_missing:
        return get_text(node)
    return None


def declarator_is_function_shaped(node: Any | None) -> bool:
    """Return True if a declarator ultimately wraps a `function_declarator`.

    Used to narrow C++'s `field_declaration`/`declaration` splittable types
    (added for header-only method/constructor/destructor declarations) down
    to actually function-shaped ones -- a plain data member's declarator
    (`field_identifier`, `array_declarator`, ...) never reaches
    `function_declarator` and correctly returns False here.

    Args:
        node: The declarator node to inspect (e.g. a `field_declaration`'s
            `declarator` field).

    Returns:
        True if the declarator chain terminates in a `function_declarator`.
    """
    while node is not None:
        if node.type == "function_declarator":
            return True
        if node.type not in ("pointer_declarator", "reference_declarator"):
            return False
        node = _next_declarator(node)
    return False


# ---------------------------------------------------------------------------
# Preprocessor-conditional neutralization
# ---------------------------------------------------------------------------

#: Matches a preprocessor conditional directive line, including any
#: backslash-continued continuation lines (`(?:[^\n]*\\\n)*` consumes zero
#: or more `...\` + newline lines before the final, non-continued line).
#: `#include`/`#define`/`#pragma` are deliberately excluded -- they parse
#: fine as `preproc_include`/`preproc_def` nodes that
#: `chunking/language_registry.py`'s `NODE_TYPE_MAP` maps to real chunk
#: kinds, so blanking them would silently delete indexed content.
_PP_COND = re.compile(
    rb"^[ \t]*#[ \t]*(?:if|ifdef|ifndef|elif|elifdef|elifndef|else|endif)\b"
    rb"(?:[^\n]*\\\n)*[^\n]*",
    re.M,
)


def blank_preserving_layout(match: re.Match[bytes]) -> bytes:
    """Replace every non-newline byte in a match with a space.

    Must be exactly this form, not `b" " * len(match.group(0))` -- on a
    match spanning multiple lines (a backslash-continued directive, or CUDA's
    `<<<grid, block>>>` launch syntax), the naive multiply preserves total
    length but collapses every embedded newline into spaces, silently
    shifting every downstream start_line/end_line for the rest of the file.
    `re.sub` here only touches non-newline bytes, so the line count and every
    remaining newline's byte offset are unchanged.

    Public (no leading underscore) because it's a shared `re.sub` callback,
    reused by `CudaChunker._neutralize` (cpp.py) for its own,
    differently-shaped `_LAUNCH_CFG` matches -- not just the rewrites here.

    Args:
        match: Any regex match to blank byte-for-byte.

    Returns:
        `match.group(0)` with every non-newline byte replaced by a space.
    """
    return re.sub(rb"[^\n]", b" ", match.group(0))


def neutralize_preprocessor_conditionals(source_bytes: bytes) -> bytes:
    """Blank preprocessor conditional directive lines before parsing.

    Measured over 294 real C/C++ files: ERROR lines 45,786 (23.3%) -> 3,803
    (1.9%), a 91.7% reduction, with zero definitions lost (10,217 -> 10,217).
    Both branches of a conditional keep their bodies in place -- only the
    directive lines themselves (`#if COND`, `#ifdef X`, ...) are blanked --
    so tree-sitter parses the surrounding code normally instead of
    desyncing on tokens it doesn't understand.

    Length- and newline-position-preserving per `blank_preserving_layout`,
    satisfying the contract `LanguageChunker.preprocess_source_for_parse`
    documents: the caller feeds this only to `self.parser.parse(...)` and
    keeps the original bytes for chunk text and name slicing, so byte
    offsets computed against the rewritten buffer must line up exactly with
    the original.

    Args:
        source_bytes: UTF-8-encoded original source.

    Returns:
        Source bytes with preprocessor conditional directive lines blanked.
        Identical in total length and newline positions to `source_bytes`.
    """
    return _PP_COND.sub(blank_preserving_layout, source_bytes)


#: CUDA execution-space/memory-space specifiers. Neither is standard C++, so
#: tree-sitter-cpp doesn't recognize them as declaration specifiers -- e.g.
#: `__global__ void kernel(float* out) { ... }` desyncs the parser the same
#: way an unrecognized export macro does. Device code ships in plain `.hpp`/
#: `.h` headers too (opencv `cudev/*.hpp`, routed to `CppChunker`), where an
#: unblanked `__device__ __forceinline__` collapsed whole files into one root
#: ERROR -- so the blanking lives here, shared by every C-family chunker,
#: not in `CudaChunker` (ADR-0087, cause A). Group 1 is a `#define`/`#undef`
#: prefix when the token is the macro's own name: headers that stub the
#: specifiers out for host compilers (`#define __device__`) keep it, since a
#: nameless `#define` is itself an ERROR.
_CUDA_ATTRS = re.compile(
    rb"(#[ \t]*(?:define|undef)[ \t]+)?"
    rb"\b(?:__global__|__device__|__host__|__forceinline__"
    rb"|__restrict__|__constant__|__shared__|__managed__)\b"
)


def _blank_cuda_specifier(match: re.Match[bytes]) -> bytes:
    """Blank a CUDA specifier unless it is the name a `#define` declares."""
    if match.group(1):
        return match.group(0)
    return blank_preserving_layout(match)


def neutralize_cuda_specifiers(source_bytes: bytes) -> bytes:
    """Blank CUDA execution-space specifiers before parsing.

    The token carries no chunk-name or metadata information tree-sitter
    needs, and the original text survives in chunk content (sliced from the
    un-rewritten source, per `LanguageChunker.preprocess_source_for_parse`'s
    contract). Length- and newline-position-preserving.
    """
    return _CUDA_ATTRS.sub(_blank_cuda_specifier, source_bytes)


# ---------------------------------------------------------------------------
# Comments splitting a #define body
# ---------------------------------------------------------------------------

#: One `#define` logical line: the directive and its `\`-continued lines.
_DEFINE_LOGICAL_LINE = re.compile(
    rb"^[ \t]*#[ \t]*define\b(?:[^\n]*\\\r?\n)*[^\n]*", re.M
)

#: `#define NAME` or `#define NAME(params)`: where the macro body starts.
_DEFINE_HEAD = re.compile(
    rb"[ \t]*#[ \t]*define[ \t]+[A-Za-z_][A-Za-z0-9_]*(?:\([^)]*\))?"
)

#: String and char literals are matched so a `/*` inside one is skipped.
_DEFINE_TOKEN = re.compile(
    rb'"(?:[^"\\\n]|\\.)*"' rb"|'(?:[^'\\\n]|\\.)*'" rb"|//[^\n]*|/\*.*?\*/",
    re.S,
)

_CONTINUATION = re.compile(rb"\\\r?\n")

#: Every comment byte but a line continuation's `\` and the line break.
_COMMENT_BYTE = re.compile(rb"\\(?!\r?\n)|[^\\\r\n]")


def _blank_splitting_comments(match: re.Match[bytes]) -> bytes:
    """Blank the block comments that have macro body on both sides."""
    text = match.group(0)
    head = _DEFINE_HEAD.match(text)
    if head is None or b"/*" not in text[head.end() :]:
        return text
    start = head.end()
    comments = [
        m
        for m in _DEFINE_TOKEN.finditer(text, start)
        if m.group(0)[:2] in (b"/*", b"//")
    ]
    body = bytearray(text[start:])
    for m in comments:
        body[m.start() - start : m.end() - start] = b" " * (m.end() - m.start())
    bare = _CONTINUATION.sub(lambda c: b" " * len(c.group(0)), bytes(body))
    first = start + len(bare) - len(bare.lstrip())
    last = start + len(bare.rstrip())
    out = bytearray(text)
    for m in comments:
        if m.group(0).startswith(b"/*") and first < m.start() and m.end() < last:
            out[m.start() : m.end()] = _COMMENT_BYTE.sub(b" ", m.group(0))
    return bytes(out)


def neutralize_define_comments(source_bytes: bytes) -> bytes:
    """Blank a block comment that splits a `#define` body before parsing.

    Both grammars lex a macro body as one `preproc_arg` token that stops at
    `/*`, and a `#define` takes one such token. A comment with body text on
    both sides (`f(); /* TODO */ \\` mid-macro, `0, /* m_init */ \\` in an
    initializer macro) splits the body in two and the whole macro becomes an
    ERROR, often with the code after it (ADR-0087, cause E). A comment that
    only leads or trails the body is an extra the grammar already accepts,
    so it is left alone. A `\\` continuation inside a blanked comment is
    kept, or the macro would end there.

    Length- and newline-position-preserving, per
    `LanguageChunker.preprocess_source_for_parse`'s contract.
    """
    if b"/*" not in source_bytes:
        return source_bytes
    return _DEFINE_LOGICAL_LINE.sub(_blank_splitting_comments, source_bytes)


# ---------------------------------------------------------------------------
# Macro-wrapped return-type repair
# ---------------------------------------------------------------------------

#: Matches `MACRO_NAME(TYPE) declarator(...)` -- the macro-wrapped-return-type
#: idiom (`PyAPI_FUNC(PyObject *) f(PyObject *);`, `CVAPI(void) g(int);`) that
#: pervades C-compatible headers; neither grammar recognizes an arbitrary
#: identifier immediately followed by `(...)` in return-type position, so
#: this desyncs the parser into an ERROR node.
#:
#: Group 2 (the macro name) requires two uppercase letters in a mixed-case
#: identifier, which also matches camelCase method names like
#: `getParDouble2` -- ERROR-scoping (not this regex) is what makes rewriting
#: safe; see `repair_macro_wrapped_declarations`'s docstring.
#: Group 3 (the gap before `(`) is captured, not consumed silently: omitting
#: its length from the blank-out broke the byte-length invariant on
#: `dtype_api.h` during measurement.
_MACRO_WRAPPED_RETURN = re.compile(
    rb"(^|[\s;{}])((?=[A-Za-z_]*[A-Z][A-Za-z_]*[A-Z])[A-Za-z_][A-Za-z0-9_]*)"
    rb"([ \t]*)\(((?:[^()\n]|\([^()\n]*\))*)\)(?=[ \t]*[\*&A-Za-z_])"
)


def _blank_macro_wrapper(match: re.Match[bytes]) -> bytes:
    """Blank a macro-wrapper's name/gap/parens; keep the wrapped type.

    `MACRO_NAME(T)` -> `           T ` -- length-preserving per match, like
    `blank_preserving_layout`, but can't reuse it directly: only the
    name/gap (groups 2/3) and both parens are blanked, while the wrapped
    type (group 4) must survive verbatim.
    """
    prefix, name, gap, inner = match.groups()
    return prefix + b" " * (len(name) + len(gap) + 1) + inner + b" "


def _error_nodes(root_node: Any) -> Iterator[Any]:
    """Yield every genuine ERROR node in a parsed tree (nested included).

    Iterative (explicit stack), not recursive, for the same deep-tree
    recursion-limit reason as `unwrap_declarator_name`. Not shared with
    `chunking/tree_sitter.py`'s `_collect_error_line_ranges` -- that module
    imports the language chunkers (this module's callers), so importing
    back would be circular.

    Args:
        root_node: Root node of a parsed tree_sitter.Tree.

    Yields:
        Every node where `node.type == "ERROR"`.
    """
    stack = [root_node]
    while stack:
        node = stack.pop()
        if node.type == "ERROR":
            yield node
        stack.extend(node.children)


def _error_line_count(root_node: Any) -> int:
    """Sum of every ERROR node's line span (nested ERRORs count again).

    The yardstick the parse-dependent repairs keep a round against. A tree
    without `has_error` counts 0 without a walk.
    """
    if not root_node.has_error:
        return 0
    return sum(n.end_point[0] - n.start_point[0] + 1 for n in _error_nodes(root_node))


def _line_end(source_bytes: bytes, pos: int) -> int:
    """Byte offset of the newline ending the line holding `pos` (or EOF)."""
    end = source_bytes.find(b"\n", pos)
    return len(source_bytes) if end < 0 else end


#: The declarator after a macro-wrapped return type: pointer/reference
#: marks, a (qualified) name, then the token that makes it a declaration --
#: a parameter list, `;`, `,`, `=` or `[`.
_WRAPPED_DECLARATOR = re.compile(rb"[ \t\*&]*([A-Za-z_][A-Za-z0-9_:]*)[ \t]*[(;,=\[]")


def _macro_wrapped_reach(source_bytes: bytes, match: re.Match[bytes]) -> int:
    """End of a `_MACRO_WRAPPED_RETURN` match's ERROR gate.

    Reaches the declarator's first byte when a declaration follows
    (`PyAPI_FUNC(long) PyLong_AsLong(`), else only the macro name's first
    byte -- so the gate is `start <= m.start(2) < end`, as before cause C.
    """
    declarator = _WRAPPED_DECLARATOR.match(source_bytes, match.end(0))
    return declarator.start(1) + 1 if declarator else match.start(2) + 1


def repair_macro_wrapped_declarations(
    source_bytes: bytes,
    parse: _ParseFn,
) -> bytes:
    """Unwrap macro-wrapped return types, scoped strictly to ERROR spans.

    Measured over 948 C++-extension files (302,095 lines) from a real
    TouchDesigner installation tree: ERROR lines 30,320 (10.04%) -> 28,030
    (9.28%), a 7.6% reduction, with definitions gained (65,277 -> 66,500,
    +1,223) and zero files regressed (107 improved / 0 regressed).

    A global (non-ERROR-scoped) version of this same rewrite was measured
    and rejected first: it regressed 82 files, because camelCase C++ method
    names (`getParDouble2`, `getParFilePath`) satisfy
    `_MACRO_WRAPPED_RETURN`'s two-uppercase-letter test just as well as a
    real macro does, and deleting a real method name to "unwrap" it breaks
    the declaration it belonged to. Scoping every rewrite to inside an
    ERROR node's byte span, and only keeping a round if the ERROR line count
    *strictly* decreases, makes this zero-regression-by-construction: a
    method name that already parses cleanly is never inside an ERROR span
    in the first place, so it is never a rewrite candidate.

    ERROR-scoping is enforced by *containment*, not by slicing the buffer to
    each span and matching within the slice: a tree-sitter ERROR node's byte
    span is an implementation detail of its error-recovery heuristics and
    can end anywhere, including mid-declaration -- e.g. right at a macro
    call's closing paren, before the wrapped function name that
    `_MACRO_WRAPPED_RETURN`'s trailing lookahead needs to see
    (`PyAPI_FUNC(PyObject *)|` with the ERROR span ending at `|`, one token
    before ` PyCell_New(...)`). Matching against a `[start:end]` slice of
    that span would put the lookahead past the end of the slice, so the
    match silently fails for that declaration while an adjacent one, whose
    ERROR span happens to run further, repairs fine -- non-deterministic
    from a caller's point of view since it depends on where the parser's
    error recovery drew the boundary. Matching against the *whole* buffer
    and then filtering matches to only those whose span, from the
    macro-name group through `_macro_wrapped_reach`, intersects an ERROR
    span gets the lookahead context right in every case while keeping the
    same safety property: a line that already parses cleanly carries no
    ERROR span, so it is still never a rewrite candidate. When a real
    declarator follows, the gate reaches its first byte, not just the
    macro name, because the parser can accept `PyAPI_FUNC(long)` as a call
    statement with a MISSING `;` and open the ERROR only at the declarator
    after it (`PyLong_AsLong(PyObject *);`) -- a name-start gate missed
    every such declaration (ADR-0087, cause C). It reaches no further:
    gating on the rest of the line admitted `virtual int setNumThreads(int
    n) CV_OVERRIDE`, whose ERROR is the trailing macro, and blanking the
    method name "repaired" it into a function named `CV_OVERRIDE`.

    Bounded to two reparse-and-retry passes, since one repaired macro can
    occasionally unmask a second, previously-nested ERROR region.

    Known residual limitations, deliberately out of scope -- both share the
    same shape: the source parses *without* an ERROR node, so there is no
    span for this function to scope a rewrite to, and widening the scope
    beyond confirmed ERROR spans is exactly what caused the 82-file
    regression above.

    - Macro-wrapped *data* declarations (`PyAPI_DATA(PyTypeObject)
      PyCell_Type;`) and "stacked" macros (`Py_DEPRECATED(3.3)
      PyAPI_FUNC(PyObject *) PyCell_New(...)`) both parse without a real
      `ERROR` node -- the latter instead sets `has_error` via a synthesized
      MISSING `;` token, a different defect class this function doesn't
      target.

    Args:
        source_bytes: Source bytes, already passed through any prior,
            purely textual preprocessing (e.g.
            `neutralize_preprocessor_conditionals`) -- this function is
            parse-dependent and must run last in a chunker's
            `preprocess_source_for_parse` pipeline, after every rewrite
            that only needs the raw text.
        parse: A `tree_sitter.Parser.parse`-shaped callable used to
            (re)parse candidates and locate ERROR spans. Callers pass
            `self.parser.parse`.

    Returns:
        Source bytes with as many macro-wrapped declarations repaired as
        could be, without ever increasing the ERROR line count. Identical
        in total length and newline positions to `source_bytes`.
    """
    current = source_bytes
    tree = parse(current)
    if not tree.root_node.has_error:
        return current
    error_lines = _error_line_count(tree.root_node)

    for _ in range(2):
        spans = [(n.start_byte, n.end_byte) for n in _error_nodes(tree.root_node)]
        if not spans:
            break

        # Match against the whole buffer (not a per-span slice -- see this
        # function's docstring for why slicing can starve the trailing
        # lookahead of context) and keep only matches whose macro-name group
        # (2) through `_macro_wrapped_reach` intersects an ERROR span.
        matches = [
            m
            for m in _MACRO_WRAPPED_RETURN.finditer(current)
            for reach in (_macro_wrapped_reach(current, m),)
            if any(start < reach and m.start(2) < end for start, end in spans)
        ]
        if not matches:
            break

        # finditer matches are non-overlapping, so writing each
        # replacement at its own [start(0):end(0)] offset is safe.
        candidate = bytearray(current)
        for m in matches:
            candidate[m.start(0) : m.end(0)] = _blank_macro_wrapper(m)
        candidate_bytes = bytes(candidate)

        # Guard: length and newline-position invariant -- protects against
        # composing this with a future non-length-preserving rewrite
        # upstream.
        if len(candidate_bytes) != len(current) or candidate_bytes.count(
            b"\n"
        ) != current.count(b"\n"):
            break

        candidate_tree = parse(candidate_bytes)
        candidate_error_lines = _error_line_count(candidate_tree.root_node)
        # Guard: only keep a round that strictly improves. Without this, a
        # global rewrite regresses real C++ method names that happen to
        # match the same shape -- see this function's docstring.
        if candidate_error_lines >= error_lines:
            break

        current, tree, error_lines = (
            candidate_bytes,
            candidate_tree,
            candidate_error_lines,
        )

    return current


# ---------------------------------------------------------------------------
# Bare-macro-line repair
# ---------------------------------------------------------------------------

#: A line holding only a macro name -- optionally invoked with arguments
#: (one nesting level, may span lines) and followed by a `//` comment -- with
#: no `;`: namespace brackets (`CV_CPU_OPTIMIZATION_HAL_NAMESPACE_BEGIN`),
#: struct heads (`PyObject_HEAD`), statement macros
#: (`Py_BEGIN_ALLOW_THREADS`) and generator invocations
#: (`OPENCV_HAL_IMPL_RVV_INIT(v_uint8, uchar, u8)`). Group 1 is the name: at
#: least three characters including an uppercase letter or underscore, which
#: keeps plain lowercase identifiers and keywords (`else`, `break`) out.
_BARE_MACRO_LINE = re.compile(
    rb"^[ \t]*((?=[A-Za-z0-9]*[A-Z_])[A-Za-z_][A-Za-z0-9_]{2,})[ \t]*"
    rb"(?:\((?:[^()]|\([^()]*\))*\))?[ \t]*(?://[^\n]*)?$",
    re.M,
)

#: Keywords and compiler extensions that pass `_BARE_MACRO_LINE`'s name test
#: but are real syntax tree-sitter-cpp parses (`__attribute__((unused))` on
#: its own line before a declaration).
_BARE_MACRO_KEYWORDS = frozenset(
    {
        b"_Alignas",
        b"_Alignof",
        b"_Atomic",
        b"_Bool",
        b"_Complex",
        b"_Generic",
        b"_Imaginary",
        b"_Noreturn",
        b"_Static_assert",
        b"_Thread_local",
        b"static_assert",
        b"thread_local",
        b"const_cast",
        b"dynamic_cast",
        b"reinterpret_cast",
        b"static_cast",
        b"char8_t",
        b"char16_t",
        b"char32_t",
        b"wchar_t",
        b"co_await",
        b"co_return",
        b"co_yield",
        b"__attribute__",
        b"__declspec",
        b"__asm",
        b"__asm__",
        b"__inline",
        b"__inline__",
        b"__forceinline",
        b"__restrict",
        b"__restrict__",
        b"__volatile__",
        b"__extension__",
        b"__cdecl",
        b"__stdcall",
        b"__fastcall",
        b"__thiscall",
        b"__vectorcall",
        b"__unaligned",
    }
)

#: Last byte of a previous line that leaves an expression or list open, so
#: the candidate line is an operand, argument or enumerator, not a macro:
#: `\` (a `#define` continuation), `,` (the last enumerator), `(`/`[` and
#: binary/unary operators (`x = 1 +` / `SOME_CONSTANT`).
_OPEN_LINE_TAILS = frozenset(bytes([b]) for b in b"\\,([+-*/%&|^!~<>=?")

#: First non-blank token after a candidate that makes it a declarator, not a
#: macro: a function body (gtest `TEST(a, b)` / `{`), a constructor's
#: member-init list (`Foo()` / `: a_(0)`), a trailing return (`-> int`).
_NEXT_TOKEN = re.compile(rb"\s*(\S{0,2})")


def _previous_nonblank_line(source_bytes: bytes, line_start: int) -> bytes:
    """The stripped text of the last non-blank line before `line_start`."""
    end = line_start
    while end > 0:
        start = source_bytes.rfind(b"\n", 0, end - 1) + 1
        line = source_bytes[start : end - 1].strip()
        if line:
            return line
        end = start
    return b""


def _is_bare_macro_line(source_bytes: bytes, match: re.Match[bytes]) -> bool:
    """Apply the syntax guards that `_BARE_MACRO_LINE` alone can't express."""
    if match.group(1) in _BARE_MACRO_KEYWORDS:
        return False
    following = _NEXT_TOKEN.match(source_bytes, match.end(0))
    if following is not None:
        token = following.group(1)
        if token[:1] in (b"{", b":") or token == b"->":
            return False
    previous = _previous_nonblank_line(source_bytes, match.start(0))
    if previous.endswith(b"\\"):
        return False
    # A complete directive or a comment ends nothing open, whatever its last
    # byte is (`#include <vector>`, `/* bracket */`, ` * item,`).
    if previous.startswith((b"#", b"//", b"/*", b"* ", b"*/")) or previous in (
        b"*",
        b"",
    ):
        return True
    if previous.endswith(b"*/"):
        return True
    return previous[-1:] not in _OPEN_LINE_TAILS


def _bare_macro_reach(source_bytes: bytes, match: re.Match[bytes]) -> int:
    """End of the first non-blank line after a bare-macro match (or EOF).

    The parser usually takes a bare macro's name as the type of what follows
    (`CV_..._BEGIN` / `inline int f(...)`, `PyException_HEAD` /
    `PyObject *msg;`) and opens the ERROR only at the next token, one line
    down, so that line belongs to the candidate's ERROR scope too.
    """
    following = _NEXT_TOKEN.match(source_bytes, match.end(0))
    if following is None or not following.group(1):
        return match.end(0)
    return _line_end(source_bytes, following.start(1))


def bare_macro_line_matches(source_bytes: bytes) -> list[re.Match[bytes]]:
    """Every bare-macro line in `source_bytes` that survives the syntax guards.

    Not ERROR-scoped: `repair_bare_macro_lines` does that. Public so the
    guards can be tested on shapes that parse cleanly.
    """
    return [
        m
        for m in _BARE_MACRO_LINE.finditer(source_bytes)
        if _is_bare_macro_line(source_bytes, m)
    ]


def repair_bare_macro_lines(source_bytes: bytes, parse: _ParseFn) -> bytes:
    """Blank bare macro lines that sit in ERROR spans (ADR-0087, cause B).

    A macro alone on its line expands to declarations, a struct head or an
    open/close brace, none of which the grammar sees: tree-sitter-cpp glues
    a namespace bracket (`CV_CPU_OPTIMIZATION_HAL_NAMESPACE_BEGIN`) onto the
    next function as its return type, or opens an ERROR that swallows the
    declarations after it. Blanking the line lets the parser see the code
    the macro surrounds; the chunk text still comes from the original bytes.

    Follows `repair_macro_wrapped_declarations`'s safety contract: only
    lines near an ERROR span are candidates, and a round is kept only if a
    reparse strictly lowers the ERROR line count, so a file never parses
    worse. Each round first tries every candidate whose line, or the next
    non-blank line, touches an ERROR span (`_bare_macro_reach`: the ERROR
    usually opens at the token after the macro); if that is rejected (one
    wrong blank can outweigh the rest), it retries with only the candidates
    whose own line touches one. Invocation lines are blanked whole, arguments included:
    blanking only the names turned opencv's namespace-level
    `OPENCV_HAL_IMPL_RVV_*(...)` generator calls into one bogus function.

    Bounded to four rounds: blanking one bracket macro often exposes the
    next ERROR further down the same file.

    Args:
        source_bytes: Source bytes after every earlier rewrite in the
            chunker's `preprocess_source_for_parse` pipeline.
        parse: A `tree_sitter.Parser.parse`-shaped callable.

    Returns:
        Source bytes with as many bare macro lines blanked as lowered the
        ERROR line count. Identical in total length and newline positions to
        `source_bytes`.
    """
    current = source_bytes
    tree = parse(current)
    if not tree.root_node.has_error:
        return current
    error_lines = _error_line_count(tree.root_node)

    for _ in range(4):
        spans = [(n.start_byte, n.end_byte) for n in _error_nodes(tree.root_node)]
        if not spans:
            break
        reaching = [
            m
            for m in bare_macro_line_matches(current)
            for reach in (_bare_macro_reach(current, m),)
            if any(start < reach and m.start(0) < end for start, end in spans)
        ]
        touching = [
            m
            for m in reaching
            if any(start < m.end(0) and m.start(0) < end for start, end in spans)
        ]
        attempts = [reaching]
        if touching and len(touching) < len(reaching):
            attempts.append(touching)

        for matches in attempts:
            if not matches:
                continue
            candidate = bytearray(current)
            for m in matches:
                candidate[m.start(0) : m.end(0)] = blank_preserving_layout(m)
            candidate_bytes = bytes(candidate)
            candidate_tree = parse(candidate_bytes)
            candidate_error_lines = _error_line_count(candidate_tree.root_node)
            if candidate_error_lines < error_lines:
                current, tree, error_lines = (
                    candidate_bytes,
                    candidate_tree,
                    candidate_error_lines,
                )
                break
        else:
            break
        if error_lines == 0:
            break

    return current


#: One or more export macros between `class`/`struct`/`union` and the class
#: name, as group 2: each all caps, optionally called
#: (`CV_EXPORTS_W CV_WRAP_AS(Name)`), then the name, optional template
#: arguments and `final`, and the `:` or `{` that opens the base list or
#: body, on the same line or a later one. `class A B {` is valid C++ only
#: when `A` expands to an attribute or to nothing, so the match needs no
#: ERROR to confirm it. `typedef struct`, `enum class`, and `struct FOO bar;`
#: stay out.
_EXPORT_MACRO = rb"(?=[A-Z0-9_]*[A-Z])[A-Z_][A-Z0-9_]+(?:\([^()\n]*\))?"
_EXPORT_MACRO_CLASS_HEAD = re.compile(
    rb"^([ \t]*(?:template[ \t]*<[^\n]*>[ \t]*)?(?:class|struct|union)[ \t]+)"
    rb"((?:" + _EXPORT_MACRO + rb"[ \t]+)*" + _EXPORT_MACRO + rb")"
    rb"(?=[ \t]+(?!final\b)[A-Za-z_][\w:]*[ \t]*(?:<[^\n]*>)?\s*(?:final\b\s*)?"
    rb"(?::(?!:)|\{))",
    re.M,
)


def _parse_error_lines(parse: _ParseFn, source_bytes: bytes) -> int:
    return _error_line_count(parse(source_bytes).root_node)


def repair_export_macro_class_heads(
    source_bytes: bytes,
    parse: _ParseFn,
    then: Callable[[bytes], bytes] | None = None,
) -> bytes:
    """Blank export macros in class heads (ADR-0087, cause H).

    tree-sitter-cpp reads `class CV_EXPORTS_W Foo : public Bar {` as a class
    named `CV_EXPORTS_W`, then `Foo` as a declarator, so the body becomes a
    bogus `function_definition:Foo` whose members are statements; with a
    base list or `final` the head is an ERROR too. Blanking the macro gives
    the parser `class Foo : public Bar {`.

    Unlike the other two repairs this is not ERROR-scoped: most of these
    heads parse with no ERROR. The pattern itself is the evidence (see
    `_EXPORT_MACRO_CLASS_HEAD`). One round blanks every match. `then`, the
    repairs that run after this one, runs on both the rewritten and the
    original source, and the rewrite is kept only if its result has no more
    ERROR lines. Comparing after `then` matters: a head that ties on its own
    can still leave a later repair with less to fix (a member macro such as
    `GAPI_WRAP` that the bare-macro repair clears only while the class body
    is an ERROR), so a file never parses worse than without this repair.

    Args:
        source_bytes: Source bytes after the textual rewrites in the
            chunker's `preprocess_source_for_parse` pipeline.
        parse: A `tree_sitter.Parser.parse`-shaped callable.
        then: The rest of the repair pipeline; identity when omitted.

    Returns:
        `then` of the source with the macros blanked, or `then` of
        `source_bytes`. Identical in total length and newline positions to
        `source_bytes` when `then` is: group 2 never spans a newline.
    """
    finish = then if then is not None else (lambda b: b)
    matches = list(_EXPORT_MACRO_CLASS_HEAD.finditer(source_bytes))
    if not matches:
        return finish(source_bytes)
    candidate = bytearray(source_bytes)
    for m in matches:
        candidate[m.start(2) : m.end(2)] = b" " * (m.end(2) - m.start(2))
    baseline = finish(source_bytes)
    repaired = finish(bytes(candidate))
    if _parse_error_lines(parse, repaired) > _parse_error_lines(parse, baseline):
        return baseline
    return repaired


# ---------------------------------------------------------------------------
# Call-expression extraction (Wall 1)
# ---------------------------------------------------------------------------


def _leaf_call_name(node: Any | None, get_text: Callable[[Any], str]) -> str | None:
    """Resolve a call-site name node to its leaf identifier text.

    Peels one level of `template_function`/`template_method` (e.g. the
    `max` in `max<int>(...)`, or the `sort` in `obj.sort<Cmp>(...)`) down to
    its own `name` field before slicing text -- tree-sitter-cpp nests the
    identifier one field deeper than a plain, non-templated call. Recursion
    is bounded to one real level (a template can't itself be templated), so
    no explicit-stack rewrite is needed here unlike the tree walks above.

    Args:
        node: The candidate name node -- a `call_expression`'s `function`
            field, a `field_expression`'s `field` field, or a
            `qualified_identifier`'s `name` field.
        get_text: Callable that slices node text from source.

    Returns:
        The leaf identifier text, or None if `node` is None, MISSING, or
        (after peeling) still not a plain name node.
    """
    if node is None or node.is_missing:
        return None
    if node.type in ("template_function", "template_method"):
        return _leaf_call_name(node.child_by_field_name("name"), get_text)
    if node.type == "dependent_name":  # the `template k<int>` of `T::template k<int>()`
        return _leaf_call_name(node.children[-1], get_text)
    return get_text(node)


def _qualified_call_name(node: Any, get_text: Callable[[Any], str]) -> str | None:
    """The last two parts of a `qualified_identifier` call, without template arguments.

    `nlohmann::json::array` -> `json::array`, `Foo<int>::bar` -> `Foo::bar`, `::f` ->
    `f`. Two parts, because a chunk is indexed under its innermost parent only
    (`_lookup_names`, search/graph_integration.py). With the name alone,
    `json::array()` would bind to any project symbol called `array`.
    """
    scope = None
    while node is not None and node.type == "qualified_identifier":
        scope = node.child_by_field_name("scope")
        node = node.child_by_field_name("name")
    name = _leaf_call_name(node, get_text)
    parent = _type_leaf_name(scope, get_text)
    return f"{parent}::{name}" if name and parent else name


_NAMESPACE_ALIAS = re.compile(rb"\bnamespace\s+\w+\s*=")


def _namespace_aliases(root: Any, source: bytes) -> dict[str, str]:
    """Innermost real name of each `namespace x = a::y;` in a file (`x` -> `y`).

    An alias that stands for two namespaces in one file is left out.
    """
    targets: dict[str, set[str]] = {}
    for match in _NAMESPACE_ALIAS.finditer(source):
        node = root.descendant_for_byte_range(match.start(), match.end())
        if node is None or node.type != "namespace_alias_definition":
            continue
        alias, target = node.named_children[0], node.named_children[-1]
        text = source[target.start_byte : target.end_byte].decode("utf-8", "replace")
        name = source[alias.start_byte : alias.end_byte].decode("utf-8", "replace")
        targets.setdefault(name, set()).add(text.split("::")[-1].strip())
    return {name: found.pop() for name, found in targets.items() if len(found) == 1}


def _without_alias(call_name: str, aliases: dict[str, str]) -> str:
    """*call_name* with the real namespace name when it starts with an alias."""
    parent, separator, name = call_name.partition("::")
    return f"{aliases.get(parent, parent)}::{name}" if separator else call_name


def _is_std_qualified(qualified: str | None) -> bool:
    """True if a call's full qualified text is `std::`- or `::std::`-prefixed.

    The single biggest, cheapest noise win measured by the Phase 0 probe
    (5,679 of 33,996 call sites): nobody's project defines `std::sort`, so
    every `std::`-qualified call is unconditionally noise -- unlike a bare
    method name (`.size()`), which needs project context to judge (deferred
    to `search/graph_integration.py`'s Wall-2 "unless the project defines
    it" pattern, `_C_FAMILY_COMMON_MEMBERS` -- not duplicated here).
    """
    return qualified is not None and (
        qualified.startswith("std::") or qualified.startswith("::std::")
    )


_CAST_KEYWORDS: frozenset[str] = frozenset(
    {"static_cast", "dynamic_cast", "const_cast", "reinterpret_cast"}
)


def _is_cast_keyword(name: str) -> bool:
    """True if `name` is a C++ cast-operator keyword, not a real call.

    `static_cast<T>(x)` / `dynamic_cast<T>(x)` / `const_cast<T>(x)` /
    `reinterpret_cast<T>(x)` parse identically to an ordinary templated
    function call (`template_function` shape) in tree-sitter-cpp, so
    without this check they're indistinguishable from a real call to a
    project-defined `clamp<T>()`-style template. Measured on voro-engine's
    real `--mode force` reindex (2026-09-03): 850 of 12,968 phantom
    C-family call edges (6.6%) were exactly these four keywords --
    unconditional noise, same class as `_is_std_qualified`.
    """
    return name in _CAST_KEYWORDS


#: Nodes that end the scope of the names declared inside them.
_SCOPE_NODE_TYPES: frozenset[str] = frozenset(
    {
        "compound_statement",
        "for_statement",
        "for_range_loop",
        "if_statement",
        "while_statement",
        "switch_statement",
        "catch_clause",
        "lambda_expression",
        "function_definition",
    }
)

#: Nodes whose `declarator` fields name a local variable or a parameter.
_LOCAL_DECLARATION_TYPES: frozenset[str] = frozenset(
    {
        "declaration",
        "parameter_declaration",
        "optional_parameter_declaration",
        "for_range_loop",
    }
)


def _variable_name(declarator: Any, get_text: Callable[[Any], str]) -> str | None:
    """The variable a declarator names, or None for a function prototype.

    `auto grow = [&] {...}`, `int (*fp)(int)`, `Visitor& visit` name a variable.
    `void helper(int);` inside a body declares a function, which a call can mean.
    """
    node = declarator
    if node.type == "init_declarator":
        node = node.child_by_field_name("declarator")
    while node is not None and node.type in (
        "pointer_declarator",
        "reference_declarator",
    ):
        node = _next_declarator(node)
    if node is not None and node.type == "function_declarator":
        inner = node.child_by_field_name("declarator")
        if inner is None or inner.type != "parenthesized_declarator":
            return None
    name = unwrap_declarator_name(node, get_text)
    return name if name and "::" not in name else None


def _local_scope(declaration: Any, root: Any) -> Any | None:
    """The node that ends the scope of a local declaration's names.

    None for a parameter of a prototype or of a function pointer type
    (`void helper(int parse);`): its name means nothing outside the parentheses.
    """
    if declaration.type == "for_range_loop":
        return declaration
    parameter = declaration.type != "declaration"
    scope = declaration.parent
    while scope is not None and scope != root:
        if scope.type in _SCOPE_NODE_TYPES:
            return scope
        if parameter and (
            scope.type in _LOCAL_DECLARATION_TYPES
            or scope.type in ("field_declaration", "type_descriptor")
        ):
            return None
        scope = scope.parent
    return root


def _local_scopes(
    root: Any, get_text: Callable[[Any], str]
) -> dict[str, list[tuple[int, int]]]:
    """Byte ranges in which each variable or parameter inside `root` is in scope.

    A range starts at the variable's own name, not after its initializer: the
    initializer of a `std::function` can call it.
    """
    scopes: dict[str, list[tuple[int, int]]] = {}
    stack = [root]
    while stack:
        current = stack.pop()
        stack.extend(current.children)
        if current.type not in _LOCAL_DECLARATION_TYPES:
            continue
        scope = _local_scope(current, root)
        if scope is None:
            continue
        for declarator in current.children_by_field_name("declarator"):
            name = _variable_name(declarator, get_text)
            if name is None:
                continue
            if declarator.type == "init_declarator":
                declarator = declarator.child_by_field_name("declarator") or declarator
            scopes.setdefault(name, []).append((declarator.end_byte, scope.end_byte))
    return scopes


def extract_call_sites(
    node: Any,
    get_text: Callable[[Any], str],
) -> list[tuple[str, int, bool, str | None]]:
    """Walk `call_expression` nodes inside `node`, recording call sites.

    Emits plain `(name, line, is_method_call, qualified)` 4-tuples, not
    `CallSite` NamedTuples -- this module does not import
    `chunking.relationships.edge_specs`, mirroring `GLSLChunker
    ._extract_call_metadata` (glsl.py), which keeps `chunking/relationships/`
    out of every language chunker.
    `chunking.relationships.edge_specs._as_call_site` normalizes this shape
    (and GLSL's narrower 2-tuple) into a real `CallSite` downstream.

    Dispatches on the `function` field's node type, per the plan's table
    (`docs/plans/IMPLEMENTATION_PLAN_CALLGRAPH_RECALL_20260901.md`):

    - `identifier`: plain call, e.g. `helper_fn(1, 2)`.
    - `field_expression`: method call (`obj.m()` / `ptr->m()`) --
      `is_method_call=True`, name from the `field` field (itself peeled via
      `_leaf_call_name` if it's a `template_method`, e.g. `obj.sort<Cmp>()`).
    - `qualified_identifier` (C++ only): `std::sort(...)` / `Foo::bar(...)`
      -- name is the last two parts (`_qualified_call_name`), `qualified` set
      to the full text.
    - `template_function` (C++ only): a bare, unqualified templated call
      (`clamp<int>(...)`) -- name from the `name` field.
    - anything else (function-pointer calls, etc.): skipped.

    A plain call of a local (`auto grow = [&] {...}; grow(b);`) is dropped: the
    local hides every function of that name (`_local_scopes`).

    `std::`/`::std::`-qualified calls are dropped (`_is_std_qualified`), and
    bare `static_cast`/`dynamic_cast`/`const_cast`/`reinterpret_cast`
    "calls" are dropped (`_is_cast_keyword`) -- both are unconditional,
    file-local noise that belongs at chunk time. A static STL member-name
    blocklist would need "unless the project defines it" project-wide
    context this per-file walk doesn't have, so that lives at index time
    instead (Wall 2, `_C_FAMILY_COMMON_MEMBERS`).

    C has only the `identifier` and (function pointer in a struct)
    `field_expression` shapes.

    Iterative (explicit stack), not recursive -- same rationale as
    `_error_nodes` and `unwrap_declarator_name`: deep real-world trees can
    exceed Python's recursion limit.

    Args:
        node: A `function_definition` node (the chunk, or the
            `function_definition` child of a `template_declaration` chunk,
            being processed).
        get_text: Callable that slices node text from source, e.g.
            ``lambda n: self.get_node_text(n, source)``.

    Returns:
        Call sites in source-line order. Always a list (empty when the
        function body makes no recognized calls), so "no calls" and
        "language does not report calls" stay distinguishable downstream --
        mirrors `GLSLChunker._extract_call_metadata`'s contract.
    """
    calls: list[tuple[str, int, bool, str | None]] = []
    local_scopes = _local_scopes(node, get_text)
    stack = [node]
    while stack:
        current = stack.pop()
        if current.type == "call_expression":
            func_node = current.child_by_field_name("function")
            entry: tuple[str, int, bool, str | None] | None = None
            if func_node is not None and not func_node.is_missing:
                line = func_node.start_point[0] + 1
                if func_node.type == "identifier":
                    name, at = get_text(func_node), func_node.start_byte
                    if not any(
                        start <= at < end for start, end in local_scopes.get(name, ())
                    ):
                        entry = (name, line, False, None)
                elif func_node.type == "field_expression":
                    name = _leaf_call_name(
                        func_node.child_by_field_name("field"), get_text
                    )
                    if name is not None:
                        entry = (name, line, True, None)
                elif func_node.type == "qualified_identifier":
                    name = _qualified_call_name(func_node, get_text)
                    if name is not None:
                        qualified = get_text(func_node)
                        if not _is_std_qualified(qualified):
                            entry = (name, line, False, qualified)
                elif func_node.type == "template_function":
                    name = _leaf_call_name(
                        func_node.child_by_field_name("name"), get_text
                    )
                    if name is not None and not _is_cast_keyword(name):
                        entry = (name, line, False, None)
            if entry is not None:
                calls.append(entry)
        stack.extend(current.children)
    # Stack-based traversal visits children in reverse order; sort by source
    # line so metadata["calls"] reads in document order (mirrors GLSL).
    calls.sort(key=lambda c: c[1])
    return calls


# ---------------------------------------------------------------------------
# Relationship extraction (Wall 1, step 5): imports / inherits / instantiates
# ---------------------------------------------------------------------------


def _add_relationship(
    metadata: dict[str, Any],
    rel_type: str,
    target_name: str,
    line_number: int,
    **extra: Any,
) -> None:
    """Append a plain-dict relationship edge to metadata["relationships"].

    A direct copy of `GLSLChunker`'s module-level `_add_relationship`
    (glsl.py) -- both are trivial, dependency-free dict builders with no
    `chunking/relationships/` import, so duplicating the ~10 lines here
    keeps this language chunker independent of glsl.py rather than
    introducing a cross-language-chunker import for a helper this small.
    Mirrors the `metadata["calls"]` convention (Phase 2b): this emits plain
    data only, converted into `RelationshipEdge` objects downstream by
    `materialize_relationship_edges` (chunking/relationships/edge_specs.py).

    Args:
        metadata: Metadata dict being populated; must already have a
            "relationships" list key (set at the top of extract_metadata).
        rel_type: RelationshipType enum value string, e.g. "imports".
        target_name: Name of the related symbol.
        line_number: 1-indexed source line the relationship was found on.
        **extra: Extra key/value pairs folded into the edge's metadata dict.
    """
    metadata["relationships"].append(
        {
            "relationship_type": rel_type,
            "target_name": target_name,
            "line_number": line_number,
            "metadata": extra,
        }
    )


def _type_leaf_name(node: Any | None, get_text: Callable[[Any], str]) -> str | None:
    """Resolve a base-class or `new`-expression type node to its leaf name.

    Peels `qualified_identifier` (`ns::Base`) down to its `name` field and
    `template_type` (`Vector<int>`) down to its own `name` field, one level
    each, recursing to unwind combinations of both (`ns::Vector<int>` ->
    `qualified_identifier.name` = `template_type` -> `template_type.name` =
    `type_identifier "Vector"`). Mirrors `_leaf_call_name`'s template-peeling,
    but over the *type*-node vocabulary `base_class_clause`/`new_expression`
    actually produce (`qualified_identifier`/`template_type`) rather than the
    call-expression vocabulary (`template_function`/`template_method`)
    `_leaf_call_name` targets -- verified against the real grammar output,
    not just grammar.js (tmp/probe_cpp_grammar.py).

    Args:
        node: The candidate type node -- a `base_class_clause` entry, or a
            `new_expression`'s `type` field.
        get_text: Callable that slices node text from source.

    Returns:
        The leaf identifier text, or None if `node` is None or MISSING.
    """
    if node is None or node.is_missing:
        return None
    if node.type in ("qualified_identifier", "template_type"):
        return _type_leaf_name(node.child_by_field_name("name"), get_text)
    return get_text(node)


def extract_include_metadata(
    node: Any,
    get_text: Callable[[Any], str],
    metadata: dict[str, Any],
) -> None:
    """Populate `metadata` for a `preproc_include` chunk with an IMPORTS edge.

    A direct port of `GLSLChunker._extract_include_metadata` (glsl.py):
    tree-sitter-cpp and tree-sitter-c produce the identical
    `string_literal`/`system_lib_string` shape for `#include` that GLSL's
    (C-preprocessor-derived) grammar does -- verified empirically
    (tmp/probe_cpp_include.py), not assumed from the two grammars sharing a
    common preprocessor lineage. Shared here (unlike `extract_call_sites`,
    which has C++-only dispatch rows) since `#include` parses identically in
    both languages. Sets a self-referential relationship -- the include
    chunk's own edge describes itself as an import, same as GLSL's -- plus
    `name`/`include_path`/(for system includes) `is_system_include` on
    `metadata` directly, matching `CppChunker`/`CChunker`'s other name-
    extraction branches.

    Args:
        node: A `preproc_include` node.
        get_text: Callable that slices node text from source.
        metadata: Metadata dict being populated; must already have a
            "relationships" list key (set at the top of extract_metadata).
    """
    line = node.start_point[0] + 1
    for child in node.children:
        if child.type == "string_literal":
            for sub in child.children:
                if sub.type == "string_content":
                    path = get_text(sub)
                    metadata["name"] = path
                    metadata["include_path"] = path
                    _add_relationship(
                        metadata, "imports", path, line, is_system_include=False
                    )
                    return
        elif child.type == "system_lib_string":
            path = get_text(child).strip("<>")
            metadata["name"] = path
            metadata["include_path"] = path
            metadata["is_system_include"] = True
            _add_relationship(metadata, "imports", path, line, is_system_include=True)
            return


def extract_inheritance_relationships(
    node: Any,
    get_text: Callable[[Any], str],
    metadata: dict[str, Any],
) -> None:
    """Walk a `class_specifier`/`struct_specifier`'s `base_class_clause`.

    Emits one INHERITS relationship per base, in declaration order, e.g.
    `class Derived : public Base, private ns::Mixin<int>` emits two edges,
    target `"Base"` then target `"Mixin"` (both peeled to their leaf name via
    `_type_leaf_name`, dropping `ns::`/`<int>` the same way the call-site
    walk peels a call's leaf name into `callee_name` while keeping the full
    text elsewhere) -- each tagged with its `access` specifier
    (`"public"`/`"private"`/`"protected"`) when the grammar carries one as an
    explicit `access_specifier` child; a base with none (rare -- every
    example in practice specifies one) is tagged `access=None`.
    `union_specifier` never has a `base_class_clause` (unions cannot inherit
    in C++), so callers only invoke this for `class_specifier`/
    `struct_specifier`. C has no `base_class_clause` at all, so `CChunker`
    never calls this.

    Args:
        node: A `class_specifier` or `struct_specifier` node.
        get_text: Callable that slices node text from source.
        metadata: Metadata dict being populated; must already have a
            "relationships" list key (set at the top of extract_metadata).
    """
    base_clause = next(
        (child for child in node.children if child.type == "base_class_clause"), None
    )
    if base_clause is None:
        return
    access = None
    for child in base_clause.children:
        if child.type == "access_specifier":
            access = get_text(child)
        elif child.type in ("type_identifier", "qualified_identifier", "template_type"):
            name = _type_leaf_name(child, get_text)
            if name is not None:
                _add_relationship(
                    metadata,
                    "inherits",
                    name,
                    child.start_point[0] + 1,
                    access=access,
                )
            access = None


def extract_instantiation_relationships(
    node: Any,
    get_text: Callable[[Any], str],
    metadata: dict[str, Any],
) -> None:
    """Walk `new_expression` nodes inside `node`, emitting INSTANTIATES edges.

    `new_expression`'s `type` field is `type_identifier` (`new Base()`),
    `qualified_identifier` (`new ns::Base()`), or `template_type`
    (`new Vector<int>()`) -- verified against the real grammar output
    (tmp/probe_cpp_grammar.py) -- peeled to a leaf name via `_type_leaf_name`,
    same as `extract_inheritance_relationships`'s bases.

    `new_expression` is a C++-only keyword (C has no `new`), so this is only
    ever called from `CppChunker`, not `CChunker` -- mirroring the plan's
    explicit inherits/instantiates-are-C++-only scoping.

    Iterative (explicit stack) -- same rationale as `extract_call_sites`.

    Args:
        node: A `function_definition` node (the chunk, or the inner function
            of a `template_declaration` chunk) being processed.
        get_text: Callable that slices node text from source.
        metadata: Metadata dict being populated; must already have a
            "relationships" list key (set at the top of extract_metadata).
    """
    sites: list[tuple[str, int]] = []
    stack = [node]
    while stack:
        current = stack.pop()
        if current.type == "new_expression":
            type_node = current.child_by_field_name("type")
            name = _type_leaf_name(type_node, get_text)
            if name is not None:
                sites.append((name, type_node.start_point[0] + 1))
        stack.extend(current.children)
    # Stack-based traversal visits children in reverse order; sort by source
    # line so metadata["relationships"] reads in document order (mirrors
    # extract_call_sites).
    sites.sort(key=lambda s: s[1])
    for name, line in sites:
        _add_relationship(metadata, "instantiates", name, line)


# ---------------------------------------------------------------------------
# Shared preprocess/parse composition seam
# ---------------------------------------------------------------------------


_MACRO_NODE_TYPES = frozenset({"preproc_def", "preproc_function_def"})

# Chunked only with a `body`: without one they are forward declarations or
# type references (`enum K k` in a parameter list), not definitions.
_SPECIFIER_NODE_TYPES = frozenset(
    {"struct_specifier", "enum_specifier", "union_specifier", "class_specifier"}
)

# Nodes whose children are statements.
_BLOCK_NODE_TYPES = frozenset({"compound_statement", "case_statement"})

# Where the next branch of a large `if / else if` chain or `try` starts.
_BRANCH_NODE_TYPES = frozenset({"else", "else_clause", "catch_clause"})

# A large function is cut only before a branch or one of these.
_SPLIT_BOUNDARY_TYPES = frozenset(
    {
        "declaration",
        "expression_statement",
        "if_statement",
        "for_statement",
        "for_range_loop",
        "while_statement",
        "do_statement",
        "switch_statement",
        "case_statement",
        "try_statement",
        "compound_statement",
        "return_statement",
        "using_declaration",
        "type_definition",
        "struct_specifier",
        "class_specifier",
    }
)

# A comment-only preamble run at least this tall is kept (ADR-0087).
_MIN_KEPT_COMMENT_LINES = 3


class _CFamilyChunker(BraceBodyChunker):
    """Shared `preprocess_source_for_parse` composition for `CChunker` and
    `CppChunker`: the purely textual rewrites (preprocessor conditionals,
    comments splitting a `#define` body, CUDA specifiers), then the
    parse-dependent repairs -- export macros in class heads, macro-wrapped
    declarations, then bare macro lines -- in that order. The repairs parse,
    so they run after every rewrite that only needs the raw text. The
    class-head repair runs first and wraps the other two: it keeps its
    rewrite only if their result has no more ERROR lines than they reach on
    the unrewritten heads. The bare-line repair runs last because it is the
    broader rewrite: the narrower macro-wrapped repair, which keeps the
    wrapped type, gets the first chance at each ERROR. `_neutralize` is the
    documented override point: `CudaChunker` adds its launch-config blanking
    there, not in `preprocess_source_for_parse` itself, so it still inherits
    the repairs below unchanged.
    """

    _BLOCK_SPLIT_NODE_TYPES = frozenset({"function_definition", "template_declaration"})

    def _find_body_node(self, node: Any) -> Any | None:
        """The body of a function, also of the one inside a `template <...>`."""
        if node.type == "template_declaration":
            for child in node.children:
                if child.type in self._BLOCK_SPLIT_NODE_TYPES:
                    return self._find_body_node(child)
        return super()._find_body_node(node)

    def _get_block_boundary_types(self) -> set[str]:
        """Statements that a large function may be cut before."""
        return set(_SPLIT_BOUNDARY_TYPES)

    def _split_large_node(
        self,
        node: Any,
        source_bytes: bytes,
        parent_info: dict[str, Any] | None,
        policy: SizePolicy,
    ) -> list[TreeSitterChunk]:
        """Mark the first piece, which stands for the function in the call graph."""
        pieces = super()._split_large_node(node, source_bytes, parent_info, policy)
        for index, piece in enumerate(pieces):
            piece.metadata["split_first"] = index == 0
        return pieces

    def _create_split_chunk(
        self,
        signature: str,
        nodes: list[Any],
        source_bytes: bytes,
        original_node: Any,
        parent_info: dict[str, Any] | None,
    ) -> TreeSitterChunk:
        """Keep the `#if` and `#endif` lines between two pieces.

        They are blank for the parser, so no node of either piece holds them.
        """
        piece = super()._create_split_chunk(
            signature, nodes, source_bytes, original_node, parent_info
        )
        last = nodes[-1]
        while last.next_sibling is None and last.parent != original_node:
            last = last.parent
        if last.next_sibling is not None:
            gap = source_bytes[nodes[-1].end_byte : last.next_sibling.start_byte]
            if gap.strip():
                text = gap.decode("utf-8", errors="ignore").rstrip()
                piece.content += text
                piece.end_line += text.count("\n")
        return piece

    def _split_units(
        self, body: Any, source_bytes: bytes, policy: SizePolicy
    ) -> list[Any]:
        """The body's nodes, with a statement that is too large replaced by its parts.

        A main loop, a `try` or a lambda can hold a whole function of thousands
        of lines. The parts cover the same text in the same order.
        """
        units: list[Any] = []
        stack = list(reversed(body.children))
        while stack:
            node = stack.pop()
            if (
                node.children
                and policy.measure([node], source_bytes) >= policy.threshold
            ):
                stack.extend(reversed(node.children))
            else:
                units.append(node)
        return units

    def _may_cut_before(self, node: Any, split_types: set[str]) -> bool:
        """Before a branch, or a statement of a block: not in a `for (...)` header."""
        return node.type in _BRANCH_NODE_TYPES or (
            super()._may_cut_before(node, split_types)
            and node.parent.type in _BLOCK_NODE_TYPES
        )

    def _neutralize(self, source_bytes: bytes) -> bytes:
        return neutralize_cuda_specifiers(
            neutralize_define_comments(
                neutralize_preprocessor_conditionals(source_bytes)
            )
        )

    def preprocess_source_for_parse(self, source_bytes: bytes) -> bytes:
        # Each repair parses its input, and the export-macro repair runs the
        # rest twice, then parses both results: share one tree per buffer.
        trees: dict[bytes, Any] = {}

        def parse(source: bytes) -> Any:
            tree = trees.get(source)
            if tree is None:
                tree = trees[source] = self.parser.parse(source)
            return tree

        def repair_errors(source: bytes) -> bytes:
            repaired = repair_macro_wrapped_declarations(source, parse)
            return repair_bare_macro_lines(repaired, parse)

        return repair_export_macro_class_heads(
            self._neutralize(source_bytes), parse, then=repair_errors
        )

    def chunk_parsed(
        self,
        tree: Any,
        source_code: str,
        config: ChunkingConfig | None = None,
        repo_profile: RepoProfile | None = None,
    ) -> list[TreeSitterChunk]:
        """Chunk the tree, then write the real namespace in calls through an alias."""
        chunks = super().chunk_parsed(tree, source_code, config, repo_profile)
        aliases = _namespace_aliases(tree.root_node, source_code.encode("utf-8"))
        if aliases:
            for chunk in chunks:
                if calls := chunk.metadata.get("calls"):
                    chunk.metadata["calls"] = [
                        (_without_alias(name, aliases), *rest) for name, *rest in calls
                    ]
        return chunks

    def should_chunk_node(self, node: Any) -> bool:
        """Multi-line macros chunk; one-line `#define`s stay in preambles.

        A continued macro is a definition in its own right (the HAL and
        intrinsics headers carry most of their logic in them), while the
        thousands of one-line constants would swamp search as chunks.

        A struct/enum/union/class specifier chunks only with a body. A
        bodyless one inside a prototype made the prototype chunk-holding, so
        preamble descent split it into runs that shared a line, and their
        chunk ids collided (ADR-0087 addendum).
        """
        if node.type in _MACRO_NODE_TYPES:
            start, end = node_line_span(node)
            return end > start and super().should_chunk_node(node)
        if (
            node.type in _SPECIFIER_NODE_TYPES
            and node.child_by_field_name("body") is None
        ):
            return False
        return super().should_chunk_node(node)

    def get_line_numbers(self, node: Any) -> tuple[int, int]:
        """Last content line, not the row a preprocessor node's newline ends on.

        `#include` / `#define` nodes own their trailing newline, so they end
        at column 0 of the next row and `end_point[0] + 1` names a line the
        chunk does not contain. Inside a descended node that phantom line
        counted as covered and the declaration on it was dropped.
        """
        return node_line_span(node)

    def _preamble_descend_children(self, node: Any) -> list[Any] | None:
        """Descend every chunk-holding node that is not a chunk itself.

        `extern "C" {}` blocks, declarations wrapping a chunked struct
        (`static struct T {...} x = {...};`) and root ERROR nodes hold
        `#define`s, data declarations and prototypes that no chunk covers.
        A `body` field is entered directly, so its `extern "C" {` / `}`
        tokens never start a run. A `template_declaration` stays opaque: its
        `template <...>` line is the chunked definition's own header.
        """
        if self.should_chunk_node(node) or node.type == "template_declaration":
            return None
        body = node.child_by_field_name("body")
        if body is None:
            return node.named_children
        return [body] if self.should_chunk_node(body) else body.named_children

    def _is_boilerplate_run(self, nodes: list[Any]) -> bool:
        """A comment-only run of 3+ lines is documentation, not boilerplate.

        Section banners and doxygen blocks between two definitions, or above
        a namespace or `extern "C"` block, have no chunk to adopt them, so
        the base rule dropped them. One- and two-line dividers still go.
        """
        if self._is_comment_only_run(nodes):
            start = self.get_line_numbers(nodes[0])[0]
            end = self.get_line_numbers(nodes[-1])[1]
            if end - start + 1 >= _MIN_KEPT_COMMENT_LINES:
                return False
        return super()._is_boilerplate_run(nodes)
