"""Test helpers attaching synthetic bank statements (art. 32) before calling
complete_reconciliation on trust or admin registers."""

from __future__ import annotations

from datetime import datetime, timezone
from unittest import mock

from models import releve_conciliation as rc
from tests._fake_gcs import FakeBucket

#: PDF header bytes accepted by the statement sniffer.
PDF = b"%PDF-1.7 " + b"releve de compte fictif " * 20

STATEMENT_ID = "0b6c7f3e-2d4a-4e8b-9c1d-5a7e3f9b2c4d"


def _register(model) -> str:
    for register, collection in rc.REGISTERS.items():
        if model.RECONCILIATIONS_COLLECTION == collection:
            return register
    raise AssertionError(f"not a register model: {model!r}")


def joindre(model, rec_id: str, *, uid: str = "u1", bucket=None) -> dict:
    """Seed a synthetic statement on rec_id (and in bucket if provided)."""
    register = _register(model)
    fields = {
        "statement_id": STATEMENT_ID,
        "statement_storage_path": rc.storage_path(
            uid, register, rec_id, STATEMENT_ID, ".pdf"),
        "statement_file_type": "application/pdf",
        "statement_file_size": 1234,
        "statement_md5": "",
        "statement_attached_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
    }
    (model.db.collection(model.RECONCILIATIONS_COLLECTION)
     .document(rec_id).update(fields))
    if bucket is not None:
        bucket.put(fields["statement_storage_path"], PDF,
                   content_type="application/pdf")
    return fields


def completer(model, rec_id: str, cleared_tx_ids: list):
    """Attach a synthetic statement and run model.complete_reconciliation."""
    bucket = FakeBucket()
    joindre(model, rec_id, bucket=bucket)
    with mock.patch.object(rc.storage, "bucket", lambda: bucket):
        return model.complete_reconciliation(rec_id, cleared_tx_ids)
