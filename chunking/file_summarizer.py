"""Generate synthetic file-level module summary chunks."""

from collections import defaultdict
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from utils.path_utils import normalize_path


if TYPE_CHECKING:
    from chunking.python_ast_chunker import CodeChunk


class SymbolSummary(NamedTuple):
    classes: list[str]
    functions: list[str]
    methods: list[str]
    all_imports: list[str]
    docstring_lines: list[str]


def generate_file_summaries(chunks: list["CodeChunk"]) -> list["CodeChunk"]:
    """Create one module-summary CodeChunk per file that has 2+ real chunks.

    Args:
        chunks: All CodeChunks from the indexing pass

    Returns:
        List of synthetic module CodeChunks (one per qualifying file)
    """
    # Group chunks by file
    by_file: dict[str, list[CodeChunk]] = defaultdict(list)
    for chunk in chunks:
        by_file[chunk.relative_path].append(chunk)

    summaries = []
    for rel_path, file_chunks in by_file.items():
        if len(file_chunks) < 2:
            continue  # Skip single-chunk files (the chunk IS the file)
        summaries.append(_build_file_summary(rel_path, file_chunks))

    return summaries


def collect_symbol_summary(
    chunks: list["CodeChunk"],
) -> SymbolSummary:
    """Collect symbol metadata from a list of chunks.

    Returns:
        SymbolSummary(classes, functions, methods, all_imports, docstring_lines)
    """
    classes: list[str] = []
    functions: list[str] = []
    methods: list[str] = []
    all_imports: list[str] = []
    docstring_lines: list[str] = []

    for chunk in chunks:
        # The first piece of a split C/C++ or Rust function stands for it.
        kind = chunk.split_part or chunk.chunk_type
        if kind == "class":
            classes.append(chunk.name or "?")
            if chunk.docstring:
                first_line = chunk.docstring.strip().split("\n")[0][:120]
                docstring_lines.append(f"# - {chunk.name}: {first_line}")
        elif kind == "function":
            functions.append(chunk.name or "?")
        elif kind in ("method", "decorated_definition"):
            qualified = (
                f"{chunk.parent_name}.{chunk.name}" if chunk.parent_name else chunk.name
            )
            methods.append(qualified or "?")

        if chunk.imports:
            all_imports.extend(chunk.imports[:5])  # Cap per-chunk imports

    return SymbolSummary(classes, functions, methods, all_imports, docstring_lines)


def _build_file_summary(rel_path: str, file_chunks: list["CodeChunk"]) -> "CodeChunk":
    """Build a synthetic module CodeChunk from a file's chunks."""
    from chunking.python_ast_chunker import CodeChunk

    module_name = Path(rel_path).stem
    folder_structure = list(Path(rel_path).parent.parts)

    summary = collect_symbol_summary(file_chunks)

    # Build summary text
    parts = [f"# {rel_path} | module {module_name}"]

    symbol_count = len(summary.classes) + len(summary.functions) + len(summary.methods)
    package = folder_structure[0] if folder_structure else "root"
    parts.append(f"# Module containing {symbol_count} symbols in the {package} package")

    if summary.classes:
        parts.append(f"# Classes: {', '.join(summary.classes[:10])}")
    if summary.functions:
        parts.append(f"# Functions: {', '.join(summary.functions[:10])}")
    if summary.methods:
        parts.append(f"# Key methods: {', '.join(summary.methods[:15])}")

    # Deduplicate imports, show top-level modules
    unique_imports = sorted(set(summary.all_imports))[:10]
    if unique_imports:
        parts.append(f"# Imports: {', '.join(unique_imports)}")

    if summary.docstring_lines:
        parts.extend(summary.docstring_lines[:5])

    content = "\n".join(parts)

    # Aggregate docstring for embedding
    agg_docstring = "; ".join(
        f"{c.name}: {c.docstring.strip().split(chr(10))[0][:80]}"
        for c in file_chunks
        if c.docstring and c.name
    )[:500]

    chunk_id = f"{normalize_path(rel_path)}:0-0:module:{module_name}"

    return CodeChunk(
        content=content,
        chunk_type="module",
        start_line=0,
        end_line=0,
        file_path=file_chunks[0].file_path,
        relative_path=rel_path,
        folder_structure=folder_structure,
        name=module_name,
        docstring=agg_docstring or None,
        language=file_chunks[0].language,
        chunk_id=chunk_id,
    )
