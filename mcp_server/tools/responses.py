"""Envelope constructors for MCP tool responses.

All handler-layer error/success shapes are owned here — every ``{"error": …}`` and
``{"success": …}`` dict in ``mcp_server/tools/`` must be built through one of these
helpers so that the envelope contract lives in exactly one place.

Invariants
----------
- Key names are frozen (snapshot tests + MCP client contracts depend on them).
- ``ok()`` drops only fields that are ``None`` or ``""`` (empty string).  It keeps
  ``False``, ``0``, ``[]``, ``{}``, and any other value.
- ``error()`` never drops context fields — clients may rely on them.
- ``mcp_server.output_formatter`` owns token-reduction *formatting*; this module is
  not merged into it and does not call it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from utils.activity import INDEX_WRITE_KINDS, OperationKind, get_activity


if TYPE_CHECKING:
    from search.exceptions import DimensionMismatchError


def ok(**fields: Any) -> dict[str, Any]:
    """Build a success envelope, omitting fields that are ``None`` or ``""``.

    Drops fields whose value is ``None`` or ``""`` (empty string) — useful for
    optional fields passed as ``None`` to indicate absence.  Keeps ``False``,
    ``0``, ``[]``, ``{}`` and any other value, so that fields which are
    legitimately empty (e.g. ``deleted_directories=[]``) are preserved.

    Example::

        responses.ok(success=True, project="/path", files_added=5)
        # → {"success": True, "project": "/path", "files_added": 5}

        responses.ok(success=True, optional=None)
        # → {"success": True}   (None dropped)
    """
    return {k: v for k, v in fields.items() if v is not None and v != ""}


def error(error_message: str, **context: Any) -> dict[str, Any]:
    """Build an error envelope.

    Args:
        error_message: Human-readable error message (value of the ``"error"``
            key).  Named ``error_message`` (not ``message``) so that callers can
            pass a separate ``message=`` context field without a kwarg collision::

                responses.error("Not found", message="More detail here")
                # → {"error": "Not found", "message": "More detail here"}

        **context: Optional extra fields (e.g. ``tool=``, ``chunk_id=``,
            ``hint=``, ``message=``, ``is_current_project=``).

    Returns:
        ``{"error": error_message, **context}``
    """
    result: dict[str, Any] = {"error": error_message}
    result.update(context)
    return result


def client_disconnected() -> dict[str, Any]:
    """Error envelope for anyio broken/closed resource (client disconnected)."""
    return {"error": "Client disconnected", "status": "cancelled"}


_RETRY_MIN_SECONDS = 5
_RETRY_MAX_SECONDS = 60
_RETRY_NO_ETA_SECONDS = 30

_KIND_LABELS = {
    "index": "Indexing",
    "auto_reindex": "Auto-reindexing",
    "model_load": "Loading a model for",
    "find_connections": "Tracing callers and callees in",
}


def activity_with_job(
    project: str, job_id: str | None, kind: OperationKind
) -> list[dict[str, Any]]:
    """*project*'s activity, naming *job_id* even before its task first ran."""
    activity = get_activity().snapshot(project or None)
    if job_id is not None and not any(op.get("job_id") == job_id for op in activity):
        # The task has not run yet: a busy wait of 0, or an earlier check used
        # up the budget.
        activity.insert(
            0,
            {
                "kind": kind,
                "project": project,
                "job_id": job_id,
                "phase": "starting",
                "elapsed_seconds": 0.0,
            },
        )
    return activity


def _main_operation(
    activity: list[dict[str, Any]], job_id: str | None
) -> dict[str, Any] | None:
    """The operation a busy reply describes.

    The one *job_id* names, else index work, else anything but a model load.
    *activity* is oldest first, so the first entry may be a long analysis that
    holds no index lock.
    """
    preferences = (
        lambda op: job_id is not None and op.get("job_id") == job_id,
        lambda op: op.get("kind") in INDEX_WRITE_KINDS,
        lambda op: op.get("kind") != "model_load",
    )
    for matches in preferences:
        found = next((op for op in activity if matches(op)), None)
        if found is not None:
            return found
    return activity[0] if activity else None


def busy(
    project: str,
    activity: list[dict[str, Any]],
    job_id: str | None = None,
    retry_after_seconds: int | None = None,
) -> dict[str, Any]:
    """Busy reply: the project's index is being rewritten, so no results yet.

    Not a tool failure: ``"status": "busy"`` is carved out of ``isError`` in
    ``mcp_server.server._is_carved_out_error_shape``. *activity* is
    ``utils.activity`` snapshot entries for *project*; *job_id* names a
    background job the caller can poll (an auto-reindex or a find_connections
    analysis this call started). *retry_after_seconds* replaces the value
    derived from the operation's ETA (or the no-ETA default).
    """
    main = _main_operation(activity, job_id)
    eta = main.get("eta_seconds") if main else None
    retry_after = (
        _RETRY_NO_ETA_SECONDS
        if eta is None
        else int(min(max(eta, _RETRY_MIN_SECONDS), _RETRY_MAX_SECONDS))
    )
    if retry_after_seconds is not None:
        retry_after = retry_after_seconds
    if main is None:
        what = f"Another index operation holds the lock for {project}."
    else:
        what = f"{_KIND_LABELS.get(main['kind'], main['kind'])} {project}"
        if main.get("external"):
            who = " ".join(
                str(part)
                for part in (
                    main.get("command"),
                    main.get("pid") and f"pid {main['pid']}",
                )
                if part
            )
            what += f" in another process ({who})" if who else " in another process"
        if main.get("phase"):
            what += f": {main['phase']}"
            if "total" in main:
                what += f" {main['done']}/{main['total']}"
        what += f", {main['elapsed_seconds']:.0f} s elapsed"
        if eta is not None:
            what += f", ~{eta:.0f} s left"
        what += "."
    poll = (
        f"poll get_index_status(job_id='{job_id}')"
        if job_id
        else "poll get_index_status"
    )
    message = f"{what} Retry in ~{retry_after} s or {poll}."
    result: dict[str, Any] = {
        "error": "Server busy",
        "status": "busy",
        "message": message,
        "server_activity": activity,
        "retry_after_seconds": retry_after,
    }
    if job_id:
        result["job_id"] = job_id
    return result


def no_indexed_project() -> dict[str, Any]:
    """Error envelope emitted when no project is currently indexed.

    Preserves the exact 4-key shape required by MCP clients.
    """
    return {
        "error": "No indexed project found",
        "message": "Use index_directory to index a project first.",
        "current_project": None,
        "system_message": (
            "No project indexed. Use index_directory to index a project first."
        ),
    }


def dimension_mismatch(e: DimensionMismatchError) -> dict[str, Any]:
    """Error envelope for a :class:`~search.exceptions.DimensionMismatchError`.

    Delegates to ``e.to_response()`` so the exact key names live on the
    exception class itself.
    """
    return e.to_response()
