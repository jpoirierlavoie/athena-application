"""Generate the Word document (.docx) of a standing invoice write-off credit note.

Fills the designated active ``note_credit`` template, checks deterministic
``fill_fingerprint`` reuse in ``Mandat › Factures`` (unless ``regenerate=True``),
and saves via ``services.gabarits.save_generated`` (never touches ``flask.session``).
"""

from __future__ import annotations

from datetime import date
from typing import Callable, Optional

from models.doc_template import (
    ACTIVE_KIND_NAMES,
    TemplateReadError,
    get_active_template,
    has_en,
    template_file_bytes,
)
from models.document import CREDIT_NOTE_TAG, find_generated_for_invoice
from models.dossier import get_dossier_strict
from models.invoice import (
    WriteOffsUnreadable,
    balance_of,
    get_invoice_strict,
    standing_write_offs,
    unreadable_amount_message,
    unreadable_balance_field,
    write_off_events,
)
from models.partie import get_partie
from services.gabarits import (
    FACTURES,
    GenerationRefused,
    projet_names,
    save_generated,
)
from services.note_honoraires import (
    _FACTURES_PATH,
    DOSSIER_UNREADABLE,
    FILL_ERROR,
    INVOICE_NOT_FOUND,
    SAVE_FAILED,
    TEMPLATE_FILE_UNAVAILABLE,
    TEMPLATE_INVALID,
    NoteGeneree,
    NoteRefusee,
    assemble_note_values,
    fill_fingerprint,
)
from utils import storage_identity
from utils.cabinet import cabinet_dict
from utils.deadlines import today_mtl
from utils.docx_fill import DocxFillError, fill_docx
from utils.invoice_docx import build_credit_note_context
from utils.logging_setup import log_template_event, log_unexpected
from utils.template_fields import VALID_LANGUAGES
from utils.tracing_setup import add_attributes, span

NOTE_KIND = "note_credit"
SOURCE = "note_credit"
TAG = CREDIT_NOTE_TAG

INVOICE_UNREADABLE = (
    "La facture n'a pas pu être lue — lecture impossible. Rien n'a été "
    "généré : réessayez dans un instant."
)
INVOICE_VOIDED = (
    "Impossible de générer une note de crédit pour une facture annulée."
)
WRITE_OFFS_UNREADABLE = (
    "Les radiations enregistrées sur cette facture sont illisibles : la "
    "facture doit d'abord être réparée. Rien n'a été généré."
)
WRITE_OFF_NOT_FOUND = (
    "Cette radiation est introuvable sur la facture : seule une radiation a "
    "sa note de crédit, jamais son annulation. Rien n'a été généré."
)
WRITE_OFF_CANCELLED = (
    "Cette radiation a été annulée : sa note de crédit {number} est annulée, "
    "et aucune note de crédit ne se génère plus pour elle. Rien n'a été "
    "généré."
)
BALANCE_CONSEQUENCE = (
    "le solde de la facture après la note de crédit ne peut pas être établi"
)
NO_ACTIVE_NOTE_CREDIT = (
    f"Aucun gabarit « {ACTIVE_KIND_NAMES[NOTE_KIND]} » n'est désigné comme "
    "actif : désignez-en un dans Gabarits."
)
NOTE_CREDIT_TEMPLATE_UNREADABLE = (
    "Le gabarit actif des notes de crédit n'a pas pu être lu — lecture "
    "impossible. Rien n'a été généré : réessayez dans un instant."
)
GENERATED_LOOKUP_FAILED = (
    "Les notes de crédit déjà versées pour cette facture n'ont pas pu être "
    "lues. Rien n'a été généré, pour ne pas en verser une en double : "
    "réessayez dans un instant."
)
# ``save_uncertain`` — the one refusal that does NOT say nothing was
# written. The web reuses an identical credit note, so another click finds
# the one that may have landed instead of filing a second.
SAVE_UNCERTAIN = (
    "L'enregistrement de la note de crédit n'a pas pu être confirmé : elle a "
    f"peut-être été versée au dossier, sous « {_FACTURES_PATH} ». Un nouveau "
    "clic la retrouve si elle l'a été : il n'en verse pas une seconde."
)


def _refuse(reason: str, message: str, **fields) -> NoteRefusee:
    log_template_event("generation_failed", reason=reason, source=SOURCE,
                       **fields)
    return NoteRefusee(reason, message)


def _radiation(invoice: dict, write_off_id: str, invoice_id: str) -> dict:
    """Return the standing radiation *write_off_id* on *invoice*, or raise ``NoteRefusee``."""
    try:
        events = write_off_events(invoice)
        standing = {event["id"] for event in standing_write_offs(invoice)}
    except WriteOffsUnreadable:
        raise _refuse("write_offs_unreadable", WRITE_OFFS_UNREADABLE,
                      invoice_id=invoice_id)
    radiation = next((event for event in events
                      if event["kind"] == "radiation"
                      and event["id"] == write_off_id), None)
    if radiation is None:
        raise _refuse("write_off_not_found", WRITE_OFF_NOT_FOUND,
                      invoice_id=invoice_id)
    if radiation["id"] not in standing:
        raise _refuse(
            "write_off_cancelled",
            WRITE_OFF_CANCELLED.format(number=radiation["credit_note_number"]),
            invoice_id=invoice_id, write_off_id=radiation["id"])
    return radiation


def generer_note_credit(
    invoice_id: str,
    write_off_id: str,
    *,
    regenerate: bool = False,
    resolve_uid: Optional[Callable[[], str]] = None,
    today: Optional[date] = None,
    lang: str = "fr",
) -> NoteGeneree:
    """Generate (or reuse) the credit note .docx for *write_off_id* into « Mandat › Factures »."""
    lang_clean = str(lang or "fr").strip().lower()
    if lang_clean not in VALID_LANGUAGES:
        raise _refuse("invalid_lang", "Langue de document non valide.")
    try:
        invoice = get_invoice_strict(invoice_id)
    except Exception:
        log_unexpected("note de crédit: invoice read failed",
                       invoice_id=invoice_id)
        raise _refuse("invoice_unreadable", INVOICE_UNREADABLE,
                      invoice_id=invoice_id)
    if not invoice:
        raise _refuse("invoice_not_found", INVOICE_NOT_FOUND)
    if invoice.get("status") == "annulée":
        raise _refuse("invoice_voided", INVOICE_VOIDED, invoice_id=invoice_id)
    radiation = _radiation(invoice, write_off_id, invoice_id)
    ids = {"invoice_id": invoice_id, "write_off_id": radiation["id"]}

    unreadable = unreadable_balance_field(invoice)
    if unreadable is not None:
        raise _refuse(
            "montant_illisible",
            f"{unreadable_amount_message(unreadable, BALANCE_CONSEQUENCE)} "
            "Rien n'a été généré.", **ids)
    balance = balance_of(invoice)

    # Designated active template only (never fall back to latest).
    try:
        template = get_active_template(NOTE_KIND)
    except TemplateReadError:
        raise _refuse("template_read_failed", NOTE_CREDIT_TEMPLATE_UNREADABLE,
                      **ids)
    if not template:
        raise _refuse("no_credit_note_template", NO_ACTIVE_NOTE_CREDIT, **ids)
    template_id = template["id"]
    if lang_clean == "en" and not has_en(template):
        raise _refuse(
            "no_en_version",
            "Le gabarit actif « Note de crédit » n'a pas de version anglaise.",
            template_id=template_id,
            **ids,
        )

    dossier_id = invoice.get("dossier_id", "")
    try:
        dossier = get_dossier_strict(dossier_id) if dossier_id else None
    except Exception:
        log_unexpected("note de crédit: dossier read failed",
                       invoice_id=invoice_id)
        raise _refuse("dossier_unreadable", DOSSIER_UNREADABLE,
                      template_id=template_id, **ids)
    client_id = invoice.get("client_id", "")
    client = get_partie(client_id) if client_id else None
    day = today or today_mtl()

    lang_kw = {"lang": "en"} if lang_clean == "en" else {}
    ctx = build_credit_note_context(
        invoice, radiation, firm=cabinet_dict(), destinataire=client,
        dossier=dossier, today=day, balance_cents=balance, **lang_kw)
    values = assemble_note_values(template, ctx, **lang_kw)
    add_attributes(template_id=template_id, invoice_id=invoice_id)
    fingerprint = fill_fingerprint(
        template, values, ctx,
        subject={"kind": NOTE_KIND, "write_off_id": radiation["id"]},
        **lang_kw)

    if not regenerate:
        try:
            filed = find_generated_for_invoice(invoice_id)
        except Exception:
            log_unexpected("note de crédit: generated notes lookup failed",
                           invoice_id=invoice_id)
            raise _refuse("generated_lookup_failed", GENERATED_LOOKUP_FAILED,
                          template_id=template_id, **ids)
        for existing in filed:
            if (existing.get("generation_fingerprint") == fingerprint
                    and existing.get("dossier_id") == dossier_id):
                return NoteGeneree(document=existing, template=template,
                                   fingerprint=fingerprint, reused=True,
                                   invoice=invoice, write_off=radiation)

    docx_bytes = template_file_bytes(template, **lang_kw)
    if docx_bytes is None:
        raise _refuse("template_file_unavailable", TEMPLATE_FILE_UNAVAILABLE,
                      template_id=template_id, **ids)

    try:
        with span("template.fill", template_id=template_id, invoice_id=invoice_id):
            filled = fill_docx(docx_bytes, values)
    except DocxFillError as exc:
        reason = "unbalanced_condition" if "conditionnelle" in str(exc) else "fill_error"
        raise _refuse(reason, TEMPLATE_INVALID, template_id=template_id, **ids)
    except Exception:
        log_unexpected("note de crédit fill failed", template_id=template_id)
        raise _refuse("fill_error", FILL_ERROR, template_id=template_id, **ids)

    save_fields = {"template_id": template_id, "dossier_id": dossier_id, **ids}
    # Resolve uid before touching the system folder.
    try:
        uid = (resolve_uid or storage_identity.owner_uid)()
    except storage_identity.StorageIdentityUnavailable as exc:
        raise _refuse("save_failed", storage_identity.public_message(exc),
                      **save_fields)

    number = radiation["credit_note_number"]
    invoice_number = invoice.get("invoice_number", "")
    tmpl_base = template.get("name") or ACTIVE_KIND_NAMES[NOTE_KIND]
    lang_suffix = " (EN)" if lang_clean == "en" else ""
    display, out_name = projet_names(dossier, f"{tmpl_base} {number}{lang_suffix}".strip(), day)
    try:
        doc, landed = save_generated(
            dossier={"id": dossier_id,
                     "file_number": invoice.get("dossier_file_number", "")},
            filled=filled,
            uid=uid,
            display_name=display,
            filename=out_name,
            category="correspondance",
            genere_depuis=(f"Générée depuis la radiation de la facture "
                           f"{invoice_number} (note de crédit {number}){lang_suffix}"),
            tags=(TAG,),
            folder=FACTURES,
            generated_from_invoice={"invoice_id": invoice_id,
                                    "fingerprint": fingerprint},
        )
    except GenerationRefused as refusal:
        if refusal.reason == "save_uncertain":
            raise _refuse("save_uncertain", SAVE_UNCERTAIN, **save_fields)
        raise _refuse(refusal.reason, refusal.message or SAVE_FAILED,
                      **save_fields)

    log_template_event("document_generated", template_id=template_id,
                       dossier_id=dossier_id, saved_document_id=doc["id"],
                       source=SOURCE, **ids)
    return NoteGeneree(document=doc, template=template, fingerprint=fingerprint,
                       reused=False, invoice=invoice, folder=landed,
                       write_off=radiation)
