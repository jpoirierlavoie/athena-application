"""Portal blueprint routes.

Every non-exempt route passes ``_garde`` (valid session + re-read invitation
for instant revocation), returning generic anti-enumeration messages on refusal.
"""

import json
import logging
import math
import re
import uuid
from datetime import date, datetime, timezone

from flask import (
    current_app,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from google.api_core.exceptions import PreconditionFailed

from client import _client_ip, limiter, portail_bp
from client.config import (
    CHUNK_MIB,
    INTAKE_BROUILLON_MAX,
    INTAKE_CHAMP_MAX,
    INTAKE_CHAMP_MAX_PAR_NOM,
    INTAKE_CONSENTEMENT_VERSION,
    INTAKE_MAX_ADVERSES,
    INTAKE_NOM_MAX,
    INTAKE_PRECISION_MAX,
    PORTAIL_EXTENSIONS,
    PORTAIL_MAX_FILE_MB,
    PORTAIL_MAX_FILES,
    PORTAIL_MAX_TOTAL_MB,
    PORTAIL_RDV_ACTIF,
    STATUTS_FERMES,
)
from client.i18n import normalize_lang, tr, translate_rdv_notice
from client.services import (
    disponibilites,
    invitations,
    rdv_validation,
    stockage,
    taches,
)
from utils import occupations
from utils.logging_setup import log_portail_event
from utils.validators import normalize_email

logger = logging.getLogger(__name__)

_MIB = 1024 * 1024
_MAX_PORTAIL_TOKEN_AGE_SECONDS = 10 * 60

_EXEMPT_ENDPOINTS = {
    "portail.racine",
    "portail.entree",
    "portail.creer_session",
    "portail.api_renvoi",
    "portail.sante",
    "portail.page_rdv_public",
    "portail.api_rdv_demander",
}


# Shared with main service: « traitée » purges quarantine, so late finalizations must refuse.
_STATUTS_TERMINAUX = STATUTS_FERMES


def _refus(reason: str):
    lang = getattr(g, "lang", "fr")
    log_portail_event(
        "session_refusee", "refused",
        invitation_id=session.get("inv_id"), reason=reason,
    )
    # Pop identity keys only (not session.clear()) so the CSRF token survives on open tabs.
    for cle in ("inv_id", "uid", "email", "batch", "seq",
                "files_count", "total_bytes", "intake", "lang"):
        session.pop(cle, None)
    if request.path.startswith("/api/"):
        return jsonify({"erreur": tr("err_invalid_or_expired", lang)}), 401
    return redirect(url_for("portail.entree"))


def _indisponible():
    """Return 503 on read outage without destroying the session."""
    lang = getattr(g, "lang", "fr")
    msg = tr("err_unavailable", lang)
    log_portail_event(
        "session_refusee", "failure",
        invitation_id=session.get("inv_id"), reason="lecture_indisponible",
    )
    if request.path.startswith("/api/"):
        return jsonify({"erreur": msg}), 503
    return render_template("erreur.html", message=msg), 503


# Required invitation type per endpoint (fail closed on unmapped endpoints).
_TYPE_REQUIS = {
    "portail.page_documents": "documents",
    "portail.api_televersement": "documents",
    "portail.api_finaliser": "documents",
    "portail.page_ouverture": "intake",
    "portail.api_intake_etape": "intake",
    "portail.api_intake_finaliser": "intake",
    "portail.page_rendez_vous": "rdv",
    "portail.api_rdv_etat": "rdv",
    "portail.api_rdv_retenir": "rdv",
    "portail.api_rdv_reserver": "rdv",
    "portail.api_rdv_reporter": "rdv",
    "portail.api_rdv_annuler": "rdv",
    "portail.confirmation": None,
}

# Finalization endpoints gate on terminal status rather than peut_televerser
# so already-uploaded client work is not orphaned.
_ENDPOINTS_FINALISATION = (
    "portail.confirmation",
    "portail.api_finaliser",
    "portail.api_intake_finaliser",
)
_ENDPOINTS_RDV_ETAT = (
    "portail.page_rendez_vous",
    "portail.api_rdv_etat",
)

_PAGE_DU_TYPE = {
    "documents": "portail.page_documents",
    "intake": "portail.page_ouverture",
    "rdv": "portail.page_rendez_vous",
}


def _rdv_actif() -> bool:
    return bool(current_app.config.get("PORTAIL_RDV_ACTIF", PORTAIL_RDV_ACTIF))

# Portal intake fields stay distinct from main-service contact model fields.
_CHAMPS_INTAKE = (
    "nature", "prenom", "nom", "date_naissance", "denomination", "neq",
    "occupation", "poste", "employeur",
    "langue", "telephone", "telephone2",
    "adresse_rue", "adresse_app", "adresse_ville",
    "adresse_province", "adresse_code_postal", "adresse_pays",
    "parties_adverses", "consentement",
)


def _date_valide(texte: str) -> bool:
    """Validate YYYY-MM-DD not in future locally without importing main models."""
    try:
        jour = date.fromisoformat(texte)
    except ValueError:
        return False
    return jour <= datetime.now(timezone.utc).date()

_PREFILL_VERS_FORMULAIRE = {
    "first_name": "prenom",
    "last_name": "nom",
    "organization_name": "denomination",
    "company_neq": "neq",
    "occupation": "occupation",
    "job_title": "poste",
    "organization": "employeur",
    "language": "langue",
    "phone_cell": "telephone",
    "phone_home": "telephone2",
    "address_street": "adresse_rue",
    "address_unit": "adresse_app",
    "address_city": "adresse_ville",
    "address_province": "adresse_province",
    "address_postal_code": "adresse_code_postal",
    "address_country": "adresse_pays",
}


def _depuis_prefill(prefill: dict) -> dict:
    brouillon = {
        champ: str(prefill[cle])
        for cle, champ in _PREFILL_VERS_FORMULAIRE.items()
        if prefill.get(cle)
    }
    if prefill.get("type") == "organization":
        brouillon["nature"] = "morale"
    elif prefill.get("type"):
        brouillon["nature"] = "physique"
    if brouillon.get("langue") not in ("fr", "en"):
        brouillon.pop("langue", None)
    if brouillon.get("occupation") not in occupations.OCCUPATIONS:
        brouillon.pop("occupation", None)
    return brouillon


@portail_bp.before_request
def _garde():
    if request.endpoint in _EXEMPT_ENDPOINTS or request.endpoint is None:
        return None
    inv_id = session.get("inv_id")
    if not inv_id:
        return _refus("no_session")
    try:
        invitation = invitations.lire(inv_id)
    except invitations.LectureIndisponible:
        return _indisponible()
    if invitation is None:
        return _refus("not_found")
    attendu = _TYPE_REQUIS.get(request.endpoint, "")
    if attendu is not None and invitation.get("type") != attendu:
        return _refus("type_mismatch")
    if request.endpoint in _ENDPOINTS_FINALISATION:
        if invitation.get("statut") in _STATUTS_TERMINAUX:
            return _refus("inactive")
    elif request.endpoint in _ENDPOINTS_RDV_ETAT:
        if (
            invitation.get("etat_rdv") in ("annule", "refuse")
            and invitation.get("statut") != "révoquée"
            and not invitations.est_expiree(invitation)
        ):
            pass
        elif not invitations.peut_televerser(invitation):
            return _refus("inactive")
    elif not invitations.peut_televerser(invitation):
        return _refus("inactive")
    g.invitation = invitation
    if not getattr(g, "_explicit_lang", False):
        inv_lang = normalize_lang(invitation.get("langue"))
        if inv_lang:
            g.lang = inv_lang
    return None


# ── Public pages ─────────────────────────────────────────────────────────


@portail_bp.get("/")
def racine():
    return redirect(url_for("portail.entree"))


@portail_bp.get("/entree")
def entree():
    # Resume an existing session only when ?i= is absent or matches that session;
    # a different ?i= belongs to another invitation and must not reuse the cookie.
    demande = (request.args.get("i") or "").strip()
    inv_id = session.get("inv_id")
    if inv_id and demande in ("", inv_id):
        try:
            invitation = invitations.lire(inv_id)
        except invitations.LectureIndisponible:
            invitation = None  # render the page normally; never clear
        if invitation is not None and invitation.get("type") in _PAGE_DU_TYPE:
            if invitations.peut_televerser(invitation):
                return redirect(url_for(_PAGE_DU_TYPE[invitation["type"]]))
            # Confirmation only for genuinely submitted invitations (not expired ones).
            if invitation.get("statut") == "soumise":
                return redirect(url_for("portail.confirmation"))
    return render_template(
        "entree.html",
        invitation_id=demande,
        portail_rdv_actif=_rdv_actif(),
    )


@portail_bp.get("/sante")
def sante():
    return jsonify({"statut": "ok"})


def _session_refusee(reason: str):
    log_portail_event("session_refusee", "refused", reason=reason)
    return jsonify({
        "erreur": tr("err_invalid_or_expired", getattr(g, "lang", "fr"))
    }), 403


@portail_bp.post("/session")
@limiter.limit("10 per minute")
def creer_session():
    donnees = request.get_json(silent=True) or {}
    token = donnees.get("token") or ""
    inv_id = (donnees.get("i") or "").strip()
    if not token or not inv_id:
        return _session_refusee("missing_fields")

    try:
        from firebase_admin import auth as fb_auth

        # Authorization freshness comes from per-request invitation re-reads, not check_revoked.
        decoded = fb_auth.verify_id_token(token, clock_skew_seconds=10)
    except Exception:
        return _session_refusee("token_invalid")

    if decoded.get("portail") is not True:
        return _session_refusee("claim_missing")
    if decoded.get("email_verified") is not True:
        return _session_refusee("email_unverified")

    auth_time = decoded.get("auth_time")
    now_ts = datetime.now(timezone.utc).timestamp()
    if (
        isinstance(auth_time, bool)
        or not isinstance(auth_time, (int, float))
        or not math.isfinite(float(auth_time))
        or float(auth_time) <= 0
        or now_ts - float(auth_time) > _MAX_PORTAIL_TOKEN_AGE_SECONDS
        or float(auth_time) - now_ts > 60
    ):
        return _session_refusee("token_stale")

    try:
        invitation = invitations.lire(inv_id)
    except invitations.LectureIndisponible:
        # Single-use oobCode is already spent: answer 503 so client can retry.
        log_portail_event(
            "session_refusee", "failure", reason="lecture_indisponible",
        )
        return jsonify({
            "erreur": tr("err_unavailable", getattr(g, "lang", "fr"))
        }), 503
    if invitation is None or invitation.get("statut") not in invitations.STATUTS_SESSION:
        return _session_refusee("inactive")
    if invitations.est_expiree(invitation):
        return _session_refusee("expired")
    if invitation.get("email") != (decoded.get("email") or "").strip().lower():
        return _session_refusee("email_mismatch")

    session.clear()
    session.permanent = True
    session["inv_id"] = inv_id
    session["uid"] = decoded["uid"]
    session["email"] = invitation["email"]
    inv_lang = normalize_lang(invitation.get("langue")) or "fr"
    sess_lang = g.lang if getattr(g, "_explicit_lang", False) else inv_lang
    session["lang"] = sess_lang
    g.lang = sess_lang
    if invitation.get("type") == "documents":
        # Stamp batch ID here before concurrent /api/televersement requests race.
        session["batch"] = stockage.horodatage_utc_compact()
    log_portail_event("session_creee", invitation_id=inv_id)

    if (
        invitation.get("type") == "rdv"
        and invitation.get("etat_rdv") == "en_attente_courriel"
    ):
        try:
            taches.signaler("rdv_retenir", inv_id)
        except Exception:
            logger.exception("portal enqueue 'rdv_retenir' failed")
            log_portail_event(
                "tache_enfilage_echec", "failure",
                invitation_id=inv_id, evenement="rdv_retenir",
            )
    elif invitation.get("statut") == "envoyée":
        try:
            taches.signaler("ouverte", inv_id)
        except Exception:
            logger.exception("portal enqueue 'ouverte' failed")
            log_portail_event(
                "tache_enfilage_echec", "failure",
                invitation_id=inv_id, evenement="ouverte",
            )
    suivant = _PAGE_DU_TYPE.get(invitation.get("type"))
    if suivant is None:
        return _session_refusee("type_inconnu")
    return jsonify({"ok": True, "suivant": url_for(suivant)})


@portail_bp.post("/api/renvoi")
@limiter.limit("5 per hour")
def api_renvoi():
    donnees = request.get_json(silent=True) or {}
    email = normalize_email(donnees.get("courriel") or "")
    inv_id = (donnees.get("i") or "").strip()

    cible = None
    try:
        if email and inv_id:
            inv = invitations.lire(inv_id)
            if inv and inv.get("email") == email and invitations.peut_relancer(inv):
                cible = inv
        # Fall through so a stale/inactive ?i= never masks another live invite for the same email.
        if cible is None and email:
            candidates = [
                i for i in invitations.chercher_par_email(email)
                if invitations.peut_relancer(i) and i.get("created_at")
            ]
            if candidates:
                cible = max(candidates, key=lambda i: i["created_at"])
    except invitations.LectureIndisponible:
        logger.warning("portal renvoi lookup unavailable")
        cible = None

    if cible is not None:
        try:
            taches.signaler("renvoi", cible["id"])
        except Exception:
            logger.exception("portal enqueue 'renvoi' failed")
            log_portail_event(
                "tache_enfilage_echec", "failure",
                invitation_id=cible["id"], evenement="renvoi",
            )

    # Constant response regardless of outcome (anti-enumeration).
    return jsonify({
        "message": tr("renvoi_constant_reply", getattr(g, "lang", "fr"))
    })


def _purger_lot() -> None:
    """Clear finished batch counters and immediately mint the next batch ID."""
    for cle in ("batch", "seq", "files_count", "total_bytes"):
        session.pop(cle, None)
    session["batch"] = stockage.horodatage_utc_compact()


def _deja_transmis(invitation: dict) -> tuple[int, int]:
    """Return ``(files, bytes)`` already recorded in ``soumissions[]`` (best-effort quota)."""
    fichiers = octets = 0
    for s in invitation.get("soumissions") or []:
        try:
            fichiers += int(s.get("files_count") or 0)
            octets += int(s.get("total_bytes") or 0)
        except (TypeError, ValueError):
            continue
    return fichiers, octets


@portail_bp.get("/documents")
def page_documents():
    invitation = g.invitation
    passes_f, _passes_o = _deja_transmis(invitation)
    files_count = session.get("files_count", 0) + passes_f
    quota_files = int(invitation.get("quota_files") or PORTAIL_MAX_FILES)
    return render_template(
        "documents.html",
        invitation=invitation,
        max_file_mb=PORTAIL_MAX_FILE_MB,
        chunk_mib=CHUNK_MIB,
        fichiers_restants=max(quota_files - files_count, 0),
    )


def _content_type_propre(valeur) -> str:
    ct = "".join(c for c in str(valeur or "") if 32 <= ord(c) < 127)[:100]
    return ct or "application/octet-stream"


@portail_bp.post("/api/televersement")
def api_televersement():
    invitation = g.invitation
    donnees = request.get_json(silent=True) or {}
    nom = str(donnees.get("name") or "")
    content_type = _content_type_propre(donnees.get("content_type"))
    try:
        size = int(donnees.get("size"))
    except (TypeError, ValueError):
        size = -1

    ext = nom.rsplit(".", 1)[-1].lower() if "." in nom else ""
    if not nom or ext not in PORTAIL_EXTENSIONS:
        log_portail_event(
            "televersement_rejete", "refused",
            invitation_id=invitation["id"], reason="extension",
        )
        return jsonify({"erreur": tr("upload_bad_ext", g.lang)}), 422
    if size <= 0 or size > PORTAIL_MAX_FILE_MB * _MIB:
        log_portail_event(
            "televersement_rejete", "refused",
            invitation_id=invitation["id"], reason="taille",
        )
        return jsonify({
            "erreur": tr("upload_bad_size", g.lang, max_mb=PORTAIL_MAX_FILE_MB)
        }), 422

    # Combine session counters with prior soumissions without persisting the sum back into session.
    quota_files = int(invitation.get("quota_files") or PORTAIL_MAX_FILES)
    quota_octets = int(invitation.get("quota_mb") or PORTAIL_MAX_TOTAL_MB) * _MIB
    passes_f, passes_o = _deja_transmis(invitation)
    session_files = session.get("files_count", 0)
    session_bytes = session.get("total_bytes", 0)
    files_count = session_files + passes_f
    total_bytes = session_bytes + passes_o
    if files_count >= quota_files:
        log_portail_event(
            "televersement_rejete", "refused",
            invitation_id=invitation["id"], reason="quota_files",
        )
        return jsonify({"erreur": tr("upload_quota_files", g.lang)}), 422
    if total_bytes + size > quota_octets:
        log_portail_event(
            "televersement_rejete", "refused",
            invitation_id=invitation["id"], reason="quota_volume",
        )
        return jsonify({"erreur": tr("upload_quota_volume", g.lang)}), 422

    batch = session.get("batch")
    if not batch:
        batch = stockage.horodatage_utc_compact()
        session["batch"] = batch
    seq = int(session.get("seq", 0)) + 1
    session["seq"] = seq

    objet = (
        f"submissions/{invitation['id']}/{batch}/files/"
        f"{seq:03d}_{stockage.assainir_nom(nom)}"
    )
    try:
        url = stockage.ouvrir_session_reprenable(objet, content_type, size)
    except Exception:
        logger.exception("portal resumable-session open failed")
        return jsonify({"erreur": tr("upload_open_error", g.lang)}), 503

    session["files_count"] = session_files + 1
    session["total_bytes"] = session_bytes + size
    log_portail_event(
        "televersement_ouvert",
        invitation_id=invitation["id"], batch=batch, taille=size,
    )
    return jsonify({"url": url, "objet": objet})


@portail_bp.post("/api/finaliser")
def api_finaliser():
    invitation = g.invitation
    inv_id = invitation["id"]
    batch = session.get("batch")
    if not batch:
        return jsonify({"erreur": tr("final_no_batch", g.lang)}), 400

    donnees = request.get_json(silent=True) or {}
    fichiers = donnees.get("files")
    if not isinstance(fichiers, list) or not fichiers:
        return jsonify({"erreur": tr("final_no_files", g.lang)}), 400

    prefixe = f"submissions/{inv_id}/{batch}/files/"
    propres = []
    for f in fichiers:
        if not isinstance(f, dict):
            return jsonify({"erreur": tr("final_invalid_req", g.lang)}), 400
        objet = str(f.get("objet") or "")
        # Reject object paths outside the session's active batch prefix.
        if not objet.startswith(prefixe):
            return jsonify({"erreur": tr("final_invalid_req", g.lang)}), 400
        try:
            size = max(int(f.get("size") or 0), 0)
        except (TypeError, ValueError):
            return jsonify({"erreur": tr("final_invalid_req", g.lang)}), 400
        propres.append({
            "objet": objet,
            "name": str(f.get("name") or "")[:500],
            "size": size,
            "content_type": _content_type_propre(f.get("content_type")),
        })

    envelope = {
        "type": "documents",
        "invitation_id": inv_id,
        "batch": batch,
        "dossier_id": invitation.get("dossier_id"),
        "submitted_at": datetime.now(timezone.utc).isoformat(),
        "client": {"email": session.get("email"), "uid": session.get("uid")},
        "http": {
            "ip": _client_ip() or "",
            "user_agent": (request.user_agent.string or "")[:300],
        },
        "files": propres,
    }
    try:
        stockage.ecrire_enveloppe(inv_id, batch, envelope)
    except PreconditionFailed:
        # Envelope already exists (retry after lost response): purge batch state and succeed.
        _purger_lot()
        log_portail_event(
            "soumission_finalisee", "refused",
            invitation_id=inv_id, batch=batch, reason="deja_soumise",
        )
        return jsonify({
            "ok": True, "suivant": url_for("portail.confirmation")
        }), 200
    except Exception:
        logger.exception("portal envelope write failed")
        return jsonify({"erreur": tr("final_submit_error", g.lang)}), 503

    # Envelope written: enqueue failure is non-fatal (reconciliation cron replays it).
    try:
        taches.signaler("soumise", inv_id, batch=batch)
    except Exception:
        logger.exception("portal enqueue 'soumise' failed")
        log_portail_event(
            "tache_enfilage_echec", "failure",
            invitation_id=inv_id, batch=batch, evenement="soumise",
        )

    _purger_lot()
    log_portail_event(
        "soumission_finalisee",
        invitation_id=inv_id, batch=batch, files_count=len(propres),
    )
    return jsonify({"ok": True, "suivant": url_for("portail.confirmation")})


@portail_bp.get("/confirmation")
def confirmation():
    return render_template("confirmation.html", invitation=g.invitation)


def _texte(brut, maxi: int) -> str:
    if brut is None:
        return ""
    return str(brut).strip()[:maxi]


def _nettoyer_etape(charge: dict) -> dict:
    """Allowlist and bound intake draft fields before storing in session cookie."""
    propre: dict = {}
    for cle in _CHAMPS_INTAKE:
        if cle in charge:
            propre[cle] = _texte(
                charge.get(cle),
                INTAKE_CHAMP_MAX_PAR_NOM.get(cle, INTAKE_CHAMP_MAX),
            )
    if "nature" in propre and propre["nature"] not in ("physique", "morale"):
        propre["nature"] = "physique"
    if "langue" in propre and propre["langue"] not in ("fr", "en"):
        propre["langue"] = "fr"
    if "parties_adverses" in charge:
        lignes = charge.get("parties_adverses")
        propre["parties_adverses"] = [
            {
                "nom": _texte(ligne.get("nom"), INTAKE_NOM_MAX),
                "precision": _texte(
                    ligne.get("precision"), INTAKE_PRECISION_MAX
                ),
            }
            for ligne in (lignes if isinstance(lignes, list) else [])
            if isinstance(ligne, dict) and _texte(ligne.get("nom"), 1)
        ][:INTAKE_MAX_ADVERSES]
    if "consentement" in charge:
        propre["consentement"] = charge.get("consentement") is True
    return propre


# Refuse invalid occupation/poste/employeur inputs matching security.TAG_RE instead of truncating/stripping.
_BALISE_RE = re.compile(r"<[^<>]*>")
_LIBRES_REFUSES = {
    "poste": "Poste ou profession",
    "employeur": occupations.ORGANIZATION_LABEL_DEFAULT,
}
_LIBRES_REFUSES_EN = {
    "poste": "Job title or profession",
    "employeur": occupations.ORGANIZATION_LABEL_DEFAULT_EN,
}


def _refus_charge(charge: dict, lang: str = "fr") -> str:
    """Localized refusal message, or ``''`` when the payload is valid."""
    l = "en" if lang == "en" else "fr"
    if "occupation" in charge:
        valeur = charge.get("occupation")
        if not isinstance(valeur, str) or (
            valeur.strip() and valeur.strip() not in occupations.OCCUPATIONS
        ):
            return tr("intake_err_occ_unknown", l)
    libelles = _LIBRES_REFUSES_EN if l == "en" else _LIBRES_REFUSES
    for cle, libelle in libelles.items():
        if cle not in charge:
            continue
        valeur = charge.get(cle)
        if not isinstance(valeur, str):
            return tr("intake_err_field_invalid", l, label=libelle)
        maxi = INTAKE_CHAMP_MAX_PAR_NOM.get(cle, INTAKE_CHAMP_MAX)
        if len(valeur.strip()) > maxi:
            return tr("intake_err_field_max", l, label=libelle, max=maxi)
        if _BALISE_RE.search(valeur):
            return tr("intake_err_field_chevrons", l, label=libelle)
    return ""


def _donnees_pertinentes(brouillon: dict) -> dict:
    """Clear hidden fields (occupation for organizations, employeur when inapplicable)."""
    propre = dict(brouillon)
    if (propre.get("nature") or "physique") == "morale":
        for cle in ("occupation", "poste", "employeur"):
            propre[cle] = ""
    elif propre.get("occupation") in occupations.WITHOUT_EMPLOYER:
        propre["employeur"] = ""
    return propre


def _brouillon_trop_gros(brouillon: dict) -> bool:
    """Guard against silent browser cookie eviction (> ~4 KiB)."""
    taille = len(json.dumps(brouillon, ensure_ascii=False).encode("utf-8"))
    return taille > INTAKE_BROUILLON_MAX


def _brouillon() -> dict:
    courant = session.get("intake")
    return dict(courant) if isinstance(courant, dict) else {}


def _valider_final(brouillon: dict, lang: str = "fr") -> list[str]:
    l = "en" if lang == "en" else "fr"
    erreurs: list[str] = []
    nature = brouillon.get("nature") or "physique"
    if nature == "morale":
        if not brouillon.get("denomination"):
            erreurs.append(tr("intake_err_org_required", l))
    else:
        if not brouillon.get("nom"):
            erreurs.append(tr("intake_err_last_name_required", l))
        if brouillon.get("occupation") not in occupations.OCCUPATIONS:
            erreurs.append(tr("intake_err_occupation_required", l))
    if not brouillon.get("telephone"):
        erreurs.append(tr("intake_err_phone_required", l))
    naissance = (brouillon.get("date_naissance") or "").strip()
    if nature != "morale" and naissance and not _date_valide(naissance):
        erreurs.append(tr("intake_err_dob_invalid", l))
    if brouillon.get("consentement") is not True:
        erreurs.append(tr("intake_err_consent_required", l))
    return erreurs


@portail_bp.get("/ouverture")
def page_ouverture():
    invitation = g.invitation
    brouillon = _brouillon()
    if not brouillon:
        prefill = invitation.get("prefill")
        if isinstance(prefill, dict):
            brouillon = _depuis_prefill(prefill)
    brouillon_affichage = dict(brouillon)
    if "langue" not in brouillon_affichage:
        brouillon_affichage["langue"] = normalize_lang(invitation.get("langue")) or g.lang
    # Email is fixed from the invitation document, never editable client-side.
    brouillon_affichage["courriel"] = invitation.get("email", "")
    occ_labels = occupations.occupation_labels_for(g.lang)
    org_labels, org_label_default = occupations.organization_labels_for(g.lang)
    return render_template(
        "ouverture.html",
        invitation=invitation,
        brouillon=brouillon_affichage,
        max_adverses=INTAKE_MAX_ADVERSES,
        nom_max=INTAKE_NOM_MAX,
        precision_max=INTAKE_PRECISION_MAX,
        champ_max=INTAKE_CHAMP_MAX,
        aujourdhui=datetime.now(timezone.utc).date().isoformat(),
        deja_soumis=bool(invitation.get("soumissions")),
        occupation_labels=occ_labels,
        organization_labels=org_labels,
        organization_label_default=org_label_default,
        sans_employeur=sorted(occupations.WITHOUT_EMPLOYER),
        employeur_max=INTAKE_CHAMP_MAX_PAR_NOM["employeur"],
    )


@portail_bp.post("/api/intake/etape")
def api_intake_etape():
    charge = request.get_json(silent=True) or {}
    refus = _refus_charge(charge, lang=g.lang)
    if refus:
        return jsonify({"erreur": refus}), 422
    fusionne = {**_brouillon(), **_nettoyer_etape(charge)}
    fusionne.pop("courriel", None)
    if _brouillon_trop_gros(fusionne):
        return jsonify({
            "erreur": tr("intake_err_draft_too_large", g.lang)
        }), 422
    session["intake"] = fusionne
    log_portail_event(
        "intake_etape", invitation_id=g.invitation.get("id"),
        etape=_texte(charge.get("etape"), 2),
    )
    return jsonify({"ok": True})


@portail_bp.post("/api/intake/finaliser")
def api_intake_finaliser():
    invitation = g.invitation
    inv_id = invitation["id"]
    charge = request.get_json(silent=True) or {}
    refus = _refus_charge(charge, lang=g.lang)
    if refus:
        return jsonify({"erreur": refus}), 422
    brouillon = {**_brouillon(), **_nettoyer_etape(charge)}
    brouillon.pop("courriel", None)
    if _brouillon_trop_gros(brouillon):
        return jsonify({
            "erreur": tr("intake_err_draft_too_large", g.lang)
        }), 422

    erreurs = _valider_final(brouillon, lang=g.lang)
    if erreurs:
        return jsonify({"erreur": " ".join(erreurs)}), 422
    brouillon = _donnees_pertinentes(brouillon)

    batch = stockage.horodatage_utc_compact()
    adverses = brouillon.get("parties_adverses") or []
    envelope = {
        "type": "intake",
        "invitation_id": inv_id,
        "batch": batch,
        "partie_id": invitation.get("partie_id"),
        "dossier_id": invitation.get("dossier_id"),
        "submitted_at": datetime.now(timezone.utc).isoformat(),
        "client": {"email": session.get("email"), "uid": session.get("uid")},
        "http": {
            "ip": _client_ip() or "",
            "user_agent": (request.user_agent.string or "")[:300],
        },
        "donnees": {
            cle: brouillon.get(cle, "")
            for cle in _CHAMPS_INTAKE if cle != "parties_adverses"
        } | {"courriel": invitation.get("email", "")},
        "parties_adverses": adverses,
        "consentement": {
            "accepte": True,
            "horodatage": datetime.now(timezone.utc).isoformat(),
            "version_texte": INTAKE_CONSENTEMENT_VERSION,
            "langue_texte": g.lang,
        },
        "pieces_identite": None,
    }
    try:
        stockage.ecrire_enveloppe(inv_id, batch, envelope)
    except PreconditionFailed:
        # Same-second retry after lost response: intake envelope already persisted.
        log_portail_event(
            "intake_soumis", "refused",
            invitation_id=inv_id, batch=batch, reason="deja_soumis",
        )
        return jsonify({
            "ok": True, "suivant": url_for("portail.confirmation")
        }), 200
    except Exception:
        logger.exception("portal intake envelope write failed")
        return jsonify({"erreur": tr("final_submit_error", g.lang)}), 503

    try:
        taches.signaler("soumise", inv_id, batch=batch)
    except Exception:
        logger.exception("portal enqueue 'soumise' (intake) failed")
        log_portail_event(
            "tache_enfilage_echec", "failure",
            invitation_id=inv_id, batch=batch, evenement="soumise",
        )

    session.pop("intake", None)
    log_portail_event(
        "intake_soumis", invitation_id=inv_id, batch=batch,
        adverses=len(adverses),
    )
    return jsonify({"ok": True, "suivant": url_for("portail.confirmation")})


def _firebase_page_config() -> dict:
    return {
        "siteKey": current_app.config.get("RECAPTCHA_ENTERPRISE_SITE_KEY", ""),
        "apiKey": current_app.config.get("FIREBASE_API_KEY", ""),
        "projectId": current_app.config.get("FIREBASE_PROJECT_ID", ""),
        "appId": current_app.config.get("FIREBASE_APP_ID", ""),
    }


@portail_bp.get("/rdv")
def page_rdv_public():
    actif = _rdv_actif()
    if not actif:
        return render_template(
            "rdv_public.html",
            actif=False,
            types_publics=[],
            a_des_creneaux=False,
            page_data={},
        )
    dispo = disponibilites.lire_disponibilites()
    types_pub = disponibilites.types_publics(dispo, lang=g.lang)
    durees = sorted({int(t["duree_minutes"]) for t in types_pub})
    jours_par_duree = {
        str(d): disponibilites.formater_creneaux_par_jour(dispo, d, lang=g.lang)
        for d in durees
    }
    a_des_creneaux = any(bool(v) for v in jours_par_duree.values())
    page_data = {
        **_firebase_page_config(),
        "types": types_pub,
        "joursParDuree": jours_par_duree,
    }
    return render_template(
        "rdv_public.html",
        actif=True,
        types_publics=types_pub,
        a_des_creneaux=a_des_creneaux,
        page_data=page_data,
    )


@portail_bp.post("/api/rdv/demander")
@limiter.limit("5 per 15 minutes")
def api_rdv_demander():
    if not _rdv_actif():
        return jsonify({"erreur": tr("rdv_disabled", g.lang)}), 503
    dispo = disponibilites.lire_disponibilites()
    if dispo is None:
        return jsonify({"erreur": tr("rdv_err_dispo_unavailable", g.lang)}), 503

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        payload = {}
    propre, erreur = rdv_validation.valider_demande_rdv_publique(
        payload, dispo, lang=g.lang
    )
    if erreur or propre is None:
        return jsonify({"erreur": erreur or tr("final_invalid_req", g.lang)}), 422

    req_id = uuid.uuid4().hex
    envelope = {
        **propre,
        "request_id": req_id,
        "submitted_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        stockage.ecrire_objet_json(
            f"submissions/_rdv_demande_{req_id}.json", envelope
        )
    except Exception:
        logger.exception("portal rdv demand quarantine write failed")
        return jsonify({"erreur": tr("err_unavailable", g.lang)}), 503

    try:
        taches.signaler("rdv_demande", req_id, batch=req_id)
    except Exception:
        logger.exception("portal enqueue 'rdv_demande' failed")
        log_portail_event(
            "tache_enfilage_echec", "failure",
            invitation_id=req_id, batch=req_id, evenement="rdv_demande",
        )
        return jsonify({"erreur": tr("err_unavailable", g.lang)}), 503

    log_portail_event("demande_rdv_recue", invitation_id=req_id)
    return jsonify({"ok": True}), 202


@portail_bp.get("/rendez-vous")
def page_rendez_vous():
    if not _rdv_actif():
        return render_template(
            "erreur.html",
            message=tr("rdv_disabled", g.lang),
        ), 503
    invitation = g.invitation
    etat = invitation.get("etat_rdv") or ""
    duree = int(invitation.get("duree_minutes") or 30)
    slot_dt = rdv_validation._parse_utc(invitation.get("slot_debut_utc"))
    slot_debut_iso = slot_dt.strftime("%Y-%m-%dT%H:%M:%SZ") if slot_dt else ""
    slot_label = (
        disponibilites.formater_jour_heure_mtl(slot_dt, lang=g.lang)
        if slot_dt else ""
    )
    dispo = (
        disponibilites.lire_disponibilites()
        if etat in ("a_choisir", "creneau_pris", "a_confirmer", "confirme")
        or invitation.get("type_rdv_cle")
        else None
    )
    jours: list[dict] = []
    if etat in ("a_choisir", "creneau_pris", "a_confirmer", "confirme"):
        jours = disponibilites.formater_creneaux_par_jour(
            dispo, duree, lang=g.lang
        )
    rdv_display_label = invitation.get("display_label") or ""
    type_cle = str(invitation.get("type_rdv_cle") or "").strip()
    if type_cle and isinstance(dispo, dict):
        for item in dispo.get("types_rdv") or ():
            if isinstance(item, dict) and str(item.get("cle") or "").strip() == type_cle:
                rdv_display_label = (
                    str(item.get("libelle_en") or item.get("libelle") or "").strip()
                    if g.lang == "en"
                    else str(item.get("libelle") or "").strip()
                ) or rdv_display_label
                break
    report_echec_msg = translate_rdv_notice(
        invitation.get("dernier_report_echec"), g.lang
    )
    modifiable = (
        rdv_validation.est_modifiable_avant_preavis(invitation)
        if etat in ("a_confirmer", "confirme")
        else False
    )
    preavis_h = int(invitation.get("preavis_modification_heures") or 24)
    page_data = {
        **_firebase_page_config(),
        "etat": etat,
        "jours": jours,
        "slotDebutUtc": slot_debut_iso,
    }
    return render_template(
        "rendez_vous.html",
        invitation=invitation,
        rdv_display_label=rdv_display_label,
        report_echec_msg=report_echec_msg,
        jours=jours,
        slot_label=slot_label,
        slot_label_fr=slot_label,
        modifiable=modifiable,
        preavis_h=preavis_h,
        page_data=page_data,
    )


@portail_bp.get("/api/rdv/etat")
def api_rdv_etat():
    invitation = g.invitation
    slot_dt = rdv_validation._parse_utc(invitation.get("slot_debut_utc"))
    return jsonify({
        "etat_rdv": invitation.get("etat_rdv") or "",
        "slot_debut_utc": slot_dt.strftime("%Y-%m-%dT%H:%M:%SZ") if slot_dt else "",
        "dernier_report_echec": translate_rdv_notice(
            invitation.get("dernier_report_echec"), g.lang
        ),
    })


@portail_bp.post("/api/rdv/retenir")
def api_rdv_retenir():
    if not _rdv_actif():
        return jsonify({"erreur": tr("rdv_disabled", g.lang)}), 503
    invitation = g.invitation
    inv_id = invitation["id"]
    if invitation.get("etat_rdv") != "en_attente_courriel":
        return jsonify({
            "ok": True, "etat_rdv": invitation.get("etat_rdv") or ""
        }), 200
    try:
        taches.signaler("rdv_retenir", inv_id)
    except Exception:
        logger.exception("portal enqueue 'rdv_retenir' failed")
        log_portail_event(
            "tache_enfilage_echec", "failure",
            invitation_id=inv_id, evenement="rdv_retenir",
        )
        return jsonify({"erreur": tr("err_unavailable", g.lang)}), 503
    return jsonify({"ok": True}), 202


@portail_bp.post("/api/rdv/reserver")
def api_rdv_reserver():
    if not _rdv_actif():
        return jsonify({"erreur": tr("rdv_disabled", g.lang)}), 503
    invitation = g.invitation
    inv_id = invitation["id"]
    if invitation.get("etat_rdv") not in ("a_choisir", "creneau_pris"):
        return jsonify({"erreur": tr("rdv_err_already_booked", g.lang)}), 409
    dispo = disponibilites.lire_disponibilites()
    if dispo is None:
        return jsonify({"erreur": tr("rdv_err_dispo_unavailable", g.lang)}), 503
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        payload = {}
    propre, erreur = rdv_validation.valider_reservation_rdv(
        payload, invitation, dispo, lang=g.lang
    )
    if erreur or propre is None:
        return jsonify({"erreur": erreur or tr("final_invalid_req", g.lang)}), 422

    batch = f"{stockage.horodatage_utc_compact()}_{uuid.uuid4().hex[:8]}"
    envelope = {
        **propre,
        "invitation_id": inv_id,
        "batch": batch,
        "submitted_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        stockage.ecrire_objet_json(
            f"submissions/{inv_id}/rdv_{batch}.json", envelope
        )
    except Exception:
        logger.exception("portal rdv reservation write failed")
        return jsonify({"erreur": tr("err_unavailable", g.lang)}), 503
    try:
        taches.signaler("rdv_reserver", inv_id, batch=batch)
    except Exception:
        logger.exception("portal enqueue 'rdv_reserver' failed")
        log_portail_event(
            "tache_enfilage_echec", "failure",
            invitation_id=inv_id, batch=batch, evenement="rdv_reserver",
        )
        return jsonify({"erreur": tr("err_unavailable", g.lang)}), 503
    return jsonify({"ok": True}), 202


@portail_bp.post("/api/rdv/reporter")
def api_rdv_reporter():
    if not _rdv_actif():
        return jsonify({"erreur": tr("rdv_disabled", g.lang)}), 503
    invitation = g.invitation
    inv_id = invitation["id"]
    if invitation.get("etat_rdv") not in ("a_confirmer", "confirme"):
        return jsonify({"erreur": tr("rdv_err_cannot_reschedule", g.lang)}), 409
    if not rdv_validation.est_modifiable_avant_preavis(invitation):
        return jsonify({"erreur": tr("rdv_err_reschedule_cutoff", g.lang)}), 422
    dispo = disponibilites.lire_disponibilites()
    if dispo is None:
        return jsonify({"erreur": tr("rdv_err_dispo_unavailable", g.lang)}), 503
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        payload = {}
    propre, erreur = rdv_validation.valider_reservation_rdv(
        payload, invitation, dispo, lang=g.lang
    )
    if erreur or propre is None:
        return jsonify({"erreur": erreur or tr("final_invalid_req", g.lang)}), 422
    ancien_dt = rdv_validation._parse_utc(invitation.get("slot_debut_utc"))
    if ancien_dt and propre["slot_debut_utc"] == ancien_dt.strftime("%Y-%m-%dT%H:%M:%SZ"):
        return jsonify({"erreur": tr("rdv_err_same_slot", g.lang)}), 422

    batch = f"{stockage.horodatage_utc_compact()}_{uuid.uuid4().hex[:8]}"
    envelope = {
        **propre,
        "invitation_id": inv_id,
        "batch": batch,
        "submitted_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        stockage.ecrire_objet_json(
            f"submissions/{inv_id}/rdv_{batch}.json", envelope
        )
    except Exception:
        logger.exception("portal rdv reschedule write failed")
        return jsonify({"erreur": tr("err_unavailable", g.lang)}), 503
    try:
        taches.signaler("rdv_reporter", inv_id, batch=batch)
    except Exception:
        logger.exception("portal enqueue 'rdv_reporter' failed")
        log_portail_event(
            "tache_enfilage_echec", "failure",
            invitation_id=inv_id, batch=batch, evenement="rdv_reporter",
        )
        return jsonify({"erreur": tr("err_unavailable", g.lang)}), 503
    return jsonify({"ok": True}), 202


@portail_bp.post("/api/rdv/annuler")
def api_rdv_annuler():
    if not _rdv_actif():
        return jsonify({"erreur": tr("rdv_disabled", g.lang)}), 503
    invitation = g.invitation
    inv_id = invitation["id"]
    if invitation.get("etat_rdv") not in ("a_confirmer", "confirme"):
        return jsonify({"erreur": tr("rdv_err_cannot_cancel", g.lang)}), 409
    if not rdv_validation.est_modifiable_avant_preavis(invitation):
        return jsonify({"erreur": tr("rdv_err_cancel_cutoff", g.lang)}), 422

    batch = f"{stockage.horodatage_utc_compact()}_{uuid.uuid4().hex[:8]}"
    try:
        taches.signaler("rdv_annuler", inv_id, batch=batch)
    except Exception:
        logger.exception("portal enqueue 'rdv_annuler' failed")
        log_portail_event(
            "tache_enfilage_echec", "failure",
            invitation_id=inv_id, batch=batch, evenement="rdv_annuler",
        )
        return jsonify({"erreur": tr("err_unavailable", g.lang)}), 503
    return jsonify({"ok": True}), 202
