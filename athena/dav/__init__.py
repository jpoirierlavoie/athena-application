"""DAV protocol endpoints — CardDAV, CalDAV, RFC 5545.

Registers ``/.well-known/*`` redirects, ``/dav/`` principal/collection discovery,
and the CardDAV/CalDAV sub-blueprints.
"""

import xml.etree.ElementTree as ET

from flask import Blueprint, Response, redirect, request

from dav.dav_auth import dav_auth_required
from dav.xml_utils import (
    add_propstat,
    add_response,
    caldav_tag,
    cs_tag,
    dav_tag,
    make_multistatus,
    parse_propfind_body,
    propfind_requests_prop,
    serialize_multistatus,
)
from utils.logging_setup import log_dav_operation, log_unexpected
from utils.tracing_setup import add_attributes, firestore_span

dav_bp = Blueprint("dav", __name__)


def _root_read_unavailable(check: str) -> Response:
    """Return 503 + Retry-After when root discovery cannot read dossiers or CTags.

    Never return a partial 207; each collection's own 503 keeps DavX5 from
    deleting collections during an outage. *check* is ``dossiers`` or ``ctags``.
    """
    log_unexpected("dav root propfind read failed", check=check)
    log_dav_operation("propfind", "root", status_code=503,
                      reason="lecture_indisponible")
    resp = Response("Service Unavailable", status=503)
    resp.headers["Retry-After"] = "30"
    return resp


@dav_bp.route("/.well-known/carddav", methods=["GET", "PROPFIND"])
def well_known_carddav() -> Response:
    return redirect("/dav/", code=301)


@dav_bp.route("/.well-known/caldav", methods=["GET", "PROPFIND"])
def well_known_caldav() -> Response:
    return redirect("/dav/", code=301)


@dav_bp.route("/dav/", methods=["OPTIONS"])
@dav_auth_required
def dav_root_options() -> Response:
    resp = Response("", status=200)
    resp.headers["Allow"] = "OPTIONS, PROPFIND"
    resp.headers["DAV"] = "1, 2, 3, addressbook, calendar-access"
    return resp


@dav_bp.route("/dav/", methods=["PROPFIND"])
@dav_auth_required
def dav_root_propfind() -> Response:
    """Return the principal resource and advertise CardDAV/CalDAV collections."""
    depth = request.headers.get("Depth", "0")
    add_attributes(
        **{
            "dav.collection_type": "root",
            "dav.operation": "propfind",
            "dav.depth": depth,
        }
    )
    try:
        body = parse_propfind_body(request.get_data())
    except ValueError:
        return Response("Corps de requête trop volumineux.", status=413)
    multistatus = make_multistatus()

    root_resp = add_response(multistatus, "/dav/")
    prop = add_propstat(root_resp)

    if propfind_requests_prop(body, dav_tag("resourcetype")):
        rt = ET.SubElement(prop, dav_tag("resourcetype"))
        ET.SubElement(rt, dav_tag("collection"))

    if propfind_requests_prop(body, dav_tag("displayname")):
        ET.SubElement(prop, dav_tag("displayname")).text = "Pallas Athena"

    if propfind_requests_prop(body, dav_tag("current-user-principal")):
        cup = ET.SubElement(prop, dav_tag("current-user-principal"))
        ET.SubElement(cup, dav_tag("href")).text = "/dav/"

    if propfind_requests_prop(body, dav_tag("addressbook-home-set")) or propfind_requests_prop(body, "{urn:ietf:params:xml:ns:carddav}addressbook-home-set"):
        from dav.xml_utils import carddav_tag
        ahs = ET.SubElement(prop, carddav_tag("addressbook-home-set"))
        ET.SubElement(ahs, dav_tag("href")).text = "/dav/addressbook/"

    if propfind_requests_prop(body, dav_tag("calendar-home-set")) or propfind_requests_prop(body, caldav_tag("calendar-home-set")):
        chs = ET.SubElement(prop, caldav_tag("calendar-home-set"))
        ET.SubElement(chs, dav_tag("href")).text = "/dav/"

    if depth == "1":
        from dav.xml_utils import carddav_tag
        from dav.carddav import ADDRESSBOOK_DISPLAY_NAME
        from dav.dossier_collections import (
            DOSSIER_COMPONENTS,
            GENERAL_DISPLAY_NAME,
            GENERAL_PATH,
            collection_display_name,
        )
        from dav.sync import (
            ACTIVE_DOSSIER_STATUSES,
            GENERAL_COLLECTION,
            get_ctags_bulk,
        )
        from models import dossier as dossier_model

        # « Général » carries unattached hearings, tasks, and notes with dossier-collection shape.
        static_collections = [
            ("/dav/addressbook/", ADDRESSBOOK_DISPLAY_NAME, "addressbook", None),
            (GENERAL_PATH, GENERAL_DISPLAY_NAME, "calendar", None),
        ]
        ctag_names = {
            "/dav/addressbook/": "parties",
            GENERAL_PATH: GENERAL_COLLECTION,
        }

        # Strict queries on ACTIVE_DOSSIER_STATUSES (503 on error, never partial 207);
        # skip unreadable individual docs before building multistatus responses.
        active_dossiers: list[dict] = []
        try:
            for status in ACTIVE_DOSSIER_STATUSES:
                with firestore_span("query", "dossiers",
                                    filter=f"status={status}"):
                    active_dossiers += (
                        dossier_model.list_dossiers_by_status_strict(status))
        except Exception:
            return _root_read_unavailable("dossiers")
        add_attributes(**{"dav.dossier_count": len(active_dossiers)})

        seen_ids: set[str] = set()
        dossier_entries: list[tuple[str, str]] = []
        for dossier in active_dossiers:
            try:
                did = dossier["id"]
                if not isinstance(did, str) or not did:
                    raise ValueError("dossier without a usable id")
                if did in seen_ids:
                    continue
                # Shared with collection PROPFIND so labels cannot drift.
                display_name = collection_display_name(dossier)
            except Exception:
                did = dossier.get("id") if isinstance(dossier, dict) else None
                log_unexpected(
                    "dav root propfind: dossier skipped",
                    dossier_id=did if isinstance(did, str) else None,
                )
                continue
            seen_ids.add(did)
            dossier_entries.append((did, display_name))

        sync_names = list(ctag_names.values()) + [
            f"dossier:{did}" for did, _name in dossier_entries
        ]
        try:
            with firestore_span("get_all", "dav_sync"):
                ctags = get_ctags_bulk(sync_names)
        except Exception:
            return _root_read_unavailable("ctags")

        for coll_path, coll_name, coll_type, component in static_collections:
            child = add_response(multistatus, coll_path)
            child_prop = add_propstat(child)

            rt = ET.SubElement(child_prop, dav_tag("resourcetype"))
            ET.SubElement(rt, dav_tag("collection"))
            if coll_type == "addressbook":
                ET.SubElement(rt, carddav_tag("addressbook"))
            elif coll_type == "calendar":
                ET.SubElement(rt, caldav_tag("calendar"))

            # Omit product prefix because DavX5 shows the account name above rows.
            ET.SubElement(child_prop, dav_tag("displayname")).text = coll_name

            if coll_type == "calendar":
                # Share DOSSIER_COMPONENTS so discovery and collection PROPFIND match.
                sccs = ET.SubElement(
                    child_prop,
                    caldav_tag("supported-calendar-component-set"),
                )
                names = (component,) if component else DOSSIER_COMPONENTS
                for name in names:
                    ET.SubElement(sccs, caldav_tag("comp")).set("name", name)

            sync_name = ctag_names.get(coll_path)
            if sync_name:
                ET.SubElement(child_prop, cs_tag("getctag")).text = (
                    ctags.get(sync_name, "")
                )

        for did, display_name in dossier_entries:
            coll_path = f"/dav/dossier-{did}/"
            sync_name = f"dossier:{did}"

            child = add_response(multistatus, coll_path)
            child_prop = add_propstat(child)

            rt = ET.SubElement(child_prop, dav_tag("resourcetype"))
            ET.SubElement(rt, dav_tag("collection"))
            ET.SubElement(rt, caldav_tag("calendar"))

            ET.SubElement(child_prop, dav_tag("displayname")).text = display_name

            # Share DOSSIER_COMPONENTS so discovery and collection PROPFIND match.
            sccs = ET.SubElement(
                child_prop,
                caldav_tag("supported-calendar-component-set"),
            )
            for component in DOSSIER_COMPONENTS:
                ET.SubElement(sccs, caldav_tag("comp")).set("name", component)

            ET.SubElement(child_prop, cs_tag("getctag")).text = (
                ctags.get(sync_name, "")
            )

    xml = serialize_multistatus(multistatus)
    return Response(xml, status=207, content_type="application/xml; charset=utf-8")
