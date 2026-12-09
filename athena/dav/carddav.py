"""CardDAV server (RFC 6352) for ``parties`` at ``/dav/addressbook/``."""

import logging
import xml.etree.ElementTree as ET

from flask import Blueprint, Response, request

from dav.dav_auth import dav_auth_required
from dav.sync import (
    get_ctag,
    get_sync_token,
    get_tombstones_strict,
)
from dav.xml_utils import (
    add_propstat,
    add_response,
    add_status_response,
    carddav_tag,
    cs_tag,
    dav_tag,
    make_multistatus,
    parse_propfind_body,
    parse_report_body,
    propfind_requests_prop,
    serialize_multistatus,
)
from models.audit_event import record_deletion
from models.concurrency import is_read_unavailable
from models.dav_ids import DAV_ID_INVALID, DAV_ID_TAKEN, valid_resource_id
from models.partie import (
    MANDATAIRE_CHECK_UNAVAILABLE,
    PARTIE_DELETE_CHECK_UNAVAILABLE,
    PARTIE_DELETE_FAILED,
    PARTIE_NOT_FOUND,
    create_partie,
    delete_partie,
    display_name,
    get_partie_strict,
    list_parties_strict,
    partie_to_vcard,
    update_partie,
    vcard_to_partie,
)
from services.carnet import apres_ecriture_contact, apres_suppression_contact
from utils.contact_roles import in_address_book
from utils.logging_setup import log_dav_operation, log_unexpected, sanitize_log_value
from utils.tracing_setup import add_attributes, firestore_span

logger = logging.getLogger(__name__)

carddav_bp = Blueprint("carddav", __name__)

COLLECTION_NAME = "parties"

SUPPLIER_FROM_PHONE_REFUSED = (
    "Un fournisseur s'inscrit dans Athena, jamais depuis le téléphone."
)

# Kept short because DavX5 truncates long collection labels.
ADDRESSBOOK_DISPLAY_NAME = "Clients et parties impliqués"
COLLECTION_PATH = "/dav/addressbook/"

_PAYLOAD_TOO_LARGE = "Corps de requête trop volumineux."


class _ReadUnavailable(Exception):
    """The store could not answer a read the response depends on."""


def _unavailable(operation: str, check: str) -> Response:
    """Return 503 + Retry-After on failed reads so DavX5 keeps contacts and retries."""
    log_dav_operation(operation, "addressbook", status_code=503,
                      reason="lecture_indisponible", check=check)
    resp = Response("Service Unavailable", status=503)
    resp.headers["Retry-After"] = "30"
    return resp


def _contact(partie_id: str) -> dict | None:
    """Strict contact read; returns None when absent or excluded by ``in_address_book()``.

    Invalid resource IDs return None rather than raising ``_ReadUnavailable``.
    """
    try:
        partie = get_partie_strict(partie_id)
    except Exception as exc:
        if not valid_resource_id(partie_id):
            return None
        log_unexpected("carddav addressbook read failed", check="resource")
        raise _ReadUnavailable() from exc
    return partie if partie and in_address_book(partie) else None


def _address_book() -> tuple[list[dict], list[str]]:
    """Return ``(address_book_members, excluded_ids)`` via one strict read; raises :class:`_ReadUnavailable` on error."""
    try:
        with firestore_span("query", COLLECTION_NAME):
            contacts = list_parties_strict()
    except Exception as exc:
        log_unexpected("carddav addressbook read failed", check="members")
        raise _ReadUnavailable() from exc
    members = [p for p in contacts if in_address_book(p)]
    left_out = [p["id"] for p in contacts if p.get("id") and not in_address_book(p)]
    return members, left_out


def _members() -> list[dict]:
    """Every contact of the address book (:func:`_address_book`)."""
    return _address_book()[0]


@carddav_bp.route("/dav/addressbook/", methods=["OPTIONS"])
@carddav_bp.route("/dav/addressbook/<partie_id>.vcf", methods=["OPTIONS"])
@dav_auth_required
def options(partie_id: str = None) -> Response:
    resp = Response("", status=200)
    resp.headers["Allow"] = "OPTIONS, GET, PUT, DELETE, PROPFIND, REPORT"
    resp.headers["DAV"] = "1, 2, 3, addressbook"
    return resp


@carddav_bp.route("/dav/addressbook/", methods=["PROPFIND"])
@dav_auth_required
def propfind_collection() -> Response:
    depth = request.headers.get("Depth", "0")
    add_attributes(
        **{
            "dav.collection_type": "addressbook",
            "dav.operation": "propfind",
            "dav.depth": depth,
        }
    )
    try:
        body = parse_propfind_body(request.get_data())
    except ValueError:
        return Response(_PAYLOAD_TOO_LARGE, status=413)
    multistatus = make_multistatus()

    _add_collection_response(multistatus, body)

    if depth == "1":
        try:
            parties = _members()
        except _ReadUnavailable:
            return _unavailable("propfind", "members")
        for partie in parties:
            _add_resource_response(multistatus, partie, body)
        add_attributes(**{"dav.object_count": len(parties)})

    xml = serialize_multistatus(multistatus)
    return Response(xml, status=207, content_type="application/xml; charset=utf-8")


@carddav_bp.route("/dav/addressbook/<partie_id>.vcf", methods=["PROPFIND"])
@dav_auth_required
def propfind_resource(partie_id: str) -> Response:
    try:
        partie = _contact(partie_id)
    except _ReadUnavailable:
        return _unavailable("propfind", "resource")
    if not partie:
        return Response("Not Found", status=404)

    try:
        body = parse_propfind_body(request.get_data())
    except ValueError:
        return Response(_PAYLOAD_TOO_LARGE, status=413)
    multistatus = make_multistatus()
    _add_resource_response(multistatus, partie, body)

    xml = serialize_multistatus(multistatus)
    return Response(xml, status=207, content_type="application/xml; charset=utf-8")


def _add_collection_response(
    multistatus: ET.Element, body: ET.Element | None
) -> None:
    """Add the collection's own <D:response> to the multistatus."""
    resp = add_response(multistatus, COLLECTION_PATH)
    prop = add_propstat(resp)

    if propfind_requests_prop(body, dav_tag("resourcetype")):
        rt = ET.SubElement(prop, dav_tag("resourcetype"))
        ET.SubElement(rt, dav_tag("collection"))
        ET.SubElement(rt, carddav_tag("addressbook"))

    if propfind_requests_prop(body, dav_tag("displayname")):
        ET.SubElement(prop, dav_tag("displayname")).text = (
            "Pallas Athena \u2014 Clients"
        )

    # getctag & sync-token share the same underlying value — fetch once.
    want_ctag = propfind_requests_prop(body, cs_tag("getctag"))
    want_sync = propfind_requests_prop(body, dav_tag("sync-token"))
    if want_ctag or want_sync:
        ctag = get_ctag(COLLECTION_NAME)
        if want_ctag:
            ET.SubElement(prop, cs_tag("getctag")).text = ctag
        if want_sync:
            ET.SubElement(prop, dav_tag("sync-token")).text = f"data:,{ctag}"

    if propfind_requests_prop(body, dav_tag("supported-report-set")):
        srs = ET.SubElement(prop, dav_tag("supported-report-set"))
        sr = ET.SubElement(srs, dav_tag("supported-report"))
        ET.SubElement(sr, dav_tag("report")).append(
            ET.Element(dav_tag("sync-collection"))
        )
        sr2 = ET.SubElement(srs, dav_tag("supported-report"))
        ET.SubElement(sr2, dav_tag("report")).append(
            ET.Element(carddav_tag("addressbook-query"))
        )
        sr3 = ET.SubElement(srs, dav_tag("supported-report"))
        ET.SubElement(sr3, dav_tag("report")).append(
            ET.Element(carddav_tag("addressbook-multiget"))
        )


def _add_resource_response(
    multistatus: ET.Element,
    partie: dict,
    body: ET.Element | None,
) -> None:
    """Add a single contact's <D:response> to the multistatus."""
    href = f"/dav/addressbook/{partie['id']}.vcf"
    resp = add_response(multistatus, href)
    prop = add_propstat(resp)

    if propfind_requests_prop(body, dav_tag("getetag")):
        ET.SubElement(prop, dav_tag("getetag")).text = f'"{partie.get("etag", "")}"'

    if propfind_requests_prop(body, dav_tag("getcontenttype")):
        ET.SubElement(prop, dav_tag("getcontenttype")).text = (
            "text/vcard; charset=utf-8"
        )

    if propfind_requests_prop(body, dav_tag("resourcetype")):
        ET.SubElement(prop, dav_tag("resourcetype"))

    if body is not None and propfind_requests_prop(
        body, carddav_tag("address-data")
    ):
        ET.SubElement(prop, carddav_tag("address-data")).text = (
            partie_to_vcard(partie)
        )


@carddav_bp.route("/dav/addressbook/", methods=["REPORT"])
@dav_auth_required
def report_collection() -> Response:
    try:
        body_root = parse_report_body(request.get_data())
    except ValueError:
        return Response(_PAYLOAD_TOO_LARGE, status=413)
    if body_root is None:
        return Response("Bad Request", status=400)

    local = body_root.tag.split("}")[-1] if "}" in body_root.tag else body_root.tag

    if local == "sync-collection":
        return _handle_sync_collection(body_root)
    elif local == "addressbook-multiget":
        return _handle_multiget(body_root)
    elif local == "addressbook-query":
        return _handle_addressbook_query(body_root)

    return Response("Report type not supported", status=501)


def _handle_sync_collection(body_root: ET.Element) -> Response:
    """Handle DAV:sync-collection REPORT."""
    token_el = body_root.find(dav_tag("sync-token"))
    client_token = ""
    if token_el is not None and token_el.text:
        client_token = token_el.text.replace("data:,", "")

    multistatus = make_multistatus()
    current_token = get_sync_token(COLLECTION_NAME)

    if not client_token or client_token != current_token:
        try:
            parties, left_out = _address_book()
        except _ReadUnavailable:
            return _unavailable("sync_collection", "members")
        live_ids: set[str] = set()
        for partie in parties:
            live_ids.add(partie["id"])
            resp = add_response(multistatus, f"/dav/addressbook/{partie['id']}.vcf")
            prop = add_propstat(resp)
            ET.SubElement(prop, dav_tag("getetag")).text = f'"{partie.get("etag", "")}"'

        # Omit tombstones for live IDs (RFC 6578); fail closed on tombstone read error.
        try:
            tombstones = get_tombstones_strict(COLLECTION_NAME)
        except Exception:
            log_unexpected("carddav addressbook read failed", check="tombstones")
            return _unavailable("sync_collection", "tombstones")
        reported: set[str] = set()
        for ts in tombstones:
            if ts["id"] in live_ids:
                continue
            reported.add(ts["id"])
            add_status_response(
                multistatus,
                f"/dav/addressbook/{ts['id']}.vcf",
                404,
                "Not Found",
            )
        # Report excluded contacts (suppliers) as 404 on every full sync so phones drop stale cards.
        for partie_id in left_out:
            if partie_id in live_ids or partie_id in reported:
                continue
            add_status_response(
                multistatus,
                f"/dav/addressbook/{partie_id}.vcf",
                404,
                "Not Found",
            )

    ET.SubElement(multistatus, dav_tag("sync-token")).text = (
        f"data:,{current_token}"
    )

    xml = serialize_multistatus(multistatus)
    return Response(xml, status=207, content_type="application/xml; charset=utf-8")


def _handle_multiget(body_root: ET.Element) -> Response:
    """Handle CardDAV:addressbook-multiget REPORT."""
    multistatus = make_multistatus()

    for href_el in body_root.findall(dav_tag("href")):
        href = href_el.text or ""
        partie_id = _extract_id_from_href(href)
        if not partie_id:
            add_status_response(multistatus, href, 404, "Not Found")
            continue

        try:
            partie = _contact(partie_id)
        except _ReadUnavailable:
            # Fail closed so an unreadable href does not return 404 ("deleted").
            return _unavailable("report", "resource")
        if not partie:
            add_status_response(multistatus, href, 404, "Not Found")
            continue

        resp = add_response(multistatus, href)
        prop = add_propstat(resp)
        ET.SubElement(prop, dav_tag("getetag")).text = f'"{partie.get("etag", "")}"'
        ET.SubElement(prop, carddav_tag("address-data")).text = (
            partie_to_vcard(partie)
        )

    xml = serialize_multistatus(multistatus)
    return Response(xml, status=207, content_type="application/xml; charset=utf-8")


def _handle_addressbook_query(body_root: ET.Element) -> Response:
    """Handle CardDAV:addressbook-query REPORT (return all)."""
    multistatus = make_multistatus()
    try:
        parties = _members()
    except _ReadUnavailable:
        return _unavailable("report", "members")

    for partie in parties:
        href = f"/dav/addressbook/{partie['id']}.vcf"
        resp = add_response(multistatus, href)
        prop = add_propstat(resp)
        ET.SubElement(prop, dav_tag("getetag")).text = f'"{partie.get("etag", "")}"'
        ET.SubElement(prop, carddav_tag("address-data")).text = (
            partie_to_vcard(partie)
        )

    xml = serialize_multistatus(multistatus)
    return Response(xml, status=207, content_type="application/xml; charset=utf-8")


@carddav_bp.route("/dav/addressbook/<partie_id>.vcf", methods=["GET"])
@dav_auth_required
def get_resource(partie_id: str) -> Response:
    try:
        partie = _contact(partie_id)
    except _ReadUnavailable:
        return _unavailable("get", "resource")
    if not partie:
        return Response("Not Found", status=404)

    vcf = partie_to_vcard(partie)
    resp = Response(vcf, status=200, content_type="text/vcard; charset=utf-8")
    resp.headers["ETag"] = f'"{partie.get("etag", "")}"'
    return resp


@carddav_bp.route("/dav/addressbook/<partie_id>.vcf", methods=["PUT"])
@dav_auth_required
def put_resource(partie_id: str) -> Response:
    # Reject invalid IDs before any read (existing contacts always have valid IDs).
    if not valid_resource_id(partie_id):
        log_dav_operation("put", "addressbook", status_code=400,
                          reason="nom_invalide")
        return Response("Bad Request — identifiant de ressource invalide.",
                        status=400)

    if_match = request.headers.get("If-Match")
    if_none_match = request.headers.get("If-None-Match")

    # Strict read so an outage returns 503 instead of misrouting an edit to create or 412.
    try:
        existing = _contact(partie_id)
    except _ReadUnavailable:
        return _unavailable("put", "resource")

    # If-None-Match: * means "only create, do not overwrite"
    if if_none_match == "*" and existing:
        return Response("Precondition Failed", status=412)

    if if_match and existing:
        existing_etag = f'"{existing.get("etag", "")}"'
        if if_match != existing_etag:
            return Response("Precondition Failed", status=412)

    if if_match and not existing:
        return Response("Precondition Failed", status=412)

    vcard_str = request.get_data(as_text=True)
    if not vcard_str:
        return Response("Bad Request", status=400)

    try:
        data = vcard_to_partie(vcard_str)
    except Exception:
        return Response("Bad Request — invalid vCard", status=400)

    if not in_address_book(data):
        return _refused(partie_id, [SUPPLIER_FROM_PHONE_REFUSED])

    if existing:
        # Model drops UID on update (Rule 11); preserve birth_date year if yearless --MMDD matches.
        if "birth_date_mmdd" in data and "birth_date" not in data:
            existing_bday = existing.get("birth_date")
            if hasattr(existing_bday, "strftime"):
                if existing_bday.strftime("--%m%d") != data["birth_date_mmdd"]:
                    data["birth_date"] = None
        updated, errors = update_partie(partie_id, data)
        if errors:
            return _refused(partie_id, errors)
        apres_ecriture_contact(updated)
        resp = Response("", status=204)
        resp.headers["ETag"] = f'"{updated.get("etag", "")}"'
    else:
        # Store under both URL resource ID and body UID so subsequent GET/PUT and sync match.
        uid = data.pop("vcard_uid", None)
        created, errors = create_partie(data, dav_id=partie_id, dav_uid=uid)
        if errors == [DAV_ID_TAKEN]:
            # Racing PUT created the contact first: refuse rather than overwrite.
            log_dav_operation("put", "addressbook", status_code=412,
                              reason="id_pris")
            return Response("Precondition Failed", status=412)
        if errors == [DAV_ID_INVALID]:
            log_dav_operation("put", "addressbook", status_code=400,
                              reason="nom_invalide")
            return Response(
                "Bad Request — identifiant de ressource invalide.", status=400
            )
        if errors:
            return _refused(partie_id, errors)
        apres_ecriture_contact(created)
        resp = Response("", status=201)
        resp.headers["ETag"] = f'"{created.get("etag", "")}"'

    if "return=minimal" in request.headers.get("Prefer", ""):
        resp.headers["Preference-Applied"] = "return=minimal"

    return resp


def _refused(partie_id: str, errors: list[str]) -> Response:
    """Return 422 with validation reasons (503 + Retry-After on unavailable checks); log count only (no PII)."""
    logger.warning(
        "CardDAV PUT refused for %s: %d validation error(s)",
        sanitize_log_value(partie_id), len(errors),
    )
    if errors == [MANDATAIRE_CHECK_UNAVAILABLE]:
        resp = Response(
            MANDATAIRE_CHECK_UNAVAILABLE, status=503,
            content_type="text/plain; charset=utf-8",
        )
        resp.headers["Retry-After"] = "60"
        return resp
    if is_read_unavailable(errors):
        # Model re-read failed: return 503 so DavX5 retries instead of 422.
        return _unavailable("put", "resource")
    return Response(
        "Données invalides : " + " ".join(errors), status=422,
        content_type="text/plain; charset=utf-8",
    )


@carddav_bp.route("/dav/addressbook/<partie_id>.vcf", methods=["DELETE"])
@dav_auth_required
def delete_resource(partie_id: str) -> Response:
    try:
        existing = _contact(partie_id)
    except _ReadUnavailable:
        return _unavailable("delete", "resource")
    if not existing:
        return Response("Not Found", status=404)

    if_match = request.headers.get("If-Match")
    if if_match:
        existing_etag = f'"{existing.get("etag", "")}"'
        if if_match != existing_etag:
            return Response("Precondition Failed", status=412)

    success, error = delete_partie(partie_id)
    if not success:
        return _delete_refused(error)

    apres_suppression_contact(partie_id)
    record_deletion(
        "partie", partie_id,
        title=display_name(existing),
        status=existing.get("contact_role", ""),
    )
    return Response("", status=204)


def _delete_refused(error: str) -> Response:
    """Map delete_partie refusal to 404/503/500/409; log reason code only (conflict text can name contacts)."""
    if error == PARTIE_NOT_FOUND:
        status, reason = 404, "introuvable"
    elif error == PARTIE_DELETE_CHECK_UNAVAILABLE:
        status, reason = 503, "verification_indisponible"
    elif error == PARTIE_DELETE_FAILED:
        status, reason = 500, "ecriture_echouee"
    else:
        status, reason = 409, "references"
    log_dav_operation("delete", "addressbook", status_code=status,
                      reason=reason)
    resp = Response(error, status=status,
                    content_type="text/plain; charset=utf-8")
    if status == 503:
        resp.headers["Retry-After"] = "60"
    return resp


def _extract_id_from_href(href: str) -> str | None:
    """Extract the resource ID from a CardDAV href like /dav/addressbook/<id>.vcf."""
    href = href.rstrip("/")
    if not href.endswith(".vcf"):
        return None
    segment = href.rsplit("/", 1)[-1]
    # Strip trailing extension only so client IDs containing ".vcf" are preserved.
    return segment.removesuffix(".vcf")
