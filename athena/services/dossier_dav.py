"""Dossier DavX5 visibility orchestration: drain on closing, restore on reopening, and resync.

- :func:`dav_member_ids`: strict membership read (tasks, confirmed hearings, notes incl. analyse).
- :func:`apply_dav_visibility`: idempotent tombstone add/remove + CTag bump in final chunk.
- :func:`run_status_transition`: pre-reads members fail-closed before committing status;
  post-commit visibility failures never raise (reported via ``dav.complete=False``).
- :func:`resync_dossier_dav_visibility`: re-applies visibility for current stored status.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Callable, Iterable, Optional

from dav.sync import (
    ACTIVE_DOSSIER_STATUSES,
    collection_for,
    record_tombstones_bulk,
    remove_tombstones_bulk,
)
from models import dossier as dossier_model
from models import hearing as hearing_model
from models import note as note_model
from models import provenance
from models import task as task_model
from utils.logging_setup import log_dossier_event, log_unexpected
from utils.tracing_setup import span

# Directions — what a visibility write does to the collection.
DRAIN = "drain"
RESTORE = "restore"
NONE = "none"

# Machine-stable reason codes (logs, reports — the caller maps them to
# French; never shown as such).
ERR_MEMBERS_UNREADABLE = "members_unreadable"
ERR_MEMBERS_REREAD_FAILED = "members_reread_failed"
ERR_WRITE_FAILED = "write_failed"
ERR_STATUS_UNVERIFIED = "status_unverified"
ERR_STATUS_MOVING = "status_moving"
ERR_DOSSIER_UNREADABLE = "dossier_unreadable"
ERR_DOSSIER_NOT_FOUND = "dossier_not_found"

# The refusal of a transition whose members could not be read — returned
# BEFORE the commit, so « rien n'a été enregistré » is true.
MEMBERS_UNREADABLE_ERROR = (
    "Les tâches, les notes et les audiences du dossier n'ont pas pu être "
    "lues pour mettre le téléphone à jour : rien n'a été enregistré. "
    "Réessayez dans un instant."
)


class DavMembersUnreadable(Exception):
    """A strict membership read failed — the members are UNKNOWN, never
    « none ». The original exception is chained (``__cause__``)."""


@dataclass(frozen=True)
class DavVisibility:
    """What a visibility write did.

    ``direction`` — :data:`DRAIN`, :data:`RESTORE` or :data:`NONE`;
    ``status`` — the status the visibility was applied for (``""`` when none
    was); ``resources`` — how many member ids the write covered;
    ``ctag_bumped`` — the final chunk (which carries the bump) committed;
    ``complete`` — every write the direction requires is committed (a
    :data:`NONE` direction is complete by definition); ``error`` — a
    reason code when not complete, ``""`` otherwise.
    """

    direction: str
    status: str = ""
    resources: int = 0
    ctag_bumped: bool = False
    complete: bool = True
    error: str = ""


@dataclass(frozen=True)
class StatusTransition:
    """The outcome of :func:`run_status_transition`.

    ``errors`` non-empty means NOTHING was written — neither the status nor
    any DAV marker (the refusal of an unreadable membership, or the commit's
    own refusal). Otherwise ``doc`` is what the commit returned and ``dav``
    says what the phone will see — ``dav.complete`` False means the status
    IS written but the phone is not (yet) in step: offer the resync.
    """

    doc: Optional[dict]
    errors: list[str] = field(default_factory=list)
    dav: DavVisibility = field(default_factory=lambda: DavVisibility(NONE))


def _require_dossier_id(dossier_id: object) -> None:
    # Blank dossier_id would trigger whole-collection queries in list_*_strict.
    if not isinstance(dossier_id, str) or not dossier_id.strip():
        raise ValueError("a dossier's DAV visibility needs its dossier id")


def is_active(status: object) -> bool:
    """Whether a dossier in *status* has its collection on the phone."""
    return status in ACTIVE_DOSSIER_STATUSES


def planned_direction(
    old_status: Optional[str], new_status: str, *, reconcile_always: bool
) -> str:
    """Return DRAIN, RESTORE, or NONE (reconcile_always or unknown old_status applies target)."""
    target = RESTORE if is_active(new_status) else DRAIN
    if reconcile_always or old_status is None:
        return target
    if is_active(old_status) == is_active(new_status):
        return NONE
    return target


def _ordered_unique(ids: Iterable[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for rid in ids:
        if rid and rid not in seen:
            seen.add(rid)
            out.append(rid)
    return out


def dav_member_ids(dossier_id: str) -> list[str]:
    """Strict read of ``/dav/dossier-{id}/`` member IDs (hearings, tasks, notes)."""
    _require_dossier_id(dossier_id)
    try:
        hearings = hearing_model.list_hearings_strict(
            dossier_id, include_unconfirmed=False)
        tasks = task_model.list_tasks_strict(dossier_id)
        notes = note_model.list_notes_strict(dossier_id, include_analyse=True)
    except Exception as exc:
        raise DavMembersUnreadable(dossier_id) from exc
    return _ordered_unique(
        str(row.get("id") or "") for row in (*hearings, *tasks, *notes)
    )


def apply_dav_visibility(
    dossier_id: str, status: str, member_ids: Iterable[str]
) -> DavVisibility:
    """Idempotently add or remove tombstones for *member_ids* and bump CTag."""
    _require_dossier_id(dossier_id)
    ids = _ordered_unique(member_ids)
    sync_name = collection_for(dossier_id)
    if is_active(status):
        remove_tombstones_bulk(sync_name, ids, bump=True)
        direction = RESTORE
    else:
        record_tombstones_bulk(sync_name, ids, bump=True)
        direction = DRAIN
    return DavVisibility(
        direction=direction, status=status, resources=len(ids),
        ctag_bumped=True, complete=True,
    )


def _settle(dossier_id: str, status: str, pre_ids: list[str],
            *, attempts: int = 2) -> DavVisibility:
    """Apply post-commit visibility and re-verify stored status (never raises)."""
    applied_status = status
    for attempt in range(attempts):
        drain = not is_active(applied_status)
        reread_ok = True
        try:
            ids = dav_member_ids(dossier_id)
        except DavMembersUnreadable:
            log_unexpected("dossier dav members re-read failed",
                           dossier_id=dossier_id)
            ids, reread_ok = [], False
        if drain:
            ids = _ordered_unique([*pre_ids, *ids])
        try:
            with span("dossier.dav_visibility", dossier_id=dossier_id,
                      direction=DRAIN if drain else RESTORE,
                      resource_count=len(ids)):
                result = apply_dav_visibility(dossier_id, applied_status, ids)
        except Exception:
            log_unexpected("dossier dav visibility write failed",
                           dossier_id=dossier_id)
            return DavVisibility(
                direction=DRAIN if drain else RESTORE, status=applied_status,
                resources=len(ids), ctag_bumped=False, complete=False,
                error=ERR_WRITE_FAILED,
            )
        if drain and not reread_ok:
            result = DavVisibility(
                direction=result.direction, status=applied_status,
                resources=result.resources, ctag_bumped=True,
                complete=False, error=ERR_MEMBERS_REREAD_FAILED,
            )
        try:
            stored = dossier_model.get_dossier_strict(dossier_id)
        except Exception:
            log_unexpected("dossier dav visibility: status re-read failed",
                           dossier_id=dossier_id)
            return DavVisibility(
                direction=result.direction, status=applied_status,
                resources=result.resources, ctag_bumped=True,
                complete=False, error=result.error or ERR_STATUS_UNVERIFIED,
            )
        if stored is None:
            # Deleted meanwhile: its sync state is torn down with it
            # (routes/dossiers.dossier_delete), nothing is left to show.
            return result
        stored_status = str(stored.get("status") or "")
        if is_active(stored_status) == is_active(applied_status):
            return result
        applied_status = stored_status
        pre_ids = []
    return DavVisibility(
        direction=RESTORE if is_active(applied_status) else DRAIN,
        status=applied_status, resources=0, ctag_bumped=True,
        complete=False, error=ERR_STATUS_MOVING,
    )


def _report_incomplete(dossier_id: str, dav: DavVisibility) -> None:
    if not dav.complete:
        log_dossier_event(
            "dossier_dav_visibility_incomplete", dossier_id,
            level=logging.ERROR, via=provenance.current_via(),
            dav_direction=dav.direction, dav_resources=dav.resources,
            dav_ctag_bumped=dav.ctag_bumped, reason=dav.error,
        )


def run_status_transition(
    dossier_id: str,
    old_status: Optional[str],
    new_status: str,
    commit: Optional[Callable[[], tuple[Optional[dict], list[str]]]],
    *,
    reconcile_always: bool,
) -> StatusTransition:
    """Pre-read DAV members fail-closed, run *commit*, then settle post-commit DAV visibility."""
    _require_dossier_id(dossier_id)
    direction = planned_direction(
        old_status, new_status, reconcile_always=reconcile_always)
    pre_ids: list[str] = []
    if direction != NONE:
        try:
            pre_ids = dav_member_ids(dossier_id)
        except DavMembersUnreadable:
            log_unexpected("dossier dav members unreadable — transition refused",
                           dossier_id=dossier_id)
            return StatusTransition(
                doc=None, errors=[MEMBERS_UNREADABLE_ERROR],
                dav=DavVisibility(direction=direction, complete=False,
                                  error=ERR_MEMBERS_UNREADABLE),
            )

    doc: Optional[dict] = None
    if commit is not None:
        doc, errors = commit()
        if errors:
            return StatusTransition(doc=None, errors=list(errors),
                                    dav=DavVisibility(NONE))

    committed = str((doc or {}).get("status") or new_status)
    direction = planned_direction(
        old_status, committed, reconcile_always=reconcile_always)
    if direction == NONE:
        dav = DavVisibility(NONE, status=committed)
    else:
        dav = _settle(dossier_id, committed, pre_ids)

    if old_status != committed:
        log_dossier_event(
            "dossier_status_changed", dossier_id,
            via=provenance.current_via(),
            status_from=old_status or "", status_from_known=old_status is not None,
            status_to=committed, dav_direction=dav.direction,
            dav_resources=dav.resources, dav_complete=dav.complete,
        )
    _report_incomplete(dossier_id, dav)
    return StatusTransition(doc=doc, errors=[], dav=dav)


def resync_dossier_dav_visibility(dossier_id: str) -> DavVisibility:
    """Re-apply DAV visibility for the dossier's current stored status (never raises)."""
    _require_dossier_id(dossier_id)
    try:
        dossier = dossier_model.get_dossier_strict(dossier_id)
    except Exception:
        log_unexpected("dossier dav resync: dossier unreadable",
                       dossier_id=dossier_id)
        dav = DavVisibility(NONE, complete=False, error=ERR_DOSSIER_UNREADABLE)
        _report_incomplete(dossier_id, dav)
        return dav
    if dossier is None:
        return DavVisibility(NONE, complete=False, error=ERR_DOSSIER_NOT_FOUND)
    status = str(dossier.get("status") or "")
    try:
        pre_ids = dav_member_ids(dossier_id)
    except DavMembersUnreadable:
        log_unexpected("dossier dav resync: members unreadable",
                       dossier_id=dossier_id)
        dav = DavVisibility(RESTORE if is_active(status) else DRAIN,
                            status=status, complete=False,
                            error=ERR_MEMBERS_UNREADABLE)
        _report_incomplete(dossier_id, dav)
        return dav
    dav = _settle(dossier_id, status, pre_ids)
    log_dossier_event(
        "dossier_dav_resynced", dossier_id, via=provenance.current_via(),
        dav_direction=dav.direction, dav_resources=dav.resources,
        dav_complete=dav.complete,
    )
    _report_incomplete(dossier_id, dav)
    return dav
