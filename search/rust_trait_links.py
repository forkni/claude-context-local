"""Links between a Rust trait and its implementations (ADR-0099).

``impl project::Service for Control`` names a trait by a path. This pass finds
the trait's chunk through the use paths (ADR-0091) and then

- moves the ``implements`` link of the ``impl`` from the bare name to that chunk;
- adds a ``calls`` link from each method of the trait to the method of the
  ``impl`` that implements it: a call through the trait can run it.

A trait of another crate, or one that the use paths do not find, gets no link: a
project trait that only shares the name is another trait.
"""

import logging
from collections import defaultdict
from collections.abc import Callable
from itertools import product
from typing import TYPE_CHECKING, Any

from chunking.relationships.relationship_types import RelationshipEdge, RelationshipType
from graph.schema import (
    EDGE_ATTR_CONFIDENCE,
    EDGE_ATTR_LINE,
    EDGE_ATTR_TYPE,
    NODE_ATTR_FILE,
    NODE_ATTR_LANGUAGE,
    NODE_ATTR_NAME,
    NODE_ATTR_SPLIT_PART,
    NODE_ATTR_TYPE,
    is_phantom_node,
)
from search.graph_view import GraphView


if TYPE_CHECKING:
    from graph.graph_storage import CodeGraphStorage, NodeChanges

logger = logging.getLogger(__name__)

#: ``resolver_source`` of the link from a trait method to an implementation.
TRAIT_IMPL_SOURCE = "trait_impl"

#: (file, line, trait path as written, trait name, traits by name) -> chunk id
FindTrait = Callable[[str, int, str, str, dict[str, list[str]]], str | None]


def trait_name(path: str) -> str:
    """The last name of a trait path: ``a::From<b::C>`` gives ``From``."""
    return path.partition("<")[0].rpartition("::")[2].strip()


def link_trait_impls(
    storage: "CodeGraphStorage", changes: "NodeChanges", find_trait: FindTrait
) -> int:
    """Link every new ``impl``, and every ``impl`` of a new trait.

    Returns:
        The number of ``impl`` blocks that were linked to a trait of the project.
    """
    view = GraphView(storage)
    traits: dict[str, list[str]] = defaultdict(list)
    for node_id, attrs in view.nodes_with_attrs():
        if (
            attrs.get(NODE_ATTR_TYPE) == "trait"
            and attrs.get(NODE_ATTR_LANGUAGE) == "rust"
            and not is_phantom_node(attrs)
        ):
            traits[attrs[NODE_ATTR_NAME]].append(node_id)
    # A method that only moved got its old link back; its impl can be another now.
    for chunk_id, (_, language, *_) in changes.added.items():
        if language == "rust":
            for edge in view.in_edges(chunk_id):
                if edge.attrs.get("resolver_source") == TRAIT_IMPL_SOURCE:
                    storage.remove_edge(edge.source, chunk_id, edge.key)
    if not traits:
        return 0

    new_traits = {name for name, ids in traits.items() if changes.added.keys() & ids}
    linked = tried = 0
    for edge in view.edges(RelationshipType.IMPLEMENTS.value):
        name = trait_name(edge.target)
        impl = view.node_attrs(edge.source)
        if (
            name not in traits
            or impl.get(NODE_ATTR_LANGUAGE) != "rust"
            or not is_phantom_node(view.node_attrs(edge.target))
            or not (edge.source in changes.added or name in new_traits)
        ):
            continue
        tried += 1
        trait = find_trait(
            impl[NODE_ATTR_FILE], edge.attrs[EDGE_ATTR_LINE], edge.target, name, traits
        )
        if trait is not None:
            _move_to_trait(storage, edge, trait)
            _link_methods(storage, view, trait, edge.source)
            linked += 1
    if tried:
        logger.info(
            "[RUST_TRAITS] linked=%d impl blocks to a project trait, "
            "not_linked=%d (another trait of that name, or several)",
            linked,
            tried - linked,
        )
    return linked


def _move_to_trait(storage: "CodeGraphStorage", edge: Any, trait: str) -> None:
    storage.remove_edge(edge.source, edge.target, edge.key)
    # `retargeted` and `original_target` give the link its bare name back when
    # the trait's file is indexed again (CodeGraphStorage.remove_file_nodes).
    kept = {
        key: value
        for key, value in edge.attrs.items()
        if key not in (EDGE_ATTR_TYPE, EDGE_ATTR_LINE, EDGE_ATTR_CONFIDENCE)
    }
    storage.add_relationship_edge(
        RelationshipEdge(
            source_id=edge.source,
            target_name=trait,
            relationship_type=RelationshipType.IMPLEMENTS,
            line_number=edge.attrs[EDGE_ATTR_LINE],
            confidence=edge.attrs.get(EDGE_ATTR_CONFIDENCE, 1.0),
            metadata={**kept, "retargeted": True, "original_target": edge.target},
        )
    )


def _link_methods(
    storage: "CodeGraphStorage", view: GraphView, trait: str, impl: str
) -> None:
    implementations = _methods(view, impl)
    for name, declarations in _methods(view, trait).items():
        for declaration, method in product(declarations, implementations[name]):
            storage.add_call_edge(
                caller_id=declaration,
                callee_name=method,
                line_number=int(declaration.split(":")[1].partition("-")[0]),
                is_method_call=True,
                is_resolved=True,
                confidence="exact",
                resolver_source=TRAIT_IMPL_SOURCE,
            )


def _methods(view: GraphView, owner: str) -> dict[str, list[str]]:
    """The methods that an ``impl`` or trait chunk contains, by name.

    A name can have several: ``#[cfg(unix)] fn open`` beside a Windows one.
    """
    methods: dict[str, list[str]] = defaultdict(list)
    for edge in view.out_edges(owner):
        attrs = view.node_attrs(edge.target)
        if edge.key == RelationshipType.CONTAINS.value and "method" in (
            attrs.get(NODE_ATTR_TYPE),
            attrs.get(NODE_ATTR_SPLIT_PART),
        ):
            methods[attrs[NODE_ATTR_NAME]].append(edge.target)
    return methods
