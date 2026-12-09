"""Financial statements and write-off journal snapshot orchestration.

Reads all required collections in a single read-only Firestore transaction
using strict whole-collection readers; truncated or failed reads mark the
affected sections unavailable rather than zero.
"""

from __future__ import annotations

from datetime import date, datetime

from google.api_core import exceptions as api_exceptions
from google.cloud import firestore

from models import admin_ledger as al
from models import expense, full_reads, invoice, time_entry, trust
from models import financial_statements as fs
from utils.logging_setup import log_unexpected

#: Each collection's strict reader, in ``fs.COLLECTIONS`` order (pinned).
READERS = {
    "admin_accounts": al.list_accounts_strict,
    "admin_transactions": al.list_all_transactions_strict,
    "admin_reconciliations": al.list_reconciliations_strict,
    "invoices": invoice.list_invoices_strict,
    "trust_accounts": trust.list_accounts_strict,
    "trust_transactions": trust.list_all_transactions_strict,
    "time_entries": time_entry.list_all_strict,
    "expenses": expense.list_all_strict,
}


def _root_error(exc: BaseException) -> BaseException:
    """Unwrap the underlying GoogleAPIError when transactional rollback masks BeginTransaction."""
    seen = exc
    while seen is not None:
        if isinstance(seen, api_exceptions.GoogleAPIError):
            return seen
        seen = seen.__context__
    return exc


def read_snapshot(names: tuple = fs.COLLECTIONS) -> fs.Snapshot:
    """Read *names* in one read-only transaction; failed collections populate ``failures``."""
    snapshot = fs.Snapshot()
    transaction = al.db.transaction(read_only=True)

    @firestore.transactional
    def _read(txn) -> None:
        for name in names:
            try:
                setattr(snapshot, name, READERS[name](txn))
            except full_reads.TruncatedRead:
                snapshot.failures[name] = "truncated"
                log_unexpected("financial statements: read truncated",
                               exc_info=False, collection=name)
            except Exception as exc:
                snapshot.failures[name] = "read"
                log_unexpected("financial statements: read failed",
                               exc_info=False, collection=name,
                               error_type=type(exc).__name__)

    try:
        _read(transaction)
    except Exception as exc:
        # The transaction could not begin, or its empty commit failed: no
        # read of it is vouched for.
        log_unexpected("financial statements: read transaction failed",
                       exc_info=False, error_type=type(_root_error(exc)).__name__)
        lost = fs.Snapshot()
        lost.failures = {name: "read" for name in names}
        return lost
    return snapshot


def row_counts(snapshot: fs.Snapshot) -> dict:
    """Return ``{collection: count}`` for successfully read collections (no PII)."""
    return {name: len(getattr(snapshot, name)) for name in fs.COLLECTIONS
            if getattr(snapshot, name) is not None}


def build(period, *, today: date, now: datetime) -> tuple:
    """Return ``(statements, presentation, row_counts)`` for *period*."""
    snapshot = read_snapshot()
    statements = fs.compute(snapshot, period, today=today, now=now)
    return statements, fs.present(statements), row_counts(snapshot)


def build_series(periods: list, *, today: date, now: datetime) -> tuple:
    """Compute statements for all *periods* from one consistent snapshot."""
    snapshot = read_snapshot()
    return [fs.compute(snapshot, p, today=today, now=now) for p in periods], snapshot


JOURNAL_COLLECTIONS = ("invoices",)


def build_write_off_journal(period, *, today: date) -> fs.WriteOffJournal:
    """Build the write-off and interest journal for *period* from a strict invoice snapshot."""
    return fs.write_off_journal(read_snapshot(JOURNAL_COLLECTIONS), period,
                                today=today)
