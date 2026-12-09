"""Test helpers rebuilding historical trust ledger shapes (standalone fee entries,
mismatched object/sens, single inter-dossier legs) rejected by current public writes."""

from __future__ import annotations

from datetime import datetime, timezone

#: Accepted payee under test defaults (art. 58 Barreau; matches ORGANISATION_SEED).
FEE_PAYEE = "Poirier Lavoie, avocat"


def legacy_fee_entry(data: dict) -> dict:
    """Build a standalone trust fee-payment leg bypassing models/fee_payment."""
    from google.cloud import firestore

    from models import trust

    data = {**data, "purpose": trust.FEE_PAYMENT_PURPOSE}
    data.setdefault("direction", "déboursé")
    ctx, reason, _clean = trust._prepare_create(
        data, reserved_ok=(trust.FEE_PAYMENT_PURPOSE,)
    )
    assert reason is None, reason
    now = datetime.now(timezone.utc)
    out: dict = {}

    @firestore.transactional
    def _create(txn):
        reads = trust._read_create(txn, ctx)
        out.update(trust._stage_create(txn, ctx, reads, now))

    _create(trust.db.transaction())
    return out["entry"]


def legacy_fee_reversal(tx_id: str, reason: str) -> dict:
    """Build a standalone trust fee-payment reversal."""
    from google.cloud import firestore

    from models import trust

    now = datetime.now(timezone.utc)
    today = trust._today_midnight_utc()
    out: dict = {}

    @firestore.transactional
    def _reverse(txn):
        ctx = trust._read_reverse(txn, tx_id, today, fee_payment_ok=True)
        out.update(trust._stage_reverse(txn, ctx, reason, today, now))

    _reverse(trust.db.transaction())
    return out["reversal"]


def legacy_trust_entry(data: dict) -> dict:
    """Build a legacy trust entry bypassing current direction and inter-dossier refusals."""
    from google.cloud import firestore

    from models import trust

    purpose = data["purpose"]
    ctx, reason, _clean = trust._prepare_create({**data, "purpose": "autre"})
    assert reason is None, reason
    ctx["purpose"] = purpose
    ctx["clean"]["purpose"] = purpose
    now = datetime.now(timezone.utc)
    out: dict = {}

    @firestore.transactional
    def _create(txn):
        reads = trust._read_create(txn, ctx)
        out.update(trust._stage_create(txn, ctx, reads, now))

    _create(trust.db.transaction())
    return out["entry"]
