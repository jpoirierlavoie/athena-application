"""Portal-service configuration: shared constants and lazy secret resolvers.

Constants are safe for both services to import; secrets are resolved lazily by
functions called only from the portal app factory (never at import time) so
the portal never needs main-service secret access (and vice versa).
"""

import os
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from typing import NamedTuple, Optional

from utils.occupations import OCCUPATIONS

PORTAIL_HOST = os.environ.get("PORTAIL_HOST", "portail.poirierlavoie.ca")
_PROJECT_ID = os.environ.get("FIREBASE_PROJECT_ID", "")
PORTAIL_BUCKET = os.environ.get(
    "PORTAIL_BUCKET", f"{_PROJECT_ID}-portail-quarantaine"
)
PORTAIL_DB = "portail"          # named Firestore database (NOT the default)
PORTAIL_QUEUE = "portail"       # Cloud Tasks queue name
# Must match App Engine application region.
TASKS_LOCATION = os.environ.get("TASKS_LOCATION", "northamerica-northeast1")
PORTAIL_RDV_ACTIF = os.environ.get("PORTAIL_RDV_ACTIF", "false").lower() == "true"
PORTAIL_SESSION_HOURS = 24
PORTAIL_MAX_FILE_MB = 200
PORTAIL_MAX_FILES = 50
PORTAIL_MAX_TOTAL_MB = 1024
INVITATION_DOCUMENTS_JOURS = 14
INVITATION_INTAKE_JOURS = 14
# Lifetime resend cap per invitation, enforced silently (anti-enumeration).
INVITATION_MAX_RENVOIS = 10
# Single source shared by portal and main service: submitted lots allow follow-up uploads until treated.
STATUTS_SESSION = ("envoyée", "ouverte", "soumise")
# Terminal statuses shared by both services (quarantine purged/archived; never re-open).
STATUTS_FERMES = ("révoquée", "refusée", "traitée")
CHUNK_MIB = 8                   # multiple of 256 KiB (GCS resumable protocol)

# Intake draft lives inside the signed session cookie (~4 KiB browser ceiling);
# INTAKE_BROUILLON_MAX bounds total UTF-8 size so the server refuses cleanly before cookie overflow.
INTAKE_MAX_ADVERSES = 5
INTAKE_NOM_MAX = 120
INTAKE_PRECISION_MAX = 160
INTAKE_CHAMP_MAX = 100
INTAKE_CHAMP_MAX_PAR_NOM = {
    "nature": 8,
    "langue": 2,
    "adresse_app": 60,
    "adresse_province": 60,
    "adresse_pays": 60,
    "adresse_code_postal": 10,
    "date_naissance": 10,
    "occupation": max(len(cle) for cle in OCCUPATIONS),
    "employeur": INTAKE_NOM_MAX,
}
INTAKE_BROUILLON_MAX = 2500
INTAKE_CONSENTEMENT_VERSION = "1"

# Inert-handling allowlist (aligned 1:1 with document.ALLOWED_EXTENSIONS; no HTML/SVG/JS/macros).
PORTAIL_EXTENSIONS = {
    "pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx",
    "odt", "ods", "odp", "rtf", "txt", "csv", "md",
    "eml", "msg",
    "jpg", "jpeg", "png", "tif", "tiff", "heic", "heif", "webp", "gif", "bmp",
    "mp3", "m4a", "wav", "ogg", "flac",
    "mp4", "mov", "webm", "mkv", "avi",
    "zip", "7z", "rar",
}


def _is_production() -> bool:
    return os.environ.get("ENV") == "production"


@lru_cache(maxsize=1)
def _secret_manager_client():
    """Share one Secret Manager gRPC client per worker; failed init is not cached."""
    from google.cloud import secretmanager

    return secretmanager.SecretManagerServiceClient()


@lru_cache(maxsize=None)
def _from_secret_manager(secret_id: str) -> str:
    project = os.environ["FIREBASE_PROJECT_ID"]
    name = f"projects/{project}/secrets/{secret_id}/versions/latest"
    response = _secret_manager_client().access_secret_version(request={"name": name})
    return response.payload.data.decode("utf-8")


_PORTAIL_STARTUP_SECRET_IDS = (
    "portail-secret-key",
    "firebase-api-key",
    "cf-origin-secret",
)


def _prefetch_secrets(
    secret_ids: tuple[str, ...] = _PORTAIL_STARTUP_SECRET_IDS,
) -> None:
    """Warm ``_from_secret_manager`` in parallel on production cold start."""
    if not _is_production() or not secret_ids:
        return
    try:
        _secret_manager_client()
    except Exception:
        return

    def _warm(sid: str) -> None:
        try:
            _from_secret_manager(sid)
        except Exception:
            # Cold-start cache warm-up only; actual reads in _secret() enforce required secrets.
            pass

    with ThreadPoolExecutor(max_workers=len(secret_ids)) as pool:
        list(pool.map(_warm, secret_ids))


def _secret(secret_id: str, env_var: str, required: bool = True,
            errors: Optional[list] = None) -> str:
    """*errors*, when given, receives the CLASS name of a Secret Manager
    failure an optional secret swallowed — how a caller tells « unreadable »
    from « unset » (cf_origin_secret)."""
    if _is_production():
        try:
            value = _from_secret_manager(secret_id)
        except Exception as exc:
            if required:
                raise
            if errors is not None:
                errors.append(type(exc).__name__)
            return ""
        if required and not value:
            raise RuntimeError(
                f"Empty required secret {secret_id!r} in Secret Manager."
            )
        return value
    value = os.environ.get(env_var, "")
    if required and not value:
        raise RuntimeError(
            f"Missing required env var {env_var}. "
            f"Set it in your local .env file or shell environment."
        )
    return value


def portail_secret_key() -> str:
    """The portal Flask session key — DISTINCT from the main service's.

    Key separation is the real session boundary: a portal cookie can never
    validate against the main app's signature check, nor the reverse.
    Required — the portal cannot boot without it.
    """
    return _secret("portail-secret-key", "PORTAIL_SECRET_KEY")


def firebase_api_key() -> str:
    """Web API key for the sign-in page (public-by-design, kept out of git)."""
    return _secret("firebase-api-key", "FIREBASE_API_KEY", required=False)


class OriginSecret(NamedTuple):
    """The Cloudflare origin secret, and why the check is off when it is."""

    value: str
    reason: str = ""        # "" when armed; else a closed code, for the log
    error_type: str = ""    # the Secret Manager error's CLASS, when unreadable


def cf_origin_secret() -> OriginSecret:
    """Resolve ``cf-origin-secret`` (fail-closed in prod, optional locally)."""
    # Must read via _secret() so portail.yaml inventory checks stay aligned.
    errors: list = []
    value = _secret("cf-origin-secret", "CF_ORIGIN_SECRET",
                    required=_is_production(), errors=errors)
    if errors:
        return OriginSecret("", "cf_origin_secret_unreadable", errors[0])
    return OriginSecret(value, "" if value else "cf_origin_secret_unset")
