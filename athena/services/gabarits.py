"""Shared gabarit generation facade (slots, fill, and Storage save).

Re-exports the read-only field resolution half from ``services.gabarit_champs``
and handles ``fill_docx`` plus ``save_generated`` into role-resolved system
folders (never falling back to dossier root). Raises :class:`GenerationRefused`
with stable reason codes (note: ``save_uncertain`` means the write outcome is unknown).
"""

from __future__ import annotations

import io
from datetime import date
from typing import Mapping, Optional

from werkzeug.utils import secure_filename

from models import concurrency
from models.document import projet_document_name, upload_document
from models.folder import (
    SYSTEM_FOLDER_NAMES,
    SYSTEM_ROLE_FACTURES,
    SYSTEM_ROLE_PROJETS,
    ensure_system_folder,
)
from services.gabarit_champs import (  # re-exported: listed in __all__ below
    AUTO_MAX_CHARS,
    BLOC_MAX_CHARS,
    BLOCS_MAX_ITEMS,
    BLOCS_TOTAL_MAX_CHARS,
    CHAMP_MANUEL_MAX_CHARS,
    CHAMPS_MANUELS_MAX_ITEMS,
    DOSSIER_NOT_FOUND,
    FIELD_PREFIX,
    MANUAL_MAX_CHARS,
    MULTILINE_MAX_CHARS,
    ConnectorValues,
    GenerationRefused,
    Inventory,
    InventoryField,
    SlotResolution,
    dossier_parties,
    field_ceiling,
    field_inventory,
    form_fields,
    passthrough_fields,
    resolve_auto_values,
    resolve_slots,
    values_for_connector,
    values_from_submission,
)
from utils import storage_identity
from utils.docx_fill import DocxFillError, fill_docx
from utils.logging_setup import log_unexpected
from utils.tracing_setup import span

__all__ = [
    "AUTO_MAX_CHARS",
    "BLOC_MAX_CHARS",
    "BLOCS_MAX_ITEMS",
    "BLOCS_TOTAL_MAX_CHARS",
    "CHAMP_MANUEL_MAX_CHARS",
    "CHAMPS_MANUELS_MAX_ITEMS",
    "DOSSIER_NOT_FOUND",
    "FACTURES",
    "FACTURES_UNAVAILABLE",
    "FIELD_PREFIX",
    "FILL_ERROR",
    "MANUAL_MAX_CHARS",
    "MULTILINE_MAX_CHARS",
    "PROJETS",
    "PROJETS_UNAVAILABLE",
    "TEMPLATE_FILE_UNAVAILABLE",
    "TEMPLATE_INVALID",
    "ConnectorValues",
    "dossier_parties",
    "ensure_role_folder",
    "ensure_projets",
    "field_ceiling",
    "field_inventory",
    "fill",
    "form_fields",
    "generated_from",
    "GenerationRefused",
    "Inventory",
    "InventoryField",
    "output_names",
    "passthrough_fields",
    "projet_names",
    "resolve_auto_values",
    "resolve_slots",
    "save_generated",
    "save_into_projets",
    "SlotResolution",
    "values_for_connector",
    "values_from_submission",
]

TEMPLATE_FILE_UNAVAILABLE = (
    "Le fichier du gabarit est introuvable. Téléversez-le à nouveau."
)
TEMPLATE_INVALID = "Le gabarit est invalide et n'a pas pu être rempli."
FILL_ERROR = "Erreur lors de la génération. Veuillez réessayer."
PROJETS_UNAVAILABLE = "Le dossier « Projets » est indisponible. Réessayez."
FACTURES_UNAVAILABLE = "Le dossier « Factures » est indisponible. Réessayez."


def fill(
    docx_bytes: bytes,
    values: Mapping[str, str],
    *,
    rich_values: Optional[Mapping[str, str]] = None,
    template_id: str = "",
) -> tuple[bytes, list[str]]:
    """Fill *docx_bytes* and return ``(filled_bytes, demoted_rich_keys)``."""
    report: dict = {}
    try:
        with span("template.fill", template_id=template_id,
                  field_count=len(values)):
            filled = fill_docx(
                docx_bytes, dict(values),
                rich_values=dict(rich_values) if rich_values else None,
                report=report,
            )
    except DocxFillError as exc:
        raise GenerationRefused("template_invalid", TEMPLATE_INVALID) from exc
    except Exception as exc:
        log_unexpected("template fill failed", template_id=template_id)
        raise GenerationRefused("fill_error", FILL_ERROR) from exc
    return filled, list(report.get("demoted", []))


# ── 6. Names and save ────────────────────────────────────────────────────


def output_names(
    template: dict, dossier: Optional[dict], today: date, *, lang: str = "fr"
) -> tuple[str, str]:
    """``(display_name, filename)`` of a generated document:
    ``"REF - YYYY-MM-DD - Projet Nom"`` and its safe ``.docx`` filename."""
    base = template.get("name", "Gabarit")
    if lang == "en":
        base = f"{base} (EN)"
    return projet_names(dossier, base, today)


def projet_names(
    dossier: Optional[dict], name: str, today: date
) -> tuple[str, str]:
    """``(display_name, filename)`` of a « projet » named *name*:
    ``"REF - YYYY-MM-DD - Projet Nom"`` and its safe ``.docx`` filename
    (``projet_{date}.docx`` when the name sanitizes to nothing — an
    accent-only title)."""
    reference = (dossier or {}).get("file_number", "")
    display = projet_document_name(reference, name, today)
    out_name = secure_filename(f"{display}.docx")
    if not out_name.lower().endswith(".docx"):
        out_name = f"projet_{today.isoformat()}.docx"
    return display, out_name


def generated_from(template: dict, *, lang: str = "fr") -> str:
    """The machine provenance a generated document carries (``genere_depuis``)."""
    if lang == "en":
        return (
            f"Généré depuis le gabarit «{template.get('name', '')}» "
            f"v{template.get('en_version', 1)} (EN)"
        )
    return (f"Généré depuis le gabarit «{template.get('name', '')}» "
            f"v{template.get('version', 1)}")


def save_into_projets(
    *,
    template: dict,
    dossier: dict,
    filled: bytes,
    uid: str,
    today: date,
    lang: str = "fr",
) -> dict:
    """Validate *uid* then save *filled* into *dossier*'s « Projets » folder."""
    lang_kw = {"lang": "en"} if lang == "en" else {}
    display, out_name = output_names(template, dossier, today, **lang_kw)
    doc, _folder = save_generated(
        dossier=dossier, filled=filled, uid=uid,
        display_name=display, filename=out_name,
        category=template.get("category", "autre"),
        genere_depuis=generated_from(template, **lang_kw),
        tags=("gabarit",),
    )
    return doc


class _SystemFolderChoice:
    """Sentinel for a system folder role; compare by identity (``PROJETS``, ``FACTURES``)."""

    __slots__ = ("role",)

    def __init__(self, role: str) -> None:
        if role not in SYSTEM_FOLDER_NAMES:
            raise ValueError(f"unknown system folder role: {role!r}")
        self.role = role

    def __repr__(self) -> str:
        return f"<system folder {self.role}>"


PROJETS = _SystemFolderChoice(SYSTEM_ROLE_PROJETS)
FACTURES = _SystemFolderChoice(SYSTEM_ROLE_FACTURES)

_UNAVAILABLE_MESSAGES = {
    SYSTEM_ROLE_PROJETS: PROJETS_UNAVAILABLE,
    SYSTEM_ROLE_FACTURES: FACTURES_UNAVAILABLE,
}


def ensure_role_folder(dossier_id: str, role: str) -> dict:
    """Ensure system folder for *role* exists or raise :class:`GenerationRefused` (never root fallback)."""
    folder, errors = ensure_system_folder(dossier_id, role)
    if folder is None:
        fallback = _UNAVAILABLE_MESSAGES.get(role) or (
            f"Le dossier « {SYSTEM_FOLDER_NAMES[role]} » est indisponible. "
            "Réessayez.")
        raise GenerationRefused(
            f"{role}_unavailable", errors[0] if errors else fallback)
    return folder


def ensure_projets(dossier_id: str) -> dict:
    """*dossier_id*'s « Projets » system folder — by its ROLE, created on
    first use — or :class:`GenerationRefused` (``projets_unavailable``):
    never a silent fall back to the dossier root."""
    return ensure_role_folder(dossier_id, SYSTEM_ROLE_PROJETS)


def save_generated(
    *,
    dossier: dict,
    filled: bytes,
    uid: str,
    display_name: str,
    filename: str,
    category: str,
    genere_depuis: str,
    category_source: str = "juriste",
    tags: tuple = (),
    document_date: Optional[object] = None,
    folder: object = PROJETS,
    generated_from_invoice: Optional[dict] = None,
) -> tuple[dict, Optional[dict]]:
    """Validate *uid*, ensure target folder, upload generated .docx, and return ``(document, folder)``.

    Raises :class:`GenerationRefused` (``save_uncertain`` when the write
    outcome could not be verified on re-read).
    """
    try:
        uid = storage_identity.require_uid(uid)
    except storage_identity.StorageIdentityUnavailable as exc:
        raise GenerationRefused("save_failed", storage_identity.public_message(exc)) from exc
    dossier_id = dossier.get("id", "")
    if isinstance(folder, _SystemFolderChoice):
        target = ensure_role_folder(dossier_id, folder.role)
    else:
        target = folder if isinstance(folder, dict) else None
    metadata = {
        "category": category or "autre",
        "folder_id": (target or {}).get("id"),
        "display_name": display_name,
        "genere_depuis": genere_depuis,
        "tags": list(tags),
    }
    if document_date is not None:
        metadata["document_date"] = document_date
    # Pass only when set to preserve call signatures for non-invoice writers.
    link = ({"generated_from_invoice": generated_from_invoice}
            if generated_from_invoice is not None else {})
    doc, errors = upload_document(
        dossier_id=dossier_id,
        dossier_file_number=dossier.get("file_number", ""),
        file_stream=io.BytesIO(filled),
        filename=filename,
        file_size=len(filled),
        metadata=metadata,
        user_id=uid,
        category_source=category_source,
        **link,
    )
    if doc is None and concurrency.is_outcome_uncertain(errors):
        # NOT « nothing was written »: the document MAY be filed.
        raise GenerationRefused(
            "save_uncertain", concurrency.WRITE_OUTCOME_UNCERTAIN_ERROR)
    if errors or doc is None:
        raise GenerationRefused(
            "save_failed", errors[0] if errors else FILL_ERROR)
    return doc, target
