"""Portal blueprint routes (spec L1 §6-7).

Every non-exempt route passes the per-request guard: session present AND the
invitation document re-read from the « portail » database — statut active,
non-expired, type matching. That re-read is what makes revocation instant
without any Firebase token machinery (§6.5).

Error messages are GENERIC on purpose (« Invitation invalide ou expirée »)
— never the precise cause (anti-enumeration, §6.3).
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
# Réponse CONSTANTE de /api/renvoi — identique que l'invitation existe ou non,
# soit active, ou ait épuisé son plafond de renvois (§6.3 anti-énumération).
# Elle porte le canal de secours (D-5) précisément parce qu'elle ne peut PAS
# dire au client que son plafond est atteint : sans cela, il attendrait un
# courriel qui n'arrivera jamais.
_REPONSE_RENVOI = tr("renvoi_constant_reply", "fr")

# Endpoints reachable WITHOUT a session (spec §6.5). Everything else goes
# through the guard below.
_EXEMPT_ENDPOINTS = {
    "portail.racine",
    "portail.entree",
    "portail.creer_session",
    "portail.api_renvoi",
    "portail.sante",
    "portail.page_rdv_public",
    "portail.api_rdv_demander",
}


# ── Per-request guard (§6.5) ─────────────────────────────────────────────


# Statuts d'où l'on ne revient jamais — DÉFINIS DANS client/config.py, parce
# que le service principal en dépend aussi (``ajouter_soumission``). « traitée »
# en fait partie : ses fichiers de quarantaine sont purgés, donc une
# finalisation tardive écrirait dans un lot qui n'existe plus — et pire, elle
# rappellerait ``ajouter_soumission``, qui remet le statut à « soumise », un
# état d'où le client peut de nouveau téléverser. Le lot resté en vol que la
# dérogation de _garde protégeait est couvert autrement : l'alerte
# ``lot_abandonne`` de la réconciliation le rend visible.
_STATUTS_TERMINAUX = STATUTS_FERMES


def _refus(reason: str):
    lang = getattr(g, "lang", "fr")
    log_portail_event(
        "session_refusee", "refused",
        invitation_id=session.get("inv_id"), reason=reason,
    )
    # Pop the IDENTITY keys rather than session.clear(): clearing also drops
    # flask-wtf's CSRF secret, so the client's next POST failed CSRF and
    # stacked a second, contradictory error (« Session invalide. Rechargez la
    # page. ») on top of the first. Popping these IS the logout — _garde still
    # denies at `if not inv_id`.
    for cle in ("inv_id", "uid", "email", "batch", "seq",
                "files_count", "total_bytes", "intake", "lang"):
        session.pop(cle, None)
    if request.path.startswith("/api/"):
        return jsonify({"erreur": tr("err_invalid_or_expired", lang)}), 401
    return redirect(url_for("portail.entree"))


def _indisponible():
    """A read failed — deny WITHOUT destroying the session (fail closed, but
    not destructively: the invitation is re-read on the next request)."""
    lang = getattr(g, "lang", "fr")
    msg = tr("err_unavailable", lang)
    log_portail_event(
        "session_refusee", "failure",
        invitation_id=session.get("inv_id"), reason="lecture_indisponible",
    )
    if request.path.startswith("/api/"):
        return jsonify({"erreur": msg}), 503
    return render_template("erreur.html", message=msg), 503


# Type d'invitation exigé PAR ENDPOINT. C'était une égalité globale
# (« type != documents » → refus), ce qui interdisait toute autre file. Une
# table plutôt qu'un test par vue : la porte reste au même endroit, donc une
# route ajoutée sans y figurer est refusée par défaut (fail closed) plutôt que
# d'être ouverte aux deux types par inadvertance.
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
    "portail.confirmation": None,        # les deux files y aboutissent
}

# Endpoints où le refus doit être fondé sur le STATUT seul, pas sur
# « peut_televerser » : le travail du client est déjà acquis quelque part
# (les octets dans GCS, ou le formulaire entièrement saisi) et le refuser
# l'orphelinerait — la réconciliation ignore les préfixes sans enveloppe, qui
# sont purgés à 90 jours sans que personne les voie.
_ENDPOINTS_FINALISATION = (
    "portail.confirmation",
    "portail.api_finaliser",
    "portail.api_intake_finaliser",
)
_ENDPOINTS_RDV_ETAT = (
    "portail.page_rendez_vous",
    "portail.api_rdv_etat",
)

# Page d'accueil de chaque file — après l'ouverture de session comme au retour
# sur /entree. Un type inconnu n'a PAS de page : on rend l'écran de connexion
# plutôt que d'inventer une destination.
_PAGE_DU_TYPE = {
    "documents": "portail.page_documents",
    "intake": "portail.page_ouverture",
    "rdv": "portail.page_rendez_vous",
}


def _rdv_actif() -> bool:
    return bool(current_app.config.get("PORTAIL_RDV_ACTIF", PORTAIL_RDV_ACTIF))

# Vocabulaire du formulaire d'ouverture. Volontairement en français et DISTINCT
# des noms de champs du modèle des contacts : le portail ne connaît pas
# ``models``, et la table de correspondance vit côté juriste (§5.3), là où le
# versement est décidé. « parties_adverses » est traité à part (liste).
_CHAMPS_INTAKE = (
    "nature", "prenom", "nom", "date_naissance", "denomination", "neq",
    "occupation", "poste", "employeur",
    "langue", "telephone", "telephone2",
    "adresse_rue", "adresse_app", "adresse_ville",
    "adresse_province", "adresse_code_postal", "adresse_pays",
    "parties_adverses", "consentement",
)


def _date_valide(texte: str) -> bool:
    """AAAA-MM-JJ, pas dans le futur.

    Contrôle LOCAL : le portail n'importe jamais ``models`` (son compte de
    service n'a délibérément pas les droits qu'une telle importation
    exigerait), donc il ne peut pas réutiliser ``partie._coerce_birth_date``.
    Les deux doivent rester d'accord sur la forme acceptée — c'est pourquoi
    l'assistant impose ``<input type="date">``, qui la produit nativement.
    """
    try:
        jour = date.fromisoformat(texte)
    except ValueError:
        return False
    return jour <= datetime.now(timezone.utc).date()

# prefill (instantané non sensible joint à l'invitation) → champs du
# formulaire. Le sens inverse — formulaire → contact — vit dans Réception.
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
    # « J'ai fermé le navigateur et je suis revenu » / a second click on the
    # email: the client may ALREADY hold a valid pa_portail cookie, in which
    # case sending them to a sign-in they cannot complete (the link is
    # single-use) is a pure dead end. Validate their OWN session here and let
    # them straight through. No new access: /documents re-reads the invitation
    # through _garde anyway, so revocation and expiry stay instant.
    demande = (request.args.get("i") or "").strip()
    inv_id = session.get("inv_id")
    # …but ONLY for its own invitation. Every invitation email points at
    # /entree?i={id} (the Firebase link AND the fallback URL), so a « ?i= »
    # naming a DIFFERENT invitation is the ordinary arrival of a SECOND client
    # on a shared browser — or of the same client's next invitation. Reusing
    # the cookie there would drop that visitor inside the previous holder's
    # session: their files would be written under the other invitation's
    # prefix and the accusé (names, sizes, SHA-512) mailed to the other
    # client. _garde proves the INVITATION is live, never that the VISITOR is
    # its invitee. Still no session.clear(): a foreign URL must not kill an
    # upload in progress — the successful POST /session clears it properly.
    if inv_id and demande in ("", inv_id):
        try:
            invitation = invitations.lire(inv_id)
        except invitations.LectureIndisponible:
            invitation = None  # render the page normally; never clear
        if invitation is not None and invitation.get("type") in _PAGE_DU_TYPE:
            if invitations.peut_televerser(invitation):
                return redirect(url_for(_PAGE_DU_TYPE[invitation["type"]]))
            # Only a lot that was really SUBMITTED may see the confirmation —
            # it states « Transmission reçue ». An EXPIRED invitation still
            # reads « envoyée »/« ouverte », so a statut-only test sent it
            # there: a false receipt, and a closed loop (/ → /entree →
            # /confirmation) with no way back to « Demander un nouveau lien »
            # — the one case where a new link IS the answer.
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


# ── Session (§6.4) ───────────────────────────────────────────────────────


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

        # NO check_revoked (spec §3): authorization freshness comes from the
        # invitation document, re-read on every request — not from Firebase
        # revocation machinery.
        decoded = fb_auth.verify_id_token(token, clock_skew_seconds=10)
    except Exception:
        return _session_refusee("token_invalid")

    if decoded.get("portail") is not True:
        return _session_refusee("claim_missing")
    if decoded.get("email_verified") is not True:
        return _session_refusee("email_unverified")

    # Replay guard: only tokens from a recent authentication may open a session.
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
        # The single-use oobCode is ALREADY spent by the time this POST lands,
        # so answering « Invitation invalide ou expirée » on a transient
        # Firestore blip would burn the client's link for good. 503 tells the
        # page to invite a retry instead.
        log_portail_event(
            "session_refusee", "failure", reason="lecture_indisponible",
        )
        return jsonify({
            "erreur": tr("err_unavailable", getattr(g, "lang", "fr"))
        }), 503
    # Distinct log reasons (internal diagnostics only — the CLIENT always sees
    # the same generic message, §6.3).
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
        # Le LOT est frappé ICI — l'unique requête de la session sans
        # concurrence — jamais au premier téléversement : la première vague
        # de /api/televersement part en PARALLÈLE avec le même témoin sans
        # lot, et chaque requête frappait alors le sien, à la seconde près.
        # À cheval sur un changement de seconde, les objets se répartissaient
        # sur DEUX lots et la finalisation refusait « Requête invalide. »
        # sans issue (2026-08-11 : deux lots réels coupés ainsi dans les
        # journaux — 18 h 12 et 19 h 26).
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
        # Type inconnu (jamais en pratique — creer_invitation le valide) : la
        # session existe, mais aucune page ne lui correspond. Mieux vaut le
        # refus générique qu'une redirection inventée.
        return _session_refusee("type_inconnu")
    return jsonify({"ok": True, "suivant": url_for(suivant)})


# ── Renvoi (§6.3 — anti-enumeration) ─────────────────────────────────────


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
        # FALL THROUGH (not elif): a stale/inactive « i » in the URL must not
        # swallow the request when the SAME address has another live
        # invitation — the client would otherwise be told a link was sent and
        # wait forever.
        if cible is None and email:
            candidates = [
                i for i in invitations.chercher_par_email(email)
                if invitations.peut_relancer(i) and i.get("created_at")
            ]
            if candidates:
                cible = max(candidates, key=lambda i: i["created_at"])
    except invitations.LectureIndisponible:
        # The byte-identical-response invariant must survive the very outage
        # it exists to survive: fall through to the constant reply below.
        logger.warning("portal renvoi lookup unavailable")
        cible = None

    if cible is not None:
        try:
            taches.signaler("renvoi", cible["id"])
        except Exception:
            # Renvoi is not reconstructible from the bucket (§7.4 note): an
            # enqueue failure just means no email — the client re-clicks.
            logger.exception("portal enqueue 'renvoi' failed")
            log_portail_event(
                "tache_enfilage_echec", "failure",
                invitation_id=cible["id"], evenement="renvoi",
            )

    # ALWAYS the identical response, valid or not — anti-enumeration.
    return jsonify({
        "message": tr("renvoi_constant_reply", getattr(g, "lang", "fr"))
    })


# ── Transmission (§7) ────────────────────────────────────────────────────


def _purger_lot() -> None:
    """Drop the in-flight batch's session state.

    Called on BOTH terminal outcomes of a finalisation — the write and the
    409 that means someone already wrote it. Leaving these behind on the 409
    wedges the client permanently (see api_finaliser).

    Un lot NEUF est refrappé aussitôt (D-2 : la session survit à la
    soumission) : le prochain lot doit exister AVANT sa première vague de
    téléversements parallèles, pour la même raison qu'à la création de
    session — l'ancienne valeur, elle, est bien partie, donc rien ne peut
    plus retomber dans le lot déjà manifesté.
    """
    for cle in ("batch", "seq", "files_count", "total_bytes"):
        session.pop(cle, None)
    session["batch"] = stockage.horodatage_utc_compact()


def _deja_transmis(invitation: dict) -> tuple[int, int]:
    """(files, bytes) already ACQUIRED by previous batches of this invitation.

    Since D-2 lets a client come back after submitting, the session counters
    alone would hand each re-entry a fresh full quota for the invitation's 14
    days. The durable record of past batches is ``soumissions[]``.

    NOT a watertight cap, and it must not be described as one (risque R-1
    assumé). ``soumissions[]`` is written by the MAIN service when the Cloud
    Task lands, so two windows stay open: bytes uploaded but never finalised
    are recorded nowhere durable, and between a finalisation and the task
    landing (seconds normally, but until the next reconciliation run — every
    15 minutes during office hours — whenever the queue is degraded and the
    cron is doing the rescuing) the consumed budget
    reads zero on both sides. ``creer_session`` clears the session counters,
    and nothing rate-limits re-opening a session with a retained Firebase
    refresh token. This bounds the honest client, not a determined one; the
    real ceilings are the per-file size check and the bucket lifecycle.
    """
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

    # Quota spans the WHOLE invitation, not just this session: since D-2 lets a
    # client come back after submitting, session-only counters would hand each
    # re-entry a fresh 50-file / 1 GiB budget. `session_*` stay session-scoped
    # (they are written back below); the durable part is added only for the
    # comparison — folding it into the stored value would re-add the past
    # batches on every subsequent upload.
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
        # Repli (sessions d'avant 2026-08-11) : le lot est normalement frappé
        # à la création de session — voir creer_session. Ce chemin-ci est
        # RACÉ sous téléversements parallèles (le JS les sérialise désormais,
        # mais la frappe amont reste la vraie garde).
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
        # The client only ever names objects of ITS OWN batch — anything
        # else is a forged payload.
        if not objet.startswith(prefixe):
            return jsonify({"erreur": tr("final_invalid_req", g.lang)}), 400
        try:
            size = max(int(f.get("size") or 0), 0)
        except (TypeError, ValueError):
            return jsonify({"erreur": tr("final_invalid_req", g.lang)}), 400
        propres.append({
            "objet": objet,
            # Nom d'origine INTÉGRAL (valeur probante, §4) — the sanitized
            # form lives in the object name only.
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
        # L'enveloppe EXISTE : ce lot est acquis. C'est le chemin de reprise du
        # scénario le plus banal — la réponse du premier POST s'est perdue sur
        # un lien mobile, le navigateur a affiché « Erreur réseau. Réessayez »
        # et réarmé le bouton, mais le Set-Cookie n'a jamais été appliqué. Il
        # faut donc purger les MÊMES clés que sur le succès : autrement
        # ``session["batch"]`` désigne encore un lot déjà manifesté, les
        # téléversements suivants y atterrissent sans jamais être hachés ni
        # listés (puis sont purgés au « traiter »), chaque envoi re-409 à
        # l'infini, et les compteurs restés en place comptent le lot deux fois
        # dans le quota. Du point de vue du client c'est un SUCCÈS — on le mène
        # à la confirmation plutôt que de lui montrer une erreur.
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

    # The envelope is written — the submission is ACQUIRED. An enqueue
    # failure must NOT fail the finalization (§7.4): the reconciliation cron
    # replays any envelope the queue lost.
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


# ── Formulaire d'ouverture « intake » (L3 §3-4) ──────────────────────────


def _texte(brut, maxi: int) -> str:
    """Coerce + trim + borne. La borne n'est pas cosmétique — voir
    INTAKE_BROUILLON_MAX dans client/config.py."""
    if brut is None:
        return ""
    return str(brut).strip()[:maxi]


def _nettoyer_etape(charge: dict) -> dict:
    """Retenir les seuls champs connus, chacun borné (liste blanche).

    Rien de ce que le client envoie n'atteint la session sans passer ici : le
    brouillon vit dans un témoin signé au plafond dur, donc un champ inattendu
    n'est pas seulement du bruit, c'est du budget.
    """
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


# Les champs de l'occupation (2026-11-05) sont un chemin d'écriture NEUF : ce
# que le service principal altérerait au versement — une troncature, une
# balise que ``security.sanitize`` retire, une occupation hors vocabulaire —
# est REFUSÉ ici, rien n'est écrit, et le client lit pourquoi. Les champs plus
# anciens gardent le bornage de _texte. Le portail n'importe pas ``security`` :
# le motif est recopié, et un test l'épingle à ``security.TAG_RE``.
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
    """Ce que l'enveloppe retient, selon la nature et l'occupation.

    L'assistant masque l'occupation d'une personne morale et l'employeur
    d'une occupation qui n'en a pas (``occupations.WITHOUT_EMPLOYER``) ; une
    valeur saisie avant la bascule resterait sinon au brouillon et serait
    proposée au versement comme une réponse du client. Le poste, lui, reste :
    la profession d'une personne retraitée la distingue d'un homonyme.
    """
    propre = dict(brouillon)
    if (propre.get("nature") or "physique") == "morale":
        for cle in ("occupation", "poste", "employeur"):
            propre[cle] = ""
    elif propre.get("occupation") in occupations.WITHOUT_EMPLOYER:
        propre["employeur"] = ""
    return propre


def _brouillon_trop_gros(brouillon: dict) -> bool:
    """La session du portail EST le témoin ``pa_portail``.

    Les navigateurs plafonnent un témoin à ~4096 octets et un dépassement est
    SILENCIEUX : le navigateur le jette, donc le client perd sa session en
    plein formulaire — alors que son lien à usage unique est déjà consommé, ce
    qui rend la perte irrécupérable. Mieux vaut refuser l'étape avec un
    message français que déborder sans bruit.
    """
    taille = len(json.dumps(brouillon, ensure_ascii=False).encode("utf-8"))
    return taille > INTAKE_BROUILLON_MAX


def _brouillon() -> dict:
    """Brouillon serveur : l'AUTORITÉ. Le miroir localStorage du navigateur
    n'est qu'un filet de récupération, jamais fusionné automatiquement."""
    courant = session.get("intake")
    return dict(courant) if isinstance(courant, dict) else {}


def _valider_final(brouillon: dict, lang: str = "fr") -> list[str]:
    """Contrôles que seule la soumission exige (§4.1)."""
    l = "en" if lang == "en" else "fr"
    erreurs: list[str] = []
    nature = brouillon.get("nature") or "physique"
    if nature == "morale":
        if not brouillon.get("denomination"):
            erreurs.append(tr("intake_err_org_required", l))
    else:
        if not brouillon.get("nom"):
            erreurs.append(tr("intake_err_last_name_required", l))
        # Exigée de l'avocat (art. 14 du Règlement sur la comptabilité et les
        # normes d'exercice professionnel des avocats). Une page chargée avant
        # l'ajout du champ ne l'affiche pas : d'où la consigne de recharger.
        if brouillon.get("occupation") not in occupations.OCCUPATIONS:
            erreurs.append(tr("intake_err_occupation_required", l))
    if not brouillon.get("telephone"):
        erreurs.append(tr("intake_err_phone_required", l))
    # Facultative — mais si elle est là, elle doit être exploitable : une date
    # illisible silencieusement écartée ferait croire au client qu'il l'a
    # fournie, et le juriste ne la verrait jamais.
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
        # Premier passage : partir de l'instantané non sensible que le juriste
        # a joint à l'invitation (déclencheur « mise à jour », §2).
        prefill = invitation.get("prefill")
        if isinstance(prefill, dict):
            brouillon = _depuis_prefill(prefill)
    brouillon_affichage = dict(brouillon)
    if "langue" not in brouillon_affichage:
        brouillon_affichage["langue"] = normalize_lang(invitation.get("langue")) or g.lang
    # Le courriel est celui de l'INVITATION, jamais un champ libre : il est la
    # cohérence d'identité entre le lien, la session et l'enveloppe.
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
        # Borne le sélecteur de date natif : on ne naît pas demain.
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
    fusionne.pop("courriel", None)      # jamais du client : il vient du doc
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
    # La dernière étape porte l'état complet : un client qui a rechargé la page
    # et repris son brouillon local doit pouvoir soumettre sans avoir rejoué
    # chaque étape côté serveur.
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

    # L'intake ne passe jamais par api_televersement, seul frappeur de batch :
    # il frappe le sien à la finalisation.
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
        # Emplacement RÉSERVÉ (§6) : aucune pièce d'identité n'est collectée.
        "pieces_identite": None,
    }
    try:
        stockage.ecrire_enveloppe(inv_id, batch, envelope)
    except PreconditionFailed:
        # Deux finalisations dans la même seconde (double clic, rejeu) : le
        # batch est horodaté à la seconde, donc la seconde écriture retombe sur
        # le même objet. Le formulaire EST transmis — c'est un succès.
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


# ── Rendez-vous (Lot 2) ──────────────────────────────────────────────────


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
