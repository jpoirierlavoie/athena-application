"""« Paramètres » — profil du cabinet, affichage, intégrations et sécurité.

Les formulaires utilisent POST + redirection (jamais htmx) car ``/parametres``
n'est exempté ni du CSRF ni d'App Check, et une validation refusée re-rend
en 200. La page « Sécurité » vit sur sa propre URL pour isoler le SDK Auth,
reCAPTCHA et le témoin SMS. « Affichage » écrit uniquement un témoin local
(non stocké dans Firestore et non journalisé).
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

# Poste le bloc entier pour permettre l'effacement (clé présente et vide).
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
    """Format stored E.164 phone numbers to local display format for editing."""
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
    # Utiliser `actuel` (issu du témoin) plutôt que `ui_theme` pour éviter d'écraser le contexte.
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
    # Valider la chaîne exacte avant toute normalisation.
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
    # Témoin hôte-seul Secure (même derrière terminaison TLS en amont).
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
    """« Paramètres → Intégrations »."""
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
        # Checkbox absente signifie False (sinon la normalisation par présence conserverait True).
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
    """« Paramètres → Sécurité » (géré côté navigateur car ``firebase-admin`` n'expose pas MFA)."""
    return render_template(
        "settings/securite.html",
        onglet="securite",
        user_uid=session.get("user_id", ""),
        compte_courriel=current_app.config.get("AUTHORIZED_USER_EMAIL", ""),
        require_mfa=bool(current_app.config.get("REQUIRE_MFA", False)),
    )


# Format borné des codes d'erreur Firebase acceptés en journalisation.
_CODE_ERREUR_RE = re.compile(r"^auth/[a-z0-9-]{1,48}$")

_EVENEMENTS_JOURNAL: frozenset = frozenset({
    "password_changed",
    "mfa_enrolled",
    "mfa_unenrolled",
    "mfa_unenroll_failed_zero_factors",
    "mfa_enroll_failed",
    "reauth_failed",
})

# Valeurs issues d'une table serveur plutôt que de la requête (CodeQL py/log-injection).
_JOURNAL_EVENTS: dict[str, str] = {nom: nom for nom in _EVENEMENTS_JOURNAL}


def _ligne_rendue(row) -> dict:
    """Associe chaque ligne de rapport à sa recette Secret Manager via la table fermée ``secret_by_id``."""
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
    """« Paramètres → Configuration » — rapport en direct sans cache (badge hors hygiène de fork)."""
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
    """Journal d'audit des changements sécurité navigateur (seau dédié, 204/400)."""
    evenement = _JOURNAL_EVENTS.get((request.form.get("event") or "").strip())
    if evenement is None:
        return jsonify({"ok": False}), 400

    fields: dict = {}
    brut = (request.form.get("factor_count") or "").strip()
    if brut:
        try:
            fields["factor_count_client"] = max(0, min(10, int(brut)))
        except ValueError:
            # Un nombre illisible est écarté, jamais deviné : l'événement reste bon à consigner.
            pass

    code = (request.form.get("error_code") or "").strip()
    if code and len(code) <= 64 and _CODE_ERREUR_RE.match(code):
        fields["error_code_client"] = code

    resultat = "failure" if evenement.endswith("_failed") else "success"
    log_auth_event(evenement, resultat, **fields)
    return Response(status=204), 204
