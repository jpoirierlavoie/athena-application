"""Configuration loaded from Secret Manager in production, env vars locally."""

import os
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache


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


def _secret(secret_id: str, env_var: str, required: bool = True) -> str:
    """Resolve a secret from Secret Manager in prod or env locally; ``""`` if optional."""
    if _is_production():
        try:
            value = _from_secret_manager(secret_id)
        except Exception:
            if required:
                raise
            return ""
        if required and not value:
            raise RuntimeError(f"Empty required secret {secret_id!r} in Secret Manager.")
        return value
    value = os.environ.get(env_var, "")
    if required and not value:
        raise RuntimeError(
            f"Missing required env var {env_var}. "
            f"Set it in your local .env file or shell environment."
        )
    return value


_STARTUP_SECRET_IDS = (
    "flask-secret-key",
    "firebase-api-key",
    "dav-password-hash",
    "cf-origin-secret",
    "graph-client-secret",
    "courrier-graph-client-secret",
    "supernote-cf-access-secret",
    "supernote-api-key",
)


def _prefetch_secrets() -> None:
    """Warm Secret Manager entries concurrently on cold start in production."""
    if not _is_production():
        return
    try:
        _secret_manager_client()
    except Exception:
        return
    with ThreadPoolExecutor(max_workers=len(_STARTUP_SECRET_IDS)) as pool:
        futures = [pool.submit(_from_secret_manager, sid) for sid in _STARTUP_SECRET_IDS]
        for fut in futures:
            try:
                fut.result()
            except Exception:
                # Required/optional handling remains in _secret().
                pass


_prefetch_secrets()


class Config:
    """Base configuration loaded from environment variables and Secret Manager."""

    SECRET_KEY: str = _secret("flask-secret-key", "SECRET_KEY")
    ENV: str = os.environ.get("ENV", "development")

    FIREBASE_PROJECT_ID: str = os.environ["FIREBASE_PROJECT_ID"]
    FIREBASE_APP_ID: str = os.environ.get("FIREBASE_APP_ID", "")
    FIREBASE_STORAGE_BUCKET: str = os.environ["FIREBASE_STORAGE_BUCKET"]
    # Public-by-design (rendered to browser) but kept out of git.
    FIREBASE_API_KEY: str = _secret("firebase-api-key", "FIREBASE_API_KEY", required=False)

    AUTHORIZED_USER_EMAIL: str = os.environ["AUTHORIZED_USER_EMAIL"]
    SESSION_LIFETIME_HOURS: int = int(os.environ.get("SESSION_LIFETIME_HOURS", "12"))

    DAV_USERNAME: str = os.environ.get("AUTHORIZED_USER_EMAIL", "")
    DAV_PASSWORD_HASH: str = _secret("dav-password-hash", "DAV_PASSWORD_HASH", required=False)

    RECAPTCHA_ENTERPRISE_SITE_KEY: str = os.environ.get("RECAPTCHA_ENTERPRISE_SITE_KEY", "")
    APPCHECK_DEBUG_TOKEN: str = os.environ.get("APPCHECK_DEBUG_TOKEN", "")

    # Fail-closed in production so an empty/missing secret cannot disable origin auth.
    CF_ORIGIN_SECRET: str = _secret("cf-origin-secret", "CF_ORIGIN_SECRET", required=_is_production())

    REQUIRE_MFA: bool = os.environ.get("REQUIRE_MFA", "true").lower() == "true"
    RATE_LIMIT_LOGIN: str = os.environ.get("RATE_LIMIT_LOGIN", "5 per minute")

    # Canonical OAuth issuer / RFC 8707 resource base; never derive from request.host.
    # No kill switch: revoke tokens via scripts.revoke_mcp_tokens.
    MCP_CANONICAL_ORIGIN: str = os.environ.get(
        "MCP_CANONICAL_ORIGIN", "https://athena.poirierlavoie.ca"
    ).rstrip("/")

    MAX_CONTENT_LENGTH: int = 25 * 1024 * 1024

    # Microsoft Graph outbound email — MAIN SERVICE ONLY (never set on portail).
    GRAPH_TENANT_ID: str = os.environ.get("GRAPH_TENANT_ID", "")
    GRAPH_CLIENT_ID: str = os.environ.get("GRAPH_CLIENT_ID", "")
    GRAPH_SENDER_UPN: str = os.environ.get("GRAPH_SENDER_UPN", "")
    # Empty omits the sender display name in sendMail (Exchange may override directory names).
    GRAPH_SENDER_NAME: str = os.environ.get("GRAPH_SENDER_NAME", "")
    GRAPH_CLIENT_SECRET: str = _secret(
        "graph-client-secret", "GRAPH_CLIENT_SECRET", required=False
    )

    @classmethod
    def graph_configured(cls) -> bool:
        """True when every Graph credential needed to send email is present."""
        return bool(
            cls.GRAPH_TENANT_ID
            and cls.GRAPH_CLIENT_ID
            and cls.GRAPH_CLIENT_SECRET
            and cls.GRAPH_SENDER_UPN
        )

    # Bookings sync — MAIN SERVICE ONLY.
    BOOKINGS_SYNC_ACTIVE: bool = (
        os.environ.get("BOOKINGS_SYNC_ACTIVE", "true").lower() == "true"
    )
    # Bookings subjects end with "{sep} {keyword}" (suffix anchor excludes internal events).
    BOOKINGS_SUBJECT_KEYWORDS: tuple[str, ...] = tuple(
        k.strip()
        for k in os.environ.get(
            "BOOKINGS_SUBJECT_KEYWORDS", "Consultation"
        ).split(",")
        if k.strip()
    )
    # Accent/case-folded keyword → extrajudiciaire hearing_type.
    BOOKINGS_TYPE_PAR_MOT_CLE: dict[str, str] = {
        "consultation": "consultation",
        "rencontre": "rencontre",
    }
    BOOKINGS_TYPE_DEFAUT: str = "consultation"
    BOOKINGS_SYNC_LOOKAHEAD_DAYS: int = int(
        os.environ.get("BOOKINGS_SYNC_LOOKAHEAD_DAYS", "90")
    )
    BOOKINGS_SYNC_LOOKBACK_DAYS: int = int(
        os.environ.get("BOOKINGS_SYNC_LOOKBACK_DAYS", "1")
    )
    BOOKINGS_JURISTE_UPN: str = os.environ.get("BOOKINGS_JURISTE_UPN", "")
    # Entra user GUID required by /onlineMeetings and /getAllTranscripts without User.Read.All.
    BOOKINGS_JURISTE_OBJECT_ID: str = os.environ.get(
        "BOOKINGS_JURISTE_OBJECT_ID", ""
    ).strip()
    # Emits INFO (root sits at INFO in prod) with predicate booleans/domains only, no PII.
    BOOKINGS_DEBUG_PAYLOAD: bool = (
        os.environ.get("BOOKINGS_DEBUG_PAYLOAD", "false").lower() == "true"
    )

    @classmethod
    def bookings_configured(cls) -> bool:
        """True when Bookings sync can run (Graph creds + a mailbox to poll)."""
        return bool(cls.graph_configured() and cls.BOOKINGS_JURISTE_UPN)

    TEAMS_REUNIONS_ACTIF: bool = (
        os.environ.get("TEAMS_REUNIONS_ACTIF", "false").lower() == "true"
    )
    PORTAIL_RDV_ACTIF: bool = (
        os.environ.get("PORTAIL_RDV_ACTIF", "false").lower() == "true"
    )

    @classmethod
    def teams_configured(cls) -> bool:
        """True when Graph Teams creation/diagnostics can run for the lawyer."""
        return bool(
            cls.graph_configured()
            and cls.BOOKINGS_JURISTE_UPN
            and cls.BOOKINGS_JURISTE_OBJECT_ID
        )

    # One-way push of confirmed hearings to Outlook; loop-proof via extended-property marker.
    MIROIR_OUTLOOK_ACTIF: bool = (
        os.environ.get("MIROIR_OUTLOOK_ACTIF", "true").lower() == "true"
    )
    MIROIR_OUTLOOK_LOOKAHEAD_DAYS: int = int(
        os.environ.get("MIROIR_OUTLOOK_LOOKAHEAD_DAYS", "365")
    )
    MIROIR_OUTLOOK_LOOKBACK_DAYS: int = int(
        os.environ.get("MIROIR_OUTLOOK_LOOKBACK_DAYS", "30")
    )

    FACTURES_RETARD_ACTIF: bool = (
        os.environ.get("FACTURES_RETARD_ACTIF", "true").lower() == "true"
    )

    # Courrier module (application-mode Entra credentials, zero Mail.Send).
    COURRIER_ACTIF: bool = (
        os.environ.get("COURRIER_ACTIF", "false").lower() == "true"
    )
    COURRIER_GRAPH_CLIENT_ID: str = os.environ.get("COURRIER_GRAPH_CLIENT_ID", "")
    COURRIER_GRAPH_CLIENT_SECRET: str = _secret(
        "courrier-graph-client-secret", "COURRIER_GRAPH_CLIENT_SECRET", required=False
    )
    COURRIER_UPN: str = os.environ.get("COURRIER_UPN", "")
    COURRIER_ONEDRIVE_ROOT: str = (
        os.environ.get("COURRIER_ONEDRIVE_ROOT", "Dossiers").strip().strip("/")
    )
    MIROIR_SHAREPOINT_DOSSIERS_DRIVE_ID: str = (
        os.environ.get("MIROIR_SHAREPOINT_DOSSIERS_DRIVE_ID", "").strip()
    )
    MIROIR_SHAREPOINT_BIBLIOTHEQUE_DRIVE_ID: str = (
        os.environ.get("MIROIR_SHAREPOINT_BIBLIOTHEQUE_DRIVE_ID", "").strip()
    )
    MIROIR_SHAREPOINT_CABINET_DRIVE_ID: str = (
        os.environ.get("MIROIR_SHAREPOINT_CABINET_DRIVE_ID", "").strip()
    )
    MIROIR_ONEDRIVE_ACTIF: bool = (
        os.environ.get("MIROIR_ONEDRIVE_ACTIF", "false").lower() == "true"
    )
    MIROIR_ONEDRIVE_QUEUE: str = (
        os.environ.get("MIROIR_ONEDRIVE_QUEUE", "portail").strip() or "portail"
    )

    @classmethod
    def courrier_configured(cls) -> bool:
        """True when every credential needed by the Outlook Courrier module is set."""
        return bool(
            cls.GRAPH_TENANT_ID
            and cls.COURRIER_GRAPH_CLIENT_ID
            and cls.COURRIER_GRAPH_CLIENT_SECRET
            and cls.COURRIER_UPN
        )

    @classmethod
    def miroir_onedrive_configured(cls) -> bool:
        """True when credentials and all three SharePoint drive IDs are configured."""
        return bool(
            cls.courrier_configured()
            and cls.MIROIR_SHAREPOINT_DOSSIERS_DRIVE_ID
            and cls.MIROIR_SHAREPOINT_BIBLIOTHEQUE_DRIVE_ID
            and cls.MIROIR_SHAREPOINT_CABINET_DRIVE_ID
        )

    # Two-way Supernote Private Cloud To-Do sync (MAIN SERVICE ONLY).
    MIROIR_SUPERNOTE_ACTIF: bool = (
        os.environ.get("MIROIR_SUPERNOTE_ACTIF", "false").lower() == "true"
    )
    SUPERNOTE_URL: str = os.environ.get("SUPERNOTE_URL", "").strip().rstrip("/")
    SUPERNOTE_CF_ACCESS_CLIENT_ID: str = os.environ.get(
        "SUPERNOTE_CF_ACCESS_CLIENT_ID", ""
    ).strip()
    SUPERNOTE_CF_ACCESS_SECRET: str = _secret(
        "supernote-cf-access-secret", "SUPERNOTE_CF_ACCESS_SECRET", required=False
    )
    SUPERNOTE_API_KEY: str = _secret(
        "supernote-api-key", "SUPERNOTE_API_KEY", required=False
    )

    @classmethod
    def miroir_supernote_configured(cls) -> bool:
        """True when Supernote URL, API key, and Cloudflare Access service token are set."""
        return bool(
            cls.SUPERNOTE_URL
            and cls.SUPERNOTE_API_KEY
            and cls.SUPERNOTE_CF_ACCESS_CLIENT_ID
            and cls.SUPERNOTE_CF_ACCESS_SECRET
        )

    FEATURE_INTAKE: bool = (
        os.environ.get("FEATURE_INTAKE", "false").lower() == "true"
    )

    # Seed/fallback only: live firm info lives in Firestore settings/cabinet (utils.cabinet).
    FIRM_NAME: str = os.environ.get("FIRM_NAME", "")
    FIRM_STREET: str = os.environ.get("FIRM_STREET", "")
    FIRM_UNIT: str = os.environ.get("FIRM_UNIT", "")
    FIRM_CITY: str = os.environ.get("FIRM_CITY", "")
    FIRM_PROVINCE: str = os.environ.get("FIRM_PROVINCE", "QC")
    FIRM_POSTAL_CODE: str = os.environ.get("FIRM_POSTAL_CODE", "")
    FIRM_PHONE: str = os.environ.get("FIRM_PHONE", "")
    FIRM_FAX: str = os.environ.get("FIRM_FAX", "")
    FIRM_EMAIL: str = os.environ.get("FIRM_EMAIL", "")
    GST_NUMBER: str = os.environ.get("GST_NUMBER", "")
    QST_NUMBER: str = os.environ.get("QST_NUMBER", "")
