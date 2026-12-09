"""Check template renames against source dossiers' identifiers.

A gabarit name prints into generated filenames, so renames are checked against
the identifiers of every dossier recorded in ``source_dossier_id`` / version
history. Fail-closed: raises :class:`NameCheckUnavailable` on unreadable stores.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Mapping

from models import doc_template as doc_template_model
from models.dossier import get_dossier_strict
from services import docx_identifiers as identifiers_service
from utils.cabinet import cabinet_dict
from utils.docx_leak_scan import LeakScanError, fold_key, text_residues

__all__ = ["NameCheck", "NameCheckUnavailable", "check_rename"]


class NameCheckUnavailable(Exception):
    """The check could not read everything it needs. French message."""

    def __init__(self, message: str) -> None:
        self.message = message
        super().__init__(message)


@dataclass(frozen=True)
class NameCheck:
    """Result of :func:`check_rename`."""

    performed: bool
    dossier_ids: tuple[str, ...] = ()
    missing_dossier_ids: tuple[str, ...] = ()
    residues: tuple[str, ...] = ()
    accepted: tuple[str, ...] = ()
    unused_accept: tuple[str, ...] = ()


_UNREADABLE = (
    "Le contrôle du nom n'a pas pu lire le dossier source de ce gabarit : "
    "réessayez dans un instant."
)


def check_rename(
    template: Mapping, name: str, *, accept: Iterable[str] = (),
) -> NameCheck:
    """Check *name* — the name *template* would take — against the
    identifiers of every dossier its files came from. Raises
    :class:`NameCheckUnavailable` when anything it needs is unreadable."""
    accept = [a for a in accept if isinstance(a, str)]
    try:
        sources = doc_template_model.template_source_dossier_ids(dict(template))
    except doc_template_model.TemplateReadError as exc:
        raise NameCheckUnavailable(_UNREADABLE) from exc
    if not sources:
        return NameCheck(performed=False)

    checked: list[str] = []
    missing: list[str] = []
    identifiers: list[str] = []
    firm = cabinet_dict()
    for dossier_id in sources:
        try:
            dossier = get_dossier_strict(dossier_id)
        except Exception as exc:
            raise NameCheckUnavailable(_UNREADABLE) from exc
        if dossier is None:
            missing.append(dossier_id)
            continue
        try:
            identifiers += identifiers_service.dossier_identifiers(
                dossier, firm=firm)
        except identifiers_service.IdentifiersUnavailable as exc:
            raise NameCheckUnavailable(exc.message) from exc
        checked.append(dossier_id)
    if not checked:
        return NameCheck(performed=False, missing_dossier_ids=tuple(missing))

    try:
        found = text_residues(name, identifiers, accept=accept)
    except LeakScanError as exc:
        raise NameCheckUnavailable(exc.message) from exc
    found_keys = {fold_key(s) for s in found.residues + found.accepted}
    unused = tuple(a for a in accept if fold_key(a) not in found_keys)
    return NameCheck(
        performed=True,
        dossier_ids=tuple(checked),
        missing_dossier_ids=tuple(missing),
        residues=found.residues,
        accepted=found.accepted,
        unused_accept=unused,
    )
