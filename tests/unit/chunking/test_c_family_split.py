"""A large C/C++ function is stored in pieces that search can see (ADR-0098).

The embedding holds about 6,000 characters of a chunk. A function kept whole
beyond that hides its middle from search.
"""

import pytest

from chunking.file_summarizer import collect_symbol_summary
from chunking.languages.c import CChunker
from chunking.languages.cpp import CppChunker, CudaChunker
from chunking.multi_language_chunker import MultiLanguageChunker
from search.config import ChunkingConfig


_STATEMENTS = "".join(
    f"    if (value > {i}) {{ value -= {i} * value; }}\n" for i in range(200)
)
_PLAIN = f"int big(int value) {{\n{_STATEMENTS}    return value;\n}}\n"
_ONE_LOOP = (
    "int big(int value) {\n"
    f"    for (int round = 0; round < 9; ++round) {{\n{_STATEMENTS}    }}\n"
    "    return value;\n}\n"
)
_ONE_LAMBDA = (
    "int big(int value) {\n"
    f"    auto work = [&] {{\n{_STATEMENTS}    }};\n"
    "    work();\n    return value;\n}\n"
)

_ONE_SWITCH = (
    "int big(int value) {\n    switch (value) {\n"
    + "".join(
        f"    case {i}:\n        value -= {i} * value;\n        break;\n"
        for i in range(200)
    )
    + "    }\n    return value;\n}\n"
)
_ONE_ELSE_IF_CHAIN = (
    "int big(int value) {\n    "
    + " else ".join(
        f"if (value == {i}) {{\n        value -= {i} * value;\n    }}"
        for i in range(200)
    )
    + "\n    return value;\n}\n"
)


def _pieces(source, chunker=CppChunker):
    chunks = chunker().chunk_code(source, ChunkingConfig())
    return [c for c in chunks if c.node_type == "split_block"]


@pytest.mark.parametrize(
    ("chunker", "source"),
    [
        (CppChunker, _PLAIN),
        (CChunker, _PLAIN),
        (CudaChunker, _PLAIN),
        (CppChunker, "template <class T>\n" + _PLAIN),
        (CppChunker, _ONE_LOOP),
        (CppChunker, _ONE_LAMBDA),
        (CppChunker, _ONE_SWITCH),
        (CppChunker, _ONE_ELSE_IF_CHAIN),
    ],
    ids=[
        "cpp",
        "c",
        "cuda",
        "function-template",
        "one-loop",
        "one-lambda",
        "one-switch",
        "one-else-if-chain",
    ],
)
def test_pieces_are_small_and_hold_every_statement(chunker, source):
    pieces = _pieces(source, chunker)

    assert max(len(p.content) for p in pieces) < 6000
    text = "\n".join(p.content for p in pieces)
    assert [i for i in range(200) if text.count(f"value -= {i} * value;") != 1] == []


def test_a_piece_starts_with_the_signature_only():
    pieces = _pieces(f"Shape::Shape(int value) : side(value) {{\n{_STATEMENTS}}}\n")

    assert {p.content.split("\n")[0] for p in pieces} == {
        "Shape::Shape(int value) : side(value)"
    }


def test_a_piece_of_a_template_starts_with_the_template_line():
    pieces = _pieces(f"template <class T>\n{_PLAIN}")

    assert {tuple(p.content.split("\n")[:2]) for p in pieces} == {
        ("template <class T>", "int big(int value)")
    }


def test_a_class_template_stays_whole():
    assert _pieces(f"template <class T>\nstruct S {{\n{_STATEMENTS}}};\n") == []


def test_a_loop_header_is_not_cut():
    starts = [p.content.split("\n")[2].strip() for p in _pieces(_ONE_LOOP)]

    assert starts[0] == "{"
    assert {s.split(" ")[0] for s in starts[1:]} == {"if"}


def test_directives_between_two_pieces_are_kept():
    source = "int big(int value) {\n" + "".join(
        f"#ifdef USE_{i}\n    value -= {i} * value;\n#endif\n" for i in range(200)
    )
    pieces = _pieces(source + "    return value;\n}\n")

    text = "\n".join(p.content for p in pieces)
    assert len(pieces) > 1
    assert text.count("#endif") == 200
    assert [i for i in range(200) if text.count(f"#ifdef USE_{i}\n") != 1] == []


def test_pieces_do_not_share_their_lines():
    """The lines are in the chunk id. Generated code can have a very long line."""
    long_line = "".join(f" if (value > {i}) {{ value -= {i}; }}" for i in range(900))
    pieces = _pieces(
        f"int big(int value) {{\n{_STATEMENTS}{long_line}\n{_STATEMENTS}}}\n"
    )

    lines = [(p.start_line, p.end_line) for p in pieces]
    assert len(lines) > 2
    assert len(set(lines)) == len(lines)


def test_two_large_branches_on_one_line_keep_the_function_whole():
    """Each branch would be a piece of that one line, and both would have its id."""
    before = "".join(_STATEMENTS.splitlines(keepends=True)[:100])
    large = "".join(f" value -= {i};" for i in range(900))
    source = (
        f"int big(int value) {{\n{before}    if (value) {{\n"
        f"{large} }} else {{{large} }}\n    return value;\n}}\n"
    )

    assert _pieces(source) == []


def test_the_file_summary_names_a_large_function_once(tmp_path):
    member = _PLAIN.replace("big", "grow", 1)
    (tmp_path / "big.h").write_text(
        f"{_PLAIN}struct S {{\ntemplate <class T>\n{member}}};\n"
    )
    chunks = MultiLanguageChunker(root_path=str(tmp_path)).chunk_file(
        str(tmp_path / "big.h")
    )

    summary = collect_symbol_summary(chunks)
    assert (summary.functions, summary.methods) == (["big"], ["S.grow"])


def test_a_short_function_stays_whole():
    assert _pieces("int small(int value) {\n    return value;\n}\n") == []


@pytest.mark.parametrize(
    ("source", "kind"),
    [
        (_PLAIN, "function"),
        (f"namespace n {{\n{_PLAIN}}}\n", "function"),
        (f"struct S {{\n{_PLAIN}}};\n", "method"),
        (f"template <class T>\n{_PLAIN}", "function"),
        (f"struct S {{\ntemplate <class T>\n{_PLAIN}}};\n", "method"),
        ("template <class T>\n" + _PLAIN.replace("big", "S<T>::big", 1), "function"),
    ],
    ids=[
        "free-function",
        "in-a-namespace",
        "in-a-class",
        "template",
        "template-in-a-class",
        "template-member-outside-its-class",
    ],
)
def test_the_first_piece_says_what_was_split(tmp_path, source, kind):
    (tmp_path / "big.h").write_text(source)
    chunks = MultiLanguageChunker(root_path=str(tmp_path)).chunk_file(
        str(tmp_path / "big.h")
    )
    parts = [c.split_part for c in chunks if c.chunk_type == "split_block"]

    assert parts == [kind] + ["rest"] * (len(parts) - 1)
    assert len(parts) > 1


@pytest.mark.parametrize(
    ("source", "kind"),
    [
        ("template <class T>\nT* run(T v) { return &v; }\n", "function"),
        ("template <class T>\nconst T& run(const T& v);\n", "function"),
        (
            "struct S {\n    template <class T>\n    T run(T v) { return v; }\n};\n",
            "method",
        ),
        ("template <class T>\nusing run = T*;\n", None),
        ("template <class T>\nconstexpr bool run = sizeof(T) < 8;\n", None),
        ("template <class T>\nint Foo<T>::run = 0;\n", None),
        ("template <class T>\nFoo(T) -> Foo<T>;\n", None),
        ("template <class T>\nauto run(T v) -> int;\n", "function"),
    ],
    ids=[
        "function",
        "prototype",
        "method",
        "alias",
        "variable",
        "static-member",
        "deduction-guide",
        "trailing-return-type",
    ],
)
def test_a_template_says_if_it_is_a_function(tmp_path, source, kind):
    (tmp_path / "a.h").write_text(source)
    chunks = MultiLanguageChunker(root_path=str(tmp_path)).chunk_file(
        str(tmp_path / "a.h")
    )

    assert [c.split_part for c in chunks if c.chunk_type == "template"] == [kind]


@pytest.mark.parametrize(
    ("source", "name", "has_body"),
    [
        ("template <>\nint grow<int>(int s) { return s; }\n", "grow<int>", True),
        ("template <>\nint* grow<int*>(int* s);\n", "grow<int*>", False),
        (
            "template <class T>\ntemplate <class U>\nvoid Foo<T>::set(U u) { use(u); }\n",
            "Foo<T>::set",
            True,
        ),
        (
            "template <>\ntemplate <>\nvoid Foo<int>::set<char>(char u);\n",
            "Foo<int>::set<char>",
            False,
        ),
    ],
    ids=["specialization", "its-prototype", "member-template", "its-specialization"],
)
def test_a_template_function_has_its_name(tmp_path, source, name, has_body):
    (tmp_path / "a.h").write_text(source)
    (chunk,) = MultiLanguageChunker(root_path=str(tmp_path)).chunk_file(
        str(tmp_path / "a.h")
    )

    assert (chunk.name, chunk.has_body, chunk.split_part) == (
        name,
        has_body,
        "function",
    )
    assert [c.callee_name for c in chunk.calls or []] == ["use"] * ("use(" in source)


@pytest.mark.parametrize(
    "source",
    [
        "// Doc.\ntemplate <class T>\ntemplate <class U>\nstruct Foo<T>::Bar {\n    void run() { use(); }\n};\n",
        "// Doc.\ntemplate <class T>\nstruct Bar {\n    void run() { use(); }\n} /* Bar */;\n",
        "// Doc.\ntemplate <class T>\nstruct Bar {\n    void run() { use(); }\n    Bar(int) -> Bar<int>;\n};\n",
    ],
    ids=["two-template-lines", "comment-before-semicolon", "deduction-guide-inside"],
)
def test_a_templated_class_is_a_class(tmp_path, source):
    (tmp_path / "a.h").write_text(source)
    chunks = MultiLanguageChunker(root_path=str(tmp_path)).chunk_file(
        str(tmp_path / "a.h")
    )

    kinds = [c.chunk_type for c in chunks if c.chunk_type != "module_preamble"]
    assert kinds == ["struct", "method"]
    assert "Doc." in chunks[0].docstring
