"""Portal-service configuration — constants (Annexe C) + lazy secrets.

The constants are plain module-level values importable by BOTH services: the
main service's invitation model/emission need PORTAIL_DB, PORTAIL_HOST and
the quotas, and the portal's own factory reads everything. Secrets are
resolved by FUNCTIONS called from the portal app factory only — never at
import time — so the main service can import this module without holding
accessor rights on the portal's secrets (and vice versa: no GRAPH_* value
exists here, spec L1 §8.1).

The _secret helpers mirror config.py's resolution policy (Secret Manager in
production, env vars locally) — duplicated rather than imported because
importing config.py resolves the MAIN service's required secrets at import
time, which the portal's service account must not need.
"""

import os
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from typing import NamedTuple, Optional

from utils.occupations import OCCUPATIONS

# ── Annexe C ─────────────────────────────────────────────────────────────

PORTAIL_HOST = os.environ.get("PORTAIL_HOST", "portail.poirierlavoie.ca")
_PROJECT_ID = os.environ.get("FIREBASE_PROJECT_ID", "")
PORTAIL_BUCKET = os.environ.get(
    "PORTAIL_BUCKET", f"{_PROJECT_ID}-portail-quarantaine"
)
PORTAIL_DB = "portail"          # named Firestore database (NOT the default)
PORTAIL_QUEUE = "portail"       # Cloud Tasks queue name
# Must equal the App Engine application region (verify with
# `gcloud app describe` before creating the queue — spec L1 §8.2).
TASKS_LOCATION = os.environ.get("TASKS_LOCATION", "northamerica-northeast1")
PORTAIL_RDV_ACTIF = os.environ.get("PORTAIL_RDV_ACTIF", "false").lower() == "true"
PORTAIL_SESSION_HOURS = 24
PORTAIL_MAX_FILE_MB = 200
PORTAIL_MAX_FILES = 50
PORTAIL_MAX_TOTAL_MB = 1024
INVITATION_DOCUMENTS_JOURS = 14
INVITATION_INTAKE_JOURS = 14    # réservé à la phase L3
# Plafond de renvois de lien par invitation (décision utilisateur D-4,
# 2026-07-27). La limite 5/h de /api/renvoi est par IP et se réinitialise ;
# celle-ci borne le total sur la vie de l'invitation. Appliqué EN SILENCE :
# la réponse de /api/renvoi reste identique octet pour octet (§6.3), sinon
# un message distinct deviendrait un oracle d'existence.
INVITATION_MAX_RENVOIS = 10
# Statuts depuis lesquels le client peut encore ouvrir une session et
# téléverser (décision D-2, 2026-07-27) : un lot soumis reste ouvert jusqu'à
# ce que le JURISTE le marque traité, pour que « j'ai oublié une page » soit
# récupérable. « traitée » est terminal — ses fichiers de quarantaine sont
# purgés, un téléversement écrirait dans un lot archivé.
# DÉFINI ICI parce que les DEUX services l'importent : une copie par service
# dériverait, et le portail enfilerait des renvois que le service principal
# rejetterait en silence (courriel fantôme).
STATUTS_SESSION = ("envoyée", "ouverte", "soumise")
# Statuts FERMÉS — dont rien ne fait jamais revenir. Ils gouvernent deux
# décisions qui doivent s'accorder, et qui vivaient dans deux fichiers
# différents (portail et service principal) : la dérogation de finalisation du
# portail, et la promotion de statut de ``ajouter_soumission``. « traitée » en
# fait partie au même titre que « révoquée »/« refusée » : ses fichiers de
# quarantaine sont purgés et son enveloppe archivée. La leçon de
# STATUTS_SESSION ci-dessus vaut ici : une copie par service dériverait, et la
# dérive ROUVRIRAIT une invitation close — ``ajouter_soumission`` remet le
# statut à « soumise », lequel autorise de nouveau le téléversement.
STATUTS_FERMES = ("révoquée", "refusée", "traitée")
CHUNK_MIB = 8                   # multiple of 256 KiB (GCS resumable protocol)

# ── Formulaire d'ouverture « intake » (L3 §7) ────────────────────────────
# Les bornes ne sont PAS cosmétiques. Le brouillon vit dans la session Flask,
# c'est-à-dire dans un témoin signé, que les navigateurs plafonnent à ~4096
# octets — et un dépassement est SILENCIEUX : le navigateur jette le témoin,
# donc le client perd sa session en plein formulaire, alors que son lien à
# usage unique est déjà consommé. INTAKE_BROUILLON_MAX est la ceinture : le
# serveur refuse une étape en français plutôt que de laisser le témoin
# déborder. Le pire cas des bornes ci-dessous dépasse ce plafond : la
# ceinture le refuse, et tests/test_portail_intake.py mesure ce qui passe.
INTAKE_MAX_ADVERSES = 5
INTAKE_NOM_MAX = 120
# La spec L3 §7 disait 200. Mesure faite (test_portail_intake), le pire cas à
# 200 pèse 4451 octets sérialisés — au-delà du témoin, donc un formulaire
# légitimement rempli au maximum aurait été refusé, ou pire aurait fait
# disparaître la session. 160 caractères restent très généreux pour une ligne
# du genre « mon ancien employeur ».
INTAKE_PRECISION_MAX = 160
INTAKE_CHAMP_MAX = 100          # champs libres d'identité et d'adresse
# Bornes plus serrées là où la donnée l'est : un code postal ou une province
# n'a aucune raison de consommer le budget d'un nom.
INTAKE_CHAMP_MAX_PAR_NOM = {
    "nature": 8,
    "langue": 2,
    "adresse_app": 60,
    "adresse_province": 60,
    "adresse_pays": 60,
    "adresse_code_postal": 10,
    "date_naissance": 10,       # AAAA-MM-JJ
    # Une clé de utils/occupations, jamais un libellé : la plus longue suffit.
    "occupation": max(len(cle) for cle in OCCUPATIONS),
    "employeur": INTAKE_NOM_MAX,
}
# Plafond DUR, en octets UTF-8 du brouillon sérialisé. Il ne double pas les
# bornes par champ ci-dessus, il les CEINTURE : celles-ci bornent chaque
# saisie, celui-ci garantit que le témoin final tient, accents compris (« é »
# pèse deux octets, donc un formulaire entièrement accentué pèse le double
# d'un formulaire ASCII de même longueur). La valeur tient compte de
# l'inflation base64 (4/3) et de ce que le témoin porte aussi l'identité, le
# secret CSRF et la signature. Épinglé empiriquement par
# tests/test_portail_intake.py, qui mesure le Set-Cookie réel.
INTAKE_BROUILLON_MAX = 2500
INTAKE_CONSENTEMENT_VERSION = "1"

# Inert-handling whitelist (spec §7.5, aligned 1:1 with document.ALLOWED_EXTENSIONS):
# notably NO svg/html/htm/js and NO macro-enabled Office (.docm/.xlsm/.pptm).
# Archives remain INERT: nothing server-side ever unpacks them.
PORTAIL_EXTENSIONS = {
    "pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx",
    "odt", "ods", "odp", "rtf", "txt", "csv", "md",
    "eml", "msg",
    "jpg", "jpeg", "png", "tif", "tiff", "heic", "heif", "webp", "gif", "bmp",
    "mp3", "m4a", "wav", "ogg", "flac",
    "mp4", "mov", "webm", "mkv", "avi",
    "zip", "7z", "rar",
}

# ── Lazy secret resolution (mirror of config.py's policy) ────────────────


def _is_production() -> bool:
    return os.environ.get("ENV") == "production"


@lru_cache(maxsize=1)
def _secret_manager_client():
    """ONE Secret Manager client per process (2026-11-12), as in config.py:
    each client opens its own gRPC channel and resolves credentials. A
    failed construction is not cached: the next secret tries again."""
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
    """The SAME `cf-origin-secret` the main service checks (2026-09-30).

    Fail-closed in production (``ENV == "production"``): an unreadable or empty
    secret aborts startup, matching the main service's policy. Outside
    production it stays optional so local development runs without a secret.
    """
    # Through `_secret`, like every other secret of this module: the
    # portail.yaml inventory is pinned against these calls, in both directions.
    errors: list = []
    value = _secret("cf-origin-secret", "CF_ORIGIN_SECRET",
                    required=_is_production(), errors=errors)
    if errors:
        return OriginSecret("", "cf_origin_secret_unreadable", errors[0])
    return OriginSecret(value, "" if value else "cf_origin_secret_unset")
