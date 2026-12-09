"""Routes for document templates ("gabarits"), contract models ("modeles"), and docx generation.

Never log field values (client PII) — placeholder names, counts, and IDs only.
"""

import functools
import io
import pathlib
import re

from flask import (
    Blueprint,
    Response,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from markupsafe import escape

from auth import login_required
from models import concurrency
from models.audit_event import record_deletion
from models.doc_template import (
    ACTIVE_KIND_NAMES,
    CATEGORY_LABELS,
    DOCX_MIME,
    GABARIT_LIST_KINDS,
    KIND_LABELS,
    MODELE_KIND,
    SPECIAL_KINDS,
    VALID_CATEGORIES,
    VALID_KINDS,
    VALID_LANGS,
    TemplateReadError,
    clear_active_template,
    create_template,
    delete_template,
    get_active_template,
    get_signed_url,
    get_template,
    get_template_bytes,
    get_version_signed_url,
    has_en,
    is_active,
    is_modele,
    list_templates,
    list_versions,
    restore_template_version,
    set_active_template,
    template_placeholders_for,
    template_version_for,
    update_template,
)
from models.dossier import get_dossier
from models.partie import ROLE_LABELS as PARTIE_ROLE_LABELS
from models.partie import display_name, list_parties
from services import gabarits
from utils import storage_identity
from utils.deadlines import today_mtl
from utils.logging_setup import log_template_event
from utils.markdown_docx import markdown_to_safe_html
from utils.template_fields import classify_placeholders, is_flow_field
from utils.tracing_setup import add_attributes
from routes import edit_conflict
from routes._helpers import dossier_search_fragment, is_htmx, redirect_after_post
from security import sanitize

doc_templates_bp = Blueprint("doc_templates", __name__, url_prefix="/gabarits")
modeles_bp = Blueprint("modeles", __name__, url_prefix="/modeles")

MODELE_NOT_GENERATED = (
    "Un modèle ne se génère pas : téléchargez-le et adaptez-le dans Word."
)


_is_htmx = is_htmx


def _champs_error(message: str) -> str:
    """Return 200 error fragment (htmx swaps 2xx only) preserving #gabarit-champs target."""
    return (
        '<div id="gabarit-champs">'
        f'<div class="text-red-600 text-sm p-3">{escape(message)}</div>'
        "</div>"
    )


# Flow label per SPECIAL_KINDS.
FLOW_SOURCES_FR = {
    "note_honoraires": "la facture",
    "note_credit": "la radiation et sa facture",
    "avis_interets": "l'avis d'intérêts et sa facture",
    "note": "la note",
}


def _template_context() -> dict:
    return {
        "valid_categories": VALID_CATEGORIES,
        "category_labels": CATEGORY_LABELS,
        "kind_labels": KIND_LABELS,
        "special_kinds": SPECIAL_KINDS,
        "modele_kind": MODELE_KIND,
    }


def _signer() -> str:
    return str(session.get("email") or "")


def _detail_redirect(template_id: str, *, message: str = "",
                     erreur: str = "") -> Response:
    params = {}
    if message:
        params["message"] = message
    if erreur:
        params["erreur"] = erreur
    return redirect_after_post(url_for(
        "doc_templates.template_detail", template_id=template_id, **params))


_ACTIVATE_STALE = (
    "Ce gabarit a été modifié depuis l'affichage de la page. Rien n'a été "
    "désigné : relisez-le ci-dessous, puis désignez-le de nouveau."
)
_WITHDRAW_STALE = (
    "Ce gabarit a été modifié depuis l'affichage de la page. Sa désignation "
    "n'a PAS été retirée : relisez-le ci-dessous, puis recommencez."
)
_RESTORE_STALE = (
    "Ce gabarit a été modifié depuis l'affichage de la page. Rien n'a été "
    "rétabli : relisez ses versions ci-dessous, puis recommencez."
)


def _kind_from_form(form) -> str:
    """Read template kind radio, falling back to legacy ``is_note_honoraires`` checkbox."""
    kind = (form.get("kind") or "").strip()
    if kind in VALID_KINDS:
        return kind
    return "note_honoraires" if form.get("is_note_honoraires") else "gabarit"


# ── Lifecycle ───────────────────────────────────────────────────────────

@doc_templates_bp.route("/")
@login_required
def template_list() -> str:
    category = request.args.get("category", "").strip() or None
    search = request.args.get("q", "").strip() or None
    templates = list_templates(
        category=category, search=search, kinds=GABARIT_LIST_KINDS)
    ctx = _template_context()
    ctx.update(
        templates=templates,
        section="gabarits",
        category_filter=category or "",
        search_query=search or "",
    )
    if _is_htmx():
        return render_template("gabarits/_template_rows.html", **ctx)
    return render_template("gabarits/list.html", **ctx)


GUIDE_PATH = pathlib.Path(__file__).resolve().parent.parent / "GABARITS_PLACEHOLDERS.md"


# Linear patterns on already-sanitized ``<code>`` markup.
_GUIDE_CODE = re.compile(r"<code>([^<]*)</code>")
_GUIDE_BREAK = re.compile(r"([._])")


def _guide_presentation(html: str) -> str:
    html = _GUIDE_CODE.sub(
        lambda m: "<code>" + _GUIDE_BREAK.sub(r"\1<wbr>", m.group(1)) + "</code>",
        html)
    return (html.replace("<table>", '<div class="overflow-x-auto"><table>')
                .replace("</table>", "</table></div>"))


@functools.lru_cache(maxsize=1)
def _guide_html() -> str:
    return _guide_presentation(
        markdown_to_safe_html(GUIDE_PATH.read_text(encoding="utf-8")))


@doc_templates_bp.route("/aide")
@login_required
def template_guide() -> str:
    return render_template("gabarits/aide.html", guide_html=_guide_html())


@modeles_bp.route("/")
@login_required
def modele_list() -> str:
    """List contract models (``modele`` kind) without gabarit category filtering."""
    search = request.args.get("q", "").strip() or None
    templates = list_templates(search=search, kinds=(MODELE_KIND,))
    ctx = _template_context()
    ctx.update(
        templates=templates,
        section="modeles",
        category_filter="",
        search_query=search or "",
    )
    if _is_htmx():
        return render_template("gabarits/_template_rows.html", **ctx)
    return render_template("gabarits/list.html", **ctx)


@doc_templates_bp.route("/new")
@login_required
def template_new() -> str:
    """Render upload form with optional ``?kind=`` preselection."""
    kind = request.args.get("kind", "").strip()
    prefill = None
    if kind == MODELE_KIND:
        prefill = {"kind": MODELE_KIND, "category": "autre"}
    elif kind in VALID_KINDS:
        prefill = {"kind": kind}
    ctx = _template_context()
    ctx.update(template=prefill, errors=[])
    return render_template("gabarits/form.html", **ctx)


def _read_lang(raw: object) -> str | None:
    val = str(raw or "fr").strip().lower() or "fr"
    return val if val in VALID_LANGS else None


def _file_with_size(field_name: str):
    f = request.files.get(field_name)
    if not f or not f.filename:
        return None, "", 0
    f.seek(0, 2)
    size = f.tell()
    f.seek(0)
    return f, f.filename, size


@doc_templates_bp.route("/", methods=["POST"])
@login_required
def template_create() -> Response | str:
    metadata = {
        "name": request.form.get("name", "").strip(),
        "description": request.form.get("description", "").strip(),
        "category": request.form.get("category", "autre").strip(),
        "kind": _kind_from_form(request.form),
    }
    file, filename, file_size = _file_with_size("file")
    if file is None:
        ctx = _template_context()
        ctx.update(
            template=metadata, errors=["Veuillez sélectionner un fichier .docx."]
        )
        return render_template("gabarits/form.html", **ctx)

    en_file, en_filename, en_file_size = _file_with_size("en_file")
    try:
        user_id = storage_identity.request_uid()
    except storage_identity.StorageIdentityUnavailable as exc:
        template, errors = None, [storage_identity.public_message(exc)]
    else:
        create_kw = {}
        if en_file is not None:
            create_kw.update(
                en_file_stream=en_file,
                en_filename=en_filename,
                en_file_size=en_file_size,
            )
        template, errors = create_template(
            file_stream=file,
            filename=filename,
            file_size=file_size,
            metadata=metadata,
            user_id=user_id,
            **create_kw,
        )
    if errors:
        ctx = _template_context()
        ctx.update(template=metadata, errors=errors)
        return render_template("gabarits/form.html", **ctx)

    log_template_event(
        "template_uploaded",
        template_id=template["id"],
        placeholder_count=len(template.get("placeholders", [])),
        warning_count=len(template.get("validation_warnings", [])),
    )
    return redirect_after_post(url_for(
        "doc_templates.template_detail", template_id=template["id"]))


def _designation_context(template: dict) -> dict:
    """Return active designation state for special template kinds."""
    kind = template.get("kind") or "gabarit"
    ctx = {
        "special": kind in SPECIAL_KINDS,
        "designated": is_active(template),
        "designated_other": None,
        "designation_unreadable": False,
        "active_kind_name": ACTIVE_KIND_NAMES.get(kind, ""),
    }
    if ctx["special"] and not ctx["designated"]:
        try:
            ctx["designated_other"] = get_active_template(kind)
        except TemplateReadError:
            ctx["designation_unreadable"] = True
    return ctx


def _classify_inventory(placeholders: list[str], kind: str) -> dict:
    classification = classify_placeholders(placeholders)
    flow = {n for n in classification.passthrough if is_flow_field(n, kind)}
    return {
        "auto": [n for n in placeholders if n in classification.auto],
        "manual": classification.manual,
        "flow": [n for n in classification.passthrough if n in flow],
        "passthrough": [n for n in classification.passthrough if n not in flow],
    }


@doc_templates_bp.route("/<template_id>")
@login_required
def template_detail(template_id: str) -> Response | str:
    template = get_template(template_id)
    if not template:
        return redirect(url_for("doc_templates.template_list"))
    # Re-classify on display so stale stored field lists never mislead.
    kind = template.get("kind") or "gabarit"
    inv_fr = _classify_inventory(template.get("placeholders", []), kind)
    en_present = has_en(template)
    inv_en = (
        _classify_inventory(template.get("en_placeholders", []), kind)
        if en_present
        else {"auto": [], "manual": [], "flow": [], "passthrough": []}
    )
    ctx = _template_context()
    ctx.update(
        template=template,
        has_en=en_present,
        auto_fields=inv_fr["auto"],
        manual_fields=inv_fr["manual"],
        flow_fields=inv_fr["flow"],
        flow_source=FLOW_SOURCES_FR.get(kind, ""),
        passthrough_fields=inv_fr["passthrough"],
        en_auto_fields=inv_en["auto"],
        en_manual_fields=inv_en["manual"],
        en_flow_fields=inv_en["flow"],
        en_passthrough_fields=inv_en["passthrough"],
        versions=list_versions(template_id),
        en_versions=list_versions(template_id, lang="en") if en_present else [],
        current_version=int(template.get("version") or 1),
        en_current_version=int(template.get("en_version") or 0),
        erreur=sanitize(request.args.get("erreur", ""), max_length=300),
        message=sanitize(request.args.get("message", ""), max_length=300),
        **_designation_context(template),
    )
    return render_template("gabarits/detail.html", **ctx)


@doc_templates_bp.route("/<template_id>/edit")
@login_required
def template_edit(template_id: str) -> Response | str:
    template = get_template(template_id)
    if not template:
        return redirect(url_for("doc_templates.template_list"))
    ctx = _template_context()
    ctx.update(template=template, errors=[], edit_mode=True)
    return render_template("gabarits/form.html", **ctx)


@doc_templates_bp.route("/<template_id>", methods=["POST"])
@login_required
def template_update(template_id: str) -> Response | str:
    existing = get_template(template_id)
    if not existing:
        return redirect(url_for("doc_templates.template_list"))

    data = {
        "name": request.form.get("name", "").strip(),
        "description": request.form.get("description", "").strip(),
        "category": request.form.get("category", "autre").strip(),
        "kind": _kind_from_form(request.form),
    }
    file_stream, filename, file_size = _file_with_size("file")
    en_stream, en_filename, en_file_size = _file_with_size("en_file")
    if file_stream is None:
        filename = None
        file_size = None

    submitted = edit_conflict.submitted_etag()
    update_kw = {}
    if en_stream is not None:
        update_kw.update(
            en_file_stream=en_stream,
            en_filename=en_filename,
            en_file_size=en_file_size,
        )
    template, errors, changed = update_template(
        template_id,
        data,
        file_stream=file_stream,
        filename=filename,
        file_size=file_size,
        expected_etag=submitted,
        **update_kw,
    )
    if errors:
        errors, conflict, etag = edit_conflict.resolve_refusal(
            errors,
            submitted=submitted,
            reread=lambda: get_template(template_id),
            compare_url=url_for(
                "doc_templates.template_detail", template_id=template_id),
            # Browsers do not restore <input type="file"> on form re-render.
            note=("Le fichier choisi n'a pas été conservé : sélectionnez-le "
                  "de nouveau." if (file_stream is not None or en_stream is not None) else ""),
        )
        if conflict:
            log_template_event("template_edit_conflict", template_id=template_id)
        ctx = _template_context()
        merged = {**existing, **data, "etag": etag}
        ctx.update(template=merged, errors=errors, conflict=conflict,
                   edit_mode=True)
        return render_template("gabarits/form.html", **ctx)

    version_before = int(existing.get("version") or 1)
    version_after = int(template.get("version") or 1)
    en_before = int(existing.get("en_version") or 0)
    en_after = int(template.get("en_version") or 0)
    file_replaced = file_stream is not None and version_after != version_before
    en_replaced = en_stream is not None and en_after != en_before
    if changed:
        log_template_event(
            "template_updated",
            template_id=template_id,
            file_replaced=file_replaced or en_replaced,
            version=version_after,
        )
    params = {}
    if (file_stream is not None and not file_replaced) or (en_stream is not None and not en_replaced):
        params["message"] = (
            "Le fichier envoyé est identique au fichier en vigueur : aucune "
            "nouvelle version n'a été créée."
        )
    return redirect_after_post(url_for(
        "doc_templates.template_detail", template_id=template_id, **params))


@doc_templates_bp.route("/<template_id>/delete", methods=["POST"])
@login_required
def template_delete(template_id: str) -> Response | str:
    existing = get_template(template_id)
    success, error = delete_template(template_id)
    if success:
        log_template_event("template_deleted", template_id=template_id)
        record_deletion(
            "doc_template", template_id,
            title=(existing or {}).get("name", ""),
            status=(existing or {}).get("category", ""),
        )
        if is_modele(existing):
            return redirect_after_post(url_for("modeles.modele_list"))
        return redirect_after_post(url_for("doc_templates.template_list"))
    return _detail_redirect(template_id, erreur=error)


# Signing failures and missing files are indistinguishable to the caller.
_DOWNLOAD_FAILED = (
    "Le fichier n'a pas pu être téléchargé : il est introuvable, ou le lien "
    "de téléchargement n'a pas pu être créé. Réessayez dans un instant."
)


@doc_templates_bp.route("/<template_id>/download")
@login_required
def template_download(template_id: str) -> Response | str:
    lang = _read_lang(request.args.get("lang"))
    if lang is None:
        return _detail_redirect(template_id, erreur="Langue invalide.")
    url = get_signed_url(template_id, **({"lang": "en"} if lang == "en" else {}))
    if not url:
        return _detail_redirect(template_id, erreur=_DOWNLOAD_FAILED)
    return redirect(url)


@doc_templates_bp.route("/<template_id>/activer", methods=["POST"])
@login_required
def template_activate(template_id: str) -> Response:
    """Designate this template as active for its special kind (lawyer-only web action)."""
    expected = edit_conflict.submitted_etag()
    template, errors = set_active_template(
        template_id, par=_signer(), expected_etag=expected
    )
    if errors:
        if concurrency.is_stale(errors):
            current = get_template(template_id)
            if is_active(current):
                return _detail_redirect(template_id, message=(
                    "Ce gabarit est déjà le gabarit actif des « "
                    f"{ACTIVE_KIND_NAMES.get(current.get('kind'), '')} » : "
                    "rien n'a été modifié."
                ))
            errors = [_ACTIVATE_STALE]
        return _detail_redirect(template_id, erreur=errors[0])
    kind = template.get("kind", "")
    log_template_event("template_activated", template_id=template_id, kind=kind)
    return _detail_redirect(template_id, message=(
        f"Ce gabarit est désormais le gabarit actif des "
        f"« {ACTIVE_KIND_NAMES.get(kind, kind)} »."
    ))


@doc_templates_bp.route("/<template_id>/retirer-designation", methods=["POST"])
@login_required
def template_deactivate(template_id: str) -> Response:
    """Clear active designation for this template (lawyer-only web action)."""
    expected = edit_conflict.submitted_etag()
    template, errors = clear_active_template(template_id, expected_etag=expected)
    if errors:
        if concurrency.is_stale(errors):
            current = get_template(template_id)
            if current and not is_active(current):
                return _detail_redirect(template_id, message=(
                    "Ce gabarit n'est déjà plus le gabarit actif de son "
                    "type : rien n'a été modifié."
                ))
            errors = [_WITHDRAW_STALE]
        return _detail_redirect(template_id, erreur=errors[0])
    kind = template.get("kind", "")
    log_template_event("template_deactivated", template_id=template_id,
                       kind=kind)
    name = ACTIVE_KIND_NAMES.get(kind, kind)
    return _detail_redirect(template_id, message=(
        f"Ce gabarit n'est plus le gabarit actif des « {name} ». Aucun "
        f"gabarit « {name} » n'est désigné : cette génération est refusée "
        "jusqu'à ce que vous en désigniez un autre."
    ))


@doc_templates_bp.route(
    "/<template_id>/versions/<int:version>/retablir", methods=["POST"]
)
@login_required
def template_version_restore(template_id: str, version: int) -> Response:
    """Restore an older version by appending a new version (history is append-only)."""
    lang = _read_lang(request.form.get("lang") or request.args.get("lang"))
    if lang is None:
        return _detail_redirect(template_id, erreur="Langue invalide.")
    expected = edit_conflict.submitted_etag()
    restore_kw = {"lang": "en"} if lang == "en" else {}
    template, errors, changed = restore_template_version(
        template_id, version, par=_signer(), expected_etag=expected, **restore_kw
    )
    if errors:
        if concurrency.is_stale(errors):
            errors = [_RESTORE_STALE]
        return _detail_redirect(template_id, erreur=errors[0])
    if not changed:
        return _detail_redirect(template_id, message=(
            f"La version {version} est identique au fichier en vigueur : "
            "rien n'a été rétabli."
        ))
    new_version = template_version_for(template, lang)
    log_template_event(
        "template_version_restored", template_id=template_id,
        restored_from=version, version=new_version,
    )
    label_lang = " (EN)" if lang == "en" else ""
    return _detail_redirect(template_id, message=(
        f"La version {version}{label_lang} a été rétablie : elle est maintenant la "
        f"version {new_version} du gabarit."
    ))


@doc_templates_bp.route("/<template_id>/versions/<int:version>/download")
@login_required
def template_version_download(template_id: str, version: int) -> Response:
    lang = _read_lang(request.args.get("lang"))
    if lang is None:
        return _detail_redirect(template_id, erreur="Langue invalide.")
    url = get_version_signed_url(
        template_id, version, **({"lang": "en"} if lang == "en" else {})
    )
    if not url:
        return _detail_redirect(template_id, erreur=_DOWNLOAD_FAILED)
    return redirect(url)


# ── Search endpoints (HTMX autocomplete) ────────────────────────────────

def _modal_reload_url(dossier_id: str) -> str:
    return url_for("doc_templates.generate_modal", set_dossier_id=dossier_id)


@doc_templates_bp.route("/dossier-search")
@login_required
def dossier_search() -> str:
    """Autocomplete for the generation popup: rows re-render the modal."""

    def _row(d: dict) -> str:
        url = escape(_modal_reload_url(d["id"]))
        file_number = escape(d.get("file_number", ""))
        title = escape(d.get("title", ""))
        return (
            f'<li><button type="button"'
            f' class="w-full text-left px-3 py-2 cursor-pointer hover:bg-gray-50 text-sm"'
            f' hx-get="{url}" hx-target="#gabarit-modal" hx-swap="innerHTML"'
            f' hx-include=".gabarit-ctx,.gabarit-slot">'
            f'  <span class="font-medium text-gray-900">{file_number}</span>'
            f'  <span class="text-gray-500 ml-1">{title}</span>'
            f'</button></li>'
        )

    return dossier_search_fragment(
        request.args.get("q", ""),
        _row,
        list_class=(
            "border border-gray-200 rounded-lg overflow-hidden "
            "divide-y divide-gray-100 bg-white max-h-48 overflow-y-auto"
        ),
    )


@doc_templates_bp.route("/partie-search")
@login_required
def partie_search() -> str:
    """Autocomplete for a partie slot (defaults to ``destinataire``)."""
    q = request.args.get("q", "").strip()
    role = request.args.get("role", "").strip() or None
    slot = request.args.get("slot", "destinataire").strip()
    if slot not in ("client", "adverse", "destinataire"):
        slot = "destinataire"
    if len(q) < 2:
        return '<div class="px-3 py-2 text-sm text-gray-500">Tapez au moins 2 caractères…</div>'
    parties = list_parties(role_filter=role, search=q)[:10]
    if not parties:
        return '<div class="px-3 py-2 text-sm text-gray-500">Aucun contact trouvé</div>'

    champs_url = url_for("doc_templates.generate_fields")
    parts = [
        '<ul class="border border-gray-200 rounded-lg overflow-hidden '
        'divide-y divide-gray-100 bg-white max-h-48 overflow-y-auto">'
    ]
    for p in parties:
        url = escape(f"{champs_url}?set_{slot}_id={p['id']}")
        name = escape(display_name(p))
        role_label = escape(PARTIE_ROLE_LABELS.get(p.get("contact_role", ""),
                                                   p.get("contact_role", "")))
        parts.append(
            f'<li><button type="button"'
            f' class="w-full text-left px-3 py-2 cursor-pointer hover:bg-gray-50 text-sm"'
            f' hx-get="{url}" hx-target="#gabarit-champs" hx-swap="outerHTML"'
            f' hx-include=".gabarit-ctx,.gabarit-slot">'
            f'  <span class="font-medium text-gray-900">{name}</span>'
            f'  <span class="text-gray-500 ml-1">{role_label}</span>'
            f'</button></li>'
        )
    parts.append("</ul>")
    return "\n".join(parts)


# ── Generation popup ────────────────────────────────────────────────────

def _arg(name: str) -> str:
    return (
        request.args.get(f"set_{name}", "").strip()
        or request.args.get(name, "").strip()
    )


def _fields_context(
    template: dict, destinataire_prefill: str = "", *, lang: str | None = None
) -> dict:
    """Build field-form context with lenient slot resolution for modal display."""
    slots = gabarits.resolve_slots(
        _arg("dossier_id"),
        _arg("client_id"),
        _arg("adverse_id"),
        _arg("destinataire_id") or destinataire_prefill,
        lenient=True,
    )
    en_available = has_en(template)
    raw_lang = lang if lang is not None else _arg("lang")
    if raw_lang:
        chosen_lang = raw_lang if raw_lang in VALID_LANGS else "fr"
    elif en_available and (slots.client or {}).get("language") == "en":
        chosen_lang = "en"
    else:
        chosen_lang = "fr"
    if chosen_lang == "en" and not en_available:
        chosen_lang = "fr"
    lang_kw = {"lang": "en"} if chosen_lang == "en" else {}
    resolved = gabarits.resolve_auto_values(template, slots, **lang_kw)
    placeholders = template_placeholders_for(template, chosen_lang)
    classification = classify_placeholders(placeholders)
    return {
        "template": template,
        "has_en": en_available,
        "lang": chosen_lang,
        "dossier": slots.dossier,
        "dossier_id": slots.dossier_id,
        "clients": slots.clients,
        "opposing_parties": slots.opposing_parties,
        "client_id": slots.client_id,
        "adverse_id": slots.adverse_id,
        "client": slots.client,
        "client_display": display_name(slots.client) if slots.client else "",
        "destinataire": slots.destinataire,
        "destinataire_id": slots.destinataire_id,
        "destinataire_display": (
            display_name(slots.destinataire) if slots.destinataire else ""),
        "partie_role_labels": PARTIE_ROLE_LABELS,
        "slots_required": sorted(classification.slots_required),
        "fields": gabarits.form_fields(template, resolved, **lang_kw),
        "passthrough_fields": classification.passthrough,
        "generated": None,
    }


@doc_templates_bp.route("/generer")
@login_required
def generate_modal() -> str:
    """Popup step 1 — modal shell (HTMX partial)."""
    template_id = _arg("template_id")
    template = get_template(template_id) if template_id else None
    refusal = ""
    if is_modele(template):
        refusal, template = MODELE_NOT_GENERATED, None
    template_fixed = request.args.get("fixed", "") == "1" and template is not None

    req_lang = _read_lang(request.args.get("lang"))
    if req_lang is None:
        refusal = "Langue demandée invalide."
    elif (
        template
        and req_lang == "en"
        and not has_en(template)
        and request.args.get("switch_template") == "1"
        and not template_fixed
    ):
        req_lang = "fr"
    elif template and req_lang == "en" and not has_en(template):
        refusal = "Ce gabarit n'a pas de version anglaise."

    partie_id = request.args.get("partie_id", "").strip()
    locked = request.args.get("locked", "") == "1" and bool(_arg("dossier_id"))

    # Keep dossier_id resolved before a template is selected so hx-include preserves it.
    dossier_id = _arg("dossier_id")
    dossier = get_dossier(dossier_id) if dossier_id else None

    ctx = {
        "templates": (
            list_templates(kinds=GABARIT_LIST_KINDS)
            if not template_fixed else []),
        "template": template,
        "template_fixed": template_fixed,
        "locked": locked,
        "partie_id": partie_id,
        "dossier": dossier,
        "dossier_id": dossier_id if dossier else "",
        "slots_required": [],
        "fields": None,
        "refusal": refusal,
        "lang": req_lang or "fr",
        "has_en": has_en(template),
    }
    if template and not refusal:
        explicit_lang = req_lang if request.args.get("lang") else None
        ctx.update(_fields_context(
            template, destinataire_prefill=partie_id, lang=explicit_lang
        ))
    return render_template("gabarits/_generate_modal.html", **ctx)


@doc_templates_bp.route("/generer/champs")
@login_required
def generate_fields() -> str:
    """Popup step 2 — the field form partial (re-rendered on slot change)."""
    template = get_template(_arg("template_id"))
    if not template:
        return _champs_error("Gabarit introuvable.")
    if is_modele(template):
        return _champs_error(MODELE_NOT_GENERATED)
    raw_lang = _arg("lang")
    req_lang = _read_lang(raw_lang)
    if req_lang is None:
        return _champs_error("Langue demandée invalide.")
    if req_lang == "en" and not has_en(template):
        return _champs_error("Ce gabarit n'a pas de version anglaise.")
    ctx = _fields_context(template, lang=req_lang if raw_lang else None)
    return render_template("gabarits/_generate_fields.html", **ctx)


_SLOT_REASONS = frozenset({"slot_foreign", "slot_unknown", "slot_ambiguous"})


def _generation_refused(template_id: str, exc: gabarits.GenerationRefused,
                        *, dossier_id: str = "") -> Response | str:
    """Return 200 error fragment for HTMX popup or banner redirect for plain POST."""
    fields = {"template_id": template_id, "reason": exc.reason}
    if dossier_id:
        fields["dossier_id"] = dossier_id
    if exc.reason in _SLOT_REASONS and exc.field.endswith("_id"):
        fields["slot"] = exc.field[: -len("_id")]   # client|adverse|destinataire
    log_template_event("generation_failed", **fields)
    if _is_htmx():
        return _champs_error(exc.message)
    return _detail_redirect(template_id, erreur=exc.message)


@doc_templates_bp.route("/generer", methods=["POST"])
@login_required
def generate() -> Response | str:
    template_id = request.form.get("template_id", "").strip()
    template = get_template(template_id)
    if not template:
        log_template_event(
            "generation_failed", template_id=template_id or None,
            reason="template_not_found",
        )
        if _is_htmx():
            return _champs_error("Gabarit introuvable.")
        return redirect(url_for("doc_templates.template_list"))
    if is_modele(template):
        return _generation_refused(template_id, gabarits.GenerationRefused(
            "kind_refused", MODELE_NOT_GENERATED))
    lang = _read_lang(request.form.get("lang"))
    if lang is None:
        return _generation_refused(template_id, gabarits.GenerationRefused(
            "invalid_lang", "Langue demandée invalide."))
    if lang == "en" and not has_en(template):
        return _generation_refused(template_id, gabarits.GenerationRefused(
            "no_en_version", "Ce gabarit n'a pas de version anglaise."))
    lang_kw = {"lang": "en"} if lang == "en" else {}

    dossier_id = request.form.get("dossier_id", "").strip()
    try:
        # Strict slot resolution prevents mismatched/unresolvable dossiers from falling through to download.
        slots = gabarits.resolve_slots(
            dossier_id,
            request.form.get("client_id", ""),
            request.form.get("adverse_id", ""),
            request.form.get("destinataire_id", ""),
        )
        resolved = gabarits.resolve_auto_values(template, slots, **lang_kw)
        submitted = {
            name: request.form.get(f"{gabarits.FIELD_PREFIX}{name}", "")
            for name in template_placeholders_for(template, lang)
        }
        values, missing = gabarits.values_from_submission(
            template, submitted, resolved=resolved, **lang_kw)
    except gabarits.GenerationRefused as exc:
        return _generation_refused(template_id, exc)
    dossier = slots.dossier
    add_attributes(template_id=template_id, field_count=len(values))

    docx_bytes = get_template_bytes(template_id, **lang_kw)
    if docx_bytes is None:
        return _generation_refused(template_id, gabarits.GenerationRefused(
            "template_file_unavailable", gabarits.TEMPLATE_FILE_UNAVAILABLE))
    try:
        filled, _demoted = gabarits.fill(
            docx_bytes, values, template_id=template_id)
    except gabarits.GenerationRefused as exc:
        return _generation_refused(template_id, exc)

    today = today_mtl()
    _display, out_name = gabarits.output_names(template, dossier, today, **lang_kw)

    if dossier:
        try:
            # The uid first: nothing is written — not even « Projets » —
            # for a request that could not file the document anyway.
            try:
                user_id = storage_identity.request_uid()
            except storage_identity.StorageIdentityUnavailable as exc:
                raise gabarits.GenerationRefused("save_failed", storage_identity.public_message(exc)) from exc
            doc = gabarits.save_into_projets(
                template=template, dossier=dossier, filled=filled,
                uid=user_id, today=today, **lang_kw,
            )
        except gabarits.GenerationRefused as exc:
            return _generation_refused(template_id, exc,
                                       dossier_id=slots.dossier_id)

        log_template_event(
            "document_generated",
            template_id=template_id,
            dossier_id=slots.dossier_id,
            saved_document_id=doc["id"],
            field_count=len(values),
            missing_count=missing,
        )
        if not _is_htmx():
            return redirect(url_for("documents.document_detail", document_id=doc["id"]))
        return render_template("gabarits/_generate_fields.html", generated={
            "document_id": doc["id"],
            "display_name": doc.get("display_name", out_name),
            "detail_url": url_for("documents.document_detail", document_id=doc["id"]),
            "download_url": url_for("documents.document_download", document_id=doc["id"]),
        })

    # Refuse HTMX direct download so raw .docx bytes never swap into the modal.
    if _is_htmx():
        return _champs_error(
            "Aucun dossier sélectionné — utilisez le téléchargement direct."
        )
    log_template_event(
        "document_generated",
        template_id=template_id,
        field_count=len(values),
        missing_count=missing,
    )
    return send_file(
        io.BytesIO(filled),
        mimetype=DOCX_MIME,
        as_attachment=True,
        download_name=out_name,
    )
