"""Note d'honoraires generation shared by web and MCP connector.

Strict-reads the invoice, line items, dossier, designated active template, and
(when printed) standing payments/write-offs; computes a content fingerprint for
reuse when ``regenerate=False``; fills the ``.docx`` and files it in
``Mandat › Factures`` (role ``factures``, never dossier root). Never reads
``flask.session``; raises :class:`NoteRefusee` (``save_uncertain`` when the
write outcome could not be verified on re-read).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date
from typing import Callable, Optional

from models.admin_ledger import list_invoice_receipts_strict, receipt_stands
from models.doc_template import (
    TemplateReadError,
    get_active_template,
    has_en,
    template_file_bytes,
    template_placeholders_for,
)
from models.document import find_generated_for_invoice
from models.dossier import get_dossier_strict
from models.folder import (
    SYSTEM_FOLDER_NAMES,
    SYSTEM_FOLDER_PARENTS,
    SYSTEM_ROLE_FACTURES,
)
from models.invoice import (
    balance_of,
    get_invoice_with_items_strict,
    line_items_missing,
    payments_print_defect,
    standing_write_offs,
)
from models.partie import get_partie
from models.trust import client_book_balance, invoice_trust_client
from services.gabarits import (
    FACTURES,
    GenerationRefused,
    projet_names,
    save_generated,
)
from utils import storage_identity
from utils.cabinet import cabinet_dict
from utils.deadlines import today_mtl
from utils.docx_fill import DocxFillError, fill_docx
from utils.invoice_docx import (
    PAYMENT_REGION,
    InvoicePayments,
    build_invoice_context,
    prints_payments,
    prints_trust_balance,
)
from utils.logging_setup import log_template_event, log_unexpected
from utils.template_fields import (
    VALID_LANGUAGES,
    classify_placeholders,
    fallback_value,
    manual_value,
    normalize_lang,
)
from utils.tracing_setup import add_attributes, span

NOTE_KIND = "note_honoraires"

INVOICE_NOT_FOUND = "Facture introuvable."
INVOICE_UNREADABLE = (
    "La facture ou ses lignes n'ont pas pu être lues — lecture impossible. "
    "Rien n'a été généré : réessayez dans un instant."
)
INVOICE_VOIDED = (
    "Impossible de générer une note d'honoraires pour une facture annulée."
)
DOSSIER_UNREADABLE = (
    "Le dossier de cette facture n'a pas pu être lu — lecture impossible. "
    "Rien n'a été généré : réessayez dans un instant."
)
LINE_ITEMS_UNREADABLE = (
    "Les lignes de cette facture sont introuvables alors que son sous-total "
    "n'est pas nul : la note imprimerait des totaux au-dessus de tableaux "
    "vides. Rien n'a été généré."
)
NO_ACTIVE_NOTE_HONORAIRES = (
    "Aucun gabarit « Note d'honoraires » n'est désigné comme actif : "
    "désignez-en un dans Gabarits."
)
NOTE_TEMPLATE_UNREADABLE = (
    "Le gabarit actif des notes d'honoraires n'a pas pu être lu — lecture "
    "impossible. Rien n'a été généré : réessayez dans un instant."
)
GENERATED_LOOKUP_FAILED = (
    "Les notes d'honoraires déjà générées pour cette facture n'ont pas pu "
    "être lues. Rien n'a été généré, pour ne pas en créer une en double : "
    "réessayez dans un instant."
)
TEMPLATE_FILE_UNAVAILABLE = (
    "Le fichier du gabarit est introuvable. Téléversez-le à nouveau."
)
PAYMENTS_UNREADABLE = (
    "Les paiements inscrits sur cette facture n'ont pas pu être lus — "
    "lecture impossible. Rien n'a été généré : réessayez dans un instant."
)
# models.invoice.payments_print_defect's codes → their sentence.
PAYMENT_DEFECT_MESSAGES = {
    "payments_mismatch": (
        "Les encaissements inscrits au registre d'administration pour cette "
        "facture ne concordent pas avec son montant payé : la note "
        "imprimerait des paiements qui ne mènent pas à son solde. Rien n'a "
        "été généré : vérifiez les encaissements de la facture."
    ),
    "paid_by_hand": (
        "Cette facture est marquée « payée » sans que ses paiements soient "
        "tous inscrits au registre d'administration : la note imprimerait un "
        "solde restant dû. Rien n'a été généré : inscrivez les encaissements "
        "manquants."
    ),
}
TRUST_BALANCE_UNAVAILABLE = (
    "Le solde en fidéicommis ne peut pas être établi pour cette facture : "
    "elle ne nomme pas de client et son dossier n'en compte pas un seul. "
    "Rien n'a été généré."
)
TEMPLATE_INVALID = "Le gabarit est invalide et n'a pas pu être rempli."
FILL_ERROR = "Erreur lors de la génération. Veuillez réessayer."
SAVE_FAILED = "Erreur lors de l'enregistrement."
_FACTURES_PATH = " › ".join(
    SYSTEM_FOLDER_NAMES[role]
    for role in (SYSTEM_FOLDER_PARENTS[SYSTEM_ROLE_FACTURES],
                 SYSTEM_ROLE_FACTURES)
    if role
)
SAVE_UNCERTAIN = (
    "L'enregistrement de la note d'honoraires n'a pas pu être confirmé : "
    "elle a peut-être été versée au dossier. Vérifiez « "
    f"{_FACTURES_PATH} » avant de la générer de nouveau — chaque clic en "
    "verse une nouvelle."
)


class NoteRefusee(Exception):
    """Refusal raised before generation (or ``save_uncertain`` when outcome is unknown)."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


@dataclass
class NoteGeneree:
    """Generated (or reused) note d'honoraires or credit note result."""

    document: dict
    template: dict
    fingerprint: str
    reused: bool = False
    counts: dict = field(default_factory=dict)
    invoice: dict = field(default_factory=dict)
    #: ``None`` when reused (caller reads the document's existing ``folder_id``).
    folder: Optional[dict] = None
    write_off: dict = field(default_factory=dict)


def assemble_note_values(
    template: dict, ctx, *, lang: str = "fr"
) -> dict[str, str]:
    """Resolve non-row template placeholders (ctx → auto fallback → manual default)."""
    norm_lang = normalize_lang(lang)
    placeholders = template_placeholders_for(template, norm_lang)
    classification = classify_placeholders(placeholders)
    values: dict[str, str] = {}
    for name in placeholders:
        if name in ctx.values:
            values[name] = ctx.values[name]
        elif name in classification.auto:
            values[name] = fallback_value(name, is_auto=True, lang=norm_lang)
        elif name in classification.manual:
            # manual_value() handles case-insensitive manual placeholders without KeyError.
            values[name] = manual_value(name, lang=norm_lang)
        # else: passthrough / row-scoped → omit
    return values


def fill_fingerprint(
    template: dict,
    values: dict,
    ctx,
    *,
    subject: Optional[dict] = None,
    lang: str = "fr",
) -> str:
    """Deterministic SHA-256 of rendered template id/version/lang, values, rows, and conditions.

    Omits ``lang`` for FR to preserve existing fingerprints; includes ``"lang": "en"``
    and ``en_version`` for English to prevent FR/EN reuse collisions.
    """
    norm_lang = normalize_lang(lang)
    version = (
        template.get("en_version", 1)
        if norm_lang == "en"
        else template.get("version", 1)
    )
    payload = {
        "template_id": str(template.get("id") or ""),
        "template_version": version,
        "values": values,
        "rows": ctx.rows,
        "conditions": ctx.conditions,
    }
    if norm_lang == "en":
        payload["lang"] = "en"
    if subject is not None:
        payload["subject"] = subject
    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _refuse(reason: str, message: str, **fields) -> NoteRefusee:
    log_template_event("generation_failed", reason=reason, **fields)
    return NoteRefusee(reason, message)


def generer_note_honoraires(
    invoice_id: str,
    *,
    regenerate: bool = False,
    resolve_uid: Optional[Callable[[], str]] = None,
    today: Optional[date] = None,
    generated_by: str = "",
    lang: str = "fr",
) -> NoteGeneree:
    """Generate (or reuse) *invoice_id*'s note d'honoraires into « Mandat › Factures »."""
    lang_clean = str(lang or "fr").strip().lower()
    if lang_clean not in VALID_LANGUAGES:
        raise _refuse("invalid_lang", "Langue de document non valide.")
    try:
        invoice, items = get_invoice_with_items_strict(invoice_id)
    except Exception:
        log_unexpected("note d'honoraires: invoice read failed",
                       invoice_id=invoice_id)
        raise _refuse("invoice_unreadable", INVOICE_UNREADABLE,
                      invoice_id=invoice_id)
    if not invoice:
        raise _refuse("invoice_not_found", INVOICE_NOT_FOUND)
    if invoice.get("status") == "annulée":
        raise _refuse("invoice_voided", INVOICE_VOIDED)
    if line_items_missing(invoice, items):
        raise _refuse("line_items_unreadable", LINE_ITEMS_UNREADABLE,
                      invoice_id=invoice_id)

    # Designated active template only (never fall back to latest).
    try:
        template = get_active_template(NOTE_KIND)
    except TemplateReadError:
        raise _refuse("template_read_failed", NOTE_TEMPLATE_UNREADABLE)
    if not template:
        raise _refuse("no_note_template", NO_ACTIVE_NOTE_HONORAIRES)
    template_id = template["id"]
    if lang_clean == "en" and not has_en(template):
        raise _refuse(
            "no_en_version",
            "Le gabarit actif « Note d'honoraires » n'a pas de version anglaise.",
            template_id=template_id,
            invoice_id=invoice_id,
        )

    dossier_id = invoice.get("dossier_id", "")
    try:
        dossier = get_dossier_strict(dossier_id) if dossier_id else None
    except Exception:
        log_unexpected("note d'honoraires: dossier read failed",
                       invoice_id=invoice_id)
        raise _refuse("dossier_unreadable", DOSSIER_UNREADABLE,
                      template_id=template_id, invoice_id=invoice_id)
    client_id = invoice.get("client_id", "")
    client = get_partie(client_id) if client_id else None
    day = today or today_mtl()

    # Read standing receipts and write-offs strictly when template prints payments.
    placeholders = template_placeholders_for(template, lang_clean)
    payments = None
    if prints_payments(placeholders):
        try:
            standing = [row for row in list_invoice_receipts_strict(invoice_id)
                        if receipt_stands(row)]
        except Exception:
            log_unexpected("note d'honoraires: payments read failed",
                           invoice_id=invoice_id)
            raise _refuse("payments_unreadable", PAYMENTS_UNREADABLE,
                          template_id=template_id, invoice_id=invoice_id)
        defect = payments_print_defect(invoice, standing)
        if defect:
            raise _refuse(defect, PAYMENT_DEFECT_MESSAGES[defect],
                          template_id=template_id, invoice_id=invoice_id)
        payments = InvoicePayments(receipts=standing,
                                   balance_cents=balance_of(invoice),
                                   write_offs=standing_write_offs(invoice))

    trust_balance = None
    if dossier is not None and prints_trust_balance(placeholders):
        trust_client = invoice_trust_client(invoice, dossier)
        if not trust_client:
            raise _refuse("trust_balance_unavailable", TRUST_BALANCE_UNAVAILABLE,
                          template_id=template_id, invoice_id=invoice_id)
        trust_balance = client_book_balance(dossier, trust_client)

    ctx_kw = {"lang": "en"} if lang_clean == "en" else {}
    ctx = build_invoice_context(
        invoice, items,
        firm=cabinet_dict(), destinataire=client, dossier=dossier, today=day,
        payments=payments, trust_balance_cents=trust_balance, **ctx_kw,
    )
    values = assemble_note_values(template, ctx, **ctx_kw)
    counts = {
        "rows_honoraire": len(ctx.rows["ligne_honoraire"]),
        "rows_debours_tx": len(ctx.rows["ligne_debours_tx"]),
        "rows_debours_ntx": len(ctx.rows["ligne_debours_ntx"]),
    }
    if PAYMENT_REGION in ctx.rows:
        counts["rows_paiement"] = len(ctx.rows[PAYMENT_REGION])
    add_attributes(template_id=template_id, invoice_id=invoice_id, **counts)
    fingerprint = fill_fingerprint(template, values, ctx, **ctx_kw)

    if not regenerate:
        try:
            filed = find_generated_for_invoice(invoice_id)
        except Exception:
            log_unexpected("note d'honoraires: generated notes lookup failed",
                           invoice_id=invoice_id)
            raise _refuse("generated_lookup_failed", GENERATED_LOOKUP_FAILED,
                          template_id=template_id, invoice_id=invoice_id)
        for existing in filed:
            if (existing.get("generation_fingerprint") == fingerprint
                    and existing.get("dossier_id") == dossier_id):
                return NoteGeneree(document=existing, template=template,
                                   fingerprint=fingerprint, reused=True,
                                   counts=counts, invoice=invoice)

    docx_bytes = template_file_bytes(template, **ctx_kw)
    if docx_bytes is None:
        raise _refuse("template_file_unavailable", TEMPLATE_FILE_UNAVAILABLE,
                      template_id=template_id)

    try:
        with span("template.fill", template_id=template_id, invoice_id=invoice_id):
            filled = fill_docx(
                docx_bytes, values,
                rows_by_region=ctx.rows, conditions=ctx.conditions,
            )
    except DocxFillError as exc:
        reason = "unbalanced_condition" if "conditionnelle" in str(exc) else "fill_error"
        raise _refuse(reason, TEMPLATE_INVALID, template_id=template_id)
    except Exception:
        log_unexpected("note-honoraires fill failed", template_id=template_id)
        raise _refuse("fill_error", FILL_ERROR, template_id=template_id)

    save_fields = {"template_id": template_id, "dossier_id": dossier_id,
                   "invoice_id": invoice_id}
    # Resolve uid before touching the system folder.
    try:
        uid = (resolve_uid or storage_identity.owner_uid)()
    except storage_identity.StorageIdentityUnavailable as exc:
        raise _refuse("save_failed", storage_identity.public_message(exc), **save_fields)

    invoice_number = invoice.get("invoice_number", "")
    tmpl_base = template.get("name") or "Note d'honoraires"
    lang_suffix = " (EN)" if lang_clean == "en" else ""
    display, out_name = projet_names(
        dossier, f"{tmpl_base} {invoice_number}{lang_suffix}".strip(), day)
    try:
        doc, landed = save_generated(
            dossier={"id": dossier_id,
                     "file_number": invoice.get("dossier_file_number", "")},
            filled=filled,
            uid=uid,
            display_name=display,
            filename=out_name,
            category="correspondance",
            genere_depuis=" ".join(
                part for part in (
                    f"Générée depuis la facture {invoice_number}{lang_suffix}".strip(),
                    generated_by.strip(),
                ) if part),
            tags=("note_honoraires",),
            folder=FACTURES,
            generated_from_invoice={"invoice_id": invoice_id,
                                    "fingerprint": fingerprint},
        )
    except GenerationRefused as refusal:
        if refusal.reason == "save_uncertain":
            # The note MAY be filed: its own sentence, never « réessayez ».
            raise _refuse("save_uncertain", SAVE_UNCERTAIN, **save_fields)
        raise _refuse(refusal.reason, refusal.message or SAVE_FAILED,
                      **save_fields)

    log_template_event("document_generated", template_id=template_id,
                       dossier_id=dossier_id, saved_document_id=doc["id"],
                       invoice_id=invoice_id, source="facture", **counts)
    return NoteGeneree(document=doc, template=template,
                       fingerprint=fingerprint, reused=False, counts=counts,
                       invoice=invoice, folder=landed)
