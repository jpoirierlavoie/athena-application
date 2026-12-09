"""Document Firestore CRUD and Firebase Storage operations (``documents`` + ``analyses``)."""

import base64
import binascii
import logging
import mimetypes
import os
import uuid
import zipfile
from datetime import date, datetime, timedelta, timezone
from typing import BinaryIO, NamedTuple, Optional
from urllib.parse import quote

import google.auth
from google.api_core.exceptions import AlreadyExists, PreconditionFailed
from google.auth.transport import requests as auth_requests
from google.cloud import firestore
from google.cloud.exceptions import NotFound
from google.cloud.firestore_v1.base_query import FieldFilter
from firebase_admin import storage
from werkzeug.utils import secure_filename
from models import aggregation_values, concurrency, db, provenance
# Re-exported: callers import document.is_addressable_id from here.
from models.record_ids import is_addressable_id
from pagination import PAGE_SIZE, decode_cursor, encode_cursor
from security import sanitize
from tz import to_mtl
from utils import storage_identity
from utils.logging_setup import log_unexpected, sanitize_log_value
from utils.noms_fichiers import (
    DOWNLOAD_EXTENSIONS as _DOWNLOAD_EXTENSIONS,
    EXTENSION_MIME_TYPES,
    zip_component as _zip_component,
    zip_entry_basename as _zip_entry_basename,
)

logger = logging.getLogger(__name__)

COLLECTION = "documents"


def projet_document_name(reference: str, template_name: str, day: date) -> str:
    """Format uniform display name: ``"REF - YYYY-MM-DD - Projet Nom"``."""
    parts = [
        (reference or "").strip(),
        day.isoformat(),
        f"Projet {(template_name or '').strip()}".strip(),
    ]
    return " - ".join(p for p in parts if p)

# Allowed MIME types and extensions (macro-enabled Office, SVG/HTML, and executables remain blocked).
ALLOWED_MIME_TYPES = set(EXTENSION_MIME_TYPES.values())

ALLOWED_EXTENSIONS = set(EXTENSION_MIME_TYPES)

# Pure policy cap (bytes upload directly browser -> GCS and ingest via GCS rewrite).
MAX_FILE_SIZE = 200 * 1024 * 1024

# Whole-object read cap for in-memory text extraction: keeps pypdf (~2-3x peak) within App Engine F2 RAM/60s limits.
DOCUMENT_TEXT_MAX_BYTES = 40 * 1024 * 1024

# Document categories (``facture`` and ``déboursé`` are received PDFs, distinct from billing records).
VALID_CATEGORIES = (
    "procédure",
    "pièce",
    "jugement",
    "correspondance",
    "déboursé",
    "facture",
    "preuve",
    "procès_verbal",
    "procès_verbal_signification",
    "procès_verbal_audience",
    "transcription",
    "mandat",
    "autre",
)

# Display labels (French)
CATEGORY_LABELS = {
    "procédure": "Procédure",
    "pièce": "Pièce",
    "jugement": "Jugement",
    "correspondance": "Correspondance",
    "déboursé": "Déboursé",
    "facture": "Facture",
    "preuve": "Preuve",
    "procès_verbal": "Procès-verbal",
    "procès_verbal_signification": "Procès-verbal de signification",
    "procès_verbal_audience": "Procès-verbal d'audience",
    "transcription": "Transcription",
    "mandat": "Mandat",
    "autre": "Autre",
}

# Input vocabulary omits retired ``procès_verbal`` while CATEGORY_LABELS keeps it so legacy docs keep a selected option.
# Deliberately absent from _CATEGORY_MIGRATION: folding cannot safely guess signification vs audience.
CATEGORY_CHOICES = {
    key: label
    for key, label in CATEGORY_LABELS.items()
    if key != "procès_verbal"
}

# Read-time folding of retired category keys (source keys must not remain in VALID_CATEGORIES).
_CATEGORY_MIGRATION = {
    "entente": "autre",
    "note": "autre",
}


def _migrate_category(doc: dict) -> dict:
    """Fold a removed document-category key onto its live target (read-time)."""
    old = doc.get("category", "")
    if old in _CATEGORY_MIGRATION:
        doc["category"] = _CATEGORY_MIGRATION[old]
    return doc

# File type icons (category for template rendering — closed set in _file_icon.html)
FILE_TYPE_ICONS = {
    "application/pdf": "pdf",
    "application/msword": "word",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "word",
    "application/vnd.oasis.opendocument.text": "word",
    "application/rtf": "word",
    "image/jpeg": "image",
    "image/png": "image",
    "image/tiff": "image",
    "image/heic": "image",
    "image/heif": "image",
    "image/webp": "image",
    "image/gif": "image",
    "image/bmp": "image",
    "application/zip": "archive",
    "application/x-7z-compressed": "archive",
    "application/vnd.rar": "archive",
    "message/rfc822": "mail",
    "application/vnd.ms-outlook": "mail",
    "application/vnd.ms-excel": "sheet",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "sheet",
    "application/vnd.oasis.opendocument.spreadsheet": "sheet",
    "text/csv": "sheet",
    "application/vnd.ms-powerpoint": "file",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "file",
    "application/vnd.oasis.opendocument.presentation": "file",
    "text/plain": "file",
    "text/markdown": "file",
    "audio/mpeg": "file",
    "audio/mp4": "file",
    "audio/wav": "file",
    "audio/ogg": "file",
    "audio/flac": "file",
    "video/mp4": "file",
    "video/quicktime": "file",
    "video/webm": "file",
    "video/x-matroska": "file",
    "video/x-msvideo": "file",
}

# Types rendered inline safely as images/PDF only; everything else serves as
# Content-Disposition: attachment so signed URLs download rather than execute.
_INLINE_SAFE_TYPES = {
    "application/pdf",
    "image/jpeg",
    "image/png",
    "image/tiff",
    "image/webp",
    "image/gif",
    "image/bmp",
}
_ATTACHMENT_ONLY_TYPES = ALLOWED_MIME_TYPES - _INLINE_SAFE_TYPES


def _default_doc() -> dict:
    """Return a dict with every document field set to its default value."""
    return {
        "id": "",
        "dossier_id": "",
        "dossier_file_number": "",
        "filename": "",
        "original_filename": "",
        "display_name": "",
        "file_type": "",
        "file_size": 0,
        "storage_path": "",
        "category": "autre",
        # Lawyer's sole free-text field (machine provenance stays in genere_depuis / portail_*).
        "notes_internes": "",
        "genere_depuis": "",
        "tags": [],
        # Date-only midnight UTC (document's own event/service date; never auto-derived from created_at).
        "document_date": None,
        "folder_id": None,
        "hearing_id": None,
        "portail_invitation_id": "",
        "portail_lot": "",
        "portail_sha512": "",
        "version": 1,
        "parent_document_id": None,
        "created_at": None,
        "updated_at": None,
        "etag": "",
    }


def _sanitize_data(data: dict) -> dict:
    """Sanitize extracted analysis string values (caller metadata uses strict refusal instead)."""
    out: dict = {}
    for key, val in data.items():
        if isinstance(val, str):
            out[key] = sanitize(val, max_length=2000)
        elif isinstance(val, list):
            out[key] = [sanitize(v, max_length=200) if isinstance(v, str) else v for v in val]
        else:
            out[key] = val
    return out


def _coerce_document_date(raw) -> Optional[datetime]:
    """Coerce a date value into midnight-UTC datetime (date-only convention, Rule 5)."""
    if isinstance(raw, datetime):
        return datetime(raw.year, raw.month, raw.day, tzinfo=timezone.utc)
    if isinstance(raw, date):
        return datetime(raw.year, raw.month, raw.day, tzinfo=timezone.utc)
    if isinstance(raw, str) and raw.strip():
        try:
            d = datetime.strptime(raw.strip(), "%Y-%m-%d")
            return d.replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


DISPLAY_NAME_MAX = 300
NOTES_INTERNES_MAX = 2000
GENERE_DEPUIS_MAX = 2000
TAG_MAX = 200
TAGS_MAX_ITEMS = 30

# Caller metadata keys on create; internal/portal provenance uses dedicated keywords.
_RECORD_METADATA_KEYS = (
    "display_name", "category", "tags", "document_date", "folder_id",
    "hearing_id", "notes_internes", "genere_depuis",
)
# Editable metadata keys (folder moves via move_document; hearing links via set_document_hearing).
_METADATA_EDIT_KEYS = (
    "display_name", "category", "tags", "document_date", "notes_internes",
)
_PORTAIL_KEYS = ("portail_invitation_id", "portail_lot", "portail_sha512")
_PORTAIL_MAX = 200

_TEXT_LIMITS = {
    "display_name": DISPLAY_NAME_MAX,
    "notes_internes": NOTES_INTERNES_MAX,
    "genere_depuis": GENERE_DEPUIS_MAX,
}
_FIELD_LABELS = {
    "display_name": "Nom d'affichage",
    "notes_internes": "Notes internes",
    "genere_depuis": "Provenance",
    "category": "Catégorie",
    "tags": "Étiquettes",
    "document_date": "Date du document",
    "folder_id": "Dossier de classement",
    "hearing_id": "Événement du calendrier",
}

DOCUMENT_DATE_ERROR = "Date du document invalide : attendu AAAA-MM-JJ."
CATEGORY_ERROR = "Catégorie invalide."
INVALID_DOCUMENT_ID = "Identifiant de document invalide."

# Only "juriste" or "mcp" may be passed directly; "analyse" is minted only by record_analyse.
_POSABLE_CATEGORY_SOURCES = ("juriste", "mcp")

MCP_CATEGORY_ON_ANALYSED = (
    "Ce document a été analysé : sa catégorie dérive de l'analyse et ne se "
    "pose pas directement. Enregistrez une nouvelle analyse, ou laissez le "
    "juriste la corriger dans l'application."
)


MCP_CATEGORY_ON_LAWYERS = (
    "La catégorie de ce document a été choisie ou confirmée par le juriste "
    "dans l'application — ou posée avant ce suivi, et tenue pour la sienne : "
    "une catégorie présumée ne la remplace pas. "
    "Signalez-lui l'écart ; lui seul la corrige."
)
# Pre-selected default in the web upload form (distinguished from routes/reception.VERSEMENT_DEFAULT_CATEGORY).
UPLOAD_DEFAULT_CATEGORY = "autre"


def category_set_by_lawyer(doc: Optional[dict]) -> bool:
    """Return ``True`` when *doc*'s category reflects an explicit lawyer choice.

    True under a confirmed analysis, or when ``category_source == "juriste"``
    and either ``category_set_by_lawyer`` is True or (for legacy marker-free
    rows) ``category_confirmed_by`` is set or ``category`` is non-default.
    *doc* must pass through :func:`_migrate_category` first.
    """
    doc = doc or {}
    if (doc.get("analyse") or {}).get("confirme") is True:
        return True
    if str(doc.get("category_source") or "juriste") != "juriste":
        return False
    marker = doc.get("category_set_by_lawyer")
    if isinstance(marker, bool):
        return marker
    if str(doc.get("category_confirmed_by") or "").strip():
        return True
    category = str(doc.get("category") or "").strip()
    return bool(category) and category != UPLOAD_DEFAULT_CATEGORY


class _Refused(Exception):
    """Raised inside a transactional body: nothing is written, the French
    errors travel back to the caller (the real ``transactional`` decorator
    rolls back on any exception)."""

    def __init__(self, errors: list[str]):
        super().__init__("refused")
        self.errors = list(errors)


def is_canonical_uuid4(value: object) -> bool:
    """True for a lowercase, hyphenated UUIDv4 — the shape this app mints.

    ``uuid.UUID`` also accepts braces, ``urn:uuid:``, uppercase and other
    versions; a document id a caller RESERVES must be exactly what
    ``uuid.uuid4()`` would have produced, or it could name something that is
    not a document at all (a ``staging/{uid}/exports/…`` segment).
    """
    if not isinstance(value, str) or len(value) != 36:
        return False
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        return False
    return (
        str(parsed) == value and parsed.version == 4
        and parsed.variant == uuid.RFC_4122
    )


def has_analysis(doc: Optional[dict]) -> bool:
    """Return True when *doc* carries an analysis (derives category unless lawyer-chosen)."""
    doc = doc or {}
    return bool((doc.get("analyse") or {}).get("sous_nature")) or (
        doc.get("category_source") == "analyse"
    )


def analysis_category_divergence(doc: Optional[dict]) -> str:
    """Return analysis-derived category when it differs from stored lawyer category, else ``''``.

    Reads from current document state (falling back to ``nature_detectee`` on
    legacy records without ``categorie_derivee``).
    """
    doc = doc or {}
    analyse = doc.get("analyse") or {}
    # Only a category of HIS diverges: one an analysis derived is its
    # derivation, and « la vôtre est conservée » would be said of a
    # category nobody chose.
    if not analyse.get("sous_nature") or not category_set_by_lawyer(doc):
        return ""
    derived = str(
        analyse.get("categorie_derivee") or analyse.get("nature_detectee") or ""
    )
    current = str(doc.get("category") or "")
    return derived if derived and derived != current else ""


def _parse_document_date(raw) -> tuple[Optional[datetime], Optional[str]]:
    """Strict twin of :func:`_coerce_document_date` for WRITES.

    ``None``/blank → ``(None, None)`` — an explicit clearing. A datetime or a
    date → its calendar date at midnight UTC. A ``YYYY-MM-DD`` string → the
    same. Anything else → ``(None, DOCUMENT_DATE_ERROR)``: a typo must never
    read as « clear the date ».
    """
    if raw is None:
        return None, None
    if isinstance(raw, (datetime, date)):
        return _coerce_document_date(raw), None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None, None
        try:
            parsed = datetime.strptime(text, "%Y-%m-%d")
        except ValueError:
            return None, DOCUMENT_DATE_ERROR
        return parsed.replace(tzinfo=timezone.utc), None
    return None, DOCUMENT_DATE_ERROR


def _metadata_input(data: dict, keys: tuple[str, ...]) -> tuple[dict, list[str]]:
    """The whitelisted keys of *data*, typed; unknown keys are ignored.

    Only SHAPE is checked here (a text is a text, a date parses, the tags
    are a list of texts): the content rules live in
    :func:`_metadata_value_errors`, so that an edit can hold them to the
    values it actually CHANGES.
    """
    out: dict = {}
    errors: list[str] = []
    for key in keys:
        if key not in data:
            continue
        value = data[key]
        label = _FIELD_LABELS[key]
        if key == "document_date":
            parsed, error = _parse_document_date(value)
            if error:
                errors.append(error)
            else:
                out[key] = parsed
        elif key == "tags":
            if value is None:
                out[key] = []
            elif isinstance(value, (list, tuple)) and all(
                isinstance(t, str) for t in value
            ):
                out[key] = list(value)
            else:
                errors.append(f"{label} : une liste de textes est attendue.")
        elif key in ("folder_id", "hearing_id"):
            if value in (None, ""):
                out[key] = None
            elif isinstance(value, str):
                if key == "hearing_id" and not is_addressable_id(value):
                    errors.append(f"{label} invalide.")
                else:
                    out[key] = value
            else:
                errors.append(f"{label} invalide.")
        elif value is None:
            out[key] = ""
        elif isinstance(value, str):
            out[key] = value
        else:
            errors.append(f"{label} : un texte est attendu.")
    return out, errors


TEXT_CHEVRONS_ERROR = (
    "{label} : un passage entre chevrons serait retiré à l'enregistrement "
    "— retirez les chevrons."
)


def _text_errors(label: str, value: str, limit: int) -> list[str]:
    """Refuse what ``security.sanitize`` would alter — never alter it.

    The message names the chevrons in WORDS, never as « < … > »: a refusal
    travels on ``?erreur=`` (Réception, the document page), and those pages
    ``sanitize`` it before display — a literal ``<…>`` run in the message
    was itself stripped, leaving « (« ») » where the explanation stood.
    """
    if len(value) > limit:
        return [f"{label} : {limit} caractères au plus."]
    if sanitize(value, max_length=limit) != value:
        return [TEXT_CHEVRONS_ERROR.format(label=label)]
    return []


def _metadata_value_errors(fields: dict) -> list[str]:
    """Content rules on already-typed metadata (see :func:`_metadata_input`)."""
    errors: list[str] = []
    for key, value in fields.items():
        if key in _TEXT_LIMITS:
            errors += _text_errors(_FIELD_LABELS[key], value, _TEXT_LIMITS[key])
        elif key == "category":
            if value not in VALID_CATEGORIES:
                errors.append(CATEGORY_ERROR)
        elif key == "tags":
            label = _FIELD_LABELS["tags"]
            if len(value) > TAGS_MAX_ITEMS:
                errors.append(f"{label} : {TAGS_MAX_ITEMS} au plus.")
            tag_errors: list[str] = []
            for tag in value:
                if not tag:
                    tag_errors.append(
                        f"{label} : une étiquette vide n'est pas acceptée."
                    )
                else:
                    tag_errors += _text_errors(
                        f"{label} (chacune)", tag, TAG_MAX
                    )
            errors += list(dict.fromkeys(tag_errors))
    return errors


def _record_metadata(metadata: Optional[dict]) -> tuple[dict, list[str]]:
    """A new record's metadata: the whitelisted keys, typed, then checked."""
    fields, errors = _metadata_input(metadata or {}, _RECORD_METADATA_KEYS)
    if not errors:
        errors = _metadata_value_errors(fields)
    return fields, errors


def record_metadata_errors(metadata: Optional[dict]) -> list[str]:
    """What a new record's *metadata* would be refused for — PURE.

    The exact rules :func:`_prepare_document_record` applies (shape, the
    refusal of what ``sanitize`` would alter, the category vocabulary), and
    nothing that needs I/O (the folder is checked at creation). The direct
    upload form asks it BEFORE opening the resumable session: refused only
    at finalization, the lawyer's display name or tags would cost the whole
    upload, the staging object being consumed on refusal.
    """
    return _record_metadata(metadata)[1]


def _portail_fields(portail: Optional[dict]) -> tuple[dict, list[str]]:
    """The portal provenance keyword, checked: the three keys, short texts."""
    if not portail:
        return {}, []
    if not isinstance(portail, dict) or set(portail) - set(_PORTAIL_KEYS):
        return {}, ["Provenance du portail invalide."]
    out: dict = {}
    for key in _PORTAIL_KEYS:
        value = portail.get(key, "")
        if value is None:
            value = ""
        if not isinstance(value, str) or len(value) > _PORTAIL_MAX:
            return {}, ["Provenance du portail invalide."]
        out[key] = value
    return out, []


# Provenance link kept by generated billing documents (set via generated_from_invoice only).
GENERATION_FINGERPRINT_LENGTH = 64  # SHA-256 lowercase hex
_GENERATED_FROM_INVOICE_ERROR = "Provenance de génération invalide."
# Distinguishes credit notes and interest notices from invoices sharing source_invoice_id.
CREDIT_NOTE_TAG = "note_credit"
INTEREST_NOTICE_TAG = "avis_interets"


def _generated_from_invoice_fields(
    link: Optional[dict],
) -> tuple[dict, list[str]]:
    """``{source_invoice_id, generation_fingerprint}`` from the keyword,
    checked: exactly the two keys, an addressable invoice id, a SHA-256."""
    if link is None:
        return {}, []
    if not isinstance(link, dict) or set(link) != {"invoice_id", "fingerprint"}:
        return {}, [_GENERATED_FROM_INVOICE_ERROR]
    invoice_id = link.get("invoice_id")
    fingerprint = link.get("fingerprint")
    if (
        not is_addressable_id(invoice_id)
        or not isinstance(fingerprint, str)
        or len(fingerprint) != GENERATION_FINGERPRINT_LENGTH
        or any(ch not in "0123456789abcdef" for ch in fingerprint)
    ):
        return {}, [_GENERATED_FROM_INVOICE_ERROR]
    return {"source_invoice_id": invoice_id,
            "generation_fingerprint": fingerprint}, []


# Provenance link kept by copies of admin-ledger supporting receipts (set via from_admin_receipt only).
_FROM_ADMIN_RECEIPT_ERROR = "Provenance de la pièce justificative invalide."


def _canonical_md5_b64(value: object) -> Optional[str]:
    """*value* as GCS reports an MD5 — standard base64 of 16 bytes,
    re-encoded so two spellings of one digest compare equal — or ``None``."""
    if not isinstance(value, str) or len(value) != 24:
        return None
    try:
        raw = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        return None
    if len(raw) != 16:
        return None
    return base64.b64encode(raw).decode("ascii")


def _from_admin_receipt_fields(
    link: Optional[dict],
) -> tuple[dict, list[str]]:
    """``{source_admin_transaction_id, source_receipt_md5}`` from the
    keyword, checked: exactly the two keys, an addressable entry id, an MD5
    in its GCS form."""
    if link is None:
        return {}, []
    if not isinstance(link, dict) or set(link) != {"transaction_id", "md5"}:
        return {}, [_FROM_ADMIN_RECEIPT_ERROR]
    transaction_id = link.get("transaction_id")
    md5 = _canonical_md5_b64(link.get("md5"))
    if not is_addressable_id(transaction_id) or md5 is None:
        return {}, [_FROM_ADMIN_RECEIPT_ERROR]
    return {"source_admin_transaction_id": transaction_id,
            "source_receipt_md5": md5}, []


def _validate_metadata(data: dict) -> list[str]:
    """Validate document metadata fields. Returns list of error messages."""
    errors: list[str] = []

    if not data.get("dossier_id", "").strip():
        errors.append("Un dossier doit être associé à ce document.")

    category = data.get("category", "")
    if category and category not in VALID_CATEGORIES:
        errors.append("Catégorie invalide.")

    return errors


_ACCEPTED_FORMATS_LABEL = (
    "PDF, documents Office/OpenDocument/RTF (DOC/DOCX/XLS/XLSX/PPT/PPTX/"
    "ODT/ODS/ODP/RTF), images (JPG/PNG/TIFF/HEIC/HEIF/WEBP/GIF/BMP), "
    "courriels (EML/MSG), texte (TXT/CSV/MD), archives (ZIP/7Z/RAR), "
    "audio et vidéo"
)


def _validate_file(filename: str, file_size: int) -> list[str]:
    """Validate file name, extension and size. Returns list of error messages."""
    errors: list[str] = []

    if not filename:
        errors.append("Le nom du fichier est requis.")
        return errors

    # Check extension
    ext = ""
    if "." in filename:
        ext = "." + filename.rsplit(".", 1)[1].lower()

    if ext not in ALLOWED_EXTENSIONS:
        errors.append(
            f"Type de fichier non autorisé. Formats acceptés : {_ACCEPTED_FORMATS_LABEL}."
        )

    if file_size > MAX_FILE_SIZE:
        errors.append("Le fichier dépasse la taille maximale de 200 Mo.")

    if file_size == 0:
        errors.append("Le fichier est vide.")

    return errors


# Bounded sniff probe: covers every magic below plus the first header
# line of an RFC 822 message (the .eml heuristic).
_SNIFF_PROBE_BYTES = 512


def _looks_like_eml(head: bytes) -> bool:
    """True when *head* opens like an RFC 822/5322 message.

    .eml has no magic bytes, so the test is structural: after an optional
    UTF-8 BOM (some export tools prepend one), the first line must be a
    header field — a 1-77 byte field name of printable US-ASCII (no
    space, no control char) followed by a colon. Single pass over the
    bounded probe, no regex (CWE-1333 linearity doctrine). A leading
    mbox « From  » line fails (space before any colon) — deliberate.
    """
    if head.startswith(b"\xef\xbb\xbf"):
        head = head[3:]
    line = head.split(b"\n", 1)[0].rstrip(b"\r")
    name, sep, _value = line.partition(b":")
    if not sep or not 0 < len(name) <= 77:
        return False
    return all(33 <= b <= 126 for b in name)


def _looks_like_text(head: bytes) -> bool:
    """True when *head* is non-empty printable UTF-8 or CP1252 text without
    NUL or binary control bytes. Checked only after binary magic bytes."""
    if head.startswith(b"\xef\xbb\xbf"):
        head = head[3:]
    if not head:
        return False
    if any(b == 0x7F or (b < 0x20 and b not in (0x09, 0x0A, 0x0C, 0x0D)) for b in head):
        return False
    try:
        head.decode("utf-8")
        return True
    except UnicodeDecodeError as exc:
        # Handle a multi-byte UTF-8 sequence split at the 512-byte probe cut.
        if len(head) >= _SNIFF_PROBE_BYTES - 3 and exc.start >= len(head) - 3:
            try:
                head[:exc.start].decode("utf-8")
                return True
            except UnicodeDecodeError:
                pass
    try:
        decoded = head.decode("cp1252")
    except UnicodeDecodeError:
        return False
    return not any(0x80 <= ord(ch) <= 0x9F for ch in decoded)


def _sniff_content_type(file_stream: BinaryIO, ext: str) -> Optional[str]:
    """Sniff the MIME type from the stream's magic bytes (stdlib only).

    Reads the first bytes of *file_stream* then seeks back to the start.
    Returns the detected MIME type, or None when no known signature
    matches. Two container signatures are ambiguous and resolved by the
    caller-supplied extension: PK (any zip — .docx vs .zip) and OLE2
    (any compound document — .doc vs .msg). .eml has no signature at
    all, so it is recognized LAST via the header-shape heuristic — a
    real magic always wins over it (a PDF renamed .eml sniffs as PDF,
    then fails the extension-agreement check upstream).
    """
    try:
        header = file_stream.read(_SNIFF_PROBE_BYTES)
        file_stream.seek(0)
    except Exception as exc:
        logger.warning("_sniff_content_type: stream read failed: %s", type(exc).__name__)
        return None
    return _sniff_header(header, ext)


_HEIF_BRANDS = frozenset({
    b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"hevm", b"hevs",
    b"mif1", b"msf1",
})
_HEIC_PRIMARY_BRANDS = frozenset({
    b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"hevm", b"hevs",
})
_M4A_BRANDS = frozenset({b"M4A ", b"M4B ", b"mp42", b"isom", b"iso2", b"dash"})
_QT_ATOMS = frozenset({b"moov", b"mdat", b"wide", b"free", b"skip"})


def _sniff_iso_bmff(header: bytes, ext: str) -> Optional[str]:
    """Sniff ISO Base Media File Format (``ftyp`` box) subtypes."""
    box_size = int.from_bytes(header[:4], "big")
    if not (12 <= box_size <= 4096 and box_size % 4 == 0):
        return None
    brand = header[8:12]
    box_end = min(len(header), box_size if box_size >= 16 else len(header))
    compat = {
        header[i : i + 4]
        for i in range(16, box_end - 3, 4)
    }
    all_brands = {brand} | compat
    if all_brands & _HEIF_BRANDS:
        if ext == ".heic":
            return "image/heic"
        if ext == ".heif":
            return "image/heif"
        if brand in _HEIC_PRIMARY_BRANDS or brand in _HEIF_BRANDS:
            return "image/heic" if brand in _HEIC_PRIMARY_BRANDS else "image/heif"
    if brand == b"qt  ":
        return "video/quicktime"
    if ext == ".m4a" and (brand in _M4A_BRANDS or b"M4A " in compat):
        return "audio/mp4"
    if brand in (b"M4A ", b"M4B "):
        return "audio/mp4"
    if all(32 <= b <= 126 for b in brand):
        if ext == ".mov":
            return "video/quicktime"
        return "video/mp4"
    return None


_BMP_DIB_HEADER_SIZES = frozenset({12, 16, 40, 52, 56, 64, 108, 124})


def _is_valid_bmp_header(header: bytes) -> bool:
    if len(header) < 18 or not header.startswith(b"BM"):
        return False
    if header[6:10] != b"\x00\x00\x00\x00":
        return False
    file_size = int.from_bytes(header[2:6], "little")
    pixel_offset = int.from_bytes(header[10:14], "little")
    dib_size = int.from_bytes(header[14:18], "little")
    if dib_size not in _BMP_DIB_HEADER_SIZES:
        return False
    min_offset = 14 + dib_size
    if pixel_offset < min_offset:
        return False
    if file_size and file_size < min_offset:
        return False
    return True


def _sniff_header(header: bytes, ext: str) -> Optional[str]:
    """Decide the MIME type from already-read leading bytes.

    Same contract as _sniff_content_type — this bytes-level seam exists so
    the GCS-side ingestion path (ingest_blob_as_document) can sniff a
    512-byte ranged read without ever holding the object's stream.
    All binary signatures run BEFORE text heuristics (.eml/.txt/.csv/.md).
    """
    if not isinstance(header, bytes):
        return None
    if header.startswith(b"%PDF-"):
        return "application/pdf"
    if header.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if header.startswith(b"\x89\x50\x4e\x47"):
        return "image/png"
    if header.startswith(b"\x49\x49\x2a\x00") or header.startswith(b"\x4d\x4d\x00\x2a"):
        return "image/tiff"
    if header.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if _is_valid_bmp_header(header):
        return "image/bmp"
    if len(header) >= 12 and header[:4] == b"RIFF":
        riff_kind = header[8:12]
        if riff_kind == b"WEBP":
            return "image/webp"
        if riff_kind == b"WAVE":
            return "audio/wav"
        if riff_kind == b"AVI ":
            return "video/x-msvideo"
        return None
    if header.startswith(b"OggS"):
        return "audio/ogg"
    if header.startswith(b"fLaC"):
        return "audio/flac"
    if header.startswith(b"7z\xbc\xaf\x27\x1c"):
        return "application/x-7z-compressed"
    if header.startswith((b"Rar!\x1a\x07\x00", b"Rar!\x1a\x07\x01\x00")):
        return "application/vnd.rar"
    if header.startswith(b"\x1a\x45\xdf\xa3"):
        if ext == ".webm":
            return "video/webm"
        if ext == ".mkv":
            return "video/x-matroska"
        return None
    if header.startswith(b"{\\rtf"):
        return "application/rtf"
    if len(header) >= 12 and header[4:8] == b"ftyp":
        iso_mime = _sniff_iso_bmff(header, ext)
        if iso_mime is not None:
            return iso_mime
    if (
        len(header) >= 8
        and header[4:8] in _QT_ATOMS
        and (int.from_bytes(header[:4], "big") >= 8 or int.from_bytes(header[:4], "big") == 1)
    ):
        return "video/quicktime" if ext == ".mov" else None
    if header.startswith(b"\xd0\xcf\x11\xe0"):
        # OLE2 compound document — legacy Word, Outlook .msg, Excel, PowerPoint
        if ext == ".doc":
            return "application/msword"
        if ext == ".msg":
            return "application/vnd.ms-outlook"
        if ext == ".xls":
            return "application/vnd.ms-excel"
        if ext == ".ppt":
            return "application/vnd.ms-powerpoint"
        return None
    if header.startswith(b"\x50\x4b\x03\x04"):
        # ZIP container — Office OOXML (.docx/.xlsx/.pptx), OpenDocument
        # (.odt/.ods/.odp), or .zip archive; macro-enabled (.docm/.xlsm/.pptm)
        # intentionally stay refused.
        if ext == ".docx":
            return "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        if ext == ".xlsx":
            return "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        if ext == ".pptx":
            return "application/vnd.openxmlformats-officedocument.presentationml.presentation"
        if ext == ".odt":
            return "application/vnd.oasis.opendocument.text"
        if ext == ".ods":
            return "application/vnd.oasis.opendocument.spreadsheet"
        if ext == ".odp":
            return "application/vnd.oasis.opendocument.presentation"
        if ext == ".zip":
            return "application/zip"
        return None
    if header.startswith(b"ID3"):
        return "audio/mpeg"
    if (
        ext == ".mp3"
        and len(header) >= 4
        and header[0] == 0xFF
        and (header[1] & 0xE0) == 0xE0
        and (header[1] & 0x18) != 0x08
        and (header[1] & 0x06) != 0x00
        and (header[2] & 0xF0) != 0xF0
        and (header[2] & 0x0C) != 0x0C
    ):
        return "audio/mpeg"
    if ext == ".eml" and _looks_like_eml(header):
        return "message/rfc822"
    if ext == ".txt" and _looks_like_text(header):
        return "text/plain"
    if ext == ".csv" and _looks_like_text(header):
        return "text/csv"
    if ext == ".md" and _looks_like_text(header):
        return "text/markdown"
    return None


def format_file_size(size_bytes: int) -> str:
    """Format byte count into human-readable string (Ko/Mo)."""
    if size_bytes < 1024:
        return f"{size_bytes} o"
    elif size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} Ko"
    else:
        return f"{size_bytes / (1024 * 1024):.1f} Mo"


def get_file_icon(file_type: str) -> str:
    """Return an icon category string based on MIME type."""
    return FILE_TYPE_ICONS.get(file_type, "file")


def _storage_uid(user_id: object) -> tuple[Optional[str], list[str]]:
    """The uid a Storage path may be written under, or a French refusal.

    ``utils.storage_identity.require_uid`` decides; this only turns its
    exception into the model convention ``(value, errors)``.
    """
    try:
        return storage_identity.require_uid(user_id), []
    except storage_identity.StorageIdentityUnavailable as exc:
        return None, [storage_identity.public_message(exc)]


def _prepare_document_record(
    dossier_id: str,
    dossier_file_number: str,
    filename: str,
    ext: str,
    content_type: str,
    file_size: int,
    metadata: dict,
    user_id: str,
    *,
    document_id: Optional[str] = None,
    category_source: str = "juriste",
    portail: Optional[dict] = None,
    analyse_seed: Optional[dict] = None,
    lawyer_set_category: bool = False,
    generated_from_invoice: Optional[dict] = None,
    from_admin_receipt: Optional[dict] = None,
) -> tuple[Optional[dict], list[str]]:
    """Build and validate the Firestore document record and Storage path.

    Validates whitelisted *metadata*, storage *user_id*, optional reserved
    UUIDv4 *document_id*, and provenance keywords (``portail``,
    ``analyse_seed``, ``generated_from_invoice``, ``from_admin_receipt``).
    """
    uid, uid_errors = _storage_uid(user_id)
    if uid_errors:
        return None, uid_errors
    if document_id is not None and not is_canonical_uuid4(document_id):
        return None, [INVALID_DOCUMENT_ID]
    if category_source not in _POSABLE_CATEGORY_SOURCES:
        return None, ["Provenance de catégorie invalide."]
    if analyse_seed is not None and not _is_protection_seed(analyse_seed):
        return None, [PROTECTION_SEED_ERROR]
    fields, errors = _record_metadata(metadata)
    portail_fields, portail_errors = _portail_fields(portail)
    errors += portail_errors
    invoice_fields, invoice_errors = _generated_from_invoice_fields(
        generated_from_invoice)
    errors += invoice_errors
    receipt_fields, receipt_errors = _from_admin_receipt_fields(
        from_admin_receipt)
    errors += receipt_errors
    if errors:
        return None, errors

    merged = {**_default_doc(), **fields, **portail_fields, **invoice_fields,
              **receipt_fields}
    merged["dossier_id"] = dossier_id
    merged["dossier_file_number"] = dossier_file_number
    merged["category_source"] = category_source
    merged["category_set_by_lawyer"] = (
        bool(lawyer_set_category) and category_source == "juriste")
    if analyse_seed is not None:
        merged["analyse"] = dict(analyse_seed)

    folder_id = merged.get("folder_id")
    if folder_id:
        from models.folder import get_folder
        folder = get_folder(dossier_id, folder_id)
        if not folder:
            return None, ["Le dossier de destination est introuvable."]

    hearing_id = merged.get("hearing_id")
    if hearing_id:
        from models.hearing import get_hearing_strict
        try:
            linked_hearing = get_hearing_strict(hearing_id)
        except Exception:
            return None, [concurrency.READ_UNAVAILABLE_ERROR]
        if not linked_hearing:
            return None, ["Événement du calendrier introuvable."]
        if not dossier_id or (linked_hearing.get("dossier_id") or "") != dossier_id:
            return None, ["Ce document n'appartient pas au même dossier que l'événement."]

    meta_errors = _validate_metadata(merged)
    if meta_errors:
        return None, meta_errors

    now = datetime.now(timezone.utc)
    document_id = document_id or str(uuid.uuid4())

    printable = "".join(ch for ch in filename if ch.isprintable())
    safe_filename = secure_filename(printable)
    if len(safe_filename) > 200:
        safe_filename = safe_filename[: 200 - len(ext)] + ext
    if not safe_filename or not safe_filename.lower().endswith(ext):
        safe_filename = "document" + ext
    storage_path = f"users/{uid}/dossiers/{dossier_id}/documents/{document_id}/{safe_filename}"

    merged.update({
        "id": document_id,
        "filename": safe_filename,
        "original_filename": filename,
        "display_name": merged.get("display_name") or filename.rsplit(".", 1)[0],
        "file_type": content_type,
        "file_size": file_size,
        "storage_path": storage_path,
    })
    provenance.stamp_create(merged, now)
    return merged, []


def ingest_blob_as_document(
    source_blob,
    dossier_id: str,
    dossier_file_number: str,
    filename: str,
    metadata: dict,
    user_id: str,
    *,
    document_id: Optional[str] = None,
    category_source: str = "juriste",
    portail: Optional[dict] = None,
    analyse_seed: Optional[dict] = None,
    lawyer_set_category: bool = False,
    from_admin_receipt: Optional[dict] = None,
) -> tuple[Optional[dict], list[str]]:
    """Ingest an existing GCS object via server-side rewrite and create its record.

    Validates blob size metadata and 512-byte ranged sniff probe so bytes never
    transit the App Engine 32 MB request/response limit. Uses ``if_generation_match=0``
    and ``create()`` (with optional reserved UUIDv4 ``document_id``) so retries
    adopt/settle the exact committed record rather than creating duplicates or
    deleting another attempt's object; uncertain outcomes keep all objects and
    return :data:`concurrency.WRITE_OUTCOME_UNCERTAIN_ERROR`.
    """
    _, uid_errors = _storage_uid(user_id)
    if uid_errors:
        return None, uid_errors
    if document_id is not None and not is_canonical_uuid4(document_id):
        return None, [INVALID_DOCUMENT_ID]
    file_errors = _validate_file(filename, int(source_blob.size or 0))
    if file_errors:
        return None, file_errors
    ext = "." + filename.rsplit(".", 1)[1].lower()  # validated above

    try:
        header = source_blob.download_as_bytes(
            start=0, end=_SNIFF_PROBE_BYTES - 1
        )
    except Exception as exc:
        logger.warning(
            "ingest_blob: header read failed: %s", type(exc).__name__
        )
        return None, [_INGEST_READ_FAILED]
    content_type = _sniff_header(header, ext)
    if not content_type or content_type not in ALLOWED_MIME_TYPES:
        return None, [
            "Le contenu du fichier ne correspond à aucun format autorisé. "
            f"Formats acceptés : {_ACCEPTED_FORMATS_LABEL}."
        ]
    if EXTENSION_MIME_TYPES.get(ext) != content_type:
        return None, ["Le contenu du fichier ne correspond pas à son extension."]

    size = int(source_blob.size or 0)
    reserved = document_id is not None
    merged, errors = _prepare_document_record(
        dossier_id, dossier_file_number, filename, ext,
        content_type, size, metadata, user_id,
        document_id=document_id, category_source=category_source,
        portail=portail, analyse_seed=analyse_seed,
        lawyer_set_category=lawyer_set_category,
        from_admin_receipt=from_admin_receipt,
    )
    if errors:
        return None, errors
    storage_path = merged["storage_path"]
    document_id = merged["id"]
    ref = db.collection(COLLECTION).document(document_id)

    if reserved:
        # A replay whose first attempt FINISHED: answer it, copy nothing.
        # Fails closed — an unreadable record is not « no record ».
        try:
            snap = ref.get()
        except Exception:
            log_unexpected("document ingest: reserved record unreadable",
                           document_id=document_id)
            return None, [_INGEST_FAILED]
        if snap.exists:
            return _noted(_same_ingested(snap.to_dict() or {}, dossier_id, size))

    created_generation = None
    try:
        bucket = storage.bucket()
        dest = bucket.blob(storage_path)
        # GCS-side rewrite (loops for large objects), CREATE-ONLY: the same
        # precondition on every call of the loop (GCS requires the
        # continuation calls to repeat the first one's parameters).
        try:
            token, _, _ = dest.rewrite(source_blob, if_generation_match=0)
            while token is not None:
                token, _, _ = dest.rewrite(
                    source_blob, token=token, if_generation_match=0
                )
        except PreconditionFailed:
            # Someone else wrote this path: never overwrite it, never
            # delete it. Already ingested (a concurrent finalization of the
            # same upload committed) → its document is the answer. No record
            # yet (that call is still between its copy and its record, or
            # died there) → adopt the object only when it IS this source's
            # bytes; the record's create() below settles who wins. A record
            # that cannot be read is UNKNOWN — that finalization may have
            # filed this upload: never adopt nor refuse over it (a 412 means
            # this call wrote nothing, so nothing is deleted either).
            if reserved:
                outcome, stored = _settle_ingested(ref)
                if outcome == concurrency.WRITE_UNKNOWN:
                    return _uncertain(ref, dossier_id)
                if outcome == concurrency.WRITE_LANDED:
                    landed = _same_ingested(stored, dossier_id, size)
                    if landed[0] is not None:
                        return _noted(landed)
            verdict = _object_verdict(dest, source_blob)
            if verdict is None:
                # The occupant could not be reloaded: unknown, never
                # « another file occupies… » — a content refusal, on which
                # the connector settles its ticket and DISCARDS the upload,
                # for a read that merely blipped. Nothing was filed (the
                # record is absent, or the id fresh) and this call wrote
                # nothing: the same call may succeed.
                return None, [_INGEST_FAILED]
            if not verdict:
                return None, [_INGEST_OCCUPIED]
        else:
            created_generation = dest.generation
        # The destination gets the SNIFFED type — never the source's
        # client-declared one — and the attachment discipline of the
        # non-previewable types; the precondition keeps the patch on the
        # generation this call wrote or adopted.
        dest.content_type = content_type
        if content_type in _ATTACHMENT_ONLY_TYPES:
            dest.content_disposition = "attachment"
        dest.patch(if_generation_match=dest.generation)
    except Exception as exc:
        logger.warning(
            "ingest_blob failed for document %s: %s",
            document_id, type(exc).__name__,
        )
        if not reserved:
            # A fresh id no create() has been sent for: no record can hold
            # it, so this call's own generation goes and nothing was filed.
            _delete_own_object(storage_path, created_generation)
            return None, [_INGEST_FAILED]
        # Another finalization may have adopted this generation (412) or consumed
        # staging concurrently: settle object fate via one document read.
        return _after_failure(ref, dossier_id, size, storage_path,
                              created_generation)

    try:
        if analyse_seed is None:
            ref.create(merged)
        else:
            # Record and seed analysis commit together under create() precondition.
            batch = db.batch()
            batch.create(ref, merged)
            batch.set(
                ref.collection(ANALYSES_SUBCOLLECTION).document(
                    merged["analyse"]["analyse_id"]),
                merged["analyse"],
            )
            batch.commit()
    except AlreadyExists:
        if not reserved:
            # Fresh uuid4 only this call holds: AlreadyExists means a prior
            # attempt of this call landed, so return merged without re-reading.
            return _noted((merged, []))
        # Another finalization of this upload committed this id (or this
        # call's own retried create did). Its record is the answer when it
        # is the same document, this call's copy removed only when that
        # record names another path; an unreadable one is UNKNOWN — never
        # « nothing filed » against the server's own AlreadyExists.
        return _after_failure(ref, dossier_id, size, storage_path,
                              created_generation, exists=True)
    except Exception as exc:
        logger.warning(
            "ingest_blob failed for document %s: %s",
            document_id, type(exc).__name__,
        )
        # An error on a write does not prove it did not land: the commit
        # may have gone through and only its answer been lost. The record
        # then points at this copy, which must outlive the failure — and it
        # IS this call's answer (reserved or fresh, the id is this upload's).
        # ONE read settles it; unreadable, the outcome is UNKNOWN.
        return _after_failure(ref, dossier_id, size, storage_path,
                              created_generation)

    provenance.note_commit(COLLECTION, document_id)
    return merged, []


def _mark_onedrive_deleted(kind: str, *parts: str) -> None:
    """Best-effort post-commit mirror tombstone (never raises)."""
    try:
        from services import miroir_onedrive

        miroir_onedrive.mark_deleted(kind, *parts)
    except Exception as exc:
        logger.warning(
            "document onedrive tombstone failed (%s): %s",
            kind,
            type(exc).__name__,
        )


def _noted(result: tuple[Optional[dict], list[str]]) -> tuple[Optional[dict], list[str]]:
    """*result*, with its commit noted when it carries a record.

    The ingestion paths that ANSWER with an already-committed record (a
    replay, a concurrent twin, a commit whose answer was lost): the record
    exists, so a failure after it in the caller must read as committed."""
    doc, _errors = result
    if doc is not None and doc.get("id"):
        provenance.note_commit(COLLECTION, doc["id"])
    return result


_INGEST_FAILED = "Erreur lors du versement. Veuillez réessayer."
_INGEST_READ_FAILED = "Lecture du fichier source impossible. Réessayez."
# Retryable storage/read errors preserve the upload ticket bytes for retry;
# content refusals and CONCURRENCY UNCERTAIN errors are excluded so uploads
# cannot duplicate or consume 200 MB on transient store blips.
RETRYABLE_INGEST_ERRORS = (_INGEST_FAILED, _INGEST_READ_FAILED)
_INGEST_OCCUPIED = (
    "Un autre fichier occupe déjà l'emplacement de ce document : rien n'a "
    "été versé, et rien n'a été supprimé. Téléversez le fichier de nouveau."
)
_INGEST_CONFLICT = (
    "Un autre document porte déjà cet identifiant : rien n'a été versé."
)


def _same_ingested(
    existing: dict, dossier_id: str, size: int
) -> tuple[Optional[dict], list[str]]:
    """The committed record, when it is this ingestion's document."""
    if (existing.get("dossier_id") == dossier_id
            and int(existing.get("file_size") or 0) == size):
        return _migrate_category(existing), []
    return None, [_INGEST_CONFLICT]


def _settle_ingested(ref) -> tuple[str, Optional[dict]]:
    """What the store holds under *ref* after a failure, read ONCE:
    ``(concurrency.WRITE_LANDED, stored)``, ``(concurrency.WRITE_ABSENT,
    None)``, or ``(concurrency.WRITE_UNKNOWN, None)`` when the read fails —
    never « no record ». The three outcomes of
    ``concurrency.settle_failed_create``, without its premise that a record
    found can only be this call's: under a RESERVED id it may be a
    concurrent finalization's, which the caller judges with
    :func:`_same_ingested`. Never raises."""
    try:
        snap = ref.get()
    except Exception:
        return concurrency.WRITE_UNKNOWN, None
    if not snap.exists:
        return concurrency.WRITE_ABSENT, None
    return concurrency.WRITE_LANDED, snap.to_dict() or {}


def _uncertain(ref, dossier_id: str) -> tuple[None, list[str]]:
    """The answer of a filing whose outcome is UNKNOWN: its record could not
    be read after a failure that may have committed it. Every object is
    KEPT (a record may point at this call's copy). The ERROR line carries
    the ids an operator needs to settle it by hand, and never a traceback:
    a Storage error's text names the object, whose last segment is the
    client's file name."""
    log_unexpected("document ingest: filing uncertain", exc_info=False,
                   document_id=ref.id, dossier_id=dossier_id)
    return None, [concurrency.WRITE_OUTCOME_UNCERTAIN_ERROR]


def _after_failure(ref, dossier_id: str, size: int, storage_path: str,
                   generation, *, exists: bool = False):
    """Settle a filing whose copy, patch or ``create()`` FAILED, from ONE
    read of its record (:func:`_settle_ingested`), which decides both the
    object's fate and the answer:

    * a record → the answer when it is this ingestion's document
      (:func:`_same_ingested`, a conflict otherwise); this call's copy stays
      unless that record names another path;
    * no record → this call's own generation is deleted and nothing was
      filed (``_INGEST_FAILED``, true now) — unless the server has just
      answered that the record EXISTS (*exists*): absent then is a
      contradiction, so UNKNOWN;
    * the read failing → UNKNOWN (:func:`_uncertain`): every object kept.

    It replaces a rollback check and a read-back that were two independent
    reads, each swallowing its failure into « no record »: an unreadable
    store answered « réessayez » over a commit that had landed."""
    outcome, stored = _settle_ingested(ref)
    if outcome == concurrency.WRITE_LANDED:
        if stored.get("storage_path") != storage_path:
            _delete_own_object(storage_path, generation)
        return _noted(_same_ingested(stored, dossier_id, size))
    if outcome == concurrency.WRITE_ABSENT and not exists:
        _delete_own_object(storage_path, generation)
        return None, [_INGEST_FAILED]
    return _uncertain(ref, dossier_id)


def _object_verdict(dest, source) -> Optional[bool]:
    """Whether *dest* (an existing object) holds exactly *source*'s bytes:
    ``True``, ``False`` (other bytes, or not proven), or ``None`` when *dest*
    could not be reloaded — unknown, never « other bytes ».

    Size, then a stored checksum both sides carry (MD5, else CRC32C —
    a rewrite preserves both); no common checksum is « not proven ».
    """
    import hmac

    try:
        dest.reload()
    except Exception:
        return None
    if dest.size is None or int(dest.size) != int(source.size or 0):
        return False
    for attr in ("md5_hash", "crc32c"):
        mine, theirs = getattr(dest, attr, None), getattr(source, attr, None)
        if isinstance(mine, str) and isinstance(theirs, str) and mine and theirs:
            return hmac.compare_digest(mine, theirs)
    return False


def _same_object(dest, source) -> bool:
    """True when *dest* (an existing object) holds exactly *source*'s bytes
    — :func:`_object_verdict` as a boolean, an unreadable *dest* reading as
    « not proven ». ``models/piece_identite`` keeps this boolean: its own
    refusal of that case (« id proof: object occupied ») is unchanged."""
    return _object_verdict(dest, source) is True


def _delete_own_object(storage_path: str, generation) -> None:
    """Delete the object at *storage_path* ONLY at the generation this call
    wrote. ``None`` — this call wrote nothing there — deletes nothing."""
    if generation is None:
        return
    try:
        storage.bucket().blob(storage_path).delete(
            if_generation_match=generation
        )
    except (NotFound, PreconditionFailed):
        # Gone already, or no longer this call's generation: either way
        # there is nothing of ours left to delete.
        pass
    except Exception as exc:
        # The class only, never the traceback: a Storage error's text names
        # the object, whose last segment is the client's file name.
        log_unexpected("document ingest: own copy rollback failed",
                       exc_info=False, error_type=type(exc).__name__)


def upload_document(
    dossier_id: str,
    dossier_file_number: str,
    file_stream,
    filename: str,
    file_size: int,
    metadata: dict,
    user_id: str,
    *,
    category_source: str = "juriste",
    generated_from_invoice: Optional[dict] = None,
) -> tuple[Optional[dict], list[str]]:
    """Upload a file to Firebase Storage and create a Firestore document record.

    Settles ``create()`` errors by reading back the fresh UUID so uncertain
    writes never delete a landed file or invite duplicate retries.
    """
    _, uid_errors = _storage_uid(user_id)
    if uid_errors:
        return None, uid_errors
    file_errors = _validate_file(filename, file_size)
    if file_errors:
        return None, file_errors

    ext = ""
    if "." in filename:
        ext = "." + filename.rsplit(".", 1)[1].lower()

    # Sniff MIME from magic bytes; never trust client filename for stored Content-Type.
    content_type = _sniff_content_type(file_stream, ext)
    if not content_type or content_type not in ALLOWED_MIME_TYPES:
        return None, [
            "Le contenu du fichier ne correspond à aucun format autorisé. "
            f"Formats acceptés : {_ACCEPTED_FORMATS_LABEL}."
        ]
    if EXTENSION_MIME_TYPES.get(ext) != content_type:
        return None, ["Le contenu du fichier ne correspond pas à son extension."]

    merged, errors = _prepare_document_record(
        dossier_id, dossier_file_number, filename, ext,
        content_type, file_size, metadata, user_id,
        category_source=category_source,
        generated_from_invoice=generated_from_invoice,
    )
    if errors:
        return None, errors
    storage_path = merged["storage_path"]
    document_id = merged["id"]

    # Log only document ID and exception type; paths/filenames contain client names.
    try:
        bucket = storage.bucket()
        blob = bucket.blob(storage_path)
        if content_type in _ATTACHMENT_ONLY_TYPES:
            # Force download even when signed without a Content-Disposition override.
            blob.content_disposition = "attachment"
        blob.upload_from_file(file_stream, content_type=content_type)
    except Exception as exc:
        logger.warning("upload_document failed for document %s: %s", document_id, type(exc).__name__)
        return None, ["Erreur lors du téléversement. Veuillez réessayer."]

    ref = db.collection(COLLECTION).document(document_id)
    try:
        ref.create(merged)
    except AlreadyExists:
        # Fresh UUID: AlreadyExists means an earlier attempt landed before a client retry.
        return _noted((merged, []))
    except Exception as exc:
        logger.warning("upload_document failed for document %s: %s", document_id, type(exc).__name__)
        # Re-read fresh ID so a landed commit retains its Storage object.
        outcome, stored = _settle_ingested(ref)
        if outcome == concurrency.WRITE_LANDED:
            return _noted(_same_ingested(stored, dossier_id, file_size))
        if outcome == concurrency.WRITE_ABSENT:
            _delete_own_object(storage_path, blob.generation)
            return None, ["Erreur lors du téléversement. Veuillez réessayer."]
        return _uncertain(ref, dossier_id)

    provenance.note_commit(COLLECTION, document_id)
    return merged, []


def get_document_strict(document_id: str) -> Optional[dict]:
    """Fetch a document by ID; returns ``None`` if absent or non-addressable, propagates read errors."""
    if not is_addressable_id(document_id):
        return None
    doc = db.collection(COLLECTION).document(document_id).get()
    if doc.exists:
        return _migrate_category(doc.to_dict() or {})
    return None


def get_document(document_id: str) -> Optional[dict]:
    """Fetch document metadata by ID (rejects non-addressable IDs so subcollections cannot match)."""
    if not is_addressable_id(document_id):
        return None
    try:
        doc = db.collection(COLLECTION).document(document_id).get()
        if doc.exists:
            return _migrate_category(doc.to_dict())
    except Exception as exc:
        logger.warning("get_document failed for %s: %s", sanitize_log_value(document_id), exc)
    return None


def find_generated_for_invoice(invoice_id: str) -> list[dict]:
    """Return documents generated from *invoice_id*, newest first; propagates read errors."""
    if not is_addressable_id(invoice_id):
        return []
    rows = [
        _migrate_category(snap.to_dict() or {})
        for snap in db.collection(COLLECTION)
        .where(filter=FieldFilter("source_invoice_id", "==", invoice_id))
        .stream()
    ]
    rows.sort(
        key=lambda d: d.get("created_at") or datetime.min.replace(tzinfo=timezone.utc),
        reverse=True,
    )
    return rows


def find_receipt_copies(transaction_id: str) -> list[dict]:
    """Return documents copying admin-ledger receipt *transaction_id*, newest first; fails closed."""
    if not is_addressable_id(transaction_id):
        return []
    rows = [
        _migrate_category(snap.to_dict() or {})
        for snap in db.collection(COLLECTION)
        .where(filter=FieldFilter(
            "source_admin_transaction_id", "==", transaction_id))
        .stream()
    ]
    rows.sort(
        key=lambda d: d.get("created_at") or datetime.min.replace(tzinfo=timezone.utc),
        reverse=True,
    )
    return rows


def list_documents_for_hearing_strict(hearing_id: str) -> list[dict]:
    """Documents linked to calendar event *hearing_id*, newest first — STRICT.

    Single-field equality query on ``hearing_id`` (automatic index; no composite
    index required). Read failures propagate so callers do not mistake an outage
    for an empty attachment list.
    """
    if not is_addressable_id(hearing_id):
        return []
    rows = [
        _migrate_category(snap.to_dict() or {})
        for snap in db.collection(COLLECTION)
        .where(filter=FieldFilter("hearing_id", "==", hearing_id))
        .stream()
    ]
    rows.sort(
        key=lambda d: d.get("created_at") or datetime.min.replace(tzinfo=timezone.utc),
        reverse=True,
    )
    return rows


def list_documents_for_hearing(hearing_id: str) -> list[dict]:
    """Fail-open wrapper of :func:`list_documents_for_hearing_strict` for display."""
    if not is_addressable_id(hearing_id):
        return []
    try:
        return list_documents_for_hearing_strict(hearing_id)
    except Exception as exc:
        logger.warning(
            "list_documents_for_hearing failed for %s: %s",
            sanitize_log_value(hearing_id), type(exc).__name__,
        )
        return []


# Sentinel value: distinguishes "no folder filter" from "filter to root (None)"
_UNSET = object()


def list_documents(
    dossier_id: Optional[str] = None,
    folder_id: object = _UNSET,
    category: Optional[str] = None,
    search: Optional[str] = None,
    sort_by: str = "created_at",
) -> list[dict]:
    """Return documents, optionally filtered by dossier, folder, category, search.

    folder_id behaviour:
    - _UNSET (default): no folder filter, return all documents
    - None: return only documents at dossier root (folder_id is None)
    - str: return only documents in that specific folder
    - When search is active, folder_id filter is ignored (search across all)
    """
    try:
        query = db.collection(COLLECTION)

        if dossier_id:
            query = query.where(filter=FieldFilter("dossier_id", "==", dossier_id))

        if category and category in VALID_CATEGORIES:
            query = query.where(filter=FieldFilter("category", "==", category))

        if not search and isinstance(folder_id, str) and folder_id:
            query = query.where(filter=FieldFilter("folder_id", "==", folder_id))

        # Read-time category migration (display). The server-side category
        # filter above still matches the STORED key, so a legacy « entente »
        # doc surfaces under « autre » only after the one-shot script rewrites
        # it — acceptable (same as the dossier migration net).
        results = [_migrate_category(doc.to_dict()) for doc in query.stream()]

        # Client-side search (across all folders)
        if search:
            term = search.lower()
            filtered = []
            for d in results:
                searchable = " ".join([
                    d.get("display_name", ""),
                    d.get("filename", ""),
                    # Les DEUX textes du document, plus la provenance —
                    # « la note d'honoraires de la facture 2026-003 » se
                    # retrouve encore par son numéro.
                    (d.get("analyse") or {}).get("resume", ""),
                    d.get("notes_internes", ""),
                    d.get("genere_depuis", ""),
                    " ".join(d.get("tags", [])),
                ]).lower()
                if term in searchable:
                    filtered.append(d)
            results = filtered
        elif folder_id is not _UNSET:
            results = [d for d in results if d.get("folder_id") == folder_id]

        if sort_by == "name":
            results.sort(key=lambda d: (d.get("display_name") or "").lower())
        elif sort_by == "size":
            results.sort(key=lambda d: d.get("file_size", 0), reverse=True)
        else:
            results.sort(
                key=lambda d: d.get("created_at") or datetime.min.replace(tzinfo=timezone.utc),
                reverse=True,
            )

        return results
    except Exception:
        return []


def _landing_query(category: Optional[str] = None) -> "firestore.Query":
    """Return ordered cross-dossier query ``(created_at DESC, __name__ DESC)`` for pagination and count."""
    query = db.collection(COLLECTION)
    if category and category in VALID_CATEGORIES:
        query = query.where(filter=FieldFilter("category", "==", category))
    return query.order_by(
        "created_at", direction=firestore.Query.DESCENDING
    ).order_by("__name__", direction=firestore.Query.DESCENDING)


def count_documents_page(category: Optional[str] = None) -> Optional[int]:
    """Return ordered document count, or ``None`` on error (never ``0``; fails open for pager controls)."""
    try:
        values = aggregation_values(
            _landing_query(category).count(alias="n").get())
        n = values.get("n")
        return int(n) if n is not None else None
    except Exception as exc:
        logger.warning("count_documents_page: aggregation failed: %s",
                       type(exc).__name__)
        return None


def count_documents_unordered(category: Optional[str] = None) -> Optional[int]:
    """Return unordered count (or ``None`` on error) to detect docs missing ``created_at``."""
    try:
        query = db.collection(COLLECTION)
        if category and category in VALID_CATEGORIES:
            query = query.where(filter=FieldFilter("category", "==", category))

        values = aggregation_values(query.count(alias="n").get())
        n = values.get("n")
        return int(n) if n is not None else None
    except Exception as exc:
        logger.warning("count_documents_unordered: aggregation failed: %s",
                       type(exc).__name__)
        return None


def list_documents_page(
    category: Optional[str] = None,
    limit: int = PAGE_SIZE,
    cursor: Optional[str] = None,
    offset: int = 0,
) -> tuple[list[dict], Optional[str]]:
    """Return one page of documents newest first (fails closed on read error)."""
    if offset and cursor:
        raise ValueError("cursor et offset s'excluent — chacun nomme une position")
    query = _landing_query(category)
    if offset:
        query = query.offset(offset)
    else:
        values = decode_cursor(cursor)
        # Cursor carries [created_at, __name__]; validate __name__ as an addressable doc ID.
        if (values and len(values) == 2 and isinstance(values[1], str)
                and is_addressable_id(values[1])):
            query = query.start_after(
                {"created_at": values[0], "__name__": values[1]})
    rows = []
    for snap in query.limit(limit + 1).stream():
        rows.append(_migrate_category({**(snap.to_dict() or {}), "id": snap.id}))
    next_cursor = None
    if len(rows) > limit:
        rows = rows[:limit]
        last = rows[-1]
        next_cursor = encode_cursor([last.get("created_at"), last["id"]])
    return rows, next_cursor


def _resolve_category_source(source: Optional[str]) -> tuple[str, list[str]]:
    """Who poses a category on an EDIT — never « analyse » (see above).

    ``None`` derives it from the writer: the connector is « mcp », every
    other path « juriste ». And under the connector the answer is « mcp »
    WHATEVER the caller passed: a category Claude chose must never read as
    the lawyer's determination, and a handler that forgot the keyword (or
    passed the wrong one) must not be able to make it so.
    """
    if source is not None and source not in _POSABLE_CATEGORY_SOURCES:
        return "", ["Provenance de catégorie invalide."]
    if provenance.current_via() == "mcp":
        return "mcp", []
    return source or "juriste", []


def _changed_metadata(existing: dict, proposed: dict) -> dict:
    """The proposed values that differ from what is stored (read-migrated,
    absent keys at their default) — the ONLY keys an edit writes."""
    defaults = _default_doc()
    return {
        key: value for key, value in proposed.items()
        if existing.get(key, defaults.get(key)) != value
    }


TARGET_FOLDER_NOT_FOUND = "Le dossier de destination est introuvable."


def _check_target_folder(transaction, dossier_id: str, target: Optional[str]) -> None:
    """Refuse (:class:`_Refused`) unless *target* is a folder of
    *dossier_id* — read THROUGH *transaction*, so a folder deleted between
    this read and the commit aborts the write (the real client re-runs the
    body, which then refuses) instead of filing the document under a dead
    ``folder_id`` — the document then shows in no folder and at no root.
    ``None`` (the dossier root) needs no read. Call it before any staged
    write (reads first)."""
    if target is None:
        return
    from models import folder as folder_model

    if not is_addressable_id(target):
        raise _Refused([TARGET_FOLDER_NOT_FOUND])
    snap = db.collection(folder_model.COLLECTION).document(target).get(
        transaction=transaction)
    if not snap.exists or (snap.to_dict() or {}).get("dossier_id") != dossier_id:
        raise _Refused([TARGET_FOLDER_NOT_FOUND])


def update_metadata(
    document_id: str,
    data: dict,
    *,
    expected_etag: Optional[str] = None,
    source: Optional[str] = None,
    folder_id: object = _UNSET,
) -> tuple[Optional[dict], list[str], bool]:
    """Update document metadata (and optionally ``folder_id``) in a partial transaction.

    Returns ``(doc, errors, changed)``; no-ops when nothing changed. Refuses
    malformed values or anything ``sanitize`` alters, enforces ``expected_etag``,
    and blocks ``mcp`` category changes over lawyer-chosen or analysed categories.
    """
    if not is_addressable_id(document_id):
        return None, ["Document introuvable."], False
    source, errors = _resolve_category_source(source)
    if errors:
        return None, errors, False
    proposed, errors = _metadata_input(data or {}, _METADATA_EDIT_KEYS)
    if errors:
        return None, errors, False
    moving = folder_id is not _UNSET
    target = (folder_id or None) if moving else None
    if moving and target is not None and not isinstance(target, str):
        return None, [TARGET_FOLDER_NOT_FOUND], False
    ref = db.collection(COLLECTION).document(document_id)

    @firestore.transactional
    def _apply(transaction) -> tuple[dict, bool]:
        snap = ref.get(transaction=transaction)
        if not snap.exists:
            raise _Refused(["Document introuvable."])
        existing = _migrate_category(snap.to_dict() or {})
        if not concurrency.matches(existing, expected_etag):
            raise _Refused([concurrency.STALE_ETAG_ERROR])
        changes = _changed_metadata(existing, proposed)
        value_errors = _metadata_value_errors(changes)
        if value_errors:
            raise _Refused(value_errors)
        if moving and (existing.get("folder_id") or None) != target:
            _check_target_folder(
                transaction, existing.get("dossier_id") or "", target)
            changes["folder_id"] = target
        if "category" in changes:
            if source == "mcp" and category_set_by_lawyer(existing):
                # Judge lawyer ownership before analysis derivation so MCP tells the lawyer directly.
                raise _Refused([MCP_CATEGORY_ON_LAWYERS])
            if source == "mcp" and has_analysis(existing):
                raise _Refused([MCP_CATEGORY_ON_ANALYSED])
            changes["category_source"] = source
            changes["category_set_by_lawyer"] = source == "juriste"
        if not changes:
            return existing, False
        fields = {
            **changes,
            **provenance.update_fields(datetime.now(timezone.utc)),
        }
        transaction.update(ref, fields)
        return {**existing, **fields}, True

    try:
        doc, changed = _apply(db.transaction())
    except _Refused as refusal:
        return None, refusal.errors, False
    except Exception:
        log_unexpected("document write failed")
        return None, ["Erreur lors de la sauvegarde. Veuillez réessayer."], False
    if changed:
        provenance.note_commit(COLLECTION, document_id)
    return doc, [], changed


def set_document_hearing(
    document_id: str,
    hearing_id: Optional[str],
    *,
    expected_etag: Optional[str] = None,
) -> tuple[Optional[dict], list[str], bool]:
    """Link or unlink *document_id* from a calendar hearing — partial transactional write.

    Returns ``(doc, errors, changed)``. Only ``hearing_id`` and provenance
    stamps are written via ``transaction.update()``; no metadata or analysis
    fields are touched. When *hearing_id* is non-empty, both records are read
    in the same transaction and the hearing must exist and share the
    document's non-empty ``dossier_id``.
    """
    if not is_addressable_id(document_id):
        return None, ["Document introuvable."], False
    target = (hearing_id or None)
    if target is not None and (not isinstance(target, str) or not is_addressable_id(target)):
        return None, ["Événement du calendrier invalide."], False
    ref = db.collection(COLLECTION).document(document_id)

    @firestore.transactional
    def _apply(transaction) -> tuple[dict, bool]:
        snap = ref.get(transaction=transaction)
        if not snap.exists:
            raise _Refused(["Document introuvable."])
        existing = _migrate_category(snap.to_dict() or {})
        if not concurrency.matches(existing, expected_etag):
            raise _Refused([concurrency.STALE_ETAG_ERROR])
        if target is not None:
            h_snap = db.collection("hearings").document(target).get(transaction=transaction)
            if not h_snap.exists:
                raise _Refused(["Événement du calendrier introuvable."])
            h_dossier = (h_snap.to_dict() or {}).get("dossier_id") or ""
            doc_dossier = existing.get("dossier_id") or ""
            if not doc_dossier or doc_dossier != h_dossier:
                raise _Refused([
                    "Ce document n'appartient pas au même dossier que l'événement."
                ])
        if (existing.get("hearing_id") or None) == target:
            return existing, False
        fields = {
            "hearing_id": target,
            **provenance.update_fields(datetime.now(timezone.utc)),
        }
        transaction.update(ref, fields)
        return {**existing, **fields}, True

    try:
        doc, changed = _apply(db.transaction())
    except _Refused as refusal:
        return None, refusal.errors, False
    except Exception:
        log_unexpected("document hearing link failed")
        return None, ["Erreur lors de la sauvegarde. Veuillez réessayer."], False
    if changed:
        provenance.note_commit(COLLECTION, document_id)
    return doc, [], changed


def confirmer_categorie(
    document_id: str, par: str, *, expected_etag: Optional[str] = None
) -> tuple[Optional[dict], list[str]]:
    """Confirm a presumed ``mcp`` category as ``juriste`` (web-only CAS partial update)."""
    ref = db.collection(COLLECTION).document(document_id)

    @firestore.transactional
    def _apply(transaction) -> dict:
        snap = ref.get(transaction=transaction)
        if not snap.exists:
            raise _Refused(["Document introuvable."])
        existing = _migrate_category(snap.to_dict() or {})
        if not concurrency.matches(existing, expected_etag):
            raise _Refused([concurrency.STALE_ETAG_ERROR])
        origin = existing.get("category_source") or "juriste"
        if origin == "analyse":
            raise _Refused([
                "Cette catégorie vient de l'analyse du document : confirmez "
                "l'analyse elle-même."
            ])
        if origin != "mcp":
            raise _Refused(["Aucune catégorie présumée à confirmer."])
        now = datetime.now(timezone.utc)
        fields = {
            "category_source": "juriste",
            "category_set_by_lawyer": True,
            "category_confirmed_by": sanitize(str(par or ""), max_length=200),
            "category_confirmed_at": now,
            **provenance.update_fields(now),
        }
        transaction.update(ref, fields)
        return {**existing, **fields}

    try:
        doc = _apply(db.transaction())
    except _Refused as refusal:
        return None, refusal.errors
    except Exception:
        log_unexpected("document category confirm failed")
        return None, ["Erreur lors de la sauvegarde. Veuillez réessayer."]
    provenance.note_commit(COLLECTION, document_id)
    return doc, []


DELETE_NOT_FOUND = "Document introuvable."
DELETE_FILE_FAILED = "Erreur lors de la suppression du fichier. Veuillez réessayer."
DELETE_FAILED = "Erreur lors de la suppression. Veuillez réessayer."


def delete_document(
    document_id: str, *, deleted_out: Optional[dict] = None,
) -> tuple[bool, str]:
    """Delete a document (Storage blob first, then Firestore record atomically).

    Fails closed on read error, deletes the record exactly once inside a
    transaction, settles uncertain commit errors by re-reading, and writes the
    deleted snapshot into *deleted_out* for audit logging. Logs carry IDs and
    exception class names only (Storage errors embed client file paths).
    """
    try:
        existing = get_document_strict(document_id)
    except Exception as exc:
        log_unexpected("document delete: read failed", exc_info=False,
                       document_id=sanitize_log_value(document_id),
                       error_type=type(exc).__name__)
        return False, concurrency.READ_UNAVAILABLE_ERROR
    if not existing:
        return False, DELETE_NOT_FOUND

    storage_path = existing.get("storage_path", "")
    if storage_path:
        try:
            storage.bucket().blob(storage_path).delete()
        except NotFound:
            # Blob already gone — treat as deleted and proceed with the
            # Firestore delete so the metadata never becomes undeletable.
            logger.info(
                "delete_document: blob already missing for document %s",
                sanitize_log_value(document_id),
            )
        except Exception as exc:
            log_unexpected("document file delete failed", exc_info=False,
                           document_id=sanitize_log_value(document_id),
                           error_type=type(exc).__name__)
            return False, DELETE_FILE_FAILED

    ref = db.collection(COLLECTION).document(document_id)
    staged: dict = {}

    @firestore.transactional
    def _remove(transaction) -> None:
        staged.clear()
        snap = ref.get(transaction=transaction)
        if not snap.exists:
            raise _Refused([DELETE_NOT_FOUND])
        transaction.delete(ref)
        staged["doc"] = _migrate_category(snap.to_dict() or {})

    try:
        _remove(db.transaction())
    except _Refused as refusal:
        return False, refusal.errors[0]
    except Exception as exc:
        # Log class name only; Storage/exception text may embed file paths.
        log_unexpected("document delete failed", exc_info=False,
                       document_id=sanitize_log_value(document_id),
                       error_type=type(exc).__name__)
        # Re-read to settle uncertain delete after commit error.
        try:
            still = ref.get().exists
        except Exception as read_exc:
            logger.warning(
                "delete_document: outcome unreadable for %s: %s",
                sanitize_log_value(document_id), type(read_exc).__name__,
            )
            return False, DELETE_FAILED
        if still:
            return False, DELETE_FAILED
        if not staged:
            return False, DELETE_NOT_FOUND
    if deleted_out is not None:
        deleted_out.update(staged.get("doc") or existing)
    _mark_onedrive_deleted("doc", document_id)
    return True, ""


def content_disposition(filename: str, *, inline: bool = False) -> str:
    """RFC 6266 ``Content-Disposition`` value naming *filename*.

    ``attachment`` (a download) by default; ``inline=True`` asks the browser
    to SHOW the file under that name instead — a proof of identity's
    « Consulter » (``models/piece_identite.consult_url``). A double quote
    would malform the quoted-string, so it is dropped; the plain filename=
    keeps an ASCII fallback and non-ASCII names travel in
    filename*=UTF-8''. Callers strip (or refuse) control characters first.
    """
    filename = (filename or "document").replace('"', "")
    ascii_name = (
        filename.encode("ascii", "ignore").decode("ascii").strip()
        or "document"
    )
    kind = "inline" if inline else "attachment"
    disposition = f'{kind}; filename="{ascii_name}"'
    if filename != ascii_name:
        disposition += f"; filename*=UTF-8''{quote(filename, safe='')}"
    return disposition


def build_attachment_disposition(filename: str) -> str:
    """RFC 6266 ``Content-Disposition`` value forcing a download of *filename*
    — :func:`content_disposition`'s default, byte for byte."""
    return content_disposition(filename)


def sign_blob_url(blob, query_params: dict[str, str],
                  expiry_minutes: int = 15) -> str:
    """V4-sign a GET on *blob* — works on ANY bucket the runtime SA reads.

    On App Engine Standard, Application Default Credentials come from the
    metadata server and lack a local private key. Passing the service
    account email + access token tells the library to sign via the IAM
    signBlob API instead (requires iam.serviceAccountTokenCreator on
    itself — see DEPLOYMENT.md §6.4). Raises on failure — each
    caller owns its degradation.
    """
    signing_creds, _ = google.auth.default()
    signing_creds.refresh(auth_requests.Request())
    return blob.generate_signed_url(
        version="v4",
        expiration=timedelta(minutes=expiry_minutes),
        method="GET",
        query_parameters=query_params,
        service_account_email=signing_creds.service_account_email,
        access_token=signing_creds.token,
    )


def get_document_bytes(
    document_id: str,
    *,
    max_bytes: int = DOCUMENT_TEXT_MAX_BYTES,
) -> tuple[Optional[bytes], str]:
    """Read a stored document's BYTES into memory, bounded — Phase N.

    Returns ``(data, "")`` on success or ``(None, reason)`` with a
    machine-stable reason: ``not_found`` | ``no_storage_path`` |
    ``too_large`` | ``download_failed``. The size gate runs on the
    Firestore ``file_size`` metadata BEFORE any byte is downloaded, and is
    re-checked on the actual byte count afterwards (stale metadata must not
    smuggle an oversized object past the gate). Mirrors
    ``doc_template.get_template_bytes`` — the only other whole-object read
    in the app — with the bound that module never needed (gabarits are
    ≤ 10 MB by upload policy; documents reach 200 MB).

    Callers turn ``reason`` into French; logs carry the exception TYPE only
    (a storage path embeds the dossier's file number).
    """
    doc = get_document(document_id)
    if not doc:
        return None, "not_found"
    storage_path = doc.get("storage_path", "")
    if not storage_path:
        return None, "no_storage_path"
    declared = int(doc.get("file_size") or 0)
    if declared > max_bytes:
        return None, "too_large"
    try:
        bucket = storage.bucket()
        data = bucket.blob(storage_path).download_as_bytes()
    except Exception as exc:
        logger.warning(
            "get_document_bytes failed for %s: %s",
            sanitize_log_value(document_id),
            type(exc).__name__,
        )
        return None, "download_failed"
    if len(data) > max_bytes:
        return None, "too_large"
    return data, ""


def get_signed_url(
    document_id: str,
    expiry_minutes: int = 15,
    download: bool = False,
) -> Optional[str]:
    """Generate a signed URL for downloading/viewing a document.

    When *download* is True the URL includes response headers that force
    the browser to save the file instead of displaying it inline.
    """
    doc = get_document(document_id)
    if not doc:
        return None

    storage_path = doc.get("storage_path", "")
    if not storage_path:
        return None

    try:
        bucket = storage.bucket()
        blob = bucket.blob(storage_path)

        query_params: dict[str, str] = {}
        if download:
            filename = doc.get("display_name") or doc.get("original_filename") or doc.get("filename", "document")
            # Ensure the filename has an extension so the OS recognises the
            # file type. _DOWNLOAD_EXTENSIONS first — mimetypes reads OS
            # registries and is platform-variant (".jpe" for JPEG, ".mht"
            # or None for rfc822/ms-outlook).
            if "." not in os.path.basename(filename):
                file_type = doc.get("file_type", "")
                ext = (
                    _DOWNLOAD_EXTENSIONS.get(file_type)
                    or mimetypes.guess_extension(file_type)
                    or ""
                )
                filename += ext
            query_params["response-content-disposition"] = (
                build_attachment_disposition(filename)
            )
            content_type = doc.get("file_type")
            if content_type:
                query_params["response-content-type"] = content_type

        return sign_blob_url(blob, query_params, expiry_minutes)
    except Exception:
        return None


# Composed ZIP archive of a dossier folder: streamed in GCS (never buffered in RAM,
# avoiding App Engine 32 MiB response limits) and delivered via V4 signed URL using
# ZIP_STORED (avoids DEFLATE CPU timeouts on Gunicorn 60 s workers).
# Both caps apply upfront via metadata: ~400 MiB transfer + ~150 GCS reads remain
# safely under the 60 s worker deadline.
MAX_ZIP_TOTAL_BYTES = 400 * 1024 * 1024
MAX_ZIP_FILES = 150
_ZIP_CHUNK = 8 * 1024 * 1024   # multiple obligatoire de 256 Kio (BlobWriter)


class _ZipEntry(NamedTuple):
    arcname: str
    storage_path: str
    file_size: int
    created_at: object


def _zip_dedupe(nom: str, used: set, is_dir: bool) -> str:
    """Suffixe « (2) » avant l'extension, en casse pliée (l'extraction
    Windows est insensible à la casse — et un fichier ne doit pas non plus
    entrer en collision avec un dossier frère)."""
    stem, ext = (nom, "") if is_dir else os.path.splitext(nom)
    candidat = nom
    n = 2
    while candidat.casefold() in used:
        candidat = f"{stem} ({n}){ext}"
        n += 1
    used.add(candidat.casefold())
    return candidat


def _zip_entry_dt(created_at) -> tuple:
    try:
        local = to_mtl(created_at)
        return (local.year, local.month, local.day,
                local.hour, local.minute, local.second)
    except Exception:
        return (1980, 1, 1, 0, 0, 0)


def _collect_zip_entries(
    tree: list, docs_by_folder: dict, folder_id: Optional[str],
) -> tuple[list, list]:
    """DFS du sous-arbre → (entrées de fichiers, répertoires).

    folder_id None ⇒ racine du dossier : enfants = racines de l'arbre,
    fichiers = racine (folder_id None) PLUS tout document dont le
    folder_id ne correspond à aucun nœud (référence pendante) — jamais
    silencieusement omis. Dédoublonnage par répertoire : les dossiers
    réclament leurs noms d'abord, puis les fichiers triés."""
    entries: list = []
    dirs: list = []

    def _find(nodes, fid):
        for n in nodes:
            if n.get("id") == fid:
                return n
            trouve = _find(n.get("children", []), fid)
            if trouve is not None:
                return trouve
        return None

    def _walk(prefix, children, docs_here):
        used: set = set()
        nommes = []
        for child in children:
            nom = _zip_dedupe(
                _zip_component(child.get("name") or ""), used, is_dir=True
            )
            nommes.append((nom, child))
        bases = sorted(
            ((_zip_entry_basename(d), d) for d in docs_here),
            key=lambda x: x[0].casefold(),
        )
        for base, d in bases:
            base = _zip_dedupe(base, used, is_dir=False)
            entries.append(_ZipEntry(
                prefix + base,
                d.get("storage_path", ""),
                int(d.get("file_size") or 0),
                d.get("created_at"),
            ))
        for nom, child in nommes:
            arc = prefix + nom
            dirs.append(arc)
            _walk(arc + "/", child.get("children", []),
                  docs_by_folder.get(child.get("id"), []))

    if folder_id:
        racine = _find(tree, folder_id)
        if racine is None:
            return [], []
        _walk("", racine.get("children", []),
              docs_by_folder.get(folder_id, []))
    else:
        connus: set = set()

        def _ids(nodes):
            for n in nodes:
                connus.add(n.get("id"))
                _ids(n.get("children", []))

        _ids(tree)
        racine_docs = list(docs_by_folder.get(None, []))
        for fid, ds in docs_by_folder.items():
            if fid is not None and fid not in connus:
                racine_docs.extend(ds)
        _walk("", tree, racine_docs)
    return entries, dirs


def build_folder_zip_url(
    dossier_id: str,
    folder_id: Optional[str],
    user_id: str,
    expiry_minutes: int = 15,
) -> tuple[Optional[str], list[str]]:
    """Compose le zip du sous-arbre dans GCS et retourne (url signé, erreurs).

    Politique d'échec TOUT-OU-RIEN : un blob introuvable annule l'archive —
    une archive silencieusement incomplète dénaturerait le dossier. L'abandon
    est propre par construction : BlobWriter.__exit__ TERMINE la session
    recomposable sur exception, donc aucun objet partiel n'existe jamais ;
    le seul résidu possible est un zip COMPLET dont la signature a échoué,
    que la règle de cycle de vie staging/ 7 j balaie."""
    from models.dossier import get_dossier
    from models.folder import get_folder, get_folder_tree

    uid, uid_errors = _storage_uid(user_id)
    if uid_errors:
        return None, uid_errors
    dossier = get_dossier(dossier_id)
    if not dossier:
        return None, ["Dossier introuvable."]
    if folder_id:
        folder = get_folder(dossier_id, folder_id)
        if not folder:
            return None, ["Dossier de documents introuvable."]
        root_name = folder.get("name") or "Documents"
    else:
        root_name = "Documents"

    tree = get_folder_tree(dossier_id)
    docs = list_documents(dossier_id=dossier_id)
    docs_by_folder: dict = {}
    for d in docs:
        docs_by_folder.setdefault(d.get("folder_id"), []).append(d)

    entries, dirs = _collect_zip_entries(tree, docs_by_folder, folder_id)

    if not entries:
        return None, ["Ce dossier ne contient aucun document."]
    if len(entries) > MAX_ZIP_FILES:
        return None, [
            f"Ce dossier contient plus de {MAX_ZIP_FILES} documents. "
            "Téléchargez par sous-dossier."
        ]
    total = sum(e.file_size for e in entries)
    if total > MAX_ZIP_TOTAL_BYTES:
        return None, [
            "L'archive dépasserait la limite de 400 Mo (contenu : "
            f"{format_file_size(total)}). Téléchargez les documents "
            "individuellement ou par sous-dossier."
        ]

    zip_name = _zip_component(
        f"{dossier.get('file_number', '')} - {root_name}".strip(" -")
    ) + ".zip"
    zip_path = f"staging/{uid}/exports/{uuid.uuid4()}/{zip_name}"

    try:
        bucket = storage.bucket()
        zip_blob = bucket.blob(zip_path)
        # Portée par l'initiation de la session recomposable.
        zip_blob.content_disposition = "attachment"
        # ignore_flush OBLIGATOIRE : zipfile appelle flush() sur son puits
        # et BlobWriter.flush() lève sans lui ; chunk_size explicite — le
        # tampon par défaut du writer est 40 Mio.
        with zip_blob.open(
            "wb", chunk_size=_ZIP_CHUNK, ignore_flush=True,
            content_type="application/zip",
        ) as sink:
            with zipfile.ZipFile(
                sink, "w", zipfile.ZIP_STORED, allowZip64=True
            ) as zf:
                for arcname in dirs:
                    zf.mkdir(arcname)
                for e in entries:
                    zi = zipfile.ZipInfo(
                        e.arcname, date_time=_zip_entry_dt(e.created_at)
                    )
                    zi.compress_type = zipfile.ZIP_STORED
                    with zf.open(zi, "w") as sortie:
                        # UN GET en flux par document (blob sans chunk_size
                        # = téléchargement streamé d'une seule requête).
                        bucket.blob(e.storage_path).download_to_file(sortie)
    except NotFound:
        return None, [
            "Un document de ce dossier est introuvable dans le stockage. "
            "Archive annulée — aucun fichier partiel n'a été conservé."
        ]
    except Exception:
        log_unexpected("folder zip failed")
        return None, [
            "Erreur lors de la préparation de l'archive. Veuillez réessayer."
        ]

    try:
        return sign_blob_url(zip_blob, {
            "response-content-disposition": build_attachment_disposition(zip_name),
            "response-content-type": "application/zip",
        }, expiry_minutes), []
    except Exception:
        log_unexpected("folder zip signing failed")
        return None, [
            "Erreur lors de la préparation de l'archive. Veuillez réessayer."
        ]


def move_document(
    dossier_id: str,
    document_id: str,
    target_folder_id: Optional[str],
    *,
    expected_etag: Optional[str] = None,
) -> tuple[Optional[dict], list[str], bool]:
    """Move a document to *target_folder_id* via partial CAS transaction; no-ops if unchanged."""
    target = target_folder_id or None
    if not is_addressable_id(document_id):
        return None, ["Document introuvable."], False
    ref = db.collection(COLLECTION).document(document_id)

    @firestore.transactional
    def _apply(transaction) -> tuple[dict, bool]:
        snap = ref.get(transaction=transaction)
        if not snap.exists:
            raise _Refused(["Document introuvable."])
        doc = _migrate_category(snap.to_dict() or {})
        if not concurrency.matches(doc, expected_etag):
            raise _Refused([concurrency.STALE_ETAG_ERROR])
        if doc.get("dossier_id") != dossier_id:
            raise _Refused(["Le document n'appartient pas à ce dossier."])
        _check_target_folder(transaction, dossier_id, target)
        if (doc.get("folder_id") or None) == target:
            return doc, False
        fields = {
            "folder_id": target,
            **provenance.update_fields(datetime.now(timezone.utc)),
        }
        transaction.update(ref, fields)
        return {**doc, **fields}, True

    try:
        doc, changed = _apply(db.transaction())
    except _Refused as refusal:
        return None, refusal.errors, False
    except Exception:
        log_unexpected("document move failed")
        return None, ["Erreur lors du déplacement. Veuillez réessayer."], False
    if changed:
        provenance.note_commit(COLLECTION, document_id)
    return doc, [], changed


# The per-row outcomes of move_documents_bulk.
MOVE_MOVED = "moved"
MOVE_UNCHANGED = "unchanged"
MOVE_REFUSED = "refused"
MOVE_NOT_FOUND = "Document introuvable."
MOVE_OTHER_DOSSIER = "Ce document appartient à un autre dossier."
MOVE_DUPLICATE_IDS = "Un même document est nommé deux fois dans la liste."
MOVE_BULK_MAX = 50


def move_documents_bulk(
    dossier_id: str,
    document_ids: list[str],
    target_folder_id: Optional[str],
) -> tuple[list[dict], list[str]]:
    """Move up to :data:`MOVE_BULK_MAX` documents of *dossier_id* into one folder atomically.

    Reads the target folder and every document inside one transaction (fails
    closed); leaves already-filed rows untouched without churning etags.
    """
    ids = [str(i) for i in (document_ids or [])]
    if len(ids) > MOVE_BULK_MAX:
        return [], [f"{MOVE_BULK_MAX} documents au plus par déplacement."]
    if len(set(ids)) != len(ids):
        return [], [MOVE_DUPLICATE_IDS]
    target = target_folder_id or None
    refs = {
        i: db.collection(COLLECTION).document(i)
        for i in ids if is_addressable_id(i)
    }

    @firestore.transactional
    def _apply(transaction) -> list[dict]:
        # Reads first: the target folder, then every document in ONE
        # batched read (``get_all`` answers in no particular order — keyed
        # back by id below, never zipped against the request).
        _check_target_folder(transaction, dossier_id, target)
        found: dict[str, dict] = {}
        if refs:
            for snap in transaction.get_all(list(refs.values())):
                if snap.exists:
                    found[snap.id] = _migrate_category(snap.to_dict() or {})
        rows: list[dict] = []
        moving: list[str] = []
        for doc_id in ids:
            doc = found.get(doc_id)
            row = {"id": doc_id, "outcome": MOVE_REFUSED, "reason": None,
                   "previous_folder_id": None, "doc": None}
            if doc is None:
                row["reason"] = MOVE_NOT_FOUND
            elif doc.get("dossier_id") != dossier_id:
                row["reason"] = MOVE_OTHER_DOSSIER
            else:
                previous = doc.get("folder_id") or None
                row.update(previous_folder_id=previous, doc=doc)
                if previous == target:
                    row["outcome"] = MOVE_UNCHANGED
                else:
                    row["outcome"] = MOVE_MOVED
                    moving.append(doc_id)
            rows.append(row)
        if moving:
            now = datetime.now(timezone.utc)
            by_id = {r["id"]: r for r in rows}
            for doc_id in moving:
                # One instant, one etag PER ROW: each document's etag is its
                # own concurrency token (update_fields mints a fresh uuid).
                fields = {"folder_id": target, **provenance.update_fields(now)}
                transaction.update(refs[doc_id], fields)
                by_id[doc_id]["doc"] = {**by_id[doc_id]["doc"], **fields}
        return rows

    try:
        rows = _apply(db.transaction())
    except _Refused as refusal:
        return [], refusal.errors
    except Exception:
        log_unexpected("document bulk move failed")
        return [], ["Erreur lors du déplacement. Rien n'a été déplacé — "
                    "réessayez."]
    for row in rows:
        if row["outcome"] == MOVE_MOVED:
            provenance.note_commit(COLLECTION, row["id"])
    return rows, []


def get_document_summary(dossier_id: str) -> dict:
    """Return summary stats for a dossier's documents."""
    docs = list_documents(dossier_id=dossier_id)
    total_size = sum(d.get("file_size", 0) for d in docs)

    return {
        "total": len(docs),
        "total_size": total_size,
        "total_size_formatted": format_file_size(total_size),
    }


# Document analysis cache and write-once `analyses` journal (Rule 1 non-downgrade floor).

ANALYSES_SUBCOLLECTION = "analyses"

# "mcp" = presumed category set outside analysis; "analyse" = derived from sous_nature.
VALID_CATEGORY_SOURCES = ("juriste", "analyse", "mcp")
VALID_ANALYSE_STATUTS = (
    "en_attente", "en_cours", "prete", "echec", "non_applicable",
)

# Model extraction whitelist for record_analyse.
MOTIF_NON_DECLASSEMENT = (
    "Niveau tenu : une analyse antérieure retenait une protection plus "
    "élevée, et une réanalyse ne déclasse jamais."
)

_EXTRACTION_FIELDS = (
    "resume", "langue_detectee", "qualite_reconnaissance",
    "extraction_tronquee", "numero_dossier_cour", "tribunal",
    "district_judiciaire", "auteur", "parties_mentionnees",
    "date_signature_str", "date_document_str", "contient_dispositif",
    "dispositif", "moyen_preuve", "qualification_ecrit", "parait_original",
    "indices_protection", "confiance",
)


def _confirmation_of(analyse: Optional[dict]) -> Optional[dict]:
    """Return ``{"par", "le"}`` confirmation metadata if confirmed, else ``None``.

    Recorded by subsequent runs in ``confirmation_precedente`` instead of
    carrying over confirmation onto unreviewed output.
    """
    analyse = analyse or {}
    if analyse.get("confirme") is not True:
        return None
    return {"par": analyse.get("confirme_par"),
            "le": analyse.get("confirme_le")}


def _analyse_derivee(
    sortie: dict, *, document: dict, dossier: Optional[dict] = None
) -> tuple[dict, list[str]]:
    """Le champ `analyse` complet — tout ce qui se dérive, dérivé.

    Pur : aucune écriture, aucune lecture Firestore. C'est ce qui le rend
    testable sans harnais, et c'est ici que vit la garantie que le modèle ne
    choisit jamais une catégorie.
    """
    from utils import analyse_protection as prot
    from utils import analyse_taxonomies as tax

    sous_nature = str(sortie.get("sous_nature") or "").strip()
    if sous_nature not in tax.VALID_SOUS_NATURES:
        return {}, [f"Sous-nature inconnue : {sous_nature or '(vide)'}."]

    # LA garantie : la nature est DÉRIVÉE du code, jamais reçue.
    nature = tax.nature_of(sous_nature)
    erreurs = tax.validate_pair(nature, sous_nature)
    if erreurs:
        return {}, erreurs

    privileges = tuple(
        str(p).strip() for p in (sortie.get("privileges") or []) if str(p).strip()
    )
    inconnus = [p for p in privileges if p not in tax.VALID_PRIVILEGES]
    if inconnus:
        return {}, [f"Privilège inconnu : {', '.join(sorted(inconnus))}."]

    erreurs_preuve = tax.validate_preuve(
        str(sortie.get("moyen_preuve") or ""),
        str(sortie.get("qualification_ecrit") or ""),
    )
    if erreurs_preuve:
        return {}, erreurs_preuve

    extrait = {k: sortie.get(k) for k in _EXTRACTION_FIELDS if k in sortie}
    contient_dispositif = extrait.get("contient_dispositif")
    absents = prot.champs_attendus_absents(
        sous_nature, extrait, contient_dispositif=contient_dispositif
    )
    retenus, niveau, motifs = prot.appliquer_regime(
        nature=nature,
        sous_nature=sous_nature,
        privileges=privileges,
        champs_absents=absents,
        domaine_dossier=str((dossier or {}).get("domaine") or ""),
        numero_dossier_extrait=str(extrait.get("numero_dossier_cour") or ""),
        numero_dossier_du_dossier=str(
            (dossier or {}).get("court_file_number") or ""
        ),
    )

    # Non-downgrade floor (fail-safe against secret professionnel disclosure, art. 60.4 Code des professions):
    # automated analyses retain the highest level + union of privileges; only update_analyse may lower it.
    precedent = document.get("analyse") or {}
    niveau_avant = precedent.get("niveau_protection")
    niveau_analyse = niveau
    divergence = False
    if isinstance(niveau_avant, int) and (niveau is None or niveau < niveau_avant):
        divergence = True
        anciens = {
            c for c in (precedent.get("privileges") or []) if c in prot.PRIVILEGES
        }
        # Union preserves privilege basis matching the retained level.
        retenus = tuple(sorted(set(retenus) | anciens))
        niveau = max(niveau_avant, niveau or 0)
        motifs = tuple(motifs) + (MOTIF_NON_DECLASSEMENT,)

    # Preserve lawyer-selected/confirmed category while recording derived category for divergence display.
    categorie_conservee = category_set_by_lawyer(document)
    categorie_stockee = str(document.get("category") or "")

    champ: dict = {
        "statut": "prete",
        "nature_detectee": nature,
        "sous_nature": sous_nature,
        "famille": tax.famille_of(sous_nature),
        "privileges": list(retenus),
        "niveau_protection": niveau,
        "niveau_protection_analyse": niveau_analyse,
        "niveau_protection_precedent": niveau_avant,
        "divergence_protection": divergence,
        "categorie_derivee": nature,
        "categorie_conservee": categorie_conservee,
        "divergence_categorie": bool(
            categorie_conservee and categorie_stockee != nature
        ),
        "motifs_protection": list(motifs),
        "champs_attendus_absents": list(absents),
        "alerte_dispositif_detecte": prot.alerte_dispositif_detecte(
            sous_nature, contient_dispositif
        ),
        "alerte_renonciation_possible": prot.alerte_renonciation_possible(
            nature, retenus
        ),
        # Automated runs reset `confirme` to False; previous confirmation sits in `confirmation_precedente`.
        "confirme": False,
        "confirme_par": None,
        "confirme_le": None,
        # Ce qu'était la confirmation du passage précédent — qui, quand —,
        # ou None. Consigné au cache ET au journal, jamais reporté.
        "confirmation_precedente": _confirmation_of(precedent),
    }
    champ.update(_sanitize_data(extrait))
    return champ, []


def _category_protection_from(document: dict) -> dict:
    """Materialize explicit lawyer category protection before a new run resets analysis confirmation."""
    prior = _confirmation_of(document.get("analyse"))
    if prior is None:
        return {}
    unconfirmed = {**document,
                   "analyse": {**(document.get("analyse") or {}),
                               "confirme": False}}
    if category_set_by_lawyer(unconfirmed):
        return {}
    fields: dict = {"category_set_by_lawyer": True,
                    "category_source": "juriste"}
    if not str(document.get("category_confirmed_by") or "").strip():
        fields["category_confirmed_by"] = sanitize(
            str(prior.get("par") or ""), max_length=200)
        fields["category_confirmed_at"] = prior.get("le")
    return fields


def record_analyse(
    document_id: str,
    sortie: dict,
    *,
    declenche_par: str = "mcp",
    modele: str = "",
    dossier: Optional[dict] = None,
    expected_etag: Optional[str] = None,
) -> tuple[Optional[dict], list[str]]:
    """Enregistre une analyse : cache, catégorie dérivée (si non choisie par le juriste) et journal.

    Exécutée en transaction unique (avec CAS optionnel sur ``expected_etag``) afin de
    préserver le plancher de non-déclassement et les choix explicites du juriste lors
    d'appels concurrents. Repart toujours à ``confirme: false`` (confirmation antérieure
    archivée dans ``confirmation_precedente``). Exige un identifiant adressable.
    """
    if not is_addressable_id(document_id):
        return None, ["Document introuvable."]
    ref = db.collection(COLLECTION).document(document_id)

    @firestore.transactional
    def _apply(transaction) -> dict:
        snap = ref.get(transaction=transaction)
        if not snap.exists:
            raise _Refused(["Document introuvable."])
        existing = _migrate_category(snap.to_dict() or {})
        if not concurrency.matches(existing, expected_etag):
            raise _Refused([concurrency.STALE_ETAG_ERROR])

        # La dérivation lit CETTE lecture — c'est elle que le plancher de
        # non-déclassement doit voir.
        champ, erreurs = _analyse_derivee(
            sortie, document=existing, dossier=dossier
        )
        if erreurs:
            raise _Refused(erreurs)

        ancienne = str(existing.get("category") or "")
        ancienne_source = str(existing.get("category_source") or "juriste")
        nouvelle = champ["nature_detectee"]
        # Decided by _analyse_derivee on this transactional snapshot.
        conservee = bool(champ.get("categorie_conservee"))

        now = datetime.now(timezone.utc)
        analyse_id = str(uuid.uuid4())
        champ.update({
            "declenche_par": str(declenche_par or "")[:40],
            "modele": sanitize(str(modele or ""), max_length=120),
            "genere_le": now,
            "analyse_id": analyse_id,
            "message_erreur": None,
            # Preserve prior category/date in journal so divergence stays auditable.
            "date_document_precedente": existing.get("document_date"),
            "categorie_precedente": ancienne,
            "categorie_precedente_source": ancienne_source,
            "categorie_remplacee": bool(
                not conservee and ancienne and ancienne != nouvelle
            ),
            # Legacy schema key; lawyer-chosen categories are no longer overwritten.
            "remplace_un_choix_du_juriste": False,
        })

        # Persist explicit lawyer category protection before resetting confirme on the new run.
        protection = _category_protection_from(existing) if conservee else {}

        # Update document_date from extracted date (prior date kept in journal).
        natifs: dict = {}
        if champ.get("date_document_str"):
            lue = _coerce_document_date(champ["date_document_str"])
            if lue is not None:
                natifs["document_date"] = lue

        fields = {"analyse": champ, **natifs, **protection,
                  **provenance.update_fields(now)}
        if not conservee:
            fields.update({"category": nouvelle, "category_source": "analyse"})
        transaction.set(
            ref.collection(ANALYSES_SUBCOLLECTION).document(analyse_id), champ
        )
        transaction.update(ref, fields)
        return {**existing, **fields}

    try:
        merged = _apply(db.transaction())
    except _Refused as refusal:
        return None, refusal.errors
    except Exception:
        log_unexpected("document analyse write failed")
        return None, ["Erreur lors de la sauvegarde. Veuillez réessayer."]
    provenance.note_commit(COLLECTION, document_id)
    return merged, []


# Editable analysis fields; the first three trigger derived recalculation.
_ANALYSE_DERIVANTS = ("sous_nature", "privileges", "niveau_protection")
_ANALYSE_LISTES = (
    "parties_mentionnees", "indices_protection", "motifs_protection",
    "champs_attendus_absents",
)
_ANALYSE_BOOLEENS = (
    "contient_dispositif", "extraction_tronquee", "parait_original",
    "alerte_dispositif_detecte", "alerte_renonciation_possible",
)
_ANALYSE_TEXTES = (
    "resume", "numero_dossier_cour", "tribunal", "district_judiciaire",
    "auteur", "date_document_str", "date_signature_str", "dispositif",
    "langue_detectee", "confiance", "qualite_reconnaissance", "moyen_preuve",
    "qualification_ecrit",
)
ANALYSE_EDITABLE = (
    _ANALYSE_DERIVANTS + _ANALYSE_LISTES + _ANALYSE_BOOLEENS + _ANALYSE_TEXTES
)
VALID_NIVEAUX = (0, 1, 2, 3)


def update_analyse(
    document_id: str, champs: dict, *, par: str,
    expected_etag: Optional[str] = None,
) -> tuple[Optional[dict], list[str]]:
    """Correction de l'analyse par le juriste — seule voie autorisant un déclassement.

    Contrat de présence (clé absente inchangée, clé vide effacée) dans une
    transaction atomique partielle gardée par ``expected_etag`` ; éditer vaut
    confirmation et ne redérive la catégorie que si la sous-nature change.
    """
    ref = db.collection(COLLECTION).document(document_id)

    @firestore.transactional
    def _apply(transaction) -> dict:
        snap = ref.get(transaction=transaction)
        if not snap.exists:
            raise _Refused(["Document introuvable."])
        existing = _migrate_category(snap.to_dict() or {})
        if not concurrency.matches(existing, expected_etag):
            raise _Refused([concurrency.STALE_ETAG_ERROR])
        champ, erreurs = _analyse_editee(existing, champs, par=par)
        if erreurs:
            raise _Refused(erreurs)
        now = datetime.now(timezone.utc)
        champ.update({"genere_le": now, "confirme_le": now})
        fields = {
            "analyse": champ,
            # Re-derive category only when sous_nature changed; keep existing category otherwise.
            "category": (
                existing.get("category", "") if champ["categorie_conservee"]
                else champ["nature_detectee"]
            ),
            "category_source": "juriste",
            # Editing counts as lawyer determination so copies preserve it.
            "category_set_by_lawyer": True,
            **provenance.update_fields(now),
        }
        transaction.set(
            ref.collection(ANALYSES_SUBCOLLECTION).document(champ["analyse_id"]),
            champ,
        )
        transaction.update(ref, fields)
        return {**existing, **fields}

    try:
        merged = _apply(db.transaction())
    except _Refused as refusal:
        return None, refusal.errors
    except Exception:
        log_unexpected("document analyse edit failed")
        return None, ["Erreur lors de la sauvegarde. Veuillez réessayer."]
    provenance.note_commit(COLLECTION, document_id)
    return merged, []


def _analyse_editee(
    existing: dict, champs: dict, *, par: str
) -> tuple[dict, list[str]]:
    """The analysis field after the lawyer's correction — PURE.

    Validates *champs* against the closed vocabularies and against the
    analysis already stored (Annexe C: the two proof axes are checked on
    the value that will be STORED), derives the nature and the family from
    the code, and stamps the journal fields — everything except the
    instant, which the writer adds.
    """
    from utils import analyse_protection as prot
    from utils import analyse_taxonomies as tax

    champ = dict(existing.get("analyse") or {})
    if not champ.get("sous_nature") and "sous_nature" not in champs:
        return {}, ["Aucune analyse à corriger."]

    erreurs: list[str] = []
    propose = {k: v for k, v in champs.items() if k in ANALYSE_EDITABLE}

    if "sous_nature" in propose:
        code = str(propose["sous_nature"] or "").strip()
        if code not in tax.VALID_SOUS_NATURES:
            erreurs.append(f"Sous-nature inconnue : {code}.")
        else:
            propose["sous_nature"] = code

    if "privileges" in propose:
        brut = propose["privileges"] or []
        if isinstance(brut, str):
            brut = [p.strip() for p in brut.split(",") if p.strip()]
        inconnus = sorted({p for p in brut if p not in prot.PRIVILEGES})
        if inconnus:
            erreurs.append(f"Privilège inconnu : {', '.join(inconnus)}.")
        else:
            propose["privileges"] = sorted(set(brut))

    if "niveau_protection" in propose:
        brut = propose["niveau_protection"]
        if brut in ("", None):
            propose["niveau_protection"] = None
        else:
            try:
                niveau = int(brut)
            except (TypeError, ValueError):
                niveau = -1
            if niveau not in VALID_NIVEAUX:
                erreurs.append(
                    "Niveau de protection invalide : attendu 0, 1, 2 ou 3."
                )
            else:
                propose["niveau_protection"] = niveau

    for cle in _ANALYSE_LISTES:
        if cle in propose:
            brut = propose[cle] or []
            if isinstance(brut, str):
                brut = [x.strip() for x in brut.split(",") if x.strip()]
            propose[cle] = [
                sanitize(str(x), max_length=300) for x in brut if str(x).strip()
            ]

    for cle in _ANALYSE_BOOLEENS:
        if cle in propose:
            propose[cle] = bool(propose[cle])

    for cle in _ANALYSE_TEXTES:
        if cle in propose:
            propose[cle] = sanitize(str(propose[cle] or ""), max_length=2000)

    # Annexe C : les deux axes se valident ENSEMBLE, et sur la valeur qui
    # sera STOCKÉE — un axe corrigé seul doit rester cohérent avec l'autre
    # tel qu'il est déjà en place.
    erreurs += tax.validate_preuve(
        str(propose.get("moyen_preuve", champ.get("moyen_preuve") or "")),
        str(propose.get(
            "qualification_ecrit", champ.get("qualification_ecrit") or ""
        )),
    )
    for cle, valides in (
        ("qualite_reconnaissance", set(tax.QUALITES_RECONNAISSANCE)),
    ):
        v = str(propose.get(cle) or "")
        if v and v not in valides:
            erreurs.append(f"Valeur invalide pour {cle} : {v}.")

    if erreurs:
        return {}, erreurs

    champ.update(propose)

    # La nature et la famille ne sont jamais saisies : elles DÉRIVENT du
    # code, exactement comme sur le chemin du modèle. C'est ce qui rend
    # impossible d'inventer une catégorie, à la main comme autrement.
    sous_nature = str(champ.get("sous_nature") or "")
    nature = tax.nature_of(sous_nature)
    champ["nature_detectee"] = nature
    champ["famille"] = tax.famille_of(sous_nature)

    ancienne = str(existing.get("category") or "")
    # Re-derive category only when the lawyer reclassifies (new/changed sous_nature).
    precedente_sn = str((existing.get("analyse") or {}).get("sous_nature") or "")
    conservee = bool(ancienne) and precedente_sn == sous_nature
    champ.update({
        "categorie_derivee": nature,
        "categorie_conservee": conservee,
        "divergence_categorie": bool(conservee and ancienne != nature),
    })
    champ.update({
        "declenche_par": "juriste",
        "modifie_par": sanitize(str(par or ""), max_length=200),
        "modele": "",
        "analyse_id": str(uuid.uuid4()),
        "message_erreur": None,
        # Le juriste a tranché : la divergence n'est plus en attente, et le
        # niveau qu'il pose devient le plancher des analyses suivantes.
        "divergence_protection": False,
        "niveau_protection_analyse": champ.get("niveau_protection"),
        "niveau_protection_precedent": (existing.get("analyse") or {}).get(
            "niveau_protection"
        ),
        "categorie_precedente": ancienne,
        "categorie_precedente_source": str(
            existing.get("category_source") or "juriste"
        ),
        "categorie_remplacee": bool(
            not conservee and ancienne and ancienne != nature
        ),
        # Jamais un avertissement contre le juriste lui-même.
        "remplace_un_choix_du_juriste": False,
        # Éditer, c'est confirmer.
        "confirme": True,
        "confirme_par": sanitize(str(par or ""), max_length=200),
        "confirmation_precedente": _confirmation_of(existing.get("analyse")),
    })
    return champ, []


def confirmer_analyse(
    document_id: str, par: str, *, expected_etag: Optional[str] = None
) -> tuple[Optional[dict], list[str]]:
    """Seul chemin passant ``confirme`` à vrai (CAS partiel dans une transaction)."""
    ref = db.collection(COLLECTION).document(document_id)

    @firestore.transactional
    def _apply(transaction) -> dict:
        snap = ref.get(transaction=transaction)
        if not snap.exists:
            raise _Refused(["Document introuvable."])
        existing = _migrate_category(snap.to_dict() or {})
        if not concurrency.matches(existing, expected_etag):
            raise _Refused([concurrency.STALE_ETAG_ERROR])
        champ = dict(existing.get("analyse") or {})
        if not champ.get("sous_nature"):
            raise _Refused(["Aucune analyse à confirmer."])
        now = datetime.now(timezone.utc)
        champ.update({"confirme": True,
                      "confirme_par": sanitize(str(par or ""), max_length=200),
                      "confirme_le": now})
        fields = {
            "analyse": champ,
            "category_source": "juriste",
            "category_set_by_lawyer": True,
            **provenance.update_fields(now),
        }
        transaction.update(ref, fields)
        return {**existing, **fields}

    try:
        merged = _apply(db.transaction())
    except _Refused as refusal:
        return None, refusal.errors
    except Exception:
        log_unexpected("document analyse confirm failed")
        return None, ["Erreur lors de la sauvegarde. Veuillez réessayer."]
    provenance.note_commit(COLLECTION, document_id)
    return merged, []


def list_analyses(document_id: str, limit: int = 20) -> list[dict]:
    """Le journal, du plus récent au plus ancien. Échoue OUVERT — c'est un
    affichage d'historique, jamais une garde."""
    try:
        snaps = (
            db.collection(COLLECTION).document(document_id)
            .collection(ANALYSES_SUBCOLLECTION)
            .order_by("genere_le", direction="DESCENDING")
            .limit(max(1, min(int(limit or 20), 100))).stream()
        )
        return [s.to_dict() for s in snaps]
    except Exception:
        log_unexpected("document analyses read failed")
        return []


# Copie structurale d'un document dans le même dossier (réécriture GCS sans transit applicatif).
# Hérite du niveau et des privilèges en plancher présumé (`protection_seed`), sans sous-nature.

COPY_SOURCE_NOT_FOUND = "Document source introuvable : rien n'a été copié."
COPY_SOURCE_UNREADABLE = (
    "Lecture du document source impossible — réessayez. Rien n'a été copié."
)
COPY_FILE_MISSING = (
    "Le fichier du document source est introuvable dans le stockage : rien "
    "n'a été copié."
)
COPY_NAME_PREFIX = "Copie de "
PROTECTION_SEED_ERROR = "Protection héritée invalide : rien n'a été versé."
MOTIF_COPIE = (
    "Niveau repris du document source (copie) — présumé, à confirmer par "
    "le juriste."
)
_SEED_KEYS = frozenset({
    "niveau_protection", "privileges", "motifs_protection", "confirme",
    "confirme_par", "confirme_le", "declenche_par", "source_document_id",
    "genere_le", "analyse_id",
})


def _is_level(value: object) -> bool:
    return (isinstance(value, int) and not isinstance(value, bool)
            and value in (0, 1, 2, 3))


def protection_seed(source: dict, *, now: datetime) -> Optional[dict]:
    """The protection a copy of *source* inherits — PURE; ``None`` when the
    source carries no level (nothing to inherit, and « none » is never
    invented as « public »).

    The level and the privileges that found it, and nothing of the
    qualification: never the sub-nature, the category derivation or the
    extract — a copy is not qualified, it inherits a FLOOR. ``confirme`` is
    false, ``declenche_par`` « copie »: presumed, like every automatic
    path."""
    from utils import analyse_taxonomies as tax

    analyse = source.get("analyse") or {}
    level = analyse.get("niveau_protection")
    if not _is_level(level):
        return None
    privileges = list(dict.fromkeys(
        p for p in (analyse.get("privileges") or [])
        if isinstance(p, str) and p in tax.VALID_PRIVILEGES
    ))
    return {
        "niveau_protection": level,
        "privileges": privileges,
        "motifs_protection": [MOTIF_COPIE],
        "confirme": False,
        "confirme_par": None,
        "confirme_le": None,
        "declenche_par": "copie",
        "source_document_id": str(source.get("id") or ""),
        "genere_le": now,
        "analyse_id": str(uuid.uuid4()),
    }


def _is_protection_seed(seed: object) -> bool:
    """Exactly the shape :func:`protection_seed` builds — a creator must
    never be handed a QUALIFICATION through this door (a sub-nature would
    make the copy read « analysée », its category derived)."""
    from utils import analyse_taxonomies as tax

    if not isinstance(seed, dict) or set(seed) != _SEED_KEYS:
        return False
    privileges = seed.get("privileges")
    return (
        _is_level(seed.get("niveau_protection"))
        and isinstance(privileges, list)
        and all(isinstance(p, str) and p in tax.VALID_PRIVILEGES
                for p in privileges)
        and seed.get("confirme") is False
        and seed.get("declenche_par") == "copie"
        and is_canonical_uuid4(seed.get("analyse_id"))
    )


def copy_category_source(source: dict) -> str:
    """Who posed the COPY's category — PURE.

    « juriste » only when the source's was the lawyer's (or a legacy
    document, which reads as his); otherwise « mcp »: a category an
    analysis derived, or Claude presumed, stays PRESUMED on the copy — and
    never « analyse », which would claim a qualification the copy does not
    carry (its seed has no sub-nature)."""
    source_cs = str(source.get("category_source") or "juriste")
    return "juriste" if source_cs == "juriste" else "mcp"


def default_copy_name(source: dict) -> str:
    """« Copie de {nom} », cut to the display-name ceiling (a default the
    application builds, never a caller's value — cutting it alters nothing
    anyone typed)."""
    name = source.get("display_name") or source.get("filename") or "document"
    return (COPY_NAME_PREFIX + str(name))[:DISPLAY_NAME_MAX].rstrip()


def copy_document(
    source_id: str,
    *,
    user_id: str,
    folder_id: Optional[str] = None,
    display_name: Optional[str] = None,
    genere_depuis: str = "",
) -> tuple[Optional[dict], list[str]]:
    """Copy stored document *source_id* into a NEW document of ITS dossier.

    Returns ``(copy, [])`` or ``(None, french_errors)``. *folder_id* is the
    target folder of that dossier (``None`` = its root — the caller
    resolves « Projets »); *display_name* defaults to
    :func:`default_copy_name`. The copy carries the source's category
    (:func:`copy_category_source` says who posed it), its document date and
    its protection (:func:`protection_seed`); never its notes internes (the
    lawyer's text about THE SOURCE), its tags, its analysis extract or its
    portal provenance. The source is read strictly — an outage is never
    « introuvable » — and its object reloaded (the size and checksums the
    copy is judged on).
    """
    _, uid_errors = _storage_uid(user_id)
    if uid_errors:
        return None, uid_errors
    if not is_addressable_id(source_id):
        return None, [COPY_SOURCE_NOT_FOUND]
    try:
        source = get_document_strict(source_id)
    except Exception:
        log_unexpected("document copy: source unreadable")
        return None, [COPY_SOURCE_UNREADABLE]
    if source is None:
        return None, [COPY_SOURCE_NOT_FOUND]
    storage_path = str(source.get("storage_path") or "")
    filename = str(source.get("filename") or "")
    if not storage_path or not filename:
        return None, [COPY_FILE_MISSING]
    try:
        blob = storage.bucket().blob(storage_path)
        blob.reload()
    except NotFound:
        return None, [COPY_FILE_MISSING]
    except Exception:
        log_unexpected("document copy: source object unreadable")
        return None, [COPY_SOURCE_UNREADABLE]

    metadata = {
        "display_name": (default_copy_name(source)
                         if display_name is None else display_name),
        "category": source.get("category") or "autre",
        "document_date": source.get("document_date"),
        "folder_id": folder_id,
        "genere_depuis": genere_depuis,
    }
    return ingest_blob_as_document(
        blob,
        str(source.get("dossier_id") or ""),
        str(source.get("dossier_file_number") or ""),
        filename,
        metadata,
        user_id,
        category_source=copy_category_source(source),
        analyse_seed=protection_seed(source, now=datetime.now(timezone.utc)),
        lawyer_set_category=category_set_by_lawyer(source),
    )
