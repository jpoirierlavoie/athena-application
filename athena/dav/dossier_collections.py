"""CalDAV collections (VEVENT hearings, VTODO tasks, VJOURNAL notes) at ``/dav/dossier-{id}/`` and ``/dav/general/``.

One implementation serves both scopes so component filtering, tombstones, and the
"URL decides the dossier" invariant stay uniform. ``DOSSIER_COMPONENTS`` is the
single source shared with ``dav/__init__.py`` root discovery.
"""

import logging
import xml.etree.ElementTree as ET
from datetime import date, datetime, time, timedelta, timezone

from flask import Blueprint, Response, request

from tz import mtl_to_utc

from dav.dav_auth import dav_auth_required
from dav.sync import (
    ACTIVE_DOSSIER_STATUSES,
    bump_ctag,
    collection_for,
    get_ctag,
    get_sync_token,
    get_tombstones_strict,
    record_tombstone,
    relocate_resource,
    remove_tombstone,
)
from models.audit_event import record_deletion
from dav.xml_utils import (
    add_propstat,
    add_response,
    add_status_response,
    caldav_tag,
    cs_tag,
    dav_tag,
    make_multistatus,
    parse_propfind_body,
    parse_report_body,
    propfind_requests_prop,
    serialize_multistatus,
)
from models.dav_ids import DAV_ID_INVALID, DAV_ID_TAKEN, valid_resource_id
from models.dossier import get_dossier, get_dossier_for_dav
from models.hearing import (
    create_hearing,
    delete_hearing,
    get_hearing_strict,
    hearing_to_vevent,
    list_hearings_strict,
    list_hearings_without_dossier_strict,
    strip_dav_description_suffix as strip_hearing_description_suffix,
    update_hearing,
    vevent_to_hearing,
)
from models.concurrency import STALE_ETAG_ERROR, is_read_unavailable
from models.note import (
    AnalyseDuplicateError,
    AnalyseLookupError,
    create_note,
    delete_note,
    find_analyse_note_strict,
    get_note_strict,
    list_notes_strict,
    list_notes_without_dossier_strict,
    note_to_vjournal,
    update_note,
    vjournal_to_note,
)
from models.task import (
    create_task,
    delete_task,
    get_task_strict,
    list_tasks_strict,
    list_tasks_without_dossier_strict,
    strip_dav_description_suffix,
    task_to_vtodo,
    update_task,
    vtodo_to_task,
)
from utils.logging_setup import (
    log_dav_operation,
    log_unexpected,
    sanitize_log_value,
)
from services import disponibilites
from utils.tracing_setup import add_attributes, firestore_span, span

logger = logging.getLogger(__name__)

dossier_dav_bp = Blueprint("dossier_dav", __name__)

_PAYLOAD_TOO_LARGE = "Corps de requête trop volumineux."

# Only ACTIVE_DOSSIER_STATUSES expose live resources; closed/archived collections drain via tombstones.
# Shared with dav/__init__.py root discovery so advertised components cannot drift.
DOSSIER_COMPONENTS: tuple[str, ...] = ("VEVENT", "VTODO", "VJOURNAL")


def _dossier_is_active(dossier: dict | None) -> bool:
    """True when the dossier's DAV collection should expose live resources."""
    return bool(dossier) and dossier.get("status") in ACTIVE_DOSSIER_STATUSES


GENERAL_PATH = "/dav/general/"
GENERAL_DISPLAY_NAME = "Général"


def collection_display_name(dossier: dict) -> str:
    """Short DavX5 collection label shared with root PROPFIND (``N/R : ...`` reference)."""
    if _is_general(dossier.get("id", "")):
        return GENERAL_DISPLAY_NAME
    file_number = (dossier.get("file_number") or "").strip()
    if file_number:
        return f"N/R : {file_number}"
    return (dossier.get("title") or "").strip() or "Dossier"


def _href_prefix(dossier_id: str) -> str:
    """Collection href for a scope (no trailing slash)."""
    return f"/dav/dossier-{dossier_id}" if dossier_id else "/dav/general"


def _is_general(dossier_id: str) -> bool:
    return not dossier_id


def _general_pseudo_dossier() -> dict:
    """Represent the ``Général`` scope as an active dossier-shaped dict."""
    return {"id": "", "file_number": GENERAL_DISPLAY_NAME, "title": "",
            "status": "actif"}


class _ScopeUnreadable(Exception):
    """The store could not say whether a scope's dossier exists."""


def _resolve_scope(dossier_id: str) -> tuple[dict | None, bool]:
    """Resolve scope to ``(dossier, active)``; ``(None, False)`` for missing or invalid IDs.

    Raises :class:`_ScopeUnreadable` on read errors so callers return 503 instead
    of 404 (404 causes DavX5 to delete the local collection).
    """
    if _is_general(dossier_id):
        return _general_pseudo_dossier(), True
    try:
        with firestore_span("get", "dossiers", doc_id=dossier_id):
            dossier = get_dossier_for_dav(dossier_id)
    except Exception as exc:
        if not valid_resource_id(dossier_id):
            return None, False
        log_unexpected("dav dossier scope read failed",
                       dossier_id=dossier_id)
        raise _ScopeUnreadable() from exc
    if not dossier:
        return None, False
    return dossier, _dossier_is_active(dossier)


def _scope_unavailable(dossier_id: str, operation: str) -> Response:
    """Return 503 + Retry-After on failed scope or member reads so DavX5 keeps local data and retries."""
    log_dav_operation(operation, "dossier", dossier_id=dossier_id,
                      status_code=503, reason="lecture_indisponible")
    resp = Response("Service Unavailable", status=503)
    resp.headers["Retry-After"] = "30"
    return resp


# -- OPTIONS -----------------------------------------------------------------

@dossier_dav_bp.route("/dav/general/", methods=["OPTIONS"], defaults={"dossier_id": ""})
@dossier_dav_bp.route("/dav/general/<resource_id>.ics", methods=["OPTIONS"],
                      defaults={"dossier_id": ""})
@dossier_dav_bp.route("/dav/dossier-<dossier_id>/", methods=["OPTIONS"])
@dossier_dav_bp.route("/dav/dossier-<dossier_id>/<resource_id>.ics", methods=["OPTIONS"])
@dav_auth_required
def options(dossier_id: str, resource_id: str = None) -> Response:
    resp = Response("", status=200)
    resp.headers["Allow"] = "OPTIONS, GET, PUT, DELETE, PROPFIND, REPORT"
    resp.headers["DAV"] = "1, 2, 3, calendar-access"
    return resp


@dossier_dav_bp.route("/dav/general/", methods=["PROPFIND"], defaults={"dossier_id": ""})
@dossier_dav_bp.route("/dav/dossier-<dossier_id>/", methods=["PROPFIND"])
@dav_auth_required
def propfind_collection(dossier_id: str) -> Response:
    """PROPFIND on a dossier collection (Depth:0 properties only, Depth:1 with resources)."""
    add_attributes(
        **{
            "dav.collection_type": "dossier",
            "dav.dossier_id": dossier_id,
            "dav.operation": "propfind",
        }
    )

    try:
        dossier, active = _resolve_scope(dossier_id)
    except _ScopeUnreadable:
        return _scope_unavailable(dossier_id, "propfind")
    if dossier is None:
        return Response("Not Found", status=404)

    depth = request.headers.get("Depth", "0")
    add_attributes(**{"dav.depth": depth, "dav.dossier_active": active})
    try:
        body = parse_propfind_body(request.get_data())
    except ValueError:
        return Response(_PAYLOAD_TOO_LARGE, status=413)
    multistatus = make_multistatus()

    _add_collection_props(multistatus, dossier, body)

    if depth == "1" and active:
        try:
            hearings, tasks, notes = _collection_members(dossier_id)
        except _MembersUnreadable:
            return _scope_unavailable(dossier_id, "propfind")
        total = len(hearings) + len(tasks) + len(notes)
        with span(
            "dav.serialize_objects",
            **{
                "dav.hearing_count": len(hearings),
                "dav.task_count": len(tasks),
                "dav.note_count": len(notes),
                "dav.object_count": total,
            },
        ):
            for hearing in hearings:
                _add_hearing_resource(multistatus, dossier_id, hearing, body)
            for task in tasks:
                _add_task_resource(multistatus, dossier_id, task, body)
            for note in notes:
                _add_note_resource(multistatus, dossier_id, note, body)
        add_attributes(**{"dav.object_count": total})

    xml = serialize_multistatus(multistatus)
    return Response(xml, status=207, content_type="application/xml; charset=utf-8")


def _add_collection_props(
    multistatus: ET.Element, dossier: dict, body: ET.Element | None
) -> None:
    """Add the dossier collection's own <D:response>."""
    href = f"{_href_prefix(dossier['id'])}/"
    resp = add_response(multistatus, href)
    prop = add_propstat(resp)

    if propfind_requests_prop(body, dav_tag("resourcetype")):
        rt = ET.SubElement(prop, dav_tag("resourcetype"))
        ET.SubElement(rt, dav_tag("collection"))
        ET.SubElement(rt, caldav_tag("calendar"))

    if propfind_requests_prop(body, dav_tag("displayname")):
        ET.SubElement(prop, dav_tag("displayname")).text = (
            collection_display_name(dossier)
        )

    want_ctag = propfind_requests_prop(body, cs_tag("getctag"))
    want_sync = propfind_requests_prop(body, dav_tag("sync-token"))
    if want_ctag or want_sync:
        ctag = get_ctag(collection_for(dossier['id']))
        if want_ctag:
            ET.SubElement(prop, cs_tag("getctag")).text = ctag
        if want_sync:
            ET.SubElement(prop, dav_tag("sync-token")).text = f"data:,{ctag}"

    if propfind_requests_prop(body, caldav_tag("supported-calendar-component-set")):
        sccs = ET.SubElement(prop, caldav_tag("supported-calendar-component-set"))
        for component in DOSSIER_COMPONENTS:
            ET.SubElement(sccs, caldav_tag("comp")).set("name", component)

    if propfind_requests_prop(body, dav_tag("supported-report-set")):
        srs = ET.SubElement(prop, dav_tag("supported-report-set"))
        sr = ET.SubElement(srs, dav_tag("supported-report"))
        ET.SubElement(sr, dav_tag("report")).append(
            ET.Element(dav_tag("sync-collection"))
        )
        sr2 = ET.SubElement(srs, dav_tag("supported-report"))
        ET.SubElement(sr2, dav_tag("report")).append(
            ET.Element(caldav_tag("calendar-multiget"))
        )
        sr3 = ET.SubElement(srs, dav_tag("supported-report"))
        ET.SubElement(sr3, dav_tag("report")).append(
            ET.Element(caldav_tag("calendar-query"))
        )


class _MembersUnreadable(Exception):
    """The store could not list a collection's members."""


def _collection_members(dossier_id: str) -> tuple[list, list, list]:
    """Strict read of ``(hearings, tasks, notes)`` for a scope; raises :class:`_MembersUnreadable` on error.

    General scope streams without-dossier queries because tasks store ``None`` while notes/hearings store ``""``.
    """
    try:
        if _is_general(dossier_id):
            with firestore_span("query", "hearings", filter="general"):
                hearings = list_hearings_without_dossier_strict(
                    include_unconfirmed=False)
            with firestore_span("query", "tasks", filter="general"):
                tasks = list_tasks_without_dossier_strict()
            with firestore_span("query", "notes", filter="general"):
                notes = list_notes_without_dossier_strict(include_analyse=True)
            return hearings, tasks, notes

        with firestore_span("query", "hearings", dossier_id=dossier_id):
            hearings = list_hearings_strict(dossier_id, include_unconfirmed=False)
        with firestore_span("query", "tasks", dossier_id=dossier_id):
            tasks = list_tasks_strict(dossier_id)
        with firestore_span("query", "notes", dossier_id=dossier_id):
            # Include analyse note (Théorie de la cause) so DavX5 keeps syncing it.
            notes = list_notes_strict(dossier_id, include_analyse=True)
        return hearings, tasks, notes
    except Exception as exc:
        log_unexpected("dav collection members read failed",
                       dossier_id=dossier_id)
        raise _MembersUnreadable() from exc


def _add_calendar_resource(
    multistatus: ET.Element,
    dossier_id: str,
    obj: dict,
    body: ET.Element | None,
    serialize,
) -> None:
    """Add one calendar resource <D:response>, whatever its component type."""
    href = f"{_href_prefix(dossier_id)}/{obj['id']}.ics"
    resp = add_response(multistatus, href)
    prop = add_propstat(resp)

    if propfind_requests_prop(body, dav_tag("getetag")):
        ET.SubElement(prop, dav_tag("getetag")).text = f'"{obj.get("etag", "")}"'

    if propfind_requests_prop(body, dav_tag("getcontenttype")):
        ET.SubElement(prop, dav_tag("getcontenttype")).text = (
            "text/calendar; charset=utf-8"
        )

    if propfind_requests_prop(body, dav_tag("resourcetype")):
        ET.SubElement(prop, dav_tag("resourcetype"))

    if body is not None and propfind_requests_prop(body, caldav_tag("calendar-data")):
        ET.SubElement(prop, caldav_tag("calendar-data")).text = serialize(obj)


def _add_hearing_resource(
    multistatus: ET.Element, dossier_id: str, hearing: dict, body: ET.Element | None
) -> None:
    """Add a single VEVENT resource <D:response>."""
    _add_calendar_resource(multistatus, dossier_id, hearing, body, hearing_to_vevent)


def _add_task_resource(
    multistatus: ET.Element, dossier_id: str, task: dict, body: ET.Element | None
) -> None:
    """Add a single VTODO resource <D:response>."""
    _add_calendar_resource(multistatus, dossier_id, task, body, task_to_vtodo)


def _add_note_resource(
    multistatus: ET.Element, dossier_id: str, note: dict, body: ET.Element | None
) -> None:
    """Add a single VJOURNAL resource <D:response>."""
    _add_calendar_resource(multistatus, dossier_id, note, body, note_to_vjournal)


# -- PROPFIND (Resource) -----------------------------------------------------

@dossier_dav_bp.route("/dav/general/<resource_id>.ics", methods=["PROPFIND"],
                      defaults={"dossier_id": ""})
@dossier_dav_bp.route("/dav/dossier-<dossier_id>/<resource_id>.ics", methods=["PROPFIND"])
@dav_auth_required
def propfind_resource(dossier_id: str, resource_id: str) -> Response:
    """PROPFIND on a single resource within a dossier collection."""
    try:
        body = parse_propfind_body(request.get_data())
    except ValueError:
        return Response(_PAYLOAD_TOO_LARGE, status=413)

    try:
        resolved = _resolve_resource(dossier_id, resource_id)
    except _ResourceUnreadable:
        return _resource_unavailable(dossier_id, "propfind")
    if resolved is None:
        return Response("Not Found", status=404)

    obj, serialize = resolved
    multistatus = make_multistatus()
    _add_calendar_resource(multistatus, dossier_id, obj, body, serialize)
    xml = serialize_multistatus(multistatus)
    return Response(xml, status=207, content_type="application/xml; charset=utf-8")


# -- REPORT ------------------------------------------------------------------

@dossier_dav_bp.route("/dav/general/", methods=["REPORT"], defaults={"dossier_id": ""})
@dossier_dav_bp.route("/dav/dossier-<dossier_id>/", methods=["REPORT"])
@dav_auth_required
def report_collection(dossier_id: str) -> Response:
    """Handle REPORT requests on a dossier collection.

    Supported reports: sync-collection, calendar-multiget, calendar-query.
    """
    try:
        dossier, active = _resolve_scope(dossier_id)
    except _ScopeUnreadable:
        return _scope_unavailable(dossier_id, "report")
    if dossier is None:
        return Response("Not Found", status=404)

    try:
        body_root = parse_report_body(request.get_data())
    except ValueError:
        return Response(_PAYLOAD_TOO_LARGE, status=413)
    if body_root is None:
        return Response("Bad Request", status=400)

    local = body_root.tag.split("}")[-1] if "}" in body_root.tag else body_root.tag
    add_attributes(
        **{
            "dav.collection_type": "dossier",
            "dav.dossier_id": dossier_id,
            "dav.operation": "report",
            "dav.report_type": local,
            "dav.dossier_active": active,
        }
    )

    if local == "sync-collection":
        return _handle_sync_collection(dossier_id, body_root, active)
    elif local == "calendar-multiget":
        return _handle_multiget(dossier_id, body_root, active)
    elif local == "calendar-query":
        return _handle_calendar_query(dossier_id, body_root, active)

    return Response("Report type not supported", status=501)


def _handle_sync_collection(
    dossier_id: str, body_root: ET.Element, active: bool = True
) -> Response:
    """sync-collection REPORT -- return all resources + tombstones.

    When the dossier is not active the live set is empty, so every recorded
    tombstone is reported as a 404 and DavX5 drains its local copies.
    """
    sync_name = collection_for(dossier_id)
    add_attributes(
        **{
            "dav.collection_type": "dossier",
            "dav.dossier_id": dossier_id,
            "dav.operation": "sync_collection",
        }
    )

    with span("dav.parse_sync_token") as s:
        token_el = body_root.find(dav_tag("sync-token"))
        client_token = ""
        if token_el is not None and token_el.text:
            client_token = token_el.text.replace("data:,", "")
        s.set_attribute("dav.sync_token", client_token or "initial")

    multistatus = make_multistatus()

    with firestore_span("get", "dav_sync", doc_id=sync_name):
        current_token = get_sync_token(sync_name)

    changed_count = 0
    tombstone_count = 0
    if not client_token or client_token != current_token:
        if active:
            try:
                hearings, tasks, notes = _collection_members(dossier_id)
            except _MembersUnreadable:
                return _scope_unavailable(dossier_id, "sync_collection")
        else:
            # Draining collection: no live resources, so all tombstones report.
            hearings, tasks, notes = [], [], []

        # RFC 6578 sync-collection is component-blind; clients route by component.
        members = list(hearings) + list(tasks) + list(notes)
        changed_count = len(members)
        with span(
            "dav.serialize_objects",
            **{
                "dav.hearing_count": len(hearings),
                "dav.task_count": len(tasks),
                "dav.note_count": len(notes),
                "dav.object_count": changed_count,
            },
        ):
            for obj in members:
                resp = add_response(
                    multistatus, f"{_href_prefix(dossier_id)}/{obj['id']}.ics"
                )
                prop = add_propstat(resp)
                ET.SubElement(prop, dav_tag("getetag")).text = (
                    f'"{obj.get("etag", "")}"'
                )

        # Fail closed on tombstone read error so client does not advance past missed deletions.
        try:
            with firestore_span(
                "query",
                "dav_sync.tombstones",
                dossier_id=dossier_id,
            ):
                tombstones = get_tombstones_strict(sync_name)
        except Exception:
            log_unexpected("dav tombstones read failed", dossier_id=dossier_id)
            return _scope_unavailable(dossier_id, "sync_collection")

        # Never report a tombstone for a live resource (RFC 6578).
        live_ids = {obj["id"] for obj in members}
        tombstones = [ts for ts in tombstones if ts["id"] not in live_ids]

        tombstone_count = len(tombstones)
        if tombstone_count:
            with span("dav.add_tombstones", **{"dav.tombstone_count": tombstone_count}):
                for ts in tombstones:
                    add_status_response(
                        multistatus,
                        f"{_href_prefix(dossier_id)}/{ts['id']}.ics",
                        404,
                        "Not Found",
                    )

    ET.SubElement(multistatus, dav_tag("sync-token")).text = (
        f"data:,{current_token}"
    )

    with span("dav.build_multistatus"):
        xml = serialize_multistatus(multistatus)

    add_attributes(
        **{
            "dav.changed_count": changed_count,
            "dav.tombstone_count": tombstone_count,
            "dav.response_status": 207,
        }
    )
    return Response(xml, status=207, content_type="application/xml; charset=utf-8")


# Above this many hrefs, _handle_multiget enumerates the collection once
# instead of resolving each href with up to three point reads.
_MULTIGET_BULK_THRESHOLD = 3


def _handle_multiget(
    dossier_id: str, body_root: ET.Element, active: bool = True
) -> Response:
    """calendar-multiget REPORT (404 when inactive/missing; bulk-enumerates above threshold)."""
    multistatus = make_multistatus()

    hrefs = [href_el.text or "" for href_el in body_root.findall(dav_tag("href"))]

    members_by_id: dict | None = None
    if active and len(hrefs) > _MULTIGET_BULK_THRESHOLD:
        try:
            hearings, tasks, notes = _collection_members(dossier_id)
        except _MembersUnreadable:
            return _scope_unavailable(dossier_id, "report")
        members_by_id = {}
        for obj in tasks:
            members_by_id[obj.get("id", "")] = (obj, task_to_vtodo)
        for obj in notes:
            members_by_id[obj.get("id", "")] = (obj, note_to_vjournal)
        for obj in hearings:
            members_by_id[obj.get("id", "")] = (obj, hearing_to_vevent)

    for href in hrefs:
        resource_id = _extract_resource_id(href)
        if not resource_id or not active:
            add_status_response(multistatus, href, 404, "Not Found")
            continue

        if members_by_id is not None:
            resolved = members_by_id.get(resource_id)
        else:
            try:
                resolved = _resolve_resource(dossier_id, resource_id)
            except _ResourceUnreadable:
                return _resource_unavailable(dossier_id, "report")
        if resolved is None:
            add_status_response(multistatus, href, 404, "Not Found")
            continue

        obj, serialize = resolved
        resp = add_response(multistatus, href)
        prop = add_propstat(resp)
        ET.SubElement(prop, dav_tag("getetag")).text = f'"{obj.get("etag", "")}"'
        ET.SubElement(prop, caldav_tag("calendar-data")).text = serialize(obj)

    xml = serialize_multistatus(multistatus)
    return Response(xml, status=207, content_type="application/xml; charset=utf-8")


def requested_components(body_root: ET.Element | None) -> set[str] | None:
    """Return requested RFC 4791 §9.7.1 component names, or None when unfiltered/malformed."""
    if body_root is None:
        return None
    filter_el = body_root.find(caldav_tag("filter"))
    if filter_el is None:
        return None
    names: set[str] = set()
    for outer in filter_el.findall(caldav_tag("comp-filter")):
        # The outer comp-filter is VCALENDAR; the components are its children.
        for inner in outer.findall(caldav_tag("comp-filter")):
            name = (inner.get("name") or "").upper()
            if name:
                names.add(name)
    return names or None


def _parse_caldav_time_bound(raw: str | None) -> datetime | None:
    """Parse one RFC 4791 §9.9 time-range bound into UTC datetime."""
    if not raw or not isinstance(raw, str):
        return None
    val = raw.strip()
    for fmt in ("%Y%m%dT%H%M%SZ", "%Y%m%dT%H%M%S", "%Y%m%d"):
        try:
            parsed = datetime.strptime(val, fmt)
            return parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def requested_time_ranges(
    body_root: ET.Element | None,
) -> dict[str, tuple[datetime | None, datetime | None]]:
    """Map component name -> (start_utc, end_utc) for any valid <C:time-range>."""
    if body_root is None:
        return {}
    filter_el = body_root.find(caldav_tag("filter"))
    if filter_el is None:
        return {}
    out: dict[str, tuple[datetime | None, datetime | None]] = {}
    for outer in filter_el.findall(caldav_tag("comp-filter")):
        outer_range = outer.find(caldav_tag("time-range"))
        inners = outer.findall(caldav_tag("comp-filter"))
        targets = [(inner, inner.get("name") or "") for inner in inners]
        if not inners and outer_range is not None:
            for comp_name in DOSSIER_COMPONENTS:
                targets.append((outer, comp_name))
        for el, raw_name in targets:
            name = raw_name.upper()
            if not name:
                continue
            tr_el = el.find(caldav_tag("time-range"))
            if tr_el is None:
                tr_el = outer_range
            if tr_el is None:
                continue
            start_raw = tr_el.get("start")
            end_raw = tr_el.get("end")
            start_dt = _parse_caldav_time_bound(start_raw) if start_raw else None
            end_dt = _parse_caldav_time_bound(end_raw) if end_raw else None
            # Unparseable non-empty attributes degrade safely to unfiltered
            if (start_raw and start_dt is None) or (end_raw and end_dt is None):
                continue
            if start_dt is not None or end_dt is not None:
                out[name] = (start_dt, end_dt)
    return out


def _as_utc_dt(value: object) -> datetime | None:
    if not isinstance(value, datetime):
        if isinstance(value, date):
            return mtl_to_utc(datetime.combine(value, time.min))
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _overlaps_range(
    item_start: datetime,
    item_end: datetime,
    q_start: datetime | None,
    q_end: datetime | None,
) -> bool:
    if item_end > item_start:
        if q_start is not None and item_end <= q_start:
            return False
        if q_end is not None and item_start >= q_end:
            return False
        return True
    if q_start is not None and item_start < q_start:
        return False
    if q_end is not None and item_start >= q_end:
        return False
    return True


def _matches_time_range(
    component: str,
    obj: dict,
    bounds: tuple[datetime | None, datetime | None] | None,
) -> bool:
    """RFC 4791 §9.9 half-open [start, end) overlap predicate."""
    if bounds is None:
        return True
    q_start, q_end = bounds
    if q_start is None and q_end is None:
        return True

    if component == "VEVENT":
        start = obj.get("start_datetime")
        end = obj.get("end_datetime")
        if obj.get("all_day"):
            if not hasattr(start, "date"):
                return True
            debut_d = start.date()
            fin_d = (
                end.date()
                if end and hasattr(end, "date") and end.date() > debut_d
                else debut_d + timedelta(days=1)
            )
            item_start = mtl_to_utc(datetime.combine(debut_d, time.min))
            item_end = mtl_to_utc(datetime.combine(fin_d, time.min))
        else:
            item_start = _as_utc_dt(start)
            if item_start is None:
                return True
            item_end = _as_utc_dt(end) or (item_start + timedelta(hours=1))
        return _overlaps_range(item_start, item_end, q_start, q_end)

    if component == "VTODO":
        due = obj.get("due_date")
        if due is not None:
            if hasattr(due, "hour") and due.hour == 0 and due.minute == 0:
                d = due.date()
                item_start = mtl_to_utc(datetime.combine(d, time.min))
                item_end = mtl_to_utc(datetime.combine(d + timedelta(days=1), time.min))
            else:
                item_start = _as_utc_dt(due)
                if item_start is None:
                    return True
                item_end = item_start
            return _overlaps_range(item_start, item_end, q_start, q_end)
        fallback = obj.get("completed_date") or obj.get("created_at")
        fb_utc = _as_utc_dt(fallback)
        if fb_utc is not None:
            return _overlaps_range(fb_utc, fb_utc, q_start, q_end)
        return True

    if component == "VJOURNAL":
        if obj.get("dateless"):
            return False
        created = obj.get("created_at")
        if not hasattr(created, "date"):
            return False
        d = created.date()
        item_start = mtl_to_utc(datetime.combine(d, time.min))
        item_end = mtl_to_utc(datetime.combine(d + timedelta(days=1), time.min))
        return _overlaps_range(item_start, item_end, q_start, q_end)

    return True


def _handle_calendar_query(
    dossier_id: str, body_root: ET.Element, active: bool = True
) -> Response:
    """calendar-query REPORT -- return the resources matching the filter.

    A drained (inactive) collection exposes no live resources.
    """
    multistatus = make_multistatus()

    if not active:
        xml = serialize_multistatus(multistatus)
        return Response(xml, status=207, content_type="application/xml; charset=utf-8")

    wanted = requested_components(body_root)
    time_ranges = requested_time_ranges(body_root)
    add_attributes(
        **{"dav.comp_filter": ",".join(sorted(wanted)) if wanted else "none"}
    )

    try:
        hearings, tasks, notes = _collection_members(dossier_id)
    except _MembersUnreadable:
        return _scope_unavailable(dossier_id, "report")
    groups = (
        ("VEVENT", hearings, hearing_to_vevent),
        ("VTODO", tasks, task_to_vtodo),
        ("VJOURNAL", notes, note_to_vjournal),
    )

    emitted = 0
    for component, objects, serialize in groups:
        if wanted is not None and component not in wanted:
            continue
        bounds = time_ranges.get(component)
        for obj in objects:
            if not _matches_time_range(component, obj, bounds):
                continue
            href = f"{_href_prefix(dossier_id)}/{obj['id']}.ics"
            resp = add_response(multistatus, href)
            prop = add_propstat(resp)
            ET.SubElement(prop, dav_tag("getetag")).text = f'"{obj.get("etag", "")}"'
            ET.SubElement(prop, caldav_tag("calendar-data")).text = serialize(obj)
            emitted += 1

    add_attributes(**{"dav.object_count": emitted})
    xml = serialize_multistatus(multistatus)
    return Response(xml, status=207, content_type="application/xml; charset=utf-8")


# -- GET ---------------------------------------------------------------------

@dossier_dav_bp.route("/dav/general/<resource_id>.ics", methods=["GET"],
                      defaults={"dossier_id": ""})
@dossier_dav_bp.route("/dav/dossier-<dossier_id>/<resource_id>.ics", methods=["GET"])
@dav_auth_required
def get_resource(dossier_id: str, resource_id: str) -> Response:
    try:
        resolved = _resolve_resource(dossier_id, resource_id)
    except _ResourceUnreadable:
        return _resource_unavailable(dossier_id, "get")
    if resolved is None:
        return Response("Not Found", status=404)

    obj, serialize = resolved
    resp = Response(
        serialize(obj), status=200, content_type="text/calendar; charset=utf-8"
    )
    resp.headers["ETag"] = f'"{obj.get("etag", "")}"'
    return resp


# -- PUT ---------------------------------------------------------------------

@dossier_dav_bp.route("/dav/general/<resource_id>.ics", methods=["PUT"],
                      defaults={"dossier_id": ""})
@dossier_dav_bp.route("/dav/dossier-<dossier_id>/<resource_id>.ics", methods=["PUT"])
@dav_auth_required
def put_resource(dossier_id: str, resource_id: str) -> Response:
    """Create or update a resource in a dossier collection.

    Parses the iCalendar body to determine the component type (VEVENT,
    VTODO or VJOURNAL) and hands it to that component's branch.
    """
    try:
        dossier, _active = _resolve_scope(dossier_id)
    except _ScopeUnreadable:
        return _scope_unavailable(dossier_id, "put")
    if dossier is None:
        return Response("Not Found", status=404)

    if_match = request.headers.get("If-Match")
    if_none_match = request.headers.get("If-None-Match")

    ical_str = request.get_data(as_text=True)
    if not ical_str:
        return Response("Bad Request", status=400)

    component_type = _detect_component_type(ical_str)
    add_attributes(
        **{
            "dav.collection_type": "dossier",
            "dav.dossier_id": dossier_id,
            "dav.operation": "put",
            "dav.component_type": component_type or "unknown",
            "dav.body_size": len(ical_str),
            "dav.conditional": bool(if_match or if_none_match),
        }
    )

    if component_type == "VEVENT":
        return _put_hearing(
            dossier_id, dossier, resource_id, ical_str, if_match, if_none_match
        )
    elif component_type == "VTODO":
        return _put_task(dossier_id, dossier, resource_id, ical_str, if_match, if_none_match)
    elif component_type == "VJOURNAL":
        return _put_note(dossier_id, dossier, resource_id, ical_str, if_match, if_none_match)
    else:
        return Response("Unsupported component type", status=400)


# Shared PUT rules: strict read prevents outages from routing edits to create/set();
# creates store under both URL resource ID and UID, refusing IDs held by another component.

_COMPONENTS = ("VTODO", "VJOURNAL", "VEVENT")


def _read_strict(component: str, resource_id: str) -> dict | None:
    """Strict component read for PUT (call-time lookup allows test patching)."""
    if component == "VTODO":
        return get_task_strict(resource_id)
    if component == "VJOURNAL":
        return get_note_strict(resource_id)
    return get_hearing_strict(resource_id)


def _read_existing(
    component: str, dossier_id: str, resource_id: str
) -> tuple[dict | None, Response | None]:
    """Return ``(existing, None)`` or ``(None, refusal)`` (400 on invalid ID, 503 on read failure)."""
    try:
        return _read_strict(component, resource_id), None
    except Exception:
        if not valid_resource_id(resource_id):
            return None, _refused_create(dossier_id, 400, "nom_invalide")
        return None, _read_unavailable(dossier_id, component, "existing")


def _read_unavailable(dossier_id: str, component: str, check: str) -> Response:
    """Return 503 + Retry-After on strict read failure (logs IDs/component only, no resource name)."""
    log_unexpected("dav put strict read failed", component=component,
                   check=check, dossier_id=dossier_id or None)
    log_dav_operation("put", "dossier", dossier_id=dossier_id or None,
                      status_code=503, reason="lecture_indisponible")
    resp = Response("Service Unavailable", status=503)
    resp.headers["Retry-After"] = "30"
    return resp


def _refused_create(dossier_id: str, status: int, reason: str) -> Response:
    log_dav_operation("put", "dossier", dossier_id=dossier_id or None,
                      status_code=status, reason=reason)
    if status == 400:
        return Response("Bad Request — identifiant de ressource invalide.",
                        status=400)
    return Response("Precondition Failed", status=412)


def _create_refusal(
    dossier_id: str, resource_id: str, component: str
) -> Response | None:
    """The refusal a CREATE of *component* under *resource_id* earns, or
    ``None`` when it may proceed. Runs before any write."""
    if not valid_resource_id(resource_id):
        return _refused_create(dossier_id, 400, "nom_invalide")
    try:
        taken = any(
            _read_strict(other, resource_id) is not None
            for other in _COMPONENTS
            if other != component
        )
    except Exception:
        return _read_unavailable(dossier_id, component, "other_component")
    if taken:
        return _refused_create(dossier_id, 412, "id_autre_composant")
    return None


def _update_unreadable(dossier_id: str, errors: list[str]) -> Response | None:
    """Return 503 + Retry-After when ``update_*`` failed its internal read (avoids permanent 422 refusal)."""
    if not is_read_unavailable(errors):
        return None
    log_dav_operation("put", "dossier", dossier_id=dossier_id or None,
                      status_code=503, reason="lecture_indisponible")
    resp = Response("Service Unavailable", status=503)
    resp.headers["Retry-After"] = "30"
    return resp


def _create_errors_response(
    dossier_id: str, resource_id: str, component: str, errors: list[str]
) -> Response | None:
    """Map a creator's refusal to its HTTP answer; ``None`` when it created."""
    if errors == [DAV_ID_TAKEN]:
        # Racing PUT created the document first: refuse rather than overwrite.
        return _refused_create(dossier_id, 412, "id_pris")
    if errors == [DAV_ID_INVALID]:
        return _refused_create(dossier_id, 400, "nom_invalide")
    if errors:
        logger.warning(
            "Dossier DAV PUT (%s) validation failed for %s: %s",
            component, sanitize_log_value(resource_id),
            sanitize_log_value(errors),
        )
        return Response("Données invalides.", status=422)
    return None


def _precondition_failed(
    existing: dict | None, if_match: str | None, if_none_match: str | None
) -> bool:
    """If-None-Match: * on an existing resource, or an If-Match that does
    not name the stored etag (or names a resource that does not exist)."""
    if if_none_match == "*" and existing:
        return True
    if if_match and existing:
        return if_match != f'"{existing.get("etag", "")}"'
    return bool(if_match and not existing)


def _force_scope(data: dict, dossier_id: str, dossier: dict) -> None:
    """URL decides the dossier, overriding round-tripped X-PALLAS-DOSSIER-ID so CTag bumps match."""
    data["dossier_id"] = dossier_id
    data["dossier_file_number"] = (
        "" if _is_general(dossier_id) else dossier.get("file_number", "")
    )
    data["dossier_title"] = (
        "" if _is_general(dossier_id) else dossier.get("title", "")
    )


def _finish(resp: Response) -> Response:
    if "return=minimal" in request.headers.get("Prefer", ""):
        resp.headers["Preference-Applied"] = "return=minimal"
    return resp


def _put_hearing(
    dossier_id: str,
    dossier: dict,
    resource_id: str,
    ical_str: str,
    if_match: str | None,
    if_none_match: str | None,
) -> Response:
    """Handle PUT for a VEVENT resource (mirrors :func:`_put_task`)."""
    existing, refusal = _read_existing("VEVENT", dossier_id, resource_id)
    if refusal is not None:
        return refusal

    if _precondition_failed(existing, if_match, if_none_match):
        return Response("Precondition Failed", status=412)

    try:
        data = vevent_to_hearing(ical_str)
    except Exception:
        return Response("Bad Request — invalid iCalendar", status=400)

    # Capture round-tripped X-PALLAS-DOSSIER-ID before URL overwrites it (identifies origin on moves).
    served_dossier_id = data.get("dossier_id")
    _force_scope(data, dossier_id, dossier)
    sync_name = collection_for(dossier_id)

    if existing:
        # Drop UID so RFC 4791 UID stays immutable on update; strip serializer metadata lines.
        data.pop("vevent_uid", None)
        strip_hearing_description_suffix(data, existing)
        if "dav_valarms" not in data:
            if existing.get("dav_valarms"):
                data["dav_valarms"] = []
            if (existing.get("reminder_minutes") or 0) > 0:
                data["reminder_minutes"] = 0
        updated, errors = update_hearing(resource_id, data)
        unreadable = _update_unreadable(dossier_id, errors)
        if unreadable is not None:
            return unreadable
        if errors:
            logger.warning(
                "Dossier DAV PUT (VEVENT) validation failed for %s: %s",
                sanitize_log_value(resource_id), sanitize_log_value(errors),
            )
            return Response("Données invalides.", status=422)
        # Relocate CTags after commit so refused edits do not tombstone/bump collections.
        relocate_resource(
            resource_id,
            old_dossier_id=existing.get("dossier_id"),
            new_dossier_id=dossier_id,
        )
        disponibilites.rafraichir_disponibilites_best_effort()
        resp = Response("", status=204)
        resp.headers["ETag"] = f'"{updated.get("etag", "")}"'
        return _finish(resp)

    refusal = _create_refusal(dossier_id, resource_id, "VEVENT")
    if refusal is not None:
        return refusal
    # Strip served suffix before defaulting hearing_type (depends on parsed X-PALLAS-HEARING-TYPE).
    _strip_served_hearing_suffix(data, served_dossier_id, dossier_id, dossier)
    # Phone-created VEVENTs lack X-PALLAS-HEARING-TYPE; default to "rencontre" (extrajudiciaire) rather than court "audience".
    data.setdefault("hearing_type", "rencontre")
    uid = data.pop("vevent_uid", None)
    created, errors = create_hearing(data, dav_id=resource_id, dav_uid=uid)
    refused = _create_errors_response(dossier_id, resource_id, "VEVENT", errors)
    if refused is not None:
        return refused
    remove_tombstone(sync_name, resource_id)
    bump_ctag(sync_name)
    disponibilites.rafraichir_disponibilites_best_effort()
    resp = Response("", status=201)
    resp.headers["ETag"] = f'"{created.get("etag", "")}"'
    return _finish(resp)


_SERVED_HEARING_FIELDS = ("hearing_type", "modalite", "conference_uri",
                          "court", "judge")


def _strip_served_hearing_suffix(
    data: dict, served_dossier_id: str | None, dossier_id: str, dossier: dict
) -> None:
    """Strip serializer-appended metadata suffix on created events moved from another DavX5 calendar."""
    if not isinstance(data.get("notes"), str):
        return
    fields = {k: data[k] for k in _SERVED_HEARING_FIELDS if data.get(k)}
    served: list[dict] = []
    if served_dossier_id and served_dossier_id != dossier_id:
        previous = get_dossier(served_dossier_id)
        if previous:
            served.append({"dossier_id": served_dossier_id,
                           "dossier_file_number": previous.get("file_number", ""),
                           "dossier_title": previous.get("title", ""),
                           **fields})
    elif not served_dossier_id:
        served.append({"dossier_id": "", **fields})   # served from « Général »
    if not _is_general(dossier_id):
        served.append({"dossier_id": dossier_id,
                       "dossier_file_number": dossier.get("file_number", ""),
                       "dossier_title": dossier.get("title", ""),
                       **fields})
    for source in served:
        strip_hearing_description_suffix(data, source)


def _strip_served_task_suffix(
    data: dict, served_dossier_id: str | None, dossier_id: str, dossier: dict
) -> None:
    """Strip serializer-appended ``Dossier: ...`` line on created tasks moved between DavX5 lists."""
    if not isinstance(data.get("description"), str):
        return
    sources: list[dict] = []
    if served_dossier_id and served_dossier_id != dossier_id:
        previous = get_dossier(served_dossier_id)
        if previous:
            sources.append(previous)
    if not _is_general(dossier_id):
        sources.append(dossier)
    for source in sources:
        strip_dav_description_suffix(data, {
            "dossier_file_number": source.get("file_number", ""),
            "dossier_title": source.get("title", ""),
        })


def _put_task(
    dossier_id: str,
    dossier: dict,
    resource_id: str,
    ical_str: str,
    if_match: str | None,
    if_none_match: str | None,
) -> Response:
    """Handle PUT for a VTODO resource."""
    existing, refusal = _read_existing("VTODO", dossier_id, resource_id)
    if refusal is not None:
        return refusal

    if _precondition_failed(existing, if_match, if_none_match):
        return Response("Precondition Failed", status=412)

    try:
        data = vtodo_to_task(ical_str)
    except Exception:
        return Response("Bad Request — invalid iCalendar", status=400)

    # Capture round-tripped X-PALLAS-DOSSIER-ID before URL overwrites it (identifies origin on moves).
    served_dossier_id = data.get("dossier_id")
    _force_scope(data, dossier_id, dossier)
    sync_name = collection_for(dossier_id)

    if existing:
        strip_dav_description_suffix(data, existing)
        if "dav_valarms" not in data and existing.get("dav_valarms"):
            data["dav_valarms"] = []
        updated, errors = update_task(resource_id, data)
        unreadable = _update_unreadable(dossier_id, errors)
        if unreadable is not None:
            return unreadable
        if errors:
            logger.warning(
                "Dossier DAV PUT (VTODO) validation failed for %s: %s",
                sanitize_log_value(resource_id), sanitize_log_value(errors),
            )
            return Response("Données invalides.", status=422)
        relocate_resource(
            resource_id,
            old_dossier_id=existing.get("dossier_id"),
            new_dossier_id=dossier_id,
        )
        resp = Response("", status=204)
        resp.headers["ETag"] = f'"{updated.get("etag", "")}"'
        return _finish(resp)

    refusal = _create_refusal(dossier_id, resource_id, "VTODO")
    if refusal is not None:
        return refusal
    _strip_served_task_suffix(data, served_dossier_id, dossier_id, dossier)
    uid = data.pop("vtodo_uid", None)
    created, errors = create_task(data, dav_id=resource_id, dav_uid=uid)
    refused = _create_errors_response(dossier_id, resource_id, "VTODO", errors)
    if refused is not None:
        return refused
    remove_tombstone(sync_name, resource_id)
    bump_ctag(sync_name)
    resp = Response("", status=201)
    resp.headers["ETag"] = f'"{created.get("etag", "")}"'
    return _finish(resp)


def _put_note(
    dossier_id: str,
    dossier: dict,
    resource_id: str,
    ical_str: str,
    if_match: str | None,
    if_none_match: str | None,
) -> Response:
    """Handle PUT for a VJOURNAL resource."""
    existing, refusal = _read_existing("VJOURNAL", dossier_id, resource_id)
    if refusal is not None:
        return refusal

    if _precondition_failed(existing, if_match, if_none_match):
        return Response("Precondition Failed", status=412)

    try:
        data = vjournal_to_note(ical_str)
    except Exception:
        return Response("Bad Request — invalid iCalendar", status=400)

    _force_scope(data, dossier_id, dossier)
    sync_name = collection_for(dossier_id)

    if existing:
        updated, errors = update_note(resource_id, data)
        unreadable = _update_unreadable(dossier_id, errors)
        if unreadable is not None:
            return unreadable
        if STALE_ETAG_ERROR in errors:
            # Return 503 + Retry-After on exhausted write race so DavX5 retries instead of treating 422 as permanent.
            log_dav_operation("put", "dossier", dossier_id=dossier_id or None,
                              status_code=503, reason="ecriture_concurrente")
            resp = Response("Service Unavailable", status=503)
            resp.headers["Retry-After"] = "30"
            return resp
        if errors:
            logger.warning(
                "Dossier DAV PUT (VJOURNAL) validation failed for %s: %s",
                sanitize_log_value(resource_id), sanitize_log_value(errors),
            )
            return Response("Données invalides.", status=422)
        relocate_resource(
            resource_id,
            old_dossier_id=existing.get("dossier_id"),
            new_dossier_id=dossier_id,
        )
        resp = Response("", status=204)
        resp.headers["ETag"] = f'"{updated.get("etag", "")}"'
        return _finish(resp)

    refusal = _create_refusal(dossier_id, resource_id, "VJOURNAL")
    if refusal is not None:
        return refusal
    # Enforce one-per-dossier is_analyse singleton (fail closed to 503 on lookup error;
    # strip flag on Général or when dossier already has one so it saves as an ordinary note).
    if data.get("is_analyse"):
        keep = not _is_general(dossier_id)
        if keep:
            try:
                keep = find_analyse_note_strict(dossier_id) is None
            except AnalyseDuplicateError:
                keep = False
            except AnalyseLookupError:
                return _read_unavailable(dossier_id, "VJOURNAL", "analyse")
        if not keep:
            data.pop("is_analyse")
    uid = data.pop("vjournal_uid", None)
    created, errors = create_note(data, dav_id=resource_id, dav_uid=uid)
    refused = _create_errors_response(
        dossier_id, resource_id, "VJOURNAL", errors
    )
    if refused is not None:
        return refused
    remove_tombstone(sync_name, resource_id)
    bump_ctag(sync_name)
    resp = Response("", status=201)
    resp.headers["ETag"] = f'"{created.get("etag", "")}"'
    return _finish(resp)


# -- DELETE ------------------------------------------------------------------

@dossier_dav_bp.route("/dav/general/<resource_id>.ics", methods=["DELETE"],
                      defaults={"dossier_id": ""})
@dossier_dav_bp.route("/dav/dossier-<dossier_id>/<resource_id>.ics", methods=["DELETE"])
@dav_auth_required
def delete_resource(dossier_id: str, resource_id: str) -> Response:
    add_attributes(
        **{
            "dav.collection_type": "dossier",
            "dav.dossier_id": dossier_id,
            "dav.operation": "delete",
            "dav.resource_id": resource_id,
        }
    )
    # Strict read so outages return 503 instead of 404 (404 causes DavX5 to drop local copies).
    try:
        return _delete_resource(dossier_id, resource_id)
    except _ResourceUnreadable:
        return _resource_unavailable(dossier_id, "delete")


def _delete_resource(dossier_id: str, resource_id: str) -> Response:
    """Execute DELETE for the first matching component in *dossier_id*."""
    existing = _read_component("VTODO", resource_id)
    if existing and (existing.get("dossier_id") or "") == dossier_id:
        if_match = request.headers.get("If-Match")
        if if_match and if_match != f'"{existing.get("etag", "")}"':
            return Response("Precondition Failed", status=412)

        success, error = delete_task(resource_id)
        if not success and is_read_unavailable([error]):
            return _resource_unavailable(dossier_id, "delete")
        if not success:
            logger.error(
                "Dossier DAV DELETE (task) failed for %s: %s",
                sanitize_log_value(resource_id), sanitize_log_value(error),
            )
            return Response("Erreur serveur.", status=500)

        sync_name = collection_for(dossier_id)
        record_tombstone(sync_name, resource_id)
        bump_ctag(sync_name)
        record_deletion(
            "task", resource_id,
            dossier_id=dossier_id or "",
            title=existing.get("title", ""),
            status=existing.get("status", ""),
        )
        return Response("", status=204)

    existing_note = _read_component("VJOURNAL", resource_id)
    if existing_note and (existing_note.get("dossier_id") or "") == dossier_id:
        if_match = request.headers.get("If-Match")
        if if_match and if_match != f'"{existing_note.get("etag", "")}"':
            return Response("Precondition Failed", status=412)

        success, error = delete_note(resource_id)
        if not success and error == STALE_ETAG_ERROR:
            # Analyse note delete raced with a concurrent edit inside delete_note().
            log_dav_operation("delete", "dossier", dossier_id=dossier_id or None,
                              status_code=412, reason="modifiee_entre_temps")
            return Response("Precondition Failed", status=412)
        if not success and is_read_unavailable([error]):
            return _resource_unavailable(dossier_id, "delete")
        if not success:
            logger.error(
                "Dossier DAV DELETE (note) failed for %s: %s",
                sanitize_log_value(resource_id), sanitize_log_value(error),
            )
            return Response("Erreur serveur.", status=500)

        sync_name = collection_for(dossier_id)
        record_tombstone(sync_name, resource_id)
        bump_ctag(sync_name)
        record_deletion(
            "note", resource_id,
            dossier_id=dossier_id or "",
            title=existing_note.get("title", ""),
            status=existing_note.get("category", ""),
        )
        return Response("", status=204)

    existing_hearing = _read_component("VEVENT", resource_id)
    if existing_hearing and (existing_hearing.get("dossier_id") or "") == dossier_id:
        if_match = request.headers.get("If-Match")
        if if_match and if_match != f'"{existing_hearing.get("etag", "")}"':
            return Response("Precondition Failed", status=412)

        success, error = delete_hearing(resource_id)
        if not success and is_read_unavailable([error]):
            return _resource_unavailable(dossier_id, "delete")
        if not success:
            logger.error(
                "Dossier DAV DELETE (hearing) failed for %s: %s",
                sanitize_log_value(resource_id), sanitize_log_value(error),
            )
            return Response("Erreur serveur.", status=500)

        sync_name = collection_for(dossier_id)
        record_tombstone(sync_name, resource_id)
        bump_ctag(sync_name)
        record_deletion(
            "hearing", resource_id,
            dossier_id=dossier_id or "",
            title=existing_hearing.get("title", ""),
            status=existing_hearing.get("status", ""),
        )
        disponibilites.rafraichir_disponibilites_best_effort()
        return Response("", status=204)

    return Response("Not Found", status=404)


class _ResourceUnreadable(Exception):
    """The store could not say whether a resource exists."""


def _resource_unavailable(dossier_id: str, operation: str) -> Response:
    """Return 503 + Retry-After on resource read failure (404 causes DavX5 to drop local copies)."""
    log_dav_operation(operation, "dossier", dossier_id=dossier_id or None,
                      status_code=503, reason="lecture_indisponible")
    resp = Response("Service Unavailable", status=503)
    resp.headers["Retry-After"] = "30"
    return resp


def _read_component(component: str, resource_id: str) -> dict | None:
    """Strict single-component read; invalid resource IDs return None instead of raising 503."""
    try:
        return _read_strict(component, resource_id)
    except Exception as exc:
        if not valid_resource_id(resource_id):
            return None
        log_unexpected("dav resource read failed", component=component)
        raise _ResourceUnreadable() from exc


def _resolve_resource(dossier_id: str, resource_id: str):
    """Resolve ``resource_id`` in ``dossier_id`` (VTODO -> VJOURNAL -> VEVENT); raises ``_ResourceUnreadable`` on read failure."""
    task = _read_component("VTODO", resource_id)
    if task and (task.get("dossier_id") or "") == dossier_id:
        return task, task_to_vtodo

    note = _read_component("VJOURNAL", resource_id)
    if note and (note.get("dossier_id") or "") == dossier_id:
        return note, note_to_vjournal

    hearing = _read_component("VEVENT", resource_id)
    if hearing and (hearing.get("dossier_id") or "") == dossier_id:
        return hearing, hearing_to_vevent

    return None


def _detect_component_type(ical_str: str) -> str | None:
    """Detect whether the body contains VEVENT, VTODO or VJOURNAL."""
    if "BEGIN:VEVENT" in ical_str:
        return "VEVENT"
    elif "BEGIN:VTODO" in ical_str:
        return "VTODO"
    elif "BEGIN:VJOURNAL" in ical_str:
        return "VJOURNAL"
    return None


def _extract_resource_id(href: str) -> str | None:
    """Extract the resource ID from a dossier collection href."""
    href = href.rstrip("/")
    if not href.endswith(".ics"):
        return None
    segment = href.rsplit("/", 1)[-1]
    # Strip trailing extension only so client IDs containing ".ics" are preserved.
    return segment.removesuffix(".ics")
