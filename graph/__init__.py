"""
Graph-based code analysis module.

This module provides call graph extraction, storage, and querying capabilities
for code understanding and structural analysis.

Current Features:
- Call graph extraction (Python, GLSL)
- NetworkX-based graph storage
- Graph persistence (JSON format)
- Graph queries (callers, callees, neighbors)

Planned Enhancements:
- Type information extraction
- Import dependency graphs
- PageRank-based ranking
- C++ support
"""

from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from chunking.relationships.call_graph_extractor import (
        CallEdge,
        CallGraphExtractor,
        CallGraphExtractorFactory,
        PythonCallGraphExtractor,
    )

    from .graph_queries import GraphQueryEngine
    from .graph_storage import CodeGraphStorage

# Loaded on first use (PEP 562): graph_queries and graph_storage import networkx
# (about 0.6 s), and light importers such as search.config only need
# graph.schema.
_CALL_GRAPH = "chunking.relationships.call_graph_extractor"
_LAZY = {
    "CallEdge": _CALL_GRAPH,
    "CallGraphExtractor": _CALL_GRAPH,
    "PythonCallGraphExtractor": _CALL_GRAPH,
    "CallGraphExtractorFactory": _CALL_GRAPH,
    "CodeGraphStorage": ".graph_storage",
    "GraphQueryEngine": ".graph_queries",
}


def __getattr__(name: str) -> object:
    """Import a member the first time it is read, then cache it."""
    module_name = _LAZY.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    value = getattr(importlib.import_module(module_name, __name__), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_LAZY))


__all__ = [
    "CallEdge",
    "CallGraphExtractor",
    "PythonCallGraphExtractor",
    "CallGraphExtractorFactory",
    "CodeGraphStorage",
    "GraphQueryEngine",
]

__version__ = "0.1.0"  # Python call graph extraction
