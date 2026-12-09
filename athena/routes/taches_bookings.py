"""Bookings sync cron handler.

MACHINE blueprint — no @login_required, CSRF-exempt (main.py), reachable only
by App Engine cron (``X-Appengine-Cron: true`` stripped from external traffic).

Polls Bookings reservations and upserts them with ``confirmation="à_confirmer"``
(hidden from DAV/MCP until confirmed in Réception). Idempotent by
``graph_last_modified``.
"""

import logging
from datetime import datetime, timedelta, timezone

from flask import Blueprint, abort, jsonify, request

from config import Config
# Only confirmed Bookings imports live in DAV; unconfirmed imports omit CTag bumps.
from dav.sync import bump_ctag, collection_for
from models import hearing
from tz import to_mtl
from utils import graph_calendrier
from utils.graph import GraphError, GraphNotConfigured
from utils.logging_setup import log_bookings_event, log_unexpected

logger = logging.getLogger(__name__)

taches_bookings_bp = Blueprint(
    "taches_bookings", __name__, url_prefix="/taches/bookings"
)


def _fmt(dt) -> str:
    """Human-readable Montréal timestamp for a divergence detail line."""
    if not isinstance(dt, datetime):
        return "—"
    local = to_mtl(dt)
    return f"{local.strftime('%Y-%m-%d %H:%M')}"


def _type_audience(mot_cle: str, integ: dict) -> str:
    """Map detected Bookings service keyword to ``hearing_type`` (falls back with log)."""
    plie = graph_calendrier._plier(mot_cle)
    type_ = (integ.get("bookings_type_par_mot_cle") or {}).get(plie)
    if type_ is None:
        defaut = integ.get("bookings_type_defaut") or Config.BOOKINGS_TYPE_DEFAUT
        # Service keyword only (never subject, which may embed client names).
        log_bookings_event(
            "bookings_mot_cle_non_mappe",
            "refused",
            mot_cle=mot_cle,
            type_defaut=defaut,
        )
        return defaut
    return type_


def _bump_if_dav_listed(existing: dict, errors: list) -> None:
    """Bump DAV CTag after modifying an already-confirmed import (log non-fatal failures)."""
    if errors or (existing.get("confirmation") or "") != "":
        return
    try:
        bump_ctag(collection_for(existing.get("dossier_id")))
    except Exception:
        log_unexpected("bookings sync: DAV bump failed after a write",
                       hearing_id=existing.get("id") or "")


def _creer(r: dict, counters: dict, integ: dict) -> None:
    data = {
        "source": "bookings",
        "confirmation": "à_confirmer",
        "hearing_type": _type_audience(r["mot_cle"], integ),
        # The meeting IS confirmed with the client (Bookings); « confirmation »
        # is the Athéna-side review gate, orthogonal to « status ».
        "status": "confirmée",
        "title": r["title"],
        "start_datetime": r["start_datetime"],
        "end_datetime": r["end_datetime"],
        "location": r["location"],
        "modalite": r["modalite"],
        "conference_uri": r["conference_uri"],
        "client_email": r["client_email"],
        "client_nom": r["client_nom"],
        "graph_event_id": r["graph_event_id"],
        "graph_ical_uid": r["graph_ical_uid"],
        "graph_last_modified": r["graph_last_modified"],
    }
    _created, errors = hearing.create_hearing(data)
    if errors:
        logger.warning("bookings: création refusée par le modèle: %s", errors)
        return
    counters["crees"] += 1


def _rapprocher_modif(existing: dict, r: dict, counters: dict) -> None:
    """Reconcile a modified reservation against its stored hearing.

    Idempotence: no write unless lastModifiedDateTime advanced. An à_confirmer
    import is updated silently; a CONFIRMED one is never overwritten — a start/
    end change becomes a divergence alert for the juriste to apply or ignore.
    """
    incoming_mod = r.get("graph_last_modified") or ""
    if incoming_mod and incoming_mod == (existing.get("graph_last_modified") or ""):
        return  # nothing changed since last sync

    conf = existing.get("confirmation") or ""
    if conf == "à_confirmer":
        hearing.update_hearing(existing["id"], {
            "title": r["title"],
            "start_datetime": r["start_datetime"],
            "end_datetime": r["end_datetime"],
            "location": r["location"],
            "modalite": r["modalite"],
            "conference_uri": r["conference_uri"],
        }, server_fields={
            "client_email": r["client_email"],
            "client_nom": r["client_nom"],
            "graph_event_id": r["graph_event_id"],
            "graph_last_modified": incoming_mod,
        })
        counters["modifies"] += 1
        return

    # Confirmed: never overwrite. Record a divergence when the slot changed;
    # otherwise just advance graph_last_modified so we don't re-evaluate it.
    old_start = existing.get("start_datetime")
    old_end = existing.get("end_datetime")
    if r["start_datetime"] != old_start or r["end_datetime"] != old_end:
        new_start = r["start_datetime"]
        new_end = r["end_datetime"]
        div = {
            "motif": "modifié_côté_client",
            "detail": f"{_fmt(old_start)} → {_fmt(new_start)}",
            "nouveau_debut": new_start.isoformat() if new_start else "",
            "nouveau_fin": new_end.isoformat() if new_end else "",
            "vu": False,
        }
        _doc, errors = hearing.update_hearing(existing["id"], {}, server_fields={
            "bookings_divergence": div,
            "graph_last_modified": incoming_mod,
        })
        _bump_if_dav_listed(existing, errors)
        counters["divergences"] += 1
    else:
        _doc, errors = hearing.update_hearing(
            existing["id"], {},
            server_fields={"graph_last_modified": incoming_mod},
        )
        _bump_if_dav_listed(existing, errors)


def _appliquer_annulation(existing: dict, counters: dict) -> None:
    """Mark unconfirmed import ``annulée_client``, or flag confirmed one with divergence."""
    conf = existing.get("confirmation") or ""
    if conf == "à_confirmer":
        hearing.update_hearing(
            existing["id"], {},
            server_fields={"confirmation": "annulée_client"},
        )
        counters["annules"] += 1
    elif conf == "":  # confirmed
        current = existing.get("bookings_divergence") or {}
        if current.get("motif") == "annulé_côté_client":
            return  # already flagged
        div = {
            "motif": "annulé_côté_client",
            "detail": "Le client a annulé le rendez-vous côté Bookings.",
            "vu": False,
        }
        _doc, errors = hearing.update_hearing(
            existing["id"], {}, server_fields={"bookings_divergence": div}
        )
        _bump_if_dav_listed(existing, errors)
        counters["annules"] += 1


def _debug_payload(bruts: list[dict], mots_cles: tuple) -> None:
    """Log domain-only sample match booleans at INFO (never log event subjects/PII)."""
    def _domains(ev: dict) -> list[str]:
        out = []
        for att in ev.get("attendees") or []:
            addr = ((att.get("emailAddress") or {}).get("address")) or ""
            out.append(addr.rsplit("@", 1)[-1] if "@" in addr else "?")
        return out

    upn = Config.BOOKINGS_JURISTE_UPN.lower()
    detected = next(
        (e for e in bruts
         if graph_calendrier.est_reservation(e, mots_cles=mots_cles)),
        None,
    )
    undetected = next(
        (e for e in bruts
         if not graph_calendrier.est_reservation(e, mots_cles=mots_cles)),
        None,
    )
    for label, ev in (("detected", detected), ("undetected", undetected)):
        if ev is None:
            continue
        org = (
            ((ev.get("organizer") or {}).get("emailAddress") or {}).get("address")
            or ""
        ).lower()
        subj = ev.get("subject") or ""
        mot_cle = graph_calendrier.mot_cle_correspondant(ev, mots_cles=mots_cles)
        logger.info(
            "bookings predicate sample (%s): organizer_match=%s keyword_match=%s "
            "mot_cle=%r subject_len=%d organizer_domain=%r attendee_domains=%r",
            label,
            org == upn,
            bool(mot_cle),
            mot_cle,
            len(subj),
            org.rsplit("@", 1)[-1],
            _domains(ev),
        )


class ImportsIllisibles(Exception):
    """Prior Bookings imports unreadable; sync cycle aborted before writes."""


def _synchroniser(integ: dict, provenance: str) -> dict:
    """Reconcile calendar window by ``graph_ical_uid``; disarm absence cancellation on fallback config."""
    now = datetime.now(timezone.utc)
    debut = now - timedelta(days=integ["bookings_sync_lookback_days"])
    fin = now + timedelta(days=integ["bookings_sync_lookahead_days"])

    # Single keyword tuple binding shared across est_reservation() and extraire().
    mots_cles = integ["bookings_subject_keywords"]

    bruts = graph_calendrier.lister_reservations(debut, fin)
    if integ["bookings_debug_payload"]:
        _debug_payload(bruts, mots_cles)

    # Strict unfiltered read including refused/cancelled imports so declined bookings are not re-imported.
    try:
        anterieurs = hearing.list_bookings_all()
    except Exception as exc:
        raise ImportsIllisibles() from exc
    existants = {
        h["graph_ical_uid"]: h
        for h in anterieurs
        if h.get("graph_ical_uid")
    }

    counters = {
        "vus": len(bruts), "detectes": 0, "crees": 0,
        "modifies": 0, "annules": 0, "divergences": 0,
        "annulations_desarmees": False,
    }
    detected_uids: set[str] = set()

    for ev in bruts:
        if not graph_calendrier.est_reservation(ev, mots_cles=mots_cles):
            continue
        r = graph_calendrier.extraire(ev, mots_cles=mots_cles)
        counters["detectes"] += 1
        uid = r["graph_ical_uid"]
        if not uid:
            continue  # no stable key → cannot reconcile
        detected_uids.add(uid)
        existing = existants.get(uid)
        # Never resurrect a juriste-refused booking even if Outlook cancel failed.
        if existing is not None and existing.get("confirmation") == "refusée":
            continue
        if r["is_cancelled"]:
            if existing:
                _appliquer_annulation(existing, counters)
            continue
        if existing is None:
            _creer(r, counters, integ)
        else:
            _rapprocher_modif(existing, r, counters)

    # Disarm absence cancellation unless settings provenance is "store" or "absent"
    # (never run absence logic against stale fallback keywords).
    if provenance == "store" or provenance == "absent":
        for uid, existing in existants.items():
            if uid in detected_uids:
                continue
            start = existing.get("start_datetime")
            if isinstance(start, datetime) and debut <= start <= fin:
                _appliquer_annulation(existing, counters)
    else:
        counters["annulations_desarmees"] = True
        log_bookings_event(
            "bookings_sync_erreur_graph", "failure", reason="reglages_replies"
        )

    return counters


@taches_bookings_bp.get("/sync")
def sync():
    if request.headers.get("X-Appengine-Cron") != "true":
        abort(403)

    if not Config.BOOKINGS_SYNC_ACTIVE:
        return jsonify({"actif": False})

    # Lazy import: avoids Firestore initialization at blueprint import time.
    from models.integrations import get_integrations_state
    integ, provenance = get_integrations_state()

    # Keep this guard even with model validation: Firestore console edits bypass models.
    if not integ["bookings_subject_keywords"]:
        log_bookings_event(
            "bookings_sync_erreur_graph", "failure", reason="aucun_mot_cle"
        )
        return jsonify({"actif": True, "mots_cles": 0}), 200
    if not Config.bookings_configured():
        log_bookings_event(
            "bookings_sync_erreur_graph", "refused", reason="not_configured"
        )
        return jsonify({"actif": True, "configure": False})

    try:
        counters = _synchroniser(integ, provenance)
    except (GraphError, GraphNotConfigured):
        # Return 200 on transient Graph/Firestore failures to avoid cron retry storms.
        logger.exception("bookings sync graph call failed")
        log_bookings_event(
            "bookings_sync_erreur_graph", "failure", reason="graph_error"
        )
        return jsonify({"actif": True, "erreur": "graph"}), 200
    except ImportsIllisibles:
        log_unexpected("bookings sync: prior imports unreadable")
        log_bookings_event(
            "bookings_sync_erreur_graph", "failure", reason="lecture_firestore"
        )
        return jsonify({"actif": True, "erreur": "firestore"}), 200

    log_bookings_event("bookings_sync_execute", **counters)
    return jsonify({"actif": True, **counters})
