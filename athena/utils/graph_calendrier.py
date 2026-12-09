"""Microsoft Graph calendar reads for the Bookings sync.

Pure Graph glue over ``utils/graph`` (no Firestore, unit-testable). Reads
« Bookings with me » reservations from the juriste's mailbox via
``calendarView`` and, on refusal, cancels the Outlook event
(``Calendars.ReadWrite``).

``calendarView`` returns start/end in UTC by default (no ``Prefer`` header
needed). Main service only — portal calls raise ``GraphNotConfigured``.
"""

import logging
import re
from datetime import datetime, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

from config import Config
from utils.integrations_defaults import plier
from utils import graph

logger = logging.getLogger(__name__)

# Projected fields needed for reconciliation (``categories`` feeds porte_marqueur_miroir).
_SELECT = (
    "id,iCalUId,subject,start,end,location,isOnlineMeeting,onlineMeeting,"
    "attendees,organizer,isCancelled,lastModifiedDateTime,categories"
)

# ── Marqueur anti-boucle du miroir Outlook ───────────────────────────────
# Le miroir (utils/graph_miroir.py) écrit les audiences d'Athéna dans le
# calendrier PRINCIPAL du juriste — celui-là même que lister_reservations
# interroge à chaque passage. Sans marqueur, un événement miroir dont le
# sujet se termine par « - Consultation » satisferait le prédicat (le juriste
# est l'organisateur de tout événement créé par l'application) et serait
# ré-importé comme une fausse réservation à confirmer. Chaque miroir porte
# donc une propriété étendue Graph + la catégorie « Pallas Athéna », et le
# prédicat écarte tout événement marqué AVANT la logique de mot-clé.
#
# Le GUID est GELÉ POUR TOUJOURS : le changer rendrait chaque événement déjà
# miroité invisible au diff (orphelins jamais corrigés ni supprimés) ET
# transparent au garde (ré-import). Les constantes vivent ici, pas dans
# graph_miroir, pour que le sens d'import reste unique (miroir → calendrier).
MIROIR_PROP_GUID = "d7f98e8c-55fc-4a0a-ab1a-faf71da29838"
MIROIR_PROP_ID = f"String {{{MIROIR_PROP_GUID}}} Name PallasAthenaHearingId"
MIROIR_CATEGORIE = "Pallas Athéna"
EXPAND_MIROIR = (
    f"singleValueExtendedProperties($filter=id eq '{MIROIR_PROP_ID}')"
)

# Graph emits 7 fractional-second digits ("…:00.0000000"); trim to ≤6 so
# datetime.fromisoformat parses across versions. Also tolerate a trailing Z.
_FRAC_RE = re.compile(r"\.(\d{1,})")

# Le séparateur que Bookings insère entre le client et le service. Les trois
# formes de tiret sont admises : le trait d'union ordinaire, mais aussi les
# cadratins qu'Outlook substitue parfois à la saisie.
_SEPARATEUR = r"[-–—]\s*"


def _parse_graph_dt(obj: Optional[dict]) -> Optional[datetime]:
    """Parse a Graph ``{dateTime, timeZone}`` pair to timezone-aware UTC."""
    if not obj:
        return None
    raw = (obj.get("dateTime") or "").strip()
    if not raw:
        return None
    raw = raw.rstrip("Zz")
    raw = _FRAC_RE.sub(lambda m: "." + m.group(1)[:6], raw)
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        logger.warning("graph_calendrier: unparseable dateTime")
        return None
    if dt.tzinfo is None:
        tz = (obj.get("timeZone") or "UTC").strip()
        if tz in ("UTC", ""):
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            # calendarView defaults to UTC, so this is defensive only.
            try:
                dt = dt.replace(tzinfo=ZoneInfo(tz))
            except Exception:
                dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


# Re-export de ``utils/integrations_defaults.plier`` (pliage NFC/NFD essentiel pour
# les accents dans Bookings ; distinct de ``utils/rapprochement._plier`` qui
# tokenise la ponctuation pour le contrôle des conflits).
_plier = plier


def porte_marqueur_miroir(ev: dict) -> bool:
    """True si *ev* porte le marqueur du miroir Outlook.

    Garde LARGE : la propriété étendue OU la catégorie suffit à refuser
    l'import (le miroir, lui, n'agit destructivement que sur la propriété
    seule — un vrai événement catégorisé à la main ne doit jamais être
    supprimé). L'id de propriété est comparé casse pliée : Graph renvoie le
    GUID dans une casse qui n'est pas garantie être celle de la requête.
    """
    prop_id = MIROIR_PROP_ID.casefold()
    for prop in ev.get("singleValueExtendedProperties") or []:
        if (prop.get("id") or "").casefold() == prop_id:
            return True
    return MIROIR_CATEGORIE in (ev.get("categories") or [])


def mot_cle_correspondant(
    ev: dict, *, mots_cles: Optional[tuple] = None
) -> str:
    """Le mot-clé Bookings détecté dans *ev*, ou « ».

    *mots_cles* vient de « Paramètres → Intégrations » (``None`` lit ``Config``,
    gardant ce module pur sans import de ``models``).

    Prédicat ancré : le juriste est l'organisateur ET le sujet se termine par
    « {séparateur} {mot-clé} » (Bookings nomme « {Client} - {Service} »). L'ancrage
    avec séparateur évite d'importer des réunions internes contenant le mot-clé.
    Retourne le mot-clé pour en dériver le type d'audience.
    """
    # Un événement miroir (écrit par Athéna elle-même) n'est JAMAIS une
    # réservation — évalué avant tout le reste, ce refus couvre d'un coup
    # est_reservation, extraire et _debug_payload.
    if porte_marqueur_miroir(ev):
        return ""
    org = (
        ((ev.get("organizer") or {}).get("emailAddress") or {}).get("address")
        or ""
    ).lower()
    upn = Config.BOOKINGS_JURISTE_UPN.lower()
    if not upn or org != upn:
        return ""
    sujet = _plier(ev.get("subject") or "")
    for k in (mots_cles if mots_cles is not None
              else Config.BOOKINGS_SUBJECT_KEYWORDS):
        plie = _plier(k)
        # Un mot-clé vide serait « contenu » partout : la garde reste, comme
        # dans la version sous-chaîne.
        if not plie:
            continue
        if re.search(_SEPARATEUR + re.escape(plie) + r"\s*$", sujet):
            return k
    return ""


def est_reservation(ev: dict, *, mots_cles: Optional[tuple] = None) -> bool:
    """True when *ev* is a « Bookings with me » reservation."""
    return bool(mot_cle_correspondant(ev, mots_cles=mots_cles))


def extraire(ev: dict, *, mots_cles: Optional[tuple] = None) -> dict:
    """Normalize a Graph event to the fields the reconciliation upserts."""
    upn = Config.BOOKINGS_JURISTE_UPN.lower()
    online = ev.get("onlineMeeting") or {}
    join = (online.get("joinUrl") or "") if ev.get("isOnlineMeeting") else ""

    client_email, client_nom = "", ""
    for att in ev.get("attendees") or []:
        addr = (((att.get("emailAddress") or {}).get("address")) or "").lower()
        if addr and addr != upn:
            client_email = addr
            client_nom = ((att.get("emailAddress") or {}).get("name")) or ""
            break

    return {
        "graph_event_id": ev.get("id") or "",
        "graph_ical_uid": ev.get("iCalUId") or "",
        "title": ev.get("subject") or "",
        "start_datetime": _parse_graph_dt(ev.get("start")),
        "end_datetime": _parse_graph_dt(ev.get("end")),
        # A Teams link maps straight onto the native hearing fields, so a
        # confirmed booking is already a well-formed visio hearing.
        "conference_uri": join,
        "modalite": "visioconférence" if join else "présentiel",
        "location": ((ev.get("location") or {}).get("displayName")) or "",
        "client_email": client_email,
        "client_nom": client_nom,
        "graph_last_modified": ev.get("lastModifiedDateTime") or "",
        "is_cancelled": bool(ev.get("isCancelled")),
        # Recalculé pour garder ``extraire`` autonome ; ``mots_cles`` doit être le
        # même objet que celui passé à ``est_reservation`` (résolu une fois par passe).
        "mot_cle": mot_cle_correspondant(ev, mots_cles=mots_cles),
    }


def lister_reservations(debut: datetime, fin: datetime) -> list[dict]:
    """Return the raw Graph events in [debut, fin] (paginated, UTC times).

    Raises GraphNotConfigured / GraphError (the caller decides how to degrade).
    """
    params: dict[str, Any] = {
        "startDateTime": debut.astimezone(timezone.utc).isoformat(),
        "endDateTime": fin.astimezone(timezone.utc).isoformat(),
        "$select": _SELECT,
        # Sans cet $expand, porte_marqueur_miroir ne voit jamais la propriété
        # étendue et le garde anti-boucle repose sur la seule catégorie.
        "$expand": EXPAND_MIROIR,
        "$top": 100,
    }
    data = graph.graph_get(
        f"/users/{Config.BOOKINGS_JURISTE_UPN}/calendarView", params=params
    )
    return data.get("value") or []


def annuler_reservation(graph_event_id: str, motif: str = "") -> None:
    """Cancel the underlying Outlook event (notifies the client via Bookings).

    Requires Calendars.ReadWrite. Raises GraphError on failure so the caller
    can surface a « annulez manuellement » warning without blocking the
    refusal itself.
    """
    graph.graph_post(
        f"/users/{Config.BOOKINGS_JURISTE_UPN}/events/{graph_event_id}/cancel",
        {"Comment": motif or "Rendez-vous annulé."},
    )
