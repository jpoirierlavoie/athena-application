"""Document templates ("gabarits") — Firestore + Storage persistence.

Not DAV-exposed (no UID/CTag). Template files live in Firebase Storage (not
``documents`` records); generated outputs are saved via
``models/document.upload_document``. Placeholder extraction runs on upload and
file replacement via ``utils/docx_fill`` and ``utils/template_fields``.

Core invariants:
* **Metadata whitelist:** updates read only ``_METADATA_KEYS`` and refuse (rather
  than strip) inputs that ``security.sanitize`` would alter.
* **Write-once versioning:** replacements upload create-only
  (``if_generation_match=0``) to ``v{N}`` paths alongside append-only
  ``doc_templates/{id}/versions/{N}`` entries (Rule 7 exception: no ``etag``)
  with identical-SHA-256 no-ops and restore-as-new-version semantics.
* **Explicit « actif » designation:** each special kind has at most one
  lawyer-designated template (``active_for`` via :func:`set_active_template` /
  :func:`clear_active_template`, web only); :func:`get_active_template` fails
  closed (:class:`TemplateReadError`) with no recency fallback.
* **Indexes:** keyed reads + single-field auto-indexes only (no composite index).
"""

import hashlib
import hmac
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Iterable, NamedTuple, Optional

from google.api_core.exceptions import PreconditionFailed
from firebase_admin import storage
from google.cloud import firestore
from google.cloud.exceptions import NotFound
from google.cloud.firestore_v1.base_query import FieldFilter
from werkzeug.utils import secure_filename

from models import concurrency, db, provenance
from models.document import build_attachment_disposition, sign_blob_url
from models.record_ids import is_addressable_id
from security import sanitize
from utils import storage_identity
from utils.docx_fill import validate_template
from utils.logging_setup import log_unexpected, sanitize_log_value
from utils.template_fields import classify_placeholders

logger = logging.getLogger(__name__)

COLLECTION = "doc_templates"
VERSIONS = "versions"
EN_VERSIONS = "en_versions"
VALID_LANGS = ("fr", "en")

# Narrow taxonomy distinct from models/document.VALID_CATEGORIES (do not merge).
VALID_CATEGORIES = ("procédure", "correspondance", "autre")
CATEGORY_LABELS = {
    "procédure": "Procédure",
    "correspondance": "Correspondance",
    "autre": "Autre",
}

# Discriminator separating ordinary gabarits from purpose-bound templates
# (invoice notes, note prints, credit notes via ``services/note_credit``,
# interest notices) — kept separate from `category` so user categories stay
# free. Special kinds use only the lawyer-designated active template.
#
# ``modele``: static contract model downloaded and adapted manually; never
# filled or designated active.
MODELE_KIND = "modele"
VALID_KINDS = ("gabarit", "note_honoraires", "note_credit", "avis_interets", "note", MODELE_KIND)
KIND_LABELS = {
    "gabarit": "Gabarit",
    "note_honoraires": "Note d'honoraires (facture)",
    "note_credit": "Note de crédit (radiation)",
    "avis_interets": "Avis d'intérêts",
    "note": "Note (impression)",
    MODELE_KIND: "Modèle (sans champs)",
}
# Every kind but « modele »: what the Gabarits tab and the generation popup
# list — one source, derived, so a future kind lands on the Gabarits side.
GABARIT_LIST_KINDS = tuple(k for k in VALID_KINDS if k != MODELE_KIND)


def is_modele(template: Optional[dict]) -> bool:
    """A contract model (kind « modele »): listed under Modèles, never
    filled. A legacy record with no ``kind`` is a gabarit."""
    return (template or {}).get("kind") == MODELE_KIND
# The kinds that carry an « actif » designation — exactly one template each.
SPECIAL_KINDS = ("note_honoraires", "note_credit", "avis_interets", "note")
# The short name the refusals give each special kind.
ACTIVE_KIND_NAMES = {
    "note_honoraires": "Note d'honoraires",
    "note_credit": "Note de crédit",
    "avis_interets": "Avis d'intérêts",
    "note": "Note (impression)",
}


def _quoted_names_fr(names) -> str:
    """« A », « B » et « C » — the French enumeration of quoted names."""
    quoted = [f"« {name} »" for name in names]
    if len(quoted) < 2:
        return "".join(quoted)
    return f"{', '.join(quoted[:-1])} et {quoted[-1]}"

# The designation fields. Deliberately NOT in _default_doc: absent means
# « never designated », and only set_active_template writes them (and
# clear_active_template removes them).
ACTIVE_FIELDS = ("active_for", "active_designated_at", "active_designated_by")

# The only metadata a caller can set — on create and on update alike.
_METADATA_KEYS = ("name", "description", "category", "kind")
NAME_MAX = 120
DESCRIPTION_MAX = 2000
_FIELD_LABELS = {
    "name": "Le nom du gabarit",
    "description": "La description",
    "category": "La catégorie",
    "kind": "Le type de gabarit",
}
_TEXT_LIMITS = {"name": NAME_MAX, "description": DESCRIPTION_MAX}

# An orphan version object — a replacement whose bytes reached Storage but
# whose transaction never committed, and whose rollback failed too — can
# only be told from a replacement in flight by its AGE: every request is
# SIGKILLed by gunicorn at 60 s, so an unreferenced object older than this
# belongs to no live request.
_ORPHAN_MIN_AGE = timedelta(minutes=5)

# A replacement file is written under the uid segment of the STORED path;
# when that path cannot name the owner, the replacement is refused (see
# update_template) rather than written under a fallback prefix.
TEMPLATE_PATH_INVALID_MESSAGE = (
    "Le fichier de ce gabarit est rangé à un emplacement qui ne désigne pas "
    "le propriétaire du cabinet : il ne peut pas être remplacé. Rien n'a été "
    "modifié. Téléversez le nouveau fichier comme un nouveau gabarit."
)
MAX_TEMPLATE_SIZE = 10 * 1024 * 1024  # compressed .docx cap (also in docx_fill)
DOCX_MIME = (
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
)

_SPLIT_RUN_WARNING = (
    "Le champ «{name}» semble fragmenté par Word et ne sera pas rempli. "
    "Retapez le champ d'un seul trait dans Word, sans pause ni correction "
    "automatique, puis téléversez le fichier à nouveau."
)

TEXT_CHEVRONS_ERROR = (
    "{label} : un passage entre chevrons serait retiré à l'enregistrement "
    "— retirez les chevrons."
)
NOT_FOUND_ERROR = "Gabarit introuvable."
READ_ERROR = (
    "Le gabarit n'a pas pu être lu — lecture impossible. Rien n'a été "
    "modifié : réessayez dans un instant."
)
SAVE_ERROR = "Erreur lors de la sauvegarde. Veuillez réessayer."
UPLOAD_ERROR = "Erreur lors du téléversement. Veuillez réessayer."
ACTIVE_KIND_CHANGE_ERROR = (
    "Ce gabarit est le gabarit actif des « {kind} » : son type ne peut pas "
    "changer. Désignez d'abord un autre gabarit actif pour ce type, puis "
    "modifiez celui-ci."
)
# Derived from the special kinds (« one source per list »): a kind added
# there is named here too.
NOT_SPECIAL_ERROR = (
    "Seuls les gabarits "
    + _quoted_names_fr(ACTIVE_KIND_NAMES[kind] for kind in SPECIAL_KINDS)
    + " se désignent comme gabarit actif."
)
VERSION_IN_PROGRESS_ERROR = (
    "Une autre version de ce gabarit est en cours d'enregistrement. Rien n'a "
    "été modifié : réessayez dans quelques minutes."
)
VERSION_NOT_FOUND_ERROR = "Cette version du gabarit n'existe pas."
VERSION_IS_CURRENT_ERROR = (
    "Cette version est déjà la version en vigueur du gabarit."
)
VERSION_FILE_MISSING_ERROR = (
    "Le fichier de cette version est introuvable : elle ne peut pas être "
    "rétablie."
)
VERSION_INTEGRITY_ERROR = (
    "Le fichier de cette version ne correspond plus à l'empreinte enregistrée "
    "lors de son installation : rétablissement refusé. Rien n'a été modifié."
)
INVALID_TEMPLATE_ID_ERROR = "Identifiant de gabarit invalide."
SOURCE_DOSSIER_INVALID_ERROR = "Identifiant de dossier source invalide."
# Refusal messages for source-dossier residue checks on rename (template names
# leak into generated client document filenames; web message stays dossier-neutral).
NAME_RESIDUE_ERROR = (
    "Le nom reprend un identifiant du dossier source de ce gabarit : il "
    "s'imprimerait dans le nom de chaque document tiré de ce gabarit, pour "
    "tout client. Choisissez un nom neutre."
)
NAME_CHECK_UNAVAILABLE_ERROR = (
    "Le nom n'a pas pu être contrôlé contre le dossier source de ce gabarit "
    "(lecture impossible) : rien n'a été modifié — réessayez dans un "
    "instant."
)
TEMPLATE_ID_CONFLICT_ERROR = (
    "Un autre gabarit porte déjà cet identifiant : rien n'a été créé."
)


class TemplateReadError(RuntimeError):
    """The templates could not be read — distinct from « none designated »."""


class _Refused(Exception):
    """Raised inside a transactional body: nothing is written, the French
    errors travel back to the caller (the real ``transactional`` decorator
    rolls back on any exception)."""

    def __init__(self, errors: list[str]):
        super().__init__("refused")
        self.errors = list(errors)


class _NewFile(NamedTuple):
    """A replacement file, validated and extracted, not yet stored."""

    data: bytes
    safe_filename: str
    original_filename: str
    sha256: str
    extraction: dict
    user_segment: str
    base_version: int
    # Source dossier of the uploaded file ("" = none recorded), stored on the
    # write-once version entry for later rename residue checks.
    source_dossier_id: str = ""


def _default_doc() -> dict:
    return {
        "id": "",
        "name": "",
        "description": "",
        "category": "autre",
        "kind": "gabarit",
        "filename": "",
        "original_filename": "",
        "file_size": 0,
        "storage_path": "",
        "sha256": "",
        "version": 1,
        "placeholders": [],
        "auto_fields": [],
        "manual_fields": [],
        "passthrough_fields": [],
        "slots_required": [],
        "validation_warnings": [],
        # Dossier the initial file came from (immutable at create; checked on rename).
        "source_dossier_id": "",
        "created_at": None,
        "updated_at": None,
        "etag": "",
    }


def is_active(template: Optional[dict]) -> bool:
    """True when *template* is the designated template of its own kind."""
    template = template or {}
    kind = template.get("kind") or "gabarit"
    return kind in SPECIAL_KINDS and template.get("active_for") == kind


def has_en(template: Optional[dict]) -> bool:
    """True when *template* carries an uploaded English ``.docx`` stream."""
    return bool((template or {}).get("en_storage_path"))


def active_template_has_en(kind: str) -> bool:
    """Fail-open display helper: whether the designated active template has an EN stream."""
    try:
        tpl = get_active_template(kind)
    except TemplateReadError:
        return False
    return has_en(tpl)


def template_version_for(template: Optional[dict], lang: str = "fr") -> int:
    """Active version number of *template* for *lang* (``fr`` or ``en``)."""
    t = template or {}
    if lang == "en":
        return int(t.get("en_version") or 1)
    return int(t.get("version") or 1)


def template_placeholders_for(template: Optional[dict], lang: str = "fr") -> list[str]:
    """Placeholder list of *template* for *lang* (``fr`` or ``en``)."""
    t = template or {}
    key = "en_placeholders" if lang == "en" else "placeholders"
    return [p for p in (t.get(key) or []) if isinstance(p, str)]


def template_warnings_for(template: Optional[dict], lang: str = "fr") -> list[str]:
    """Validation warnings of *template* for *lang* (``fr`` or ``en``)."""
    t = template or {}
    key = "en_validation_warnings" if lang == "en" else "validation_warnings"
    return [w for w in (t.get(key) or []) if isinstance(w, str)]


def template_filename_for(template: Optional[dict], lang: str = "fr") -> str:
    """Stored safe filename of *template* for *lang*."""
    t = template or {}
    if lang == "en":
        return str(t.get("en_filename") or t.get("filename") or "template.docx")
    return str(t.get("filename") or "gabarit.docx")


def _metadata_input(data: dict) -> tuple[dict, list[str]]:
    """The whitelisted keys of *data*, typed; every other key is IGNORED.

    Only SHAPE is checked here; the content rules live in
    :func:`_metadata_value_errors`, so an edit holds them to the values it
    actually CHANGES (a legacy value posted back untouched is not a new
    write, and must not block the save of another field).
    """
    out: dict = {}
    errors: list[str] = []
    for key in _METADATA_KEYS:
        if key not in data:
            continue
        value = data[key]
        if value is None:
            out[key] = ""
        elif isinstance(value, str):
            out[key] = value
        else:
            errors.append(f"{_FIELD_LABELS[key]} : un texte est attendu.")
    return out, errors


def _text_errors(label: str, value: str, limit: int) -> list[str]:
    """Refuse what ``security.sanitize`` would alter — never alter it."""
    if len(value) > limit:
        return [f"{label} : {limit} caractères au plus."]
    if sanitize(value, max_length=limit) != value:
        return [TEXT_CHEVRONS_ERROR.format(label=label)]
    return []


def _metadata_value_errors(fields: dict) -> list[str]:
    errors: list[str] = []
    for key, value in fields.items():
        if key in _TEXT_LIMITS:
            errors += _text_errors(_FIELD_LABELS[key], value, _TEXT_LIMITS[key])
        elif key == "category" and value not in VALID_CATEGORIES:
            errors.append("Catégorie invalide.")
        elif key == "kind" and value not in VALID_KINDS:
            errors.append("Type de gabarit invalide.")
    return errors


def _validate(data: dict) -> list[str]:
    """Whole-record rules (the per-value ones are above)."""
    errors: list[str] = []
    if not (data.get("name") or "").strip():
        errors.append("Le nom du gabarit est requis.")
    if (data.get("category") or "") not in VALID_CATEGORIES:
        errors.append("Catégorie invalide.")
    if (data.get("kind") or "gabarit") not in VALID_KINDS:
        errors.append("Type de gabarit invalide.")
    return errors


def _changed_metadata(existing: dict, proposed: dict) -> dict:
    defaults = _default_doc()
    return {
        key: value for key, value in proposed.items()
        if existing.get(key, defaults.get(key)) != value
    }


def _clean_source_dossier_id(value: object) -> tuple[str, list[str]]:
    """A source dossier id as it will be STORED — ``""`` or an id that
    names one document (no slash, bounded). Refused rather than altered."""
    if value is None or value == "":
        return "", []
    if not isinstance(value, str):
        return "", [SOURCE_DOSSIER_INVALID_ERROR]
    text = value.strip()
    if not text or len(text) > 128 or "/" in text or text != value:
        return "", [SOURCE_DOSSIER_INVALID_ERROR]
    return text, []


def _validate_file(filename: str, file_size: int) -> list[str]:
    errors: list[str] = []
    ext = ""
    if "." in filename:
        ext = "." + filename.rsplit(".", 1)[1].lower()
    if ext != ".docx":
        errors.append("Seuls les fichiers .docx sont acceptés comme gabarits.")
    if file_size > MAX_TEMPLATE_SIZE:
        errors.append("Le fichier dépasse la taille maximale de 10 Mo.")
    if file_size == 0:
        errors.append("Le fichier est vide.")
    return errors


def _safe_filename(filename: str) -> str:
    printable = "".join(ch for ch in filename if ch.isprintable())
    safe = secure_filename(printable)
    if len(safe) > 200:
        safe = safe[: 200 - len(".docx")] + ".docx"
    if not safe or not safe.lower().endswith(".docx"):
        safe = "gabarit.docx"
    return safe


def _extraction_fields(docx_bytes: bytes) -> tuple[Optional[dict], list[str]]:
    """Validate the archive and build the extracted-inventory fields.

    Returns ``(fields, errors)`` — structural errors refuse the upload;
    split-run suspects become warnings and the upload proceeds.
    """
    validation = validate_template(docx_bytes)
    if validation.errors:
        return None, validation.errors

    classification = classify_placeholders(validation.placeholders)
    manual_set = set(classification.manual)
    passthrough_set = set(classification.passthrough)
    fields = {
        "placeholders": validation.placeholders,
        "auto_fields": [
            n for n in validation.placeholders if n in classification.auto
        ],
        "manual_fields": [
            n for n in validation.placeholders if n in manual_set
        ],
        # Left verbatim in the output for the user to complete in Word
        # (former ALL-CAPS blocks, civilité, salutations, unknown names).
        "passthrough_fields": [
            n for n in validation.placeholders if n in passthrough_set
        ],
        "slots_required": sorted(classification.slots_required),
        "validation_warnings": [
            _SPLIT_RUN_WARNING.format(name=n)
            for n in validation.split_run_suspects
        ],
    }
    return fields, []


_INVENTORY_KEYS = (
    "placeholders", "auto_fields", "manual_fields", "passthrough_fields",
    "slots_required", "validation_warnings",
)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# Storage


def _template_object_path(
    uid: object,
    template_id: str,
    version: int,
    safe_filename: str,
    lang: str = "fr",
) -> str:
    """Build the immutable ``v{N}`` template object path under validated ``require_uid``.

    English streams sit under ``en/`` before the filename so FR/EN objects stay disjoint.
    """
    uid = storage_identity.require_uid(uid)
    leaf = f"en/{safe_filename}" if lang == "en" else safe_filename
    return f"users/{uid}/templates/{template_id}/v{int(version)}/{leaf}"


def _stored_owner_segment(storage_path: str) -> str:
    """The uid segment of a stored template path, validated — or raise.

    The owner is fixed at creation: a replacement lives under the SAME
    prefix as the file it replaces. A path without the
    ``users/{uid}/templates/…`` layout, or whose segment is not a usable
    uid, raises: the old code fell back to ``"unknown"`` and wrote the new
    file under ``users/unknown/``, where it resolved and nothing ever
    looked wrong.
    """
    parts = (storage_path or "").split("/")
    if len(parts) < 5 or parts[0] != "users" or parts[2] != "templates":
        raise storage_identity.InvalidStorageUid()
    return storage_identity.require_uid(parts[1])


def _upload_create_only(storage_path: str, data: bytes) -> Optional[int]:
    """Create the object at *storage_path*; return its generation.

    ``if_generation_match=0``: the service refuses (412) when ANY object is
    already there, so two replacements racing on one version path can
    never overwrite each other's bytes. Raises ``PreconditionFailed`` on
    that refusal, anything else on a store failure.
    """
    blob = storage.bucket().blob(storage_path)
    blob.upload_from_string(
        data, content_type=DOCX_MIME, if_generation_match=0
    )
    return blob.generation


def _referenced(template_id: str, storage_path: str) -> Optional[bool]:
    """Does a committed record name *storage_path*? ``None`` = unreadable."""
    ref = db.collection(COLLECTION).document(template_id)
    try:
        snap = ref.get()
        if snap.exists:
            doc = snap.to_dict() or {}
            if doc.get("storage_path") == storage_path or doc.get("en_storage_path") == storage_path:
                return True
        for col_name in (VERSIONS, EN_VERSIONS):
            hits = list(
                ref.collection(col_name)
                .where(filter=FieldFilter("storage_path", "==", storage_path))
                .limit(1)
                .stream()
            )
            if hits:
                return True
        return False
    except Exception as exc:
        # Unreadable returns None so callers retain the object. Log exception
        # class only (store error text may carry the path/filename).
        log_unexpected("template reference check unreadable", exc_info=False,
                       template_id=template_id, error_type=type(exc).__name__)
        return None


def _delete_own_object_unreferenced(
    template_id: str, storage_path: str, generation: Optional[int]
) -> None:
    """Roll back THIS call's object — unless a committed record names it.

    The generation guard proves the object is the one this call wrote; the
    reference check proves nobody depends on it (this call's own commit
    may have landed while its answer was lost). An unreadable record keeps
    the object: an orphan costs storage, a version without bytes costs a
    template.
    """
    if generation is None:
        return
    referenced = _referenced(template_id, storage_path)
    if referenced is not False:
        return
    try:
        storage.bucket().blob(storage_path).delete(
            if_generation_match=generation
        )
    except (NotFound, PreconditionFailed):
        # Gone already, or no longer this call's generation: either way
        # there is nothing of ours left to delete.
        pass
    except Exception:
        log_unexpected("template version rollback failed",
                       template_id=template_id)


def _clear_stale_orphan(template_id: str, storage_path: str) -> bool:
    """Delete an OLD, unreferenced object at *storage_path*; True if done.

    Called when a create-only upload met an existing object. Only an object
    older than :data:`_ORPHAN_MIN_AGE` that no committed record names is an
    orphan (a failed replacement whose rollback failed too); anything
    younger may be a replacement in flight, and is left alone.
    """
    blob = storage.bucket().blob(storage_path)
    try:
        blob.reload()
    except NotFound:
        return True  # gone meanwhile — the next attempt can create it
    except Exception as exc:
        # The class only, no traceback: google-api-core puts the request URL
        # — the object path, the template's file name — in the error text.
        log_unexpected("template orphan check failed", exc_info=False,
                       template_id=template_id, error_type=type(exc).__name__)
        return False
    created = getattr(blob, "time_created", None)
    if not isinstance(created, datetime):
        return False
    if datetime.now(timezone.utc) - created < _ORPHAN_MIN_AGE:
        return False
    if _referenced(template_id, storage_path) is not False:
        return False
    try:
        blob.delete(if_generation_match=blob.generation)
    except NotFound:
        pass  # deleted meanwhile — the path is free, which is what was wanted
    except Exception as exc:
        log_unexpected("template orphan delete failed", exc_info=False,
                       template_id=template_id, error_type=type(exc).__name__)
        return False
    return True


def _store_version_bytes(
    template_id: str, storage_path: str, data: bytes
) -> tuple[Optional[int], list[str]]:
    """Upload a new version's bytes (create-only); ``(generation, errors)``."""
    for attempt in (1, 2):
        try:
            return _upload_create_only(storage_path, data), []
        except PreconditionFailed:
            if attempt == 2 or not _clear_stale_orphan(template_id, storage_path):
                return None, [VERSION_IN_PROGRESS_ERROR]
        except Exception:
            log_unexpected("template upload failed", template_id=template_id)
            return None, [UPLOAD_ERROR]
    return None, [UPLOAD_ERROR]  # pragma: no cover — the loop always returns


def _versions_ref(template_id: str):
    return db.collection(COLLECTION).document(template_id).collection(VERSIONS)


def _en_versions_ref(template_id: str):
    return db.collection(COLLECTION).document(template_id).collection(EN_VERSIONS)


def _en_extraction_meta(extraction: dict) -> dict:
    return {
        "en_placeholders": list(extraction.get("placeholders") or []),
        "en_auto_fields": list(extraction.get("auto_fields") or []),
        "en_manual_fields": list(extraction.get("manual_fields") or []),
        "en_passthrough_fields": list(extraction.get("passthrough_fields") or []),
        "en_slots_required": list(extraction.get("slots_required") or []),
        "en_validation_warnings": list(extraction.get("validation_warnings") or []),
    }


def _version_entry(
    version: int,
    *,
    filename: str,
    original_filename: str,
    file_size: int,
    storage_path: str,
    sha256: str,
    inventory: dict,
    now: datetime,
    restored_from: Optional[int] = None,
    restored_by: str = "",
    source_dossier_id: str = "",
) -> dict:
    """A version's write-once record — no etag, never updated.

    ``source_dossier_id`` records the source dossier checked by
    :func:`template_source_dossier_ids` on rename.
    """
    entry = {
        "version": int(version),
        "filename": filename,
        "original_filename": original_filename,
        "file_size": int(file_size),
        "storage_path": storage_path,
        "sha256": sha256,
        "created_at": now,
        "created_via": provenance.current_via(),
        "restored_from": restored_from,
        "restored_by": sanitize(str(restored_by or ""), max_length=200),
        "source_dossier_id": source_dossier_id,
    }
    for key in _INVENTORY_KEYS:
        entry[key] = list(inventory.get(key) or [])
    return entry


def _backfilled_entry(current: dict, now: datetime) -> dict:
    """Backfill version entry for a legacy template lacking a versions record."""
    version = int(current.get("version") or 1)
    first = version == 1
    entry = {
        "version": version,
        "filename": current.get("filename", ""),
        "original_filename": current.get("original_filename", ""),
        "file_size": int(current.get("file_size") or 0),
        "storage_path": current.get("storage_path", ""),
        "sha256": current.get("sha256", "") or "",
        "created_at": current.get("created_at") if first else None,
        "created_via": (current.get("created_via", "") or "") if first else "",
        "restored_from": None,
        "restored_by": "",
        # A version-1 backfill knows its source (the template's creation);
        # a later one does not.
        "source_dossier_id": (
            str(current.get("source_dossier_id") or "") if first else ""),
        "backfilled": True,
        "recorded_at": now,
    }
    for key in _INVENTORY_KEYS:
        entry[key] = list(current.get(key) or [])
    return entry


def _reserved_answer(ref, digest: str) -> Optional[tuple[Optional[dict], list[str]]]:
    """What a creation under a RESERVED id answers when that id is taken.

    ``None`` — nothing is stored under the id yet, the creation proceeds.
    The stored template when its file IS these bytes (the same SHA-256):
    a retried creation — the upload ticket's reclaim, a lost answer —
    lands on ONE template, never two, and its commit is noted (the record
    exists, so a failure after it must read as committed). Another file
    under the id refuses. An unreadable record refuses too (fail closed:
    « unreadable » is never « free »).
    """
    try:
        snap = ref.get()
        stored = snap.to_dict() if snap.exists else None
    except Exception:
        log_unexpected("template reserved-id read failed", template_id=ref.id)
        return None, [READ_ERROR]
    if stored is None:
        return None
    if not isinstance(stored, dict):
        return None, [READ_ERROR]
    recorded = stored.get("sha256") or ""
    if recorded and hmac.compare_digest(recorded, digest):
        provenance.note_commit(COLLECTION, ref.id)
        return stored, []
    return None, [TEMPLATE_ID_CONFLICT_ERROR]


def create_template(
    file_stream,
    filename: str,
    file_size: int,
    metadata: dict,
    user_id: str,
    *,
    template_id: Optional[str] = None,
    source_dossier_id: str = "",
    en_file_stream=None,
    en_filename: str = "",
    en_file_size: int = 0,
) -> tuple[Optional[dict], list[str]]:
    """Validate, extract placeholders, upload to Storage, and persist the doc.

    Metadata passes through the whitelist; special-kind templates never start
    active. ``template_id`` reserves a deterministic UUIDv4 (used by MCP upload
    tickets so crash/reclaim retries return the same template via
    :func:`_reserved_answer`). ``source_dossier_id`` records the source dossier
    at create and in ``versions/1`` for later rename residue checks.
    """
    # The uid FIRST — before the stream is read: a template must never be
    # written under a prefix that is not the owner's (users/unknown/…).
    try:
        user_id = storage_identity.require_uid(user_id)
    except storage_identity.StorageIdentityUnavailable as exc:
        return None, [storage_identity.public_message(exc)]
    reserved = template_id is not None
    if reserved:
        from models.document import is_canonical_uuid4

        if not is_canonical_uuid4(template_id):
            return None, [INVALID_TEMPLATE_ID_ERROR]
    source_dossier_id, errors = _clean_source_dossier_id(source_dossier_id)
    if errors:
        return None, errors
    fields, errors = _metadata_input(metadata or {})
    if not errors:
        errors = _metadata_value_errors(fields)
    if errors:
        return None, errors
    merged = {**_default_doc(), **fields,
              "source_dossier_id": source_dossier_id}
    meta_errors = _validate(merged)
    if meta_errors:
        return None, meta_errors

    file_errors = _validate_file(filename, file_size)
    if file_errors:
        return None, file_errors

    try:
        docx_bytes = file_stream.read()
    except Exception as exc:
        logger.warning("create_template: stream read failed: %s", type(exc).__name__)
        return None, ["Le fichier n'a pas pu être lu. Veuillez réessayer."]

    extraction, errors = _extraction_fields(docx_bytes)
    if errors:
        return None, errors

    en_bytes: Optional[bytes] = None
    en_extraction: Optional[dict] = None
    if en_file_stream is not None and en_filename:
        en_errors = _validate_file(en_filename, en_file_size or 0)
        if en_errors:
            return None, [f"Version anglaise : {e}" for e in en_errors]
        try:
            en_bytes = en_file_stream.read()
        except Exception as exc:
            logger.warning("create_template (en): stream read failed: %s", type(exc).__name__)
            return None, ["Le fichier anglais n'a pas pu être lu. Veuillez réessayer."]
        en_extraction, en_errors = _extraction_fields(en_bytes)
        if en_errors:
            return None, [f"Version anglaise : {e}" for e in en_errors]

    now = datetime.now(timezone.utc)
    template_id = template_id if reserved else str(uuid.uuid4())
    safe_filename = _safe_filename(filename)
    storage_path = _template_object_path(user_id, template_id, 1, safe_filename)
    digest = _sha256(docx_bytes)
    ref = db.collection(COLLECTION).document(template_id)
    if reserved:
        answer = _reserved_answer(ref, digest)
        if answer is not None:
            return answer

    merged.update(extraction)
    merged.update(
        {
            "id": template_id,
            "filename": safe_filename,
            "original_filename": filename,
            "file_size": len(docx_bytes),
            "storage_path": storage_path,
            "sha256": digest,
            "version": 1,
            **provenance.create_fields(now),
        }
    )
    entry = _version_entry(
        1, filename=safe_filename, original_filename=filename,
        file_size=len(docx_bytes), storage_path=storage_path, sha256=digest,
        inventory=extraction, now=now, source_dossier_id=source_dossier_id,
    )

    en_storage_path = ""
    en_generation: Optional[int] = None
    en_entry: Optional[dict] = None
    if en_bytes is not None and en_extraction is not None:
        en_safe = _safe_filename(en_filename)
        en_storage_path = _template_object_path(
            user_id, template_id, 1, en_safe, lang="en"
        )
        en_digest = _sha256(en_bytes)
        merged.update(_en_extraction_meta(en_extraction))
        merged.update({
            "en_filename": en_safe,
            "en_original_filename": en_filename,
            "en_file_size": len(en_bytes),
            "en_storage_path": en_storage_path,
            "en_sha256": en_digest,
            "en_version": 1,
        })
        en_entry = _version_entry(
            1, filename=en_safe, original_filename=en_filename,
            file_size=len(en_bytes), storage_path=en_storage_path,
            sha256=en_digest, inventory=en_extraction, now=now,
        )

    # Upload to Firebase Storage (never log the path — it may embed names).
    generation, errors = _store_version_bytes(template_id, storage_path, docx_bytes)
    if errors:
        if reserved:
            # The v1 object is taken: a concurrent creation of THIS reserved
            # template may have committed meanwhile — then it is the answer.
            answer = _reserved_answer(ref, digest)
            if answer is not None:
                return answer
        return None, errors

    if en_bytes is not None and en_storage_path:
        en_generation, en_errors = _store_version_bytes(
            template_id, en_storage_path, en_bytes
        )
        if en_errors:
            _delete_own_object_unreferenced(template_id, storage_path, generation)
            return None, en_errors

    try:
        batch = db.batch()
        batch.create(ref, merged)
        batch.create(_versions_ref(template_id).document("1"), entry)
        if en_entry is not None:
            batch.create(_en_versions_ref(template_id).document("1"), en_entry)
        batch.commit()
    except Exception as exc:
        logger.warning(
            "create_template failed for template %s: %s",
            template_id, type(exc).__name__,
        )
        # Never deletes an object a committed record names — the answer
        # below may be that record.
        _delete_own_object_unreferenced(template_id, storage_path, generation)
        if en_storage_path:
            _delete_own_object_unreferenced(template_id, en_storage_path, en_generation)
        if reserved:
            answer = _reserved_answer(ref, digest)
            if answer is not None:
                return answer
        return None, [SAVE_ERROR]

    provenance.note_commit(COLLECTION, template_id)
    return merged, []


def _mark_onedrive_deleted(kind: str, *parts: str) -> None:
    """Best-effort post-commit mirror tombstone (never raises)."""
    try:
        from services import miroir_onedrive

        miroir_onedrive.mark_deleted(kind, *parts)
    except Exception as exc:
        logger.warning(
            "doc_template onedrive tombstone failed (%s): %s",
            kind,
            type(exc).__name__,
        )


def get_template(template_id: str, *, strict: bool = False) -> Optional[dict]:
    """The template, ``None`` when absent.

    Fails OPEN to ``None`` by default (the web pages answer « introuvable »
    either way). ``strict=True`` RAISES :class:`TemplateReadError` on a read
    failure instead — for a caller that must never report « this template
    does not exist » over an outage (the connector's ``list_templates``).
    """
    if not is_addressable_id(template_id):
        return None
    try:
        doc = db.collection(COLLECTION).document(template_id).get()
        return doc.to_dict() if doc.exists else None
    except Exception as exc:
        if strict:
            log_unexpected(
                "template read failed",
                template_id=sanitize_log_value(template_id),
            )
            raise TemplateReadError(template_id) from exc
        logger.warning(
            "get_template failed for %s: %s",
            sanitize_log_value(template_id), type(exc).__name__,
        )
        return None


def _read_template_strict(template_id: str) -> Optional[dict]:
    """The template, ``None`` when absent — RAISES on a read failure.

    For the writers: a read error must never read as « introuvable ».
    """
    if not is_addressable_id(template_id):
        return None
    doc = db.collection(COLLECTION).document(template_id).get()
    return (doc.to_dict() or {}) if doc.exists else None


def list_templates(
    category: Optional[str] = None,
    search: Optional[str] = None,
    *,
    kinds: Optional[tuple] = None,
    strict: bool = False,
) -> list[dict]:
    """All templates ordered by name; small bounded collection (tens of
    docs) — category/search filtering happens client-side, no index.

    ``kinds`` keeps only the records of those kinds (a legacy record with
    no ``kind`` is a « gabarit »): the Bibliothèque's Gabarits tab passes
    :data:`GABARIT_LIST_KINDS`, its Modèles tab ``(MODELE_KIND,)``.
    ``None`` lists every kind — the connector's call, unchanged.

    Fails OPEN to ``[]`` by default — right for the web list and the popup
    select. ``strict=True`` RAISES :class:`TemplateReadError` instead: the
    connector must never answer « the practice has no template » over an
    unreadable store, a false statement a caller would act on.
    """
    try:
        query = db.collection(COLLECTION).order_by("name")
        results = [doc.to_dict() for doc in query.stream()]
    except Exception as exc:
        if strict:
            log_unexpected("template list failed")
            raise TemplateReadError("list") from exc
        logger.warning("list_templates failed: %s", type(exc).__name__)
        return []

    if kinds is not None:
        results = [t for t in results if (t.get("kind") or "gabarit") in kinds]
    if category and category in VALID_CATEGORIES:
        results = [t for t in results if t.get("category") == category]
    if search:
        term = search.lower()
        results = [
            t
            for t in results
            if term
            in " ".join([t.get("name", ""), t.get("description", "")]).lower()
        ]
    return results


# The « actif » designation


def get_active_template(kind: str) -> Optional[dict]:
    """The template the lawyer DESIGNATED for *kind*, or ``None``.

    No recency fallback, ever: a template Claude created or edited must
    never become the letterhead by being the newest. Raises
    :class:`TemplateReadError` when the store cannot be read — distinct
    from « none designated », whose message tells the lawyer to designate
    one. Two designated templates (only a hand edit of the store can do
    that — :func:`set_active_template` clears the previous holder in its
    transaction) → the latest designation, and an ERROR log line.
    """
    if kind not in SPECIAL_KINDS:
        raise ValueError(f"not a special template kind: {kind!r}")
    try:
        holders = [
            snap.to_dict() or {}
            for snap in db.collection(COLLECTION)
            .where(filter=FieldFilter("active_for", "==", kind))
            .stream()
        ]
    except Exception as exc:
        log_unexpected("active template read failed", kind=kind)
        raise TemplateReadError(kind) from exc
    matches = [t for t in holders if (t.get("kind") or "gabarit") == kind]
    if not matches:
        return None
    if len(matches) > 1:
        log_unexpected(
            "several templates designated active for one kind",
            exc_info=False, kind=kind, count=len(matches),
        )
        epoch = datetime.min.replace(tzinfo=timezone.utc)
        matches.sort(
            key=lambda t: t.get("active_designated_at") or epoch, reverse=True
        )
    return matches[0]


def get_note_honoraires_template() -> Optional[dict]:
    """The designated invoice note-d'honoraires template; raises :class:`TemplateReadError`."""
    return get_active_template("note_honoraires")


def get_note_template() -> Optional[dict]:
    """The designated note-print template; raises :class:`TemplateReadError`."""
    return get_active_template("note")


def set_active_template(
    template_id: str, *, par: str, expected_etag: Optional[str]
) -> tuple[Optional[dict], list[str]]:
    """Designate *template_id* as the active template of its special kind.

    Web-only act. Reads the target, all templates of its kind (so concurrent
    designations abort even when none was active yet), and current holders in
    one transaction before clearing prior holders and setting ``active_for``.
    """
    ref = db.collection(COLLECTION).document(template_id)

    @firestore.transactional
    def _apply(transaction) -> tuple[dict, list[str]]:
        snap = ref.get(transaction=transaction)
        if not snap.exists:
            raise _Refused([NOT_FOUND_ERROR])
        target = snap.to_dict() or {}
        if not concurrency.matches(target, expected_etag):
            raise _Refused([concurrency.STALE_ETAG_ERROR])
        kind = target.get("kind") or "gabarit"
        if kind not in SPECIAL_KINDS:
            raise _Refused([NOT_SPECIAL_ERROR])
        # Every template of the kind is READ — not only the holders — so a
        # rival designation (which writes one of them) conflicts with this
        # transaction even when no template was designated yet. LOAD-BEARING:
        # the result is never looked at; the read itself is the guard.
        _ = list(
            db.collection(COLLECTION)
            .where(filter=FieldFilter("kind", "==", kind))
            .stream(transaction=transaction)
        )
        holders = [
            s for s in db.collection(COLLECTION)
            .where(filter=FieldFilter("active_for", "==", kind))
            .stream(transaction=transaction)
            if s.id != template_id
        ]
        if target.get("active_for") == kind and not holders:
            return target, []
        now = datetime.now(timezone.utc)
        for holder in holders:
            transaction.update(holder.reference, {
                "active_for": firestore.DELETE_FIELD,
                "active_designated_at": firestore.DELETE_FIELD,
                "active_designated_by": firestore.DELETE_FIELD,
                **provenance.update_fields(now),
            })
        fields = {
            "active_for": kind,
            "active_designated_at": now,
            "active_designated_by": sanitize(str(par or ""), max_length=200),
            **provenance.update_fields(now),
        }
        transaction.update(ref, fields)
        return {**target, **fields}, [h.id for h in holders] + [template_id]

    try:
        doc, written = _apply(db.transaction())
    except _Refused as refusal:
        return None, refusal.errors
    except Exception:
        log_unexpected("template designation failed")
        return None, [SAVE_ERROR]
    for doc_id in written:
        provenance.note_commit(COLLECTION, doc_id)
    return doc, []


NOT_ACTIVE_ERROR = (
    "Ce gabarit n'est pas le gabarit actif de son type : il n'y a aucune "
    "désignation à retirer."
)


def clear_active_template(
    template_id: str, *, expected_etag: Optional[str]
) -> tuple[Optional[dict], list[str]]:
    """Withdraw the « actif » designation of *template_id* (web only).

    Clears ``active_for`` transactionally (no recency fallback after removal).
    Refuses with :data:`NOT_ACTIVE_ERROR` if not currently designated.
    """
    ref = db.collection(COLLECTION).document(template_id)

    @firestore.transactional
    def _apply(transaction) -> dict:
        snap = ref.get(transaction=transaction)
        if not snap.exists:
            raise _Refused([NOT_FOUND_ERROR])
        target = snap.to_dict() or {}
        if not concurrency.matches(target, expected_etag):
            raise _Refused([concurrency.STALE_ETAG_ERROR])
        if not is_active(target):
            raise _Refused([NOT_ACTIVE_ERROR])
        now = datetime.now(timezone.utc)
        stamps = provenance.update_fields(now)
        transaction.update(ref, {
            "active_for": firestore.DELETE_FIELD,
            "active_designated_at": firestore.DELETE_FIELD,
            "active_designated_by": firestore.DELETE_FIELD,
            **stamps,
        })
        cleared = {k: v for k, v in target.items() if k not in ACTIVE_FIELDS}
        cleared.update(stamps)
        return cleared

    try:
        doc = _apply(db.transaction())
    except _Refused as refusal:
        return None, refusal.errors
    except Exception:
        log_unexpected("template designation withdrawal failed")
        return None, [SAVE_ERROR]
    provenance.note_commit(COLLECTION, template_id)
    return doc, []


def _prepare_new_file(
    existing: dict, template_id: str, docx_bytes: bytes, filename: str,
    original_filename: str, *, source_dossier_id: str = "", lang: str = "fr",
) -> tuple[Optional[_NewFile], list[str]]:
    """Validate and extract a replacement file (nothing is stored yet)."""
    try:
        owner_path = (
            existing.get("en_storage_path") or existing.get("storage_path", "")
            if lang == "en"
            else existing.get("storage_path", "")
        )
        segment = _stored_owner_segment(owner_path)
    except storage_identity.StorageIdentityUnavailable:
        return None, [TEMPLATE_PATH_INVALID_MESSAGE]
    extraction, errors = _extraction_fields(docx_bytes)
    if errors:
        return None, [f"Version anglaise : {e}" for e in errors] if lang == "en" else errors
    base_version = (
        int(existing.get("en_version") or 0)
        if lang == "en"
        else int(existing.get("version") or 1)
    )
    return _NewFile(
        data=docx_bytes,
        safe_filename=_safe_filename(filename),
        original_filename=original_filename,
        sha256=_sha256(docx_bytes),
        extraction=extraction,
        user_segment=segment,
        base_version=base_version,
        source_dossier_id=source_dossier_id,
    ), []


def _commit_update(
    template_id: str,
    proposed: dict,
    new_file: Optional[_NewFile],
    *,
    expected_etag: Optional[str],
    expected_version: Optional[int],
    restored_from: Optional[int] = None,
    restored_by: str = "",
    new_en_file: Optional[_NewFile] = None,
    en_restored_from: Optional[int] = None,
    en_restored_by: str = "",
) -> tuple[Optional[dict], list[str], bool]:
    """Write the metadata changes and/or a new version (FR and/or EN), in ONE transaction.

    A new version's bytes are stored FIRST, at their own ``v{N}`` path
    (create-only); the transaction then records the version entry and
    moves the template to it, refusing if the template left the version
    the file was built on. Any refusal or failure removes only this call's
    own, unreferenced object(s).
    """
    storage_path = ""
    generation: Optional[int] = None
    if new_file is not None:
        storage_path = _template_object_path(
            new_file.user_segment, template_id, new_file.base_version + 1,
            new_file.safe_filename,
        )
        generation, errors = _store_version_bytes(
            template_id, storage_path, new_file.data
        )
        if errors:
            return None, errors, False

    en_storage_path = ""
    en_generation: Optional[int] = None
    if new_en_file is not None:
        en_storage_path = _template_object_path(
            new_en_file.user_segment, template_id, new_en_file.base_version + 1,
            new_en_file.safe_filename, lang="en",
        )
        en_generation, en_errors = _store_version_bytes(
            template_id, en_storage_path, new_en_file.data
        )
        if en_errors:
            if storage_path:
                _delete_own_object_unreferenced(template_id, storage_path, generation)
            return None, en_errors, False

    ref = db.collection(COLLECTION).document(template_id)
    versions = _versions_ref(template_id)
    en_versions = _en_versions_ref(template_id)

    @firestore.transactional
    def _apply(transaction) -> tuple[dict, bool]:
        # Every read comes FIRST (the real client refuses a transactional
        # read after a staged write).
        snap = ref.get(transaction=transaction)
        if not snap.exists:
            raise _Refused([NOT_FOUND_ERROR])
        current = snap.to_dict() or {}
        previous = None
        if new_file is not None:
            previous = versions.document(str(new_file.base_version)).get(
                transaction=transaction
            )
        en_previous = None
        if new_en_file is not None and new_en_file.base_version >= 1:
            en_previous = en_versions.document(str(new_en_file.base_version)).get(
                transaction=transaction
            )
        if not concurrency.matches(current, expected_etag):
            raise _Refused([concurrency.STALE_ETAG_ERROR])
        stored_version = int(current.get("version") or 1)
        if expected_version is not None and stored_version != int(expected_version):
            raise _Refused([concurrency.STALE_ETAG_ERROR])
        if new_file is not None and stored_version != new_file.base_version:
            # Another version was installed since this file was prepared:
            # it would silently REPLACE that one. Refused like a stale save.
            raise _Refused([concurrency.STALE_ETAG_ERROR])
        stored_en_version = int(current.get("en_version") or 0)
        if new_en_file is not None and stored_en_version != new_en_file.base_version:
            raise _Refused([concurrency.STALE_ETAG_ERROR])
        changes = _changed_metadata(current, proposed)
        errors = _metadata_value_errors(changes)
        errors += _validate({**_default_doc(), **current, **changes})
        if errors:
            raise _Refused(errors)
        if "kind" in changes and is_active(current):
            raise _Refused([ACTIVE_KIND_CHANGE_ERROR.format(
                kind=ACTIVE_KIND_NAMES.get(current.get("kind"), ""))])
        if not changes and new_file is None and new_en_file is None:
            return current, False
        now = datetime.now(timezone.utc)
        fields = dict(changes)
        if new_file is not None:
            new_version = new_file.base_version + 1
            fields.update(new_file.extraction)
            fields.update({
                "filename": new_file.safe_filename,
                "original_filename": new_file.original_filename,
                "file_size": len(new_file.data),
                "storage_path": storage_path,
                "sha256": new_file.sha256,
                "version": new_version,
            })
            if previous is not None and not previous.exists:
                transaction.create(
                    versions.document(str(new_file.base_version)),
                    _backfilled_entry(current, now),
                )
            transaction.create(
                versions.document(str(new_version)),
                _version_entry(
                    new_version, filename=new_file.safe_filename,
                    original_filename=new_file.original_filename,
                    file_size=len(new_file.data), storage_path=storage_path,
                    sha256=new_file.sha256, inventory=new_file.extraction,
                    now=now, restored_from=restored_from,
                    restored_by=restored_by,
                    source_dossier_id=new_file.source_dossier_id,
                ),
            )
        if new_en_file is not None:
            new_en_version = new_en_file.base_version + 1
            fields.update(_en_extraction_meta(new_en_file.extraction))
            fields.update({
                "en_filename": new_en_file.safe_filename,
                "en_original_filename": new_en_file.original_filename,
                "en_file_size": len(new_en_file.data),
                "en_storage_path": en_storage_path,
                "en_sha256": new_en_file.sha256,
                "en_version": new_en_version,
            })
            if en_previous is not None and not en_previous.exists:
                en_backfill = {
                    **current,
                    "version": new_en_file.base_version,
                    "filename": current.get("en_filename", ""),
                    "original_filename": current.get("en_original_filename", ""),
                    "file_size": int(current.get("en_file_size") or 0),
                    "storage_path": current.get("en_storage_path", ""),
                    "sha256": current.get("en_sha256", "") or "",
                    "placeholders": list(current.get("en_placeholders") or []),
                    "auto_fields": list(current.get("en_auto_fields") or []),
                    "manual_fields": list(current.get("en_manual_fields") or []),
                    "passthrough_fields": list(current.get("en_passthrough_fields") or []),
                    "slots_required": list(current.get("en_slots_required") or []),
                    "validation_warnings": list(current.get("en_validation_warnings") or []),
                }
                transaction.create(
                    en_versions.document(str(new_en_file.base_version)),
                    _backfilled_entry(en_backfill, now),
                )
            transaction.create(
                en_versions.document(str(new_en_version)),
                _version_entry(
                    new_en_version, filename=new_en_file.safe_filename,
                    original_filename=new_en_file.original_filename,
                    file_size=len(new_en_file.data), storage_path=en_storage_path,
                    sha256=new_en_file.sha256, inventory=new_en_file.extraction,
                    now=now, restored_from=en_restored_from,
                    restored_by=en_restored_by,
                    source_dossier_id=new_en_file.source_dossier_id,
                ),
            )
        fields.update(provenance.update_fields(now))
        transaction.update(ref, fields)
        return {**current, **fields}, True

    try:
        doc, changed = _apply(db.transaction())
    except _Refused as refusal:
        _delete_own_object_unreferenced(template_id, storage_path, generation)
        if en_storage_path:
            _delete_own_object_unreferenced(template_id, en_storage_path, en_generation)
        return None, refusal.errors, False
    except Exception as exc:
        logger.warning(
            "update_template failed for template %s: %s",
            sanitize_log_value(template_id), type(exc).__name__,
        )
        _delete_own_object_unreferenced(template_id, storage_path, generation)
        if en_storage_path:
            _delete_own_object_unreferenced(template_id, en_storage_path, en_generation)
        return None, [SAVE_ERROR], False
    if changed:
        provenance.note_commit(COLLECTION, template_id)
    return doc, [], changed


def update_template(
    template_id: str,
    data: dict,
    file_stream=None,
    filename: Optional[str] = None,
    file_size: Optional[int] = None,
    *,
    expected_etag: Optional[str] = None,
    expected_version: Optional[int] = None,
    source_dossier_id: str = "",
    name_accept: Iterable[str] = (),
    en_file_stream=None,
    en_filename: Optional[str] = None,
    en_file_size: Optional[int] = None,
) -> tuple[Optional[dict], list[str], bool]:
    """Update whitelisted metadata and/or install a new FR/EN file version.

    Returns ``(template, errors, changed)``. Partially updates only changed
    fields (preserving ``active_for`` and versions), treats identical SHA-256
    uploads as no-ops, checks ``expected_etag``/``expected_version``, refuses
    changing ``kind`` while designated active, and validates renames against
    all recorded ``source_dossier_id`` values (:func:`services.template_names.check_rename`).
    ``source_dossier_id`` records provenance only on the new version entry.
    """
    proposed, errors = _metadata_input(data or {})
    if errors:
        return None, errors, False
    source_dossier_id, errors = _clean_source_dossier_id(source_dossier_id)
    if errors:
        return None, errors, False
    try:
        existing = _read_template_strict(template_id)
    except Exception:
        log_unexpected("template read failed", template_id=template_id)
        return None, [READ_ERROR], False
    if existing is None:
        return None, [NOT_FOUND_ERROR], False

    renamed = proposed.get("name")
    if (
        "name" in proposed
        and renamed != existing.get("name", _default_doc()["name"])
        and not _metadata_value_errors({"name": renamed})
    ):
        # Lazy: the check reads dossiers and contacts through services
        # that import other models.
        from services import template_names

        try:
            check = template_names.check_rename(
                {**existing, "id": template_id}, renamed, accept=name_accept)
        except template_names.NameCheckUnavailable:
            return None, [NAME_CHECK_UNAVAILABLE_ERROR], False
        if check.residues:
            return None, [NAME_RESIDUE_ERROR], False

    new_file: Optional[_NewFile] = None
    if file_stream is not None and filename:
        # The owner segment is checked BEFORE the stream is read.
        try:
            _stored_owner_segment(existing.get("storage_path", ""))
        except storage_identity.StorageIdentityUnavailable:
            return None, [TEMPLATE_PATH_INVALID_MESSAGE], False
        file_errors = _validate_file(filename, file_size or 0)
        if file_errors:
            return None, file_errors, False
        try:
            docx_bytes = file_stream.read()
        except Exception as exc:
            logger.warning(
                "update_template: stream read failed: %s", type(exc).__name__
            )
            return None, ["Le fichier n'a pas pu être lu. Veuillez réessayer."], False
        new_file, errors = _prepare_new_file(
            existing, template_id, docx_bytes, filename, filename,
            source_dossier_id=source_dossier_id,
        )
        if errors:
            return None, errors, False
        stored_sha = existing.get("sha256") or ""
        if stored_sha and hmac.compare_digest(stored_sha, new_file.sha256):
            new_file = None  # the same bytes: not a new version

    new_en_file: Optional[_NewFile] = None
    if en_file_stream is not None and en_filename:
        try:
            _stored_owner_segment(existing.get("storage_path", ""))
        except storage_identity.StorageIdentityUnavailable:
            return None, [TEMPLATE_PATH_INVALID_MESSAGE], False
        en_errors = _validate_file(en_filename, en_file_size or 0)
        if en_errors:
            return None, [f"Version anglaise : {e}" for e in en_errors], False
        try:
            en_bytes = en_file_stream.read()
        except Exception as exc:
            logger.warning(
                "update_template (en): stream read failed: %s", type(exc).__name__
            )
            return None, ["Le fichier anglais n'a pas pu être lu. Veuillez réessayer."], False
        new_en_file, en_errors = _prepare_new_file(
            existing, template_id, en_bytes, en_filename, en_filename,
            lang="en",
        )
        if en_errors:
            return None, en_errors, False
        stored_en_sha = existing.get("en_sha256") or ""
        if stored_en_sha and hmac.compare_digest(stored_en_sha, new_en_file.sha256):
            new_en_file = None

    return _commit_update(
        template_id, proposed, new_file,
        expected_etag=expected_etag, expected_version=expected_version,
        new_en_file=new_en_file,
    )


def restore_template_version(
    template_id: str,
    version: int,
    *,
    par: str,
    expected_etag: Optional[str],
    lang: str = "fr",
) -> tuple[Optional[dict], list[str], bool]:
    """Install version *version*'s bytes as a NEW version (never rewrite).

    Web only (« Rétablir »). The restored file becomes version N+1 whose
    entry names the version it came from; the history keeps everything.
    The stored bytes are checked against the SHA-256 recorded when that
    version was installed — a mismatch refuses. Restoring bytes identical
    to the current file writes nothing (``changed`` False).
    """
    is_en = lang == "en"
    try:
        version = int(version)
    except (TypeError, ValueError):
        return None, [VERSION_NOT_FOUND_ERROR], False
    v_ref = _en_versions_ref(template_id) if is_en else _versions_ref(template_id)
    try:
        existing = _read_template_strict(template_id)
        entry_snap = (
            v_ref.document(str(version)).get()
            if existing is not None else None
        )
    except Exception:
        log_unexpected("template version read failed", template_id=template_id)
        return None, [READ_ERROR], False
    if existing is None:
        return None, [NOT_FOUND_ERROR], False
    if is_en and not has_en(existing):
        return None, [VERSION_NOT_FOUND_ERROR], False
    if not concurrency.matches(existing, expected_etag):
        return None, [concurrency.STALE_ETAG_ERROR], False
    current_version = (
        int(existing.get("en_version") or 0)
        if is_en
        else int(existing.get("version") or 1)
    )
    if version == current_version:
        return None, [VERSION_IS_CURRENT_ERROR], False
    if entry_snap is None or not entry_snap.exists:
        return None, [VERSION_NOT_FOUND_ERROR], False
    entry = entry_snap.to_dict() or {}
    path = entry.get("storage_path") or ""
    if not path:
        return None, [VERSION_FILE_MISSING_ERROR], False
    try:
        blob = storage.bucket().blob(path)
        blob.reload()
        if blob.size is not None and int(blob.size) > MAX_TEMPLATE_SIZE:
            return None, [VERSION_FILE_MISSING_ERROR], False
        docx_bytes = blob.download_as_bytes()
    except NotFound:
        return None, [VERSION_FILE_MISSING_ERROR], False
    except Exception:
        log_unexpected("template version download failed",
                       template_id=template_id)
        return None, [READ_ERROR], False
    recorded = entry.get("sha256") or ""
    if recorded and not hmac.compare_digest(recorded, _sha256(docx_bytes)):
        return None, [VERSION_INTEGRITY_ERROR], False

    filename = entry.get("filename") or ("template.docx" if is_en else "gabarit.docx")
    source, _source_errors = _clean_source_dossier_id(
        entry.get("source_dossier_id") or "")
    prepared, errors = _prepare_new_file(
        existing, template_id, docx_bytes, filename,
        entry.get("original_filename") or filename,
        source_dossier_id=source, lang="en" if is_en else "fr",
    )
    if errors:
        return None, errors, False
    stored_sha = (existing.get("en_sha256") if is_en else existing.get("sha256")) or ""
    if stored_sha and hmac.compare_digest(stored_sha, prepared.sha256):
        # The current file already holds these bytes: nothing to install.
        # (The page's version was checked above — a no-op answered on a
        # template that moved since would confirm what the lawyer never saw.)
        return existing, [], False
    if is_en:
        return _commit_update(
            template_id, {}, None,
            expected_etag=expected_etag, expected_version=None,
            new_en_file=prepared, en_restored_from=version, en_restored_by=par,
        )
    return _commit_update(
        template_id, {}, prepared,
        expected_etag=expected_etag, expected_version=None,
        restored_from=version, restored_by=par,
    )


def list_versions(
    template_id: str, limit: int = 50, *, strict: bool = False, lang: str = "fr",
) -> list[dict]:
    """Recorded template versions, newest first. Fails open unless ``strict=True``."""
    ref = _en_versions_ref(template_id) if lang == "en" else _versions_ref(template_id)
    try:
        query = (
            ref
            .order_by("version", direction=firestore.Query.DESCENDING)
            .limit(max(1, int(limit)))
        )
        return [snap.to_dict() or {} for snap in query.stream()]
    except Exception as exc:
        log_unexpected("template versions list failed", template_id=template_id)
        if strict:
            raise TemplateReadError(template_id) from exc
        return []


# Upper bound for reading all versions on rename checks; a full window is
# treated as truncated and raises TemplateReadError.
_SOURCE_VERSIONS_WINDOW = 1000


def template_source_dossier_ids(
    template: dict, template_id: Optional[str] = None,
) -> list[str]:
    """Distinct source dossier IDs from *template* and all recorded versions.

    Raises :class:`TemplateReadError` on read error or window saturation so
    rename residue checks never pass silently on partial data.
    """
    ids: list[str] = []
    own = str(template.get("source_dossier_id") or "")
    if own:
        ids.append(own)
    template_id = str(template_id or template.get("id") or "")
    if template_id:
        entries = list_versions(
            template_id, limit=_SOURCE_VERSIONS_WINDOW, strict=True,
        )
        if len(entries) >= _SOURCE_VERSIONS_WINDOW:
            log_unexpected("template versions window full", exc_info=False,
                           template_id=template_id, count=len(entries))
            raise TemplateReadError(template_id)
        for entry in entries:
            source = str(entry.get("source_dossier_id") or "")
            if source and source not in ids:
                ids.append(source)
    return ids


def delete_template(template_id: str) -> tuple[bool, str]:
    """Delete the template, every version entry (FR & EN), then every stored file.

    The records go FIRST, in one transaction (the template and all its
    ``versions/*`` / ``en_versions/*``, read inside it — a replacement racing
    the delete aborts it rather than leaving an entry under a deleted
    template); the objects of every version follow, one by one. A failed
    object delete leaves an orphan under the owner's prefix and a log line —
    never a template whose file is gone.
    """
    ref = db.collection(COLLECTION).document(template_id)
    versions = _versions_ref(template_id)
    en_versions = _en_versions_ref(template_id)

    @firestore.transactional
    def _apply(transaction) -> set[str]:
        snap = ref.get(transaction=transaction)
        if not snap.exists:
            raise _Refused([NOT_FOUND_ERROR])
        entries = list(versions.stream(transaction=transaction))
        en_entries = list(en_versions.stream(transaction=transaction))
        doc_data = snap.to_dict() or {}
        paths = {
            doc_data.get("storage_path") or "",
            doc_data.get("en_storage_path") or "",
        }
        for entry in entries + en_entries:
            paths.add((entry.to_dict() or {}).get("storage_path") or "")
            transaction.delete(entry.reference)
        transaction.delete(ref)
        return {p for p in paths if p}

    try:
        paths = _apply(db.transaction())
    except _Refused as refusal:
        return False, refusal.errors[0]
    except Exception:
        log_unexpected("template delete failed")
        return False, "Erreur lors de la suppression. Veuillez réessayer."
    provenance.note_commit(COLLECTION, template_id)

    bucket = storage.bucket()
    for path in sorted(paths):
        try:
            bucket.blob(path).delete()
        except NotFound:
            logger.info(
                "delete_template: blob already missing for %s",
                sanitize_log_value(template_id),
            )
        except Exception:
            log_unexpected("template file delete failed",
                           template_id=template_id)
    _mark_onedrive_deleted("template", template_id, "fr")
    _mark_onedrive_deleted("template", template_id, "en")
    return True, ""


def get_template_bytes(template_id: str, *, lang: str = "fr") -> Optional[bytes]:
    """Download the current template file (for filling)."""
    return template_file_bytes(get_template(template_id), lang=lang)


def template_file_bytes(
    template: Optional[dict], *, lang: str = "fr"
) -> Optional[bytes]:
    """Download the bytes matching *template*'s recorded version path (``lang="fr"`` or ``"en"``).

    Avoids re-reading Firestore so callers report and fill the exact same version.
    Returns ``None`` if absent or download fails.
    """
    if not template:
        return None
    path = (
        template.get("en_storage_path")
        if lang == "en"
        else template.get("storage_path")
    )
    if not path:
        return None
    try:
        bucket = storage.bucket()
        return bucket.blob(path).download_as_bytes()
    except Exception as exc:
        logger.warning(
            "template_file_bytes failed for %s: %s",
            sanitize_log_value(str(template.get("id") or "")),
            type(exc).__name__,
        )
        return None


def _signed_download_url(
    storage_path: str, filename: str, expires_in_minutes: int
) -> Optional[str]:
    try:
        bucket = storage.bucket()
        blob = bucket.blob(storage_path)
        return sign_blob_url(
            blob,
            {
                "response-content-disposition": build_attachment_disposition(filename),
                "response-content-type": DOCX_MIME,
            },
            expiry_minutes=expires_in_minutes,
        )
    except Exception:
        return None


def get_signed_url(
    template_id: str, expires_in_minutes: int = 15, *, lang: str = "fr"
) -> Optional[str]:
    """Signed download URL for the template file (15-minute expiry)."""
    template = get_template(template_id)
    if not template:
        return None
    path = (
        template.get("en_storage_path")
        if lang == "en"
        else template.get("storage_path")
    )
    if not path:
        return None
    return _signed_download_url(
        path,
        template_filename_for(template, lang=lang),
        expires_in_minutes,
    )


def get_version_signed_url(
    template_id: str, version: int, expires_in_minutes: int = 15, *, lang: str = "fr"
) -> Optional[str]:
    """Signed download URL (15 min) for one recorded version's file — web
    only, never emitted by the connector."""
    ref = _en_versions_ref(template_id) if lang == "en" else _versions_ref(template_id)
    try:
        snap = ref.document(str(int(version))).get()
    except Exception:
        return None
    if not snap.exists:
        return None
    entry = snap.to_dict() or {}
    if not entry.get("storage_path"):
        return None
    filename = entry.get("filename") or ("template.docx" if lang == "en" else "gabarit.docx")
    prefix = f"en-v{int(version)}" if lang == "en" else f"v{int(version)}"
    return _signed_download_url(
        entry["storage_path"], f"{prefix}-{filename}", expires_in_minutes,
    )
