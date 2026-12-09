"""Shared route-layer helpers.

Blueprint-free and lazy on ``models`` imports so importing never constructs the
Firestore client.
"""

from datetime import datetime, timezone
from typing import Callable, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from flask import (
    Response, has_request_context, make_response, redirect, render_template, request,
)
from markupsafe import escape
from werkzeug.urls import iri_to_uri

from utils.theme import COLOR_SCHEMES, THEME_COOKIE, theme_from


def is_htmx() -> bool:
    """True when the request came from htmx (fragment expected)."""
    return request.headers.get("HX-Request") == "true"


def with_query(target: str, **params: str) -> str:
    """Merge percent-encoded ``params`` into an internal ``target`` query string."""
    if not params:
        return target
    parts = urlsplit(target)
    kept = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
            if k not in params]
    kept += [(k, v) for k, v in params.items() if v]
    return urlunsplit(parts._replace(query=urlencode(kept)))


def redirect_after_post(target: str, *, follow: bool = False) -> Response:
    """Architecture Rule 8 post-redirect: 302 for plain forms, 200 ``HX-Redirect`` for htmx.

    ``follow=True`` keeps 302 under htmx so XHR follows in-place with ``HX-Request``.
    Header value uses ``iri_to_uri`` so non-Latin-1 characters do not fail response headers.
    """
    if is_htmx() and not follow:
        return Response(status=200, headers={"HX-Redirect": iri_to_uri(target)})
    return redirect(target)


def theme_context() -> dict[str, str]:
    """Return ``ui_theme`` and ``ui_color_scheme`` from the cookie without raising."""
    raw = request.cookies.get(THEME_COOKIE) if has_request_context() else None
    theme = theme_from(raw)
    return {"ui_theme": theme, "ui_color_scheme": COLOR_SCHEMES[theme]}


def parse_date_input(value: str) -> Optional[datetime]:
    """Parse ``YYYY-MM-DD`` into UTC midnight (Architecture Rule 5)."""
    if not value or not value.strip():
        return None
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d").replace(
            tzinfo=timezone.utc
        )
    except ValueError:
        return None


_SEARCH_TOO_SHORT = (
    '<div class="px-3 py-2 text-sm text-gray-500">'
    "Tapez au moins 2 caractères…</div>"
)
_SEARCH_NO_MATCH = (
    '<div class="px-3 py-2 text-sm text-gray-500">Aucun dossier trouvé</div>'
)
_SEARCH_LIST_CLASS = "divide-y divide-gray-100"


def standard_dossier_row(d: dict, extra_attrs: str = "") -> str:
    """Build one escaped autocomplete row (Caller must escape ``extra_attrs``)."""
    dossier_id = escape(d["id"])
    file_number = escape(d.get("file_number", ""))
    title = escape(d.get("title", ""))
    return (
        f'<li><button type="button"'
        f' class="w-full text-left px-3 py-3 min-h-[44px] cursor-pointer hover:bg-gray-50 text-sm"'
        f' data-dossier-id="{dossier_id}"'
        f' data-dossier-file-number="{file_number}"'
        f' data-dossier-title="{title}"{extra_attrs}>'
        f'<span class="font-medium text-gray-900">{file_number}</span>'
        f'<span class="text-gray-500 ml-1">{title}</span></button></li>'
    )


def dossier_search_fragment(
    q: str,
    row_html: Callable[[dict], str] = standard_dossier_row,
    *,
    list_class: str = _SEARCH_LIST_CLASS,
) -> str:
    """Render dossier autocomplete fragment (``row_html`` must escape values)."""
    from models.dossier import list_dossiers

    q = (q or "").strip()
    if len(q) < 2:
        return _SEARCH_TOO_SHORT
    dossiers = list_dossiers(search=q)[:10]
    if not dossiers:
        return _SEARCH_NO_MATCH
    parts = [f'<ul class="{list_class}">']
    parts.extend(row_html(d) for d in dossiers)
    parts.append("</ul>")
    return "\n".join(parts)


def enrich_dossier_labels(
    data: dict,
    *,
    strict: bool = False,
    blank_value: Optional[str] = "",
    not_found_error: str = "Dossier introuvable. Choisissez-le depuis la recherche.",
    resolver: Optional[Callable[[str], Optional[dict]]] = None,
) -> tuple[dict, list[str]]:
    """Attach denormalized dossier labels; ``strict=True`` refuses missing IDs instead of blanking."""
    if resolver is None:
        from models.dossier import get_dossier as resolver

    dossier_id = (data.get("dossier_id") or "").strip()
    data["dossier_id"] = dossier_id if strict else (dossier_id or blank_value)
    if not dossier_id:
        data["dossier_file_number"] = ""
        data["dossier_title"] = ""
        return data, []

    dossier = resolver(dossier_id)
    if dossier:
        data["dossier_file_number"] = dossier.get("file_number", "")
        data["dossier_title"] = dossier.get("title", "")
        return data, []

    if strict:
        return data, [not_found_error]
    data["dossier_id"] = blank_value
    data["dossier_file_number"] = ""
    data["dossier_title"] = ""
    return data, []



# Marker header verifying responses came from the fragment route rather than a login redirect.
SUGGESTION_HEADER = "X-Athena-Fragment"
SUGGESTION_HEADER_VALUE = "contreparties"


def _suggestion_response(body: str) -> Response:
    resp = make_response(body, 200)
    resp.headers[SUGGESTION_HEADER] = SUGGESTION_HEADER_VALUE
    return resp


def types_ecritures_url() -> str:
    """Return the « Types d'écritures » URL, or ``""`` when the hub blueprint is absent."""
    from flask import url_for
    from werkzeug.routing import BuildError

    try:
        return url_for("comptabilite.types_ecritures")
    except BuildError:
        return ""


def no_counterparty_suggestions() -> Response:
    return _suggestion_response("")


def _contact_roles_of(sources) -> tuple:
    from utils import contact_roles
    from utils import contreparties as cp
    roles: list[str] = []
    if cp.SOURCE_CLIENTS in sources:
        roles.append("client")
    if cp.SOURCE_SUPPLIERS in sources:
        roles.extend(contact_roles.SUPPLIER_ROLES)
    if cp.SOURCE_PROFESSIONALS in sources:
        roles.extend(contact_roles.PROFESSIONAL_ROLES)
    return tuple(dict.fromkeys(roles))


def counterparty_suggestions(register: str, kind: str, sources, typed: str, *,
                             dossier_id: str = "", invoice_id: str = "") -> Response:
    """Render counterparty suggestions using strict reads and logging no user input."""
    from models import dossier as dossier_model
    from models import invoice as invoice_model
    from models import partie as partie_model
    from models.record_ids import is_addressable_id
    from utils import civilite, contact_roles
    from utils import contreparties as cp
    from utils.logging_setup import log_unexpected

    sources = tuple(sources)
    typed = (typed or "")[:200]
    pinned: list[dict] = []
    fixed: list[dict] = []
    contacts: list[dict] = []
    truncated = False
    try:
        if cp.SOURCE_INVOICE_CLIENT in sources and is_addressable_id(invoice_id):
            invoice = invoice_model.get_invoice_strict(invoice_id) or {}
            if invoice.get("client_name"):
                pinned.append({"name": civilite.strip_prefix(invoice["client_name"]),
                               "detail": "client de la facture"})
            dossier_id = dossier_id or invoice.get("dossier_id") or ""
        groups = []
        if cp.SOURCE_DOSSIER_CLIENTS in sources or cp.SOURCE_DOSSIER_PARTIES in sources:
            groups.append("clients")
        if cp.SOURCE_DOSSIER_PARTIES in sources:
            groups.append("opposing_parties")
        if groups and is_addressable_id(dossier_id):
            dossier = dossier_model.get_dossier_strict(dossier_id) or {}
            for group in groups:
                for party in dossier.get(group) or []:
                    name = civilite.strip_prefix(party.get("name") or "")
                    if name:
                        pinned.append({"name": name, "detail": "ce dossier"})
        if cp.SOURCE_TRUST_ACCOUNT in sources:
            fixed.append({"name": cp.TRUST_ACCOUNT_NAME})
        if cp.SOURCE_TAX_AUTHORITIES in sources:
            fixed.extend({"name": name} for name in cp.TAX_AUTHORITIES)
        roles = _contact_roles_of(sources)
        if roles and len(cp.fold(typed)) >= cp.MIN_TYPED:
            rows, truncated = partie_model.list_by_roles_strict(roles)
            for row in rows:
                contacts.append({
                    "name": civilite.payee_name(row),
                    "detail": contact_roles.role_label(row.get("contact_role") or ""),
                    "category": row.get("categorie_depense_defaut") or "",
                    "alternates": [civilite.as_text(row.get(k, "")) for k in (
                        "trade_name", "organization_name", "first_name", "last_name")],
                })
            contacts.sort(key=lambda c: cp.fold(c["name"]))
    except Exception:
        log_unexpected("counterparty suggestions failed", register=register, kind=kind)
        return _suggestion_response(render_template(
            "components/_suggestions_contrepartie.html", unavailable=True))
    rows, more = cp.rank(pinned, fixed, contacts, typed)
    return _suggestion_response(render_template(
        "components/_suggestions_contrepartie.html", rows=rows, more=more or truncated))
