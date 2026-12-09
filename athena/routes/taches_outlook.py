"""Miroir Outlook cron handler — audiences Athéna → calendrier du juriste.

MACHINE blueprint — no @login_required, CSRF-exempt (main.py), reachable only
by App Engine cron (``X-Appengine-Cron: true`` stripped from external traffic).

One-way sync from Athéna confirmed hearings to the juriste's Outlook calendar
(read-only on Firestore; mapping lives in extended properties). Skips
``source == "bookings"`` and hearings already bearing ``graph_event_id`` to
prevent feedback loops with Bookings polling.
"""

import logging
from datetime import datetime, timedelta, timezone

from flask import Blueprint, abort, jsonify, request

from config import Config
# NB: pas d'import dav.sync — le miroir n'écrit RIEN dans Firestore, donc
# aucun CTag à toucher (Outlook n'est pas une collection DAV).
from models import hearing
from utils import graph_miroir
from utils.graph import GraphError, GraphNotConfigured
from utils.logging_setup import log_bookings_event

logger = logging.getLogger(__name__)

taches_outlook_bp = Blueprint(
    "taches_outlook", __name__, url_prefix="/taches/outlook"
)

# Window cap above which orphan deletion disarms (never reduce lookahead or
# postponed hearings drop past the boundary and get deleted prematurely).
_LIMITE_FENETRE = 1500

# Max Graph mutations per run to stay well within the App Engine request timeout;
# remaining changes are counted in `restants` and caught on the next cron cycle.
_PLAFOND_MUTATIONS = 80


def _retenir(h: dict) -> bool:
    """True for confirmed hearings without an existing Graph event (avoids duplicating Bookings)."""
    return bool(
        h.get("id")
        and isinstance(h.get("start_datetime"), datetime)
        and (h.get("confirmation") or "") == ""
        and h.get("source") != "bookings"
        and not (h.get("graph_event_id") or "").strip()
        and h.get("status") != "annulée"
    )


def _synchroniser(integ: dict) -> dict | None:
    """Diff Athéna ↔ Outlook over an identical `[debut, fin]` window."""
    now = datetime.now(timezone.utc)
    # Use the same resolved lookback/lookahead bounds for both sides so orphan checks match.
    debut = now - timedelta(days=integ["miroir_outlook_lookback_days"])
    fin = now + timedelta(days=integ["miroir_outlook_lookahead_days"])

    # Strict ranged read distinguishing failure (`ok`) and raw truncation (`window_full`).
    fenetre = hearing.list_hearings_in_range_state(
        debut, fin, limit=_LIMITE_FENETRE, include_unconfirmed=True
    )
    if not fenetre.ok:
        log_bookings_event(
            "miroir_outlook_erreur_graph", "failure", reason="lecture_firestore"
        )
        return None
    rows = fenetre.rows
    fenetre_pleine = fenetre.window_full
    desired = {h["id"]: h for h in rows if _retenir(h)}

    counters = {
        "vus": len(rows),
        "miroirs": 0,
        "crees": 0,
        "corriges": 0,
        "supprimes": 0,
        "ignores": len(rows) - len(desired),
        "erreurs": 0,
        "restants": 0,
    }
    mutations = 0

    def _budget_epuise() -> bool:
        return mutations >= _PLAFOND_MUTATIONS

    miroirs = graph_miroir.lister_miroirs(debut, fin)
    counters["miroirs"] = len(miroirs)

    par_audience: dict[str, list[dict]] = {}
    for ev in miroirs:
        hid, _etag = graph_miroir.lire_marqueur(ev)
        par_audience.setdefault(hid, []).append(ev)

    for hid, evs in par_audience.items():
        # Deterministic dedup: keep lowest id if duplicate mirrors exist.
        evs.sort(key=lambda e: e.get("id") or "")
        garde, doublons = evs[0], evs[1:]
        for ev in doublons:
            if _budget_epuise():
                counters["restants"] += 1
                continue
            mutations += 1
            try:
                graph_miroir.supprimer_miroir(ev.get("id") or "")
                counters["supprimes"] += 1
            except GraphError:
                counters["erreurs"] += 1
        h = desired.get(hid)
        if h is None:
            # Never delete apparent orphans when the Firestore window was truncated.
            if fenetre_pleine:
                continue
            if _budget_epuise():
                counters["restants"] += 1
                continue
            mutations += 1
            try:
                graph_miroir.supprimer_miroir(garde.get("id") or "")
                counters["supprimes"] += 1
            except GraphError:
                counters["erreurs"] += 1
        elif graph_miroir.doit_corriger(h, garde):
            if _budget_epuise():
                counters["restants"] += 1
                continue
            mutations += 1
            try:
                graph_miroir.corriger_miroir(garde.get("id") or "", h)
                counters["corriges"] += 1
            except GraphError:
                counters["erreurs"] += 1

    for hid, h in desired.items():
        if hid in par_audience:
            continue
        if _budget_epuise():
            counters["restants"] += 1
            continue
        mutations += 1
        try:
            graph_miroir.creer_miroir(h)
            counters["crees"] += 1
        except GraphError:
            counters["erreurs"] += 1

    if fenetre_pleine:
        log_bookings_event(
            "miroir_outlook_erreur_graph",
            "failure",
            reason="fenetre_pleine",
            vus=counters["vus"],
        )
    return counters


@taches_outlook_bp.get("/sync")
def sync():
    if request.headers.get("X-Appengine-Cron") != "true":
        abort(403)

    if not Config.MIROIR_OUTLOOK_ACTIF:
        return jsonify({"actif": False})
    if not Config.bookings_configured():
        log_bookings_event(
            "miroir_outlook_erreur_graph", "refused", reason="not_configured"
        )
        return jsonify({"actif": True, "configure": False})

    # Lazy import: avoids Firestore initialization at blueprint import time.
    from models.integrations import get_integrations
    try:
        counters = _synchroniser(get_integrations())
    except (GraphError, GraphNotConfigured):
        # Return 200 on transient Graph errors to avoid cron retry storms.
        logger.exception("outlook mirror graph call failed")
        log_bookings_event(
            "miroir_outlook_erreur_graph", "failure", reason="graph_error"
        )
        return jsonify({"actif": True, "erreur": "graph"}), 200

    if counters is None:
        return jsonify({"actif": True, "erreur": "lecture"}), 200

    log_bookings_event("miroir_outlook_execute", **counters)
    return jsonify({"actif": True, **counters})
