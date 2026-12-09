"""Web-form optimistic concurrency helpers (Architecture Rule 7).

Edit forms submit ``expected_etag``. Absent fields stay on the legacy
unchecked path; malformed values abort 400. Stale refusals re-read the
current record, replace ``etag`` with the current one for intentional
overwrite, and show timestamp only (never writer attribution, since maintenance
scripts can rotate etags without stamping ``updated_via``).
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Callable, Optional

from flask import abort, make_response, request

from tz import to_mtl
from utils.format_fr import format_date_fr
from utils.logging_setup import log_unexpected

FIELD = "expected_etag"

_ETAG_SHAPE = re.compile(r"[0-9A-Za-z-]{0,64}")

MALFORMED_MESSAGE = (
    "Requête invalide : la version de l'élément transmise par le "
    "formulaire est illisible. Rien n'a été enregistré — rechargez la "
    "page, puis refaites la modification."
)


def submitted_etag(field: str = FIELD) -> Optional[str]:
    """Return submitted ``expected_etag`` (``None`` if absent), or abort 400 if malformed."""
    raw = request.form.get(field)
    if raw is None:
        return None
    if not _ETAG_SHAPE.fullmatch(raw):
        response = make_response(MALFORMED_MESSAGE, 400)
        response.mimetype = "text/plain"
        abort(response)
    return raw


NOTHING_SAVED = (
    "Vos changements n'ont pas été enregistrés : ils sont conservés "
    "ci-dessous."
)


def split_stale(errors: Optional[list[str]]) -> tuple[bool, list[str]]:
    """Separate concurrency refusal from validation errors."""
    from models import concurrency

    errors = list(errors or [])
    stale = concurrency.is_stale(errors)
    return stale, [e for e in errors if e != concurrency.STALE_ETAG_ERROR]


def resolve_refusal(
    errors: Optional[list[str]],
    *,
    submitted: Optional[str],
    reread: Callable[[], Optional[dict]],
    compare_url: str = "",
    note: str = "",
    outcome: str = NOTHING_SAVED,
) -> tuple[list[str], Optional[dict], Optional[str]]:
    """Return ``(errors_to_print, conflict_context, etag_for_re_render)`` on refusal."""
    stale, others = split_stale(errors)
    if not stale:
        return others, None, submitted
    try:
        current = reread()
    except Exception:
        log_unexpected("edit conflict: current version unreadable")
        current = None
    conflict = conflict_context(
        current, compare_url=compare_url, note=note, outcome=outcome
    )
    return others, conflict, conflict["etag"]


def _when(value: object) -> str:
    if not isinstance(value, datetime):
        return ""
    local = to_mtl(value)
    return f"{format_date_fr(local.date())} à {local:%H} h {local:%M}"


def conflict_context(
    current: Optional[dict],
    *,
    compare_url: str = "",
    note: str = "",
    outcome: str = NOTHING_SAVED,
) -> dict:
    """Build conflict banner dict preformatted in Montréal time; empty etag forces re-refusal if unreadable."""
    from models import concurrency

    current = current or {}
    return {
        "etag": concurrency.etag_of(current),
        "updated_at_display": _when(current.get("updated_at")),
        "compare_url": compare_url,
        "note": note,
        "outcome": outcome,
    }
