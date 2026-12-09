"""Provenance: WHO wrote a record last, stamped by the model that writes it.

Sets ``created_via``, ``updated_via`` (closed domain ``VALID_VIA``; empty means
pre-provenance legacy row), and sticky ``mcp_updated_at`` alongside ``etag``
(Architecture Rule 7). Stamped inside models so ``{**existing, **data}`` merges
cannot carry stale caller provenance forward.

The writer path comes from :func:`writing_via` ContextVar overrides or, at
read time, from the active Flask blueprint module (``dav``, ``cron`` for
``routes/taches_*.py``, ``mcp``, ``web``, or ``script``). :func:`note_commit`
tracks committed writes inside ``writing_via`` blocks (propagating nested
blocks upward on exit); ``idempotent=True`` keeps deterministic-id ensures
(such as system folders) out of :func:`committed_writes` so safe retries are
not blocked.

Pure of Firestore and model imports; Flask is imported lazily.
"""

from __future__ import annotations

import contextlib
import contextvars
import uuid
from datetime import datetime
from typing import Iterator, Optional

VALID_VIA: tuple[str, ...] = ("web", "dav", "mcp", "cron", "script")

# (via, tool) when an explicit writer is declared; None otherwise.
_OVERRIDE: contextvars.ContextVar[Optional[tuple[str, str]]] = (
    contextvars.ContextVar("provenance_override", default=None)
)
# The commits noted inside the innermost writing_via block; None outside.
# Each entry is ``(collection, doc_id, idempotent)`` — see note_commit.
_COMMITS: contextvars.ContextVar[Optional[list[tuple[str, str, bool]]]] = (
    contextvars.ContextVar("provenance_commits", default=None)
)


def via_for_blueprint_module(import_name: str) -> str:
    """Classify a Flask blueprint by the MODULE that defines it.

    By module and not by blueprint name, because the module is the
    structural fact: every blueprint written in the ``dav`` package speaks
    DAV whatever it is called, and a new machine blueprint lands in a
    ``routes/taches_*.py`` file by the house convention. (Note that
    ``routes/tasks.py`` — the web task list, mounted under ``/taches`` — is
    ``web``: the match is on the module, never on the URL.)
    """
    name = import_name or ""
    head = name.split(".", 1)[0]
    if head == "dav":
        return "dav"
    if name.startswith("routes.taches_"):
        return "cron"
    if head == "mcp":
        return "mcp"
    return "web"


def _request_via() -> str:
    try:
        from flask import current_app, has_request_context, request
    except Exception:  # pragma: no cover — Flask is a hard dependency
        return "script"
    if not has_request_context():
        return "script"
    blueprint = request.blueprint
    bp = current_app.blueprints.get(blueprint) if blueprint else None
    return via_for_blueprint_module(bp.import_name if bp is not None else "")


def current_via() -> str:
    """The path writing now: the explicit override, else the request's."""
    override = _OVERRIDE.get()
    if override is not None:
        return override[0]
    return _request_via()


def current_tool() -> str:
    """The MCP tool writing now, or ``''`` outside a declared tool call."""
    override = _OVERRIDE.get()
    return override[1] if override is not None else ""


@contextlib.contextmanager
def writing_via(via: str, *, tool: str = "") -> Iterator[None]:
    """Declare the writer for the block, and open a fresh commit record.

    Nested blocks override and restore. The reset runs in ``finally``, so
    an exception inside the block never leaves the override behind for the
    next request served by the same thread. Also in ``finally``: the
    commits a nested block noted are appended to the enclosing block's
    record — the exception path is precisely the one where the outer reader
    must still see them.
    """
    if via not in VALID_VIA:
        raise ValueError(f"unknown provenance via: {via!r}")
    enclosing = _COMMITS.get()
    inner: list[tuple[str, str, bool]] = []
    override_token = _OVERRIDE.set((via, str(tool or "")))
    commits_token = _COMMITS.set(inner)
    try:
        yield
    finally:
        _COMMITS.reset(commits_token)
        _OVERRIDE.reset(override_token)
        if enclosing is not None:
            enclosing.extend(inner)


def update_fields(now: datetime) -> dict:
    """The stamp of ONE write, for a partial ``update()`` or a spread.

    ``updated_at``, a fresh ``etag``, ``updated_via`` — and, when the
    connector is the writer, ``mcp_updated_at``. Absent otherwise, never
    ``None``: on a partial update an absent key leaves the stored value
    alone, which is exactly what makes the field sticky.
    """
    via = current_via()
    fields = {
        "updated_at": now,
        "etag": str(uuid.uuid4()),
        "updated_via": via,
    }
    if via == "mcp":
        fields["mcp_updated_at"] = now
    return fields


def create_fields(now: datetime) -> dict:
    """The stamp of a CREATION, for a document built as a dict literal.

    :func:`update_fields` plus ``created_at`` and ``created_via`` (the path
    actually writing). A creator that merges caller data carrying its own
    ``created_via`` uses :func:`stamp_create` instead, which honours it.
    """
    fields = update_fields(now)
    fields["created_at"] = now
    fields["created_via"] = fields["updated_via"]
    return fields


def stamp_update(doc: dict, now: datetime) -> dict:
    """Stamp a full document about to be ``set()`` — in place; returns it.

    Never touches ``created_*`` and never removes ``mcp_updated_at``: a
    merged document keeps the value it carried.
    """
    doc.update(update_fields(now))
    return doc


def stamp_create(
    doc: dict, now: datetime, *, created_at: Optional[datetime] = None,
) -> dict:
    """Stamp a document about to be created — in place; returns it.

    ``created_at``/``updated_at``/``etag`` plus both vias. ``created_at`` is
    *now* unless the caller passes the one it deliberately preserves (a
    creator that keeps a client-supplied creation instant says so at the
    call site, never implicitly here). An explicit, VALID ``created_via``
    already in *doc* is kept (the connector's creators have always named
    themselves); anything else — absent, empty, or a value outside
    :data:`VALID_VIA` — is replaced by the path actually writing.
    ``updated_via`` is always the path actually writing.
    """
    explicit = doc.get("created_via")
    doc.update(update_fields(now))
    doc["created_at"] = created_at or now
    doc["created_via"] = (
        explicit if explicit in VALID_VIA else doc["updated_via"]
    )
    return doc


def note_commit(collection: str, doc_id: str, *, idempotent: bool = False) -> None:
    """Record a committed ``collection/doc_id`` write inside ``writing_via``.

    ``idempotent=True`` records deterministic-id ensures separately so they do
    not block safe retries via :func:`committed_writes`. No-op outside a block.
    """
    commits = _COMMITS.get()
    if commits is not None:
        commits.append((str(collection), str(doc_id or ""), bool(idempotent)))


def committed_writes() -> tuple[tuple[str, str], ...]:
    """The commits noted so far in the innermost :func:`writing_via` block
    — those a retry would REPEAT (the idempotent ones are left out).

    A copy: a reader can never edit the record. Empty outside a block.
    """
    commits = _COMMITS.get()
    if commits is None:
        return ()
    return tuple((c, i) for c, i, idem in commits if not idem)


def idempotent_writes() -> tuple[tuple[str, str], ...]:
    """The commits noted with ``idempotent=True`` in the innermost block."""
    commits = _COMMITS.get()
    if commits is None:
        return ()
    return tuple((c, i) for c, i, idem in commits if idem)
