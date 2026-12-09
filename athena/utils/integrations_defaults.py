"""Integration-settings vocabulary, defaults, and parsers (pure stdlib only).

Imported by both ``config.py`` (class body) and ``models/integrations.py`` so
there is a single parser per value. **Never import ``models`` or ``config``
here** to prevent import cycles and accidental Firestore client construction.

Editable vs. deploy-time split (9/4):
* Nine fields are editable in « Paramètres → Intégrations ».
* Four stay deploy-time only because each depends on an out-of-band credential/
  Exchange half: ``GRAPH_TENANT_ID``/``GRAPH_CLIENT_ID`` (paired with Secret
  Manager ``graph-client-secret``) and ``GRAPH_SENDER_UPN``/``BOOKINGS_JURISTE_UPN``
  (Exchange RBAC scope). Keeping all five auth settings on ``Config`` also
  ensures ``Config.graph_configured()``/``bookings_configured()`` never read
  truthy descriptor objects on the uninstantiated class.
"""

import unicodedata
from typing import Iterable, Mapping

# ── The 9/4 inventory ──────────────────────────────────────────────────────
#
# A field name is its ``Config`` attribute lowercased, so the seed projection
# is DERIVABLE (``getattr(Config, name.upper())``) instead of hand-written —
# and a test pins the correspondence both ways. That is what stops this
# becoming a fourth hand-kept inventory.

EDITABLE_FIELDS: tuple[str, ...] = (
    "bookings_subject_keywords",
    "bookings_type_par_mot_cle",
    "bookings_type_defaut",
    "bookings_sync_lookahead_days",
    "bookings_sync_lookback_days",
    "bookings_debug_payload",
    "miroir_outlook_lookahead_days",
    "miroir_outlook_lookback_days",
    "graph_sender_name",
)

# Shown on the page as read-only rows, with the out-of-band half named.
DEPLOY_ONLY_FIELDS: tuple[str, ...] = (
    "graph_tenant_id",
    "graph_client_id",
    "graph_sender_upn",
    "bookings_juriste_upn",
    "bookings_juriste_object_id",
    "courrier_graph_client_id",
    "courrier_upn",
    "courrier_onedrive_root",
    "miroir_sharepoint_dossiers_drive_id",
    "miroir_sharepoint_bibliotheque_drive_id",
    "miroir_sharepoint_cabinet_drive_id",
)

# Deliberately on NEITHER list. A kill switch reachable only through the
# application is useless at the moment the application is what you are trying
# to stop — so these stay env-only, and the page says so rather than omitting
# them silently.
KILL_SWITCHES: tuple[str, ...] = (
    "bookings_sync_active",
    "miroir_outlook_actif",
    "courrier_actif",
    "miroir_onedrive_actif",
    "teams_reunions_actif",
)

# ── Defaults (the current code defaults, in one place) ────────────────────

DEFAULTS: dict = {
    "bookings_subject_keywords": ("Consultation",),
    "bookings_type_par_mot_cle": {
        "consultation": "consultation",
        "rencontre": "rencontre",
    },
    "bookings_type_defaut": "consultation",
    "bookings_sync_lookahead_days": 90,
    "bookings_sync_lookback_days": 1,
    "bookings_debug_payload": False,
    "miroir_outlook_lookahead_days": 365,
    "miroir_outlook_lookback_days": 30,
    "graph_sender_name": "",
}

# Graph's ``calendarView`` caps a window at 1825 days. A lookahead of 0 would
# reduce the mirror to maintaining nothing, which is not a thing a lawyer can
# mean — hence the floor of 1 on both lookaheads. A lookback of 0 IS
# meaningful (today only).
JOURS_BORNES: dict[str, tuple[int, int]] = {
    "bookings_sync_lookahead_days": (1, 1825),
    "bookings_sync_lookback_days": (0, 365),
    "miroir_outlook_lookahead_days": (1, 1825),
    "miroir_outlook_lookback_days": (0, 365),
}

JOURS_FIELDS: tuple[str, ...] = tuple(JOURS_BORNES)


# ── The fold ───────────────────────────────────────────────────────────────

def plier(texte: str) -> str:
    """Case- and diacritic-folded normalization for comparing French subjects.

    Normalizes NFD and strips combining marks so NFC/NFD differences from
    Bookings never break keyword matching. Distinct from
    ``utils/rapprochement._plier``, which also converts punctuation to spaces.
    """
    decompose = unicodedata.normalize("NFD", texte or "")
    return "".join(
        c for c in decompose if unicodedata.category(c) != "Mn"
    ).casefold()


# No regexes here: pure split/strip guarantees CWE-1333 linearity.

def parse_keywords(raw: str) -> tuple[str, ...]:
    """Comma-separated → tuple, empties dropped. The ``Config`` parser.

    ``""``, ``" , "`` and ``",,"`` all yield ``()`` — which the model REFUSES,
    because an empty keyword set is a total silent outage: the predicate never
    matches, the sync imports nothing, and the absence loop then flags every
    already-imported reservation « annulée côté client ».
    """
    return tuple(k.strip() for k in (raw or "").split(",") if k.strip())


def format_keywords(values: Iterable[str]) -> str:
    """Tuple → the comma-separated form the textarea shows."""
    return ", ".join(values or ())


def parse_type_map(raw: str) -> dict[str, str]:
    """``mot-clé = type`` per line → dict, keys FOLDED.

    Folding here is what makes the stored map reachable: the lookup folds the
    detected keyword, so an unfolded key could never match and every booking
    would fall back to the default type. A line without ``=`` is skipped
    rather than guessed at; the model's validator is what reports it.
    """
    out: dict[str, str] = {}
    for line in (raw or "").splitlines():
        line = line.strip()
        if not line or "=" not in line:
            continue
        cle, _, valeur = line.partition("=")
        cle, valeur = plier(cle.strip()), valeur.strip()
        if cle and valeur:
            out[cle] = valeur
    return out


def format_type_map(mapping: Mapping[str, str]) -> str:
    """Dict → the ``mot-clé = type`` block the textarea shows."""
    return "\n".join(f"{k} = {v}" for k, v in sorted((mapping or {}).items()))


def parse_bool(raw: object) -> bool:
    """The ``Config`` class-body idiom (``.lower() == "true"``), reusable.

    Accepts a real bool unchanged so a stored Firestore boolean round-trips.
    """
    if isinstance(raw, bool):
        return raw
    return str(raw or "").strip().lower() == "true"


def parse_int(raw: object, fallback: int) -> int:
    """Best-effort int with a fallback — the model's validator reports range.

    Returns *fallback* on anything unparseable rather than raising, because
    the caller is a form field and ``_validate`` is where a French refusal
    belongs. A bool is refused explicitly: ``int(True)`` is 1, and a checkbox
    value reaching a day-count field should not silently become one day.
    """
    if isinstance(raw, bool):
        return fallback
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return fallback
