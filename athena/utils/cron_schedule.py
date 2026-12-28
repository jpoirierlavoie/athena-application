"""Authoritative cron schedules quoted by application texts and pinned to ``cron.yaml``.

Periodic jobs run during office hours (9 h–17 h, including weekends since
App Engine cron syntax cannot filter weekdays) to keep an instance warm during
work hours without waking sleeping instances overnight. Daily jobs run once on
the morning pass.
"""

from datetime import time

#: Montréal hours of the window: its first run, and its last run's bound.
OFFICE_HOURS = (9, 17)

#: Each job: its URL, the minutes between two of its runs, and the start-minute
#: offset (rolling 5-minute stagger so cron jobs never fire simultaneously).
JOBS = {
    "portail": ("/taches/portail/reconciliation", 15, 15),
    "disponibilites": ("/taches/disponibilites/sync", 15, 3),
    "bookings": ("/taches/bookings/sync", 15, 5),
    "transcriptions": ("/taches/transcriptions/sync", 15, 7),
    "outlook": ("/taches/outlook/sync", 15, 10),
    "onedrive": ("/taches/onedrive/sync", 15, 12),
    "supernote": ("/taches/supernote/sync", 15, 14),
}

#: Daily jobs run on the window's first pass so they wake no sleeping instance.
DAILY_JOBS = {
    "factures": "/taches/factures/retards",
}


def cadence_fr(job: str) -> str:
    """« toutes les 15 minutes, de 9 h à 17 h » — for the French texts."""
    start, end = OFFICE_HOURS
    return f"toutes les {JOBS[job][1]} minutes, de {start} h à {end} h"


def cadence_en(job: str) -> str:
    """« every 15 minutes from 09:10 to 17:10 » — the job's ``cron.yaml``
    schedule, word for word, and the connector's English texts."""
    start, end = OFFICE_HOURS
    _url, minutes, offset = JOBS[job]
    return f"every {minutes} minutes from {start:02d}:{offset:02d} to {end:02d}:{offset:02d}"


def daily_time() -> time:
    """The Montréal time of the daily jobs: the window's first hour."""
    return time(OFFICE_HOURS[0], 0)


def daily_en(job: str) -> str:
    """« every day 09:00 » — a daily job's ``cron.yaml`` schedule, word for
    word."""
    if job not in DAILY_JOBS:
        raise KeyError(job)
    return f"every day {daily_time():%H:%M}"
