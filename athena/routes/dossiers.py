"""Dossier management routes — list, detail, create, edit, delete."""

import json
from datetime import datetime, timezone
from typing import Optional

from flask import (
    Blueprint,
    Response,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)

from auth import login_required
from utils import deadlines
from models.audit_event import record_deletion
from dav.sync import (
    bump_ctag,
    clear_tombstones,
    collection_for,
    delete_sync_state,
    remove_tombstone,
)
from services import dossier_dav
from pagination import (
    PAGE_SIZE,
    cursor_pagination,
    paginate,
    parse_trail,
    resolve_page,
    total_pages_of,
)
from tz import to_mtl
from models.time_entry import (
    get_time_summary,
    list_time_entries,
)
from models.expense import (
    CATEGORY_LABELS as EXPENSE_CATEGORY_LABELS,
    get_expense_summary,
    list_expenses,
)
from models.invoice import (
    STATUS_LABELS as INVOICE_STATUS_LABELS,
    get_invoice_summary,
    list_invoices,
)
from models.hearing import (
    HEARING_TYPE_LABELS,
    STATUS_LABELS as HEARING_STATUS_LABELS,
    list_hearings,
    on_or_after_day,
)
from models.task import (
    CATEGORY_LABELS as TASK_CATEGORY_LABELS,
    STATUS_LABELS as TASK_STATUS_LABELS,
    list_tasks,
)
from models.protocol import (
    INSCRIPTION_VARIATIONS,
    KEY_MILESTONE_LABELS,
    PROTOCOL_TYPE_COLORS,
    PROTOCOL_TYPE_SHORT_LABELS,
    STATUS_LABELS as PROTOCOL_STATUS_LABELS,
    TRACK_INSTANCE,
    check_overdue_steps,
    ensure_ouverture_protocol,
    get_ouverture_protocol_for_dossier,
    get_protocol,
    get_protocol_summary,
    list_protocols_for_dossier,
    pretrial_headings_for,
    resolve_step_actor_badge,
    sync_ouverture_conflict_step,
    track_of,
)
from models.document import (
    CATEGORY_LABELS as DOCUMENT_CATEGORY_LABELS,
    format_file_size,
    get_file_icon,
    list_documents,
)
from models import folder as folder_model
from models.folder import list_folders
from models.partie import display_name as partie_display_name, get_partie
from models.record_ids import is_addressable_id
from models.dossier import (
    CONFLICT_NOTHING_TO_CONFIRM,
    DELETE_FAILED,
    DELETE_NOT_FOUND,
    DOSSIER_NOT_FOUND,
    DOMAINE_LABELS,
    FEE_TYPE_LABELS,
    FORUM_TYPE_LABELS,
    MANDATE_TYPE_LABELS,
    PARTY_ROLES,
    PARTY_ROLE_LABELS,
    PREJUDICIAIRE_FILE_NUMBER,
    PRESCRIPTION_EVENT_LABELS,
    ROLE_LABELS,
    SIGNIFICATION_MODE_LABELS,
    STATUS_LABELS,
    confirm_dossier_conflict_check,
    count_dossiers_page,
    create_dossier,
    delete_dossier,
    derive_prescription,
    get_dossier,
    get_dossier_strict,
    list_dossiers,
    list_dossiers_page,
    normalize_forum,
    suggest_file_number,
    update_dossier,
)
from models import concurrency, reference
from models.reference import list_forums
from utils import kyc, taxonomie
from utils.cabinet import cabinet_dict
from utils.recours import PRESCRIPTION_LABELS, compute_class
from utils.template_fields import format_honoraires_parts, retention_date
from routes import edit_conflict
from routes._helpers import is_htmx, parse_date_input, redirect_after_post
from utils.format_fr import format_date_fr, parse_cents_or_none
from utils.logging_setup import log_dossier_event, log_unexpected

dossiers_bp = Blueprint(
    "dossiers", __name__, url_prefix="/dossiers"
)


_is_htmx = is_htmx


def _parse_cents(value: str) -> int:
    """Parse a dollar string into integer cents; 0 when blank/invalid."""
    return parse_cents_or_none(value) or 0


def _parse_percent(value: str) -> int:
    """Parse a percentage string (e.g., '25' or '33.33') into basis points."""
    return _parse_cents(value)  # same ×100 transform: 25 → 2500


_parse_date = parse_date_input


def _parse_parties_json(raw: str) -> list[dict]:
    """Parse party-entries JSON using an explicit field whitelist (browser input)."""
    if not raw or not raw.strip():
        return []
    try:
        items = json.loads(raw)
        if not isinstance(items, list):
            return []
        out = []
        for p in items:
            if not (isinstance(p, dict) and p.get("id")):
                continue
            roles_raw = p.get("roles") or []
            out.append({
                "id": str(p["id"]),
                "name": str(p["name"]),
                "roles": [
                    r for r in roles_raw
                    if isinstance(r, str) and r in PARTY_ROLES
                ] if isinstance(roles_raw, list) else [],
                "avocat_id": str(p.get("avocat_id") or ""),
                "avocat_name": str(p.get("avocat_name") or ""),
            })
        return out
    except (json.JSONDecodeError, KeyError, TypeError):
        return []


def _form_data() -> dict:
    """Extract dossier fields from the submitted form."""
    f = request.form
    data = {
        "file_number": f.get("file_number", "").strip(),
        "title": f.get("title", "").strip(),
        "sommaire": f.get("sommaire", "").strip(),
        # Parties (JSON arrays)
        "clients": _parse_parties_json(f.get("clients_json", "")),
        "opposing_parties": _parse_parties_json(f.get("opposing_parties_json", "")),
        # Classification
        "mandate_type": f.get("mandate_type", "judiciaire"),
        "court_file_number": f.get("court_file_number", "").strip(),
        "district_judiciaire": f.get("district_judiciaire", "").strip(),
        "tribunal": f.get("tribunal", "").strip(),
        "competence": f.get("competence", "").strip(),
        "palais_de_justice": f.get("palais_de_justice", "").strip(),
        "greffe_number": f.get("greffe_number", "").strip(),
        "juridiction_number": f.get("juridiction_number", "").strip(),
        "is_administrative_tribunal": f.get("is_administrative_tribunal") == "true",
        # Forum (judicial court vs. administrative tribunal / federal court)
        "forum_type": f.get("forum_type", "judiciaire").strip(),
        "forum": f.get("forum", "").strip(),
        # Role derived in the model from per-party roles.
        "fee_type": f.get("fee_type", "hourly"),
        "hourly_rate": _parse_cents(f.get("hourly_rate", "")),
        "flat_fee": _parse_cents(f.get("flat_fee", "")) or None,
        "contingency_percent": _parse_percent(f.get("contingency_percent", "")) or None,
        "fee_notes": f.get("fee_notes", "").strip(),
        "status": f.get("status", "actif"),
        "opened_date": _parse_date(f.get("opened_date", "")),
        "closed_date": _parse_date(f.get("closed_date", "")),
        "domaine": f.get("domaine", "").strip(),
        "action": f.get("action", "").strip(),
        "action_precision": f.get("action_precision", "").strip(),
        "valeur": _parse_cents(f.get("valeur", "")) or None,
        "prescription_type": f.get("prescription_type", "").strip(),
        "droit_action_date": _parse_date(f.get("droit_action_date", "")),
        "date_avis": _parse_date(f.get("date_avis", "")),
        "prise_action_date": _parse_date(f.get("prise_action_date", "")),
        "prescription_events": _parse_prescription_events_json(
            f.get("prescription_events_json", "")
        ),
        "significations": _parse_significations_json(
            f.get("significations_json", "")
        ),
        "prescription_notes": f.get("prescription_notes", "").strip(),
    }
    if "conflict_check" in f:
        data["conflict_check"] = f.get("conflict_check", "").strip()
    if "conflict_check_notes" in f:
        data["conflict_check_notes"] = f.get("conflict_check_notes", "").strip()
    normalize_forum(data)
    return data


def _parse_significations_json(raw: str) -> list[dict]:
    """Parse the form's signification repeater into whitelisted dicts."""
    if not raw or not raw.strip():
        return []
    try:
        items = json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        return []
    if not isinstance(items, list):
        return []
    out = []
    for e in items:
        if not isinstance(e, dict):
            continue
        out.append({
            "id": str(e.get("id") or ""),
            "partie_id": str(e.get("partie_id") or ""),
            "date": str(e.get("date") or ""),
            "mode": str(e.get("mode") or ""),
            "huissier_id": str(e.get("huissier_id") or ""),
            "pv_document_id": str(e.get("pv_document_id") or ""),
            "superseded_by": str(e.get("superseded_by") or ""),
            "confirmee": bool(e.get("confirmee")),
        })
    return out


def _parse_prescription_events_json(raw: str) -> list[dict]:
    """Parse event-repeater JSON via an explicit whitelist (browser input)."""
    if not raw or not raw.strip():
        return []
    try:
        items = json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        return []
    if not isinstance(items, list):
        return []
    out = []
    for e in items:
        if not isinstance(e, dict):
            continue
        out.append({
            "id": str(e.get("id") or ""),
            "type": str(e.get("type") or ""),
            "date": str(e.get("date") or ""),
            "end_date": str(e.get("end_date") or ""),
            "reference": str(e.get("reference") or ""),
            "document_id": str(e.get("document_id") or ""),
        })
    return out


def _template_context() -> dict:
    """Return shared template context for dossier views."""
    return {
        "domaine_labels": DOMAINE_LABELS,
        "taxonomie_payload": taxonomie.form_payload(),
        "forums_admin": list_forums(reference.ADMINISTRATIF),
        "forums_federal": list_forums(reference.FEDERAL),
        "forum_type_labels": FORUM_TYPE_LABELS,
        "prejudiciaire_file_number": PREJUDICIAIRE_FILE_NUMBER,
        "mandate_type_labels": MANDATE_TYPE_LABELS,
        "status_labels": STATUS_LABELS,
        "role_labels": ROLE_LABELS,
        "party_roles": PARTY_ROLES,
        "party_role_labels": PARTY_ROLE_LABELS,
        "fee_type_labels": FEE_TYPE_LABELS,
        "prescription_labels": PRESCRIPTION_LABELS,
        "prescription_event_labels": PRESCRIPTION_EVENT_LABELS,
        "signification_mode_labels": SIGNIFICATION_MODE_LABELS,
        "conflict_choices": kyc.choices(kyc.FIELD_CONFLICT),
        "conflict_todo": kyc.NON_VERIFIE,
        "inscription_variations": INSCRIPTION_VARIATIONS,
        "key_milestone_labels": KEY_MILESTONE_LABELS,
        "protocol_status_labels": PROTOCOL_STATUS_LABELS,
    }


def _attach_prescription_warnings(dossiers: list[dict]) -> None:
    """Attach `_prescription_warning` ('red', 'orange', or '') via derive_prescription."""
    for d in dossiers:
        derived = derive_prescription(d)
        pd = derived["date_effective"]
        if derived["status"] in ("interrompue", "imprescriptible") or not pd:
            d["_prescription_warning"] = ""
        else:
            # Rule 5: Montréal-day civil countdown (art. 2879 C.c.Q.).
            delta = deadlines.days_until(pd, regime=deadlines.CIVIL)
            if delta <= 30:
                d["_prescription_warning"] = "red"
            elif delta <= 60:
                d["_prescription_warning"] = "orange"
            else:
                d["_prescription_warning"] = ""


# ── List ──────────────────────────────────────────────────────────────────


@dossiers_bp.route("/")
@login_required
def dossier_list() -> str:
    """Render the dossier list with optional filters."""
    status_filter = request.args.get("status", "actif")
    search = request.args.get("q", "").strip()
    sort_by = request.args.get("sort", "opened_date")

    # "tous" means no status filter
    effective_filter = status_filter if status_filter != "tous" else None

    if search or sort_by != "opened_date":
        # Python filter/sort fallback when search or file_number sort is active.
        page = request.args.get("page", 1, type=int)
        dossiers = list_dossiers(
            status_filter=effective_filter,
            search=search or None,
            sort_by=sort_by,
        )
        dossiers, pagination = paginate(dossiers, page)
        pagination["url"] = url_for("dossiers.dossier_list")
        pagination["target"] = "#dossier-rows"
        if sort_by != "opened_date":
            pagination["extra_vals"] = {"sort": sort_by}
    else:
        cursor = request.args.get("cursor", "") or None
        trail = parse_trail(request.args.get("trail", ""))
        page_arg = request.args.get("page", type=int)
        # Count fails open to None so leap controls hide rather than guessing a total.
        total = count_dossiers_page(status_filter=effective_filter)
        page_no, page_offset = resolve_page(
            page_arg, total_pages_of(total), has_cursor=bool(cursor)
        )
        if page_offset:
            cursor, trail = None, []
        dossiers, next_cursor = list_dossiers_page(
            status_filter=effective_filter,
            limit=PAGE_SIZE,
            cursor=cursor,
            offset=page_offset,
        )
        pagination = cursor_pagination(
            cursor=cursor,
            trail=trail,
            next_cursor=next_cursor,
            url=url_for("dossiers.dossier_list"),
            target="#dossier-rows",
            page=page_no,
            total=total,
        )

    _attach_prescription_warnings(dossiers)

    ctx = _template_context()
    ctx.update(
        dossiers=dossiers,
        status_filter=status_filter,
        search=search,
        sort_by=sort_by,
        pagination=pagination,
    )

    if _is_htmx():
        return render_template("dossiers/_dossier_rows.html", **ctx)

    return render_template("dossiers/list.html", **ctx)


# ── Detail ────────────────────────────────────────────────────────────────


_VALID_TABS = (
    "apercu",
    "temps",
    "facturation",
    "fideicommis",
    "budget",
    "audiences",
    "taches",
    "protocole",
    "documents",
    "notes",
    "analyse",
)

# Legacy ?tab=agenda bookmarks redirect to the hearings/calendar tab.
_LEGACY_TABS = {"agenda": "audiences"}

# Mirrors `groups` in dossiers/_tab_nav.html for ?tab= deep-link highlight.
_LEAF_GROUP = {
    "apercu": "apercu",
    "temps": "finances",
    "facturation": "finances",
    "fideicommis": "finances",
    "budget": "finances",
    "audiences": "agenda",
    "taches": "agenda",
    "protocole": "agenda",
    "documents": "documents",
    "notes": "documents",
    "analyse": "documents",
}


@dossiers_bp.route("/<dossier_id>")
@login_required
def dossier_detail(dossier_id: str) -> str:
    """Render dossier detail hub (`?message`/`?erreur`/`?avertissement` accept closed codes only)."""
    dossier = get_dossier(dossier_id)
    if not dossier:
        return redirect(url_for("dossiers.dossier_list"))

    _attach_prescription_warnings([dossier])

    requested_tab = request.args.get("tab", "").strip()
    requested_tab = _LEGACY_TABS.get(requested_tab, requested_tab)
    initial_tab = requested_tab if requested_tab in _VALID_TABS else "apercu"
    initial_group = _LEAF_GROUP.get(initial_tab, "apercu")

    ctx = _template_context()
    ctx["dossier"] = dossier
    ctx["initial_tab"] = initial_tab
    ctx["initial_group"] = initial_group
    ctx["banner_message"] = _DETAIL_MESSAGES.get(
        request.args.get("message", ""), "")
    ctx["banner_erreur"] = _DETAIL_ERRORS.get(
        request.args.get("erreur", ""), "")
    warning = request.args.get("avertissement", "")
    ctx["banner_avertissement"] = _DETAIL_WARNINGS.get(warning, "")
    ctx["banner_action"] = _DETAIL_WARNING_ACTIONS.get(warning, "")
    ctx["arborescence_button"] = folder_model.DEFAULT_TREE_BUTTON
    return render_template("dossiers/detail.html", **ctx)


# Detail banners keyed by closed query-param codes (never arbitrary URL text).
_DETAIL_MESSAGES = {
    "dav_resync": (
        "Synchronisation du téléphone refaite : DavX5 la prendra en compte "
        "à sa prochaine synchronisation."
    ),
    "arborescence": (
        "L'arborescence par défaut est en place : Mandat, Procédures, "
        "Correspondance et Travaux. Les dossiers de classement "
        "existants sont conservés."
    ),
    "arborescence_rangee": (
        "L'arborescence par défaut est en place, et les anciens « Projets » "
        "et « Reçus du portail » ont été rangés, avec leur contenu, sous "
        "« Travaux » et « Correspondance »."
    ),
    "arborescence_rangee_projets": (
        "L'arborescence par défaut est en place, et l'ancien « Projets » a "
        "été rangé, avec son contenu, sous « Travaux »."
    ),
    "arborescence_rangee_portail": (
        "L'arborescence par défaut est en place, et l'ancien « Reçus du "
        "portail » a été rangé, avec son contenu, sous « Correspondance »."
    ),
    "arborescence_complete": (
        "L'arborescence par défaut est en place — il ne reste rien à créer "
        "ni à ranger."
    ),
    "conflit_confirme": "Vérification des conflits d'intérêts confirmée.",
}
_DETAIL_ERRORS = {
    "dav_resync": (
        "La resynchronisation du téléphone n'a pas abouti. Rien n'est perdu "
        "— les tâches, les notes et les audiences du dossier restent "
        "intactes dans l'application. Réessayez dans un instant."
    ),
    "suppression_contenu": (
        "Suppression refusée : ce dossier contient encore des éléments "
        "(temps, dépenses, factures, audiences, tâches, notes, protocoles, "
        "documents ou opérations au fidéicommis). Rien n'a été supprimé — "
        "archivez-le, ou supprimez d'abord son contenu."
    ),
    "suppression_lecture": (
        "Le contenu du dossier n'a pas pu être vérifié : rien n'a été "
        "supprimé. Réessayez dans un instant."
    ),
    "suppression_echec": (
        "La suppression n'a pas abouti : rien n'a été supprimé. Réessayez "
        "dans un instant."
    ),
    "suppression_incertaine": (
        "La suppression n'a peut-être pas abouti — rechargez la page pour le "
        "vérifier."
    ),
    "arborescence": (
        "L'arborescence par défaut n'a pas pu être créée ou complétée — "
        "réessayez dans un instant ; les dossiers déjà en place ne sont "
        "jamais dupliqués."
    ),
    "conflit_stale": (
        "Le dossier a changé depuis son affichage — rien n'a été confirmé. "
        "Relisez-le, puis confirmez de nouveau."
    ),
    "conflit_rien": CONFLICT_NOTHING_TO_CONFIRM,
    "conflit_echec": (
        "La vérification des conflits d'intérêts n'a pas pu être confirmée. "
        "Veuillez réessayer."
    ),
}
_DETAIL_WARNINGS = {
    "dav_fermeture": (
        "La fermeture est enregistrée mais la synchronisation du téléphone "
        "est incomplète — cliquez « Resynchroniser le téléphone »."
    ),
    "dav_archivage": (
        "L'archivage est enregistré mais la synchronisation du téléphone "
        "est incomplète — cliquez « Resynchroniser le téléphone »."
    ),
    "dav_reouverture": (
        "La réouverture est enregistrée mais la synchronisation du "
        "téléphone est incomplète — cliquez « Resynchroniser le téléphone »."
    ),
    "dav_enregistrement": (
        "Le dossier est enregistré mais la synchronisation du téléphone "
        "est incomplète — cliquez « Resynchroniser le téléphone »."
    ),
    "arborescence": (
        "Le dossier est créé, mais son arborescence de classement par "
        "défaut n'a pas pu l'être — cliquez « Créer l'arborescence par "
        "défaut »."
    ),
    "arborescence_partielle": (
        "L'arborescence par défaut n'a pu être complétée qu'en partie : un "
        "ou plusieurs dossiers de classement n'ont pas pu être créés ou "
        "rangés à leur place — le plus souvent parce qu'un dossier de "
        "classement du même nom s'y trouve déjà, ou que l'imbrication serait "
        "trop profonde. Les autres sont en place. Renommez ou déplacez le "
        "dossier de classement qui fait obstacle, puis cliquez de nouveau "
        "« Créer l'arborescence par défaut »."
    ),
}

_DETAIL_WARNING_ACTIONS = {
    "dav_fermeture": "dav_resync",
    "dav_archivage": "dav_resync",
    "dav_reouverture": "dav_resync",
    "dav_enregistrement": "dav_resync",
    "arborescence": "arborescence",
    "arborescence_partielle": "arborescence",
}

_DELETE_ERRORS = {
    "contenu": "suppression_contenu",
    "lecture": "suppression_lecture",
    "echec": "suppression_echec",
}


def _relocation_message_code(relocated) -> str:
    """Return closed message code matching the legacy folders relocated."""
    moved = set(relocated or ())
    if {"projets", "portail"} <= moved:
        return "arborescence_rangee"
    if "projets" in moved:
        return "arborescence_rangee_projets"
    if "portail" in moved:
        return "arborescence_rangee_portail"
    return ""


def _dav_warning_code(old_status: Optional[str], saved_status: str) -> str:
    """Return amber banner code matching what the save did when DAV sync stays incomplete."""
    if old_status is None or (
            dossier_dav.is_active(old_status)
            == dossier_dav.is_active(saved_status)):
        return "dav_enregistrement"
    if dossier_dav.is_active(saved_status):
        return "dav_reouverture"
    if saved_status == "archivé":
        return "dav_archivage"
    return "dav_fermeture"


_CONFLICT_BADGES = {
    kyc.NON_VERIFIE: "bg-gray-100 text-gray-600",
    "vérifié": "bg-green-100 text-green-700",
    "conflit_détecté": "bg-red-100 text-red-700",
}
_CONFLICT_PRESUMED_BADGE = "bg-amber-100 text-amber-700"


def _conflict_day(value) -> str:
    local = to_mtl(value) if value else None
    return format_date_fr(local.date()) if local else ""


def _conflict_view(dossier: Optional[dict]) -> dict:
    """Conformité / conflit d'intérêts view model for Aperçu & Ouverture."""
    if not isinstance(dossier, dict):
        return {
            "status": kyc.NON_VERIFIE,
            "label": kyc.STATUS_LABELS[kyc.NON_VERIFIE],
            "badge": _CONFLICT_BADGES[kyc.NON_VERIFIE],
            "presumed": False,
            "attribution": "",
            "notes": "",
        }
    field = kyc.FIELD_CONFLICT
    signer = str((cabinet_dict() or {}).get("juriste") or "").strip()
    by = f" par {signer}" if signer else ""
    status = kyc.stored_status(dossier, field)
    presumed = kyc.is_presumed(dossier, field)
    label = kyc.STATUS_LABELS.get(status, status)
    badge = _CONFLICT_BADGES.get(status, "bg-gray-100 text-gray-600")
    if presumed:
        label = f"{label} (présumé)"
        if status != "conflit_détecté":
            badge = _CONFLICT_PRESUMED_BADGE
    inscribed = _conflict_day(dossier.get(kyc.date_key(field)))
    attribution = ""
    if status in kyc.DECIDED[field]:
        if presumed:
            attribution = (
                f"inscrit par Claude le {inscribed} — à confirmer"
                if inscribed else "inscrit par Claude — à confirmer"
            )
        elif kyc.source_of(dossier, field) == kyc.SOURCE_MCP:
            confirmed = _conflict_day(dossier.get(kyc.confirmed_at_key(field)))
            attribution = (
                f"confirmé le {confirmed}{by}" if confirmed else f"confirmé{by}"
            )
            if inscribed:
                attribution += f" (inscrit par Claude le {inscribed})"
        elif inscribed:
            attribution = f"le {inscribed}{by}"
    return {
        "status": status,
        "label": label,
        "badge": badge,
        "presumed": presumed,
        "attribution": attribution,
        "notes": str(dossier.get(kyc.notes_key(field)) or ""),
    }


def _apercu_card_context(dossier: dict) -> dict:
    """Derived values the Aperçu tab's cards consume — computed route-side."""
    return {
        "value_class": compute_class(dossier.get("valeur")),
        "fee_parts": format_honoraires_parts(dossier),
        "retention_date": retention_date(dossier.get("closed_date")),
        "action_obj": taxonomie.get_action(dossier.get("action", "")),
        "action_delai_types_label": taxonomie.delai_types_label(
            dossier.get("action", "")
        ),
        "action_niveau_decheance": taxonomie.niveau_decheance(
            dossier.get("action", "")
        ),
        "conflict_view": _conflict_view(dossier),
    }


# ── Tab content (HTMX) ───────────────────────────────────────────────────


@dossiers_bp.route("/<dossier_id>/tab/<tab_name>")
@login_required
def dossier_tab(dossier_id: str, tab_name: str) -> str:
    """Return HTML fragment for a dossier detail tab."""
    dossier = get_dossier(dossier_id)
    if not dossier:
        return '<p class="text-red-600 text-sm">Dossier introuvable.</p>', 404

    _attach_prescription_warnings([dossier])

    ctx = _template_context()
    ctx["dossier"] = dossier

    tab_name = _LEGACY_TABS.get(tab_name, tab_name)

    templates = {
        "apercu": "dossiers/_tab_apercu.html",
        "analyse": "dossiers/_tab_analyse.html",
        "temps": "dossiers/_tab_temps.html",
        "facturation": "dossiers/_tab_facturation.html",
        "audiences": "dossiers/_tab_audiences.html",
        "taches": "dossiers/_tab_taches.html",
        "protocole": "dossiers/_tab_protocole.html",
        "documents": "dossiers/_tab_documents.html",
        "notes": "dossiers/_tab_notes.html",
        "fideicommis": "dossiers/_tab_fideicommis.html",
        "budget": "dossiers/_tab_budget.html",
    }

    if tab_name == "temps":
        ctx["time_entries"] = list_time_entries(dossier_id=dossier_id)
        ctx["expenses"] = list_expenses(dossier_id=dossier_id)
        ctx["time_summary"] = get_time_summary(dossier_id, entries=ctx["time_entries"])
        ctx["expense_summary"] = get_expense_summary(dossier_id, entries=ctx["expenses"])
        ctx["category_labels"] = EXPENSE_CATEGORY_LABELS

    # Hide hearings whose Montréal civil day (occurrence_day, not to_mtl) precedes today.
    if tab_name == "audiences":
        ctx["hearings"] = on_or_after_day(
            list_hearings(dossier_id=dossier_id), deadlines.today_mtl()
        )
        ctx["hearing_type_labels"] = HEARING_TYPE_LABELS
        ctx["hearing_status_labels"] = HEARING_STATUS_LABELS

    if tab_name == "taches":
        today_mtl = to_mtl(datetime.now(timezone.utc)).date()
        # Rule 5: task due dates sit at UTC midnight (compare UTC date directly).
        ctx["tasks"] = [
            t for t in list_tasks(dossier_id=dossier_id)
            if (
                t["due_date"].date() >= today_mtl
                if t.get("due_date")
                else t.get("status") in ("à_faire", "en_cours")
            )
        ]
        ctx["task_category_labels"] = TASK_CATEGORY_LABELS
        ctx["task_status_labels"] = TASK_STATUS_LABELS

    if tab_name == "protocole":
        all_protocols = list_protocols_for_dossier(dossier_id)
        instance_protos = [
            p for p in all_protocols if track_of(p) == TRACK_INSTANCE
        ]
        # Prefer active instance protocol; fall back to a draft (brouillon)
        # préjudiciaire proposal when no active instance protocol exists yet.
        active_meta = next(
            (p for p in instance_protos if p.get("status") == "actif"), None
        ) or next(
            (p for p in instance_protos if p.get("status") == "brouillon"), None
        )
        active_protocol = None
        if active_meta:
            if active_meta.get("status") == "actif":
                check_overdue_steps(active_meta["id"])
            active_protocol = get_protocol(active_meta["id"])

        ouverture_protocol = get_ouverture_protocol_for_dossier(dossier_id)
        if ouverture_protocol and ouverture_protocol.get("status") == "actif":
            check_overdue_steps(ouverture_protocol["id"])
            ouverture_protocol = get_protocol(ouverture_protocol["id"])

        # Historical protocols (completed/suspended instance protocols)
        historical_protocols = [
            p for p in instance_protos
            if p.get("status") in ("complété", "suspendu")
        ]

        # Route-computed lateness (Montréal day, prorogued) & actor badges
        today = deadlines.today_mtl()
        for proto_obj in (active_protocol, ouverture_protocol):
            if not proto_obj:
                continue
            for s in proto_obj.get("steps", []):
                s["_overdue"] = s.get(
                    "status"
                ) != "complété" and deadlines.is_past_due(
                    s.get("deadline_date"), today=today
                )
                s["_actor_badge"] = resolve_step_actor_badge(s, dossier)

        ctx["protocol"] = active_protocol
        ctx["ouverture_protocol"] = ouverture_protocol
        ctx["historical_protocols"] = historical_protocols
        ctx["protocol_summary"] = get_protocol_summary(
            dossier_id, protocol=active_protocol, protocols=all_protocols
        )
        ctx["protocol_type_colors"] = PROTOCOL_TYPE_COLORS
        ctx["protocol_type_short_labels"] = PROTOCOL_TYPE_SHORT_LABELS
        ctx["pretrial_headings"] = pretrial_headings_for(active_protocol)
        ctx["conflict_view"] = _conflict_view(dossier)
        ctx["can_create_prejudiciaire"] = (
            dossier.get("forum_type") == "prejudiciaire"
            and active_protocol is None
        )

    if tab_name == "documents":
        # Reuse one folder read for listing and tree-completion check; fail open
        # without offering tree-create so outages never look like missing trees.
        ctx["arborescence_incomplete"] = False
        ctx["arborescence_button"] = folder_model.DEFAULT_TREE_BUTTON
        try:
            folders = folder_model.list_dossier_folders(dossier_id)
        except Exception:
            folders = None  # logged once by list_dossier_folders
        if folders is None:
            ctx["root_folders"] = list_folders(dossier_id, parent_folder_id=None)
        else:
            ctx["root_folders"] = sorted(
                (f for f in folders if f.get("parent_folder_id") is None),
                key=lambda f: (f.get("name") or "").lower(),
            )
            ctx["arborescence_incomplete"] = folder_model.plan_default_tree_from(
                dossier_id, folders, relocate=True,
            ).pending

        docs = list_documents(dossier_id=dossier_id, folder_id=None)
        for d in docs:
            d["_file_size_fmt"] = format_file_size(d.get("file_size", 0))
            d["_file_icon"] = get_file_icon(d.get("file_type", ""))
        ctx["documents"] = docs
        ctx["category_labels"] = DOCUMENT_CATEGORY_LABELS

    if tab_name == "notes":
        from models.note import list_notes, CATEGORY_LABELS as NOTE_CATEGORY_LABELS
        ctx["notes"] = list_notes(dossier_id=dossier_id)
        ctx["note_category_labels"] = NOTE_CATEGORY_LABELS

    if tab_name == "analyse":
        from models.note import get_analyse_note
        ctx["analyse_note"] = get_analyse_note(dossier_id)

    if tab_name == "apercu":
        ctx.update(_apercu_card_context(dossier))

    if tab_name == "facturation":
        ctx["invoices"] = list_invoices(dossier_id=dossier_id)
        ctx["invoice_summary"] = get_invoice_summary(dossier_id, invoices=ctx["invoices"])
        ctx["status_labels"] = INVOICE_STATUS_LABELS

    if tab_name == "fideicommis":
        from models import trust
        ctx["trust_summary"] = trust.get_trust_summary(dossier_id)
        ctx["trust_entries"] = trust.list_dossier_transactions(dossier_id, limit=10)
        ctx["purpose_labels"] = trust.PURPOSE_LABELS

    if tab_name == "budget":
        from models import budget as budget_model
        versions = budget_model.list_budget_versions(dossier_id)
        b = versions[0] if versions else None
        actuals = budget_model.aggregate_actuals(
            list_time_entries(dossier_id=dossier_id),
            list_expenses(dossier_id=dossier_id),
        )
        ctx["budget"] = b
        ctx["budget_view"] = budget_model.build_budget_view(b, actuals)
        ctx["budget_version_count"] = len(versions)

    template = templates.get(tab_name, "dossiers/_tab_placeholder.html")
    ctx["tab_name"] = tab_name
    ctx["tab_return_to"] = url_for(
        "dossiers.dossier_detail", dossier_id=dossier_id, tab=tab_name
    )
    return render_template(template, **ctx)


@dossiers_bp.route("/<dossier_id>/analyse/init", methods=["POST"])
@login_required
def dossier_analyse_init(dossier_id: str) -> str:
    """Create the dossier's « Théorie de la cause » note idempotently."""
    from models.note import ensure_analyse_note, get_analyse_note

    dossier = get_dossier(dossier_id)
    if not dossier:
        return '<p class="text-red-600 text-sm">Dossier introuvable.</p>', 200

    note, errors, created = ensure_analyse_note(dossier_id)
    if created:
        # Remove tombstone for deterministic analyse note id on re-creation.
        remove_tombstone(collection_for(dossier_id), note["id"])
        bump_ctag(collection_for(dossier_id))
    if note is None and errors:
        # Keep display read on duplicate/read errors rather than showing empty state.
        note = get_analyse_note(dossier_id)

    ctx = _template_context()
    ctx["dossier"] = dossier
    ctx["analyse_note"] = note
    ctx["errors"] = errors
    ctx["tab_name"] = "analyse"
    ctx["tab_return_to"] = url_for(
        "dossiers.dossier_detail", dossier_id=dossier_id, tab="analyse"
    )
    return render_template("dossiers/_tab_analyse.html", **ctx)


# ── Create ────────────────────────────────────────────────────────────────


def _conflict_form_context(dossier: Optional[dict]) -> dict:
    """Conflict-check select/presumed state for ``dossiers/form.html``."""
    selected = kyc.stored_status(dossier, kyc.FIELD_CONFLICT) if dossier else kyc.NON_VERIFIE
    return {
        "conflict_selected": selected,
        "conflict_presumed": (
            kyc.is_presumed(dossier, kyc.FIELD_CONFLICT) if dossier else False
        ),
    }


@dossiers_bp.route("/new")
@login_required
def dossier_new() -> str:
    """Render the empty dossier form (optional ``?client_id=`` prefill)."""
    suggested = suggest_file_number()
    prefill = None
    client_id = request.args.get("client_id", "").strip()
    if client_id and is_addressable_id(client_id):
        partie = get_partie(client_id)
        if partie:
            prefill = {
                "clients": [{
                    "id": client_id,
                    "name": partie_display_name(partie),
                    "roles": [],
                    "avocat_id": "",
                    "avocat_name": "",
                }],
                "opposing_parties": [],
            }
    ctx = _template_context()
    ctx.update(
        dossier=prefill, errors=[], suggested_file_number=suggested,
        **_conflict_form_context(prefill),
    )
    return render_template("dossiers/form.html", **ctx)


@dossiers_bp.route("/", methods=["POST"])
@login_required
def dossier_create() -> str:
    """Handle new dossier form submission."""
    data = _form_data()
    dossier_kw = {"kyc_source": kyc.SOURCE_JURISTE} if "conflict_check" in data else {}
    dossier, errors = create_dossier(data, **dossier_kw)

    if errors:
        ctx = _template_context()
        ctx.update(
            dossier=data,
            errors=errors,
            suggested_file_number=data.get("file_number", ""),
            **_conflict_form_context(data),
        )
        return render_template("dossiers/form.html", **ctx)

    # Dossier stays saved even if creating the default 18-folder tree warns.
    new_id = dossier["id"]
    try:
        tree, tree_errors = folder_model.ensure_default_tree(new_id)
        tree_ok = tree is not None and not tree_errors and not tree.blocked
    except Exception:
        log_unexpected("default folder tree failed at dossier creation",
                       dossier_id=new_id)
        tree_ok = False
    try:
        ensure_ouverture_protocol(new_id, dossier=dossier)
    except Exception:
        log_unexpected("ouverture protocol failed at dossier creation",
                       dossier_id=new_id)
    params = {} if tree_ok else {"tab": "documents",
                                 "avertissement": "arborescence"}
    return redirect_after_post(
        url_for("dossiers.dossier_detail", dossier_id=new_id, **params))


# ── Edit ──────────────────────────────────────────────────────────────────


@dossiers_bp.route("/<dossier_id>/edit")
@login_required
def dossier_edit(dossier_id: str) -> str:
    """Render the edit form pre-filled with dossier data."""
    dossier = get_dossier(dossier_id)
    if not dossier:
        return redirect(url_for("dossiers.dossier_list"))

    ctx = _template_context()
    ctx.update(
        dossier=dossier,
        errors=[],
        suggested_file_number=dossier.get("file_number", ""),
        **_conflict_form_context(dossier),
    )
    return render_template("dossiers/form.html", **ctx)


# Explains stale-etag conflicts caused by concurrent trust balance writes on the dossier.
_TRUST_WRITES_COUNT = (
    "Une écriture au fidéicommis du dossier compte aussi comme une "
    "modification, même si aucun champ de ce formulaire n'a changé."
)


@dossiers_bp.route("/<dossier_id>", methods=["POST"])
@login_required
def dossier_update(dossier_id: str) -> str:
    """Handle dossier edit submission and DAV status transitions."""
    if not dossier_id.strip():
        return redirect(url_for("dossiers.dossier_list"))
    old_status: Optional[str]
    try:
        existing = get_dossier_strict(dossier_id)
        old_status = (existing or {}).get("status", "")
    except Exception:
        # Unknown old_status forces target visibility in dossier_dav instead of guessing.
        log_unexpected("dossier update: status pre-read failed",
                       dossier_id=dossier_id)
        old_status = None

    expected = edit_conflict.submitted_etag()
    data = _form_data()
    dossier_kw = {"kyc_source": kyc.SOURCE_JURISTE} if "conflict_check" in data else {}
    result = dossier_dav.run_status_transition(
        dossier_id, old_status, data.get("status", ""),
        lambda: update_dossier(
            dossier_id, data, expected_etag=expected, **dossier_kw,
        ),
        reconcile_always=False,
    )
    dossier, errors = result.doc, result.errors

    if errors:
        errors, conflict, data["etag"] = edit_conflict.resolve_refusal(
            errors,
            submitted=expected,
            reread=lambda: get_dossier(dossier_id),
            compare_url=url_for(
                "dossiers.dossier_detail", dossier_id=dossier_id
            ),
            note=_TRUST_WRITES_COUNT,
        )
        data["id"] = dossier_id
        ctx = _template_context()
        ctx.update(
            dossier=data,
            errors=errors,
            conflict=conflict,
            suggested_file_number=data.get("file_number", ""),
            **_conflict_form_context(data),
        )
        return render_template("dossiers/form.html", **ctx)

    if "conflict_check" in data and dossier:
        sync_ouverture_conflict_step(dossier_id, dossier)

    # Warn if DAV drain/restore stayed incomplete after the status save committed.
    params: dict = {}
    if not result.dav.complete:
        params["avertissement"] = _dav_warning_code(
            old_status, str((dossier or {}).get("status") or ""))
    return redirect_after_post(url_for(
        "dossiers.dossier_detail", dossier_id=dossier_id, **params))


@dossiers_bp.route("/<dossier_id>/conflit/confirmer", methods=["POST"])
@login_required
def dossier_confirm_conflict(dossier_id: str) -> Response:
    """Confirm a presumed dossier-level conflict check as the lawyer."""
    if not dossier_id.strip():
        return redirect(url_for("dossiers.dossier_list"))
    expected = edit_conflict.submitted_etag()
    doc, errors = confirm_dossier_conflict_check(
        dossier_id, par=kyc.SOURCE_JURISTE, expected_etag=expected,
    )
    if errors:
        if errors == [DOSSIER_NOT_FOUND]:
            return redirect_after_post(url_for("dossiers.dossier_list"))
        if concurrency.is_stale(errors):
            code = "conflit_stale"
        elif CONFLICT_NOTHING_TO_CONFIRM in errors:
            code = "conflit_rien"
        else:
            code = "conflit_echec"
        return redirect_after_post(url_for(
            "dossiers.dossier_detail", dossier_id=dossier_id, erreur=code,
        ))
    sync_ouverture_conflict_step(dossier_id, doc)
    log_dossier_event("dossier_conflict_confirmed", dossier_id)
    return redirect_after_post(url_for(
        "dossiers.dossier_detail", dossier_id=dossier_id,
        message="conflit_confirme",
    ))


@dossiers_bp.route("/<dossier_id>/dav/resync", methods=["POST"])
@login_required
def dossier_dav_resync(dossier_id: str) -> str:
    """Idempotently resync the dossier's DavX5 visibility and redirect with closed code."""
    if not dossier_id.strip():
        return redirect(url_for("dossiers.dossier_list"))
    dav = dossier_dav.resync_dossier_dav_visibility(dossier_id)
    if dav.error == dossier_dav.ERR_DOSSIER_NOT_FOUND:
        return redirect(url_for("dossiers.dossier_list"))
    params = ({"message": "dav_resync"} if dav.complete
              else {"erreur": "dav_resync"})
    return redirect(url_for("dossiers.dossier_detail", dossier_id=dossier_id,
                            **params))


# ── Delete ────────────────────────────────────────────────────────────────


@dossiers_bp.route("/<dossier_id>/delete", methods=["POST"])
@login_required
def dossier_delete(dossier_id: str) -> str:
    """Delete an empty dossier and its empty folders, settling uncertain commits."""
    if not dossier_id.strip():
        return redirect_after_post(url_for("dossiers.dossier_list"))
    success, _message, report = delete_dossier(dossier_id)

    if not success and report.get("code") == DELETE_FAILED:
        # Settle an uncertain commit by strictly re-reading the dossier once.
        try:
            still_there = get_dossier_strict(dossier_id)
        except Exception:
            log_unexpected("dossier delete: outcome re-read failed",
                           dossier_id=dossier_id)
            return redirect_after_post(url_for(
                "dossiers.dossier_detail", dossier_id=dossier_id,
                erreur="suppression_incertaine"))
        if still_there is None:
            if report.get("dossier") is None:
                return redirect_after_post(url_for("dossiers.dossier_list"))
            success = True  # the delete landed: its answer was lost

    if not success:
        if report.get("code") == DELETE_NOT_FOUND:
            return redirect_after_post(url_for("dossiers.dossier_list"))
        code = _DELETE_ERRORS.get(report.get("code", ""), "suppression_echec")
        return redirect_after_post(url_for(
            "dossiers.dossier_detail", dossier_id=dossier_id, erreur=code))

    deleted = report.get("dossier") or {}
    # Single append-only deletion row for dossier + empty folders before sync teardown.
    record_deletion(
        "dossier", dossier_id,
        dossier_id=dossier_id,
        title=deleted.get("file_number", "") or deleted.get("title", ""),
        status=deleted.get("status", ""),
    )
    log_dossier_event("deleted", dossier_id,
                      folders_deleted=len(report.get("folders") or []))
    # Remove the deleted dossier's per-collection DAV sync state.
    sync_name = f"dossier:{dossier_id}"
    clear_tombstones(sync_name)
    delete_sync_state(sync_name)
    return redirect_after_post(url_for("dossiers.dossier_list"))


@dossiers_bp.route("/<dossier_id>/arborescence", methods=["POST"])
@login_required
def dossier_arborescence(dossier_id: str) -> str:
    """Create or complete the dossier's default folder tree idempotently."""
    if not dossier_id.strip():
        return redirect(url_for("dossiers.dossier_list"))
    try:
        existing = get_dossier_strict(dossier_id)
    except Exception:
        log_unexpected("default folder tree: dossier read failed",
                       dossier_id=dossier_id)
        existing = False  # unreadable: an error, never « no such dossier »
    if existing is None:
        return redirect(url_for("dossiers.dossier_list"))

    params: dict = {}
    if existing is False:
        params["erreur"] = "arborescence"
    else:
        try:
            tree, errors = folder_model.ensure_default_tree(
                dossier_id, relocate=True)
        except Exception:
            log_unexpected("default folder tree failed", dossier_id=dossier_id)
            tree, errors = None, ["unexpected"]
        if tree is None or errors:
            params["erreur"] = "arborescence"
        elif tree.blocked:
            params["avertissement"] = "arborescence_partielle"
        elif _relocation_message_code(tree.relocated):
            params["message"] = _relocation_message_code(tree.relocated)
        elif not tree.writes:
            params["message"] = "arborescence_complete"
        else:
            params["message"] = "arborescence"
    return redirect(url_for("dossiers.dossier_detail", dossier_id=dossier_id,
                            tab="documents", **params))


# ── Export ───────────────────────────────────────────────────────────────


_EXPORT_COLUMNS_CSV = [
    ("file_number", "N° dossier"),
    ("title", "Titre"),
    ("_client_names", "Client(s)"),
    ("_domaine", "Domaine"),
    ("_action", "Action"),
    ("tribunal", "Tribunal"),
    ("status", "Statut"),
    ("opened_date", "Ouverture"),
]

_EXPORT_COLUMNS_PDF = [
    ("file_number", "N° dossier", 1.0),
    ("title", "Titre", 2.0),
    ("_client_names", "Client(s)", 1.5),
    ("_domaine", "Domaine", 1.2),
    ("tribunal", "Tribunal", 1.0),
    ("status", "Statut", 0.8),
    ("opened_date", "Ouverture", 1.0),
]


def _get_export_dossiers() -> list[dict]:
    """Fetch and pre-process dossiers for export, respecting current filters."""
    status_filter = request.args.get("status", "actif")
    search = request.args.get("q", "").strip()
    sort_by = request.args.get("sort", "opened_date")

    effective_filter = status_filter if status_filter != "tous" else None

    dossiers = list_dossiers(
        status_filter=effective_filter,
        search=search or None,
        sort_by=sort_by,
    )
    for d in dossiers:
        d["_client_names"] = ", ".join(c.get("name", "") for c in d.get("clients", []))
        # Populate _-prefixed export labels without overwriting stored fields.
        d["_domaine"] = DOMAINE_LABELS.get(d.get("domaine", ""), "")
        d["_action"] = taxonomie.action_label(d.get("action", ""))
        d["status"] = STATUS_LABELS.get(d.get("status", ""), d.get("status", ""))
    return dossiers


# ── Court file number parsing ─────────────────────────────────────────


@dossiers_bp.route("/parse-court-file", methods=["POST"])
@login_required
def parse_court_file():
    """Parse a court file number and return judicial metadata as JSON."""
    court_file_number = request.form.get("court_file_number", "").strip()

    from models.reference import parse_court_file_number
    result = parse_court_file_number(court_file_number)

    return jsonify({
        "district_judiciaire": (
            result["greffe"]["district_judiciaire"]
            if result.get("greffe") else ""
        ),
        "tribunal": (
            result["juridiction"]["tribunal"]
            if result.get("juridiction") else ""
        ),
        "competence": (
            result["juridiction"]["competence"]
            if result.get("juridiction") else ""
        ),
        "palais_de_justice": (
            result["greffe"]["palais_de_justice"]
            if result.get("greffe") else ""
        ),
        "greffe_number": result.get("greffe_number", ""),
        "juridiction_number": result.get("juridiction_number", ""),
        "is_administrative": result.get("is_administrative", False),
        "parse_error": result.get("parse_error"),
    })


# ── Export ────────────────────────────────────────────────────────────


@dossiers_bp.route("/export/csv")
@login_required
def export_csv_route() -> Response:
    """Export dossiers as CSV."""
    from utils.export_csv import export_csv

    rows = _get_export_dossiers()
    date_str = datetime.now().strftime("%Y-%m-%d")
    return export_csv(
        rows=rows,
        columns=_EXPORT_COLUMNS_CSV,
        filename=f"dossiers_{date_str}.csv",
    )


@dossiers_bp.route("/export/pdf")
@login_required
def export_pdf_route() -> Response:
    """Export dossiers as PDF report."""
    from utils.export_pdf import export_pdf

    rows = _get_export_dossiers()
    date_str = datetime.now().strftime("%Y-%m-%d")
    return export_pdf(
        rows=rows,
        columns=_EXPORT_COLUMNS_PDF,
        title="Dossiers",
        filename=f"dossiers_{date_str}.pdf",
    )
