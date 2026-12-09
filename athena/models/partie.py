"""Partie (contact/party) Firestore CRUD and vCard 4.0 serialization.

A natural person stores ``prefix`` (``utils/civilite.PREFIX_LABELS``),
``middle_name`` and ``suffix`` (vCard ``N`` components), ``occupation``
(``utils/occupations.OCCUPATION_LABELS``, Barreau art. 14, never serialized),
``job_title`` (vCard ``TITLE``), and ``organization`` (vCard ``ORG``).

Declared schema exceptions:
* CardDAV titles are normalized via ``civilite.canonical_prefix`` and unknown
  titles received over DAV (or stored unchanged) are accepted so DavX5 sync
  is not blocked; other writers accept known keys only.
* Legacy ``job_role`` is folded into ``job_title`` and stripped on write
  (``_retire_job_role``).
* Retired compliance statuses (``utils/kyc.RETIRED_STATUSES``) are migrated
  to their successor on read (``_migrate_kyc``) and input (``_normalize``).
"""

import logging
import re
import uuid
from datetime import date, datetime, timezone
from typing import Optional

import vobject

from google.cloud import firestore
from google.cloud.firestore_v1.base_query import FieldFilter
from google.api_core.exceptions import AlreadyExists
from models import aggregation_values, concurrency, dav_ids, db, provenance
from models.record_ids import is_addressable_id
from pagination import PAGE_SIZE, decode_cursor, encode_cursor
from security import sanitize
from utils import civilite, contact_roles, kyc, occupations
from utils.logging_setup import log_unexpected, sanitize_log_value
from utils.validators import (
    apply_address_defaults,
    normalize_email,
    normalize_phone,
    normalize_postal_code,
    validate_email,
    validate_phone,
    validate_postal_code,
)

logger = logging.getLogger(__name__)

# Firestore collection path (nested under a single-user root)
COLLECTION = "parties"

# Valid values for enum fields
VALID_TYPES = ("individual", "organization")
# Derived from pure vocabularies so forms and connector stay in sync.
VALID_CONTACT_ROLES = contact_roles.ROLES
VALID_PREFIXES = civilite.PREFIXES + ("",)
VALID_OCCUPATIONS = occupations.OCCUPATIONS + ("",)
VALID_LANGUAGES = ("fr", "en", "es", "")
VALID_GENDERS = ("M", "F", "O", "N", "U", "")
VALID_PRONOUNS = (
    "il/lui",
    "elle",
    "iel",
    "he/him",
    "she/her",
    "they/them",
    "",
)
# Compliance vocabulary and provenance rules live in utils/kyc.py (shared with mcp/coverage.py).
VALID_IDENTITY_STATUSES = kyc.IDENTITY_STATUSES
VALID_CONFLICT_STATUSES = kyc.CONFLICT_STATUSES

# Contact-role display labels (French) — also the vCard CATEGORIES wire
# format (utils/contact_roles.py).
ROLE_LABELS = contact_roles.ROLE_LABELS

# The length of one representation's notes — the cap every other string of
# this model gets from _sanitize_data, which never reached into the list.
MANDATAIRE_NOTES_MAX = 2000

# Mandataire / représentation kinds
MANDATAIRE_KIND_LABELS = {
    "mandataire": "Mandataire",
    "tuteur": "Tuteur(trice)",
    "curateur": "Curateur(trice)",
    "représentant_légal": "Représentant(e) légal(e)",
    "autre": "Autre",
}


def _default_doc() -> dict:
    """Return a dict with every partie field set to its default value."""
    return {
        "id": "",
        "type": "individual",
        "contact_role": "client",
        # Individual
        "first_name": "",
        "last_name": "",
        "prefix": "",
        "middle_name": "",         # Autres prénoms (vCard N, 3rd component)
        "suffix": "",              # Ad. E., j.c.s. (vCard N, 5th component)
        # Date de naissance — DATE SEULE, stockée à minuit UTC (convention
        # dossier.opened_date). Ne JAMAIS la rendre via to_mtl : la conversion
        # vers Montréal la reculerait d'un jour.
        "birth_date": None,
        "birth_date_mmdd": "",
        # Organization (personne morale)
        "organization_name": "",   # Legal name (nom légal)
        "trade_name": "",          # Trade / "doing business as" name (nom d'emprunt)
        "governing_law": "",       # Constituting statute (loi constitutive)
        # Demographics
        "language": "",
        "gender": "",
        "pronouns": "",
        # Occupation and professional coordinates
        "occupation": "",          # utils/occupations key; never on the vCard
        "job_title": "",           # Poste ou profession (vCard TITLE)
        "organization": "",        # Employer / business / school (vCard ORG)
        # Personal contact
        "email": "",
        "phone_home": "",
        "phone_cell": "",
        # Professional contact
        "email_work": "",
        "phone_work": "",
        "fax": "",
        # Secondary vCard EMAIL / TEL entries (same bucket round-trip)
        "extra_emails": [],
        "extra_tels": [],
        # Personal address
        "address_street": "",
        "address_unit": "",
        "address_city": "",
        "address_province": "Québec",
        "address_postal_code": "",
        "address_country": "Canada",
        # Work address
        "work_address_street": "",
        "work_address_unit": "",
        "work_address_city": "",
        "work_address_province": "",
        "work_address_postal_code": "",
        "work_address_country": "Canada",
        # Legal identifiers
        "bar_number": "",
        "company_neq": "",
        # KYC / Compliance fields (model-owned; popped by _normalize; MCP writes stay « présumé » until confirmed).
        "identity_verified": kyc.NON_VERIFIE,
        "identity_verified_date": None,
        "identity_verified_notes": "",
        "identity_verified_source": "",
        "identity_verified_confirmed_at": None,
        "identity_verified_confirmed_by": "",
        # Deprecated key kept for MCP output schema compatibility; proofs live in pieces_identite subcollection.
        "kyc_document_ids": [],
        "conflict_check": kyc.NON_VERIFIE,
        "conflict_check_date": None,
        "conflict_check_notes": "",
        "conflict_check_source": "",
        "conflict_check_confirmed_at": None,
        "conflict_check_confirmed_by": "",
        # Mandataires (list of {"id", "kind", "notes"})
        "mandataires": [],
        # Notes
        "notes": "",
        # Supplier billing/accounting fields (payee roles only; never serialized in vCard).
        "numero_tps": "",                  # « 123456789RT0001 », no spaces
        "numero_tvq": "",                  # « 1234567890TQ0001 »
        "categorie_depense_defaut": "",    # an admin_ledger expense category
        "numero_compte_fournisseur": "",   # the firm's account n° there
        # Originating system identifier for idempotent historical imports (never serialized in DAV).
        "legacy_ref": "",
        "created_at": None,
        "updated_at": None,
        "etag": "",
        # DAV
        "vcard_uid": "",
        "dav_href": "",
    }


def _sanitize_data(data: dict) -> dict:
    """Sanitize all string values in *data*."""
    out: dict = {}
    for key, val in data.items():
        if isinstance(val, str):
            out[key] = sanitize(val, max_length=2000)
        else:
            out[key] = val
    return out


def _coerce_birth_date(brut) -> Optional[datetime]:
    """Coerce a birth date to midnight UTC, or None when unusable.

    Accepts a datetime, a date, or an « AAAA-MM-JJ » string (the form, the
    vCard BDAY parser and the portal all speak that shape). The result is a
    DATE-ONLY value pinned at midnight UTC — same convention as
    ``dossier.opened_date``, which is why it must never be rendered through
    ``to_mtl`` (Montréal would move it to the previous day).
    """
    if isinstance(brut, datetime):
        return datetime(brut.year, brut.month, brut.day, tzinfo=timezone.utc)
    if isinstance(brut, date):
        return datetime(brut.year, brut.month, brut.day, tzinfo=timezone.utc)
    if isinstance(brut, str):
        texte = brut.strip()
        if not texte:
            return None
        try:
            jour = date.fromisoformat(texte[:10])
        except ValueError:
            return None
        return datetime(jour.year, jour.month, jour.day, tzinfo=timezone.utc)
    return None


def _coerce_birth_date_mmdd(brut: object) -> Optional[str]:
    """Validate and canonicalize an RFC 6350 yearless BDAY (``--MMDD``)."""
    if not isinstance(brut, str):
        return None
    m = re.fullmatch(r"--(0[1-9]|1[0-2])-?(0[1-9]|[12]\d|3[01])", brut.strip())
    if not m:
        return None
    mm, dd = int(m.group(1)), int(m.group(2))
    try:
        date(2000, mm, dd)  # leap year so --0229 stays valid
    except ValueError:
        return None
    return f"--{mm:02d}{dd:02d}"


def _extract_vcard_types(prop) -> list[str]:
    """Return all TYPE parameter tokens in uppercase order for a vobject prop."""
    params = getattr(prop, "params", None)
    raw = params.get("TYPE") if isinstance(params, dict) else None
    if not raw:
        raw = getattr(prop, "type_param", "")
    items = raw if isinstance(raw, (list, tuple)) else ([raw] if raw else [])
    tokens: list[str] = []
    for item in items:
        for part in str(item).split(","):
            tok = part.strip().upper()
            if tok and tok not in tokens:
                tokens.append(tok)
    return tokens


def _validate(data: dict) -> list[str]:
    """Return a list of validation error messages (empty = valid)."""
    errors: list[str] = []
    client_type = data.get("type", "individual")

    if client_type == "individual":
        if not data.get("last_name", "").strip():
            errors.append("Le nom de famille est requis.")
    elif client_type == "organization":
        if not data.get("organization_name", "").strip():
            errors.append("Le nom légal de la personne morale est requis.")
    else:
        errors.append("Type de contact invalide.")

    if data.get("contact_role", "") not in VALID_CONTACT_ROLES:
        errors.append("Rôle de contact invalide.")

    # Date de naissance — normalisée à minuit UTC (date seule) et jamais dans
    # le futur. Une chaîne « AAAA-MM-JJ » est acceptée : le formulaire, le DAV
    # (BDAY) et le portail la fournissent tous sous cette forme.
    brut_mmdd = data.get("birth_date_mmdd")
    if brut_mmdd:
        canon_mmdd = _coerce_birth_date_mmdd(brut_mmdd)
        if canon_mmdd is None:
            errors.append("Date de naissance partielle (--MMDD) invalide.")
        else:
            data["birth_date_mmdd"] = canon_mmdd

    brut_naissance = data.get("birth_date")
    if brut_naissance not in (None, ""):
        normalisee = _coerce_birth_date(brut_naissance)
        if normalisee is None:
            errors.append("Date de naissance invalide.")
        elif normalisee > datetime.now(timezone.utc):
            errors.append("La date de naissance ne peut pas être dans le futur.")
        else:
            data["birth_date"] = normalisee
            data["birth_date_mmdd"] = ""
    elif brut_naissance == "":
        data["birth_date"] = None

    # Phone validation
    for field, label in [
        ("phone_home", "Téléphone domicile"),
        ("phone_cell", "Cellulaire"),
        ("phone_work", "Téléphone professionnel"),
        ("fax", "Télécopieur"),
    ]:
        raw = data.get(field, "").strip()
        if raw:
            normalized, err = validate_phone(raw)
            if err:
                errors.append(f"{label} : {err}")
            else:
                data[field] = normalized  # store normalized value

    # Email validation
    for field, label in [
        ("email", "Courriel"),
        ("email_work", "Courriel professionnel"),
    ]:
        raw = data.get(field, "").strip()
        if raw:
            normalized, err = validate_email(raw)
            if err:
                errors.append(f"{label} : {err}")
            else:
                data[field] = normalized

    # Postal code validation
    for prefix in ("address", "work_address"):
        country = data.get(f"{prefix}_country", "CA")
        raw_pc = data.get(f"{prefix}_postal_code", "").strip()
        if raw_pc:
            normalized, err = validate_postal_code(raw_pc, country)
            if err:
                errors.append(f"Code postal ({prefix.replace('_', ' ')}) : {err}")
            else:
                data[f"{prefix}_postal_code"] = normalized

    # Mandataires (list of representations) validation
    mandataires = data.get("mandataires") or []
    if not isinstance(mandataires, list):
        errors.append("Format des mandataires invalide.")
        mandataires = []

    own_id = data.get("id", "")
    seen_ids: set[str] = set()
    for idx, entry in enumerate(mandataires, start=1):
        if not isinstance(entry, dict):
            errors.append(f"Mandataire #{idx} : format invalide.")
            continue
        mid = (entry.get("id") or "").strip()
        kind = (entry.get("kind") or "").strip()
        if not mid:
            errors.append(f"Mandataire #{idx} : aucun contact sélectionné.")
            continue
        if own_id and mid == own_id:
            errors.append("Un contact ne peut pas être son propre mandataire.")
            continue
        if mid in seen_ids:
            errors.append(f"Mandataire #{idx} : doublon.")
            continue
        seen_ids.add(mid)
        target = get_partie(mid)
        target_label = display_name(target) if target else f"#{idx}"
        if not target:
            errors.append(f"Mandataire #{idx} : contact introuvable.")
        else:
            if target.get("type") != "individual":
                errors.append(
                    f"Mandataire « {target_label} » : "
                    "doit être une personne physique."
                )
            elif target.get("contact_role") != data.get("contact_role"):
                errors.append(
                    f"Mandataire « {target_label} » : "
                    "doit avoir le même rôle que la partie représentée."
                )
        if kind not in MANDATAIRE_KIND_LABELS:
            errors.append(
                f"Mandataire « {target_label} » : "
                "type de représentation invalide."
            )

    return errors


def _normalize(data: dict) -> dict:
    """Normalize input data before validation."""
    # Name components — ONLY those the caller sent (no key added). A vCard
    # component can be multi-valued and vobject hands it over as a LIST,
    # which _sanitize_data (top-level strings only) let through to storage
    # and display_name then failed to join: joined here, as DavX5 does.
    for field in ("first_name", "last_name", "middle_name", "suffix"):
        if field in data and not isinstance(data[field], str):
            data[field] = civilite.as_text(data[field])
    # The title: a known spelling becomes its key (« Dr. » → « Dr ») — the
    # declared normalization of the module docstring; an unknown one is kept
    # as received and judged by _vocabulary_errors.
    if "prefix" in data:
        data["prefix"] = civilite.canonical_prefix(data["prefix"])
    # The supplier record's tax numbers: spaces dropped, letters upper-cased
    # — only a number the caller sent; _supplier_record_errors judges it.
    for field in ("numero_tps", "numero_tvq"):
        if isinstance(data.get(field), str):
            data[field] = re.sub(r"\s+", "", data[field]).upper()

    # Apply address defaults
    for prefix in ("address", "work_address"):
        data = apply_address_defaults(data, prefix)

    # Normalize phones
    for field in ("phone_home", "phone_cell", "phone_work", "fax"):
        raw = data.get(field, "").strip()
        if raw:
            normalized = normalize_phone(raw)
            if normalized:
                data[field] = normalized

    # Normalize emails
    for field in ("email", "email_work"):
        raw = data.get(field, "").strip()
        if raw:
            normalized = normalize_email(raw)
            if normalized:
                data[field] = normalized

    # Normalize secondary vCard EMAIL / TEL lists ONLY when supplied (presence rule).
    if "extra_emails" in data:
        raw_ee = data.get("extra_emails") or []
        if not isinstance(raw_ee, list):
            raw_ee = []
        clean_ee: list[dict] = []
        for entry in raw_ee[:20]:
            if not isinstance(entry, dict):
                continue
            val = sanitize(str(entry.get("value") or "").strip(), max_length=254)
            if not val:
                continue
            norm = normalize_email(val)
            val = norm if norm else val
            raw_types = entry.get("types") or []
            types = [
                sanitize(str(t).strip().upper(), max_length=32)
                for t in raw_types[:8]
                if str(t).strip()
            ] if isinstance(raw_types, (list, tuple)) else []
            clean_ee.append({"value": val, "types": types})
        data["extra_emails"] = clean_ee

    if "extra_tels" in data:
        raw_et = data.get("extra_tels") or []
        if not isinstance(raw_et, list):
            raw_et = []
        clean_et: list[dict] = []
        for entry in raw_et[:20]:
            if not isinstance(entry, dict):
                continue
            val = sanitize(str(entry.get("value") or "").strip(), max_length=64)
            if not val:
                continue
            norm = normalize_phone(val)
            val = norm if norm else val
            raw_types = entry.get("types") or []
            types = [
                sanitize(str(t).strip().upper(), max_length=32)
                for t in raw_types[:8]
                if str(t).strip()
            ] if isinstance(raw_types, (list, tuple)) else []
            clean_et.append({"value": val, "types": types})
        data["extra_tels"] = clean_et

    # Normalize postal codes
    for prefix in ("address", "work_address"):
        country = data.get(f"{prefix}_country", "CA")
        raw_pc = data.get(f"{prefix}_postal_code", "").strip()
        if raw_pc:
            normalized = normalize_postal_code(raw_pc, country)
            if normalized:
                data[f"{prefix}_postal_code"] = normalized

    # Sanitize the mandataires list: drop empties, dedupe by id, coerce types.
    # ONLY when the caller actually supplied the key. Writing it unconditionally
    # made every PARTIAL update destructive: update_partie merges
    # {**existing, **data}, so an injected empty list overwrote the stored
    # mandataires. update_kyc_status already passes a partial dict, and the
    # portal's field-by-field apply (L3) is partial by design.
    if "mandataires" in data:
        raw_list = data.get("mandataires") or []
        if not isinstance(raw_list, list):
            raw_list = []
        cleaned: list[dict] = []
        seen: set[str] = set()
        for entry in raw_list:
            if not isinstance(entry, dict):
                continue
            mid = str(entry.get("id") or "").strip()
            if not mid or mid in seen:
                continue
            seen.add(mid)
            cleaned.append({
                "id": mid,
                "kind": str(entry.get("kind") or "").strip(),
                # _sanitize_data covers top-level strings only; sanitize nested notes here.
                "notes": sanitize(
                    str(entry.get("notes") or "").strip(),
                    max_length=MANDATAIRE_NOTES_MAX,
                ),
            })
        data["mandataires"] = cleaned

    # Drop any legacy single-mandataire fields so they don't get re-saved.
    for legacy_key in ("mandataire_id", "mandataire_kind", "mandataire_notes"):
        data.pop(legacy_key, None)

    # Compliance provenance is model-stamped only; strip caller-supplied keys so
    # an automated caller cannot forge « confirmé par le juriste ».
    for key in kyc.PROVENANCE_KEYS:
        data.pop(key, None)

    # Fold any retired status string in caller input to its canonical successor.
    for field in kyc.FIELDS:
        if isinstance(data.get(field), str):
            data[field] = kyc.canonical_status(field, data[field])

    return data


# Constants for vocabulary refusals so callers match without parsing message text.
PREFIX_INVALID = "Titre invalide : choisissez un titre de la liste."
OCCUPATION_INVALID = "Occupation invalide : choisissez une occupation de la liste."

# Supplier/professional invoicing record (contact_roles.PAYEE_ROLES): never
# serialized to vCard (preserved on CardDAV edits via merge-by-presence) and
# omitted from MCP get_partie outputs.
SUPPLIER_RECORD_FIELDS = (
    "numero_tps", "numero_tvq", "categorie_depense_defaut",
    "numero_compte_fournisseur",
)
SUPPLIER_ACCOUNT_MAX = 100
# ASCII digits only: Python's \d also matches full-width and other scripts' digits.
_TPS_SHAPE = re.compile(r"[0-9]{9}RT[0-9]{4}")
_TVQ_SHAPE = re.compile(r"[0-9]{10}TQ[0-9]{4}")
TPS_INVALID = ("Numéro de TPS invalide : 9 chiffres, RT, puis 4 chiffres "
               "(123456789 RT 0001).")
TVQ_INVALID = ("Numéro de TVQ invalide : 10 chiffres, TQ, puis 4 chiffres "
               "(1234567890 TQ 0001).")
CATEGORY_INVALID = ("Catégorie de dépense habituelle invalide : choisissez-en "
                    "une de la liste.")
ACCOUNT_INVALID = (f"Numéro de compte invalide : au plus {SUPPLIER_ACCOUNT_MAX} "
                   "caractères, sans balise.")
SUPPLIER_RECORD_ROLE = ("Ces informations ne s'inscrivent que sur un "
                        "fournisseur ou un professionnel.")
SUPPLIER_RECORD_INVALID = "Informations de fournisseur invalides."


def _supplier_record_errors(
    data: dict, merged: dict, existing: Optional[dict]
) -> list[str]:
    """Validate supplier record fields carried in *data*.

    Refuses sanitized/oversized strings rather than trimming. Non-payee roles
    refuse only changed non-empty values so dormant legacy fields do not lock edits.
    """
    sent = {f: data[f] for f in SUPPLIER_RECORD_FIELDS if f in data}
    if not sent:
        return []
    if any(not isinstance(v, str) for v in sent.values()):
        return [SUPPLIER_RECORD_INVALID]
    if merged.get("contact_role") not in contact_roles.PAYEE_ROLES:
        stored = existing or {}
        if any(v.strip() and v != stored.get(f, "") for f, v in sent.items()):
            return [SUPPLIER_RECORD_ROLE]
        return []
    errors = []
    if sent.get("numero_tps") and not _TPS_SHAPE.fullmatch(sent["numero_tps"]):
        errors.append(TPS_INVALID)
    if sent.get("numero_tvq") and not _TVQ_SHAPE.fullmatch(sent["numero_tvq"]):
        errors.append(TVQ_INVALID)
    category = sent.get("categorie_depense_defaut")
    if category:
        # Function-level: the contact model stays free of the accounting
        # modules at import (admin_ledger pulls invoice, trust, documents).
        from models import admin_ledger

        if category not in admin_ledger.ADMIN_EXPENSE_CATEGORIES:
            errors.append(CATEGORY_INVALID)
    account = sent.get("numero_compte_fournisseur")
    if account and (len(account) > SUPPLIER_ACCOUNT_MAX
                    or sanitize(account, max_length=2000) != account):
        errors.append(ACCOUNT_INVALID)
    return errors


def format_tax_number(value: str) -> str:
    """A stored TPS or TVQ number as read: « 123456789RT0001 » →
    « 123456789 RT 0001 »; anything else unchanged."""
    match = re.fullmatch(r"([0-9]{9,10})(RT|TQ)([0-9]{4})", value or "")
    return " ".join(match.groups()) if match else (value or "")


def _vocabulary_errors(
    data: dict, merged: dict, existing: Optional[dict]
) -> list[str]:
    """The title and the occupation, judged only when the write CARRIES them.

    An unknown title is refused only when it CHANGES and does not come from
    a phone (module docstring): a contact holding one, received over
    CardDAV, stays editable in the web form, which re-posts it unchanged —
    a new rule never locks a legacy record.
    """
    errors: list[str] = []
    if "prefix" in data:
        prefix = merged.get("prefix", "")
        unchanged = existing is not None and prefix == civilite.canonical_prefix(
            existing.get("prefix", ""))
        if (not civilite.is_known(prefix) and not unchanged
                and provenance.current_via() != "dav"):
            errors.append(PREFIX_INVALID)
    if "occupation" in data and merged.get("occupation", "") not in VALID_OCCUPATIONS:
        errors.append(OCCUPATION_INVALID)
    return errors


def fold_job_role(title: str, role: str) -> str:
    """Fold ``job_role`` into ``job_title`` idempotently (em-dash joined)."""
    title = (title or "").strip()
    role = (role or "").strip()
    if not role or role.casefold() in title.casefold():
        return title
    if not title:
        return role
    return f"{title} — {role}"


def _retire_job_role(doc: dict) -> None:
    """Fold a stored ``job_role`` into ``job_title`` and drop the key before saving."""
    role = doc.pop("job_role", None)
    if isinstance(role, str) and role.strip():
        doc["job_title"] = fold_job_role(
            civilite.as_text(doc.get("job_title", "")), role)


def display_name(partie: dict) -> str:
    """Compute a human-readable display name: the title, the first and the
    last name (never the suffix — dossier snapshots copy this)."""
    return civilite.full_name(partie, honorific=True)


def formal_name(partie: dict) -> str:
    """:func:`display_name` followed by the honorific suffix
    (« L'hon. Marie Côté, j.c.s. ») — the fiche's heading, nothing else."""
    name = display_name(partie)
    suffix = civilite.as_text(partie.get("suffix", ""))
    if partie.get("type") != "organization" and suffix and name:
        return f"{name}, {suffix}"
    return name


def _migrate_mandataires(partie: Optional[dict]) -> Optional[dict]:
    """Translate legacy single-mandataire fields into the new list format.

    Older docs stored a single mandataire as `mandataire_id` /
    `mandataire_kind` / `mandataire_notes`. The current schema uses a
    `mandataires` list of `{id, kind, notes}`. This helper rewrites
    on read; the legacy keys are popped from the in-memory dict so
    they aren't re-saved on the next `set()` (which is a full replace).
    """
    if not isinstance(partie, dict):
        return partie
    if not partie.get("mandataires"):
        legacy_id = (partie.get("mandataire_id") or "").strip()
        if legacy_id:
            partie["mandataires"] = [{
                "id": legacy_id,
                "kind": partie.get("mandataire_kind") or "mandataire",
                "notes": partie.get("mandataire_notes") or "",
            }]
        else:
            partie["mandataires"] = []
    for legacy_key in ("mandataire_id", "mandataire_kind", "mandataire_notes"):
        partie.pop(legacy_key, None)
    return partie


def _migrate_kyc(partie: Optional[dict]) -> Optional[dict]:
    """Read a RETIRED compliance status as its successor (module docstring).

    Only the status changes; its date, source and confirmation are kept
    byte-identical, so a presumed Claude inscription stays presumed and a
    confirmed one stays confirmed. The next full-document ``set()`` stores
    the successor. The list and search readers do not need it: their rows
    reach a status only through ``kyc.stored_status``, which reads it the
    same way, and the vCard carries none.
    """
    if not isinstance(partie, dict):
        return partie
    for field in kyc.FIELDS:
        value = partie.get(field)
        if isinstance(value, str):
            partie[field] = kyc.canonical_status(field, value)
    return partie


def create_partie(
    data: dict,
    *,
    dav_id: Optional[str] = None,
    dav_uid: Optional[str] = None,
    kyc_source: Optional[str] = None,
) -> tuple[Optional[dict], list[str]]:
    """Validate, generate IDs, and write to Firestore. Returns ``(doc, errors)``.

    Server-mints ``id`` and ``vcard_uid`` except for CardDAV PUT creates via
    ``dav_id``/``dav_uid`` (Rule 6 exception, written with ``create()``).
    ``kyc_source`` is required when creating a contact with decided KYC/conflict.
    """
    data.pop("id", None)
    data.pop("vcard_uid", None)
    if dav_id is not None and not dav_ids.valid_resource_id(dav_id):
        return None, [dav_ids.DAV_ID_INVALID]

    data = _normalize(data)
    merged = {**_default_doc(), **_sanitize_data(data)}
    _retire_job_role(merged)
    errors = (_validate(merged) + _vocabulary_errors(data, merged, None)
              + _supplier_record_errors(data, merged, None))
    if errors:
        return None, errors

    now = datetime.now(timezone.utc)
    for field in kyc.FIELDS:
        refusal = kyc.apply_status_transition(
            merged, None, data, field, source=kyc_source, now=now)
        if refusal:
            return None, [refusal]
    partie_id = dav_id if dav_id is not None else str(uuid.uuid4())
    vcard_uid = (
        (dav_ids.client_uid(dav_uid) if dav_id is not None else None)
        or str(uuid.uuid4())
    )

    merged.update(
        {
            "id": partie_id,
            "vcard_uid": vcard_uid,
            "dav_href": f"/dav/addressbook/{partie_id}.vcf",
        }
    )
    provenance.stamp_create(merged, now)

    try:
        ref = db.collection(COLLECTION).document(partie_id)
        if dav_id is not None:
            ref.create(merged)
        else:
            ref.set(merged)
    except AlreadyExists:
        return None, [dav_ids.DAV_ID_TAKEN]
    except Exception:
        log_unexpected("partie write failed")
        if dav_id is not None:
            return None, ["Erreur lors de la sauvegarde. Veuillez réessayer."]
        # Fresh server-minted ID: settle uncertain create by reading it back.
        outcome, _stored = concurrency.settle_failed_create(ref)
        if outcome == concurrency.WRITE_UNKNOWN:
            return None, [concurrency.WRITE_OUTCOME_UNCERTAIN_ERROR]
        if outcome == concurrency.WRITE_ABSENT:
            return None, ["Erreur lors de la sauvegarde. Veuillez réessayer."]
    provenance.note_commit(COLLECTION, partie_id)

    return merged, []


def get_parties_bulk(partie_ids: list[str]) -> dict[str, dict]:
    """Fetch many contacts in one round-trip, returning ``{id: doc}``.

    Fails open to ``{}`` on error; callers must not infer non-existence from
    an empty dict. Uses document-ID lookups rather than ``contact_role``
    filters so clients stored under another role are included in deontological checks.
    """
    unique_ids = [p for p in dict.fromkeys(partie_ids) if p]
    if not unique_ids:
        return {}
    try:
        refs = [db.collection(COLLECTION).document(pid) for pid in unique_ids]
        result: dict[str, dict] = {}
        for snap in db.get_all(refs):
            if snap.exists:
                result[snap.id] = _migrate_kyc(
                    _migrate_mandataires(snap.to_dict()))
        return result
    except Exception as exc:
        logger.warning("get_parties_bulk failed: %s", exc)
        return {}


def get_partie(partie_id: str) -> Optional[dict]:
    """Fetch a single partie by ID."""
    if not is_addressable_id(partie_id):
        return None
    try:
        doc = db.collection(COLLECTION).document(partie_id).get()
        if doc.exists:
            return _migrate_kyc(_migrate_mandataires(doc.to_dict()))
    except Exception as exc:
        logger.warning("get_partie failed for %s: %s", sanitize_log_value(partie_id), exc)
    return None


def get_partie_strict(partie_id: str) -> Optional[dict]:
    """Fetch a single contact, or ``None`` if absent; raises on read failure."""
    if not is_addressable_id(partie_id):
        return None
    doc = db.collection(COLLECTION).document(partie_id).get()
    if not doc.exists:
        return None
    return _migrate_kyc(_migrate_mandataires(doc.to_dict() or {}))


def list_parties_strict() -> list[dict]:
    """Stream all contacts for CardDAV; raises on error so outages return 503."""
    return [doc.to_dict() for doc in db.collection(COLLECTION).stream()]


SUGGESTION_READ_CAP = 500


def list_by_roles_strict(roles, *, limit: int = SUGGESTION_READ_CAP
                         ) -> tuple[list[dict], bool]:
    """Return ``(contacts, truncated)`` matching *roles*; raises on error or unknown role."""
    wanted = list(dict.fromkeys(roles))
    if not wanted or any(r not in VALID_CONTACT_ROLES for r in wanted):
        raise ValueError(f"contact roles outside the vocabulary: {wanted!r}")
    query = (db.collection(COLLECTION)
             .where(filter=FieldFilter("contact_role", "in", wanted))
             .limit(limit + 1))
    rows = [doc.to_dict() for doc in query.stream()]
    return rows[:limit], len(rows) > limit


def list_parties(
    type_filter: Optional[str] = None,
    role_filter: Optional[str] = None,
    search: Optional[str] = None,
) -> list[dict]:
    """Return clients, optionally filtered by type, role, or search term."""
    try:
        query = db.collection(COLLECTION)

        if type_filter and type_filter in VALID_TYPES:
            query = query.where(filter=FieldFilter("type", "==", type_filter))

        if role_filter and role_filter in VALID_CONTACT_ROLES:
            query = query.where(filter=FieldFilter("contact_role", "==", role_filter))

        results = [doc.to_dict() for doc in query.stream()]

        # Sort in Python to avoid requiring Firestore composite indexes
        results.sort(
            key=lambda c: c.get("updated_at") or datetime.min.replace(
                tzinfo=timezone.utc
            ),
            reverse=True,
        )

        # Client-side search filtering (Firestore doesn't support full-text)
        if search:
            term = search.lower()
            filtered = []
            for c in results:
                searchable = " ".join(
                    civilite.as_text(c.get(key, ""))
                    for key in (
                        "first_name", "last_name", "organization_name",
                        "trade_name", "email", "phone_cell", "phone_home",
                        "phone_work",
                    )
                ).lower()
                if term in searchable:
                    filtered.append(c)
            results = filtered

        return results
    except Exception:
        return []


def index_by_email_strict() -> dict[str, dict]:
    """Return strict ``{lower_email: partie}`` index over ``email`` and ``email_work``.

    Raises on read error so Bookings matching never degrades to an empty index.
    Most recently updated contact wins; personal email precedes work email.
    """
    parties = []
    for doc in db.collection(COLLECTION).stream():
        data = doc.to_dict()
        if data:
            data.setdefault("id", doc.id)
            parties.append(data)
    floor = datetime.min.replace(tzinfo=timezone.utc)
    parties.sort(key=lambda p: p.get("updated_at") or floor, reverse=True)
    index: dict[str, dict] = {}
    for p in parties:
        for key in ("email", "email_work"):
            value = str(p.get(key) or "").strip().lower()
            if value:
                index.setdefault(value, p)
    return index


def _page_query(role_filter: Optional[str] = None) -> "firestore.Query":
    """Shared ``(updated_at DESC, id ASC)`` query for pagination and count."""
    query = db.collection(COLLECTION)
    if role_filter and role_filter in VALID_CONTACT_ROLES:
        query = query.where(filter=FieldFilter("contact_role", "==", role_filter))
    return query.order_by(
        "updated_at", direction=firestore.Query.DESCENDING
    ).order_by("id")


def count_parties_page(role_filter: Optional[str] = None) -> Optional[int]:
    """Return filtered count, or ``None`` on error (never ``0``).

    Shares ``_page_query`` with ``order_by`` so the same composite index applies
    and count agrees with page reads (documents missing ``updated_at`` excluded from both).
    """
    try:
        values = aggregation_values(_page_query(role_filter).count(alias="n").get())
        n = values.get("n")
        return int(n) if n is not None else None
    except Exception as exc:
        logger.warning("count_parties_page: aggregation failed: %s", exc)
        return None


def list_parties_page(
    role_filter: Optional[str] = None,
    limit: int = PAGE_SIZE,
    cursor: Optional[str] = None,
    offset: int = 0,
) -> tuple[list[dict], Optional[str]]:
    """Return one page of parties plus an opaque cursor for the next page.

    Sort order ``updated_at DESC, id ASC`` requires composite indexes
    ``(updated_at DESC, id ASC)`` and ``(contact_role ASC, updated_at DESC, id ASC)``.
    """
    # Validate before try: conflicting pagination args are a programming error,
    # not an empty page.
    if offset and cursor:
        raise ValueError("cursor et offset s'excluent — chacun nomme une position")
    try:
        query = _page_query(role_filter)
        if offset:
            query = query.offset(offset)

        values = decode_cursor(cursor)
        if values and len(values) == 2:
            query = query.start_after(
                {"updated_at": values[0], "id": values[1]}
            )

        docs = [doc.to_dict() for doc in query.limit(limit + 1).stream()]

        next_cursor = None
        if len(docs) > limit:
            docs = docs[:limit]
            last = docs[-1]
            next_cursor = encode_cursor([last.get("updated_at"), last.get("id")])

        return docs, next_cursor
    except Exception as exc:
        logger.warning("list_parties_page failed: %s", type(exc).__name__)
        return [], None


def update_partie(
    partie_id: str,
    data: dict,
    *,
    expected_etag: Optional[str] = None,
    kyc_source: Optional[str] = None,
) -> tuple[Optional[dict], list[str]]:
    """Update an existing contact. Returns ``(updated_doc, errors)``.

    Uses transactional CAS via ``expected_etag`` (mandatory for ``kyc_source == "mcp"``
    so lawyer attestations cannot be raced). ``kyc_source`` is required on any
    KYC/conflict transition.
    """
    doc, errors, _journaled = _update_partie(
        partie_id, data, expected_etag, kyc_source)
    return doc, errors


def _update_partie(
    partie_id: str,
    data: dict,
    guard: Optional[str],
    kyc_source: Optional[str] = None,
) -> tuple[Optional[dict], list[str], int]:
    """Body of :func:`update_partie` returning also the count of mandataire
    detaches journaled; *guard* enforces ``expected_etag``.
    """
    expected_etag = guard
    # Strict read: a failed read must never be reported as « introuvable ».
    try:
        existing = get_partie_strict(partie_id)
    except Exception:
        log_unexpected("partie update: read failed", partie_id=partie_id)
        return None, [concurrency.READ_UNAVAILABLE_ERROR], 0
    if not existing:
        return None, ["Contact introuvable."], 0
    if not concurrency.matches(existing, expected_etag):
        return None, [concurrency.STALE_ETAG_ERROR], 0
    # Force compare-and-set on MCP writes even without expected_etag so an
    # intervening lawyer decision/confirmation cannot be overwritten.
    if expected_etag is None and kyc_source == kyc.SOURCE_MCP:
        expected_etag = concurrency.etag_of(existing)

    # Identity is model-owned (Rules 6 and 11); never overwrite from payload.
    for key in (
        "id", "vcard_uid", "dav_href", "legacy_ref",
        "created_at", "created_via", "updated_at", "updated_via",
        "mcp_updated_at", "etag",
    ):
        data.pop(key, None)
    data = _normalize(data)
    merged = {**existing, **_sanitize_data(data)}
    _retire_job_role(merged)
    errors = (_validate(merged) + _vocabulary_errors(data, merged, existing)
              + _supplier_record_errors(data, merged, existing))
    if errors:
        return None, errors, 0
    errors = _mandataire_fitness_errors(partie_id, existing, merged)
    if errors:
        return None, errors, 0

    now = datetime.now(timezone.utc)
    provenance.stamp_update(merged, now)

    # KYC stamps (utils/kyc.apply_status_transition): presence-gated so partial
    # updates without the key never alter compliance; only transitions stamp
    # *_date/source/confirmation, and « non_vérifié » clears them.
    for field in kyc.FIELDS:
        refusal = kyc.apply_status_transition(
            merged, existing, data, field, source=kyc_source, now=now)
        if refusal:
            return None, [refusal], 0

    try:
        concurrency.commit_document(
            db.collection(COLLECTION).document(partie_id), merged,
            expected_etag=expected_etag,
            read_etag=concurrency.etag_of(existing),
        )
    except concurrency.StaleWrite:
        return None, [concurrency.STALE_ETAG_ERROR], 0
    except concurrency.Vanished:
        return None, ["Contact introuvable."], 0
    except Exception:
        log_unexpected("partie write failed")
        return None, ["Erreur lors de la sauvegarde. Veuillez réessayer."], 0
    provenance.note_commit(COLLECTION, partie_id)

    # AFTER the commit, best-effort: a journal failure never fails the save.
    journaled = _journal_mandataire_detaches(partie_id, existing, merged)
    return merged, [], journaled


def _mandataire_entries(partie: Optional[dict]) -> list[dict]:
    """The stored representations, dict entries only (never raises)."""
    return [
        e for e in ((partie or {}).get("mandataires") or [])
        if isinstance(e, dict) and str(e.get("id") or "").strip()
    ]


def _journal_mandataire_detaches(
    partie_id: str, existing: dict, saved: dict
) -> int:
    """One ``audit_events`` row (``mandataire``) per representation that
    LEFT the contact; the count. The mandataire contact itself stays — the
    row says a LINK went: ``entity_id`` is the mandataire, ``title`` the
    represented contact's name, ``status`` the kind. Best-effort, after the
    commit, never raises (``models/audit_event``'s one documented exception
    to « written by the callers »: the web form posts the list WHOLE, so
    only the model sees every detach)."""
    try:
        from models import audit_event  # local: keeps the model graph flat

        after = {str(e["id"]).strip() for e in _mandataire_entries(saved)}
        represented = display_name(saved)
        count = 0
        for entry in _mandataire_entries(existing):
            mid = str(entry["id"]).strip()
            if mid in after:
                continue
            if audit_event.record_deletion(
                "mandataire", mid, title=represented,
                status=str(entry.get("kind") or ""),
            ) is not None:
                count += 1
        return count
    except Exception:
        log_unexpected("mandataire detach journal failed", partie_id=partie_id)
        return 0


# The refusal when the reverse-reference check cannot be established. A
# constant, so a caller can tell « could not verify » apart from a refusal
# that names the represented contacts.
MANDATAIRE_CHECK_UNAVAILABLE = (
    "Impossible de vérifier si ce contact représente un autre contact : "
    "rien n'a été enregistré. Veuillez réessayer."
)


def list_mandataire_referrers(partie_id: str) -> list[dict]:
    """Every OTHER partie that lists *partie_id* as one of its mandataires.

    A STRICT read: errors propagate, so a caller that refuses on the
    strength of the answer (``delete_partie``, the role/type guard of
    ``update_partie``) fails CLOSED instead of reading an outage as « nobody
    is represented ». Streams the whole collection (single-user dataset,
    small) and also honours the legacy single-mandataire field of
    not-yet-migrated documents. An empty id is refused before any read.
    """
    if not isinstance(partie_id, str) or not partie_id.strip():
        raise ValueError("list_mandataire_referrers needs a partie id")
    referrers: list[dict] = []
    for doc in db.collection(COLLECTION).stream():
        other = doc.to_dict()
        if not other or (other.get("id") or doc.id) == partie_id:
            continue
        ids = {
            str(entry.get("id") or "").strip()
            for entry in (other.get("mandataires") or [])
            if isinstance(entry, dict)
        }
        legacy = str(other.get("mandataire_id") or "").strip()
        if legacy:
            ids.add(legacy)
        if partie_id in ids:
            referrers.append(other)
    return referrers


def _find_mandataire_references(partie_id: str) -> list[str]:
    """Return display names of parties listing *partie_id* as a mandataire.

    Fail CLOSED: errors propagate to delete_partie, which refuses the
    deletion when references cannot be established.
    """
    return [
        display_name(other) or other.get("id", "")
        for other in list_mandataire_referrers(partie_id)
    ]


def _joined_names(names: list[str]) -> str:
    """« A, B, C et 2 autres » — the delete_partie wording, shared."""
    shown = ", ".join(names[:3])
    more = len(names) - 3
    if more > 0:
        shown += f" et {more} autre{'s' if more > 1 else ''}"
    return shown


def _mandataire_fitness_errors(
    partie_id: str, existing: dict, merged: dict
) -> list[str]:
    """Refuse a role/type change that unfits this contact as a mandataire.

    ``_validate`` checks the FORWARD rule only — each of MY mandataires must
    be an individual of MY role. Nothing checked the reverse: changing the
    role or the type of a contact that SOMEONE ELSE lists as mandataire left
    that other contact violating the forward rule, so every later edit of
    the REPRESENTED contact was refused — the web form and a CardDAV PUT
    alike (422, which DavX5 swallows) — with nothing pointing at the cause.

    The collection scan runs ONLY on an actual role or type change. It
    refuses only the representations the change BREAKS — a referrer this
    contact fits TODAY (an individual of that referrer's role) and would no
    longer fit. A pair that is ALREADY a legacy mismatch never refuses:
    the change cannot make it worse, and refusing would lock out a repair —
    including a partial one, where one referrer is repaired and another,
    already broken, stays as it was. A failed scan refuses (fail closed)
    with :data:`MANDATAIRE_CHECK_UNAVAILABLE`.
    """
    old_type = existing.get("type")
    old_role = existing.get("contact_role")
    new_type = merged.get("type")
    new_role = merged.get("contact_role")
    if new_type == old_type and new_role == old_role:
        return []
    try:
        referrers = list_mandataire_referrers(partie_id)
    except Exception:
        log_unexpected("partie mandataire reference check failed")
        return [MANDATAIRE_CHECK_UNAVAILABLE]

    def _fits(kind: object, role: object, other: dict) -> bool:
        return kind == "individual" and other.get("contact_role") == role

    broken = [
        other for other in referrers
        if _fits(old_type, old_role, other)
        and not _fits(new_type, new_role, other)
    ]
    if not broken:
        return []
    names = _joined_names(
        [display_name(other) or other.get("id", "") for other in broken]
    )
    return [
        f"Ce contact est mandataire de {names} : il doit rester une personne "
        "physique du même rôle que chaque contact qu'il représente. Retirez "
        "d'abord cette représentation, puis changez son rôle ou son type."
    ]


# Mandataires, one representation at a time
# Builders read the stored list and save through update_partie so forward and
# reverse fitness rules apply uniformly; callers bump the ``parties`` CTag on
# ``report["changed"]``.

MANDATAIRE_NOT_LISTED = (
    "Ce contact n'est pas un mandataire du contact représenté."
)
MANDATAIRE_ALREADY_LISTED = (
    "Ce contact est déjà mandataire du contact représenté, avec un autre "
    "type ou d'autres notes : corrigez cette représentation plutôt que de "
    "l'ajouter une seconde fois."
)
MANDATAIRE_NOTHING_TO_CHANGE = (
    "Rien à modifier : précisez le type de représentation ou les notes."
)


def _clean_mandataire_notes(notes: object) -> tuple[str, Optional[str]]:
    """``(notes, refusal)`` — bounded, and never silently altered.

    The form path lets ``_normalize`` sanitize (the web's convention); a
    one-entry write REFUSES instead, since truncating or stripping the
    caller's text in silence would store something it did not ask for.
    """
    if not isinstance(notes, str):
        return "", "Les notes de la représentation doivent être du texte."
    clean = notes.strip()
    if len(clean) > MANDATAIRE_NOTES_MAX:
        return "", (
            "Les notes de la représentation dépassent "
            f"{MANDATAIRE_NOTES_MAX} caractères : rien n'a été enregistré."
        )
    if sanitize(clean, max_length=MANDATAIRE_NOTES_MAX) != clean:
        return "", (
            "Les notes de la représentation contiennent des chevrons (< >) "
            "qui seraient retirés : reformulez-les. Rien n'a été enregistré."
        )
    return clean, None


def _mandataire_report(partie_id: str, mandataire_id: str) -> dict:
    return {"changed": False, "partie_id": partie_id,
            "mandataire_id": mandataire_id}


def _resolve_pair(
    partie_id: str, mandataire_id: str, guard: Optional[str],
) -> tuple[Optional[dict], Optional[str]]:
    """The represented contact, read and checked against *guard* (the
    public ``expected_etag``) — or a refusal."""
    if not partie_id or not mandataire_id:
        return None, "Le contact représenté et le mandataire sont requis."
    existing = get_partie(partie_id)
    if not existing:
        return None, "Contact introuvable."
    if not concurrency.matches(existing, guard):
        return None, concurrency.STALE_ETAG_ERROR
    return existing, None


def _save_mandataires(
    partie_id: str, existing: dict, entries: list[dict],
    *, named: Optional[str] = None,
) -> tuple[Optional[dict], list[str], int]:
    """Commit a rebuilt list, compare-and-set against the version read.

    Existing untouched entries whose stored notes would be altered by
    sanitization are refused rather than silently rewritten while editing
    another entry.
    """
    for entry in entries:
        mid = str(entry.get("id") or "").strip()
        if mid == named:
            continue
        stored = str(entry.get("notes") or "").strip()
        if sanitize(stored, max_length=MANDATAIRE_NOTES_MAX) != stored:
            return None, [
                "Les notes enregistrées d'une autre représentation "
                f"(mandataire {mid}) contiennent des chevrons (< >) ou "
                f"dépassent {MANDATAIRE_NOTES_MAX} caractères : les "
                "enregistrer de nouveau les modifierait. Corrigez d'abord "
                "ces notes. Rien n'a été enregistré."
            ], 0
    return _update_partie(
        partie_id, {"mandataires": entries}, concurrency.etag_of(existing)
    )


def add_partie_mandataire(
    partie_id: str,
    mandataire_id: str,
    *,
    kind: str,
    notes: str = "",
    expected_etag: Optional[str] = None,
) -> tuple[Optional[dict], list[str], dict]:
    """Add ONE representation to a contact — ``(doc, errors, report)``.

    The ``delete_folder`` deviation from ``(doc, errors)``: the caller must
    tell « added » apart from « already so ». Refused, each by name: an
    unknown contact or mandataire, the contact itself, a mandataire that is
    not an individual or not of the represented contact's role, an unknown
    *kind*, notes too long or altered by sanitation, and an entry already
    listed with a DIFFERENT kind or notes (the same one is a no-op success,
    ``report["changed"]`` False, nothing written). Compare-and-set against
    the version read here (after checking *expected_etag* when given).
    """
    partie_id = str(partie_id or "").strip()
    mandataire_id = str(mandataire_id or "").strip()
    report = _mandataire_report(partie_id, mandataire_id)
    existing, refusal = _resolve_pair(partie_id, mandataire_id, expected_etag)
    if refusal:
        return None, [refusal], report
    if mandataire_id == partie_id:
        return None, ["Un contact ne peut pas être son propre mandataire."], report
    if kind not in MANDATAIRE_KIND_LABELS:
        return None, ["Type de représentation invalide."], report
    clean_notes, refusal = _clean_mandataire_notes(notes)
    if refusal:
        return None, [refusal], report
    target = get_partie(mandataire_id)
    if not target:
        return None, ["Mandataire introuvable."], report
    if target.get("type") != "individual":
        return None, ["Un mandataire doit être une personne physique."], report
    if target.get("contact_role") != existing.get("contact_role"):
        return None, [
            "Un mandataire doit avoir le même rôle que le contact représenté."
        ], report

    entries = _mandataire_entries(existing)
    report.update({"kind": kind, "notes": clean_notes,
                   "mandataires_count": len(entries)})
    for entry in entries:
        if str(entry["id"]).strip() != mandataire_id:
            continue
        if (entry.get("kind") == kind
                and str(entry.get("notes") or "") == clean_notes):
            return existing, [], report
        return None, [MANDATAIRE_ALREADY_LISTED], report

    new_entry = {"id": mandataire_id, "kind": kind, "notes": clean_notes}
    saved, errors, _journaled = _save_mandataires(
        partie_id, existing, [dict(e) for e in entries] + [new_entry],
        named=mandataire_id)
    if errors:
        return None, errors, report
    report["changed"] = True
    report["mandataires_count"] = len(_mandataire_entries(saved))
    return saved, [], report


def update_partie_mandataire(
    partie_id: str,
    mandataire_id: str,
    *,
    kind: Optional[str] = None,
    notes: Optional[str] = None,
    expected_etag: Optional[str] = None,
) -> tuple[Optional[dict], list[str], dict]:
    """Correct ONE representation's kind and/or notes — ``(doc, errors,
    report)``. ``None`` leaves either alone; at least one is required. The
    entry must be listed. An unchanged request writes nothing."""
    partie_id = str(partie_id or "").strip()
    mandataire_id = str(mandataire_id or "").strip()
    report = _mandataire_report(partie_id, mandataire_id)
    if kind is None and notes is None:
        return None, [MANDATAIRE_NOTHING_TO_CHANGE], report
    existing, refusal = _resolve_pair(partie_id, mandataire_id, expected_etag)
    if refusal:
        return None, [refusal], report
    if kind is not None and kind not in MANDATAIRE_KIND_LABELS:
        return None, ["Type de représentation invalide."], report
    clean_notes = None
    if notes is not None:
        clean_notes, refusal = _clean_mandataire_notes(notes)
        if refusal:
            return None, [refusal], report

    entries = [dict(e) for e in _mandataire_entries(existing)]
    index = next((i for i, e in enumerate(entries)
                  if str(e["id"]).strip() == mandataire_id), None)
    if index is None:
        return None, [MANDATAIRE_NOT_LISTED], report
    entry = entries[index]
    new_kind = kind if kind is not None else str(entry.get("kind") or "")
    new_notes = (clean_notes if clean_notes is not None
                 else str(entry.get("notes") or ""))
    report.update({"kind": new_kind, "notes": new_notes,
                   "mandataires_count": len(entries)})
    if (new_kind == str(entry.get("kind") or "")
            and new_notes == str(entry.get("notes") or "")):
        return existing, [], report

    entries[index] = {**entry, "kind": new_kind, "notes": new_notes}
    saved, errors, _journaled = _save_mandataires(
        partie_id, existing, entries, named=mandataire_id)
    if errors:
        return None, errors, report
    report["changed"] = True
    return saved, [], report


def remove_partie_mandataire(
    partie_id: str,
    mandataire_id: str,
    *,
    expected_etag: Optional[str] = None,
) -> tuple[Optional[dict], list[str], dict]:
    """Detach ONE representation — the mandataire contact itself stays.

    ``(doc, errors, report)``; refused when the entry is not listed. The
    detach is journaled in ``audit_events`` (``mandataire``) after the
    commit — ``report["journaled"]`` says whether that row was written.
    """
    partie_id = str(partie_id or "").strip()
    mandataire_id = str(mandataire_id or "").strip()
    report = _mandataire_report(partie_id, mandataire_id)
    report["journaled"] = False
    existing, refusal = _resolve_pair(partie_id, mandataire_id, expected_etag)
    if refusal:
        return None, [refusal], report
    entries = [dict(e) for e in _mandataire_entries(existing)]
    kept = [e for e in entries if str(e["id"]).strip() != mandataire_id]
    if len(kept) == len(entries):
        return None, [MANDATAIRE_NOT_LISTED], report
    removed = next(e for e in entries if str(e["id"]).strip() == mandataire_id)
    report.update({"kind": str(removed.get("kind") or ""),
                   "mandataires_count": len(kept)})

    saved, errors, journaled = _save_mandataires(partie_id, existing, kept)
    if errors:
        return None, errors, report
    report["changed"] = True
    report["journaled"] = journaled > 0
    return saved, [], report


# Static non-reference refusals mapped to HTTP/CardDAV statuses (404 / 503 / 500).
PARTIE_NOT_FOUND = "Contact introuvable."
PARTIE_DELETE_CHECK_UNAVAILABLE = (
    "Impossible de vérifier les références de ce contact. "
    "Veuillez réessayer."
)
PARTIE_DELETE_FAILED = "Erreur lors de la suppression. Veuillez réessayer."
# 409 reference conflict: subcollection outlives a deleted parent in Firestore.
PARTIE_HOLDS_ID_PROOFS = (
    "Impossible de supprimer : ce contact détient des preuves d'identité. "
    "Supprimez-les d'abord dans la section Conformité de sa fiche."
)


class _DeleteRefused(Exception):
    """Transaction-local refusal carrying one of the static constants above."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def delete_partie(partie_id: str) -> tuple[bool, str]:
    """Delete a partie. Returns ``(success, error_message)``.

    Fails closed when dossier/mandataire/ID-proof checks cannot be read
    (returns :data:`PARTIE_DELETE_CHECK_UNAVAILABLE`, never ``PARTIE_NOT_FOUND``).
    Re-checks existence and ``pieces_identite`` inside the delete transaction
    and re-reads on commit error to settle uncertain deletes.
    """
    try:
        existing = get_partie_strict(partie_id)
    except Exception:
        log_unexpected("partie delete: read failed", partie_id=partie_id)
        return False, PARTIE_DELETE_CHECK_UNAVAILABLE
    if not existing:
        return False, PARTIE_NOT_FOUND

    # Fail closed on FK checks; local imports avoid circular import with piece_identite.
    from models import piece_identite
    from models.dossier import count_dossiers_for_partie_strict

    try:
        linked_count = count_dossiers_for_partie_strict(partie_id)
        referencing = _find_mandataire_references(partie_id)
        holds_proofs = piece_identite.has_proofs_strict(partie_id)
    except Exception as exc:
        logger.warning(
            "delete_partie: FK check failed for %s: %s",
            sanitize_log_value(partie_id), type(exc).__name__,
        )
        return False, PARTIE_DELETE_CHECK_UNAVAILABLE

    if linked_count > 0:
        return False, (
            f"Impossible de supprimer : ce contact est lié à {linked_count} "
            f"dossier{'s' if linked_count > 1 else ''}. "
            "Retirez-le d'abord de ces dossiers."
        )

    if referencing:
        names = _joined_names(referencing)
        return False, (
            f"Impossible de supprimer : ce contact est mandataire de {names}. "
            "Retirez d'abord cette représentation."
        )

    if holds_proofs:
        return False, PARTIE_HOLDS_ID_PROOFS

    ref = db.collection(COLLECTION).document(partie_id)
    staged: list[str] = []

    @firestore.transactional
    def _delete(transaction) -> None:
        staged.clear()
        try:
            exists = bool(ref.get(transaction=transaction).exists)
            holds = exists and piece_identite.has_proofs_strict(
                partie_id, transaction=transaction)
        except Exception:
            log_unexpected("partie delete: read failed",
                           partie_id=partie_id, check="transaction")
            raise _DeleteRefused(PARTIE_DELETE_CHECK_UNAVAILABLE)
        if not exists:
            raise _DeleteRefused(PARTIE_NOT_FOUND)
        if holds:
            raise _DeleteRefused(PARTIE_HOLDS_ID_PROOFS)
        transaction.delete(ref)
        staged.append(partie_id)

    try:
        _delete(db.transaction())
    except _DeleteRefused as refusal:
        return False, refusal.message
    except Exception:
        log_unexpected("partie delete failed", partie_id=partie_id)
        # A commit that raised may still have landed (its answer lost): the
        # contact's absence says so — then it WAS deleted, and the callers'
        # tombstone, CTag bump and trail row are owed. Only an attempt that
        # STAGED the delete can have landed.
        try:
            landed = bool(staged) and not ref.get().exists
        except Exception as exc:
            logger.warning(
                "delete_partie: outcome unreadable for %s: %s",
                sanitize_log_value(partie_id), type(exc).__name__,
            )
            return False, PARTIE_DELETE_FAILED
        if not landed:
            return False, PARTIE_DELETE_FAILED
    return True, ""


def update_kyc_status(
    partie_id: str,
    field: str,
    status: str,
    notes: Optional[str] = None,
    *,
    source: str,
    expected_etag: Optional[str] = None,
) -> tuple[Optional[dict], list[str]]:
    """Update identity_verified or conflict_check with auto-dated timestamp.

    *notes* is presence-gated (``None`` keeps stored notes; ``""`` clears them).
    *source* is required (``"juriste"`` or ``"mcp"``): MCP writes are stamped
    presumed, compare-and-set against the read version, and refused when the
    lawyer has already decided or confirmed the check.
    """
    if source not in kyc.VALID_SOURCES:
        raise ValueError(f"unknown KYC source: {source!r}")
    if field not in kyc.FIELDS:
        return None, ["Champ invalide."]
    if status not in kyc.STATUSES[field]:
        return None, ["Statut invalide."]
    if source == kyc.SOURCE_MCP:
        existing = get_partie(partie_id)
        if not existing:
            return None, ["Contact introuvable."]
        if kyc.is_decided(existing, field):
            return None, [kyc.LAWYER_ATTESTATION]
        # Pin CAS to the read etag so notes-only MCP writes cannot race a lawyer decision.
        if expected_etag is None:
            expected_etag = concurrency.etag_of(existing)

    update_data: dict = {field: status}
    if notes is not None:
        update_data[kyc.notes_key(field)] = sanitize(notes, max_length=2000)
    return update_partie(
        partie_id, update_data, expected_etag=expected_etag, kyc_source=source)


KYC_NOTHING_TO_CONFIRM = (
    "Rien à confirmer : cette vérification n'est pas une inscription de "
    "Claude en attente de confirmation."
)
KYC_CONFIRM_NEEDS_VERSION = (
    "La version de la fiche est requise pour confirmer : rechargez la page, "
    "puis confirmez de nouveau."
)
KYC_CONFIRM_APP_ONLY = (
    "Une vérification de conformité ne se confirme que dans l'application."
)


def confirm_kyc_status(
    partie_id: str,
    field: str,
    *,
    par: str,
    expected_etag: Optional[str] = None,
) -> tuple[Optional[dict], list[str]]:
    """Confirm a presumed KYC check as a lawyer attestation via CAS partial update.

    Rejects MCP writes, missing ``expected_etag``, and checks not in presumed
    state; updates only confirmation fields so legacy invalid fields never block.
    """
    if field not in kyc.FIELDS:
        return None, ["Champ invalide."]
    who = str(par or "").strip()
    if not who:
        raise ValueError("confirm_kyc_status needs the confirming party")
    if provenance.current_via() == "mcp":
        return None, [KYC_CONFIRM_APP_ONLY]
    if expected_etag is None:
        return None, [KYC_CONFIRM_NEEDS_VERSION]
    # Fail closed on read error; non-addressable IDs mean absence.
    if not is_addressable_id(partie_id):
        return None, [PARTIE_NOT_FOUND]
    try:
        existing = get_partie_strict(partie_id)
    except Exception as exc:
        log_unexpected("partie KYC confirmation: read failed", exc_info=False,
                       partie_id=sanitize_log_value(partie_id),
                       error_type=type(exc).__name__)
        return None, [concurrency.READ_UNAVAILABLE_ERROR]
    if not existing:
        return None, [PARTIE_NOT_FOUND]
    if not concurrency.matches(existing, expected_etag):
        return None, [concurrency.STALE_ETAG_ERROR]
    if not kyc.is_presumed(existing, field):
        return None, [KYC_NOTHING_TO_CONFIRM]

    now = datetime.now(timezone.utc)
    fields = {
        kyc.confirmed_at_key(field): now,
        kyc.confirmed_by_key(field): who[:100],
        **provenance.update_fields(now),
    }
    try:
        concurrency.commit_fields(
            db.collection(COLLECTION).document(partie_id), fields,
            expected_etag=expected_etag,
            read_etag=concurrency.etag_of(existing),
        )
    except concurrency.StaleWrite:
        return None, [concurrency.STALE_ETAG_ERROR]
    except concurrency.Vanished:
        return None, ["Contact introuvable."]
    except Exception:
        log_unexpected("partie KYC confirmation failed")
        return None, ["Erreur lors de la sauvegarde. Veuillez réessayer."]
    provenance.note_commit(COLLECTION, partie_id)
    return {**existing, **fields}, []


def partie_to_vcard(partie: dict) -> str:
    """Serialize a partie dict to a vCard 4.0 string (RFC 6350)."""
    card = vobject.vCard()

    card.add("version").value = "4.0"

    # Omit prefix from FN for individuals so phones sort by real name; DavX5 displays prefix from N.
    fn = display_name(partie)
    if partie.get("type") != "organization":
        fn = civilite.full_name(partie, honorific=False) or fn
    card.add("fn").value = fn

    # N (RFC 6350 §6.2.2): family; given; additional; prefix; suffix.
    n = card.add("n")
    n.value = vobject.vcard.Name(
        family=civilite.as_text(partie.get("last_name", "")),
        given=civilite.as_text(partie.get("first_name", "")),
        additional=civilite.as_text(partie.get("middle_name", "")),
        prefix=civilite.as_text(partie.get("prefix", "")),
        suffix=civilite.as_text(partie.get("suffix", "")),
    )

    org_value = (
        partie.get("organization_name", "")
        if partie.get("type") == "organization"
        else partie.get("organization", "")
    )
    if org_value:
        card.add("org").value = [org_value]

    # BDAY (RFC 6350 §6.2.5): individuals only; Android renders org BDAY as a birthday.
    naissance = partie.get("birth_date")
    if naissance and partie.get("type") != "organization":
        jour = _coerce_birth_date(naissance)
        if jour is not None:
            card.add("bday").value = jour.strftime("%Y%m%d")
    elif partie.get("birth_date_mmdd") and partie.get("type") != "organization":
        mmdd = _coerce_birth_date_mmdd(partie["birth_date_mmdd"])
        if mmdd is not None:
            card.add("bday").value = mmdd

    if partie.get("job_title"):
        card.add("title").value = partie["job_title"]

    if partie.get("email"):
        email_prop = card.add("email")
        email_prop.value = partie["email"]
        email_prop.type_param = "HOME"

    if partie.get("email_work"):
        email_prop = card.add("email")
        email_prop.value = partie["email_work"]
        email_prop.type_param = "WORK"

    for extra in partie.get("extra_emails") or []:
        if not isinstance(extra, dict):
            continue
        val = str(extra.get("value") or "").strip()
        if not val:
            continue
        email_prop = card.add("email")
        email_prop.value = val
        types = [str(t).strip().upper() for t in (extra.get("types") or []) if str(t).strip()]
        if types:
            email_prop.params["TYPE"] = types

    for field, tel_type in [
        ("phone_home", "HOME"),
        ("phone_cell", "CELL"),
        ("phone_work", "WORK"),
        ("fax", "FAX"),
    ]:
        if partie.get(field):
            tel = card.add("tel")
            tel.value = partie[field]
            tel.type_param = tel_type

    for extra in partie.get("extra_tels") or []:
        if not isinstance(extra, dict):
            continue
        val = str(extra.get("value") or "").strip()
        if not val:
            continue
        tel = card.add("tel")
        tel.value = val
        types = [str(t).strip().upper() for t in (extra.get("types") or []) if str(t).strip()]
        if types:
            tel.params["TYPE"] = types

    # Emit ADR only when street/unit/city/postal_code is set so default province/country never appears alone.
    home_parts = [
        partie.get("address_street", ""),
        partie.get("address_unit", ""),
        partie.get("address_city", ""),
        partie.get("address_postal_code", ""),
    ]
    if any(home_parts):
        adr = card.add("adr")
        adr.value = vobject.vcard.Address(
            street=partie.get("address_street", ""),
            city=partie.get("address_city", ""),
            region=partie.get("address_province", ""),
            code=partie.get("address_postal_code", ""),
            country=partie.get("address_country", ""),
            extended=partie.get("address_unit", ""),
        )
        adr.type_param = "HOME"

    work_parts = [
        partie.get("work_address_street", ""),
        partie.get("work_address_unit", ""),
        partie.get("work_address_city", ""),
        partie.get("work_address_postal_code", ""),
    ]
    if any(work_parts):
        adr = card.add("adr")
        adr.value = vobject.vcard.Address(
            street=partie.get("work_address_street", ""),
            city=partie.get("work_address_city", ""),
            region=partie.get("work_address_province", ""),
            code=partie.get("work_address_postal_code", ""),
            country=partie.get("work_address_country", ""),
            extended=partie.get("work_address_unit", ""),
        )
        adr.type_param = "WORK"

    # NOTE
    if partie.get("notes"):
        card.add("note").value = partie["notes"]

    # CATEGORIES (contact role label)
    role_label = ROLE_LABELS.get(partie.get("contact_role", ""), "Autre")
    card.add("categories").value = [role_label]

    # UID
    card.add("uid").value = partie.get("vcard_uid", "")

    # REV
    updated = partie.get("updated_at")
    if updated:
        if hasattr(updated, "strftime"):
            card.add("rev").value = updated.strftime("%Y%m%dT%H%M%SZ")

    # PRONOUNS (RFC 9554), and X-PRONOUN for the clients that predate it.
    if partie.get("pronouns"):
        card.add("pronouns").value = partie["pronouns"]
        card.add("x-pronoun").value = partie["pronouns"]

    # Serialize to string, then append vCard 4.0 properties that vobject
    # doesn't natively support.
    vcf = card.serialize()

    # Force VERSION:4.0 (vobject defaults to 3.0)
    vcf = vcf.replace("VERSION:3.0", "VERSION:4.0")

    # Append LANG, GENDER before the final END:VCARD
    extra_lines = []
    if partie.get("language"):
        extra_lines.append(f"LANG:{partie['language']}")
    if partie.get("gender"):
        extra_lines.append(f"GENDER:{partie['gender']}")

    if extra_lines:
        vcf = vcf.replace(
            "END:VCARD", "\r\n".join(extra_lines) + "\r\nEND:VCARD"
        )

    return vcf


def vcard_to_partie(vcard_str: str) -> dict:
    """Parse a vCard 4.0 string into a partie dict (for CardDAV PUT)."""
    card = vobject.readOne(vcard_str)
    data: dict = {}

    # N — every component is set when N is present (the phone sends the
    # whole name). A multi-valued component arrives as a list and is joined
    # with spaces, as DavX5 joins it; the title is canonicalized by the
    # model (_normalize). An RFC 9554 N (seven components) reads as five.
    if hasattr(card, "n"):
        n = card.n.value
        data["last_name"] = civilite.as_text(getattr(n, "family", ""))
        data["first_name"] = civilite.as_text(getattr(n, "given", ""))
        data["middle_name"] = civilite.as_text(getattr(n, "additional", ""))
        data["prefix"] = civilite.as_text(getattr(n, "prefix", ""))
        data["suffix"] = civilite.as_text(getattr(n, "suffix", ""))

    # ORG
    if hasattr(card, "org"):
        org_val = card.org.value
        if isinstance(org_val, list) and org_val:
            data["organization"] = org_val[0]

    # TITLE. A ROLE is ignored: « Fonction » left the schema.
    if hasattr(card, "title"):
        data["job_title"] = card.title.value

    # BDAY — la clé est OMISE quand la propriété est absente, jamais mise à
    # None : update_partie fusionne {**existing, **data}, donc une clé
    # présente-mais-vide EFFACE, tandis qu'une clé absente survit. Un client
    # CardDAV qui ne gère pas BDAY ne doit pas pouvoir supprimer la date au
    # premier PUT (même règle de non-effacement que CONFERENCE côté hearings).
    # « AAAAMMJJ » (vCard 4.0) comme « AAAA-MM-JJ » (3.0) sont acceptés ; une
    # date partielle (« --0317 », année inconnue) est ignorée.
    if hasattr(card, "bday"):
        brut = (card.bday.value or "").strip()
        compact = brut.replace("-", "")
        if len(compact) == 8 and compact.isdigit() and not brut.startswith("--"):
            jour = _coerce_birth_date(
                f"{compact[:4]}-{compact[4:6]}-{compact[6:8]}"
            )
            if jour is not None:
                data["birth_date"] = jour
                data["birth_date_mmdd"] = ""
        else:
            mmdd = _coerce_birth_date_mmdd(brut)
            if mmdd is not None:
                data["birth_date_mmdd"] = mmdd

    # Determine type (organization if no last_name but has org)
    if not data.get("last_name") and data.get("organization"):
        data["type"] = "organization"
        data["organization_name"] = data.pop("organization", "")
    else:
        data["type"] = "individual"

    # EMAIL — preserve secondary entries of the same bucket cleanly on round-trip
    if hasattr(card, "email_list"):
        email_seen = {"email": False, "email_work": False}
        extra_emails: list[dict] = []
        for em in card.email_list:
            val = (em.value or "").strip()
            if not val:
                continue
            types = _extract_vcard_types(em)
            bucket = "email_work" if "WORK" in types else "email"
            if not email_seen[bucket]:
                data[bucket] = val
                email_seen[bucket] = True
            else:
                extra_emails.append({
                    "value": val,
                    "types": types or (["WORK"] if bucket == "email_work" else ["HOME"]),
                })
        if not email_seen["email"]:
            data["email"] = ""
        if not email_seen["email_work"]:
            data["email_work"] = ""
        data["extra_emails"] = extra_emails

    # TEL — preserve secondary entries of the same bucket cleanly on round-trip
    if hasattr(card, "tel_list"):
        tel_seen = {
            "fax": False,
            "phone_cell": False,
            "phone_work": False,
            "phone_home": False,
        }
        extra_tels: list[dict] = []
        for tel in card.tel_list:
            raw_tel = (tel.value or "").strip()
            if not raw_tel:
                continue
            types = _extract_vcard_types(tel)
            if "FAX" in types:
                field, default_type = "fax", "FAX"
            elif "CELL" in types:
                field, default_type = "phone_cell", "CELL"
            elif "WORK" in types:
                field, default_type = "phone_work", "WORK"
            else:
                field, default_type = "phone_home", "HOME"
            normalized = normalize_phone(raw_tel)
            val = normalized if normalized else raw_tel
            if not tel_seen[field]:
                data[field] = val
                tel_seen[field] = True
            else:
                extra_tels.append({
                    "value": val,
                    "types": types or [default_type],
                })
        for field, seen in tel_seen.items():
            if not seen:
                data[field] = ""
        data["extra_tels"] = extra_tels

    # ADR
    if hasattr(card, "adr_list"):
        for adr in card.adr_list:
            atype = getattr(adr, "type_param", "")
            if isinstance(atype, str):
                atype = atype.upper()
            elif isinstance(atype, list):
                atype = ",".join(a.upper() for a in atype)
            else:
                atype = ""
            addr = adr.value
            if "WORK" in atype:
                data["work_address_street"] = getattr(addr, "street", "")
                data["work_address_unit"] = getattr(addr, "extended", "")
                data["work_address_city"] = getattr(addr, "city", "")
                data["work_address_province"] = getattr(addr, "region", "")
                data["work_address_postal_code"] = getattr(addr, "code", "")
                data["work_address_country"] = getattr(addr, "country", "")
            else:
                data["address_street"] = getattr(addr, "street", "")
                data["address_unit"] = getattr(addr, "extended", "")
                data["address_city"] = getattr(addr, "city", "")
                data["address_province"] = getattr(addr, "region", "")
                data["address_postal_code"] = getattr(addr, "code", "")
                data["address_country"] = getattr(addr, "country", "")

    # NOTE
    if hasattr(card, "note"):
        data["notes"] = card.note.value

    # CATEGORIES → contact_role
    if hasattr(card, "categories"):
        cat_val = card.categories.value
        if isinstance(cat_val, list) and cat_val:
            label = cat_val[0]
        else:
            label = str(cat_val)
        # Reverse-lookup from label to key, the pre-rename labels included
        # (« Partie adverse », « Avocat(e) adverse »), so vCards synced
        # before the rename round-trip back to their role instead of
        # silently degrading to « autre » (utils/contact_roles.py).
        data["contact_role"] = contact_roles.role_for_vcard_label(label)

    # UID
    if hasattr(card, "uid"):
        data["vcard_uid"] = card.uid.value

    # PRONOUNS (RFC 9554) wins over the older X-PRONOUN; vobject parses
    # both with their parameters and unfolded. Neither present: no key.
    for prop in ("pronouns", "x-pronoun"):
        lines = card.contents.get(prop) or []
        if lines:
            data["pronouns"] = str(lines[0].value or "").strip()
            break

    # Unfold RFC 6350 folded lines before parsing LANG, GENDER (not natively
    # handled by vobject; RFC 6350 §3.2 removes CRLF/LF + single space or tab).
    unfolded = re.sub(r"\r?\n[ \t]", "", vcard_str)
    lang_seen = False
    gender_seen = False
    for line in unfolded.splitlines():
        if ":" not in line:
            continue
        prop_part, val_part = line.split(":", 1)
        prop_name = prop_part.split(";", 1)[0].strip().upper()
        if "." in prop_name:
            prop_name = prop_name.rsplit(".", 1)[-1]
        if prop_name == "LANG" and not lang_seen:
            raw_lang = val_part.strip()
            if raw_lang:
                data["language"] = raw_lang
                lang_seen = True
        elif prop_name == "GENDER" and not gender_seen:
            raw_gender = val_part.split(";", 1)[0].strip().upper()
            if raw_gender and raw_gender in VALID_GENDERS:
                data["gender"] = raw_gender
                gender_seen = True

    return data
