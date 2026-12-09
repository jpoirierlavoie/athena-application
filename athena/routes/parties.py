"""Partie (contact/party) management routes — list, detail, create, edit,
delete, and a contact's proofs of identity (the « Preuves d'identité »
block of the fiche's Conformité card)."""

import json
from datetime import datetime
from typing import Any, Optional

from flask import (
    Blueprint,
    Response,
    current_app,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)

from auth import login_required
from config import Config
from utils.cabinet import cabinet_dict
from services.carnet import apres_ecriture_contact, apres_suppression_contact
from models import concurrency
from models import piece_identite
from models.audit_event import record_deletion
from models.document import format_file_size, get_file_icon
from tz import to_mtl
from utils import civilite, contact_roles, kyc, occupations, storage_identity
from utils.format_fr import format_cents_fr, format_date_fr
from utils.logging_setup import (
    log_partie_event,
    log_unexpected,
    sanitize_log_value,
)
from utils.template_fields import selected_address, selected_email, selected_phone
from pagination import (
    PAGE_SIZE,
    cursor_pagination,
    paginate,
    parse_trail,
    resolve_page,
    total_pages_of,
)
from security import sanitize
from models.admin_ledger import ADMIN_CATEGORY_LABELS, ADMIN_EXPENSE_CATEGORIES
from models.partie import (
    MANDATAIRE_KIND_LABELS,
    PARTIE_NOT_FOUND,
    ROLE_LABELS,
    SUPPLIER_RECORD_FIELDS,
    VALID_CONTACT_ROLES,
    count_parties_page,
    confirm_kyc_status,
    create_partie,
    delete_partie,
    display_name,
    fold_job_role,
    format_tax_number,
    formal_name,
    get_partie,
    list_parties,
    list_parties_page,
    update_partie,
)
from models.dossier import (
    STATUS_LABELS as DOSSIER_STATUS_LABELS,
    DOMAINE_LABELS as DOSSIER_DOMAINE_LABELS,
    list_dossiers_for_partie,
    list_dossiers_for_partie_strict,
)
from routes import edit_conflict
from routes._helpers import is_htmx, redirect_after_post

parties_bp = Blueprint(
    "parties", __name__, url_prefix="/parties"
)


_is_htmx = is_htmx


def _form_data() -> dict:
    """Extract partie fields from the submitted form."""
    f = request.form
    data = {
        "type": f.get("type", "individual"),
        # Individual
        "prefix": f.get("prefix", ""),
        "first_name": f.get("first_name", "").strip(),
        "middle_name": f.get("middle_name", "").strip(),
        "last_name": f.get("last_name", "").strip(),
        "suffix": f.get("suffix", "").strip(),
        # <input type="date"> → « AAAA-MM-JJ » ; le modèle la fixe à minuit
        # UTC, et une chaîne vide efface la date (_validate la remet à None).
        "birth_date": f.get("birth_date", "").strip(),
        # Organization (personne morale)
        "organization_name": f.get("organization_name", "").strip(),
        "trade_name": f.get("trade_name", "").strip(),
        "governing_law": f.get("governing_law", "").strip(),
        # Demographics
        "language": f.get("language", ""),
        "gender": f.get("gender", ""),
        "pronouns": f.get("pronouns", ""),
        # Occupation and professional coordinates
        "occupation": f.get("occupation", ""),
        "job_title": f.get("job_title", "").strip(),
        "organization": f.get("organization", "").strip(),
        # Personal contact
        "email": f.get("email", "").strip(),
        "phone_home": f.get("phone_home", "").strip(),
        "phone_cell": f.get("phone_cell", "").strip(),
        # Professional contact
        "email_work": f.get("email_work", "").strip(),
        "phone_work": f.get("phone_work", "").strip(),
        "fax": f.get("fax", "").strip(),
        # Personal address
        "address_street": f.get("address_street", "").strip(),
        "address_unit": f.get("address_unit", "").strip(),
        "address_city": f.get("address_city", "").strip(),
        "address_province": f.get("address_province", "Québec").strip(),
        "address_postal_code": f.get("address_postal_code", "").strip().upper(),
        "address_country": f.get("address_country", "Canada").strip(),
        # Work address
        "work_address_street": f.get("work_address_street", "").strip(),
        "work_address_unit": f.get("work_address_unit", "").strip(),
        "work_address_city": f.get("work_address_city", "").strip(),
        "work_address_province": f.get("work_address_province", "").strip(),
        "work_address_postal_code": f.get("work_address_postal_code", "").strip().upper(),
        "work_address_country": f.get("work_address_country", "Canada").strip(),
        # Legal identifiers
        "bar_number": f.get("bar_number", "").strip(),
        "company_neq": f.get("company_neq", "").strip(),
        # Compliance (only when contact_role == client)
        "identity_verified": f.get("identity_verified", kyc.NON_VERIFIE),
        "identity_verified_notes": f.get("identity_verified_notes", "").strip(),
        "conflict_check": f.get("conflict_check", kyc.NON_VERIFIE),
        "conflict_check_notes": f.get("conflict_check_notes", "").strip(),
        # Mandataires (parsed from a JSON-encoded list submitted by the form)
        "mandataires": _parse_mandataires_json(f.get("mandataires_json", "")),
        # Notes
        "notes": f.get("notes", "").strip(),
    }
    # Merge-by-presence: unposted role or disabled supplier fields keep stored values.
    if "contact_role" in f:
        data["contact_role"] = f["contact_role"]
    for key in SUPPLIER_RECORD_FIELDS:
        if key in f:
            data[key] = f[key].strip()
    return data


def _form_context(partie: Optional[dict]) -> dict[str, Any]:
    """Vocabularies and server-selected current values (preventing silent attestation on submit)."""
    prefix = civilite.as_text((partie or {}).get("prefix", ""))
    kyc_selected = {f: kyc.stored_status(partie, f) for f in kyc.FIELDS}
    return {
        "job_title_value": fold_job_role(
            civilite.as_text((partie or {}).get("job_title", "")),
            civilite.as_text((partie or {}).get("job_role", ""))),
        "prefix_labels": civilite.PREFIX_LABELS,
        "prefix_value": prefix,
        "prefix_extra": "" if civilite.is_known(prefix) else prefix,
        "occupation_labels": occupations.OCCUPATION_LABELS,
        "organization_labels": occupations.ORGANIZATION_LABELS,
        "organization_label_default": occupations.ORGANIZATION_LABEL_DEFAULT,
        "kyc_choices": {f: kyc.choices(f) for f in kyc.FIELDS},
        "kyc_selected": kyc_selected,
        "kyc_extra": {
            f: value for f, value in kyc_selected.items()
            if value not in kyc.STATUSES[f]
        },
        "kyc_todo": kyc.NON_VERIFIE,
        "payee_roles": list(contact_roles.PAYEE_ROLES),
        "tax_numbers": {
            f: format_tax_number((partie or {}).get(f, "") or "")
            for f in ("numero_tps", "numero_tvq")},
        "expense_categories": [
            (c, ADMIN_CATEGORY_LABELS[c]) for c in ADMIN_EXPENSE_CATEGORIES],
    }


def _parse_mandataires_json(raw: str) -> list[dict[str, Any]]:
    """Parse the form's `mandataires_json` field into a list of dicts.

    Returns [] on any parse failure or if the value isn't a list.
    Per-entry sanitation (dedup, type coercion) happens in the model's
    `_normalize`; here we just surface what the form sent.
    """
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError):
        return []
    if not isinstance(parsed, list):
        return []
    return [entry for entry in parsed if isinstance(entry, dict)]


def _is_dossier_client(partie_id: str) -> bool:
    """Display-only check whether contact appears in any dossier's ``client_ids``."""
    if not partie_id:
        return False
    return any(
        partie_id in (d.get("client_ids") or [])
        for d in list_dossiers_for_partie(partie_id)
    )


def _kyc_presumed(partie: Optional[dict]) -> dict[str, bool]:
    """Read presumed flags from the stored record (re-rendered forms lack provenance)."""
    return {field: kyc.is_presumed(partie, field) for field in kyc.FIELDS}


def _hydrate_mandataires(entries: Optional[list]) -> list[dict[str, Any]]:
    """Resolve each `{id, kind, notes}` entry to include the partie's display name."""
    out: list[dict[str, Any]] = []
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        mid = str(entry.get("id") or "").strip()
        if not mid:
            continue
        target = get_partie(mid)
        out.append({
            "id": mid,
            "name": display_name(target) if target else "(introuvable)",
            "kind": str(entry.get("kind") or "mandataire"),
            "notes": str(entry.get("notes") or ""),
            "found": target is not None,
        })
    return out


# ── List ──────────────────────────────────────────────────────────────────

# The list's « every role » value of ?role=.
ALL_ROLES = "tous"


def _role_filter() -> str:
    """Validate ``?role=`` against ``ALL_ROLES`` / ``VALID_CONTACT_ROLES``, defaulting to ``client``."""
    role = request.args.get("role", "client")
    return role if role == ALL_ROLES or role in VALID_CONTACT_ROLES else "client"


@parties_bp.route("/")
@login_required
def partie_list() -> str:
    """Render the partie list with optional filters."""
    role_filter = _role_filter()
    search = request.args.get("q", "").strip()

    if search:
        page = request.args.get("page", 1, type=int)
        parties = list_parties(
            role_filter=role_filter if role_filter != ALL_ROLES else None,
            search=search,
        )
        parties, pagination = paginate(parties, page)
        pagination["url"] = url_for("parties.partie_list")
        pagination["target"] = "#partie-rows"
    else:
        cursor = request.args.get("cursor", "") or None
        trail = parse_trail(request.args.get("trail", ""))
        effective_role = role_filter if role_filter != ALL_ROLES else None
        # Count fails to None (never 0) to hide leap controls rather than assert a wrong total.
        total = count_parties_page(role_filter=effective_role)
        page_no, page_offset = resolve_page(
            request.args.get("page", type=int),
            total_pages_of(total),
            has_cursor=bool(cursor),
        )
        if page_offset:
            cursor, trail = None, []
        parties, next_cursor = list_parties_page(
            role_filter=effective_role,
            limit=PAGE_SIZE,
            cursor=cursor,
            offset=page_offset,
        )
        pagination = cursor_pagination(
            cursor=cursor,
            trail=trail,
            next_cursor=next_cursor,
            url=url_for("parties.partie_list"),
            target="#partie-rows",
            page=page_no,
            total=total,
        )

    for p in parties:
        p["_display_name"] = display_name(p)
        p["_courriel"] = selected_email(p)
        p["_telephone"] = selected_phone(p)
        p["_kyc_open"] = (
            p.get("contact_role") == "client"
            and not kyc.is_decided(p, kyc.FIELD_IDENTITY)
        )
        p["_kyc_presumed"] = kyc.is_presumed(p, kyc.FIELD_IDENTITY)

    if _is_htmx():
        return render_template(
            "parties/_partie_rows.html",
            parties=parties,
            role_labels=ROLE_LABELS,
            pagination=pagination,
            role_filter=role_filter,
            search=search,
        )

    return render_template(
        "parties/list.html",
        parties=parties,
        role_filter=role_filter,
        search=search,
        role_labels=ROLE_LABELS,
        valid_roles=VALID_CONTACT_ROLES,
        pagination=pagination,
    )


# ── Search (HTMX autocomplete for other modules) ─────────────────────────


@parties_bp.route("/search")
@login_required
def partie_search() -> str:
    """Autocomplete fragment; ``?boost=<role>`` sorts matches without filtering."""
    q = request.args.get("q", "").strip()
    boost = request.args.get("boost", "").strip()
    results = list_parties(search=q) if q else []
    if boost:
        # sort() is stable: within each half the search order is preserved.
        results.sort(key=lambda p: p.get("contact_role") != boost)
    for p in results:
        p["_display_name"] = display_name(p)
    return render_template("parties/_search_results.html", parties=results[:10])


@parties_bp.route("/mandataire-search")
@login_required
def mandataire_search() -> str:
    """Search for a mandataire candidate.

    Restricted to personnes physiques (type=individual) of the same
    contact_role as the partie being represented. The current partie is
    excluded from results (no self-reference).
    """
    q = request.args.get("mandataire_query", "").strip() or request.args.get("q", "").strip()
    role = request.args.get("contact_role", "").strip()
    exclude_raw = request.args.get("exclude", "") or ""
    exclude_ids = {eid.strip() for eid in exclude_raw.split(",") if eid.strip()}

    if role not in VALID_CONTACT_ROLES:
        return render_template(
            "parties/_mandataire_search_results.html",
            parties=[],
            message="Sélectionnez d'abord un rôle.",
        )

    results = list_parties(
        type_filter="individual",
        role_filter=role,
        search=q or None,
    )
    if exclude_ids:
        results = [p for p in results if p.get("id") not in exclude_ids]
    for p in results:
        p["_display_name"] = display_name(p)
    return render_template(
        "parties/_mandataire_search_results.html",
        parties=results[:10],
    )


# ── Detail ────────────────────────────────────────────────────────────────


def _compliance_signer() -> str:
    """« Me X » — le nom du juriste, sans dupliquer une civilité présente."""
    nom = (cabinet_dict().get("nom") or "").strip()
    titre, _, reste = nom.partition(" ")
    if not nom or (reste and civilite.canonical_prefix(titre) == "Me"):
        return nom
    return f"Me {nom}"


_KYC_CHECKS = (("identite", kyc.FIELD_IDENTITY),
               ("conflit", kyc.FIELD_CONFLICT))
_KYC_FIELD_BY_SLUG = dict(_KYC_CHECKS)
_KYC_BADGES = {
    "identifié": "bg-blue-100 text-blue-700",
    "vérifié": "bg-green-100 text-green-700",
    "non_vérifié": "bg-orange-100 text-orange-700",
    "conflit_détecté": "bg-red-100 text-red-700",
}
_KYC_PRESUMED_BADGE = "bg-amber-100 text-amber-700"
# Keep red conflict alarm badge even when presumed (never soften a conflict warning to amber).
_KYC_PRESUMED_KEEPS_ITS_BADGE = frozenset({"conflit_détecté"})


def _kyc_day(value) -> str:
    local = to_mtl(value) if value else None
    return format_date_fr(local.date()) if local else ""


def _kyc_view(partie: dict) -> dict:
    """Build per-check compliance badge, label, and attribution (never attribute presumed items to lawyer)."""
    signer = _compliance_signer()
    by = f" par {signer}" if signer else ""
    view: dict = {}
    for slug, field in _KYC_CHECKS:
        status = kyc.stored_status(partie, field)
        presumed = kyc.is_presumed(partie, field)
        label = kyc.STATUS_LABELS.get(status, status)
        badge = _KYC_BADGES.get(status, "bg-gray-100 text-gray-600")
        if presumed:
            label = f"{label} (présumé)"
            if status not in _KYC_PRESUMED_KEEPS_ITS_BADGE:
                badge = _KYC_PRESUMED_BADGE
        inscribed = _kyc_day(partie.get(kyc.date_key(field)))
        attribution = ""
        if status in kyc.DECIDED[field]:
            if presumed:
                attribution = (
                    f"inscrit par Claude le {inscribed} — à confirmer"
                    if inscribed else "inscrit par Claude — à confirmer"
                )
            elif kyc.source_of(partie, field) == kyc.SOURCE_MCP:
                confirmed = _kyc_day(partie.get(kyc.confirmed_at_key(field)))
                attribution = (
                    f"confirmé le {confirmed}{by}" if confirmed
                    else f"confirmé{by}"
                )
                if inscribed:
                    attribution += f" (inscrit par Claude le {inscribed})"
            elif inscribed:
                attribution = f"le {inscribed}{by}"
        view[slug] = {
            "slug": slug,
            "field": field,
            "status": status,
            "label": label,
            "badge": badge,
            "presumed": presumed,
            "attribution": attribution,
            "notes": str(partie.get(kyc.notes_key(field)) or ""),
        }
    return view


def _trust_card_url(dossier_id: str, client_id: str) -> str:
    if "trust.card" in current_app.view_functions:
        return url_for("trust.card", dossier_id=dossier_id, client_id=client_id)
    return f"/fideicommis/carte/{dossier_id}/{client_id}"


def _client_financial_situation(partie_id: str, is_client_role: bool) -> dict:
    """Fail-closed financial summary for a client's detail card."""
    out: dict[str, Any] = {
        "visible": is_client_role,
        "dossiers_available": True,
        "has_client_dossiers": False,
        "trust_available": True,
        "trust_total_cents": 0,
        "trust_total_display": format_cents_fr(0),
        "trust_cards": [],
        "billing_available": True,
        "fees_billed_cents": 0,
        "fees_billed_display": format_cents_fr(0),
        "unpaid_cents": 0,
        "unpaid_display": format_cents_fr(0),
        "wip_available": True,
        "unbilled_hours": 0.0,
        "unbilled_time_cents": 0,
        "unbilled_time_display": format_cents_fr(0),
        "unbilled_expenses_cents": 0,
        "unbilled_expenses_display": format_cents_fr(0),
        "unbilled_total_cents": 0,
        "unbilled_total_display": format_cents_fr(0),
    }
    try:
        strict_dossiers = list_dossiers_for_partie_strict(partie_id)
    except Exception as exc:
        log_unexpected(
            "client financial situation: dossiers read failed",
            exc_info=False,
            partie_id=partie_id,
            error_type=type(exc).__name__,
        )
        out["dossiers_available"] = False
        return out

    client_dossiers = [
        d for d in strict_dossiers
        if partie_id in (d.get("client_ids") or [])
    ]
    if not client_dossiers and not is_client_role:
        return out

    out["visible"] = True
    out["has_client_dossiers"] = bool(client_dossiers)
    client_dossiers.sort(
        key=lambda d: str(d.get("file_number") or ""), reverse=True
    )
    trust_cards = []
    trust_total = 0
    dossier_ids = []
    for d in client_dossiers:
        did = str(d.get("id") or "")
        if did:
            dossier_ids.append(did)
    try:
        for d in client_dossiers:
            did = str(d.get("id") or "")
            if not did:
                continue
            raw_map = d.get("trust_balance_by_client")
            if raw_map is None:
                book = 0
            elif not isinstance(raw_map, dict):
                raise TypeError("invalid trust_balance_by_client")
            elif partie_id not in raw_map:
                book = 0
            else:
                raw_val = raw_map[partie_id]
                if raw_val is None or isinstance(raw_val, bool):
                    raise TypeError("invalid client trust balance")
                book = int(raw_val)
            trust_total += book
            trust_cards.append({
                "dossier_id": did,
                "file_number": d.get("file_number", ""),
                "title": d.get("title", ""),
                "book_cents": book,
                "book_display": format_cents_fr(book),
                "card_url": _trust_card_url(did, partie_id),
            })
        out["trust_total_cents"] = trust_total
        out["trust_total_display"] = format_cents_fr(trust_total)
        out["trust_cards"] = trust_cards
    except Exception as exc:
        log_unexpected(
            "client financial situation: trust balance read failed",
            exc_info=False,
            partie_id=partie_id,
            error_type=type(exc).__name__,
        )
        out["trust_available"] = False
        out["trust_cards"] = []

    from models import expense as expense_model
    from models import invoice as invoice_model
    from models import time_entry as time_entry_model

    try:
        invoices = invoice_model.list_client_invoices_strict(partie_id, dossier_ids)
        fees_billed = sum(
            int(inv.get("subtotal_fees") or 0)
            for inv in invoices
            if inv.get("status") in invoice_model.REVENUE_STATUSES
        )
        unpaid = sum(
            invoice_model.balance_of(inv)
            for inv in invoices
            if inv.get("status") in invoice_model._ISSUED_STATUSES
        )
        out["fees_billed_cents"] = fees_billed
        out["fees_billed_display"] = format_cents_fr(fees_billed)
        out["unpaid_cents"] = unpaid
        out["unpaid_display"] = format_cents_fr(unpaid)
    except Exception as exc:
        log_unexpected(
            "client financial situation: invoices read failed",
            exc_info=False,
            partie_id=partie_id,
            error_type=type(exc).__name__,
        )
        out["billing_available"] = False

    try:
        total_hours = 0.0
        total_time_cents = 0
        total_exp_cents = 0
        for did in dossier_ids:
            for te in time_entry_model.get_unbilled_time_entries_strict(did):
                total_hours += float(te.get("hours") or 0)
                total_time_cents += int(te.get("amount") or 0)
            for ex in expense_model.get_unbilled_expenses_strict(did):
                total_exp_cents += int(ex.get("amount") or 0)
        out["unbilled_hours"] = round(total_hours, 1)
        out["unbilled_time_cents"] = total_time_cents
        out["unbilled_time_display"] = format_cents_fr(total_time_cents)
        out["unbilled_expenses_cents"] = total_exp_cents
        out["unbilled_expenses_display"] = format_cents_fr(total_exp_cents)
        out["unbilled_total_cents"] = total_time_cents + total_exp_cents
        out["unbilled_total_display"] = format_cents_fr(total_time_cents + total_exp_cents)
    except Exception as exc:
        log_unexpected(
            "client financial situation: wip read failed",
            exc_info=False,
            partie_id=partie_id,
            error_type=type(exc).__name__,
        )
        out["wip_available"] = False

    return out


@parties_bp.route("/<partie_id>")
@login_required
def partie_detail(partie_id: str) -> str:
    """Render the partie detail page."""
    partie = get_partie(partie_id)
    if not partie:
        return render_template(
            "parties/list.html",
            parties=[],
            role_filter="",
            search="",
            role_labels=ROLE_LABELS,
            valid_roles=VALID_CONTACT_ROLES,
            error="Contact introuvable.",
        )

    partie["_display_name"] = display_name(partie)
    partie["_nom_entete"] = formal_name(partie)
    partie["_occupation_label"] = occupations.occupation_label(
        partie.get("occupation", ""))
    partie["_organization_label"] = occupations.organization_label(
        partie.get("occupation", ""))
    partie["_quick_phone"] = selected_phone(partie)
    partie["_quick_email"] = selected_email(partie)
    partie["_poste"] = fold_job_role(
        civilite.as_text(partie.get("job_title", "")),
        civilite.as_text(partie.get("job_role", "")))
    dossiers = list_dossiers_for_partie(partie_id)
    mandataires = _hydrate_mandataires(partie.get("mandataires"))
    conformite_kyc = partie.get("contact_role") == "client" or any(
        partie_id in (d.get("client_ids") or []) for d in dossiers
    )
    preuves = _id_proofs_view(partie_id, conformite_kyc)
    preuves["ouvert"] = preuves["visible"] and request.args.get("gerer") == "1"
    fiche_fournisseur = None
    if partie.get("contact_role") in contact_roles.PAYEE_ROLES:
        categorie = partie.get("categorie_depense_defaut") or ""
        fiche_fournisseur = [
            ("N° de TPS", format_tax_number(partie.get("numero_tps", ""))),
            ("N° de TVQ", format_tax_number(partie.get("numero_tvq", ""))),
            ("Catégorie de dépense habituelle",
             ADMIN_CATEGORY_LABELS.get(categorie, categorie)),
            ("N° de compte du cabinet",
             partie.get("numero_compte_fournisseur", "")),
        ]
    situation_financiere = _client_financial_situation(
        partie_id, partie.get("contact_role") == "client"
    )
    return render_template(
        "parties/detail.html",
        partie=partie,
        fiche_fournisseur=fiche_fournisseur,
        situation_financiere=situation_financiere,
        conformite_kyc=conformite_kyc,
        preuves=preuves,
        preuves_config=_id_proofs_config(partie_id, preuves["ouvert"]),
        kyc_view=_kyc_view(partie),
        message=sanitize(request.args.get("message", ""), max_length=300),
        # Max 600 chars so delete refusals naming up to three linked contacts stay intact.
        erreur=sanitize(request.args.get("erreur", ""), max_length=600),
        role_labels=ROLE_LABELS,
        mandataires=mandataires,
        mandataire_kind_labels=MANDATAIRE_KIND_LABELS,
        dossiers=dossiers,
        dossier_status_labels=DOSSIER_STATUS_LABELS,
        dossier_domaine_labels=DOSSIER_DOMAINE_LABELS,
    )


# ── Create ────────────────────────────────────────────────────────────────


@parties_bp.route("/new")
@login_required
def partie_new() -> str:
    """Render the empty partie form."""
    return render_template(
        "parties/form.html",
        partie=None,
        errors=[],
        role_labels=ROLE_LABELS,
        mandataires=[],
        mandataire_kind_labels=MANDATAIRE_KIND_LABELS,
        **_form_context(None),
    )


@parties_bp.route("/", methods=["POST"])
@login_required
def partie_create() -> str:
    """Handle new partie form submission."""
    data = _form_data()
    partie, errors = create_partie(data, kyc_source=kyc.SOURCE_JURISTE)

    if errors:
        return render_template(
            "parties/form.html",
            partie=data,
            errors=errors,
            role_labels=ROLE_LABELS,
            mandataires=_hydrate_mandataires(data.get("mandataires")),
            mandataire_kind_labels=MANDATAIRE_KIND_LABELS,
            kyc_presumed=_kyc_presumed(None),
            **_form_context(data),
        )

    apres_ecriture_contact(partie)

    return redirect_after_post(
        url_for("parties.partie_detail", partie_id=partie["id"]))


# ── Edit ──────────────────────────────────────────────────────────────────


@parties_bp.route("/<partie_id>/edit")
@login_required
def partie_edit(partie_id: str) -> str:
    """Render the edit form pre-filled with partie data."""
    partie = get_partie(partie_id)
    if not partie:
        return redirect(url_for("parties.partie_list"))

    return render_template(
        "parties/form.html",
        partie=partie,
        errors=[],
        role_labels=ROLE_LABELS,
        mandataires=_hydrate_mandataires(partie.get("mandataires")),
        mandataire_kind_labels=MANDATAIRE_KIND_LABELS,
        kyc_presumed=_kyc_presumed(partie),
        is_dossier_client=_is_dossier_client(partie_id),
        **_form_context(partie),
    )


@parties_bp.route("/<partie_id>", methods=["POST"])
@login_required
def partie_update(partie_id: str) -> str:
    """Handle edit form submission."""
    expected = edit_conflict.submitted_etag()
    data = _form_data()
    # Unchanged presumed KYC status preserves its MCP provenance; only « Confirmer » or change decides it.
    partie, errors = update_partie(
        partie_id, data, expected_etag=expected,
        kyc_source=kyc.SOURCE_JURISTE)

    if errors:
        errors, conflict, data["etag"] = edit_conflict.resolve_refusal(
            errors,
            submitted=expected,
            reread=lambda: get_partie(partie_id),
            compare_url=url_for("parties.partie_detail", partie_id=partie_id),
        )
        data["id"] = partie_id
        stored = get_partie(partie_id)
        if "contact_role" not in data:
            data["contact_role"] = (stored or {}).get("contact_role", "")
        for key in SUPPLIER_RECORD_FIELDS:
            if key not in data:
                data[key] = (stored or {}).get(key, "")
        return render_template(
            "parties/form.html",
            partie=data,
            errors=errors,
            conflict=conflict,
            role_labels=ROLE_LABELS,
            mandataires=_hydrate_mandataires(data.get("mandataires")),
            mandataire_kind_labels=MANDATAIRE_KIND_LABELS,
            kyc_presumed=_kyc_presumed(stored),
            is_dossier_client=_is_dossier_client(partie_id),
            **_form_context(data),
        )

    apres_ecriture_contact(partie)

    return redirect_after_post(
        url_for("parties.partie_detail", partie_id=partie_id))


@parties_bp.route("/<partie_id>/conformite/<check>/confirmer", methods=["POST"])
@login_required
def kyc_confirm(partie_id: str, check: str) -> Response:
    """Confirm a presumed compliance check against its rendered ``expected_etag``."""
    field = _KYC_FIELD_BY_SLUG.get(check)
    if field is None or not partie_id.strip():
        return redirect(url_for("parties.partie_list"))
    expected = edit_conflict.submitted_etag()
    _doc, errors = confirm_kyc_status(
        partie_id, field, par=kyc.SOURCE_JURISTE, expected_etag=expected)
    if errors:
        if errors == [PARTIE_NOT_FOUND]:
            return redirect_after_post(url_for("parties.partie_list"))
        erreur = (
            "La fiche a changé depuis son affichage — rien n'a été confirmé. "
            "Relisez-la, puis confirmez de nouveau."
            if concurrency.is_stale(errors) else " ".join(errors)
        )
        target = url_for("parties.partie_detail", partie_id=partie_id,
                         erreur=erreur)
    else:
        apres_ecriture_contact(_doc)
        log_partie_event("kyc_confirmed", partie_id, field=field)
        target = url_for("parties.partie_detail", partie_id=partie_id,
                         message="Vérification confirmée.")
    return redirect_after_post(target)


# ── Delete ────────────────────────────────────────────────────────────────


@parties_bp.route("/<partie_id>/delete", methods=["POST"])
@login_required
def partie_delete(partie_id: str) -> str:
    """Delete a partie and redirect to the list."""
    existing = get_partie(partie_id)
    success, error = delete_partie(partie_id)

    if success:
        apres_suppression_contact(partie_id)
        record_deletion(
            "partie", partie_id,
            title=display_name(existing) if existing else "",
            status=(existing or {}).get("contact_role", ""),
        )

    if success or error == PARTIE_NOT_FOUND:
        target = url_for("parties.partie_list")
    else:
        target = url_for(
            "parties.partie_detail", partie_id=partie_id, erreur=error
        )
    return redirect_after_post(target)


# ── Export ───────────────────────────────────────────────────────────────


# Export derived email/city so organizations (stored in work fields) keep values.
_EXPORT_COLUMNS_CSV = [
    ("_display_name", "Nom"),
    ("contact_role", "Rôle"),
    ("_courriel", "Courriel"),
    ("phone_cell", "Cellulaire"),
    ("phone_work", "Tél. professionnel"),
    ("organization", "Organisation"),
    ("_ville", "Ville"),
]

_EXPORT_COLUMNS_PDF = [
    ("_display_name", "Nom", 2.0),
    ("contact_role", "Rôle", 1.0),
    ("_courriel", "Courriel", 1.5),
    ("phone_cell", "Cellulaire", 1.0),
    ("phone_work", "Tél. professionnel", 1.0),
    ("organization", "Organisation", 1.5),
    ("_ville", "Ville", 1.0),
]


def _get_export_parties() -> list[dict]:
    """Fetch and pre-process parties for export, respecting current filters."""
    role_filter = _role_filter()
    search = request.args.get("q", "").strip()

    parties = list_parties(
        role_filter=role_filter if role_filter != ALL_ROLES else None,
        search=search or None,
    )
    for p in parties:
        p["_display_name"] = display_name(p)
        p["_ville"] = selected_address(p).get("city", "")
        p["_courriel"] = selected_email(p)
        p["contact_role"] = ROLE_LABELS.get(p.get("contact_role", ""), p.get("contact_role", ""))
    return parties


@parties_bp.route("/export/csv")
@login_required
def export_csv_route() -> Response:
    """Export parties as CSV."""
    from utils.export_csv import export_csv

    rows = _get_export_parties()
    date_str = datetime.now().strftime("%Y-%m-%d")
    return export_csv(
        rows=rows,
        columns=_EXPORT_COLUMNS_CSV,
        filename=f"impliques_{date_str}.csv",
    )


@parties_bp.route("/export/pdf")
@login_required
def export_pdf_route() -> Response:
    """Export parties as PDF report."""
    from utils.export_pdf import export_pdf

    rows = _get_export_parties()
    date_str = datetime.now().strftime("%Y-%m-%d")
    return export_pdf(
        rows=rows,
        columns=_EXPORT_COLUMNS_PDF,
        title="Impliqués",
        filename=f"impliques_{date_str}.pdf",
    )


# ── Preuves d'identité ───────────────────────────────────────────────────
# JSON endpoints keep 4xx/5xx for fetch; form/GET actions redirect to ?gerer=1.
# Logs carry IDs only (never names, storage paths, or upload/signed URLs).

ID_PROOF_RENAMED = "Nom du document modifié."
ID_PROOF_DELETED = "Preuve d'identité supprimée."
_ID_PROOF_FALLBACK = "L'opération n'a pas abouti — rechargez la page."

_ID_PROOF_JSON_STATUS = {
    piece_identite.CODE_FORME: 400,
    piece_identite.CODE_REFUS: 422,
    piece_identite.CODE_INDISPONIBLE: 503,
    piece_identite.CODE_INCERTAIN: 503,
}
_ID_PROOF_RETRY_SECONDS = 2


def _id_proof_day(value: object) -> str:
    if not isinstance(value, datetime):
        return ""
    return format_date_fr(to_mtl(value).date())


def _id_proof_row(proof: dict) -> dict:
    name = proof.get("display_name")
    size = proof.get("file_size")
    return {
        "id": proof.get("id") or "",
        "display_name": (name if isinstance(name, str) and name.strip()
                         else piece_identite.NEUTRAL_NAME),
        "etag": concurrency.etag_of(proof),
        "icone": get_file_icon(proof.get("file_type") or ""),
        "taille": (format_file_size(size)
                   if isinstance(size, int) and not isinstance(size, bool)
                   else ""),
        "jour": _id_proof_day(proof.get("created_at")),
    }


def _id_proofs_view(partie_id: str, conformite_kyc: bool) -> dict:
    """Build proof-of-identity view context (``liste`` avoids dict ``items`` clash in Jinja)."""
    listing = piece_identite.list_proofs(partie_id)
    liste = ([_id_proof_row(proof) for proof in listing.proofs]
             if listing is not None else [])
    return {
        "liste": liste,
        "indisponible": listing is None,
        "tronquee": bool(listing is not None and listing.truncated),
        "tronquee_texte": piece_identite.TRUNCATED_NOTICE,
        "detenues": bool(liste),
        "visible": bool(conformite_kyc or liste),
        "ouvert": False,
        "accept": piece_identite.ACCEPT,
        "consignes": piece_identite.UPLOAD_HINT,
        "nom_max": piece_identite.DISPLAY_NAME_MAX,
    }


def _id_proofs_config(partie_id: str, ouvert: bool) -> dict:
    return {
        "ouvert": bool(ouvert),
        "televersement": url_for("parties.id_proof_session",
                                 partie_id=partie_id),
        "finaliser": url_for("parties.id_proof_finalize",
                             partie_id=partie_id),
        "suivant": url_for("parties.partie_detail", partie_id=partie_id,
                           gerer="1", _anchor="preuves-identite"),
        "fiche": url_for("parties.partie_detail", partie_id=partie_id,
                         _anchor="preuves-identite"),
        "incertain": piece_identite.FILING_UNCERTAIN,
    }


def _back_to_proofs(partie_id: str, *, message: str = "",
                    erreur: str = "") -> Response:
    params = {"gerer": "1"}
    if message:
        params["message"] = message
    if erreur:
        params["erreur"] = erreur
    return redirect_after_post(url_for(
        "parties.partie_detail", partie_id=partie_id,
        _anchor="preuves-identite", **params))


def _id_proof_ids(partie_id: object, proof_id: object = None) -> dict:
    ids = {"partie_id": sanitize_log_value(partie_id)}
    if proof_id is not None:
        ids["proof_id"] = sanitize_log_value(proof_id)
    return ids


def _json_payload() -> dict:
    payload = request.get_json(silent=True)
    return payload if isinstance(payload, dict) else {}


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _json_refusal(outcome) -> Response:
    body = {"erreur": " ".join(outcome.errors) or _ID_PROOF_FALLBACK}
    if outcome.code == piece_identite.CODE_INCERTAIN:
        # Both objects kept so one idempotent retry can settle.
        body["incertain"] = True
    resp = jsonify(body)
    resp.status_code = _ID_PROOF_JSON_STATUS.get(outcome.code, 500)
    if outcome.code == piece_identite.CODE_INCERTAIN:
        resp.headers["Retry-After"] = str(_ID_PROOF_RETRY_SECONDS)
    return resp


@parties_bp.route("/<partie_id>/pieces-identite/televersement",
                  methods=["POST"])
@login_required
def id_proof_session(partie_id: str) -> Response:
    """Open resumable direct upload URL (write capability; never logged)."""
    payload = _json_payload()
    try:
        user_id = storage_identity.request_uid()
    except storage_identity.StorageIdentityUnavailable as exc:
        return jsonify({"erreur": storage_identity.public_message(exc)}), 503
    # Force https in production where TLS terminates upstream so CORS origin matches.
    scheme = "https" if Config.ENV == "production" else (request.scheme or "http")
    outcome = piece_identite.open_proof_upload(
        partie_id, _text(payload.get("name")), payload.get("size"), user_id,
        origin=f"{scheme}://{request.host}",
    )
    if outcome.code == piece_identite.CODE_OK:
        return jsonify({"url": outcome.doc["url"],
                        "objet": outcome.doc["objet"]})
    return _json_refusal(outcome)


@parties_bp.route("/<partie_id>/pieces-identite/finaliser", methods=["POST"])
@login_required
def id_proof_finalize(partie_id: str) -> Response:
    """Attach staged identity proof object to contact."""
    payload = _json_payload()
    try:
        user_id = storage_identity.request_uid()
    except storage_identity.StorageIdentityUnavailable as exc:
        return jsonify({"erreur": storage_identity.public_message(exc)}), 503
    outcome = piece_identite.file_staged_proof(
        _text(payload.get("objet")), partie_id, _text(payload.get("name")),
        user_id,
    )
    if outcome.code not in (piece_identite.CODE_VERSE,
                            piece_identite.CODE_REJOUE):
        return _json_refusal(outcome)
    proof = outcome.doc or {}
    if outcome.code == piece_identite.CODE_VERSE:
        log_partie_event(
            "id_proof_filed", sanitize_log_value(partie_id),
            proof_id=proof.get("id"), file_type=proof.get("file_type"),
            size=proof.get("file_size"),
        )
    return jsonify({
        "ok": True,
        "proof_id": proof.get("id"),
        "suivant": url_for("parties.partie_detail", partie_id=partie_id,
                           gerer="1", _anchor="preuves-identite"),
    })


@parties_bp.route("/<partie_id>/pieces-identite/<proof_id>")
@login_required
def id_proof_consult(partie_id: str, proof_id: str) -> Response:
    """Redirect 302 to a short-lived signed Storage URL."""
    ids = _id_proof_ids(partie_id, proof_id)
    try:
        proof = piece_identite.get_proof_strict(partie_id, proof_id)
    except Exception as exc:
        log_unexpected("id proof: read failed", exc_info=False,
                       error_type=type(exc).__name__, **ids)
        return _back_to_proofs(partie_id,
                               erreur=concurrency.READ_UNAVAILABLE_ERROR)
    if proof is None:
        return _back_to_proofs(partie_id, erreur=piece_identite.PROOF_NOT_FOUND)
    try:
        url = piece_identite.consult_url(partie_id, proof)
    except piece_identite.StoredPathRefused:
        log_unexpected("id proof: stored path refused", exc_info=False, **ids)
        return _back_to_proofs(partie_id, erreur=piece_identite.PATH_REFUSED)
    except piece_identite.ObjectMissing:
        log_unexpected("id proof: object missing", exc_info=False, **ids)
        return _back_to_proofs(partie_id, erreur=piece_identite.OBJECT_MISSING)
    except Exception as exc:
        # Log class name only so object names cannot reach logs.
        log_unexpected("id proof: signing failed", exc_info=False,
                       error_type=type(exc).__name__, **ids)
        return _back_to_proofs(partie_id, erreur=piece_identite.CONSULT_FAILED)
    return redirect(url)


@parties_bp.route("/<partie_id>/pieces-identite/<proof_id>/renommer",
                  methods=["POST"])
@login_required
def id_proof_rename(partie_id: str, proof_id: str) -> Response:
    expected = edit_conflict.submitted_etag()
    outcome = piece_identite.rename_proof(
        partie_id, proof_id, request.form.get("display_name", "").strip(),
        expected_etag=expected,
    )
    if outcome.code == piece_identite.CODE_MODIFIE:
        log_partie_event("id_proof_renamed", sanitize_log_value(partie_id),
                         proof_id=sanitize_log_value(proof_id))
        return _back_to_proofs(partie_id, message=ID_PROOF_RENAMED)
    if outcome.code == piece_identite.CODE_INCHANGE:
        return _back_to_proofs(partie_id)
    return _back_to_proofs(
        partie_id, erreur=" ".join(outcome.errors) or _ID_PROOF_FALLBACK)


@parties_bp.route("/<partie_id>/pieces-identite/<proof_id>/supprimer",
                  methods=["POST"])
@login_required
def id_proof_delete(partie_id: str, proof_id: str) -> Response:
    """Erase proof file and record; log neutral title in write-once deletion audit."""
    expected = edit_conflict.submitted_etag()
    outcome = piece_identite.delete_proof(partie_id, proof_id,
                                          expected_etag=expected)
    if outcome.code == piece_identite.CODE_SUPPRIME:
        record_deletion(
            "piece_identite", partie_id,
            title=piece_identite.NEUTRAL_NAME,
            status=(outcome.doc or {}).get("file_type") or "",
        )
        log_partie_event("id_proof_deleted", sanitize_log_value(partie_id),
                         proof_id=sanitize_log_value(proof_id))
        return _back_to_proofs(partie_id, message=ID_PROOF_DELETED)
    if outcome.code == piece_identite.CODE_DEJA:
        return _back_to_proofs(
            partie_id, message=" ".join(outcome.errors) or ID_PROOF_DELETED)
    return _back_to_proofs(
        partie_id, erreur=" ".join(outcome.errors) or _ID_PROOF_FALLBACK)
