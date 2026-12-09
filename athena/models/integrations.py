"""Integration settings — the ``settings/integrations`` singleton.

Stores live configuration for Graph-backed Bookings sync, Outlook mirror, and
outbound email display name in ``settings/integrations`` (keyed Rule 6
exception; no index needed). Deploy-only secrets and kill switches stay in
``utils/integrations_defaults``.

Three singleton invariants:
1. Stored document replaces the ``Config`` seed completely once created so cleared
   fields are never resurrected.
2. ``_normalize`` gates every branch on key presence so partial dicts cannot
   erase fields on merge.
3. Writes refuse when the store is ``unreadable`` (only ``absent`` seeds from
   ``Config``), and ``get_integrations_state`` exposes ``provenance``
   (``store | absent | unreadable``) so Bookings sync disarms absence
   cancellations unless ``provenance == "store"``.
"""

import hashlib
import hmac
import logging
import secrets
from datetime import datetime, timezone
from typing import Optional

from config import Config
from models import db, provenance
from security import sanitize
from utils.integrations_defaults import (
    DEFAULTS,
    EDITABLE_FIELDS,
    JOURS_BORNES,
    JOURS_FIELDS,
    parse_bool,
    parse_int,
    plier,
)
from utils.logging_setup import log_unexpected

logger = logging.getLogger(__name__)

COLLECTION = "settings"
DOC_ID = "integrations"

SHARED_CALENDAR_TOKEN_HASH_KEY = "calendrier_partage_token_hash"
SHARED_CALENDAR_CREATED_AT_KEY = "calendrier_partage_cree_at"
_SHARED_CALENDAR_KEYS = (
    SHARED_CALENDAR_TOKEN_HASH_KEY,
    SHARED_CALENDAR_CREATED_AT_KEY,
)

_FIELDS: tuple[str, ...] = EDITABLE_FIELDS

# Deliberate deviation from models/settings._BLANK (which is all-""):
# non-clearable lookahead/window fields carry safe code defaults in _BLANK so
# an unreachable path does not degrade to 0, while ``graph_sender_name`` keeps
# "" as a legitimate clear.
_BLANK: dict = dict(DEFAULTS)

_TEXT_MAX_LENGTH = 2000

# A keyword or a type token longer than this is not a real value; the cap
# keeps a hand-edited console document from rendering a wall of text into the
# settings form.
_TOKEN_MAX_LENGTH = 120
_MAX_KEYWORDS = 25
_MAX_TYPE_ENTRIES = 25


def _seed_from_config() -> dict:
    """Project editable ``Config`` attributes into the stored shape without writing.

    Derives keys by lowercasing :data:`EDITABLE_FIELDS` so this cannot drift.
    """
    seed: dict = {}
    for name in _FIELDS:
        seed[name] = getattr(Config, name.upper(), DEFAULTS.get(name))
    return seed


def _read_state() -> tuple[Optional[dict], str]:
    """``(payload, state)`` with state ∈ ``ok`` | ``absent`` | ``unreadable``.

    ``models/settings._read_raw`` collapses its three guards into a single
    ``None`` so its caller has one fallback branch. This one keeps them
    APART, because the caller's policy differs by cause: an absent document
    is a fresh deploy (run normally), while an unreadable store must disarm a
    destructive loop and refuse a write.

    The three guards are otherwise identical, and the ``isinstance`` check is
    load-bearing rather than defensive habit: a ``MagicMock`` snapshot has a
    TRUTHY ``.exists`` and returns a ``MagicMock`` from ``.to_dict()``, so
    without it a mock store would feed mock objects into a keyword predicate
    and most assertions would still pass — a fake store that accepts what the
    real one refuses proves nothing.
    """
    try:
        snap = db.collection(COLLECTION).document(DOC_ID).get()
    except Exception:
        log_unexpected(
            "integrations settings read failed", reason="store_unreadable"
        )
        return None, "unreadable"
    if not getattr(snap, "exists", False):
        return None, "absent"
    data = snap.to_dict()
    if not isinstance(data, dict):
        return None, "unreadable"
    return data, "ok"


def _project(stored: dict) -> dict:
    """``_BLANK`` as the base — never the seed. See rule 1."""
    out = dict(_BLANK)
    for key, value in stored.items():
        if key not in _FIELDS:
            continue
        if key == "bookings_subject_keywords":
            if isinstance(value, (list, tuple)):
                out[key] = tuple(str(v) for v in value if str(v).strip())
            continue
        if key == "bookings_type_par_mot_cle":
            if isinstance(value, dict):
                out[key] = {
                    str(k): str(v) for k, v in value.items()
                    if str(k).strip() and str(v).strip()
                }
            continue
        if key in JOURS_BORNES:
            out[key] = parse_int(value, DEFAULTS[key])
            continue
        if key == "bookings_debug_payload":
            out[key] = parse_bool(value)
            continue
        out[key] = "" if value is None else str(value)
    return out


def get_integrations_state() -> tuple[dict, str]:
    """The record plus its PROVENANCE. Always a complete record. FAILS OPEN.

    Provenance is what lets each entry point choose its own policy — the
    ``ok`` vs ``[]`` distinction ``list_hearings_in_range_state`` already
    documents, applied to configuration. See the module docstring for why the
    Bookings sync cannot simply fail open on the keyword set.
    """
    stored, state = _read_state()
    if state != "ok" or stored is None:
        return _seed_from_config(), state
    return _project(stored), "store"


def get_integrations() -> dict:
    """The record alone, for callers with no policy to choose.

    Deliberately UNCACHED, and the read profile is why: this is reached on
    three paths only — the two crons (6/hour each) and the outbound-email
    paths (a handful a day) — i.e. ~12-15 keyed ``get()``s per hour, on
    requests that already perform 5-50 Firestore reads. A TTL would let the
    lawyer save a keyword, the cron fire eight seconds later, and the run use
    the old value: the exact shape « a page that appears to apply a setting
    and does not » forbids, for no measurable saving. A per-worker cache would
    additionally let the two gunicorn workers disagree about the keyword set.

    THE TRIGGER TO REVISIT is the same one ``get_cabinet`` names: a context
    processor or any per-page reader. This design creates neither.
    """
    return get_integrations_state()[0]


def sender_display_name() -> str:
    """The outbound-email display name — the ONE convenience accessor.

    Three callers send client email (the accusé, the intake confirmation and
    the invitation), and a copy of the lazy read at each of them would be
    three places to forget. They all already import ``models`` transitively,
    so the lazy-import caveat that keeps the PURE modules parameter-fed does
    not apply here.

    Fails open like everything else on this path: a read failure yields the
    deploy-time name, which is the name the client has always seen.
    """
    return get_integrations().get("graph_sender_name") or ""


def _normalize(data: dict) -> dict:
    """Normalize IN PLACE, every branch gated on key presence (rule 2)."""
    if "bookings_subject_keywords" in data:
        raw = data["bookings_subject_keywords"]
        if isinstance(raw, str):
            from utils.integrations_defaults import parse_keywords
            raw = parse_keywords(raw)
        data["bookings_subject_keywords"] = tuple(
            str(k).strip() for k in (raw or ()) if str(k).strip()
        )
    if "bookings_type_par_mot_cle" in data:
        raw = data["bookings_type_par_mot_cle"]
        if isinstance(raw, str):
            from utils.integrations_defaults import parse_type_map
            raw = parse_type_map(raw)
        # Keys folded with the SAME function the predicate folds with. An
        # unfolded key can never match, silently — worse than an empty map,
        # because the page looks like it accepted the mapping.
        data["bookings_type_par_mot_cle"] = {
            plier(str(k)): str(v).strip()
            for k, v in (raw or {}).items()
            if str(k).strip() and str(v).strip()
        }
    if "bookings_type_defaut" in data:
        data["bookings_type_defaut"] = str(
            data["bookings_type_defaut"] or ""
        ).strip()
    for key in JOURS_FIELDS:
        if key in data:
            data[key] = parse_int(data[key], DEFAULTS[key])
    if "bookings_debug_payload" in data:
        data["bookings_debug_payload"] = parse_bool(data["bookings_debug_payload"])
    if "graph_sender_name" in data:
        data["graph_sender_name"] = str(data["graph_sender_name"] or "").strip()
    return data


def _sanitize_data(data: dict) -> dict:
    """Sanitize the free-text surfaces; leave typed values alone."""
    out: dict = {}
    for key, val in data.items():
        if isinstance(val, str):
            out[key] = sanitize(val, max_length=_TEXT_MAX_LENGTH)
        elif key == "bookings_subject_keywords" and isinstance(val, tuple):
            out[key] = tuple(
                sanitize(v, max_length=_TOKEN_MAX_LENGTH) for v in val
            )
        elif key == "bookings_type_par_mot_cle" and isinstance(val, dict):
            out[key] = {
                sanitize(k, max_length=_TOKEN_MAX_LENGTH):
                    sanitize(v, max_length=_TOKEN_MAX_LENGTH)
                for k, v in val.items()
            }
        else:
            out[key] = val
    return out


def _validate(data: dict) -> list[str]:
    """French validation errors, empty when the record is acceptable."""
    # Lazily imported: keeps the module-level import graph of a model out of
    # the vocabulary check, and the pairing is documented — this validator and
    # models/hearing's vocabulary move together.
    from models.hearing import VALID_HEARING_TYPES_EXTRAJUDICIAIRE as _TYPES

    errors: list[str] = []

    mots = data.get("bookings_subject_keywords") or ()
    if not mots:
        errors.append(
            "Au moins un mot-clé d'objet est requis : sans lui la synchro "
            "n'importerait plus rien, et la boucle d'absence finirait par "
            "déclarer « annulées côté client » les réservations déjà "
            "importées."
        )
    if len(mots) > _MAX_KEYWORDS:
        errors.append(f"Maximum {_MAX_KEYWORDS} mots-clés.")
    for mot in mots:
        if "," in mot:
            errors.append(
                f"Le mot-clé « {mot} » contient une virgule : le champ est "
                "séparé par des virgules, donc il ne pourrait pas se relire."
            )

    carte = data.get("bookings_type_par_mot_cle") or {}
    if len(carte) > _MAX_TYPE_ENTRIES:
        errors.append(f"Maximum {_MAX_TYPE_ENTRIES} correspondances.")
    for cle, valeur in carte.items():
        if valeur not in _TYPES:
            errors.append(
                f"« {valeur} » n'est pas un type de rendez-vous "
                f"extrajudiciaire (mot-clé « {cle} »). Valeurs admises : "
                + ", ".join(_TYPES)
                + "."
            )

    defaut = data.get("bookings_type_defaut") or ""
    if not defaut:
        errors.append("Le type par défaut est requis.")
    elif defaut not in _TYPES:
        # The forum is DERIVED from the type (models.hearing.forum_of), so a
        # judiciaire value here would make a client consultation read
        # forum="judiciaire" on every surface.
        errors.append(
            f"Le type par défaut « {defaut} » n'est pas extrajudiciaire. "
            "Valeurs admises : " + ", ".join(_TYPES) + "."
        )

    for key in JOURS_FIELDS:
        if key not in data:
            errors.append(f"Le champ « {key} » est requis.")
            continue
        low, high = JOURS_BORNES[key]
        val = data[key]
        if not isinstance(val, int) or not (low <= val <= high):
            errors.append(
                f"« {key} » doit être un entier entre {low} et {high} "
                "(calendarView de Graph plafonne une fenêtre à 1825 jours)."
            )

    return errors


def unmapped_keywords(record: dict) -> list[str]:
    """Keywords with no entry in the type map — a warning, not a refusal.

    Unmapped keywords fall back to ``bookings_type_defaut``.
    """
    carte = record.get("bookings_type_par_mot_cle") or {}
    return sorted(
        mot for mot in (record.get("bookings_subject_keywords") or ())
        if plier(mot) not in carte
    )


def update_integrations(data: dict) -> tuple[Optional[dict], list[str]]:
    """Write the integration settings. Creation is implicit.

    REFUSES while the store is unreadable (rule 3): merging the deploy-time
    seed over whatever the store actually holds would silently revert the
    lawyer's other values.
    """
    existing, state = _read_state()
    if state == "unreadable":
        return None, [
            "Le magasin de réglages est illisible ; l'enregistrement est "
            "refusé pour ne pas écraser vos valeurs. Réessayez dans un "
            "moment."
        ]
    base = _project(existing) if existing is not None else _seed_from_config()
    merged = {**_BLANK, **base, **_sanitize_data(_normalize(dict(data)))}
    merged = {k: v for k, v in merged.items() if k in _FIELDS}

    errors = _validate(merged)
    if errors:
        return None, errors

    now = datetime.now(timezone.utc)
    stored = dict(merged)
    # Firestore has no tuple; the projection reads a list back as a tuple.
    stored["bookings_subject_keywords"] = list(
        merged["bookings_subject_keywords"]
    )
    stored["id"] = DOC_ID
    stored["created_at"] = (existing or {}).get("created_at") or now
    for sc_key in _SHARED_CALENDAR_KEYS:
        if isinstance(existing, dict) and sc_key in existing:
            stored[sc_key] = existing[sc_key]
    provenance.stamp_update(stored, now)

    try:
        db.collection(COLLECTION).document(DOC_ID).set(stored)
    except Exception:
        log_unexpected("integrations settings write failed")
        return None, ["Erreur lors de la sauvegarde. Veuillez réessayer."]

    return merged, []


def get_shared_calendar_state() -> tuple[str, Optional[datetime], str]:
    """Return ``(sha256_hex, created_at, provenance)`` for the shared .ics feed.

    Provenance is ``store`` | ``absent`` | ``unreadable``. Fails closed: an
    unreadable store never reports disabled/absent to the feed verifier.
    """
    stored, state = _read_state()
    if state != "ok" or stored is None:
        return "", None, state
    raw_hash = stored.get(SHARED_CALENDAR_TOKEN_HASH_KEY)
    token_hash = str(raw_hash).strip().lower() if isinstance(raw_hash, str) else ""
    cree_at = stored.get(SHARED_CALENDAR_CREATED_AT_KEY)
    if not isinstance(cree_at, datetime):
        cree_at = None
    return token_hash, cree_at, "store"


def _set_shared_calendar_fields(
    token_hash: str,
    created_at: Optional[datetime],
) -> tuple[bool, list[str]]:
    stored, state = _read_state()
    if state == "unreadable":
        return False, [
            "Le magasin de réglages est illisible ; opération refusée pour "
            "protéger votre configuration. Réessayez dans un moment."
        ]
    now = datetime.now(timezone.utc)
    if stored is None:
        seed = _seed_from_config()
        payload = {**seed}
        payload["bookings_subject_keywords"] = list(seed["bookings_subject_keywords"])
        payload["id"] = DOC_ID
        payload["created_at"] = now
    else:
        payload = dict(stored)
        payload["id"] = DOC_ID
        payload["created_at"] = payload.get("created_at") or now
    payload[SHARED_CALENDAR_TOKEN_HASH_KEY] = token_hash
    payload[SHARED_CALENDAR_CREATED_AT_KEY] = created_at
    provenance.stamp_update(payload, now)

    try:
        db.collection(COLLECTION).document(DOC_ID).set(payload)
    except Exception:
        log_unexpected("shared calendar token write failed")
        return False, ["Erreur lors de la sauvegarde du jeton. Veuillez réessayer."]
    return True, []


def generate_shared_calendar_token() -> tuple[Optional[str], Optional[datetime], list[str]]:
    """Generate/rotate the shared .ics feed token; stores SHA-256 hash only."""
    plaintext = secrets.token_urlsafe(32)
    digest_hex = hashlib.sha256(plaintext.encode("ascii")).hexdigest()
    now = datetime.now(timezone.utc)
    ok, errors = _set_shared_calendar_fields(digest_hex, now)
    if not ok:
        return None, None, errors
    return plaintext, now, []


def revoke_shared_calendar_token() -> tuple[bool, list[str]]:
    """Disable the shared .ics feed by clearing the stored SHA-256 hash."""
    return _set_shared_calendar_fields("", None)


def verify_shared_calendar_token(candidate: str) -> tuple[bool, str]:
    """Constant-time check of a bearer token against ``settings/integrations``."""
    if not isinstance(candidate, str) or not candidate.isascii():
        return False, "bad_format"
    if len(candidate) < 20 or len(candidate) > 128 or not all(
        ch.isalnum() or ch in "-_" for ch in candidate
    ):
        return False, "bad_format"
    candidate_digest = hashlib.sha256(candidate.encode("ascii")).digest()
    token_hash, _cree_at, prov = get_shared_calendar_state()
    if prov == "unreadable":
        return False, "store_unreadable"
    if prov != "store" or not token_hash or len(token_hash) != 64:
        hmac.compare_digest(candidate_digest, b"\x00" * 32)
        return False, "unconfigured"
    try:
        expected_digest = bytes.fromhex(token_hash)
    except ValueError:
        hmac.compare_digest(candidate_digest, b"\x00" * 32)
        return False, "unconfigured"
    if len(expected_digest) != 32:
        hmac.compare_digest(candidate_digest, b"\x00" * 32)
        return False, "unconfigured"
    if hmac.compare_digest(candidate_digest, expected_digest):
        return True, "ok"
    return False, "invalid_token"


def changed_field_names(before: dict, after: dict) -> list[str]:
    """Sorted names of the fields whose value differs. NAMES ONLY.

    What the observability event carries. Values are never logged: a display
    name is a person's or a firm's name, and the redaction filter does not
    scrub names.
    """
    return sorted(
        key for key in _FIELDS
        if before.get(key) != after.get(key)
    )
