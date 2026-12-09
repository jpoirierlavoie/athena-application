"""Copy an administration dépense's pièce justificative into its dossier.

Files a copy into ``Mandat › Déboursés`` (found by role, never dossier root)
while leaving the firm-level receipt untouched. Validates ``require_uid``,
admissibility (standing dossier-linked ``dépense``), strict duplicate lookup,
and source MD5 before creating the folder or copying. ``INCERTAINE`` denotes
an unverified post-commit ingestion outcome (never reported as refused).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from firebase_admin import storage

from models import admin_ledger, concurrency
from models.document import (
    ALLOWED_EXTENSIONS,
    find_receipt_copies,
    ingest_blob_as_document,
)
from models.dossier import get_dossier_strict
from models.folder import SYSTEM_ROLE_DEBOURSES, ensure_system_folder, get_folder
from utils import storage_identity
from utils.logging_setup import log_admin_ledger_event, log_unexpected

KIND_ADMISSIBLE = "dépense"
STATUT_ANNULEE = "annulée"
DOCUMENT_CATEGORY = "déboursé"
DOCUMENT_TAG = "pièce_justificative"

VERSEE = "versee"
DEJA = "deja"
INADMISSIBLE = "inadmissible"
REFUSEE = "refusee"
INCERTAINE = "incertaine"

REASON_DOSSIER_INTROUVABLE = "dossier_introuvable"
REASON_RECU_MODIFIE = "recu_modifie"
REASON_INCERTAIN = "incertain"

MSG_INADMISSIBLE = (
    "Seule une dépense liée à un dossier et munie d'une pièce justificative "
    "peut en verser une copie au dossier. Rien n'a été versé."
)
MSG_ENTRY_NOT_FOUND = "Écriture introuvable. Rien n'a été versé."
MSG_READ_FAILED = (
    "Lecture impossible pour le moment — réessayez. Rien n'a été versé."
)
MSG_DOSSIER_NOT_FOUND = (
    "Le dossier de cette écriture est introuvable. Rien n'a été versé."
)
MSG_RECEIPT_UNREADABLE = (
    "La pièce justificative de l'écriture n'a pas pu être lue — réessayez. "
    "Rien n'a été versé."
)
MSG_RECEIPT_CHANGED = (
    "La pièce justificative a changé pendant le versement — rechargez la "
    "page, puis réessayez. Rien n'a été versé."
)


@dataclass
class Versement:
    """Outcome of copying a receipt into a dossier."""

    document: Optional[dict]
    errors: list[str] = field(default_factory=list)
    code: str = REFUSEE
    reason: str = ""


def admissible(entry: Optional[dict]) -> bool:
    """True when *entry* is a standing dossier-linked ``dépense`` carrying a receipt."""
    if not isinstance(entry, dict):
        return False
    return (
        entry.get("kind") == KIND_ADMISSIBLE
        and isinstance(entry.get("dossier_id"), str)
        and bool(entry.get("dossier_id"))
        and isinstance(entry.get("receipt_storage_path"), str)
        and bool(entry.get("receipt_storage_path"))
        and not entry.get("reversed_by_id")
        and entry.get("status") != STATUT_ANNULEE
    )


def copie_du_recu(copies, dossier_id: str, md5: str) -> Optional[dict]:
    """Return existing copy matching *dossier_id* and *md5* (empty *md5* matches legacy receipts)."""
    for doc in copies or ():
        if doc.get("dossier_id") != dossier_id:
            continue
        if not md5 or doc.get("source_receipt_md5") == md5:
            return doc
    return None


def etat_des_copies(entry: dict) -> Optional[dict]:
    """Display-only copy status for an entry page (fail-open ``None`` on read error)."""
    if not entry.get("receipt_storage_path"):
        return {"courante": None, "dans_debourses": False, "autres": [],
                "remplacees": []}
    try:
        copies = find_receipt_copies(entry.get("id") or "")
    except Exception:
        log_unexpected("admin: receipt copies read failed",
                       transaction_id=entry.get("id"))
        return None
    dossier_id = entry.get("dossier_id") or ""
    md5 = str(entry.get("receipt_md5") or "")
    courante = copie_du_recu(copies, dossier_id, md5) if dossier_id else None
    dans_debourses = False
    if courante is not None and courante.get("folder_id"):
        folder = get_folder(dossier_id, courante["folder_id"])   # fail-open
        dans_debourses = bool(
            folder and folder.get("system_role") == SYSTEM_ROLE_DEBOURSES)
    autres, vus = [], set()
    for doc in copies:
        other = doc.get("dossier_id") or ""
        if not other or other == dossier_id or other in vus:
            continue
        vus.add(other)
        autres.append({
            "document_id": doc.get("id") or "",
            "dossier_file_number": doc.get("dossier_file_number") or "",
        })
    remplacees = [
        {"document_id": doc["id"],
         "dossier_file_number": doc.get("dossier_file_number") or ""}
        for doc in copies
        if md5 and dossier_id
        and doc.get("dossier_id") == dossier_id
        and doc.get("source_receipt_md5") != md5
        and isinstance(doc.get("id"), str) and doc.get("id")
    ]
    return {"courante": courante, "dans_debourses": dans_debourses,
            "autres": autres, "remplacees": remplacees}


def dossier_introuvable(entry: dict) -> bool:
    """Display-only check: True only if dossier is confirmed absent (fail-open False)."""
    dossier_id = entry.get("dossier_id")
    if not isinstance(dossier_id, str) or not dossier_id:
        return False
    try:
        return get_dossier_strict(dossier_id) is None
    except Exception:
        log_unexpected("admin: receipt copy dossier read failed",
                       transaction_id=entry.get("id"))
        return False


def _document_filename(entry: dict) -> str:
    """The copy's file name: the receipt's own when documents accept its
    extension, else the base name of the firm-level object (whose extension
    is the one ``api_recu`` validated)."""
    for candidate in (
        str(entry.get("receipt_filename") or ""),
        str(entry.get("receipt_storage_path") or "").rsplit("/", 1)[-1],
    ):
        if "." in candidate:
            ext = "." + candidate.rsplit(".", 1)[1].lower()
            if ext in ALLOWED_EXTENSIONS and candidate.rsplit(".", 1)[0]:
                return candidate
    return ""


def _refus(
    message: str, code: str = REFUSEE, *,
    tx_id: Optional[str] = None, reason: Optional[str] = None,
) -> Versement:
    if reason is not None:
        log_admin_ledger_event(
            "admin_receipt_filed", "refused", transaction_id=tx_id,
            reason=reason,
        )
    return Versement(None, [message], code, reason or "")


def verser_recu_au_dossier(
    tx_id: str, uid: str, *, document_id: str
) -> Versement:
    """Copy entry *tx_id*'s receipt into its dossier's « Mandat › Déboursés » folder."""
    try:
        uid = storage_identity.require_uid(uid)
    except storage_identity.StorageIdentityUnavailable as exc:
        return _refus(storage_identity.public_message(exc))

    try:
        entry = admin_ledger.get_transaction_strict(tx_id)
    except Exception:
        log_unexpected("admin: receipt copy entry read failed",
                       transaction_id=tx_id)
        return _refus(MSG_READ_FAILED)
    if entry is None:
        return _refus(MSG_ENTRY_NOT_FOUND)
    if not admissible(entry):
        return _refus(MSG_INADMISSIBLE, INADMISSIBLE)
    entry.setdefault("id", tx_id)
    dossier_id = entry["dossier_id"]

    try:
        dossier = get_dossier_strict(dossier_id)
    except Exception:
        log_unexpected("admin: receipt copy dossier read failed",
                       transaction_id=tx_id)
        return _refus(MSG_READ_FAILED, tx_id=tx_id, reason="lecture_impossible")
    if dossier is None:
        return _refus(MSG_DOSSIER_NOT_FOUND, tx_id=tx_id,
                      reason=REASON_DOSSIER_INTROUVABLE)

    source = None
    md5 = str(entry.get("receipt_md5") or "")
    if not md5:
        # Legacy receipt without stored receipt_md5: read digest from Storage object.
        source = _reload_source(entry)
        md5 = str(getattr(source, "md5_hash", None) or "")
        if source is None or not md5:
            return _refus(MSG_RECEIPT_UNREADABLE, tx_id=tx_id,
                          reason="recu_illisible")

    try:
        copies = find_receipt_copies(tx_id)
    except Exception:
        log_unexpected("admin: receipt copies read failed",
                       transaction_id=tx_id)
        return _refus(MSG_READ_FAILED, tx_id=tx_id, reason="lecture_impossible")
    deja = copie_du_recu(copies, dossier_id, md5)
    if deja is not None:
        return Versement(deja, [], DEJA)

    filename = _document_filename(entry)
    if not filename:
        return _refus(MSG_RECEIPT_UNREADABLE, tx_id=tx_id,
                      reason="recu_illisible")

    # Reload source and verify MD5 before touching the destination folder.
    if source is None:
        source = _reload_source(entry)
        if source is None:
            return _refus(MSG_RECEIPT_UNREADABLE, tx_id=tx_id,
                          reason="recu_illisible")
        if source.md5_hash != md5:
            return _refus(MSG_RECEIPT_CHANGED, tx_id=tx_id,
                          reason=REASON_RECU_MODIFIE)

    folder, errors = ensure_system_folder(dossier_id, SYSTEM_ROLE_DEBOURSES)
    if folder is None:
        log_admin_ledger_event(
            "admin_receipt_filed", "refused", transaction_id=tx_id,
            reason="dossier_systeme",
        )
        return Versement(None, errors or [MSG_READ_FAILED], REFUSEE,
                         "dossier_systeme")

    sequence = entry.get("sequence")
    metadata = {
        "category": DOCUMENT_CATEGORY,
        "folder_id": folder["id"],
        "display_name": filename.rsplit(".", 1)[0],
        "tags": [DOCUMENT_TAG],
        "document_date": entry.get("date"),
        "genere_depuis": (
            "Pièce justificative de l'écriture d'administration "
            f"n° {sequence}" if sequence is not None
            else "Pièce justificative d'une écriture d'administration"
        ),
    }
    document, errors = ingest_blob_as_document(
        source, dossier_id, dossier.get("file_number") or "", filename,
        metadata, uid,
        document_id=document_id,
        category_source="juriste",
        lawyer_set_category=False,
        from_admin_receipt={"transaction_id": tx_id, "md5": md5},
    )
    if document is None and concurrency.is_outcome_uncertain(errors):
        # Write outcome unknown (not refused); retry safely resolves via find_receipt_copies.
        log_admin_ledger_event(
            "admin_receipt_filed", "failure", transaction_id=tx_id,
            reason=REASON_INCERTAIN,
        )
        return Versement(None, list(errors), INCERTAINE, REASON_INCERTAIN)
    if errors or document is None:
        log_admin_ledger_event(
            "admin_receipt_filed", "refused", transaction_id=tx_id,
            reason="ingestion",
        )
        return Versement(None, errors or [MSG_READ_FAILED], REFUSEE,
                         "ingestion")
    log_admin_ledger_event(
        "admin_receipt_filed", transaction_id=tx_id,
        account_id=entry.get("account_id"),
        dossier_id=dossier_id, document_id=document.get("id"),
    )
    return Versement(document, [], VERSEE)


def _reload_source(entry: dict):
    """The FIRM-level receipt object, reloaded (its size and MD5 are what
    the copy is judged on) — or ``None`` when it cannot be read."""
    try:
        blob = storage.bucket().blob(entry["receipt_storage_path"])
        blob.reload()
    except Exception:
        log_unexpected("admin: receipt copy source unreadable",
                       transaction_id=entry.get("id"))
        return None
    return blob
