"""Single owner of the code-graph NetworkX encoding.

Defines the attribute key names used on nodes and edges of the
``CodeGraphStorage`` MultiDiGraph, plus the canonical forward→reverse
relationship-type mapping and the default edge-type traversal weights.

Design rules
------------
* Pure literals only — **no imports** — so any layer (``graph/``,
  ``search/``, ``mcp_server/``) may import this module without creating
  a circular dependency.
* All attribute-key constants are plain strings whose values match the
  literal strings currently written into the graph at index time.  Changing
  a constant here changes the *name* of the attribute — only do that if you
  also update every reader and re-index.

Reverse-relation names
----------------------
``REVERSE_RELATIONS`` maps every forward ``RelationshipType`` value to the
human-readable label used for incoming edges in query results.  The mapping
must stay complete — the test in ``tests/unit/graph/test_schema.py`` asserts
that every enum value is present, so adding a new ``RelationshipType`` will
fail CI until a corresponding entry is added here.
"""

from collections.abc import Mapping
from typing import Any


# NOTE: REVERSE_RELATIONS currently has 30 entries (21 core + 9 TouchDesigner
# network types: 8 added by ADR-0062 Part C, plus "clones" added by ADR-0072).
# Adding another RelationshipType member bumps this count again -- see
# TestReverseRelationsCompleteness in tests/unit/graph/test_schema.py.

# ---------------------------------------------------------------------------
# Node attribute keys
# ---------------------------------------------------------------------------

NODE_ATTR_NAME: str = "name"  # symbol name (e.g. "MyClass", "my_func")
NODE_ATTR_TYPE: str = "type"  # chunk kind ("function", "class", "symbol_name", …)
NODE_ATTR_FILE: str = "file"  # file path (may be absolute; prefer chunk_id prefix)
NODE_ATTR_LANGUAGE: str = "language"  # language tag (e.g. "python")
NODE_ATTR_HAS_BODY: str = "has_body"  # C/C++ functions; absent when unknown
NODE_ATTR_SPLIT_PART: str = "split_part"  # split functions, C++ function templates
NODE_ATTR_IS_TARGET_NAME: str = "is_target_name"  # True on placeholder symbol nodes
NODE_ATTR_IS_CALL_TARGET: str = "is_call_target"  # True on unresolved call-target nodes

# Special value of NODE_ATTR_TYPE for placeholder nodes (unresolved call/symbol targets).
# Used by callee queries to filter real chunk nodes from phantoms.
NODE_TYPE_SYMBOL_NAME: str = "symbol_name"

# ---------------------------------------------------------------------------
# Edge attribute keys
# ---------------------------------------------------------------------------

EDGE_ATTR_TYPE: str = "type"  # relationship kind ("calls", "inherits", …)
EDGE_ATTR_LINE: str = "line"  # call-site / definition line number (int)
EDGE_ATTR_CONFIDENCE: str = (
    "confidence"  # resolver confidence ("exact"/"ambiguous"/float)
)
EDGE_ATTR_IS_METHOD: str = "is_method"  # True when the call is a method call
EDGE_ATTR_IS_RESOLVED: str = (
    "is_resolved"  # True when target was resolved to a chunk_id
)
EDGE_ATTR_REFUSED: str = (
    "refused"  # True on a bare-name call edge: its calls mean no chunk of that name
)
EDGE_ATTR_WEIGHT: str = (
    "weight"  # edge weight used in the benchmark's collapsed call-graph analysis
)

# ---------------------------------------------------------------------------
# Forward → reverse relationship-name mapping
# ---------------------------------------------------------------------------

#: Maps each forward ``RelationshipType`` value to its reverse label.
#: Used to name incoming edges in ``get_neighbors``/``find_connections`` results.
#: Keep in sync with ``RelationshipType`` in
#: ``chunking/relationships/relationship_types.py``.
REVERSE_RELATIONS: dict[str, str] = {
    "calls": "called_by",
    "inherits": "inherited_by",
    "uses_type": "used_as_type_by",
    "imports": "imported_by",
    "decorates": "decorated_by",
    "raises": "raised_by",
    "catches": "caught_by",
    "instantiates": "instantiated_by",
    "implements": "implemented_by",
    "overrides": "overridden_by",
    "assigns_to": "assigned_by",
    "reads_from": "read_by",
    "defines_constant": "constant_defined_by",
    "defines_enum_member": "enum_member_defined_by",
    "defines_class_attr": "class_attr_defined_by",
    "defines_field": "field_defined_by",
    "uses_constant": "constant_used_by",
    "uses_default": "default_used_by",
    "uses_global": "global_used_by",
    "asserts_type": "type_asserted_by",
    "uses_context_manager": "context_manager_used_by",
    # TouchDesigner network relationships (ADR-0062, Part C)
    "wires_to": "wired_by",
    "docked_to": "docked_by",
    "contains": "contained_by",
    "references_op": "referenced_by",
    "binds_to": "bound_by",
    "exports_to": "exported_by",
    "scripted_by": "scripts",
    # Symmetric relation: reverse of "shares_tag" is itself, not "shares_tag_by"
    # -- there is no forward/reverse asymmetry to a tag two operators both carry.
    "shares_tag": "shares_tag",
    # Clone COMP -> Clone Master (ADR-0072).
    "clones": "cloned_by",
}


# Edge-type weights for weighted BFS (SOG paper: data flow > control flow > effect flow)
# Higher weight = higher priority in graph traversal
DEFAULT_EDGE_WEIGHTS: dict[str, float] = {
    "calls": 1.0,  # Most important for code understanding
    "inherits": 0.9,  # Critical for class hierarchies
    "implements": 0.9,  # Critical for interface patterns
    "overrides": 0.85,  # Important for polymorphism
    "uses_type": 0.7,  # Type usage
    "instantiates": 0.7,  # Object creation
    "decorates": 0.5,  # Moderate signal
    "raises": 0.4,  # Exception patterns
    "catches": 0.4,  # Exception patterns
    "imports": 0.3,  # Low signal - most code imports many things
    "assigns_to": 0.5,  # Assignment tracking
    "reads_from": 0.5,  # Read tracking
    "defines_constant": 0.4,  # Constant definitions
    "defines_enum_member": 0.4,  # Enum members
    "defines_class_attr": 0.5,  # Class attributes
    "defines_field": 0.5,  # Dataclass fields
    "uses_constant": 0.4,  # Constant usage
    "uses_default": 0.3,  # Default parameter values
    "uses_global": 0.3,  # Global references
    "asserts_type": 0.4,  # Type assertions
    "uses_context_manager": 0.4,  # Context manager usage
    # TouchDesigner network edges (ADR-0062). Data flow first: a wire or a
    # parent/child link is the TD equivalent of a call; a docked or scripting
    # DAT is the operator's code; parameter references are weaker signals; a
    # shared tag is a grouping hint only.
    "wires_to": 0.9,
    "contains": 0.9,
    "docked_to": 0.8,
    "scripted_by": 0.8,
    "references_op": 0.7,
    "binds_to": 0.7,
    "exports_to": 0.7,
    "shares_tag": 0.3,
    "clones": 0.8,  # A clone master is the operator's definition -- same tier
    # as docked_to/scripted_by, above the 0.7 parameter-reference tier.
}


def is_python_method(chunk_id: str, attrs: Mapping[str, Any]) -> bool:
    """True when the node is a method or a property of a Python class.

    ``close()`` never calls one: only ``obj.close()`` does.
    """
    if attrs.get(NODE_ATTR_LANGUAGE) != "python":
        return False
    kind = attrs.get(NODE_ATTR_SPLIT_PART) or attrs.get(NODE_ATTR_TYPE)
    if kind == "decorated_definition":
        return "." in chunk_id.split(":")[-1]
    return kind == "method"


def is_phantom_node(node_data: Mapping[str, Any]) -> bool:
    """True for placeholder symbol nodes (unresolved call/symbol targets).

    Single source of truth for the phantom-node predicate. Previously
    duplicated across ``graph/graph_queries.py``, ``graph/graph_storage.py``,
    and ``scripts/benchmark/graph_phantom_preflight.py`` with a "kept in sync
    deliberately" comment and no test enforcing agreement -- see ADR-0055.
    All four call sites should import this instead of reimplementing it.

    Args:
        node_data: Node attribute dictionary from the NetworkX graph.

    Returns:
        True if the node is a placeholder created at ``add_call_edge`` or
        ``add_relationship_edge`` for an unresolved target, not a real chunk.
    """
    return bool(
        node_data.get(NODE_ATTR_TYPE) == NODE_TYPE_SYMBOL_NAME
        or node_data.get(NODE_ATTR_IS_TARGET_NAME)
    )


def edge_relation_type(edge_data: Mapping[str, Any]) -> "str | None":
    """Single reader of an edge's relation type, tolerating both key spellings.

    On-disk edges may carry the type under ``"relationship_type"`` (the canonical
    key written at index time) or ``"type"`` (the legacy key used before the schema
    was unified).  Always call this function instead of inlining the dual-get.

    Args:
        edge_data: Edge attribute dictionary from the NetworkX graph.

    Returns:
        The relation-type string (e.g. ``"calls"``), or ``None`` when neither
        key is present or both resolve to a falsy value.
    """
    return edge_data.get("relationship_type") or edge_data.get("type") or None


def get_reverse_relation(rel_type: str) -> str:
    """Return the incoming-edge label for a forward relationship type.

    Args:
        rel_type: Forward relationship type string (e.g. ``"calls"``).

    Returns:
        The reverse label (e.g. ``"called_by"``), or ``f"{rel_type}_by"``
        as a fallback for types not yet in ``REVERSE_RELATIONS``.
    """
    return REVERSE_RELATIONS.get(rel_type, f"{rel_type}_by")
