"""Environment-based configuration for Pallas Athena.

In production (ENV=production on App Engine), sensitive values are pulled from
Google Cloud Secret Manager. Locally, they are read from environment variables
(typically supplied by a gitignored .env file loaded by Flask).
"""

import os
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache


def _is_production() -> bool:
    return os.environ.get("ENV") == "production"


@lru_cache(maxsize=1)
def _secret_manager_client():
    """ONE Secret Manager client per process (2026-11-12). Each client opens
    its own gRPC channel and resolves credentials; every gunicorn worker
    used to build one PER SECRET at import, five of them, inside the start
    a cold request waits for. A failed construction is not cached: the next
    secret tries again, as before."""
    from google.cloud import secretmanager

    return secretmanager.SecretManagerServiceClient()


@lru_cache(maxsize=None)
def _from_secret_manager(secret_id: str) -> str:
    project = os.environ["FIREBASE_PROJECT_ID"]
    name = f"projects/{project}/secrets/{secret_id}/versions/latest"
    response = _secret_manager_client().access_secret_version(request={"name": name})
    return response.payload.data.decode("utf-8")


def _secret(secret_id: str, env_var: str, required: bool = True) -> str:
    """Resolve a sensitive value: Secret Manager in prod, env var locally.

    Optional secrets (``required=False``) resolve to ``""`` when absent in
    either source instead of failing application startup.
    """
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
)


def _prefetch_secrets() -> None:
    """Warm Secret Manager entries concurrently on cold start in production."""
    if not _is_production():
        return
    try:
        # Build and cache the single shared gRPC client before fanning out.
        _secret_manager_client()
    except Exception:
        return
    with ThreadPoolExecutor(max_workers=len(_STARTUP_SECRET_IDS)) as pool:
        futures = [pool.submit(_from_secret_manager, sid) for sid in _STARTUP_SECRET_IDS]
        for fut in futures:
            try:
                fut.result()
            except Exception:
                # Required/optional handling remains in _secret() inside Config.
                pass


_prefetch_secrets()


class Config:
    """Base configuration loaded from environment variables and Secret Manager."""

    # Flask
    SECRET_KEY: str = _secret("flask-secret-key", "SECRET_KEY")
    ENV: str = os.environ.get("ENV", "development")

    # Firebase / GCP — non-secret identifiers
    FIREBASE_PROJECT_ID: str = os.environ["FIREBASE_PROJECT_ID"]
    FIREBASE_APP_ID: str = os.environ.get("FIREBASE_APP_ID", "")
    FIREBASE_STORAGE_BUCKET: str = os.environ["FIREBASE_STORAGE_BUCKET"]
    # Public-by-design (rendered to the browser) but kept out of git.
    FIREBASE_API_KEY: str = _secret("firebase-api-key", "FIREBASE_API_KEY", required=False)

    # Single authorized user
    AUTHORIZED_USER_EMAIL: str = os.environ["AUTHORIZED_USER_EMAIL"]

    # Session
    SESSION_LIFETIME_HOURS: int = int(os.environ.get("SESSION_LIFETIME_HOURS", "12"))

    # DAV Basic Auth (separate from Firebase Auth)
    DAV_USERNAME: str = os.environ.get("AUTHORIZED_USER_EMAIL", "")
    DAV_PASSWORD_HASH: str = _secret("dav-password-hash", "DAV_PASSWORD_HASH", required=False)

    # App Check (reCAPTCHA Enterprise)
    RECAPTCHA_ENTERPRISE_SITE_KEY: str = os.environ.get("RECAPTCHA_ENTERPRISE_SITE_KEY", "")
    APPCHECK_DEBUG_TOKEN: str = os.environ.get("APPCHECK_DEBUG_TOKEN", "")  # local dev only

    # Cloudflare origin secret: optional locally, fail-closed in production so
    # an empty/missing Secret Manager payload cannot silently disable the
    # direct-to-App-Engine origin guard.
    CF_ORIGIN_SECRET: str = _secret("cf-origin-secret", "CF_ORIGIN_SECRET", required=_is_production())

    # Multi-Factor Authentication
    REQUIRE_MFA: bool = os.environ.get("REQUIRE_MFA", "true").lower() == "true"

    # Rate limiting
    RATE_LIMIT_LOGIN: str = os.environ.get("RATE_LIMIT_LOGIN", "5 per minute")

    # MCP connector (Phase I) — canonical origin.
    # MCP_CANONICAL_ORIGIN is the OAuth issuer and the base of the RFC 8707
    # resource identifier; it must never be derived from request.host
    # (Host-header trust). Override locally for MCP Inspector testing.
    # There is no MCP kill switch: MCP_ENABLED, MCP_WRITE_ENABLED and
    # MCP_COMPTABILITE_ENABLED were removed on 2026-10-05 (the lawyer's
    # decision) — the connector, its writes and its accounting tools are
    # always on. To stop it, revoke the tokens: scripts.revoke_mcp_tokens.
    MCP_CANONICAL_ORIGIN: str = os.environ.get(
        "MCP_CANONICAL_ORIGIN", "https://athena.poirierlavoie.ca"
    ).rstrip("/")

    # Request size limits
    MAX_CONTENT_LENGTH: int = 25 * 1024 * 1024  # 25 MB (document uploads)

    # Microsoft Graph — outbound email (portail client L1; reused by the
    # future phase J notification pipeline). All optional: unset means the
    # outbound-email feature is disabled and callers degrade with a French
    # message (never a crash). MAIN SERVICE ONLY — none of these values may
    # appear in the portal service's environment (spec L1 §8.1).
    GRAPH_TENANT_ID: str = os.environ.get("GRAPH_TENANT_ID", "")
    GRAPH_CLIENT_ID: str = os.environ.get("GRAPH_CLIENT_ID", "")
    GRAPH_SENDER_UPN: str = os.environ.get("GRAPH_SENDER_UPN", "")
    # Nom d'affichage de l'expéditeur (le « name » du from Graph). Sans lui,
    # les clients voient le nom d'annuaire de la boîte dont reception@ est
    # l'alias — « Jason Poirier Lavoie » — plutôt que la réception du cabinet.
    # Vide = comportement historique (aucun name dans la charge sendMail).
    # NB : Exchange Online peut réécrire le nom d'affichage d'un expéditeur de
    # l'organisation vers sa valeur d'annuaire ; si ce réglage ne tient pas à
    # l'essai réel, la solution durable est de convertir reception@ en boîte
    # partagée portant son propre nom (opération Exchange, pas code).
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

    # Bookings sync (phase L2). Imports « Bookings with me » reservations as
    # hearings gated behind confirmation="à_confirmer". Reuses the L1 Graph
    # app registration (adds the Calendars.ReadWrite application permission —
    # a manual Entra step). MAIN SERVICE ONLY.
    BOOKINGS_SYNC_ACTIVE: bool = (
        os.environ.get("BOOKINGS_SYNC_ACTIVE", "true").lower() == "true"
    )
    # Subject-keyword predicate: a Bookings meeting type is detected when the
    # subject ENDS with « {séparateur} {keyword} » (case- and accent-folded;
    # comma-separated env). « Bookings with me » names the event
    # « {Customer} - {Service} », so the service name is a SUFFIX — and the
    # anchor is what keeps « Réunion d'équipe » out (see graph_calendrier
    # .mot_cle_correspondant: the organizer is the juriste for a self-created
    # event too, so the keyword is the ONLY discriminant).
    BOOKINGS_SUBJECT_KEYWORDS: tuple[str, ...] = tuple(
        k.strip()
        for k in os.environ.get(
            "BOOKINGS_SUBJECT_KEYWORDS", "Consultation"
        ).split(",")
        if k.strip()
    )
    # Keyword → hearing_type. Keys are accent/case-folded (the lookup folds the
    # detected keyword the same way). Both values belong to the EXISTING
    # extrajudiciaire vocabulary of models/hearing.py, so forum_of keeps
    # deriving correctly and the Calendar already has a label and a colour for
    # them. A keyword with no entry falls back to BOOKINGS_TYPE_DEFAUT and is
    # LOGGED — adding a service in app.yaml without mapping it here must not
    # be silent.
    BOOKINGS_TYPE_PAR_MOT_CLE: dict[str, str] = {
        "consultation": "consultation",
        # Le service Bookings « Rencontre » (renommé de « Réunion » le
        # 2026-07-30, bascule nette — aucun rendez-vous ne portait l'ancien
        # nom). Le mot-clé plié coïncide avec le type d'audience : le libellé
        # Bookings et le type Athéna disent le même mot.
        "rencontre": "rencontre",
    }
    BOOKINGS_TYPE_DEFAUT: str = "consultation"
    BOOKINGS_SYNC_LOOKAHEAD_DAYS: int = int(
        os.environ.get("BOOKINGS_SYNC_LOOKAHEAD_DAYS", "90")
    )
    BOOKINGS_SYNC_LOOKBACK_DAYS: int = int(
        os.environ.get("BOOKINGS_SYNC_LOOKBACK_DAYS", "1")
    )
    # The mailbox whose calendar is queried (the juriste's Bookings mailbox).
    # Empty → the sync short-circuits (nothing to query).
    BOOKINGS_JURISTE_UPN: str = os.environ.get("BOOKINGS_JURISTE_UPN", "")
    # Entra user object GUID (`az ad user show --id <UPN> --query id -o tsv`)
    # required by Graph Cloud Communications endpoints (/onlineMeetings and
    # /getAllTranscripts) so the app never needs directory-wide User.Read.All.
    BOOKINGS_JURISTE_OBJECT_ID: str = os.environ.get(
        "BOOKINGS_JURISTE_OBJECT_ID", ""
    ).strip()
    # §4.4 predicate tuning: log the first detected + first undetected event
    # (predicate booleans + attendee DOMAINS only — never the subject, which
    # embeds the client's name). Emitted at INFO, not DEBUG: the root logger
    # sits at INFO in production, so a DEBUG line produced NOTHING there —
    # this comment said DEBUG until 2026-09-12, describing the defect rather
    # than the code that fixed it (routes/taches_bookings._debug_payload).
    BOOKINGS_DEBUG_PAYLOAD: bool = (
        os.environ.get("BOOKINGS_DEBUG_PAYLOAD", "false").lower() == "true"
    )

    @classmethod
    def bookings_configured(cls) -> bool:
        """True when Bookings sync can run (Graph creds + a mailbox to poll)."""
        return bool(cls.graph_configured() and cls.BOOKINGS_JURISTE_UPN)

    # Microsoft Teams meetings (Lot 1 of portal booking upgrade): Graph
    # online-meeting creation + timed agenda + transcription / Copilot insights.
    # Permissions and Teams Admin Center policies applied 2026-11-20.
    TEAMS_REUNIONS_ACTIF: bool = (
        os.environ.get("TEAMS_REUNIONS_ACTIF", "false").lower() == "true"
    )
    # Portail self-service rendez-vous (Lot 2): availability sync + public /rdv
    # + invite type="rdv" + self-serve reschedule/cancel.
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

    # Miroir Outlook (2026-07-29). Pushes confirmed Athéna hearings into the
    # juriste's DEFAULT Outlook calendar during office hours (they then count toward
    # Exchange free/busy, so « Bookings with me » stops offering slots over a
    # court date). One-way, Firestore-read-only; loop-proof against the
    # Bookings sync via the extended-property marker (utils/graph_calendrier).
    # Same mailbox and credentials as the Bookings sync (bookings_configured).
    MIROIR_OUTLOOK_ACTIF: bool = (
        os.environ.get("MIROIR_OUTLOOK_ACTIF", "true").lower() == "true"
    )
    # Lookahead 365 (court dates are set well beyond the Bookings sync's 90
    # days; calendarView caps at 1825 days — 4× margin). Lookback 30: cleans
    # up mirrors of hearings deleted/postponed up to a month after the fact;
    # beyond that a past mirror stays in Outlook as history (documented).
    MIROIR_OUTLOOK_LOOKAHEAD_DAYS: int = int(
        os.environ.get("MIROIR_OUTLOOK_LOOKAHEAD_DAYS", "365")
    )
    MIROIR_OUTLOOK_LOOKBACK_DAYS: int = int(
        os.environ.get("MIROIR_OUTLOOK_LOOKBACK_DAYS", "30")
    )

    # The daily lateness sweep (2026-11-11, lot 2 of « Factures : retard,
    # radiation, intérêts »): every day at 09:00, Montréal time (cron.yaml),
    # routes/taches_factures marks « en_retard » each « envoyée » invoice
    # models/invoice.is_overdue says is late. The MIROIR_OUTLOOK_ACTIF
    # precedent, to the letter: read from the environment, default true —
    # and app.yaml ships it "false" until the lawyer has reviewed the
    # read-only preview (scripts/apercu_factures_echues, DEPLOYMENT.md §15).
    # Off, the cron answers {"actif": false} and reads and writes nothing.
    FACTURES_RETARD_ACTIF: bool = (
        os.environ.get("FACTURES_RETARD_ACTIF", "true").lower() == "true"
    )

    # Courrier module (Outlook + OneDrive intake). Dedicated Entra app
    # registration in Application mode (client credentials), zero Mail.Send.
    # Shipped off in app.yaml until Phase 6 acceptance tests pass.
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

    # Intake trigger (phase L3). False in L2: the confirmation screen shows the
    # « envoyer le formulaire d'ouverture » checkbox DISABLED with a tooltip,
    # and the confirm route never emits an intake invitation.
    FEATURE_INTAKE: bool = (
        os.environ.get("FEATURE_INTAKE", "false").lower() == "true"
    )

    # Firm info — SEED AND FALLBACK ONLY, never the live value.
    #
    # The live firm profile lives in Firestore at `settings/cabinet`
    # (models/settings.py) and is read through utils.cabinet.cabinet_dict().
    # These class-body reads happen ONCE per gunicorn worker at import, so
    # nothing at runtime can write them — which is exactly why the editable
    # copy had to move. They still matter twice: they bootstrap a fresh
    # deploy on an empty database, and they are what get_cabinet() falls
    # back to when Firestore is unreadable. main.py's
    # `app.config.from_object(Config)` also still publishes them, though no
    # template reads them any more.
    #
    # The « portail » service reads FIRM_NAME/FIRM_PHONE from os.environ
    # directly (client/app.py) and CANNOT reach the singleton — see the note
    # there. Its values come from portail.yaml and change on a deploy.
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
