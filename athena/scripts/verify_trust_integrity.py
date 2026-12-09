"""Verify trust-register integrity. READ-ONLY — writes nothing.

Checks:
  1. ``balance_after_account`` == running book balance (legacy inter-dossier
     transfer déboursé leg carrying pair net balance is a NOTE);
  2. account ``book_balance`` / ``bank_balance`` == Σ deltas;
  3. per (dossier, client): ``balance_after_client`` and dossier maps == Σ deltas;
  4. per dossier: ``trust_balance`` == Σ clients;
  5. completed reconciliations re-prove at ``period_end`` (pre-as-of rework is NOTE);
  6. ``cleared_date`` coherence and clearing lock floor against closed periods;
  7. per account: non-decreasing dates in ``sequence`` order, none in future, unique seqs;
  8. NOTE history checks (lock floor, art. 57/72 cash, art. 58 fee methods/payee,
     retainer double-count, unreversed corrections, transfer pair/purpose rules);
  9. dossier-side trust maps backed by rows, and negative client shortfalls;
 10. trust fee-payment / admin recette linkage (and bridged Ops → Trust advances);
 11. NOTE: date-only fields carrying a non-midnight UTC time;
 12. continuous sequence numbering (missing numbers are :class:`Reviewable`).

Exit 1 on écart, 2 on notes only, 0 when clean. Supports ``--revue FICHIER``.
"""

import argparse
import sys
from collections import defaultdict
from datetime import date, datetime, timezone
from typing import Optional

from google.cloud.firestore_v1.base_query import FieldFilter

from models import admin_ledger, db, fee_payment, trust
from models import settings as settings_model
from models.dossier import get_dossier
from scripts.findings_review import Reviewable, report
from tz import to_mtl
from utils.deadlines import today_mtl

# Entries read during the last collect(), keyed by id for finding_key().
_LAST_ENTRIES: dict[str, dict] = {}

# Cutoff instant separating legacy non-as-of reconciliations from current ones.
AS_OF_REWORK_AT = datetime(2026, 7, 30, 2, 37, 43, tzinfo=timezone.utc)

# Cutoff instant when naming an administration account became mandatory on fee payments.
D4_RULE_AT = datetime(2026, 8, 17, 15, 23, 44, tzinfo=timezone.utc)

_FEE_PAYMENT_PURPOSE = "virement_honoraires"
_BORN_CLEARED_PURPOSES = (trust.TRANSFER_PURPOSE, trust.REVERSAL_PURPOSE)


def _account_transactions(account_id: str) -> list[dict]:
    return [
        d.to_dict()
        for d in db.collection(trust.TRANSACTIONS_COLLECTION)
        .where(filter=FieldFilter("account_id", "==", account_id))
        .order_by("sequence")
        .stream()
    ]


def _sum(txs, key):
    return sum(
        trust.compute_deltas(t.get("direction", ""), int(t.get("amount", 0)), t.get("status", ""))[key]
        for t in txs
    )


def _day(value) -> Optional[date]:
    """UTC calendar day of a date-only field (stored at midnight UTC)."""
    v = trust._as_utc(value)
    return v.date() if isinstance(v, datetime) else None


def _instant(value) -> Optional[datetime]:
    """A true timestamp as tz-aware UTC, or None."""
    v = trust._as_utc(value)
    return v if isinstance(v, datetime) else None


def _stamp(value) -> str:
    """A true timestamp as the lawyer reads it — Montréal wall clock."""
    v = _instant(value)
    return to_mtl(v).strftime("%Y-%m-%d %H:%M") if v else "date inconnue"


def _pre_as_of(rec: dict) -> bool:
    """Completed before the as-of rework — or at an unknown instant, which
    cannot be placed after it."""
    completed = _instant(rec.get("completed_date"))
    return completed is None or completed < AS_OF_REWORK_AT


def _rec_label(rec: dict) -> str:
    return (
        f"conciliation {rec.get('id')} (fin de période {_day(rec.get('period_end'))}, "
        f"complétée le {_stamp(rec.get('completed_date'))})"
    )


def _where(aid: str, tx: dict) -> str:
    return f"compte {aid} seq {tx.get('sequence')} (écriture {tx.get('id')})"


def _born_cleared(tx: dict) -> bool:
    """Transfer legs, their pair reversals, and bridged ops→trust advances are created compensée."""
    return (
        (bool(tx.get("related_transaction_id")) and tx.get("purpose") in _BORN_CLEARED_PURPOSES)
        or (bool(tx.get("admin_transaction_id")) and tx.get("purpose") == "avance_honoraires")
    )


def _legacy_transfer_leg(tx: dict, stored: int, expected: int, by_sequence: dict) -> bool:
    """True for legacy first-leg inter-dossier transfers that froze the pair's net balance."""
    if tx.get("purpose") != trust.TRANSFER_PURPOSE or tx.get("direction") != "déboursé":
        return False
    pair_id = tx.get("related_transaction_id")
    if not pair_id:
        return False
    pair = by_sequence.get((tx.get("sequence") or 0) + 1)
    if (not pair or pair.get("id") != pair_id
            or pair.get("purpose") != trust.TRANSFER_PURPOSE
            or pair.get("direction") != "recette"
            or pair.get("related_transaction_id") != tx.get("id")):
        return False
    return stored - expected == int(tx.get("amount", 0) or 0)


# ── check 5 ───────────────────────────────────────────────────────────────


def _check_reproof(aid: str, by_period: list[dict], problems: list, notes: list) -> None:
    for rec in by_period:
        try:
            ctx = trust.reconciliation_as_of_context(aid, rec.get("period_end"))
        except Exception as exc:
            problems.append(
                f"{_rec_label(rec)}: contexte as-of illisible ({type(exc).__name__})"
            )
            continue
        outstanding = ctx["fixed_outstanding_total"] + sum(
            int(e.get("amount", 0)) for e in ctx["outstanding"]
        )
        in_transit = ctx["fixed_in_transit_total"] + sum(
            int(e.get("amount", 0)) for e in ctx["in_transit"]
        )
        variance = trust.reconciliation_variance(
            int(rec.get("statement_balance") or 0), ctx["book_as_of"],
            outstanding, in_transit,
        )
        if variance == 0:
            continue
        line = (
            f"{_rec_label(rec)}: ne se re-prouve plus à sa fin de période — "
            f"écart {variance} cents"
        )
        if _pre_as_of(rec):
            notes.append(
                f"{line}. Complétée avant la conciliation « as-of » du "
                f"2026-07-29 (commit 945572a), sous l'ancienne définition des "
                f"écritures cochables : à revoir avec l'avocat, pas une "
                f"anomalie établie."
            )
        else:
            problems.append(
                f"{line} (une écriture ou une compensation datée dans la "
                f"période close l'a déplacée — voir les contrôles 6 et 8)"
            )


# ── check 6 ───────────────────────────────────────────────────────────────


def _app_updated_at(tx: dict):
    """The entry's ``updated_at`` as of its last APPLICATION write.

    A rectification by ``scripts/rectify_registers`` stamps a fresh
    ``updated_at`` (house rule: a repair regenerates the etag with the
    stamps), and appends to ``revisions`` the one it replaced — the instant
    check 6 reads as the clear's. The FIRST script revision holds it; later
    ones replaced the script's own stamps."""
    for rev in tx.get("revisions") or []:
        if isinstance(rev, dict) and rev.get("via") == "script" and rev.get("updated_at_before"):
            return rev["updated_at_before"]
    return tx.get("updated_at")


def _clear_bracket(tx: dict, recs_by_id: dict) -> tuple[Optional[datetime], Optional[datetime]]:
    """(earliest, latest) instant at which the entry can have been cleared."""
    rid = tx.get("reconciliation_id")
    if rid and rid in recs_by_id:
        completed = _instant(recs_by_id[rid].get("completed_date"))
        return completed, completed
    updated = _instant(_app_updated_at(tx))
    if not tx.get("reversed_by_id"):
        return updated, updated
    return _instant(tx.get("created_at")), updated


def _check_clearing(
    aid: str, txs: list[dict], recs_by_id: dict, by_period: list[dict],
    today: date, problems: list, notes: list,
) -> None:
    for tx in txs:
        if tx.get("status") != "compensée":
            continue
        where = _where(aid, tx)
        cd = _day(tx.get("cleared_date"))
        if cd is None:
            problems.append(f"{where}: compensée sans date de compensation")
            continue
        own = recs_by_id.get(tx.get("reconciliation_id") or "")
        d = _day(tx.get("date"))
        if d is not None and cd < d:
            line = f"{where}: compensée le {cd}, avant sa propre date ({d})"
            if own is not None and _pre_as_of(own):
                notes.append(
                    f"{line} — par la {_rec_label(own)}, dont l'ancien code "
                    f"datait toute écriture cochée de la fin de période : à "
                    f"revoir avec l'avocat."
                )
            else:
                problems.append(line)
        if cd > today:
            problems.append(f"{where}: date de compensation {cd} dans le futur")
        if _born_cleared(tx):
            continue  # cleared at creation — check 8's lock floor covers it

        earliest, latest = _clear_bracket(tx, recs_by_id)
        violated: list[dict] = []
        undecided: list[dict] = []
        for rec in by_period:
            if own is not None and rec.get("id") == own.get("id"):
                continue
            pe = _day(rec.get("period_end"))
            completed_at = _instant(rec.get("completed_date"))
            if pe is None or completed_at is None or cd > pe:
                continue
            if earliest is not None and earliest > completed_at:
                violated.append(rec)
            elif latest is None or latest > completed_at:
                undecided.append(rec)
        if violated:
            names = ", ".join(_rec_label(r) for r in violated)
            line = (
                f"{where}: compensée au {cd} APRÈS la clôture de la période "
                f"qui couvre cette date — {names}. La compensation l'a sortie "
                f"des écritures encore en circulation à la fin de période : "
                f"la conciliation close ne se prouve plus."
            )
            if all(_pre_as_of(r) for r in violated):
                notes.append(f"{line} (ancienne conciliation : à revoir avec l'avocat)")
            else:
                problems.append(line)
        elif undecided:
            names = ", ".join(_rec_label(r) for r in undecided)
            notes.append(
                f"{where}: compensée au {cd}, dans la période de la {names} ; "
                f"l'écriture a été contre-passée depuis, si bien que l'instant "
                f"de la compensation (avant ou après la clôture) ne se lit plus "
                f"au registre — à vérifier au relevé."
            )


# ── check 7 ───────────────────────────────────────────────────────────────


def _check_date_order(aid: str, txs: list[dict], today: date, problems: list) -> None:
    running_max: Optional[date] = None
    seen: set = set()
    for tx in txs:
        seq = tx.get("sequence")
        where = _where(aid, tx)
        if seq in seen:
            problems.append(f"compte {aid}: numéro de séquence {seq} dupliqué")
        seen.add(seq)
        d = _day(tx.get("date"))
        if d is None:
            problems.append(f"{where}: écriture sans date")
            continue
        if running_max is not None and d < running_max:
            problems.append(
                f"{where}: datée du {d}, alors qu'une écriture antérieure dans "
                f"la séquence est datée du {running_max} — le solde reporté et "
                f"le solde aux livres à une date supposent des dates croissantes"
            )
        if d > today:
            problems.append(
                f"{where}: datée du {d}, dans le futur — la garde d'antidatage "
                f"refuse toute écriture ordinaire jusqu'à cette date"
            )
        running_max = d if running_max is None else max(running_max, d)


# ── check 8 ───────────────────────────────────────────────────────────────


def _valid_cash_refund(tx: dict, by_id: dict, refunds_by_receipt: dict) -> bool:
    """The art. 72 exception, as ``models.trust.create_transaction`` checks
    it: a cash refund citing a standing cash RECEIPT of 7 500 $ or more, same
    account (``by_id`` is one account's), dossier and client, the refunds in
    cash never exceeding it."""
    receipt_id = str(tx.get("cash_receipt_id") or "").strip()
    if tx.get("purpose") != trust.CASH_REFUND_PURPOSE or not receipt_id:
        return False
    receipt = by_id.get(receipt_id)
    if receipt is None:
        return False
    if (
        receipt.get("direction") != "recette"
        or receipt.get("method") != trust.CASH_METHOD
        or receipt.get("purpose") == trust.REVERSAL_PURPOSE
        or receipt.get("reversed_by_id")
        or receipt.get("dossier_id") != tx.get("dossier_id")
        or receipt.get("client_id") != tx.get("client_id")
        or int(receipt.get("amount", 0)) < trust.CASH_REFUND_THRESHOLD
    ):
        return False
    return refunds_by_receipt.get(receipt_id, 0) <= int(receipt.get("amount", 0))


def _invoice(iid: str, invoices: dict, where: str, problems: list):
    """The linked invoice (cached): a dict, None when absent, False when the
    read failed (reported as an écart — a check that cannot read must say
    so, never pass)."""
    if iid not in invoices:
        try:
            snap = db.collection(trust.INVOICES_COLLECTION).document(iid).get()
            invoices[iid] = snap.to_dict() if snap.exists else None
        except Exception as exc:
            problems.append(f"{where}: facture liée {iid} illisible ({type(exc).__name__})")
            invoices[iid] = False
    return invoices[iid]


def _check_history_rules(
    aid: str, txs: list[dict], by_period: list[dict], invoices: dict,
    problems: list, notes: list, payees: list[str],
) -> None:
    """Check 8 historical rule audits (empty *payees* skips payee matching)."""
    by_id = {t.get("id"): t for t in txs}
    refunds_by_receipt: dict = defaultdict(int)
    for t in txs:
        receipt_id = str(t.get("cash_receipt_id") or "").strip()
        if receipt_id and not t.get("reversed_by_id"):
            refunds_by_receipt[receipt_id] += int(t.get("amount", 0))

    for tx in txs:
        where = _where(aid, tx)
        purpose = tx.get("purpose")
        is_correction = purpose == trust.REVERSAL_PURPOSE or bool(tx.get("reverses_id"))

        # Lock floor on create / reverse / transfer.
        created_at = _instant(tx.get("created_at"))
        d = _day(tx.get("date"))
        if created_at is not None and d is not None:
            for rec in by_period:
                pe = _day(rec.get("period_end"))
                completed_at = _instant(rec.get("completed_date"))
                if (pe is not None and completed_at is not None
                        and d <= pe and created_at > completed_at):
                    notes.append(
                        f"{where}: inscrite le {_stamp(created_at)} mais datée "
                        f"du {d}, dans la période déjà close de la "
                        f"{_rec_label(rec)} — le plancher de conciliation la "
                        f"refuse depuis le lot 0b."
                    )
                    break

        if is_correction and tx.get("reversed_by_id"):
            notes.append(
                f"{where}: correction contre-passée à son tour (par "
                f"{tx.get('reversed_by_id')}) — refusé depuis le lot 0b ; pour "
                f"un paiement d'honoraires, les honoraires sont ressortis du "
                f"fidéicommis sans facture ni recette d'administration."
            )

        if trust.is_transfer_pair_leg(tx) and tx.get("reversed_by_id"):
            other = by_id.get(tx.get("related_transaction_id"))
            if other is None or not other.get("reversed_by_id"):
                notes.append(
                    f"{where}: un seul volet du virement inter-dossiers a été "
                    f"contre-passé (autre volet "
                    f"{tx.get('related_transaction_id')}) — le solde d'un seul "
                    f"dossier a bougé, sans mouvement bancaire ni contrepartie."
                )

        if (purpose == trust.TRANSFER_PURPOSE and not is_correction
                and not tx.get("related_transaction_id")):
            notes.append(
                f"{where}: virement inter-dossiers à un seul volet "
                f"({trust.DIRECTION_LABELS.get(tx.get('direction'), tx.get('direction'))}"
                f" de {int(tx.get('amount', 0))} cents) — aucun volet "
                f"contrepartie lié : vérifier avec l'avocat où l'autre moitié "
                f"a été inscrite."
            )

        implied = trust.PURPOSE_DIRECTIONS.get(purpose)
        if implied and tx.get("direction") != implied:
            notes.append(
                f"{where}: objet « {trust.PURPOSE_LABELS.get(purpose, purpose)} » "
                f"inscrit en "
                f"{trust.DIRECTION_LABELS.get(tx.get('direction'), tx.get('direction')).lower()}"
                f" — l'objet dit {'une recette' if implied == 'recette' else 'un déboursé'} ; "
                f"ce couple est refusé à toute nouvelle écriture depuis la "
                f"décision D24 (2026-09-29)."
            )

        # Withdrawal rules exclude corrections and annulled cheques.
        if is_correction or tx.get("status") == "annulée":
            continue
        method = tx.get("method", "")
        if purpose == "virement_honoraires" and method not in trust.FEE_WITHDRAWAL_METHODS:
            notes.append(
                f"{where}: paiement d'honoraires retiré par « "
                f"{trust.METHOD_LABELS.get(method, method)} » — l'art. 58 "
                f"(RLRQ c. B-1, r. 5) n'admet que le chèque à l'ordre de "
                f"l'avocat ou le virement à un compte qui n'est pas en "
                f"fidéicommis."
            )
        if (tx.get("direction") == "déboursé" and method == trust.CASH_METHOD
                and not _valid_cash_refund(tx, by_id, refunds_by_receipt)):
            notes.append(
                f"{where}: retrait en espèces — interdit par l'art. 57 (RLRQ "
                f"c. B-1, r. 5), sauf le remboursement en espèces (art. 72) "
                f"d'une somme de 7 500 $ ou plus reçue en espèces, que cette "
                f"écriture n'établit pas."
            )
        if purpose == "virement_honoraires" and tx.get("invoice_id"):
            iid = tx["invoice_id"]
            invoice = _invoice(iid, invoices, where, problems)
            if invoice is None:
                notes.append(
                    f"{where}: paiement d'honoraires lié à la facture {iid}, "
                    f"introuvable — il n'a plus d'appui vérifiable."
                )
            elif invoice and int(invoice.get("retainer_applied") or 0) > 0:
                notes.append(
                    f"{where}: paiement d'honoraires tiré sur la facture "
                    f"{invoice.get('invoice_number', iid)}, qui impute déjà une "
                    f"provision de {int(invoice.get('retainer_applied') or 0)} "
                    f"cents — la provision est comptée deux fois (refusé depuis "
                    f"le lot 0b)."
                )
            invoice_client = str((invoice or {}).get("client_id") or "").strip()
            if invoice and invoice_client and invoice_client != tx.get("client_id"):
                notes.append(
                    f"{where}: paiement d'honoraires tiré des fonds du client "
                    f"{tx.get('client_id')} pour la facture "
                    f"{invoice.get('invoice_number', iid)}, adressée au client "
                    f"{invoice_client} du dossier — refusé depuis la décision "
                    f"D21 (2026-09-29)."
                )
        if (purpose == "virement_honoraires" and payees
                and fee_payment.match_fee_payee(tx.get("counterparty"), payees) is None):
            notes.append(
                f"{where}: paiement d'honoraires dont le bénéficiaire n'est ni "
                f"l'avocat ni son cabinet, tels que les nomme le profil du "
                f"cabinet — refusé depuis la décision D23 (2026-09-29, "
                f"art. 58)."
            )


# ── check 9 ───────────────────────────────────────────────────────────────


def _check_client_balances(couple_rows: dict, dossier_book: dict, problems: list) -> None:
    # Shortfalls, from the register itself — the truth, not the maps.
    for (did, cid), rows in sorted(couple_rows.items()):
        book = _sum(rows, "book")
        cleared = _sum(rows, "cleared")
        if book < 0 or cleared < 0:
            problems.append(
                f"dossier {did}/{cid}: découvert en fidéicommis — solde aux "
                f"livres {book} cents, fonds compensés {cleared} cents. Il est "
                f"sorti plus d'argent pour ce client qu'il n'en a été déposé et "
                f"compensé : l'écart est à combler."
            )

    # Stored balances that no register row backs at all.
    try:
        snaps = list(db.collection(trust.DOSSIERS_COLLECTION).stream())
    except Exception as exc:
        problems.append(f"dossiers: lecture impossible ({type(exc).__name__})")
        return
    for snap in snaps:
        doc = snap.to_dict() or {}
        did = snap.id
        book_map = doc.get("trust_balance_by_client") or {}
        cleared_map = doc.get("trust_cleared_by_client") or {}
        for cid in sorted(set(book_map) | set(cleared_map)):
            if (did, cid) in couple_rows:
                continue  # check 3 compared this couple with its rows
            book = int(book_map.get(cid) or 0)
            cleared = int(cleared_map.get(cid) or 0)
            if book or cleared:
                problems.append(
                    f"dossier {did}/{cid}: solde stocké (livres {book} cents, "
                    f"compensé {cleared} cents) sans aucune écriture au registre"
                )
        if did not in dossier_book and int(doc.get("trust_balance") or 0):
            problems.append(
                f"dossier {did}: trust_balance stocké {doc.get('trust_balance')} "
                f"sans aucune écriture au registre"
            )


# ── check 10 ──────────────────────────────────────────────────────────────


def _admin_rows_by_trust_link(problems: list) -> Optional[tuple[dict, list]]:
    """``(linked, unlinked_recettes)`` — every administration entry carrying
    a ``trust_transaction_id``, keyed by it, and every STANDING recette that
    carries none. ONE stream of the (small) admin register, read-only.
    ``None`` when the read fails, reported as an écart: the linkage is then
    unknown, and an unknown linkage must never read as a clean one."""
    try:
        snaps = list(db.collection(admin_ledger.TRANSACTIONS_COLLECTION).stream())
    except Exception as exc:
        problems.append(
            f"registre d'administration illisible ({type(exc).__name__}) — le "
            f"lien entre les paiements d'honoraires et leurs recettes "
            f"d'administration (D-4) n'a pas pu être vérifié"
        )
        return None
    by_link: dict = defaultdict(list)
    unlinked: list = []
    for snap in snaps:
        row = {**(snap.to_dict() or {})}
        row["id"] = row.get("id") or snap.id
        link = row.get("trust_transaction_id")
        if link:
            by_link[link].append(row)
        # A fee payment's manual recette is revenue: one of the model's
        # REVENUE_KINDS (the one source). The lawyer's apport and an
        # internal transfer from trust never stand for a fee payment.
        elif (row.get("direction") == "recette"
              and row.get("kind") in admin_ledger.REVENUE_KINDS
              and _admin_standing(row)):
            unlinked.append(row)
    return by_link, unlinked


def _manual_recettes(fee: dict, unlinked: list) -> list[dict]:
    """Unlinked standing admin recettes that may correspond manually to *fee*."""
    return fee_payment.manual_recette_candidates(fee, unlinked)


def _admin_standing(row: dict) -> bool:
    return row.get("status") != "annulée" and not row.get("reversed_by_id")


def _check_fee_payment_linkage(
    fee_payments: list[tuple[str, dict]], by_link: dict, unlinked: list,
    problems: list, notes: list,
) -> None:
    fee_ids = {tx.get("id") for _aid, tx in fee_payments}
    for aid, tx in fee_payments:
        where = _where(aid, tx)
        amount = int(tx.get("amount", 0))
        linked = by_link.get(tx.get("id"), [])
        standing = [r for r in linked if _admin_standing(r)]
        standing_total = sum(int(r.get("amount", 0)) for r in standing)
        fee_standing = tx.get("status") != "annulée" and not tx.get("reversed_by_id")

        fee_day = _day(tx.get("date"))
        for r in standing:
            r_day = _day(r.get("date"))
            if fee_day is not None and r_day is not None and r_day < fee_day:
                notes.append(
                    f"{where}: recette d'administration {r.get('id')} datée du "
                    f"{r_day}, AVANT le paiement d'honoraires qu'elle porte "
                    f"({fee_day}) — l'argent n'a pas pu arriver au compte "
                    f"d'opérations avant de quitter le fidéicommis ; la règle "
                    f"D16 (date d'administration ≥ date du fidéicommis) la "
                    f"refusera."
                )

        if fee_standing:
            if standing_total == amount:
                continue
            if not linked:
                line = (
                    f"{where}: paiement d'honoraires de {amount} cents sorti du "
                    f"fidéicommis sans aucune recette d'administration qui "
                    f"l'adosse (D-4) — le compte d'opérations ne voit pas cet "
                    f"argent"
                )
                manual = _manual_recettes(tx, unlinked)
                created = _instant(tx.get("created_at"))
                if manual:
                    ids = ", ".join(str(r.get("id")) for r in manual)
                    notes.append(
                        f"{where}: paiement d'honoraires de {amount} cents sans "
                        f"recette d'administration LIÉE ; une recette non liée "
                        f"du même montant existe ({ids}), probablement "
                        f"inscrite à la main après l'échec de la recette "
                        f"automatique — à confirmer avec l'avocat (le lien ne "
                        f"se pose pas depuis l'application)."
                    )
                elif created is not None and created >= D4_RULE_AT:
                    problems.append(line)
                else:
                    notes.append(
                        f"{line}. Inscrit avant la règle D-4 du 2026-08-17 "
                        f"(commit e719588), quand le compte d'administration "
                        f"était facultatif ; la reprise des encaissements du "
                        f"même jour devait l'adosser — à revoir avec l'avocat."
                    )
                continue
            problems.append(
                f"{where}: paiement d'honoraires de {amount} cents, mais les "
                f"recettes d'administration encore debout qui le portent "
                f"totalisent {standing_total} cents (D-4) — le compte "
                f"d'opérations (et, pour un encaissement, le paiement inscrit "
                f"sur la facture) en diverge d'autant"
            )
        elif standing_total:
            ids = ", ".join(str(r.get("id")) for r in standing)
            problems.append(
                f"{where}: paiement d'honoraires "
                f"{'annulé' if tx.get('status') == 'annulée' else 'contre-passé'}"
                f", mais {standing_total} cents de recette d'administration liée "
                f"restent debout ({ids}) — l'argent revenu au fidéicommis est "
                f"encore compté au compte d'opérations"
            )

    for link in sorted(set(by_link) - fee_ids):
        standing = [
            r for r in by_link[link]
            if _admin_standing(r)
            and not (r.get("kind") == "virement_interne_sortant" and r.get("transfer_purpose") == "avances")
        ]
        if not standing:
            continue
        ids = ", ".join(str(r.get("id")) for r in standing)
        total = sum(int(r.get("amount", 0)) for r in standing)
        problems.append(
            f"recette(s) d'administration {ids} ({total} cents) liée(s) à "
            f"l'écriture du fidéicommis {link}, qui n'est pas un paiement "
            f"d'honoraires du registre — un lien que rien n'adosse"
        )


def _check_advance_transfer_linkage(
    bridged_advances: list[tuple[str, dict]], by_link: dict, problems: list,
) -> None:
    """Every bridged Ops → Trust advance (`avance_honoraires` + `admin_transaction_id`)
    must match a linked `virement_interne_sortant` (`transfer_purpose='avances'`)."""
    trust_ids = {tx.get("id") for _aid, tx in bridged_advances}
    for aid, tx in bridged_advances:
        where = _where(aid, tx)
        amount = int(tx.get("amount", 0))
        admin_id = tx.get("admin_transaction_id") or ""
        linked = [
            r for r in by_link.get(tx.get("id"), [])
            if r.get("kind") == "virement_interne_sortant" and r.get("transfer_purpose") == "avances"
        ]
        standing = [r for r in linked if _admin_standing(r)]
        trust_standing = tx.get("status") != "annulée" and not tx.get("reversed_by_id")
        if trust_standing:
            if not standing:
                problems.append(
                    f"{where}: dépôt d'avances lié à l'administration {admin_id}, "
                    f"sans virement sortant d'administration actif"
                )
            elif len(standing) != 1 or standing[0].get("id") != admin_id:
                problems.append(
                    f"{where}: lien asymétrique avec le registre d'administration"
                )
            elif int(standing[0].get("amount", 0)) != amount:
                problems.append(
                    f"{where}: montant ({amount}) ≠ virement d'administration "
                    f"({standing[0].get('amount')})"
                )
        elif standing:
            ids = ", ".join(str(r.get("id")) for r in standing)
            problems.append(
                f"{where}: dépôt d'avances annulé ou contre-passé, mais "
                f"virement d'administration {ids} toujours actif"
            )
    for link in sorted(set(by_link) - trust_ids):
        standing = [
            r for r in by_link[link]
            if _admin_standing(r)
            and r.get("kind") == "virement_interne_sortant"
            and r.get("transfer_purpose") == "avances"
        ]
        if not standing:
            continue
        ids = ", ".join(str(r.get("id")) for r in standing)
        problems.append(
            f"virement d'avances d'administration {ids} lié à l'écriture du "
            f"fidéicommis {link}, qui n'est pas un dépôt d'avances lié"
        )


# ── check 11 ──────────────────────────────────────────────────────────────

_DATE_ONLY_FIELDS = (("date", "date de l'écriture"), ("cleared_date", "date de compensation"))


def _time_of_day(value) -> Optional[datetime]:
    """*value* as tz-aware UTC when it is NOT at midnight UTC, else None."""
    v = _instant(value)
    if v is None or (v.hour, v.minute, v.second, v.microsecond) == (0, 0, 0, 0):
        return None
    return v


def _check_date_times(aid: str, txs: list[dict], notes: list) -> None:
    for tx in txs:
        for field, label in _DATE_ONLY_FIELDS:
            v = _time_of_day(tx.get(field))
            if v is None:
                continue
            notes.append(
                f"{_where(aid, tx)}: {label} enregistrée {v.strftime('%Y-%m-%d %H:%M')} UTC "
                f"({to_mtl(v).strftime('%Y-%m-%d %H:%M')} à Montréal) — une date seule "
                f"s'inscrit à minuit UTC : cette valeur a été écrite hors de "
                f"l'application (la console Firestore saisit en heure locale). "
                f"L'application la lit partout comme le {v.date()} ; à ramener à "
                f"minuit de ce jour."
            )


# ── check 12 ──────────────────────────────────────────────────────────────


def _number_ranges(numbers: list[int]) -> str:
    """« 96–97 », « 5, 9–11 »: consecutive runs joined, ascending."""
    runs: list[list[int]] = []
    for n in sorted(numbers):
        if runs and n == runs[-1][1] + 1:
            runs[-1][1] = n
        else:
            runs.append([n, n])
    return ", ".join(str(a) if a == b else f"{a}–{b}" for a, b in runs)


def _check_numbering(aid: str, txs: list[dict], problems: list) -> None:
    present = {s for s in (tx.get("sequence") for tx in txs) if isinstance(s, int) and s >= 1}
    try:
        snap = db.collection(trust.COUNTERS_COLLECTION).document(trust._counter_id(aid)).get()
        counter = int((snap.to_dict() or {}).get("seq", 0)) if snap.exists else 0
    except Exception as exc:
        problems.append(
            f"compte {aid}: compteur de séquence illisible ({type(exc).__name__}) — "
            f"la continuité de la numérotation n'a pas été vérifiée"
        )
        return
    highest = max(present) if present else 0
    if counter < highest:
        problems.append(
            f"compte {aid}: compteur de séquence {counter} en deçà du plus haut "
            f"numéro inscrit ({highest}) — la prochaine écriture réutiliserait un "
            f"numéro"
        )
    missing = sorted(set(range(1, max(counter, highest) + 1)) - present)
    if missing:
        problems.append(Reviewable(
            f"compte {aid}: numéro(s) {_number_ranges(missing)} absent(s) du "
            f"registre — l'application ne supprime jamais une écriture au "
            f"fidéicommis : celle-ci l'a été hors de l'application. Le registre "
            f"de l'art. 38 doit être complet, même quand les soldes figés autour "
            f"du trou concordent encore ; à rétablir depuis une sauvegarde, ou à "
            f"expliquer (revue)."
        ))


# ── a stable read ─────────────────────────────────────────────────────────

#: Full passes the run makes before it stops looking for a stable read.
STABLE_READ_ATTEMPTS = 3


def _write_marks() -> dict:
    """Read ``update_time`` of all trust and admin accounts to detect concurrent writes."""
    marks: dict = {}
    for collection in (trust.ACCOUNTS_COLLECTION, admin_ledger.ACCOUNTS_COLLECTION):
        for snap in db.collection(collection).stream():
            marks[(collection, snap.id)] = snap.update_time
    return marks


def collect_stable(attempts: int = STABLE_READ_ATTEMPTS) -> tuple[list[str], list[str]]:
    """:func:`collect` on a read no write crossed — re-run up to *attempts*
    times. When every pass was crossed, the last pass's findings are
    returned with an écart ahead of them saying so: an unstable read never
    concludes « clean », and never presents its figures as established."""
    problems: list[str] = []
    notes: list[str] = []
    for attempt in range(1, attempts + 1):
        before = _write_marks()
        problems, notes = collect()
        if _write_marks() == before:
            return problems, notes
        if attempt < attempts:
            print(
                f"Le registre a changé pendant la lecture (une écriture a été "
                f"validée) — nouvelle passe ({attempt + 1}/{attempts})."
            )
    problems.insert(
        0,
        f"le registre a changé pendant chacune des {attempts} passes (des "
        f"écritures sont en cours) : les constats ci-dessous peuvent ne "
        f"refléter que ces écritures — relancer quand personne n'écrit au "
        f"fidéicommis ni à l'administration",
    )
    return problems, notes


# ── the run ───────────────────────────────────────────────────────────────


def collect() -> tuple[list[str], list[str]]:
    """Run every check; return ``(problems, notes)``. Reads only."""
    problems: list[str] = []
    notes: list[str] = []
    _LAST_ENTRIES.clear()
    today = today_mtl()
    accounts = trust.list_accounts()
    print(f"Comptes en fidéicommis : {len(accounts)}")

    # Union of every dossier/client couple's rows, across all accounts, so the
    # denormalized dossier maps (which aggregate all accounts) recompute right.
    couple_rows: dict[tuple, list[dict]] = defaultdict(list)
    dossier_book: dict[str, int] = defaultdict(int)
    invoices: dict = {}
    fee_payments: list[tuple[str, dict]] = []
    bridged_advances: list[tuple[str, dict]] = []
    # Strict payee allowlist from settings/cabinet (never fail-open fallback).
    try:
        payees = fee_payment.guard_fee_payees()
    except settings_model.CabinetIllisible:
        payees = []
        problems.append(
            "profil du cabinet (Paramètres) illisible — le contrôle du "
            "bénéficiaire des paiements d'honoraires (D23, art. 58) n'a pas "
            "été fait"
        )

    for account in accounts:
        aid = account["id"]
        txs = _account_transactions(aid)
        print(f"  · {account.get('name', aid)} : {len(txs)} écriture(s)")
        for tx in txs:
            if tx.get("id"):
                _LAST_ENTRIES[tx["id"]] = tx

        # 1. Running account balance (balance_after_account) per row.
        running = trust.recompute_running_balances(txs, "journal")
        by_sequence = {tx.get("sequence"): tx for tx in txs}
        for tx, expected in zip(txs, running):
            stored = int(tx.get("balance_after_account", 0))
            if stored == expected:
                continue
            if _legacy_transfer_leg(tx, stored, expected, by_sequence):
                notes.append(
                    f"{_where(aid, tx)}: premier volet d'un virement "
                    f"inter-dossiers inscrit avant le lot 5 — son solde "
                    f"courant figé ({stored}) est celui de la paire ({expected} "
                    f"+ {int(tx.get('amount', 0))}) ; le registre étant en "
                    f"ajout seul, il le garde (le journal PDF l'imprime tel "
                    f"quel ; les soldes du compte, du dossier et du client sont "
                    f"justes)"
                )
                continue
            problems.append(
                f"compte {aid} seq {tx.get('sequence')}: "
                f"balance_after_account stocké {stored} ≠ recalculé {expected}"
            )

        # 2. Denormalized account book + bank totals.
        book = _sum(txs, "book")
        bank = _sum(txs, "bank")
        if book != int(account.get("book_balance", 0)):
            problems.append(
                f"compte {aid}: book_balance stocké {account.get('book_balance')} ≠ recalculé {book}"
            )
        if bank != int(account.get("bank_balance", 0)):
            problems.append(
                f"compte {aid}: bank_balance stocké {account.get('bank_balance')} ≠ recalculé {bank}"
            )

        for t in txs:
            if t.get("dossier_id") and t.get("client_id"):
                couple_rows[(t["dossier_id"], t["client_id"])].append(t)
            if t.get("purpose") == _FEE_PAYMENT_PURPOSE:
                fee_payments.append((aid, t))
            if t.get("purpose") == "avance_honoraires" and t.get("admin_transaction_id"):
                bridged_advances.append((aid, t))

        try:
            recs = trust.list_reconciliations(aid)
        except Exception as exc:
            problems.append(f"compte {aid}: conciliations illisibles ({type(exc).__name__})")
            recs = []
        recs_by_id = {r.get("id"): r for r in recs}
        by_period = sorted(
            (r for r in recs if r.get("status") == "complétée"),
            key=lambda r: _day(r.get("period_end")) or date.min,
        )

        _check_reproof(aid, by_period, problems, notes)                             # 5
        _check_clearing(aid, txs, recs_by_id, by_period, today, problems, notes)    # 6
        _check_date_order(aid, txs, today, problems)                                # 7
        _check_history_rules(aid, txs, by_period, invoices, problems, notes,
                             payees)                                                # 8
        _check_date_times(aid, txs, notes)                                          # 11
        _check_numbering(aid, txs, problems)                                        # 12

    # 3. Per (dossier, client): running balance_after_client + the two maps.
    for (did, cid), rows in couple_rows.items():
        # Creation order across accounts (sequence is per-account only).
        rows.sort(key=lambda t: (t.get("created_at") or 0, t.get("sequence", 0)))
        running = trust.recompute_running_balances(rows, "carte")
        for tx, expected in zip(rows, running):
            stored = int(tx.get("balance_after_client", 0))
            if stored != expected:
                problems.append(
                    f"dossier {did}/{cid} seq {tx.get('sequence')}: "
                    f"balance_after_client stocké {stored} ≠ recalculé {expected}"
                )
        book = _sum(rows, "book")
        cleared = _sum(rows, "cleared")
        dossier_book[did] += book

        dossier = get_dossier(did)
        if not dossier:
            problems.append(f"dossier {did} introuvable pour le couple {cid}")
            continue
        stored_book = int((dossier.get("trust_balance_by_client") or {}).get(cid, 0))
        stored_cleared = int((dossier.get("trust_cleared_by_client") or {}).get(cid, 0))
        if stored_book != book:
            problems.append(
                f"dossier {did}/{cid}: trust_balance_by_client stocké {stored_book} ≠ recalculé {book}"
            )
        if stored_cleared != cleared:
            problems.append(
                f"dossier {did}/{cid}: trust_cleared_by_client stocké {stored_cleared} ≠ recalculé {cleared}"
            )

    # 4. Per-dossier trust_balance == Σ its clients' book.
    for did, total in dossier_book.items():
        dossier = get_dossier(did)
        if dossier and int(dossier.get("trust_balance", 0)) != total:
            problems.append(
                f"dossier {did}: trust_balance stocké {dossier.get('trust_balance')} ≠ recalculé {total}"
            )

    # 9. Per-client balances from the dossier side, and shortfalls.
    _check_client_balances(couple_rows, dossier_book, problems)

    # 10. Every fee payment's administration recette, both directions.
    admin_rows = _admin_rows_by_trust_link(problems)
    if admin_rows is not None:
        by_link, unlinked = admin_rows
        _check_fee_payment_linkage(fee_payments, by_link, unlinked, problems, notes)
        _check_advance_transfer_linkage(bridged_advances, by_link, problems)
    return problems, notes


def main(argv: Optional[list[str]] = None) -> int:
    """Run every check and print the findings. *argv* is the command line
    after the module name; ``None`` (a call from code) means no option."""
    parser = argparse.ArgumentParser(prog="python -m scripts.verify_trust_integrity")
    parser.add_argument(
        "--revue", metavar="FICHIER",
        help="fichier JSON des constats déjà revus (scripts/findings_review.py)",
    )
    args = parser.parse_args(argv if argv is not None else [])
    problems, notes = collect_stable()
    return report(
        problems, notes, entries=_LAST_ENTRIES, review_path=args.revue,
        clean_line="✅ Aucun écart : le registre et les soldes dénormalisés concordent.",
    )


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
