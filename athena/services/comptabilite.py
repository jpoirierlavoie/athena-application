"""Shared accounting orchestration for trust and administration registers.

Routes web callers and the MCP connector through the same composite paths,
strict money-decision reads, structured operation reports, and ``models/provenance``
context (neither register is DAV-exposed).
"""

from __future__ import annotations

from typing import Optional

from models import admin_ledger as al
from models import advance_transfer
from models import fee_payment
from models import invoice as invoice_model
from models import trust
from utils.logging_setup import log_unexpected

__all__ = [
    "ComptabiliteRefus",
    "WARNING_MESSAGES",
    "STALE_REASON",
    "invoice_payment_block",
    "comptes_operations_actifs",
    "comptes_fideicommis_actifs",
    "resolve_fee_invoice",
    "enregistrer_ecriture_fideicommis",
    "enregistrer_paiement_honoraires",
    "beneficiaires_honoraires",
    "nom_avocat",
    "recettes_du_paiement",
    "beneficiaire_honoraires_par_defaut",
    "beneficiaire_honoraires",
    "message_refus_fideicommis",
    "message_refus_administration",
    "contrepasser_ecriture_fideicommis",
    "compenser_fideicommis",
    "enregistrer_ecriture_administration",
    "modifier_ecriture_administration",
    "compenser_administration",
    "contrepasser_ecriture_administration",
    "enregistrer_paiement_carte",
    "record_card_payment",
    "enregistrer_virement_comptes_admin",
    "record_admin_transfer",
    "enregistrer_virement_avances",
    "record_advance_transfer",
    "contrepasser_virement_avances",
    "reverse_advance_transfer",
    "REGISTERS",
    "OUTCOME_UNCERTAIN_REASON",
    "ADMIN_KIND_LABELS",
    "ADMIN_CATEGORY_LABELS",
    "TRUST_PURPOSE_LABELS",
    "TRUST_PURPOSE_DIRECTIONS",
    "ADMIN_KIND_MOVES",
    "ADMIN_NON_RESULT_KINDS",
    "ADMIN_NO_DOSSIER_KINDS",
    "ADMIN_CATEGORY_KINDS",
    "passage_de_nature_permis",
    "ventiler_montant",
    "soldes_courants",
    "lire_facture",
    "lire_ecriture",
    "plancher_conciliation",
    "motif_verrou_administration",
    "instantane_administration",
    "registre_administration",
    "solde_reporte_administration",
    "RECEIPT_MIME_TYPES",
    "RECEIPT_EXTENSIONS",
    "MAX_RECEIPT_SIZE",
    "RECEIPT_TYPE_REFUSED_FR",
    "RECEIPT_OBJECTS_SEGMENT",
    "RECEIPT_ATTACHED",
    "RECEIPT_ALREADY",
    "RECEIPT_REFUSED",
    "RECEIPT_CHANGED",
    "RECEIPT_ENTRY_GONE",
    "RECEIPT_UNAVAILABLE",
    "RECEIPT_UNCERTAIN",
    "md5_piece",
    "octets_piece",
    "joindre_piece_televersee",
]



class ComptabiliteRefus(Exception):
    """A refusal this module decides before any model call (an invoice that
    does not resolve, an entry that cannot be read). ``reason`` is a
    machine-stable code; the message is French and never quotes content."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason
        self.message = message


#: Post-commit warning codes mapped to generic French text (safe for URL query strings).
WARNING_MESSAGES = {
    "sans_recette_liee": (
        "Aucune recette au compte d'administration n'était liée à ce "
        "paiement d'honoraires (inscription antérieure au registre "
        "d'administration) : seule l'écriture au fidéicommis est "
        "contre-passée. Si une recette a été inscrite à la main pour ce "
        "paiement, contre-passez-la au registre d'administration."
    ),
    "recettes_deja_contre_passees": (
        "Les recettes au compte d'administration liées à ce paiement "
        "d'honoraires étaient déjà contre-passées : seule l'écriture au "
        "fidéicommis est contre-passée."
    ),
    "solde_compense_negatif": (
        "Le solde compensé de ce client devient négatif : les fonds "
        "contre-passés avaient déjà été déboursés. C'est un manque au "
        "fidéicommis que le cabinet doit combler."
    ),
    "fonds_liberes": "Ces dépôts sont maintenant disponibles pour un déboursé.",
}


def _report(ok: bool, *, errors=(), reason: Optional[str] = None,
            warnings=(), warning_codes=(), **fields) -> dict:
    return {"ok": ok, "errors": list(errors), "reason": reason,
            "warnings": list(warnings), "warning_codes": list(warning_codes),
            **fields}


def _refused(errors, reason, **fields) -> dict:
    return _report(False, errors=errors, reason=reason or "refus", **fields)


#: The refusal reason of a write judged on a version its caller no longer
#: has — the three money models share it (``écriture_modifiée``). A report
#: carrying it says ``stale: True``: re-read, then ask again.
STALE_REASON = "écriture_modifiée"


# ── Report helpers ─────────────────────────────────────────────────────────


def invoice_payment_block(before: Optional[dict], after: Optional[dict]) -> Optional[dict]:
    """What a payment did to an invoice, in one pure dict — ``None`` when
    no invoice was touched. ``status_before`` is ``None`` when the state
    before is unknown (a replay after the fact)."""
    if after is None:
        return None
    return {
        "id": after.get("id") or (before or {}).get("id"),
        "invoice_number": after.get("invoice_number", ""),
        "status_before": (before or {}).get("status") if before is not None else None,
        "status_after": after.get("status"),
        "amount_paid": int(after.get("amount_paid", 0) or 0),
        "balance": invoice_model.balance_of(after),
        "paid_in_full": invoice_model.balance_of(after) <= 0,
    }


# ── Reads a decision stands on ─────────────────────────────────────────────


def comptes_operations_actifs() -> tuple[list[dict], bool]:
    """Active OPERATIONS accounts — where a fee payment is deposited.

    ``(comptes, lisible)``: the list fails OPEN to ``[]`` for the form's
    select, but the second member tells « no account » from « unreadable »
    — the Comptabilité hub doctrine: an outage shows « indisponibles »,
    never an invitation to open an account (a duplicate)."""
    try:
        return [
            a for a in al.list_accounts(status="actif")
            if a.get("account_type") == "opérations"
        ], True
    except Exception:
        log_unexpected("comptabilite: admin accounts read failed")
        return [], False


def comptes_fideicommis_actifs() -> tuple[list[dict], bool]:
    """Active TRUST accounts (display list, fail-open with readability flag)."""
    try:
        return list(trust.list_accounts(status="actif")), True
    except Exception:
        log_unexpected("comptabilite: trust accounts read failed")
        return [], False


def resolve_fee_invoice(
    *, dossier_id: Optional[str], invoice_id: Optional[str] = None,
    invoice_number: Optional[str] = None,
) -> dict:
    """The Athéna invoice a fee payment settles — by id or by the number
    the lawyer typed (or Claude cites), within the dossier. STRICT: an
    unreadable store, an unknown number, two invoices bearing it, an
    invoice of another dossier — each raises :class:`ComptabiliteRefus`,
    never a silent downgrade (to « external », which would skip the amount
    check, or to « introuvable » on a read blip).

    The issued-status, provision and balance rules stay the MODEL's, read
    again inside the payment's transaction."""
    number = (invoice_number or "").strip()
    wanted_id = (invoice_id or "").strip()
    if wanted_id and number:
        raise ComptabiliteRefus(
            "facture_ambiguë",
            "Indiquez la facture par son identifiant ou par son numéro — pas les deux.",
        )
    if not wanted_id and not number:
        raise ComptabiliteRefus(
            "facture_requise",
            "Indiquez la facture de Pallas Athéna que ce paiement d'honoraires acquitte.",
        )
    if not dossier_id:
        raise ComptabiliteRefus(
            "dossier_requis",
            "Sélectionnez le dossier avant d'indiquer une facture.",
        )
    try:
        if wanted_id:
            invoice = invoice_model.get_invoice_strict(wanted_id)
            matches = [invoice] if invoice is not None else []
        else:
            matches = invoice_model.get_invoices_by_number(number)
    except Exception:
        log_unexpected("comptabilite: fee invoice lookup failed")
        raise ComptabiliteRefus(
            "facture_illisible",
            "Impossible de vérifier la facture pour le moment : rien n'a été "
            "inscrit. Veuillez réessayer.",
        )
    in_dossier = [m for m in matches if m.get("dossier_id") == dossier_id]
    shown = number or "indiquée"
    if not matches:
        raise ComptabiliteRefus(
            "facture_introuvable",
            f"Aucune facture « {shown} » dans Pallas Athéna." if number
            else "Facture introuvable.",
        )
    if not in_dossier:
        raise ComptabiliteRefus(
            "facture_autre_dossier",
            f"La facture « {shown} » appartient à un autre dossier." if number
            else "La facture appartient à un autre dossier.",
        )
    if len(in_dossier) > 1:
        raise ComptabiliteRefus(
            "facture_ambiguë",
            f"Plusieurs factures portent le numéro « {shown} » dans ce dossier : "
            f"rien n'a été inscrit. Faites vérifier le registre des factures.",
        )
    return in_dossier[0]


# ── Fidéicommis ────────────────────────────────────────────────────────────


def enregistrer_ecriture_fideicommis(data: dict) -> dict:
    """An ordinary trust entry (recette or déboursé) — never a fee payment,
    which the model refuses on this path (``paiement_honoraires_composite``)
    and :func:`enregistrer_paiement_honoraires` records."""
    report: dict = {}
    entry, errors = trust.create_transaction(data, _report_out=report)
    if errors:
        return _refused(errors, report.get("reason"), entry=None, client_balance=None)
    return _report(True, entry=entry, client_balance=report.get("client_balance"))


def enregistrer_paiement_honoraires(
    data: dict, *, admin_account_id: str, admin_date=None,
    allow_external_ref: bool = False,
) -> dict:
    """Create a fee payment (trust entry + admin recette + invoice update) in one transaction."""
    data = dict(data or {})
    invoice = None
    number = (data.pop("invoice_number", "") or "").strip()
    external = (data.get("invoice_external_ref") or "").strip()
    if number or (data.get("invoice_id") and not external):
        try:
            # Both named → refused as ambiguous, never one silently preferred.
            invoice = resolve_fee_invoice(
                dossier_id=data.get("dossier_id"),
                invoice_id=data.get("invoice_id") or None,
                invoice_number=number or None,
            )
        except ComptabiliteRefus as refusal:
            return _refused([refusal.message], refusal.reason, **_empty_fee())
        data["invoice_id"] = invoice["id"]
    report: dict = {}
    result, errors = fee_payment.create_fee_payment(
        data, admin_account_id=admin_account_id, admin_date=admin_date,
        allow_external_ref=allow_external_ref, _report_out=report,
    )
    if errors:
        return _refused(errors, report.get("reason"), side=report.get("side"),
                        **_empty_fee())
    return _report(
        True,
        trust_entry=result["trust_entry"],
        admin_recette=result["admin_recette"],
        invoice=invoice_payment_block(result["invoice_before"], result["invoice_after"]),
        client_balance=result["client_balance"],
    )


def _empty_fee() -> dict:
    return {"trust_entry": None, "admin_recette": None, "invoice": None,
            "client_balance": None}


def beneficiaires_honoraires() -> list[str]:
    """Permitted fee-payment payees from ``settings/cabinet`` (art. 58)."""
    return fee_payment.fee_payees()


def nom_avocat() -> str:
    """Lawyer's display name from ``settings/cabinet`` (display only)."""
    return fee_payment.lawyer_name()


def recettes_du_paiement(trust_transaction_id: str) -> list[dict]:
    """Strict read of administration recettes linked to *trust_transaction_id*."""
    return al.list_by_trust_transaction(trust_transaction_id)


def beneficiaire_honoraires_par_defaut(method: str) -> Optional[str]:
    """Default fee-payment payee by payment method (art. 58)."""
    return fee_payment.default_fee_payee(method)


def beneficiaire_honoraires(value, payees: Optional[list[str]] = None) -> Optional[str]:
    """Canonical accepted payee matching *value*, or ``None``."""
    return fee_payment.match_fee_payee(value, payees)


def message_refus_fideicommis(reason: str) -> str:
    """Trust model's French refusal message for *reason*."""
    return trust._abort_message(reason)


def message_refus_administration(reason: str) -> str:
    """Administration model's French refusal message for *reason*."""
    return al._ABORT_MESSAGES.get(reason, "Opération refusée.")


def contrepasser_ecriture_fideicommis(
    tx_id: str, reason: str, *, expected_etag: Optional[str] = None,
) -> dict:
    """Reverse a trust entry (cascading fee payments or advance bridges in one transaction)."""
    try:
        original = trust.get_transaction_strict(tx_id)
    except Exception:
        log_unexpected("comptabilite: trust entry read failed")
        return _refused(
            ["Impossible de lire cette écriture pour le moment : rien n'a été "
             "contre-passé. Veuillez réessayer."], "lecture_impossible",
            **_empty_reversal())
    if original is None:
        return _refused([trust._ABORT_MESSAGES["écriture_introuvable"]],
                        "écriture_introuvable", **_empty_reversal())

    codes: list[str] = []
    if original.get("purpose") == trust.FEE_PAYMENT_PURPOSE:
        report: dict = {}
        result, errors = fee_payment.reverse_fee_payment(
            tx_id, reason, expected_etag=expected_etag, _report_out=report)
        if errors:
            return _refused(errors, report.get("reason"), side=report.get("side"),
                            stale=report.get("reason") == STALE_REASON,
                            **_empty_reversal())
        if not result["admin_reversals"]:
            codes.append("recettes_deja_contre_passees" if result.get("linked_recettes")
                         else "sans_recette_liee")
        cleared_after = result["client_cleared_after"]
        codes += _negative_cleared(cleared_after)
        return _report(
            True, warnings=[WARNING_MESSAGES[c] for c in codes], warning_codes=codes,
            reversal=result["trust_reversal"],
            reversals=result["trust_reversals"],
            original={"id": tx_id, "status_after": result["original_status_after"]},
            admin_reversals=result["admin_reversals"],
            invoices=[invoice_payment_block(before, after)
                      for _iid, before, after in result["invoices"]],
            client_cleared_after=cleared_after,
        )
    if original.get("admin_transaction_id"):
        report: dict = {}
        result, errors = advance_transfer.reverse_advance_transfer(
            tx_id, reason, expected_etag=expected_etag, _report_out=report)
        if errors:
            return _refused(errors, report.get("reason"), side=report.get("side"),
                            stale=report.get("reason") == STALE_REASON,
                            **_empty_reversal())
        cleared_after = result["client_cleared_after"]
        codes += _negative_cleared(cleared_after)
        return _report(
            True, warnings=[WARNING_MESSAGES[c] for c in codes], warning_codes=codes,
            reversal=result["trust_reversal"],
            reversals=result["trust_reversals"],
            original={"id": tx_id, "status_after": result["original_status_after"]},
            admin_reversals=result["admin_reversals"],
            invoices=[],
            client_cleared_after=cleared_after,
        )

    report = {}
    reversal, errors = trust.reverse_transaction(
        tx_id, reason, expected_etag=expected_etag, _report_out=report)
    if errors:
        return _refused(errors, report.get("reason"),
                        stale=report.get("reason") == STALE_REASON,
                        **_empty_reversal())
    cleared_after = report.get("client_cleared_after")
    codes = _negative_cleared(cleared_after)
    return _report(
        True, warnings=[WARNING_MESSAGES[c] for c in codes], warning_codes=codes,
        reversal=reversal, reversals=report.get("reversals", [reversal]),
        original={"id": tx_id, "status_after": report.get("original_status_after")},
        admin_reversals=[], invoices=[], client_cleared_after=cleared_after,
    )


def _empty_reversal() -> dict:
    return {"reversal": None, "reversals": [], "original": None,
            "admin_reversals": [], "invoices": [], "client_cleared_after": None}



def _negative_cleared(cleared_after: Optional[int]) -> list[str]:
    """Warn (never refuse) if reversing a cleared receipt drives cleared balance negative."""
    if cleared_after is not None and cleared_after < 0:
        return ["solde_compense_negatif"]
    return []


def compenser_fideicommis(tx_ids: list, cleared_date) -> dict:
    """Clear trust entries at the date the BANK STATEMENT shows — required,
    never defaulted here (the web form pre-fills today; a caller that
    omits it is refused). All-or-nothing; above the lock floor. Reports the
    funds each cleared recette releases to the overdraft control."""
    ids = list(tx_ids or [])
    if cleared_date is None:
        return _refused(["Indiquez la date de compensation — celle du relevé bancaire."],
                        "date_compensation_requise", entries=[], released_funds=[])
    if not ids:
        return _refused(["Aucune écriture à compenser."], "aucune_écriture",
                        entries=[], released_funds=[])
    report: dict = {}
    count, failed = trust.clear_transactions_bulk(ids, cleared_date, _reason_out=report)
    if failed:
        return _refused([report.get("message") or trust._ABORT_MESSAGES["compensation_invalide"]],
                        report.get("reason") or "compensation_invalide",
                        entries=[], released_funds=[], failed=list(failed))
    cleared = report.get("cleared", [])
    released: dict = {}
    for e in cleared:
        if e.get("direction") == "recette" and e.get("dossier_id") and e.get("client_id"):
            key = (e["dossier_id"], e["client_id"])
            released[key] = released.get(key, 0) + int(e.get("amount", 0))
    codes = ["fonds_liberes"] if released else []
    return _report(
        True, warnings=[WARNING_MESSAGES[c] for c in codes], warning_codes=codes,
        entries=cleared,
        released_funds=[{"dossier_id": d, "client_id": c, "amount": a}
                        for (d, c), a in released.items()],
    )


# ── Administration ─────────────────────────────────────────────────────────


def enregistrer_ecriture_administration(data: dict, *, cleared_date=None) -> dict:
    """An administration entry — a dépense, another recette, an encaissement
    (whose payment lands on its invoice in the entry's own commit), or one
    of the natures outside the results (``admin_ledger.NON_RESULT_KINDS``:
    the lawyer's prélèvement or apport, an internal transfer in or out, a
    TPS/TVQ remittance or refund). ``cleared_date`` — « déjà
    compensée »: born compensée in the SAME commit (never
    create-then-clear)."""
    report: dict = {}
    entry, errors = al.create_transaction(data, cleared_date=cleared_date,
                                          _report_out=report)
    if errors:
        return _refused(errors, report.get("reason"), entry=None, invoice=None)
    return _report(
        True, entry=entry,
        invoice=invoice_payment_block(report.get("invoice_before"),
                                      report.get("invoice_after")),
    )


def modifier_ecriture_administration(
    tx_id: str, data: dict, *, expected_etag: Optional[str],
) -> dict:
    """Correct an unlocked administration entry. ``expected_etag`` — the
    version the caller read; a stale one refuses (``stale: True``), nothing
    written. ``None`` asserts nothing (a page rendered before the field)."""
    report: dict = {}
    entry, errors = al.update_transaction(tx_id, data, expected_etag=expected_etag,
                                          _report_out=report)
    if errors:
        return _refused(errors, report.get("reason"), entry=None, changed_fields=[],
                        stale=report.get("reason") == STALE_REASON)
    return _report(True, entry=entry, changed_fields=report.get("fields", []),
                   stale=False)


def compenser_administration(
    tx_ids: list, cleared_date, *, expected_etags: Optional[dict] = None,
) -> dict:
    """Clear administration entries at the statement date — required.
    All-or-nothing; above the lock floor. ``expected_etags`` —
    ``{tx_id: etag}``, the versions the caller SAW (an administration entry
    stays editable until cleared, by the connector too): a changed one
    refuses the batch (``stale: True``), nothing written."""
    ids = list(tx_ids or [])
    if cleared_date is None:
        return _refused(["Indiquez la date de compensation — celle du relevé bancaire."],
                        "date_compensation_requise", entries=[])
    if not ids:
        return _refused(["Aucune écriture à compenser."], "aucune_écriture", entries=[])
    report: dict = {}
    count, failed = al.clear_transactions_bulk(ids, cleared_date,
                                               expected_etags=expected_etags,
                                               _report_out=report)
    if failed:
        return _refused([report.get("message") or al._ABORT_MESSAGES["compensation_invalide"]],
                        report.get("reason") or "compensation_invalide",
                        entries=[], failed=list(failed),
                        stale=report.get("reason") == STALE_REASON)
    return _report(True, entries=report.get("cleared", []))


def contrepasser_ecriture_administration(
    tx_id: str, reason: str, reversal_date=None, *,
    expected_etag: Optional[str] = None,
) -> dict:
    """Reverse an administration entry (a card-payment leg carries its
    pair; an encaissement reduces its invoice in the same commit). A
    recette linked to a fee payment is REFUSED here
    (``écriture_liée_fideicommis``): it reverses from the trust side, with
    its fee payment — never alone. ``expected_etag`` — as
    :func:`contrepasser_ecriture_fideicommis`."""
    report: dict = {}
    reversal, errors = al.reverse_transaction(tx_id, reason, reversal_date=reversal_date,
                                              expected_etag=expected_etag,
                                              _report_out=report)
    if errors:
        return _refused(errors, report.get("reason"), reversal=None, reversals=[],
                        invoices=[], stale=report.get("reason") == STALE_REASON)
    return _report(
        True, reversal=reversal, reversals=report.get("reversals", [reversal]),
        invoices=[invoice_payment_block(before, after)
                  for _iid, before, after in report.get("invoices", [])],
    )


def enregistrer_paiement_carte(
    bank_account_id: str, card_account_id: str, amount, date_value, method: str,
    reference: str = "", description: str = "",
) -> dict:
    """Pay the corporate card from the operations account — two linked
    legs, one transaction."""
    report: dict = {}
    leg, errors = al.create_card_payment(
        bank_account_id=bank_account_id, card_account_id=card_account_id,
        amount=amount, date_value=date_value, method=method,
        reference=reference, description=description, _report_out=report,
    )
    if errors:
        return _refused(errors, report.get("reason"), entry=None, card_leg=None)
    legs = report.get("legs") or [leg]
    return _report(True, entry=legs[0], card_leg=legs[1] if len(legs) > 1 else None)


record_card_payment = enregistrer_paiement_carte


def enregistrer_virement_comptes_admin(
    from_account_id: str, to_account_id: str, amount, date_value, method: str,
    reference: str = "", description: str = "",
) -> dict:
    """Transfer between any two active firm Admin accounts — two linked legs
    born ``status="compensée"`` immediately in one transaction."""
    report: dict = {}
    leg, errors = al.create_account_transfer(
        from_account_id=from_account_id, to_account_id=to_account_id,
        amount=amount, date_value=date_value, method=method,
        reference=reference, description=description, _report_out=report,
    )
    if errors:
        return _refused(errors, report.get("reason"), entry=None, counter_leg=None)
    legs = report.get("legs") or [leg]
    return _report(
        True, entry=legs[0],
        counter_leg=legs[1] if len(legs) > 1 else None,
        is_card_payment=bool(report.get("is_card_payment")),
    )


record_admin_transfer = enregistrer_virement_comptes_admin


def enregistrer_virement_avances(
    *,
    admin_account_id: str,
    trust_account_id: str,
    dossier_id: str,
    client_id: str,
    amount,
    date_value,
    method: str = "virement",
    reference: str = "",
    description: str = "",
) -> dict:
    """Move client advances from an active ``opérations`` account into an
    active ``trust`` account in ONE transaction, both legs born
    ``status="compensée"`` immediately."""
    report: dict = {}
    result, errors = advance_transfer.create_advance_transfer(
        admin_account_id=admin_account_id,
        trust_account_id=trust_account_id,
        dossier_id=dossier_id,
        client_id=client_id,
        amount=amount,
        date_value=date_value,
        method=method,
        reference=reference,
        description=description,
        _report_out=report,
    )
    if errors:
        return _refused(
            errors, report.get("reason"), side=report.get("side"),
            trust_entry=None, admin_entry=None, client_balance=None,
        )
    return _report(
        True,
        trust_entry=result["trust_entry"],
        admin_entry=result["admin_entry"],
        client_balance=result["client_balance"],
    )


record_advance_transfer = enregistrer_virement_avances


def contrepasser_virement_avances(
    trust_tx_id: str, reason: str, *, expected_etag: Optional[str] = None,
) -> dict:
    """Reverse BOTH legs of an Operations -> Trust client-advance bridge."""
    report: dict = {}
    result, errors = advance_transfer.reverse_advance_transfer(
        trust_tx_id, reason, expected_etag=expected_etag, _report_out=report,
    )
    if errors:
        return _refused(
            errors, report.get("reason"), side=report.get("side"),
            stale=report.get("reason") == STALE_REASON,
            **_empty_reversal(),
        )
    cleared_after = result["client_cleared_after"]
    codes = _negative_cleared(cleared_after)
    return _report(
        True, warnings=[WARNING_MESSAGES[c] for c in codes], warning_codes=codes,
        reversal=result["trust_reversal"],
        reversals=result["trust_reversals"],
        original={"id": trust_tx_id, "status_after": result["original_status_after"]},
        admin_reversals=result["admin_reversals"],
        invoices=[],
        client_cleared_after=cleared_after,
    )


reverse_advance_transfer = contrepasser_virement_avances


# Strict read helpers and constants shared with the MCP connector.

REGISTERS: tuple[str, ...] = ("trust", "admin")

#: Commit outcome unknown: callers holding an idempotency claim must retain it.
OUTCOME_UNCERTAIN_REASON: str = trust.OUTCOME_UNCERTAIN_REASON

ADMIN_KIND_LABELS: dict = dict(al.KIND_LABELS)
ADMIN_CATEGORY_LABELS: dict = dict(al.ADMIN_CATEGORY_LABELS)
TRUST_PURPOSE_LABELS: dict = dict(trust.PURPOSE_LABELS)
TRUST_PURPOSE_DIRECTIONS: dict = dict(trust.PURPOSE_DIRECTIONS)
ADMIN_KIND_MOVES: dict = {k: tuple(v) for k, v in al.KIND_MOVES.items()}
ADMIN_NON_RESULT_KINDS: tuple = tuple(al.NON_RESULT_KINDS)
ADMIN_NO_DOSSIER_KINDS: tuple = tuple(al.NO_DOSSIER_KINDS)
ADMIN_CATEGORY_KINDS: tuple = tuple(al.CATEGORY_KINDS)


def passage_de_nature_permis(old_kind: str, new_kind: str) -> bool:
    """May an edit move an administration entry from *old_kind* to
    *new_kind*? The model's own rule (``admin_ledger.kind_move_allowed``)."""
    return al.kind_move_allowed(old_kind, new_kind)


def ventiler_montant(gross: int) -> tuple[int, int, int]:
    """A taxes-included amount split into ``(net, tps, tvq)`` — the ONE
    implementation the web form's « Ventiler » button uses too."""
    return al.extract_taxes_from_gross(gross)


def soldes_courants(rows: list[dict], opening: int) -> list[int]:
    """The running ledger balance after each row (``(date, sequence)``
    order) — the administration journal's own computation."""
    return al.running_balances(rows, opening)


def lire_facture(invoice_id: str) -> Optional[dict]:
    """One invoice, read STRICTLY — ``None`` when it does not exist, a raise
    when the store could not answer."""
    return invoice_model.get_invoice_strict(invoice_id)


def lire_ecriture(register: str, tx_id: str) -> Optional[dict]:
    """One entry of *register*, read STRICTLY — ``None`` when the store
    answered « no such entry », a raise when it could not answer."""
    if register == "trust":
        return trust.get_transaction_strict(tx_id)
    if register == "admin":
        return al.get_transaction_strict(tx_id)
    raise ValueError(f"unknown register: {register!r}")


def plancher_conciliation(register: str, account_id: str):
    """``period_end`` of the account's latest COMPLETED reconciliation — the
    lock floor both registers' writes refuse to reach under — or ``None``.
    Strict: a read error raises (a floor nobody could read is not « no
    floor »)."""
    if register == "trust":
        return trust._read_lock_floor(account_id)
    if register == "admin":
        return al.get_lock_floor(account_id)
    raise ValueError(f"unknown register: {register!r}")


def motif_verrou_administration(entry: dict, lock_floor) -> Optional[str]:
    """Why an administration entry refuses an EDIT — the model's own
    predicate (``admin_ledger._entry_lock_reason``) — or ``None``."""
    return al._entry_lock_reason(entry, lock_floor)


def instantane_administration() -> dict:
    """The firm-wide administration picture — every account with its
    display balance and reconciliation state (``get_firm_admin_snapshot``),
    plus its lock floor. Fails CLOSED: an unreadable account list or floor
    raises (an empty list on an outage would invite a duplicate account)."""
    snap = al.get_firm_admin_snapshot()
    for account in snap.get("accounts", []):
        account["lock_floor"] = al.get_lock_floor(account.get("id", ""))
    return snap


def registre_administration(
    account_id: str, date_from, date_to, *, limit: int,
) -> tuple[list[dict], bool]:
    """One administration account's register for a window, in ledger order
    ``(date, sequence)`` — ``(rows, truncated)``, never a silently shortened
    list. Fails CLOSED."""
    return al.list_register(account_id, date_from, date_to, limit=limit)


def solde_reporte_administration(account_id: str, date_from) -> tuple[int, bool]:
    """The ledger balance carried into *date_from* — ``(cents,
    had_prior_entry)``. Raises when the read truncates: a partial sum is a
    wrong balance."""
    return al.opening_ledger_balance(account_id, date_from)


# Receipt attachment helpers for the MCP connector (web keeps routes/admin_ledger.api_recu).

RECEIPT_MIME_TYPES: dict = dict(al.RECEIPT_MIME_TYPES)
RECEIPT_EXTENSIONS: tuple = tuple(al.RECEIPT_EXTENSIONS)
MAX_RECEIPT_SIZE: int = al.MAX_RECEIPT_SIZE
RECEIPT_TYPE_REFUSED_FR: str = al.RECEIPT_TYPE_REFUSED_FR
RECEIPT_OBJECTS_SEGMENT: str = al.RECEIPT_OBJECTS_SEGMENT
RECEIPT_ATTACHED: str = al.RECEIPT_ATTACHED
RECEIPT_ALREADY: str = al.RECEIPT_ALREADY
RECEIPT_REFUSED: str = al.RECEIPT_REFUSED
RECEIPT_CHANGED: str = al.RECEIPT_CHANGED
RECEIPT_ENTRY_GONE: str = al.RECEIPT_ENTRY_GONE
RECEIPT_UNAVAILABLE: str = al.RECEIPT_UNAVAILABLE
RECEIPT_UNCERTAIN: str = al.RECEIPT_UNCERTAIN


def md5_piece(entry: dict) -> str:
    """The MD5 (base64) of *entry*'s receipt OBJECT, reloaded — for a
    receipt attached before the entry stored its digest. Raises when the
    object could not be read (``admin_ledger.receipt_object_md5``)."""
    return al.receipt_object_md5(entry)


def octets_piece(entry: dict, *, max_bytes: int = al.MAX_RECEIPT_SIZE):
    """The bytes of *entry*'s receipt — ``(data, "")`` or ``(None,
    reason)`` (``admin_ledger.get_receipt_bytes``)."""
    return al.get_receipt_bytes(entry, max_bytes=max_bytes)


def joindre_piece_televersee(
    tx_id: str, source, *, object_id: str, filename: str, uid: str,
    expected_path: str, expected_md5: str,
) -> "al.ReceiptOutcome":
    """Attach an uploaded, checked object to entry *tx_id* as its pièce
    justificative, or replace the one it carries — the replaced file KEPT
    (``admin_ledger.attach_uploaded_receipt``: its outcome, unchanged)."""
    return al.attach_uploaded_receipt(
        tx_id, source, object_id=object_id, filename=filename, uid=uid,
        expected_path=expected_path, expected_md5=expected_md5,
    )
