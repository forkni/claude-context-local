"""Language and file type registry for code chunking.

Centralizes supported extensions, ignored directories, node type mappings,
and per-language grammar specs used across the chunking and indexing subsystems.
"""

from __future__ import annotations

import importlib
import os
import warnings
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal


WarningAction = Literal["default", "error", "ignore", "always", "module", "once"]


# Extension → tree-sitter grammar name.  Single source of truth for both
# SUPPORTED_EXTENSIONS (used by the file-walker) and LANGUAGE_MAP (used by
# TreeSitterChunker to select the grammar).  Add a new language here only.
EXT_TO_LANGUAGE: dict[str, str] = {
    ".py": "python",
    ".js": "javascript",
    ".ts": "typescript",
    ".tsx": "tsx",
    ".go": "go",
    ".rs": "rust",
    ".c": "c",
    ".cpp": "cpp",
    ".cc": "cpp",
    ".cxx": "cpp",
    ".c++": "cpp",
    ".h": "cpp",
    ".hpp": "cpp",
    ".hh": "cpp",
    ".hxx": "cpp",
    ".inl": "cpp",
    ".ipp": "cpp",
    ".tpp": "cpp",
    ".cu": "cpp",
    ".cuh": "cpp",
    ".cs": "csharp",
    ".glsl": "glsl",
    ".frag": "glsl",
    ".vert": "glsl",
    ".comp": "glsl",
    ".geom": "glsl",
    ".tesc": "glsl",
    ".tese": "glsl",
    ".glslinc": "glsl",
    # Pseudo-language, no tree-sitter grammar (ADR-0062). Registering it here
    # unconditionally is harmless on its own -- it's just a declarative
    # mapping; the actual feature is gated behind td_network_indexing_enabled()
    # at the two consumption points that decide whether a file gets chunked
    # (MultiLanguageChunker.is_supported, tree_sitter.get_supported_extensions).
    # A compound (multi-dot) key: Path(...).suffix alone can't see it, hence
    # extension_key() below.
    ".tdgraph.json": "td_network",
    # WGSL shaders (ADR-0093): pseudo-language, one whole-file chunk per file,
    # gated by wgsl_whole_file_enabled() at the same consumption points.
    ".wgsl": "wgsl",
    # TouchDesigner Python DAT mirror (e.g. "hubApi__Text__HubApi__td.txt"):
    # plain Python saved with a .txt suffix. Compound key, resolved by
    # extension_key() below; always on, not behind the ADR-0062 gate.
    "__td.txt": "python",
}

# Supported file extensions for code chunking — derived from EXT_TO_LANGUAGE.
SUPPORTED_EXTENSIONS: set[str] = set(EXT_TO_LANGUAGE.keys())

# Compound (multi-dot) extensions that a plain Path(path).suffix lookup
# cannot see -- Path("Test_network.tdgraph.json").suffix is ".json", not
# ".tdgraph.json". extension_key() is the single place that checks for these
# before falling back to Path.suffix, so every .suffix-based call site in
# the codebase can be pointed at one function instead of reimplementing the
# compound-suffix check itself. Keys are lowercase filename suffixes matched
# with endswith (the longest match wins); a key need not start with a dot.
COMPOUND_EXTENSIONS: dict[str, str] = {
    ".tdgraph.json": "td_network",
    "__td.txt": "python",
}

# Languages registered in EXT_TO_LANGUAGE that have no tree-sitter grammar
# and are never looked up in LANGUAGE_SPECS/LANGUAGE_MAP.
# chunking/tree_sitter.py's get_supported_extensions() must union these in
# explicitly (its AVAILABLE_LANGUAGES filter would otherwise silently drop
# them), and MultiLanguageChunker.chunk_file() routes them to a dedicated
# chunker instead of TreeSitterChunker.
PSEUDO_LANGUAGES: frozenset[str] = frozenset({"td_network", "wgsl"})

# Language groups (CONTEXT.md "Language group"): languages whose code can call
# each other directly. A language not listed here is a group of its own.
_LANGUAGE_GROUPS: dict[str, str] = {
    "c": "c_family",
    "cpp": "c_family",
    "javascript": "js_ts",
    "typescript": "js_ts",
    "tsx": "js_ts",
}


def language_group(language: str | None) -> str:
    """Return the language group of *language* (itself when not grouped)."""
    lang = language or ""
    return _LANGUAGE_GROUPS.get(lang, lang)


def can_call(caller_language: str | None, callee_language: str | None) -> bool:
    """Whether code in one language can call code in the other directly.

    True when a language is unknown: that is no proof against a call.
    """
    caller, callee = language_group(caller_language), language_group(callee_language)
    return not caller or not callee or caller == callee


# Pseudo-language extensions that are plain suffixes (unlike the compound
# keys above), so get_supported_extensions() adds them by name.
WGSL_EXTENSION = ".wgsl"


def extension_key(path: str) -> str:
    """Return the extension key used for language/registry lookups.

    Prefers the longest matching entry in COMPOUND_EXTENSIONS (checked
    against the lowercased path) over Path(path).suffix.lower(), so a file
    like "Test_network.tdgraph.json" resolves to ".tdgraph.json" rather than
    the plain ".json" that Path.suffix would report. Use this instead of
    Path(path).suffix.lower() at any site that needs to recognize a
    compound extension.
    """
    lowered = path.lower()
    best_match = ""
    for compound_ext in COMPOUND_EXTENSIONS:
        if lowered.endswith(compound_ext) and len(compound_ext) > len(best_match):
            best_match = compound_ext
    if best_match:
        return best_match
    # Same result as Path(path).suffix.lower() without building a Path (a hot
    # path: one call per file in every Merkle scan). splitext keeps a bare
    # trailing "." ("name." -> "."), where Path.suffix gives "".
    suffix = os.path.splitext(lowered.rstrip("/\\"))[1]
    return "" if suffix == "." else suffix


def is_td_network_file(path: str) -> bool:
    """True if `path` is a TouchDesigner network snapshot (.tdgraph.json)."""
    return extension_key(path) == ".tdgraph.json"


def td_network_indexing_enabled() -> bool:
    """Master gate for TD network (.tdgraph.json) indexing (ADR-0062).

    Every consumption point that decides whether .tdgraph.json is a
    recognized, chunkable extension -- MultiLanguageChunker.is_supported()
    and chunking.tree_sitter.get_supported_extensions() -- calls this single
    helper rather than reading ChunkingConfig.enable_td_network_indexing
    directly, so there is exactly one place that decides whether the
    feature is active.

    Mirrors the lazy-import pattern in
    MultiLanguageChunker._max_file_size_bytes() (avoids a chunking <->
    search.config import cycle), except the safe default here is False
    (feature off) in both the disabled and config-unavailable cases, since
    this is a feature gate, not a numeric cap.
    """
    from search.config import get_chunking_config

    chunking_config = get_chunking_config()
    return (
        bool(chunking_config.enable_td_network_indexing) if chunking_config else False
    )


def is_wgsl_file(path: str) -> bool:
    """True if `path` is a WGSL shader (.wgsl)."""
    return extension_key(path) == WGSL_EXTENSION


def wgsl_whole_file_enabled() -> bool:
    """Gate for WGSL whole-file chunks (ADR-0093).

    Same contract as td_network_indexing_enabled(): every site that decides
    whether .wgsl is a chunkable extension calls this helper instead of
    reading ChunkingConfig.enable_wgsl_whole_file. The feature is on by
    default, so a missing config means on.
    """
    from search.config import get_chunking_config

    chunking_config = get_chunking_config()
    return bool(chunking_config.enable_wgsl_whole_file) if chunking_config else True


# Common large/build/tooling directories to skip during traversal
DEFAULT_IGNORED_DIRS: set[str] = {
    "__pycache__",
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "env",
    ".env",
    ".direnv",
    "site-packages",  # Python package installations
    "node_modules",
    ".pnpm-store",
    ".yarn",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".pytype",
    ".ipynb_checkpoints",
    "build",
    "dist",
    "out",
    "public",
    ".next",
    ".nuxt",
    ".svelte-kit",
    ".angular",
    ".astro",
    ".vite",
    "logs",
    ".cache",
    ".parcel-cache",
    ".turbo",
    "coverage",
    ".coverage",
    ".nyc_output",
    ".gradle",
    ".idea",
    ".vscode",
    ".claude",
    ".docusaurus",
    ".vercel",
    ".serverless",
    ".terraform",
    ".mvn",
    ".tox",
    "target",
    "bin",
    "obj",
    # Scratch/temp dirs — not build output, but shouldn't be indexed either
    "tmp",
    "temp",
    ".uv-cache",  # repo-local uv package cache (see install-windows.cmd)
    # Vendored/third-party C/C++ dependency trees (Workstream B1). "external"
    # deliberately excluded — plausible first-party directory name; a project
    # that vendors under external/ can still exclude it explicitly.
    "third_party",
    "thirdparty",
    "third-party",
    "3rdparty",
    "vendor",
    "vendored",
    "extern",
    "deps",
    "_deps",  # CMake FetchContent default download/build dir
    "subprojects",  # Meson
    "submodules",
    # USD schema codegen: Jinja templates saved as .cpp/.h that no C++ parser
    # reads (ADR-0087). Not a dependency tree -- deliberately absent from
    # DEPENDENCY_TREE_DIRS, so include_dirs naming it narrows.
    "codegenTemplates",
}


# Strict subset of DEFAULT_IGNORED_DIRS naming dependency/package-manager
# trees specifically (as opposed to build output, caches, or scratch dirs).
# search/filters.py uses this to classify an include_dirs pattern as
# "additive" — re-admitting a slice of a dependency tree on top of the
# normal root-down scope — versus "narrowing" — restricting the whole
# indexed scope to just the named paths. Deliberately excludes "build",
# "dist", "out", "public", "target", "bin", "obj": those are plausible
# real source-directory names, and misclassifying them as additive would
# make it impossible to narrow into one.
DEPENDENCY_TREE_DIRS: set[str] = {
    "site-packages",
    "node_modules",
    "venv",
    ".venv",
    "env",
    ".env",
    ".direnv",
    ".yarn",
    ".pnpm-store",
    ".gradle",
    ".mvn",
    ".tox",
    ".uv-cache",
    # Vendored/third-party C/C++ dependency trees (Workstream B1) — same
    # names as DEFAULT_IGNORED_DIRS above, so include_dirs=["third_party/foo"]
    # is additive (ADR-0036) rather than narrowing.
    "third_party",
    "thirdparty",
    "third-party",
    "3rdparty",
    "vendor",
    "vendored",
    "extern",
    "deps",
    "_deps",
    "subprojects",
    "submodules",
}
assert DEPENDENCY_TREE_DIRS <= DEFAULT_IGNORED_DIRS, (
    "DEPENDENCY_TREE_DIRS must stay a strict subset of DEFAULT_IGNORED_DIRS"
)


# Node type to chunk type mapping (tree-sitter → CodeChunk)
NODE_TYPE_MAP: dict[str, str] = {
    "function_declaration": "function",
    "function_definition": "function",
    "arrow_function": "function",
    "function": "function",
    "function_item": "function",  # Rust
    "method_declaration": "method",  # Go, Java
    "method_definition": "method",
    "class_declaration": "class",
    "class_definition": "class",
    "class_specifier": "class",  # C++
    "interface_declaration": "interface",
    "type_alias_declaration": "type",
    "type_declaration": "type",  # Go
    "enum_declaration": "enum",
    "enum_specifier": "enum",  # C
    "enum_item": "enum",  # Rust
    "struct_declaration": "struct",  # C#
    "struct_specifier": "struct",  # C/C++
    "struct_item": "struct",  # Rust
    "union_specifier": "union",  # C/C++
    "namespace_definition": "namespace",  # C++
    "namespace_declaration": "namespace",  # C#
    "impl_item": "impl",  # Rust
    "trait_item": "trait",  # Rust
    "mod_item": "module",  # Rust
    "macro_definition": "macro",  # Rust
    "constructor_declaration": "constructor",  # Java/C#
    "destructor_declaration": "destructor",  # C#
    "property_declaration": "property",  # C#
    "event_declaration": "event",  # C#
    "template_declaration": "template",  # C++
    "concept_definition": "concept",  # C++
    "annotation_type_declaration": "annotation",  # Java
    "script_element": "script",  # Svelte
    "style_element": "style",  # Svelte
    "preproc_def": "macro",  # GLSL/C #define
    "preproc_function_def": "macro",  # GLSL/C function-like #define
    "preproc_include": "include",  # GLSL/C #include
    "preproc_ifdef": "preproc_conditional",  # GLSL/C #ifdef and #ifndef
}


# Per-language overrides consulted *before* NODE_TYPE_MAP by
# MultiLanguageChunker._map_node_type. Needed because a handful of tree-sitter
# node types map to a different chunk kind depending on which language's
# grammar produced them — e.g. GLSL also chunks a bare "declaration" node
# (LANGUAGE_SPECS["glsl"].splittable_node_types above) but that occurrence
# must NOT be remapped to "function" the way C++'s is. Keeping this
# language-scoped (rather than widening NODE_TYPE_MAP itself) is what keeps
# the GLSL parity snapshot byte-identical.
LANGUAGE_NODE_TYPE_OVERRIDES: dict[str, dict[str, str]] = {
    "cpp": {
        # Both are in-class function-shaped declarations once
        # CppChunker.should_chunk_node has narrowed them (data members never
        # reach here): field_declaration = `int m();` / `virtual void f() = 0;`,
        # declaration = `Foo();` / `~Foo();` constructor/destructor decls.
        "field_declaration": "function",
        "declaration": "function",
        "alias_declaration": "type",  # `using X = Y;`
    },
    # `fn open(&self);` in a trait
    "rust": {"function_signature_item": "function"},
}


# ---------------------------------------------------------------------------
# Per-language grammar spec table (P4 architecture deepening)
# ---------------------------------------------------------------------------
# Single source of truth for the two pieces of "config wearing a class
# costume" that were duplicated across 9 near-identical leaf chunkers:
#
#   _load_language()           — which grammar module to import
#   _get_splittable_node_types() — which node types to chunk
#
# Adding a new language now requires only one entry here (plus the LANGUAGE_MAP
# factory lambda in tree_sitter.py).
#
# Two special-case hooks are available for the minority of languages that
# need non-trivial grammar loading:
#   grammar_loader   — fully custom callable returning a tree_sitter.Language
#                      (used by TypeScriptChunker for use_tsx branching)
#   load_warning_filter — suppress a specific warning during Language() init
#                         (used by GLSLChunker)
# ---------------------------------------------------------------------------


@dataclass
class LanguageSpec:
    """Specification for a single tree-sitter language binding.

    Attributes:
        grammar_module: dotted module name that provides the grammar, e.g.
            ``"tree_sitter_rust"``.  The module must expose a zero-arg
            ``language()`` callable that returns the C binding pointer.
        splittable_node_types: Set of tree-sitter node type strings whose
            top-level occurrences should each become a separate chunk.
        grammar_loader: Optional override callable that accepts no arguments
            and returns a ``tree_sitter.Language`` object.  Provide this for
            languages that require special loading logic (e.g. TypeScript's
            dual ``language_typescript()``/``language_tsx()`` entry points).
            When set, ``grammar_module`` is still used for ``AVAILABLE_LANGUAGES``
            population but the per-instance ``_load_language`` calls this instead.
        load_warning_filter: Optional ``(action, message_pattern)`` tuple passed
            to ``warnings.filterwarnings`` during ``Language()`` construction.
            Used by GLSL to silence a deprecation warning from the C extension.
        install_hint: Human-readable ``pip install`` hint embedded in the
            ValueError raised when the grammar package is missing.
    """

    grammar_module: str
    splittable_node_types: set[str] = field(default_factory=set)
    grammar_loader: Callable[[], object] | None = None
    load_warning_filter: tuple[WarningAction, str] | None = None
    install_hint: str = ""

    def load_grammar(self) -> object:
        """Import the grammar module and return a ``tree_sitter.Language``.

        Returns:
            A ``tree_sitter.Language`` object.

        Raises:
            ValueError: If the grammar package is not installed.
        """
        from tree_sitter import Language  # local import — avoid top-level dep

        if self.grammar_loader is not None:
            return self.grammar_loader()

        try:
            mod = importlib.import_module(self.grammar_module)
        except ImportError as err:
            hint = (
                self.install_hint
                or f"pip install {self.grammar_module.replace('_', '-')}"
            )
            raise ValueError(
                f"{self.grammar_module} not installed. Install with: {hint}"
            ) from err

        if self.load_warning_filter is not None:
            action, pattern = self.load_warning_filter
            with warnings.catch_warnings():
                warnings.filterwarnings(action, message=pattern)
                return Language(mod.language())

        return Language(mod.language())


def _ts_loader() -> object:
    """Load tree-sitter-typescript (typescript grammar, not tsx)."""
    import tree_sitter_typescript as tstypescript  # noqa: PLC0415
    from tree_sitter import Language

    return Language(tstypescript.language_typescript())


def _tsx_loader() -> object:
    """Load tree-sitter-typescript (tsx grammar)."""
    import tree_sitter_typescript as tstypescript  # noqa: PLC0415
    from tree_sitter import Language

    return Language(tstypescript.language_tsx())


# Map language_name (as used in LanguageChunker.language_name) → LanguageSpec.
# This must stay in sync with EXT_TO_LANGUAGE — every value in EXT_TO_LANGUAGE
# should have a corresponding entry here (except tsx which shares the package).
LANGUAGE_SPECS: dict[str, LanguageSpec] = {
    "python": LanguageSpec(
        grammar_module="tree_sitter_python",
        splittable_node_types={
            "function_definition",
            "class_definition",
            "decorated_definition",
        },
        install_hint="pip install tree-sitter-python",
    ),
    "javascript": LanguageSpec(
        grammar_module="tree_sitter_javascript",
        splittable_node_types={
            "function_declaration",
            "function_expression",
            "arrow_function",
            "class_declaration",
            "method_definition",
            "generator_function",
            "generator_function_declaration",
        },
        install_hint="pip install tree-sitter-javascript",
    ),
    "typescript": LanguageSpec(
        grammar_module="tree_sitter_typescript",
        splittable_node_types={
            "function_declaration",
            "function_expression",
            "arrow_function",
            "class_declaration",
            "method_definition",
            "generator_function",
            "generator_function_declaration",
            "interface_declaration",
            "type_alias_declaration",
            "enum_declaration",
        },
        grammar_loader=_ts_loader,
        install_hint="pip install tree-sitter-typescript",
    ),
    "tsx": LanguageSpec(
        grammar_module="tree_sitter_typescript",
        splittable_node_types={
            "function_declaration",
            "function_expression",
            "arrow_function",
            "class_declaration",
            "method_definition",
            "generator_function",
            "generator_function_declaration",
            "interface_declaration",
            "type_alias_declaration",
            "enum_declaration",
        },
        grammar_loader=_tsx_loader,
        install_hint="pip install tree-sitter-typescript",
    ),
    "go": LanguageSpec(
        grammar_module="tree_sitter_go",
        splittable_node_types={
            "function_declaration",
            "method_declaration",
            "type_declaration",
        },
        install_hint="pip install tree-sitter-go",
    ),
    "rust": LanguageSpec(
        grammar_module="tree_sitter_rust",
        splittable_node_types={
            "function_item",
            "impl_item",
            "struct_item",
            "enum_item",
            "trait_item",
            "mod_item",
            "macro_definition",
            "function_signature_item",  # only in a trait, see RustChunker
        },
        install_hint="pip install tree-sitter-rust",
    ),
    "c": LanguageSpec(
        grammar_module="tree_sitter_c",
        splittable_node_types={
            "function_definition",
            "struct_specifier",
            "union_specifier",
            "enum_specifier",
            "type_definition",
            # Call-graph parity step 5 (imports relationship): `#include`
            # lines get their own dedicated "include" chunk, mirroring
            # GLSL's `preproc_include` entry below, instead of producing no
            # chunk at all as they did previously.
            "preproc_include",
            # Multi-line macros only (ADR-0087): _CFamilyChunker.should_chunk_node
            # leaves one-line `#define`s to the preamble chunks.
            "preproc_def",
            "preproc_function_def",
        },
        install_hint="pip install tree-sitter-c",
    ),
    "cpp": LanguageSpec(
        grammar_module="tree_sitter_cpp",
        splittable_node_types={
            "function_definition",
            "class_specifier",
            "struct_specifier",
            "union_specifier",
            "enum_specifier",
            "namespace_definition",
            "template_declaration",
            "concept_definition",
            # Header-only declarations (v0.24 header parity): in-class method
            # declarations (`int m();`), constructor/destructor declarations
            # (`Foo(); ~Foo();`), and `using X = Y;` type aliases. Narrowed to
            # function-shaped declarators by CppChunker.should_chunk_node —
            # data members (`int x;`) never reach this set.
            "field_declaration",
            "declaration",
            "alias_declaration",
            # Call-graph parity step 5 (imports relationship): `#include`
            # lines get their own dedicated "include" chunk, mirroring
            # GLSL's `preproc_include` entry below, instead of producing no
            # chunk at all as they did previously.
            "preproc_include",
            # Multi-line macros only (ADR-0087): _CFamilyChunker.should_chunk_node
            # leaves one-line `#define`s to the preamble chunks.
            "preproc_def",
            "preproc_function_def",
        },
        install_hint="pip install tree-sitter-cpp",
    ),
    "csharp": LanguageSpec(
        grammar_module="tree_sitter_c_sharp",
        splittable_node_types={
            "method_declaration",
            "constructor_declaration",
            "destructor_declaration",
            "class_declaration",
            "struct_declaration",
            "interface_declaration",
            "enum_declaration",
            "namespace_declaration",
            "property_declaration",
            "event_declaration",
        },
        install_hint="pip install tree-sitter-c-sharp",
    ),
    "glsl": LanguageSpec(
        grammar_module="tree_sitter_glsl",
        splittable_node_types={
            "function_definition",
            "struct_specifier",
            "union_specifier",
            "enum_specifier",
            "type_definition",
            "declaration",
            "preproc_def",
            "preproc_function_def",
            "preproc_include",
            "preproc_ifdef",
            "preproc_if",
            "preproc_call",
            "preproc_extension",
        },
        load_warning_filter=("ignore", "int argument support is deprecated"),
        install_hint="pip install tree-sitter-glsl",
    ),
}
