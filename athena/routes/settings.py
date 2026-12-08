"""« Paramètres » — profil du cabinet, affichage + sécurité du compte.

Le profil est un formulaire ordinaire : POST puis redirection, jamais htmx.
Ce n'est pas une préférence de style — htmx 2.0.4 n'échange QUE les réponses
2xx, donc un fragment d'erreur rendu en 4xx ne paraît jamais à l'écran, et
un formulaire de validation est par nature une surface de messages d'erreur.
La forme POST + redirection supprime le piège au lieu de le contourner : une
erreur se rend en re-rendant la page en **200**, un succès redirige.

La section « Sécurité » a son PROPRE URL, et pas un onglet du même document.
Deux raisons, deux modes de panne : cette page charge 139 Ko de SDK d'auth et
instancie un widget reCAPTCHA vivant, qu'une page ouverte pour corriger un
numéro de télécopieur n'a pas à porter ; et sur un document unique, un clic
sur « Enregistrer » au milieu d'un envoi de code détruirait le
`verificationId` en cours, brûlant un SMS payé et consommant le jeton
reCAPTCHA. Le fil entre les deux est un `<a href>` ordinaire.

Le blueprint est le SIEN, et il n'est JAMAIS ajouté à un `csrf.exempt` :
c'est un POST de navigateur. `/parametres` ne tombe sous aucun préfixe
exempté (`/_ah/`, `UPLOAD_PATHS`, `_is_template_upload_path`, les préfixes
exempts d'App Check) — contrairement à `/auth/`, ce qui est précisément
pourquoi la page de sécurité ne porte aucun attribut `hx-*`.

L'onglet « Affichage » suit la même forme (POST puis redirection, jamais
htmx), mais ce qu'il enregistre n'est PAS dans Firestore : c'est un témoin
par appareil (`utils/theme.py` dit pourquoi), le seul que l'application pose
hors de `session`, écrit par ce seul POST et jamais journalisé — un réglage
d'apparence d'un appareil n'a rien à faire dans un journal.
"""

import re

from flask import (
    Blueprint,
    Response,
    current_app,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from auth import login_required
from config import Config
from models.integrations import (
    changed_field_names as integrations_changed,
    generate_shared_calendar_token,
    get_integrations_state,
    get_shared_calendar_state,
    revoke_shared_calendar_token,
    unmapped_keywords,
    update_integrations,
)
from models.rendez_vous_reglages import (
    changed_field_names as rendez_vous_changed,
    get_rendez_vous_reglages_state,
    update_rendez_vous_reglages,
)
from models.settings import (
    changed_field_names,
    get_cabinet,
    update_cabinet,
)
from security import limiter, sanitize
from services import disponibilites
from utils import config_checks, graph_teams
from utils.deployment_inventory import gcloud_recipe, secret_by_id
from utils.integrations_defaults import (
    DEPLOY_ONLY_FIELDS,
    JOURS_BORNES,
    JOURS_FIELDS,
    KILL_SWITCHES,
    format_keywords,
    format_type_map,
    parse_keywords,
    parse_type_map,
)
from utils.rendez_vous_defaults import (
    DURATION_MAX,
    DURATION_MIN,
    MAX_MEETING_TYPES,
    NUMERIC_BOUNDS as RDV_NUMERIC_BOUNDS,
    NUMERIC_FIELDS as RDV_NUMERIC_FIELDS,
    WEEKDAYS as RDV_WEEKDAYS,
    WEEKDAY_LABELS as RDV_WEEKDAY_LABELS,
)
from utils.cabinet import display_phone
from utils.logging_setup import (
    log_auth_event,
    log_bookings_event,
    log_settings_event,
)
from utils.theme import (
    DESCRIPTIONS as THEME_DESCRIPTIONS,
    LABELS as THEME_LABELS,
    THEME_COOKIE,
    THEME_COOKIE_MAX_AGE,
    VALID_THEMES,
    parse_theme,
    theme_from,
)

settings_bp = Blueprint("settings", __name__, url_prefix="/parametres")

# Ce que le formulaire soumet, dans l'ordre où il l'affiche. Le formulaire
# poste TOUJOURS le bloc entier : c'est ce qui rend l'effacement d'un champ
# possible (une clé présente et vide efface) et ce qui rend inoffensif le
# complètement d'adresse de `apply_address_defaults`.
_FORM_FIELDS: tuple[str, ...] = (
    "nom",
    "organisation",
    "address_street",
    "address_unit",
    "address_city",
    "address_province",
    "address_postal_code",
    "address_country",
    "telephone",
    "telecopieur",
    "courriel",
    "gst_number",
    "qst_number",
    "overdue_interest_rate",
)


def _prefill(cab: dict) -> dict:
    """Le profil stocké, préparé pour le formulaire.

    Les téléphones sont stockés en E.164 et affichés en forme locale — la
    même que celle qu'imprime chaque document. `normalize_phone` accepte les
    deux, donc l'aller-retour du formulaire est sûr.
    """
    form = {key: cab.get(key, "") or "" for key in _FORM_FIELDS}
    form["telephone"] = display_phone(cab.get("telephone", "") or "")
    form["telecopieur"] = display_phone(cab.get("telecopieur", "") or "")
    return form


@settings_bp.route("/")
@login_required
def settings_index() -> str:
    return render_template(
        "settings/index.html",
        onglet="profil",
        form=_prefill(get_cabinet()),
        errors=[],
        enregistre=request.args.get("ok") == "1",
    )


@settings_bp.route("/cabinet", methods=["POST"])
@login_required
def cabinet_update():
    f = request.form
    data = {key: sanitize(f.get(key, ""), max_length=2000) for key in _FORM_FIELDS}

    before = get_cabinet()
    doc, errors = update_cabinet(data)
    if errors:
        log_settings_event("cabinet_refused", error_count=len(errors))
        # 200, pas 4xx : c'est un message destiné à être LU. On réaffiche ce
        # qui a été soumis plutôt que le stocké, sinon la correction se fait
        # à l'aveugle.
        return render_template(
            "settings/index.html",
            onglet="profil",
            form={**_prefill(before), **data},
            errors=errors,
            enregistre=False,
        )

    log_settings_event(
        "cabinet_updated",
        fields_changed=changed_field_names(before, doc or {}),
    )
    return redirect(url_for("settings.settings_index", ok="1"))


def _affichage_page(erreur: str = "", enregistre: bool = False) -> str:
    # Le choix courant vient du TÉMOIN, jamais de la valeur postée : une
    # valeur refusée ne doit ni s'afficher comme choisie ni teinter la page.
    # D'où aussi le nom `actuel`, et jamais `ui_theme` — une valeur passée à
    # render_template sous ce nom l'emporterait sur le processeur de contexte.
    return render_template(
        "settings/affichage.html",
        onglet="affichage",
        actuel=theme_from(request.cookies.get(THEME_COOKIE)),
        options=[
            (v, THEME_LABELS[v], THEME_DESCRIPTIONS[v]) for v in VALID_THEMES
        ],
        erreur=erreur,
        enregistre=enregistre,
    )


@settings_bp.route("/affichage")
@login_required
def affichage() -> str:
    """« Paramètres → Affichage » — le thème de cet appareil (`utils/theme.py`)."""
    return _affichage_page(enregistre=request.args.get("ok") == "1")


@settings_bp.route("/affichage/enregistrer", methods=["POST"])
@login_required
def affichage_update():
    # La chaîne EXACTE — jamais sanitize() ni strip() d'abord : une valeur
    # qu'il faudrait nettoyer est refusée, pas réparée.
    theme = parse_theme(request.form.get("theme"))
    if theme is None:
        choix = ", ".join(THEME_LABELS[v] for v in VALID_THEMES[:-1])
        return _affichage_page(
            erreur=(
                "Ce choix d'affichage est inconnu : choisissez "
                f"{choix} ou {THEME_LABELS[VALID_THEMES[-1]]}."
            )
        )

    resp = redirect(url_for("settings.affichage", ok="1"))
    # Hôte seul (aucun Domain) : le portail, sur un autre hôte, ne le reçoit
    # jamais. Secure TOUJOURS, jamais lu de la configuration ni de
    # request.is_secure (TLS se termine avant gunicorn) : la production est
    # HTTPS de bout en bout, et Chrome comme Firefox acceptent un témoin
    # Secure sur localhost en développement.
    resp.set_cookie(
        THEME_COOKIE,
        theme,
        max_age=THEME_COOKIE_MAX_AGE,
        path="/",
        secure=True,
        httponly=True,
        samesite="Lax",
    )
    return resp


# Les quatre valeurs fixées au déploiement, avec l'autre moitié de
# l'opération NOMMÉE. Le motif est écrit dans utils/integrations_defaults ; ce
# qui vit ici est sa formulation à l'écran, parce qu'une ligne en lecture
# seule qui ne dit pas POURQUOI se lit comme un oubli.
_DEPLOY_ONLY_FR: dict[str, tuple[str, str]] = {
    "graph_tenant_id": (
        "Identifiant de locataire Entra",
        "Le secret qui l'accompagne (`graph-client-secret`) vit dans Secret "
        "Manager et ne s'édite pas ici. Changer l'un sans l'autre casse "
        "l'authentification Entra (HTTP 401) et arrête d'un coup le courriel "
        "sortant, la synchro Bookings et le miroir Outlook.",
    ),
    "graph_client_id": (
        "Identifiant d'application Entra",
        "Même triplet que ci-dessus : les deux tiers ici, le tiers manquant "
        "dans Secret Manager.",
    ),
    "graph_sender_upn": (
        "Boîte expéditrice",
        "Cette boîte doit d'abord être PORTÉE côté Exchange (RBAC for "
        "Applications, PowerShell à certificat — `graph-client-secret` ne "
        "peut pas l'administrer), et le changement met de 30 min à 2 h à "
        "sortir du cache. La changer ici sans l'autre moitié donnerait un "
        "HTTP 403 sur chaque envoi.",
    ),
    "bookings_juriste_upn": (
        "Boîte interrogée (Bookings)",
        "Même portée Exchange que la boîte expéditrice. Une migration de "
        "boîte est de toute façon une opération Exchange.",
    ),
    "bookings_juriste_object_id": (
        "Identifiant objet Entra du juriste (Teams)",
        "GUID immuable de l'utilisateur dans Entra ID (`az ad user show`), "
        "requis par les API Teams et transcriptions de Microsoft Graph sans "
        "accorder la permission annuaire `User.Read.All`.",
    ),
    "courrier_graph_client_id": (
        "Identifiant d'application Entra (Courrier)",
        "Inscription dédiée au module Courrier (sans permission d'envoi "
        "Mail.Send). Le secret qui l'accompagne (`courrier-graph-client-secret`) "
        "vit dans Secret Manager.",
    ),
    "courrier_upn": (
        "Boîte du module Courrier",
        "Doit correspondre à la boîte couverte par la portée Exchange RBAC "
        "de l'application Courrier.",
    ),
    "courrier_onedrive_root": (
        "Dossier racine historique OneDrive (audit)",
        "Sous-dossier à la racine du OneDrive personnel utilisé pour "
        "l'audit historique; l'écriture directe est retirée.",
    ),
    "miroir_sharepoint_dossiers_drive_id": (
        "Bibliothèque SharePoint « Dossiers » (Drive ID)",
        "Identifiant Graph Drive (`Sites.Selected`) de la bibliothèque "
        "SharePoint en lecture seule recevant `Actifs/` et `Archives/`.",
    ),
    "miroir_sharepoint_bibliotheque_drive_id": (
        "Bibliothèque SharePoint « Bibliothèque » (Drive ID)",
        "Identifiant Graph Drive (`Sites.Selected`) de la bibliothèque "
        "SharePoint en lecture seule recevant `Gabarits/` et `Modèles/`.",
    ),
    "miroir_sharepoint_cabinet_drive_id": (
        "Bibliothèque SharePoint « Cabinet » (Drive ID)",
        "Identifiant Graph Drive (`Sites.Selected`) de la bibliothèque "
        "SharePoint en lecture seule recevant `Comptabilité/`.",
    ),
}


def _integrations_form(rec: dict) -> dict:
    """L'enregistrement préparé pour le formulaire (tuples et dict aplatis)."""
    form = dict(rec)
    form["bookings_subject_keywords"] = format_keywords(
        rec.get("bookings_subject_keywords") or ()
    )
    form["bookings_type_par_mot_cle"] = format_type_map(
        rec.get("bookings_type_par_mot_cle") or {}
    )
    return form


def _integrations_context(rec: dict, provenance: str, **over) -> dict:
    from models.hearing import VALID_HEARING_TYPES_EXTRAJUDICIAIRE
    token_hash, partage_cree_at, partage_prov = get_shared_calendar_state()
    ctx = {
        "onglet": "integrations",
        "form": _integrations_form(rec),
        "errors": [],
        "enregistre": False,
        "provenance": provenance,
        "lisible": provenance != "unreadable",
        "types": VALID_HEARING_TYPES_EXTRAJUDICIAIRE,
        "jours_bornes": JOURS_BORNES,
        "jours_fields": JOURS_FIELDS,
        "deploy_only": [
            (name, _DEPLOY_ONLY_FR[name][0], _DEPLOY_ONLY_FR[name][1],
             getattr(Config, name.upper(), "") or "")
            for name in DEPLOY_ONLY_FIELDS
        ],
        "kill_switches": [
            (name, bool(getattr(Config, name.upper(), False)))
            for name in KILL_SWITCHES
        ],
        "non_mappes": unmapped_keywords(rec),
        "partage_actif": bool(token_hash) and partage_prov == "store",
        "partage_cree_at": partage_cree_at,
        "partage_lisible": partage_prov != "unreadable",
        "partage_nouvelle_url": "",
        "partage_revoque": False,
    }
    ctx.update(over)
    return ctx


@settings_bp.route("/integrations")
@login_required
def integrations() -> str:
    """« Paramètres → Intégrations » — les neuf réglages modifiables.

    POST + redirection, jamais htmx : `/parametres` n'est sous aucun préfixe
    exempté d'App Check, et un fragment d'erreur en 4xx ne paraîtrait jamais
    (htmx n'échange que les 2xx). Un refus se re-rend donc à 200.
    """
    rec, provenance = get_integrations_state()
    return render_template(
        "settings/integrations.html",
        **_integrations_context(
            rec,
            provenance,
            enregistre=request.args.get("ok") == "1",
            partage_revoque=request.args.get("ok_partage") == "revoque",
        ),
    )


@settings_bp.route("/integrations/calendrier-partage/generer", methods=["POST"])
@login_required
def calendrier_partage_generer():
    """Generate or rotate the token for the sanitized read-only .ics feed."""
    token, _created_at, errors = generate_shared_calendar_token()
    rec, provenance = get_integrations_state()
    if errors or not token:
        return render_template(
            "settings/integrations.html",
            **_integrations_context(rec, provenance, errors=errors),
        )
    log_settings_event("shared_calendar_token_rotated")
    scheme = (
        "https"
        if (Config.ENV == "production" or request.headers.get("X-Forwarded-Proto") == "https")
        else (request.scheme or "http")
    )
    feed_url = f"{scheme}://{request.host}/calendrier-partage/{token}.ics"
    return render_template(
        "settings/integrations.html",
        **_integrations_context(
            rec,
            provenance,
            partage_nouvelle_url=feed_url,
        ),
    )


@settings_bp.route("/integrations/calendrier-partage/revoquer", methods=["POST"])
@login_required
def calendrier_partage_revoquer():
    """Revoke the active shared .ics feed token (disables the endpoint)."""
    ok, errors = revoke_shared_calendar_token()
    if not ok:
        rec, provenance = get_integrations_state()
        return render_template(
            "settings/integrations.html",
            **_integrations_context(rec, provenance, errors=errors),
        )
    log_settings_event("shared_calendar_token_revoked")
    return redirect(url_for("settings.integrations", ok_partage="revoque"))


@settings_bp.route("/integrations/enregistrer", methods=["POST"])
@login_required
def integrations_update():
    f = request.form
    data: dict = {
        "bookings_subject_keywords": parse_keywords(
            f.get("bookings_subject_keywords", "")
        ),
        "bookings_type_par_mot_cle": parse_type_map(
            f.get("bookings_type_par_mot_cle", "")
        ),
        "bookings_type_defaut": sanitize(
            f.get("bookings_type_defaut", ""), max_length=120
        ),
        # Une case non cochée n'est PAS soumise : l'absence est un faux, pas
        # une clé manquante. Le contrat de présence de `_normalize` rendrait
        # sinon impossible de DÉCOCHER la case.
        "bookings_debug_payload": f.get("bookings_debug_payload") == "on",
        "graph_sender_name": sanitize(
            f.get("graph_sender_name", ""), max_length=200
        ),
    }
    for key in JOURS_FIELDS:
        data[key] = f.get(key, "")

    before, provenance = get_integrations_state()
    doc, errors = update_integrations(data)
    if errors:
        log_settings_event("integrations_refused", error_count=len(errors))
        # 200, et on réaffiche CE QUI A ÉTÉ SOUMIS — sinon la correction se
        # fait à l'aveugle.
        soumis = {**_integrations_form(before), **{
            k: f.get(k, "") for k in (
                "bookings_subject_keywords", "bookings_type_par_mot_cle",
                "bookings_type_defaut", "graph_sender_name", *JOURS_FIELDS,
            )
        }, "bookings_debug_payload": data["bookings_debug_payload"]}
        ctx = _integrations_context(before, provenance, errors=errors)
        ctx["form"] = soumis
        return render_template("settings/integrations.html", **ctx)

    log_settings_event(
        "integrations_updated",
        fields_changed=integrations_changed(before, doc or {}),
    )
    return redirect(url_for("settings.integrations", ok="1"))


def _rdv_slots_from_record(rec: dict) -> list[dict]:
    from models.hearing import VALID_HEARING_TYPES_EXTRAJUDICIAIRE

    default_ht = VALID_HEARING_TYPES_EXTRAJUDICIAIRE[0]
    slots = [dict(t) for t in (rec.get("types_rdv") or [])][:MAX_MEETING_TYPES]
    while len(slots) < MAX_MEETING_TYPES:
        slots.append({
            "cle": "",
            "libelle": "",
            "libelle_en": "",
            "hearing_type": default_ht,
            "duree_minutes": "",
            "public": False,
            "ordre_du_jour": "",
            "ordre_du_jour_en": "",
        })
    return slots


def _rendez_vous_context(rec: dict, provenance: str, **over) -> dict:
    from models.hearing import (
        HEARING_TYPE_LABELS,
        VALID_HEARING_TYPES_EXTRAJUDICIAIRE,
    )

    ps_commands = "\n".join(
        graph_teams.powershell_setup_commands(
            Config.GRAPH_CLIENT_ID, Config.BOOKINGS_JURISTE_UPN
        )
    )
    ctx = {
        "onglet": "rendez_vous",
        "form": {
            **{k: rec.get(k, "") for k in RDV_NUMERIC_FIELDS},
            "plages": rec.get("plages") or {},
            "slots": _rdv_slots_from_record(rec),
        },
        "errors": [],
        "enregistre": False,
        "provenance": provenance,
        "lisible": provenance != "unreadable",
        "weekdays": RDV_WEEKDAYS,
        "weekday_labels": RDV_WEEKDAY_LABELS,
        "numeric_bounds": RDV_NUMERIC_BOUNDS,
        "duration_min": DURATION_MIN,
        "duration_max": DURATION_MAX,
        "types_extrajudiciaires": VALID_HEARING_TYPES_EXTRAJUDICIAIRE,
        "hearing_type_labels": HEARING_TYPE_LABELS,
        "teams_actif": bool(Config.TEAMS_REUNIONS_ACTIF),
        "teams_configure": Config.teams_configured(),
        "powershell_commands": ps_commands,
        "diagnostic": None,
    }
    ctx.update(over)
    return ctx


@settings_bp.route("/rendez-vous")
@login_required
def rendez_vous() -> str:
    """« Paramètres → Rendez-vous » — plages, types, ordres du jour & sonde Teams."""
    rec, provenance = get_rendez_vous_reglages_state()
    return render_template(
        "settings/rendez_vous.html",
        **_rendez_vous_context(
            rec, provenance, enregistre=request.args.get("ok") == "1"
        ),
    )


@settings_bp.route("/rendez-vous/enregistrer", methods=["POST"])
@login_required
def rendez_vous_update():
    f = request.form
    raw_plages: dict = {}
    for day in RDV_WEEKDAYS:
        raw_plages[day] = {
            "actif": f.get(f"plage_{day}_actif") == "on",
            "matin_debut": (f.get(f"plage_{day}_matin_debut") or "").strip(),
            "matin_fin": (f.get(f"plage_{day}_matin_fin") or "").strip(),
            "apres_midi_debut": (f.get(f"plage_{day}_apres_midi_debut") or "").strip(),
            "apres_midi_fin": (f.get(f"plage_{day}_apres_midi_fin") or "").strip(),
        }

    submitted_slots: list[dict] = []
    types_rdv: list[dict] = []
    for idx in range(MAX_MEETING_TYPES):
        cle = (f.get(f"type_{idx}_cle") or "").strip()
        libelle = (f.get(f"type_{idx}_libelle") or "").strip()
        libelle_en = (f.get(f"type_{idx}_libelle_en") or "").strip()
        htype = (f.get(f"type_{idx}_hearing_type") or "").strip()
        duree = (f.get(f"type_{idx}_duree_minutes") or "").strip()
        public = f.get(f"type_{idx}_public") == "on"
        agenda = (f.get(f"type_{idx}_ordre_du_jour") or "")
        agenda_en = (f.get(f"type_{idx}_ordre_du_jour_en") or "")
        slot_view = {
            "cle": cle,
            "libelle": libelle,
            "libelle_en": libelle_en,
            "hearing_type": htype,
            "duree_minutes": duree,
            "public": public,
            "ordre_du_jour": agenda,
            "ordre_du_jour_en": agenda_en,
        }
        submitted_slots.append(slot_view)
        if not cle and not libelle and not libelle_en:
            continue
        types_rdv.append(dict(slot_view))

    data: dict = {
        **{key: (f.get(key) or "").strip() for key in RDV_NUMERIC_FIELDS},
        "plages": raw_plages,
        "types_rdv": types_rdv,
    }

    before, provenance = get_rendez_vous_reglages_state()
    doc, errors = update_rendez_vous_reglages(data)
    if errors:
        log_settings_event("rendez_vous_reglages_refused", error_count=len(errors))
        soumis_form = {
            **{key: f.get(key, "") for key in RDV_NUMERIC_FIELDS},
            "plages": raw_plages,
            "slots": submitted_slots,
        }
        ctx = _rendez_vous_context(before, provenance, errors=errors)
        ctx["form"] = soumis_form
        return render_template("settings/rendez_vous.html", **ctx)

    log_settings_event(
        "rendez_vous_reglages_updated",
        fields_changed=rendez_vous_changed(before, doc or {}),
    )
    disponibilites.rafraichir_disponibilites_best_effort()
    return redirect(url_for("settings.rendez_vous", ok="1"))


@settings_bp.route("/rendez-vous/tester", methods=["POST"])
@login_required
def rendez_vous_tester() -> str:
    """Run the read-only Graph Teams, transcript, Copilot, and OneDrive probe."""
    diag = graph_teams.verifier_connexion_teams()
    ok = bool(diag.get("jeton_valide") and not diag.get("erreurs"))
    log_bookings_event(
        "teams_connexion_verifiee",
        outcome="success" if ok else "failure",
        configure=bool(diag.get("configure")),
        jeton_valide=bool(diag.get("jeton_valide")),
        utilisateur_accessible=bool(diag.get("utilisateur_accessible")),
        online_meetings_accessible=bool(diag.get("online_meetings_accessible")),
        politique_teams_requise=bool(diag.get("politique_teams_requise")),
        transcriptions_accessibles=bool(diag.get("transcriptions_accessibles")),
        onedrive_accessible=bool(diag.get("onedrive_accessible")),
        roles_manquants_count=len(diag.get("roles_manquants") or []),
    )
    rec, provenance = get_rendez_vous_reglages_state()
    return render_template(
        "settings/rendez_vous.html",
        **_rendez_vous_context(rec, provenance, diagnostic=diag),
    )


@settings_bp.route("/securite")
@login_required
def securite() -> str:
    """La section sécurité — mot de passe et second facteur.

    Tout se joue dans le navigateur, contre Google : `firebase-admin` 7.4.0
    n'a AUCUNE surface MFA (ni inscription, ni désinscription, ni même un
    décompte), donc le serveur ne peut pas connaître l'état des facteurs et
    ne rend ici qu'un cadre.

    `user_uid` est la garde d'identité : l'état Firebase de ce navigateur
    vit dans son propre IndexedDB, indépendamment du témoin Flask, si bien
    qu'une session valide peut coexister avec une identité Firebase absente
    ou DIFFÉRENTE. Sans cette valeur, la page ne pourrait pas distinguer les
    deux et présenterait « aucun facteur » — ce que fait l'écran actuel, et
    qui est un mensonge aux conséquences de verrouillage.
    """
    return render_template(
        "settings/securite.html",
        onglet="securite",
        user_uid=session.get("user_id", ""),
        compte_courriel=current_app.config.get("AUTHORIZED_USER_EMAIL", ""),
        require_mfa=bool(current_app.config.get("REQUIRE_MFA", False)),
    )


# Vocabulaire FERMÉ du journal de sécurité. Tout le reste est refusé et
# RIEN n'est journalisé — une valeur libre venue du navigateur ne doit
# jamais atteindre un journal.
# La FORME d'un code d'erreur Firebase — bornée, jamais une liste fermée :
# voir la note au point d'usage dans `securite_journal`.
_CODE_ERREUR_RE = re.compile(r"^auth/[a-z0-9-]{1,48}$")

_EVENEMENTS_JOURNAL: frozenset = frozenset({
    "password_changed",
    "mfa_enrolled",
    "mfa_unenrolled",
    "mfa_unenroll_failed_zero_factors",
    "mfa_enroll_failed",
    "reauth_failed",
})

# Le nom qui ATTEINT le journal est la valeur de cette table — la constante
# du serveur —, jamais la chaîne postée, qui ne sert que de CLÉ (2026-09-30,
# CodeQL py/log-injection). Le test d'appartenance suffisait déjà à fermer le
# vocabulaire ; la table fait en sorte que ce qui est écrit ne vienne pas du
# navigateur du tout.
_JOURNAL_EVENTS: dict[str, str] = {nom: nom for nom in _EVENEMENTS_JOURNAL}


# Les quatre sections du rapport, dans l'ordre d'affichage, avec leur
# en-tête FRANÇAIS et ce que la section veut dire. Le module de contrôle rend
# des identifiants de section en anglais (il est développeur-facing et ses
# messages le sont aussi) ; la présentation vit ici.
def _ligne_rendue(row) -> dict:
    """Une ligne du rapport — plus, si c'est une ligne de Secret Manager,
    la recette qui la répare.

    La recherche passe par `secret_by_id`, c'est-à-dire par une TABLE FERMÉE,
    et elle vit ICI plutôt que dans le gabarit. `detail["secret_id"]` vient
    d'un rapport ; une ligne qui en porterait un jour une chaîne arbitraire
    ne doit pas pouvoir devenir une ligne de shell sur une page dont le
    métier entier est « copiez ceci et exécutez-le ». Un identifiant inconnu
    rend une liste vide, donc aucun bloc ne paraît du tout.

    Le projet est passé explicitement : une commande à `--project=` vide vise
    le projet ACTIF de `gcloud`, ce qui est exactement comment on écrit dans
    le projet de quelqu'un d'autre. Vide, `gcloud_recipe` rend `$PROJECT`.
    """
    secret = secret_by_id(str(row.detail.get("secret_id", "")))
    return {
        "level": row.level,
        "message": row.message,
        "detail": row.detail,
        "secret": secret,
        "recette": (
            gcloud_recipe(secret.secret_id, Config.FIREBASE_PROJECT_ID)
            if secret
            else []
        ),
    }


_SECTIONS_FR: tuple[tuple[str, str, str], ...] = (
    (
        config_checks.SECTION_ENV,
        "Amorçage et contrôles fail-open",
        "Les trois variables sans lesquelles l'application ne démarre pas, et "
        "les protections qui se DÉSACTIVENT toutes seules quand leur clé "
        "manque — sans le dire, pour l'une d'entre elles, jusqu'à ce lot.",
    ),
    (
        config_checks.SECTION_SECRETS,
        "Secret Manager",
        "Chaque secret résout-il, et sa FORME est-elle bonne ? Un caractère "
        "parasite suffit : sur le secret d'origine il met tout le site en "
        "403, sur l'empreinte DAV il arrête DavX5 en silence. Aucune valeur "
        "n'est affichée — seulement sa longueur et son verdict.",
    ),
    (
        config_checks.SECTION_INTEGRATIONS,
        "Intégrations",
        "Microsoft Graph, la synchro Bookings et le miroir Outlook. Quand "
        "l'une n'est pas câblée, la ligne nomme le champ qui manque.",
    ),
    (
        config_checks.SECTION_FORK,
        "Hygiène de fork",
        "Les valeurs codées en dur qui désignent le déploiement d'ORIGINE. "
        "Sur ce déploiement-ci, elles sont toutes attendues : ces "
        "avertissements servent à quelqu'un qui a cloné le dépôt pour monter "
        "sa propre instance.",
    ),
)


@settings_bp.route("/configuration")
@login_required
def configuration() -> str:
    """« Paramètres → Configuration » — l'état du déploiement, en lecture.

    LECTURE SEULE, et GET seulement : un test épingle l'inventaire des
    méthodes de la route. Aucun JavaScript, aucun attribut `hx-*`.

    Elle rend le MÊME rapport que `python -m scripts.check_config`, par les
    mêmes tables et les mêmes prédicats (`utils/config_checks`). C'est le
    point : ce script existait déjà, savait déjà repérer un
    `cf-origin-secret` absent — et rien ne l'exécutait, ce qui est
    exactement comment le contrôle d'origine est resté éteint des mois sans
    que rien ne le signale.

    Aucun cache : une page de diagnostic qui montre un état périmé est pire
    qu'aucune page. En production cela coûte six lectures Secret Manager par
    affichage, ce qui est sans conséquence sur une page qu'on ouvre pour
    diagnostiquer.

    LE BADGE IGNORE L'HYGIÈNE DE FORK, à dessein. Sur le déploiement
    d'origine cette section porte ~25 avertissements parfaitement normaux ;
    les compter dans l'en-tête apprendrait à ignorer la page, et c'est
    précisément l'attention qu'un secret manquant réclame. Elle garde donc
    son propre compte, séparé et étiqueté.
    """
    rapport = config_checks.run_all()
    par_section = dict(rapport.sections())

    sections = []
    for identifiant, titre, explication in _SECTIONS_FR:
        lignes = par_section.get(identifiant, [])
        if not lignes:
            continue
        sections.append({
            "id": identifiant,
            "titre": titre,
            "explication": explication,
            "lignes": [_ligne_rendue(r) for r in lignes],
            "fork": identifiant == config_checks.SECTION_FORK,
            "compte": {
                niveau: sum(1 for r in lignes if r.level == niveau)
                for niveau in ("OK", "WARN", "FAIL")
            },
        })

    operationnelles = [s for s in sections if not s["fork"]]
    niveaux = {r["level"] for s in operationnelles for r in s["lignes"]}
    badge = "FAIL" if "FAIL" in niveaux else ("WARN" if "WARN" in niveaux else "OK")

    return render_template(
        "settings/configuration.html",
        onglet="configuration",
        sections=sections,
        badge=badge,
        production=config_checks.is_production(),
    )


@settings_bp.route("/securite/journal", methods=["POST"])
@login_required
@limiter.limit("30 per hour")
def securite_journal() -> tuple[Response, int]:
    """Journal des changements de sécurité. 204, jamais bloquant.

    Le mot de passe et les facteurs changent DANS LE NAVIGATEUR, contre
    Google : `firebase-admin` 7.4.0 n'expose aucune surface MFA, donc le
    serveur ne peut ni les lire ni les écrire. Sans cette route, un
    changement de second facteur survenu six semaines plus tôt n'aurait
    aucune trace nulle part.

    Son propre seau de débit — JAMAIS `RATE_LIMIT_LOGIN`, dont les 5 par
    minute contraignent déjà le rafraîchissement de session qui suit un
    changement de mot de passe.

    Un 4xx est correct ici : l'appelant est un `fetch` machine, aucun htmx
    n'est en jeu, donc la règle « une erreur à lire voyage en 2xx » ne
    s'applique pas. Rien ne LIT ce journal pour décider quoi que ce soit.
    """
    evenement = _JOURNAL_EVENTS.get((request.form.get("event") or "").strip())
    if evenement is None:
        return jsonify({"ok": False}), 400

    fields: dict = {}
    brut = (request.form.get("factor_count") or "").strip()
    if brut:
        try:
            # Borné : c'est le seul nombre qui dise, après coup, si le
            # compte était exposé au verrouillage. La provenance est
            # nommée dans la clé — elle vient du client.
            fields["factor_count_client"] = max(0, min(10, int(brut)))
        except ValueError:
            # Un nombre illisible est écarté, jamais deviné : l'événement
            # lui-même reste bon à consigner.
            pass

    # Le code Firebase d'un échec. Il vient du NAVIGATEUR, donc il est
    # borné par sa FORME plutôt que par une liste : les codes évoluent avec
    # le SDK, et une liste fermée ici ferait taire précisément le code
    # inattendu qu'on veut apprendre. `auth/` + minuscules, tirets et
    # chiffres, 48 caractères au plus — assez pour tout code réel, trop peu
    # pour y glisser autre chose. La provenance est nommée dans la clé.
    code = (request.form.get("error_code") or "").strip()
    if code and len(code) <= 64 and _CODE_ERREUR_RE.match(code):
        fields["error_code_client"] = code

    # Aucun autre champ libre : les clés inconnues sont ignorées ENTIÈREMENT.
    resultat = "failure" if evenement.endswith("_failed") else "success"
    log_auth_event(evenement, resultat, **fields)
    return Response(status=204), 204
