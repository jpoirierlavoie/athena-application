"""Dashboard route — at-a-glance summary after login."""

import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

from flask import Blueprint, render_template

from auth import login_required
from utils import deadlines
from tz import MTL

logger = logging.getLogger(__name__)

dashboard_bp = Blueprint("dashboard", __name__)

_DASHBOARD_POOL = ThreadPoolExecutor(max_workers=6, thread_name_prefix="dash")
_STATS_POOL = ThreadPoolExecutor(max_workers=5, thread_name_prefix="dash-stats")

# Issued statuses matching ``invoice.get_outstanding_totals``.
_OUTSTANDING_LINK_LABELS = {"envoyée": "Envoyées", "en_retard": "En retard"}


@dashboard_bp.route("/")
@login_required
def index() -> str:
    """Render the main dashboard with schedule, urgent items, and stats."""
    now = datetime.now(timezone.utc)
    today = now.astimezone(MTL).date()

    f_short_term = _DASHBOARD_POOL.submit(_get_hearings_from_day, today, now + timedelta(days=7))
    f_long_term = _DASHBOARD_POOL.submit(_get_hearings_in_range, now + timedelta(days=7), now + timedelta(days=60))
    f_urgent_tasks = _DASHBOARD_POOL.submit(_get_urgent_tasks, now)
    f_urgent_steps = _DASHBOARD_POOL.submit(_get_urgent_protocol_steps, now)
    f_prescription = _DASHBOARD_POOL.submit(_get_prescription_alerts, now)
    f_stats = _DASHBOARD_POOL.submit(_get_quick_stats)

    short_term_hearings = f_short_term.result()
    long_term_hearings = f_long_term.result()
    urgent_tasks = f_urgent_tasks.result()
    urgent_protocol_steps = f_urgent_steps.result()
    prescription_alerts = f_prescription.result()
    stats = f_stats.result()

    return render_template(
        "dashboard/index.html",
        short_term_hearings=short_term_hearings,
        long_term_hearings=long_term_hearings,
        urgent_tasks=urgent_tasks,
        urgent_protocol_steps=urgent_protocol_steps,
        prescription_alerts=prescription_alerts,
        stats=stats,
        now=now,
    )


def _get_hearings_in_range(date_from: datetime, date_to: datetime) -> list[dict]:
    """Return non-cancelled hearings in a date range, chronologically."""
    try:
        from models.hearing import list_hearings_in_range
        hearings = list_hearings_in_range(date_from, date_to)
        return [
            h for h in hearings
            if h.get("status") not in ("annulée",)
        ]
    except Exception:
        return []


def _get_hearings_from_day(day: date, date_to: datetime) -> list[dict]:
    """Return non-cancelled hearings on or after civil ``day`` through ``date_to``."""
    try:
        from models.hearing import (
            civil_day_floor,
            list_hearings_in_range,
            on_or_after_day,
        )
        hearings = on_or_after_day(
            list_hearings_in_range(civil_day_floor(day), date_to), day
        )
        return [
            h for h in hearings
            if h.get("status") not in ("annulée",)
        ]
    except Exception:
        return []


def _get_urgent_tasks(now: datetime) -> list[dict]:
    """Return open tasks due within 14 days or overdue, overdue first."""
    try:
        from models.task import list_urgent_tasks
        cutoff = now + timedelta(days=14)
        urgent = list_urgent_tasks(cutoff)
        today = now.astimezone(MTL).date()
        for t in urgent:
            t["_overdue"] = deadlines.is_past_due(t.get("due_date"), today=today)
            t["_days_left"] = deadlines.days_until(t.get("due_date"), today=today)
        urgent.sort(key=lambda t: (not t.get("_overdue", False), t.get("due_date") or now))
        return urgent
    except Exception:
        return []


def _get_urgent_protocol_steps(now: datetime) -> list[dict]:
    """Return protocol steps due within 14 days or overdue."""
    try:
        from models.protocol import list_urgent_steps
        cutoff = now + timedelta(days=14)
        urgent_steps = list_urgent_steps(cutoff)
        today = now.astimezone(MTL).date()
        for step in urgent_steps:
            deadline = step.get("deadline_date")
            step["_overdue"] = deadlines.is_past_due(deadline, today=today)
            step["_days_left"] = deadlines.days_until(deadline, today=today)

        urgent_steps.sort(
            key=lambda s: (not s.get("_overdue", False), s.get("deadline_date") or now)
        )
        return urgent_steps
    except Exception:
        return []


def _get_prescription_alerts(now: datetime) -> list[dict]:
    """Return active/pending dossiers with prescription dates within 60 days."""
    try:
        from models.dossier import list_prescription_alerts
        from utils.deadlines import last_action_day

        cutoff = now + timedelta(days=60)
        alerts = []
        for d in list_prescription_alerts(cutoff):
            pdate = d.get("prescription_date_effective") or d.get(
                "prescription_date"
            )
            if not pdate:
                continue
            # CIVIL calendar for prescription expiry (art. 2879 C.c.Q.).
            d["_days_remaining"] = max(
                0,
                deadlines.days_until(
                    pdate,
                    today=now.astimezone(MTL).date(),
                    regime=deadlines.CIVIL,
                )
                or 0,
            )
            pdate_as_date = pdate.date() if hasattr(pdate, "date") else pdate
            # PROCEDURAL calendar for last filing day (art. 2892 C.c.Q.; art. 82 C.p.c.).
            last_action, differs = last_action_day(pdate_as_date)
            d["_last_action_date"] = last_action
            d["_last_action_differs"] = differs
            alerts.append(d)
        alerts.sort(
            key=lambda d: d.get("prescription_date_effective")
            or d.get("prescription_date")
            or now
        )
        return alerts
    except Exception:
        return []


def _get_quick_stats(today: date | None = None) -> dict:
    """Return financial pulse totals for the 4 top dashboard tiles (fail-closed)."""
    today = today or deadlines.today_mtl()
    stats: dict = {
        "billed_month": 0,
        "billed_quarter": 0,
        "billed_unavailable": False,
        "unbilled_hours": 0.0,
        "unbilled_time_amount": 0,
        "unbilled_expenses": 0,
        "unbilled_amount": 0,
        "unbilled_unavailable": False,
        "outstanding_invoices": 0,
        "outstanding_unavailable": False,
        "outstanding_links": [],
        "admin_ops_total": 0,
        "admin_reconciliation_overdue": False,
        "admin_unavailable": False,
        "trust_total": 0,
        "trust_reconciliation_overdue": False,
        "trust_unavailable": False,
    }

    def _load_invoices():
        from models.invoice import get_dashboard_invoice_pulse_strict
        return get_dashboard_invoice_pulse_strict(today)

    def _load_unbilled_time():
        from models.time_entry import get_unbilled_totals_strict
        return get_unbilled_totals_strict()

    def _load_unbilled_expenses():
        from models.expense import get_unbilled_totals_strict
        return get_unbilled_totals_strict()

    def _load_admin():
        from models import admin_ledger
        return admin_ledger.get_firm_admin_snapshot()

    def _load_trust():
        from models import trust
        return trust.get_firm_trust_snapshot()

    f_inv = _STATS_POOL.submit(_load_invoices)
    f_time = _STATS_POOL.submit(_load_unbilled_time)
    f_exp = _STATS_POOL.submit(_load_unbilled_expenses)
    f_admin = _STATS_POOL.submit(_load_admin)
    f_trust = _STATS_POOL.submit(_load_trust)

    by_status: dict = {}
    try:
        pulse = f_inv.result()
        billed = pulse.get("billed") or {}
        stats["billed_month"] = int(billed.get("month", 0))
        stats["billed_quarter"] = int(billed.get("quarter", 0))
        by_status = pulse.get("outstanding") or {}
        stats["outstanding_invoices"] = sum(by_status.values())
    except Exception as exc:
        # Fail closed: exception class only, never echo stored amounts/details.
        stats["billed_unavailable"] = True
        stats["outstanding_unavailable"] = True
        logger.warning(
            "dashboard: outstanding invoices stat failed: %s",
            type(exc).__name__,
        )
    stats["outstanding_links"] = [
        {"status": status, "label": label, "amount": by_status.get(status, 0)}
        for status, label in _OUTSTANDING_LINK_LABELS.items()
    ]

    try:
        t_totals = f_time.result()
        e_totals = f_exp.result()
        time_cents = int(t_totals.get("amount", 0) or 0)
        exp_cents = int(e_totals.get("amount", 0) or 0)
        stats["unbilled_hours"] = t_totals.get("hours", 0.0)
        stats["unbilled_time_amount"] = time_cents
        stats["unbilled_expenses"] = exp_cents
        stats["unbilled_amount"] = time_cents + exp_cents
    except Exception as exc:
        stats["unbilled_unavailable"] = True
        logger.warning(
            "dashboard: unbilled work stat failed: %s",
            type(exc).__name__,
        )

    try:
        admin_snap = f_admin.result()
        ops_accounts = [
            a for a in (admin_snap.get("accounts") or [])
            if a.get("account_type") == "opérations"
        ]
        stats["admin_ops_total"] = sum(
            int(a.get("ledger_balance", 0)) for a in ops_accounts
        )
        stats["admin_reconciliation_overdue"] = any(
            bool(a.get("reconciliation_overdue")) for a in ops_accounts
        )
    except Exception as exc:
        stats["admin_unavailable"] = True
        logger.warning("dashboard: admin stat failed: %s", type(exc).__name__)

    try:
        snapshot = f_trust.result()
        stats["trust_total"] = int(snapshot.get("total_held_cents", 0))
        stats["trust_reconciliation_overdue"] = snapshot.get("reconciliation_overdue", False)
    except Exception as exc:
        stats["trust_unavailable"] = True
        logger.warning("dashboard: trust stat failed: %s", type(exc).__name__)

    return stats
