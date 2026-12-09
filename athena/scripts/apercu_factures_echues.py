"""Read-only preview of invoices the next lateness sweep would mark.

READS PRODUCTION via ADC (`models.db` unless `FIRESTORE_EMULATOR_HOST` points
at a running emulator) and WRITES NOTHING (no `--apply` mode).
"""

from __future__ import annotations

import sys
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from tz import to_mtl
from utils import cron_schedule

# Sweep hour from cron.yaml (Montréal time), pinned via utils.cron_schedule.
SWEEP_TIME = cron_schedule.daily_time()


def next_run_is_today(now: datetime) -> bool:
    """True when *now* (Montréal clock) is before today's :data:`SWEEP_TIME`."""
    return to_mtl(now).time() < SWEEP_TIME


def next_sweep_day(now: datetime) -> date:
    """Montréal calendar day judged by the next :data:`SWEEP_TIME` run."""
    day = to_mtl(now).date()
    return day if next_run_is_today(now) else day + timedelta(days=1)


def _hour() -> str:
    if SWEEP_TIME.minute:
        return f"{SWEEP_TIME.hour} h {SWEEP_TIME.minute:02d}"
    return f"{SWEEP_TIME.hour} h"


def _closing_lines(day: date) -> list[str]:
    return [
        "Ce balayage ne marque cette liste que si l'interrupteur "
        "FACTURES_RETARD_ACTIF est allumé en production — son commit envoyé, "
        f"sa version servie — avant le {day.isoformat()} à {_hour()}. "
        "Sinon, son premier balayage sera celui d'un jour suivant, et les "
        "factures devenues échues entre-temps, que cette liste ne montre pas, "
        "seront marquées elles aussi, ce jour-là ou les suivants : relancez "
        f"alors cet aperçu après ce {_hour()}, et revoyez sa liste avant le "
        "balayage qu'il nommera.",
        "Relancez-le aussi après toute facture passée à « envoyée » d'ici là "
        "(un brouillon envoyé, une facture rouverte ou dont le retard est "
        f"retiré) : en retard le {day.isoformat()}, elle serait marquée sans "
        "avoir paru ici.",
    ]


def _stored_day(value: object) -> Optional[date]:
    """UTC date of a date-only field stored at midnight UTC (Architecture Rule 5)."""
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(timezone.utc)
        return value.date()
    if isinstance(value, date):
        return value
    return None


def preview_rows(invoices: list[dict], *, day: date) -> tuple[list[dict], list[str]]:
    """Rows and unjudged IDs for the sweep run of *day*."""
    from models import invoice as invoice_model

    late, unjudged = invoice_model.overdue_among(invoices, today=day)
    rows = []
    for invoice in late:
        rows.append({
            "id": str(invoice.get("id") or ""),
            "number": str(invoice.get("invoice_number") or ""),
            "due": _stored_day(invoice.get("due_date")),
            "prorogued": (invoice_model.first_overdue_day(invoice)
                          - timedelta(days=1)),
            "days": invoice_model.days_overdue(invoice, today=day),
            "balance_cents": invoice_model.balance_of(invoice),
            "imported": invoice_model.is_imported(invoice),
        })
    return rows, unjudged


def report(rows: list[dict], unjudged: list[str], *, day: date,
           runs_today: bool, seen: int, cap: int) -> list[str]:
    """Format the French preview report for *day*."""
    from utils.format_fr import format_cents_fr

    lines = [
        "Aperçu du prochain balayage des factures échues : le "
        f"{day.isoformat()}, à {_hour()} (heure de Montréal). LECTURE "
        "SEULE : rien n'a été écrit.",
    ]
    if runs_today:
        lines.append(
            f"Ce balayage est celui d'aujourd'hui, à {_hour()} : trop tôt pour "
            "un interrupteur envoyé après cet aperçu, à moins que sa version "
            "ne serve avant cette heure. Sinon, relancez cet aperçu après "
            f"{_hour()} : il nommera le balayage du lendemain.")
    lines += [f"Factures envoyées lues : {seen}.", ""]
    if not rows and not unjudged:
        lines.append("Aucune facture envoyée ne serait en retard ce "
                     "jour-là : le prochain balayage n'en marquerait aucune.")
    elif not rows:
        # Unjudged invoices have unknown lateness, never absent.
        lines.append(
            f"Le retard de {len(unjudged)} facture(s) n'a pu être jugé "
            "(ci-dessous) ; aucune autre ne serait en retard ce jour-là : "
            "le prochain balayage n'en marquerait aucune.")
    else:
        lines.append("Facture | échéance | reportée au | jours de retard | "
                     "solde | importée")
        for row in rows:
            lines.append(
                f"{row['number'] or '(sans n°)'} | "
                f"{row['due'].isoformat() if row['due'] else '—'} | "
                f"{row['prorogued'].isoformat() if row['prorogued'] else '—'} | "
                f"{row['days']} | {format_cents_fr(row['balance_cents'])} | "
                f"{'oui' if row['imported'] else 'non'}"
            )
        total = sum(row["balance_cents"] for row in rows)
        rest = max(0, len(rows) - cap)
        lines += [
            "",
            f"{len(rows)} facture(s) en retard ce jour-là, "
            f"{format_cents_fr(total)} de solde en tout.",
        ]
        # Late from *day* only (still payable on its eve).
        fresh = sum(1 for row in rows if row["days"] == 1)
        if fresh:
            lines.append(
                f"Dont {fresh} payable(s) jusqu'au "
                f"{(day - timedelta(days=1)).isoformat()} inclusivement, en "
                f"retard à compter du {day.isoformat()} seulement.")
        lines.append(
            f"Le prochain balayage en marquerait {min(len(rows), cap)} "
            f"(au plus {cap} par balayage, les plus anciennes d'abord)"
            + (f" ; {rest} attendrai{'en' if rest > 1 else ''}t les "
               "balayages suivants." if rest else "."))
    if unjudged:
        lines += [
            "",
            f"{len(unjudged)} facture(s) dont le retard ne peut être jugé "
            "(un montant stocké illisible) — le balayage les compterait en "
            "erreur et n'y toucherait pas : " + ", ".join(unjudged) + ". "
            "Réparez-les, puis relancez cet aperçu : une fois réparée, une "
            "facture en retard s'ajoute à la liste de l'aperçu.",
        ]
    lines += ["", *_closing_lines(day)]
    return lines


def main(argv: list[str]) -> int:
    if argv:
        print("Ce script ne prend aucun argument : il ne fait que lire.")
        return 2
    # Lazy: models builds the Firestore client at import time.
    from models import invoice as invoice_model
    from utils import deadlines

    # Avoid cp1252 UnicodeEncodeError on Windows consoles with French output.
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        # Wrapped or non-standard stdout keeps its current encoding.
        pass

    now = deadlines.now_utc()
    day = next_sweep_day(now)
    invoices = invoice_model.list_sent_invoices_strict()
    rows, unjudged = preview_rows(invoices, day=day)
    for line in report(rows, unjudged, day=day,
                       runs_today=next_run_is_today(now), seen=len(invoices),
                       cap=invoice_model.OVERDUE_SWEEP_CAP):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
