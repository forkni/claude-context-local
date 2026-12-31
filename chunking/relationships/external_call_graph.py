# SPDX-License-Identifier: Apache-2.0 OR GPL-2.0-or-later
#
# This file is dual-licensed. Unlike the rest of this Apache-2.0 project, it
# subclasses pyan3's CallGraphVisitor in-process (_TrackedVisitor below) and
# imports pyan.anutils / pyan.postprocessor directly rather than shelling out
# to pyan as a subprocess -- the strongest derivative-work posture available.
# pyan3 itself is GPL-2.0-or-later (Technologicat fork; verified via wheel
# METADATA, not the GPL-2.0-only some older docs/comments in this repo used
# to claim -- "or-later" is what makes an Apache-2.0-adjacent file legally
# viable at all, since Apache-2.0 is one-way compatible with GPLv3 but not
# GPLv2-only). This module is licensed under GPL-2.0-or-later; the rest of
# the project remains Apache-2.0 as declared in the top-level LICENSE file.
# See NOTICE and docs/adr/0034-pyan-gpl-quarantine.md for the full rationale.
# pyan3 is never distributed with this project -- it is an optional
# `[callgraph]` install extra that users pull from PyPI themselves.
"""pyan3-based whole-project call-graph builder.

This module uses **pyan3** (``pip install pyan3``, import ``pyan``) to
produce a whole-project static call graph and translates the resulting
``caller_fqn → callee_fqn`` edges into :class:`~.call_edge_resolver.ResolvedEdge`
instances that the resolver pipeline merges and injects into the code graph.

Why pyan3?
----------
The in-house ``call_graph_extractor`` only resolves bare / qualified names
*within a single file*.  It cannot follow cross-module-qualified calls such
as ``pkg.mod.func()`` where caller and callee live in different files.  pyan3
performs a whole-project AST walk and resolves module imports, closing this
gap.

Optional dependency — import guard
-----------------------------------
pyan3 is an **optional** dependency in the ``[callgraph]`` install extra.  A
``try/except ImportError`` guard is used so the project's Apache-2.0
distribution does not hard-depend on pyan3's GPL-2.0 licence.  Call
:func:`pyan_available` to test at runtime whether the extra is installed.

When pyan3 is absent, :class:`PyanResolver` logs one INFO message and returns
an empty edge list — indexing continues with the in-house AST edges only.

Node → chunk_id mapping
-----------------------
For each pyan node we first try ``node.filename + node.ast_node.lineno``:
convert the absolute filename to a project-relative path, then call
``find_enclosing_chunk`` on the raw-id line map.  If that yields nothing
(no ``ast_node``, missing lineno, or outside the indexed file set), we fall
back to ``chunk_id_from_fqn(node.get_name(), ...)``.

The returned chunk_ids are **raw store-key ids** (with ``:start-end:`` line
range) because the code graph keys nodes by raw ids.  The injection seam uses
``callee_id in graph`` / ``caller_id in graph`` prechecks so any stray
unmatched id silently degrades to "no edge added".
"""

from __future__ import annotations

import ast
import importlib.metadata
import logging
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from evaluation.chunk_mapping import chunk_id_from_fqn, find_enclosing_chunk
from utils.progress import heartbeat

from .call_edge_resolver import (
    ResolvedEdge,
    ResolverConfidence,
    gather_py_files,
    prepare_scoped_files,
)


# ---------------------------------------------------------------------------
# Optional pyan3 import — guarded for GPL-2.0 licence hygiene
# ---------------------------------------------------------------------------
try:
    from pyan.analyzer import (
        CallGraphVisitor as _CallGraphVisitor,  # type: ignore[import-untyped]
    )

    # Same reasoning as the postprocessor imports: an API mismatch must flip
    # _PYAN_AVAILABLE here, not surface later inside a resolver subprocess.
    from pyan.anutils import (  # type: ignore[import-untyped]
        Scope as _PyanScope,
    )
    from pyan.anutils import (  # type: ignore[import-untyped]
        normalize_symtable_scope_name as _normalize_symtable_scope_name,
    )

    # Imported at module scope (not lazily inside postprocess() below) so a
    # pyan3 install whose postprocessor API doesn't match what this module's
    # postprocess() override needs (e.g. pyan3 < 2.8, which has no
    # cull_subsumed) fails the whole guard at import time -- flipping
    # _PYAN_AVAILABLE to False with one actionable log line below -- instead
    # of surfacing as an ImportError deep in a resolver subprocess the first
    # time postprocess() actually runs (see docs/adr/... and the 2026-09-14
    # pyan-tier incident this guards against).
    from pyan.postprocessor import (  # type: ignore[import-untyped]
        collapse_inner,
        contract_nonexistents,
        cull_subsumed,
        expand_unknowns,
        resolve_imports,
    )

    class _ModuleOnlyTopScope(_PyanScope):
        """``pyan.anutils.Scope`` that blanks only the *module* table's name.

        pyan 2.8.1 ``Scope.__init__`` (anutils.py:520) turns every symtable
        scope named ``"top"`` into ``""`` -- it checks the name, not the table
        type, because CPython happens to call the module table ``top``. A user
        ``def top`` / ``class top`` is then registered under its *parent's*
        namespace (overwriting the parent's scope, hoisting its children), and
        the visitor's lookup of ``<parent>.top`` raises ``KeyError``. Restoring
        the real name for any non-module table fixes the registration.
        """

        def __init__(self, table: Any, *args: Any, **kwargs: Any) -> None:
            # pyan 2.9 added a ``marker_prefix`` argument; pass extras through.
            super().__init__(table, *args, **kwargs)
            # get_type() is a str up to 3.12 and an enum with .value on 3.13+.
            table_type = getattr(self.type, "value", self.type)
            if self.name == "" and str(table_type) != "module":
                self.name = _normalize_symtable_scope_name(table.get_name())

    class _TrackedVisitor(_CallGraphVisitor):
        """``CallGraphVisitor`` subclass that records which edges were added by
        ``expand_unknowns`` wildcard fan-out so the resolver can assign them a
        lower confidence (0.6) than directly-resolved edges (0.75).

        ``postprocess()`` is called automatically from ``__init__`` via
        ``process()``.  We override it to run each postprocessor stage
        individually, capturing a snapshot of ``uses_edges`` before
        ``expand_unknowns`` fires and diffing afterwards.  The resulting
        ``expanded_edges`` set contains only the edges that (a) were added by
        wildcard fan-out AND (b) survived the subsequent ``collapse_inner`` /
        ``cull_subsumed`` passes (pyan3 >= 2.8 pipeline order).
        """

        expanded_edges: set[tuple[object, object]]
        _failed_files: set[str]
        # caller Node -> fully-qualified names that appeared as the ``func``
        # of an ``ast.Call`` inside that caller (see ``visit_Call``).  pyan's
        # ``uses_edges`` records every *use* of a class (annotations, enum
        # member access, ``isinstance`` args, ``except`` clauses,
        # ``self.<attr>`` reads resolved to the binding ``__init__``), so the
        # resolver consults this map to admit a CLASS / ``__init__`` callee
        # only when the reference actually sat in call position.
        call_position_names: dict[object, set[str]]
        # caller Node -> names as the source writes them, without their module or
        # object: those that are called, and those that are read at all.
        # ``self.<attr>`` also resolves to the function that made the value of
        # the attribute, and that function is in neither.
        called_words: dict[object, set[str]]
        read_words: dict[object, set[str]]

        def __init__(
            self,
            filenames,
            root: str | None = None,
            logger=None,
            tick: Callable[..., None] | None = None,
            deadline: float | None = None,
        ) -> None:
            # Set *before* super().__init__(), which immediately runs the
            # full 5-stage process() -- these attrs must exist for the
            # overrides below to use from the very first callback.
            self._tick = tick if tick is not None else (lambda *a, **kw: None)
            self._deadline = deadline
            self._aborted = False
            self._seen_files: set[str] = set()
            self._failed_files: set[str] = set()
            # Files whose prescan raised SyntaxError (e.g. a function-body
            # fragment whose module-level def holds `nonlocal x`: ast.parse
            # accepts it, symtable rejects it). The same check repeats in
            # process_one, so pass 1/2 skip these files instead of failing
            # and logging them twice more.
            self._prescan_syntax_failed: set[str] = set()
            self.call_position_names = {}
            self.called_words = {}
            self.read_words = {}
            # ``from m import f as g`` and ``g = f``: (scope, g) -> {f}
            self._aliases: dict[tuple[object, str], set[str]] = {}
            super().__init__(filenames, root=root, logger=logger)

        def _note_word(
            self, words: dict[object, set[str]], word: str, is_name: bool = False
        ) -> None:
            if not self.name_stack:
                return
            noted = words.setdefault(self.get_node_of_current_namespace(), set())
            noted.add(word)
            if is_name:  # an alias is a name, never an attribute
                noted |= self._real_names(word)

        def _note_alias(self, alias: str, real: str) -> None:
            self._aliases.setdefault((self.scope_stack[-1], alias), set()).add(real)

        def _real_names(self, name: str) -> set[str]:
            """What *name* is an alias of, in the nearest scope that binds it."""
            for scope in reversed(self.scope_stack):
                if scope.type == "class" and scope is not self.scope_stack[-1]:
                    continue  # its methods do not see the names of a class body
                if real := self._aliases.get((scope, name)):
                    return real
                # pyan has no value for the name of ``except`` or ``match``.
                if name in scope.locals or scope.defs.get(name) is not None:
                    break  # a parameter or another variable hides the alias
            return set()

        def visit_ImportFrom(self, node):  # type: ignore[override]  # noqa: N802
            for item in node.names:
                if item.asname:
                    self._note_alias(item.asname, item.name)
            return super().visit_ImportFrom(node)

        def visit_Assign(self, node):  # type: ignore[override]  # noqa: N802
            value = node.value
            if isinstance(value, (ast.Name, ast.Attribute)):
                real = value.id if isinstance(value, ast.Name) else value.attr
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        self._note_alias(target.id, real)
            return super().visit_Assign(node)

        def visit_Name(self, node):  # type: ignore[override]  # noqa: N802
            self._note_word(self.read_words, node.id, is_name=True)
            return super().visit_Name(node)

        def visit_Attribute(self, node):  # type: ignore[override]  # noqa: N802
            # pyan does not visit the inner parts of ``self._graph.nodes``.
            part = node
            while isinstance(part, ast.Attribute):
                self._note_word(self.read_words, part.attr)
                part = part.value
            return super().visit_Attribute(node)

        def visit_Call(self, node):  # type: ignore[override]  # noqa: N802
            if isinstance(node.func, ast.Name):
                self._note_word(self.called_words, node.func.id, is_name=True)
            elif isinstance(node.func, ast.Attribute):
                self._note_word(self.called_words, node.func.attr)
            # pyan resolves ``node.func`` through visit_Name/visit_Attribute,
            # which add the same uses edge they would for a bare reference --
            # nothing in ``uses_edges`` distinguishes ``Foo()`` from ``x: Foo``.
            # Record the resolved func node here, at the one place the AST
            # says "this was called", so the resolver can gate on it.
            func_node = super().visit_Call(node)
            if func_node is None or getattr(func_node, "namespace", None) is None:
                return func_node
            # ``super()`` resolves (via resolve_builtins) to the next class in
            # the MRO -- a CLASS node returned from a call that is *not* an
            # instantiation.  The attribute call hanging off it
            # (``super().__init__()``) is visited on its own and recorded there.
            if isinstance(node.func, ast.Name) and node.func.id == "super":
                return func_node
            try:
                name = func_node.get_name()
                flavor = func_node.flavor.name
            except AttributeError:
                return func_node
            # ``obj.method()`` where ``obj`` is an instance attribute (e.g.
            # ``self._index.clear()``) makes pyan's attribute resolution fall
            # back to the *class* node when it cannot find ``method`` on it,
            # so ``func_node`` is a CLASS even though nothing is instantiated.
            # A real instantiation names the class in the call expression:
            # ``Foo()`` / ``mod.Foo()``.  Require that for attribute calls.
            if (
                flavor == "CLASS"
                and isinstance(node.func, ast.Attribute)
                and getattr(func_node, "name", None) != node.func.attr
            ):
                return func_node
            names = self.call_position_names.setdefault(
                self.get_node_of_current_namespace(), set()
            )
            names.add(name)
            if flavor == "CLASS":
                # pyan emits the instantiation as a separate METHOD edge to
                # ``Foo.__init__`` when the class is known; admit that too.
                names.add(f"{name}.__init__")
            return func_node

        def _collapse_call_position_names(self) -> None:
            # Mirror postprocessor.collapse_inner(): lambda/comprehension
            # scopes are folded into their enclosing function, so a
            # ``[Foo(x) for x in xs]`` recorded under ``f.listcomp.0`` must
            # be attributed to ``f`` for the gate to see it.
            from pyan.anutils import ANON_SCOPE_NAMES  # type: ignore[import-untyped]

            def is_anon(n: object) -> bool:
                name = getattr(n, "name", "") or ""
                return name.partition(".")[0] in ANON_SCOPE_NAMES

            for names in (self.call_position_names, self.called_words, self.read_words):
                anon = [n for n in names if is_anon(n)]
                anon.sort(
                    key=lambda n: n.get_name().count("."),  # type: ignore[attr-defined]
                    reverse=True,
                )
                for n in anon:
                    parent = self.get_parent_node(n)
                    # An outer anonymous scope can have no entry of its own.
                    while parent is not None and is_anon(parent):
                        outer = self.get_parent_node(parent)
                        if outer is parent:
                            break
                        parent = outer
                    if parent is None or parent is n:
                        continue
                    names.setdefault(parent, set()).update(names[n])

        def _past_deadline(self) -> bool:
            if self._aborted:
                return True
            if self._deadline is not None and time.monotonic() > self._deadline:
                self._aborted = True
                return True
            return False

        def visit_Lambda(self, node):  # type: ignore[override]  # noqa: N802
            # pyan's analyze_scopes() does not number an anon scope nested
            # inside another anon scope, but _next_anon_scope_name() always
            # does -- so a lambda inside a comprehension (or another lambda)
            # is registered as e.g. "...listcomp.2.lambda" but requested as
            # "...listcomp.2.lambda.0", and ExecuteInInnerScope raises
            # ValueError, aborting the ENTIRE pyan pass for the project.
            # analyze_comprehension() (pyan/analyzer.py) already self-heals
            # this exact asymmetry for comprehensions; visit_Lambda does not.
            # _next_anon_scope_name dedups on (namespace, type, lineno,
            # col_offset), so calling it here returns the same name super()
            # will independently compute -- we just make sure it exists first.
            from pyan.anutils import Scope  # type: ignore[import-untyped]

            numbered = self._next_anon_scope_name("lambda", node)
            inner_ns = f"{self.get_node_of_current_namespace().get_name()}.{numbered}"
            if inner_ns not in self.scopes:
                a = node.args
                names = {x.arg for x in (*a.posonlyargs, *a.args, *a.kwonlyargs)}
                names.update(x.arg for x in (a.vararg, a.kwarg) if x is not None)
                self.scopes[inner_ns] = Scope.from_names(numbered, names)
            return super().visit_Lambda(node)

        def _prescan_one(self, filename):  # type: ignore[override]
            # Reads + symtable-analyses + ast.parses every file, once, before
            # pass 1 even starts (analyzer.py process():286-287) -- without a
            # tick here this stretch is silent even once pass 1/2 report.
            # process() runs this for EVERY file before pass 1/2 even start,
            # so one bad file here must not abort __init__() and cost the
            # whole pyan tier -- same resilience contract as process_one()
            # below, just one phase earlier. BOM files no longer land here
            # (see _bom_tolerant_pyan_reader below); this guard now covers
            # any *other* per-file analysis failure pyan's readers can hit.
            if self._past_deadline():
                return
            try:
                super()._prescan_one(filename)
            except SyntaxError as exc:
                # A file-content error, not a pyan defect: one line, no
                # traceback (the message and line say everything).
                self._failed_files.add(filename)
                self._prescan_syntax_failed.add(filename)
                self.logger.warning(
                    "[PYAN] skipping %s: %s (line %s) -- fails Python's scope check",
                    filename,
                    exc.msg,
                    exc.lineno,
                )
            except Exception:  # noqa: BLE001 - resilience: one bad file must not cost the whole pyan tier
                first_sight = filename not in self._failed_files
                self._failed_files.add(filename)
                self.logger.warning(
                    "[PYAN] skipping %s (analysis failed)",
                    filename,
                    exc_info=first_sight,
                )
            finally:
                self._tick(phase="prescan")

        def process_one(self, filename):  # type: ignore[override]
            # One third-party file with a pyan-hostile construct (e.g. the
            # scope asymmetry above, for constructs visit_Lambda's guard
            # doesn't cover) must never abort the whole-project pass -- the
            # other files' edges are still worth having. process() calls
            # process_one() twice per file (2-pass analysis), so dedupe the
            # tally by filename and only log the traceback on first sight.
            pass_no = 2 if filename in self._seen_files else 1
            self._seen_files.add(filename)
            if self._past_deadline():
                return
            if filename in self._prescan_syntax_failed:
                # Already reported by _prescan_one; the same symtable check
                # would fail here again in both passes.
                self._tick(phase=f"pass {pass_no}")
                return
            # pyan's scope context managers push these stacks BEFORE they look
            # the scope up (analyzer.py _function_scope/_class_scope) and do
            # not unwind when that lookup raises, and process_one() only
            # resets module_name/filename on success. Continuing on that
            # state fails every later file in both passes (2026-10-31
            # twozero-dev: ~1000 files lost to one bad one), so restore the
            # entry depth on failure.
            stacks = (
                self.name_stack,
                self.scope_stack,
                self.class_stack,
                self.context_stack,
            )
            depths = [len(stack) for stack in stacks]
            try:
                super().process_one(filename)
            except Exception:  # noqa: BLE001 - resilience: one bad file must not cost the whole pyan tier
                for stack, depth in zip(stacks, depths, strict=True):
                    del stack[depth:]
                self.module_name = None
                self.filename = None
                first_sight = filename not in self._failed_files
                self._failed_files.add(filename)
                self.logger.warning(
                    "[PYAN] skipping %s (analysis failed)",
                    filename,
                    exc_info=first_sight,
                )
            finally:
                self._tick(phase=f"pass {pass_no}")

        def resolve_base_classes(self):  # type: ignore[override]
            # Single whole-project call between the two passes
            # (analyzer.py:293) -- no per-file loop to hang a tick on, so
            # this is reported as one bracketed start/duration line instead.
            if self._past_deadline():
                return
            start = time.monotonic()
            super().resolve_base_classes()
            self.logger.info(
                "[PYAN] resolve_base_classes: %.1fs elapsed",
                time.monotonic() - start,
            )

        def postprocess(self) -> None:  # type: ignore[override]
            # Mirrors pyan.postprocessor.postprocess() (pyan3 >= 2.8:
            # cull_inherited was dropped, cull_subsumed runs last behind
            # the ``cull_subsumed_edges`` constructor flag) so each stage
            # can be timed and the pre-expansion snapshot taken. The five
            # step functions are imported at module scope above (not here)
            # so an API mismatch is caught by the module-level guard.
            if self._past_deadline():
                return

            pre: dict[object, frozenset[object]] = {}
            steps: list[tuple[str, Callable[[object], None]]] = [
                ("resolve_imports", resolve_imports),
                ("contract_nonexistents", contract_nonexistents),
                ("expand_unknowns", expand_unknowns),
                ("collapse_inner", collapse_inner),
            ]
            if getattr(self, "cull_subsumed_edges", True):
                steps.append(("cull_subsumed", cull_subsumed))
            for step_name, step in steps:
                if step_name == "expand_unknowns":
                    # Snapshot *before* wildcard fan-out.
                    pre = {f: frozenset(ts) for f, ts in self.uses_edges.items()}
                start = time.monotonic()
                step(self)
                self.logger.info(
                    "[PYAN] postprocess: %s took %.1fs",
                    step_name,
                    time.monotonic() - start,
                )
            # Surviving edges that were not in the pre-expansion snapshot.
            self.expanded_edges = {
                (f, t)
                for f, ts in self.uses_edges.items()
                for t in ts
                if t not in pre.get(f, frozenset())
            }
            self._collapse_call_position_names()

    _PYAN_AVAILABLE = True
    _PYAN_UNAVAILABLE_REASON = ""
    _PYAN_VERSION_MISMATCH = False
except ImportError as _pyan_import_error:
    _PYAN_AVAILABLE = False
    try:
        _pyan_installed_version = importlib.metadata.version("pyan3")
    except importlib.metadata.PackageNotFoundError:
        _pyan_installed_version = None
    _PYAN_VERSION_MISMATCH = _pyan_installed_version is not None
    if _pyan_installed_version is None:
        _PYAN_UNAVAILABLE_REASON = (
            "pyan3 not installed — install the '[callgraph]' extra for "
            "higher-recall cross-module call edges."
        )
    else:
        _PYAN_UNAVAILABLE_REASON = (
            f"pyan3 {_pyan_installed_version} is installed but its "
            f"'pyan.postprocessor' API does not match what this module "
            f"needs ({_pyan_import_error}). This module requires pyan3>=2.8 "
            f"(the version this project's postprocess() pipeline was "
            f"written and calibrated against — see "
            f"evaluation/RESOLVER_TIER_CALIBRATION_20260902.md). Run "
            f"'uv sync --extra callgraph' (or 'pip install -U pyan3') to "
            f"fix the venv-vs-lock drift."
        )

# Flavors that correspond to callable definitions (not modules or classes).
_CALLABLE_FLAVORS = {"FUNCTION", "METHOD", "STATICMETHOD", "CLASSMETHOD"}

# Flavors accepted as callees: callables + CLASS (instantiation calls e.g.
# ``MyClass()`` resolve to the class node; pyan also emits a separate
# METHOD edge to ``MyClass.__init__`` when the class is known).  A CLASS
# callee is further gated on call position by ``PyanResolver.resolve`` (see
# ``_TrackedVisitor.call_position_names``) because pyan records every *use*
# of a class, not just instantiations.
# NAME, ATTRIBUTE, UNKNOWN, IMPORTEDITEM are excluded — they produce phantom
# "call into the enclosing function" edges via filename+lineno mapping.
_CALLEE_FLAVORS = _CALLABLE_FLAVORS | {"CLASS"}

# Flavors that indicate a method call (useful for ``is_method_call`` flag).
_METHOD_FLAVORS = {"METHOD", "STATICMETHOD", "CLASSMETHOD"}


# ---------------------------------------------------------------------------
# Public availability probe
# ---------------------------------------------------------------------------


def pyan_available() -> bool:
    """Return True if pyan3>=2.8 is installed and its postprocessor API matches.

    False both when pyan3 is absent entirely (``[callgraph]`` extra not
    installed) and when an incompatible pyan3 version is installed (e.g. a
    stale venv still on pyan3<2.8's ``cull_inherited`` API) — both cases are
    gated at module import time, not just "package present". Call
    :func:`pyan_unavailable_reason` for a human-actionable explanation of
    which case applies.

    Use this guard before calling :class:`PyanResolver` or :func:`build_call_edges`
    in tests or tooling that wants to skip the pyan pass when the ``[callgraph]``
    extra is absent or incompatible.
    """
    return _PYAN_AVAILABLE


def pyan_unavailable_reason() -> str:
    """Return why :func:`pyan_available` is False, or ``""`` if it is True."""
    return _PYAN_UNAVAILABLE_REASON


@contextmanager
def _bom_tolerant_pyan_reader() -> Iterator[None]:
    """Widen pyan's own two source reads from utf-8 to utf-8-sig.

    ``pyan.analyzer._prescan_one`` (:308) and ``process_one`` (:346) both do
    ``open(filename, encoding="utf-8")`` and hand the raw string to BOTH
    ``symtable.symtable()`` and ``ast.parse()`` -- each of which rejects a
    leading U+FEFF, so patching ``analyze_scopes`` alone would not be enough.
    Every reader this repo owns already reads utf-8-sig for exactly this
    reason (call_edge_resolver.py:283, import_resolver.py:120,
    tree_sitter.py:434); pyan's is the one reader that fix could not reach,
    so ``prepare_scoped_files()`` admits a BOM file as valid and pyan then
    silently drops it (``_TrackedVisitor._prescan_one``/``process_one``
    above log "[PYAN] skipping ..." and move on rather than aborting the
    whole tier, but the BOM file itself never contributes an edge).

    utf-8-sig is byte-identical to utf-8 for BOM-less input, so widening is
    safe by construction. A module global named ``open`` shadows the
    builtin for that module only (the mechanism ``unittest.mock.patch``
    relies on), so nothing outside ``pyan.analyzer`` is affected -- and
    ``run_resolvers()`` runs ``PyanResolver`` in its own child process
    anyway, so the concurrently-running libcst resolver is not even in the
    same interpreter.
    """
    import pyan.analyzer as _pyan_analyzer  # inline, as visit_Lambda already does

    sentinel = object()
    previous = getattr(_pyan_analyzer, "open", sentinel)

    def _bom_tolerant_open(file, *args, **kwargs):
        if kwargs.get("encoding") == "utf-8":
            kwargs["encoding"] = "utf-8-sig"
        return open(file, *args, **kwargs)

    _pyan_analyzer.open = _bom_tolerant_open
    try:
        yield
    finally:
        if previous is sentinel:
            del _pyan_analyzer.open
        else:
            _pyan_analyzer.open = previous


@contextmanager
def _module_only_top_scope() -> Iterator[None]:
    """Swap ``pyan.analyzer.Scope`` for :class:`_ModuleOnlyTopScope`.

    Works around the pyan 2.8.1 ``"top"`` name collision (see the class
    docstring). ``CallGraphVisitor.analyze_scopes`` resolves ``Scope`` from the
    ``pyan.analyzer`` module globals (imported there by name), so assigning the
    module attribute is enough. Scoped like :func:`_bom_tolerant_pyan_reader`
    -- a clean round trip, never a permanent patch -- and ``PyanResolver``
    already runs in its own child process. Remove once pyan3 checks the table
    type upstream.
    """
    import pyan.analyzer as _pyan_analyzer  # inline, as _bom_tolerant_pyan_reader does

    previous = _pyan_analyzer.Scope
    _pyan_analyzer.Scope = _ModuleOnlyTopScope
    try:
        yield
    finally:
        _pyan_analyzer.Scope = previous


# ---------------------------------------------------------------------------
# Backward-compat alias for tests that import ``_gather_py_files`` directly
# ---------------------------------------------------------------------------
_gather_py_files = gather_py_files


def _node_to_raw_chunk_id(
    node: object,
    project_root: Path,
    raw_line_map: dict[str, list[tuple[int, int, str]]],
) -> str | None:
    """Map a pyan node to a raw graph store-key chunk_id.

    Strategy:
    1. ``node.filename + node.ast_node.lineno`` → ``find_enclosing_chunk``
    2. Fallback: ``chunk_id_from_fqn(node.get_name(), ...)``

    Returns:
        Raw chunk_id string, or *None* if unmappable.
    """
    # Attempt 1: filename + lineno
    fn: str | None = getattr(node, "filename", None)
    ast_node = getattr(node, "ast_node", None)
    if fn and ast_node is not None:
        lineno: int | None = getattr(ast_node, "lineno", None)
        if lineno is not None:
            try:
                rel = Path(fn).resolve().relative_to(project_root)
                rel_str = str(rel).replace("\\", "/")
                cid = find_enclosing_chunk(raw_line_map, rel_str, lineno)
                if cid is not None:
                    return cid
            except ValueError:
                pass  # not under project_root → fallthrough

    # Attempt 2: FQN-based lookup
    fqn: str = node.get_name()  # type: ignore[attr-defined]
    if fqn:
        return chunk_id_from_fqn(fqn, raw_line_map, project_root)
    return None


def _is_property(node: object) -> bool:
    """True when reading the name of the pyan *node* runs it.

    Of a property with a setter, pyan keeps the last definition: ``@x.setter``.
    """
    decorators = getattr(getattr(node, "ast_node", None), "decorator_list", None)
    if not isinstance(decorators, list):
        return False
    return any(
        getattr(d, "attr", getattr(d, "id", "")).endswith(
            ("property", "setter", "deleter")
        )
        for d in decorators
    )


class PyanResolver:
    """Call-edge resolver backed by pyan3 whole-project static analysis.

    Implements :class:`~.call_edge_resolver.CallEdgeResolver`.

    pyan3 is a **GPL-2.0** library.  This class is only instantiated when the
    ``[callgraph]`` optional extra is installed; the Apache-2.0 core of this
    project does not hard-depend on it at import time.

    Confidence:  0.75 — whole-project name resolution is more accurate than the
    single-file in-house extractor but cannot resolve calls through return values
    or duck-typed dispatch.

    Args:
        max_total_seconds: **Floor** for the aggregate wall-clock budget of
            the entire pass -- the pass never gets *less* time than this,
            regardless of project size.  Default: 600.0.
        seconds_per_file: Marginal budget added per analysed file, on top of
            the floor -- see ``resolve()``'s budget derivation.  Default: 2.5.
        cap_seconds: Upper bound on the derived budget, regardless of how
            many files ``seconds_per_file`` would otherwise imply.  Default:
            3600.0.
    """

    name: str = "pyan"
    base_confidence: float = ResolverConfidence.PYAN

    def __init__(
        self,
        max_total_seconds: float = 600.0,
        seconds_per_file: float = 2.5,
        cap_seconds: float = 3600.0,
    ) -> None:
        self._max_total_seconds = max_total_seconds
        self._seconds_per_file = seconds_per_file
        self._cap_seconds = cap_seconds

    def available(self) -> bool:
        """Return True if pyan3 was successfully imported at module load time."""
        return _PYAN_AVAILABLE

    def resolve(
        self,
        project_root: Path,
        raw_line_map: dict[str, list[tuple[int, int, str]]],
        logger: logging.Logger,
        py_files: list[str] | None = None,
    ) -> list[ResolvedEdge]:
        """Run pyan3 on the project and return :class:`ResolvedEdge` instances.

        Args:
            project_root: Absolute path to the project root.
            raw_line_map: Per-file sorted ``(start, end, raw_chunk_id)`` list,
                built with ``normalize=False`` so ids match graph node keys.
            logger: Logger for progress and warning messages.
            py_files: Pre-gathered/scoped/validated absolute ``.py`` paths.
                When ``None`` (direct callers, e.g. ``build_call_edges``), this
                resolver computes its own scope as before.

        Returns:
            Deduplicated list of :class:`ResolvedEdge` for edges where both
            endpoints mapped to a known chunk_id.
        """
        if not _PYAN_AVAILABLE:
            # Version-mismatch case (package present, API incompatible) is a
            # loud WARNING, not the quiet INFO used for "extra never
            # installed" — a stale venv silently losing the pyan tier is a
            # recall regression, not an expected/intentional absence.
            log_fn = logger.warning if _PYAN_VERSION_MISMATCH else logger.info
            log_fn(
                "[PYAN] %s — skipping cross-module edge injection.",
                _PYAN_UNAVAILABLE_REASON
                or "pyan3 not installed — install the '[callgraph]' extra "
                "for higher-recall call edges.",
            )
            return []

        # Gather, scope to indexed files, and validate — single preamble owner
        # (skipped when the caller already hoisted this via run_resolvers()).
        if py_files is None:
            py_files = prepare_scoped_files(project_root, raw_line_map, logger, "PYAN")
        if py_files is None:
            return []

        budget = min(
            self._cap_seconds,
            max(self._max_total_seconds, self._seconds_per_file * len(py_files)),
        )
        logger.info(
            "[PYAN] Analysing %d Python files with pyan3 "
            "(budget=%.1fs [floor=%.1fs, cap=%.1fs])...",
            len(py_files),
            budget,
            self._max_total_seconds,
            self._cap_seconds,
        )

        # Silence pyan's own verbose logging while letting warnings/errors through.
        pyan_logger = logging.getLogger("pyan")
        pyan_logger.setLevel(logging.WARNING)

        # Use _TrackedVisitor to record which edges were added by expand_unknowns
        # so they can be assigned a lower confidence (0.6 vs 0.75). The
        # constructor runs the entire 5-stage process() synchronously, so the
        # heartbeat context must wrap construction itself, not a call after it.
        deadline = time.monotonic() + budget
        with (
            heartbeat(logger, "[PYAN]", len(py_files), unit="files") as tick,
            _bom_tolerant_pyan_reader(),
            _module_only_top_scope(),
        ):
            visitor = _TrackedVisitor(
                py_files,
                root=str(project_root),
                logger=pyan_logger,
                tick=tick,
                deadline=deadline,
            )

        if getattr(visitor, "_aborted", False):
            logger.warning(
                "[PYAN] budget %.1fs exceeded after %d/%d files — abandoning "
                "pyan tier (libcst/lsp edges unaffected)",
                budget,
                len(getattr(visitor, "_seen_files", ())),
                len(py_files),
            )
            return []

        failed_files = getattr(visitor, "_failed_files", set())
        if failed_files:
            logger.warning(
                "[PYAN] %d of %d files skipped (analysis failed, see warnings above)",
                len(failed_files),
                len(py_files),
            )
        expanded = getattr(visitor, "expanded_edges", set())
        wildcard_confidence: float = (
            ResolverConfidence.PYAN_WILDCARD
        )  # expand_unknowns fan-out

        # caller Node -> names seen in call position (see _TrackedVisitor.visit_Call).
        call_position = getattr(visitor, "call_position_names", None)
        if not isinstance(call_position, dict):
            call_position = {}

        called_words = getattr(visitor, "called_words", None)
        read_words = getattr(visitor, "read_words", None)

        # (caller_id, callee_id, line_num, is_method_call, confidence)
        raw_edges: set[tuple[str, str, int, bool, float]] = set()
        # A chunk can call a function and also pass it on in a nested function.
        called_pairs: set[tuple[str, str]] = set()
        skipped = 0

        for caller_node, callees in visitor.uses_edges.items():
            caller_flavor: str = caller_node.flavor.name  # type: ignore[attr-defined]

            # Skip module-level "callers" — those represent import statements, not
            # real function/method call sites.
            if caller_flavor not in _CALLABLE_FLAVORS:
                skipped += len(callees)
                continue

            # Skip wildcard/undefined callers left over from contract_nonexistents.
            # namespace is None  → wildcard node produced by the postprocessor.
            # defined=False      → external/unresolved symbol (e.g. stdlib stubs).
            if getattr(caller_node, "namespace", "") is None:
                skipped += len(callees)
                continue
            if not getattr(caller_node, "defined", True):
                skipped += len(callees)
                continue

            caller_id = _node_to_raw_chunk_id(caller_node, project_root, raw_line_map)
            if caller_id is None:
                skipped += len(callees)
                continue

            is_method_call = caller_flavor in _METHOD_FLAVORS

            for callee_node in callees:
                callee_flavor: str = callee_node.flavor.name  # type: ignore[attr-defined]

                # Only accept callable flavors + CLASS (instantiation).
                # NAME, ATTRIBUTE, UNKNOWN, IMPORTEDITEM produce phantom "call into
                # enclosing function" edges via filename+lineno mapping — drop them.
                if callee_flavor not in _CALLEE_FLAVORS:
                    skipped += 1
                    continue

                # CLASS callees (and the ``Foo.__init__`` METHOD edge pyan
                # pairs with them) must sit in call position.  pyan records
                # every *use* of a class -- type annotations, enum-member
                # access (``Kind.NONE``), ``isinstance`` args, ``except``
                # clauses, and ``self.<attr>`` reads resolved to the binding
                # ``__init__`` -- and those leak in as 0.75-confidence
                # ``calls`` edges otherwise.  Non-call dependencies are
                # already covered by the ``uses_type`` / ``uses_constant``
                # relationship edges, so nothing is lost by dropping them.
                if (
                    callee_flavor == "CLASS"
                    or getattr(callee_node, "name", "") == "__init__"
                ) and callee_node.get_name() not in call_position.get(caller_node, ()):
                    skipped += 1
                    continue

                # A function must be called, or at least read, under its name.
                # The rest is attribute flow: ``self._index.add()`` counts as a
                # use of the function that made ``self._index``. Python itself
                # calls ``__enter__`` and the like, so those need no name.
                word = str(getattr(callee_node, "name", ""))
                called = True
                if (
                    callee_flavor != "CLASS"
                    and not (word.startswith("__") and word.endswith("__"))
                    and isinstance(called_words, dict)
                    and isinstance(read_words, dict)
                ):
                    read = word in read_words.get(caller_node, ())
                    called = word in called_words.get(caller_node, ()) or (
                        read and _is_property(callee_node)
                    )
                    if not called and not read:
                        skipped += 1
                        continue

                # Drop wildcard/unresolved nodes left over from expand_unknowns
                # that contract_nonexistents didn't fully eliminate.
                if not getattr(callee_node, "defined", True):
                    skipped += 1
                    continue

                # Drop wildcard callee nodes (namespace is None = residue from
                # contract_nonexistents; these nodes have no real source location).
                if getattr(callee_node, "namespace", "") is None:
                    skipped += 1
                    continue

                callee_fn: str | None = getattr(callee_node, "filename", None)
                if callee_fn:
                    try:
                        Path(callee_fn).resolve().relative_to(project_root)
                    except ValueError:
                        skipped += 1
                        continue  # outside project root → stdlib / venv / external

                callee_id = _node_to_raw_chunk_id(
                    callee_node, project_root, raw_line_map
                )
                if callee_id is None:
                    skipped += 1
                    continue

                # Skip self-loops (recursive calls).
                if caller_id == callee_id:
                    skipped += 1
                    continue

                # pyan's uses edges are node pairs with no call-site location,
                # so the line is unknown (0). The callee's definition line is
                # not a call site: an upgrade would overwrite the AST tier's
                # correct line with it (call_edge_injection keeps the existing
                # line when the resolver reports 0).
                line_num = 0

                # Assign lower confidence to edges added by wildcard fan-out.
                confidence = (
                    wildcard_confidence
                    if (caller_node, callee_node) in expanded
                    else self.base_confidence
                )
                raw_edges.add(
                    (caller_id, callee_id, line_num, is_method_call, confidence)
                )
                if called:
                    called_pairs.add((caller_id, callee_id))

        result = [
            ResolvedEdge(
                caller_id=c,
                callee_id=t,
                line=ln,
                is_method=im,
                source="pyan",
                confidence=conf,
                called=(c, t) in called_pairs,
            )
            for c, t, ln, im, conf in sorted(raw_edges)
        ]
        logger.info(
            "[PYAN] Resolved %d cross-module call edges (%d skipped / unmappable)",
            len(result),
            skipped,
        )
        return result


def build_call_edges(
    project_root: Path,
    raw_line_map: dict[str, list[tuple[int, int, str]]],
    logger: logging.Logger,
) -> list[tuple[str, str, int, bool]]:
    """Backward-compatible wrapper around :class:`PyanResolver`.

    Delegates to ``PyanResolver().resolve()`` and converts each
    :class:`~.call_edge_resolver.ResolvedEdge` back to the legacy
    ``(caller_id, callee_id, line_number, is_method_call)`` tuple format.

    New code should use the resolver pipeline (``run_resolvers``) instead of
    calling this function directly.

    Args:
        project_root: Absolute path to the project root.
        raw_line_map: Per-file sorted ``(start, end, raw_chunk_id)`` list.
        logger: Logger for progress and warning messages.

    Returns:
        Sorted list of ``(caller_raw_id, callee_raw_id, line_number,
        is_method_call)`` tuples.
    """
    resolver = PyanResolver()
    edges = resolver.resolve(project_root, raw_line_map, logger)
    return [(e.caller_id, e.callee_id, e.line, e.is_method) for e in edges]
