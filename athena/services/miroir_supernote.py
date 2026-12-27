"""Two-way Supernote Manta To-Do mirror (``Athéna <-> Supernote``).

Bookkeeping collection ``supernote_miroir`` uses keyed IDs (``_meta`` and
``task:{athena_task_id}``) and omits ``etag`` (Architecture Rules 6 & 7
bookkeeping exception). All reads fail closed so transient Supernote or
Firestore errors never cancel tasks or drain the tablet.
"""

from __future__ import annotations

import logging
import time
from datetime import date, datetime, timezone
from typing import Any, Optional

from google.cloud.firestore_v1.base_query import FieldFilter

from config import Config
from dav import sync as dav_sync
from models import db, dossier as dossier_model, task as task_model
from tz import MTL, to_mtl
from utils import deadlines
from utils.logging_setup import log_supernote_mirror_event
from utils.noms_fichiers import extraire_prefixe_dossier
from utils.supernote_client import (
    MAX_TITLE_LENGTH,
    SupernoteApiError,
    SupernoteClient,
    decode_task_link_path,
)

logger = logging.getLogger(__name__)

COLLECTION = "supernote_miroir"
META_DOC_ID = "_meta"
TASK_KEY_PREFIX = "task:"
ATHENA_GROUP_TITLE = "Athéna"
COMPLETED_RETENTION_DAYS = 30
MAX_DETAIL_LENGTH = 2000
_PLAFOND_MUTATIONS = 150
_DEFAULT_TASK_TITLE = "Tâche Supernote"
_OPEN_STATUSES = frozenset({"à_faire", "en_cours"})
_ATHENA_NOTE_PREFIXES = ("/note/athéna/", "/note/athena/", "note/athéna/", "note/athena/")


def athena_due_to_supernote_ms(due_date: Optional[datetime]) -> int:
    """Encode a date-only UTC-midnight Athena due date as Montréal noon (epoch ms).

    Supernote displays ``dueTime`` in local tablet time (``America/Toronto``);
    sending UTC midnight shifts the displayed civil day one day earlier.
    """
    if not isinstance(due_date, datetime):
        return 0
    d = due_date.date()
    return int(datetime(d.year, d.month, d.day, 12, 0, tzinfo=MTL).timestamp() * 1000)


def supernote_ms_to_athena_due(due_time: Any) -> Optional[datetime]:
    """Decode a Supernote epoch-ms ``dueTime`` into an Athena UTC-midnight civil date."""
    try:
        ms = int(due_time or 0)
    except (TypeError, ValueError):
        return None
    if ms <= 0:
        return None
    d = datetime.fromtimestamp(ms / 1000.0, tz=MTL).date()
    return datetime(d.year, d.month, d.day, 0, 0, tzinfo=timezone.utc)


def _due_iso_from_ms(due_time: Any) -> str:
    dt = supernote_ms_to_athena_due(due_time)
    return dt.date().isoformat() if dt is not None else ""


def _due_iso_from_athena(due_date: Any) -> str:
    return due_date.date().isoformat() if isinstance(due_date, datetime) else ""


def _completed_ms_from_athena(task_doc: dict[str, Any]) -> int:
    dt = task_doc.get("completed_date") or task_doc.get("updated_at")
    if isinstance(dt, datetime):
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(1, int(dt.timestamp() * 1000))
    return int(time.time() * 1000)


def _completed_within_days(task_doc: dict[str, Any], today: date, days: int) -> bool:
    dt = task_doc.get("completed_date") or task_doc.get("updated_at")
    if not isinstance(dt, datetime):
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    completed_day = to_mtl(dt).date()
    return (today - completed_day).days <= days


def _first_client_name(dossier_doc: Optional[dict[str, Any]]) -> str:
    if not dossier_doc:
        return ""
    clients = dossier_doc.get("clients") or []
    if clients and isinstance(clients[0], dict):
        return str(clients[0].get("name") or "")
    return ""


def _parse_title_prefix(raw_title: str) -> tuple[str, str]:
    """Extract a leading ``[YYYY-NNN]`` or ``YYYY-NNN`` dossier prefix linearly."""
    cleaned = str(raw_title or "").strip()
    if not cleaned:
        return "", ""
    if cleaned.startswith("[") and len(cleaned) >= 10 and cleaned[9] == "]":
        candidate = extraire_prefixe_dossier(cleaned[1:9])
        if candidate:
            rest = cleaned[10:].lstrip(" \t-–—_:")
            return candidate, rest.strip()
    candidate = extraire_prefixe_dossier(cleaned)
    if candidate:
        rest = cleaned[len(candidate):].lstrip(" \t-–—_:")
        return candidate, rest.strip()
    return "", cleaned


def _parse_link_info(links_b64: Optional[str]) -> tuple[bool, str]:
    """Return ``(is_athena_lasso, file_number_from_folder)`` from Supernote ``links``."""
    raw_path = decode_task_link_path(links_b64)
    if not raw_path:
        return False, ""
    normalized = raw_path.replace("\\", "/").strip()
    lowered = normalized.lower()
    if not any(lowered.startswith(prefix) for prefix in _ATHENA_NOTE_PREFIXES):
        return False, ""
    parts = [p for p in normalized.split("/") if p]
    # /Note/Athéna/<folder>/<file>.note -> parts[2] is the dossier folder segment.
    if len(parts) >= 4:
        return True, extraire_prefixe_dossier(parts[2])
    return True, ""


def _format_supernote_title(base_title: str, file_number: str) -> str:
    cleaned = str(base_title or "").strip() or "Tâche"
    fn = str(file_number or "").strip()
    full = f"[{fn}] {cleaned}" if fn else cleaned
    return full[:MAX_TITLE_LENGTH]


def _normalize_sn_fields(sn_task: dict[str, Any]) -> dict[str, Any]:
    raw_status = str(sn_task.get("status") or "needsAction").strip()
    status = "completed" if raw_status == "completed" else "needsAction"
    raw_imp = str(sn_task.get("importance") or "").strip().lower()
    importance = "high" if raw_imp == "high" else ""
    group_id = str(sn_task.get("taskListId") or "").strip()
    try:
        last_mod = int(sn_task.get("lastModified") or 0)
    except (TypeError, ValueError):
        last_mod = 0
    return {
        "task_id": str(sn_task.get("taskId") or "").strip(),
        "title": str(sn_task.get("title") or "").strip(),
        "detail": str(sn_task.get("detail") or ""),
        "status": status,
        "importance": importance,
        "due_iso": _due_iso_from_ms(sn_task.get("dueTime")),
        "due_time": sn_task.get("dueTime"),
        "group_id": group_id,
        "links": sn_task.get("links"),
        "last_modified": last_mod,
    }


def _build_link_doc(
    *,
    athena_task_id: str,
    supernote_task_id: str,
    athena_etag: str,
    supernote_update_time: int,
    sn_title: str,
    sn_detail: str,
    sn_status: str,
    sn_importance: str,
    sn_due_iso: str,
    sn_group_id: str,
    had_dossier_prefix: bool,
    now: datetime,
) -> dict[str, Any]:
    return {
        "athena_task_id": athena_task_id,
        "supernote_task_id": supernote_task_id,
        "athena_etag": athena_etag,
        "supernote_update_time": int(supernote_update_time or 0),
        "sn_title": sn_title,
        "sn_detail": sn_detail,
        "sn_status": sn_status,
        "sn_importance": sn_importance,
        "sn_due_iso": sn_due_iso,
        "sn_group_id": sn_group_id,
        "had_dossier_prefix": bool(had_dossier_prefix),
        "updated_at": now,
    }


def _save_link(athena_task_id: str, link_doc: dict[str, Any]) -> None:
    db.collection(COLLECTION).document(f"{TASK_KEY_PREFIX}{athena_task_id}").set(link_doc)


def _delete_link(athena_task_id: str) -> None:
    db.collection(COLLECTION).document(f"{TASK_KEY_PREFIX}{athena_task_id}").delete()


def _resolve_dossier_by_file_number_strict(
    file_number: str,
    active_by_fn: dict[str, dict[str, Any]],
    cache: dict[str, Optional[dict[str, Any]]],
) -> Optional[dict[str, Any]]:
    fn = str(file_number or "").strip()
    if not fn:
        return None
    if fn in active_by_fn:
        return active_by_fn[fn]
    if fn in cache:
        return cache[fn]
    query = (
        db.collection(dossier_model.COLLECTION)
        .where(filter=FieldFilter("file_number", "==", fn))
        .limit(1)
    )
    found: Optional[dict[str, Any]] = None
    for snap in query.stream():
        doc = snap.to_dict() or {}
        if not doc.get("id"):
            doc["id"] = snap.id
        found = doc
        break
    cache[fn] = found
    return found


def _build_default_client() -> SupernoteClient:
    return SupernoteClient(
        Config.SUPERNOTE_URL,
        Config.SUPERNOTE_API_KEY,
        cf_client_id=Config.SUPERNOTE_CF_ACCESS_CLIENT_ID,
        cf_client_secret=Config.SUPERNOTE_CF_ACCESS_SECRET,
    )


def _ensure_athena_group(
    client: SupernoteClient,
    groups: list[dict[str, Any]],
    meta_doc: dict[str, Any],
    now: datetime,
) -> str:
    by_id = {
        str(g.get("taskListId") or "").strip(): g
        for g in groups
        if str(g.get("taskListId") or "").strip()
    }
    stored_id = str(meta_doc.get("athena_group_id") or "").strip()
    if stored_id and stored_id in by_id:
        return stored_id

    for g in groups:
        if (g.get("title") or "").strip() == ATHENA_GROUP_TITLE:
            gid = str(g.get("taskListId") or "").strip()
            if gid:
                db.collection(COLLECTION).document(META_DOC_ID).set(
                    {"athena_group_id": gid, "updated_at": now}
                )
                return gid

    gid = client.create_group(ATHENA_GROUP_TITLE)
    db.collection(COLLECTION).document(META_DOC_ID).set(
        {"athena_group_id": gid, "updated_at": now}
    )
    return gid


def _merge_conflict_detail(existing_desc: str, manta_detail: str) -> Optional[str]:
    clean_manta = str(manta_detail or "").strip()
    if not clean_manta:
        return None
    clean_existing = str(existing_desc or "").strip()
    if clean_manta in clean_existing:
        return None
    if not clean_existing:
        return clean_manta[:MAX_DETAIL_LENGTH]
    return f"{clean_existing}\n\n--- Supernote ---\n{clean_manta}"[:MAX_DETAIL_LENGTH]


def executer_synchro(client: Optional[SupernoteClient] = None) -> dict[str, Any]:
    """Run one full two-way To-Do sync pass (``Manta -> Athena``, then ``Athena -> Manta``).

    Any Firestore or Supernote read error raises before any mutation occurs.
    """
    sn_client = client or _build_default_client()
    now = datetime.now(timezone.utc)
    today = deadlines.today_mtl()

    # ── Strict fail-closed reads ────────────────────────────────────────
    active_dossiers: list[dict[str, Any]] = []
    for status in dav_sync.ACTIVE_DOSSIER_STATUSES:
        active_dossiers.extend(dossier_model.list_dossiers_by_status_strict(status))
    active_by_id = {d["id"]: d for d in active_dossiers if d.get("id")}
    active_by_fn = {
        str(d.get("file_number") or "").strip(): d
        for d in active_dossiers
        if str(d.get("file_number") or "").strip()
    }
    dossier_fn_cache: dict[str, Optional[dict[str, Any]]] = {}

    athena_tasks_by_id: dict[str, dict[str, Any]] = {}
    for t in task_model.list_tasks_without_dossier_strict():
        if t.get("id"):
            athena_tasks_by_id[t["id"]] = t
    for did in active_by_id:
        for t in task_model.list_tasks_strict(did):
            if t.get("id"):
                athena_tasks_by_id[t["id"]] = t

    meta_doc: dict[str, Any] = {}
    links_by_athena_id: dict[str, dict[str, Any]] = {}
    for snap in db.collection(COLLECTION).stream():
        data = snap.to_dict() or {}
        if snap.id == META_DOC_ID:
            meta_doc = data
        elif snap.id.startswith(TASK_KEY_PREFIX):
            aid = snap.id[len(TASK_KEY_PREFIX):]
            if aid:
                links_by_athena_id[aid] = data

    # Fetch mapped tasks whose dossier is no longer active (strict read).
    for aid in list(links_by_athena_id):
        if aid not in athena_tasks_by_id:
            fetched = task_model.get_task_strict(aid)
            if fetched is not None:
                athena_tasks_by_id[aid] = fetched

    groups = sn_client.list_groups()
    raw_sn_tasks = sn_client.list_tasks()
    sn_by_id: dict[str, dict[str, Any]] = {}
    for raw in raw_sn_tasks:
        norm = _normalize_sn_fields(raw)
        if norm["task_id"]:
            sn_by_id[norm["task_id"]] = norm

    athena_group_id = _ensure_athena_group(sn_client, groups, meta_doc, now)

    counters = {
        "active_dossiers": len(active_by_id),
        "created_remote": 0,
        "updated_remote": 0,
        "drained_remote": 0,
        "created_local": 0,
        "updated_local": 0,
        "cancelled_local": 0,
        "conflicts": 0,
        "errors": 0,
        "remaining": 0,
    }
    mutations = 0
    force_push_ids: set[str] = set()

    def _budget_available() -> bool:
        return mutations < _PLAFOND_MUTATIONS

    # ── Pass 1: Inbound (Manta -> Athena) ───────────────────────────────
    mapped_sn_ids: set[str] = set()
    for aid, link in list(links_by_athena_id.items()):
        sn_id = str(link.get("supernote_task_id") or "").strip()
        if sn_id:
            mapped_sn_ids.add(sn_id)
        athena_task = athena_tasks_by_id.get(aid)
        sn_task = sn_by_id.get(sn_id) if sn_id else None

        if athena_task is None:
            if sn_task is not None:
                if not _budget_available():
                    counters["remaining"] += 1
                    continue
                mutations += 1
                try:
                    sn_client.delete_task(sn_id)
                    counters["drained_remote"] += 1
                except SupernoteApiError as exc:
                    log_supernote_mirror_event(
                        "miroir_supernote_task_error",
                        outcome="failure",
                        direction="outbound",
                        reason=exc.reason,
                        status_code=exc.status_code,
                        task_id=aid,
                    )
                    counters["errors"] += 1
                    continue
            _delete_link(aid)
            links_by_athena_id.pop(aid, None)
            continue

        if sn_task is None:
            # Deleted on the Manta: mark the task annulée in Athena (never hard-delete).
            if athena_task.get("status") != "annulée":
                updated, errs = task_model.update_task(
                    aid,
                    {"status": "annulée"},
                    expected_etag=athena_task.get("etag"),
                )
                if errs or updated is None:
                    log_supernote_mirror_event(
                        "miroir_supernote_task_error",
                        outcome="refused",
                        direction="inbound",
                        reason="cancel_refused",
                        task_id=aid,
                    )
                    counters["errors"] += 1
                    continue
                dav_sync.bump_ctag(dav_sync.collection_for(updated.get("dossier_id")))
                athena_tasks_by_id[aid] = updated
                counters["cancelled_local"] += 1
            _delete_link(aid)
            links_by_athena_id.pop(aid, None)
            continue

        # Cancelled in Athena: let Pass 2 drain it off the Manta.
        if athena_task.get("status") == "annulée":
            continue

        cur_sig = (
            sn_task["title"],
            sn_task["detail"],
            sn_task["status"],
            sn_task["importance"],
            sn_task["due_iso"],
        )
        old_sig = (
            str(link.get("sn_title") or ""),
            str(link.get("sn_detail") or ""),
            str(link.get("sn_status") or "needsAction"),
            str(link.get("sn_importance") or ""),
            str(link.get("sn_due_iso") or ""),
        )
        manta_changed = cur_sig != old_sig
        athena_changed = str(athena_task.get("etag") or "") != str(
            link.get("athena_etag") or ""
        )

        if not manta_changed:
            continue

        if athena_changed:
            # Simultaneous edit conflict: Athena wins structured fields; preserve distinct Manta detail.
            counters["conflicts"] += 1
            if sn_task["detail"] != str(link.get("sn_detail") or ""):
                merged_desc = _merge_conflict_detail(
                    str(athena_task.get("description") or ""),
                    sn_task["detail"],
                )
                if merged_desc is not None:
                    updated, errs = task_model.update_task(
                        aid,
                        {"description": merged_desc},
                        expected_etag=athena_task.get("etag"),
                    )
                    if updated is not None and not errs:
                        dav_sync.bump_ctag(
                            dav_sync.collection_for(updated.get("dossier_id"))
                        )
                        athena_tasks_by_id[aid] = updated
                    else:
                        log_supernote_mirror_event(
                            "miroir_supernote_task_error",
                            outcome="refused",
                            direction="inbound",
                            reason="conflict_merge_refused",
                            task_id=aid,
                        )
                        counters["errors"] += 1
            force_push_ids.add(aid)
            continue

        # Only Manta changed -> apply inbound edit through models/task.py.
        old_status = str(athena_task.get("status") or "à_faire")
        if sn_task["status"] == "completed":
            target_status = "terminée"
        elif old_status in _OPEN_STATUSES:
            target_status = old_status
        else:
            target_status = "à_faire"

        if sn_task["importance"] == "high":
            target_priority = "haute"
        elif str(link.get("sn_importance") or "") == "high":
            target_priority = "normale"
        else:
            target_priority = str(athena_task.get("priority") or "normale")

        prefix_fn, stripped_title = _parse_title_prefix(sn_task["title"])
        old_did = athena_task.get("dossier_id")
        patch: dict[str, Any] = {
            "status": target_status,
            "priority": target_priority,
            "due_date": supernote_ms_to_athena_due(sn_task["due_time"]),
            "description": sn_task["detail"][:MAX_DETAIL_LENGTH],
        }
        if prefix_fn:
            matched_dossier = _resolve_dossier_by_file_number_strict(
                prefix_fn, active_by_fn, dossier_fn_cache
            )
            if matched_dossier is not None:
                patch["title"] = stripped_title or str(athena_task.get("title") or _DEFAULT_TASK_TITLE)
                patch["dossier_id"] = matched_dossier["id"]
                patch["dossier_title"] = str(matched_dossier.get("title") or "")
                patch["dossier_number"] = str(matched_dossier.get("file_number") or "")
                patch["client_name"] = _first_client_name(matched_dossier)
            else:
                patch["title"] = sn_task["title"] or str(athena_task.get("title") or _DEFAULT_TASK_TITLE)
                if prefix_fn != str(athena_task.get("dossier_number") or "").strip():
                    patch["dossier_id"] = None
                    patch["dossier_title"] = ""
                    patch["dossier_number"] = ""
                    patch["client_name"] = ""
        else:
            patch["title"] = sn_task["title"] or str(athena_task.get("title") or _DEFAULT_TASK_TITLE)
            if link.get("had_dossier_prefix"):
                patch["dossier_id"] = None
                patch["dossier_title"] = ""
                patch["dossier_number"] = ""
                patch["client_name"] = ""

        updated, errs = task_model.update_task(
            aid,
            patch,
            expected_etag=athena_task.get("etag"),
            require_step_follow=True,
        )
        if errs or updated is None:
            log_supernote_mirror_event(
                "miroir_supernote_task_error",
                outcome="refused",
                direction="inbound",
                reason="model_refused",
                task_id=aid,
            )
            force_push_ids.add(aid)
            continue

        dav_sync.relocate_resource(
            aid,
            old_dossier_id=old_did,
            new_dossier_id=updated.get("dossier_id"),
        )
        athena_tasks_by_id[aid] = updated
        new_link = _build_link_doc(
            athena_task_id=aid,
            supernote_task_id=sn_id,
            athena_etag=str(updated.get("etag") or ""),
            supernote_update_time=sn_task["last_modified"],
            sn_title=sn_task["title"],
            sn_detail=sn_task["detail"],
            sn_status=sn_task["status"],
            sn_importance=sn_task["importance"],
            sn_due_iso=sn_task["due_iso"],
            sn_group_id=sn_task["group_id"],
            had_dossier_prefix=bool(updated.get("dossier_id")),
            now=now,
        )
        _save_link(aid, new_link)
        links_by_athena_id[aid] = new_link
        counters["updated_local"] += 1

    # Unmapped Supernote tasks: import from Athéna list or eligible Inbox tasks.
    for sn_id, sn_task in sn_by_id.items():
        if sn_id in mapped_sn_ids:
            continue
        in_athena_group = sn_task["group_id"] == athena_group_id
        in_inbox = sn_task["group_id"] == ""
        prefix_fn, stripped_title = _parse_title_prefix(sn_task["title"])
        is_athena_lasso, link_fn = _parse_link_info(sn_task["links"])

        matched_dossier = _resolve_dossier_by_file_number_strict(
            prefix_fn, active_by_fn, dossier_fn_cache
        )
        used_title_prefix = matched_dossier is not None
        if matched_dossier is None and link_fn:
            matched_dossier = _resolve_dossier_by_file_number_strict(
                link_fn, active_by_fn, dossier_fn_cache
            )

        eligible = in_athena_group or (
            in_inbox and (matched_dossier is not None or is_athena_lasso)
        )
        if not eligible:
            continue

        if matched_dossier is not None:
            raw_new_title = stripped_title if used_title_prefix else sn_task["title"]
            create_data: dict[str, Any] = {
                "title": (raw_new_title or "").strip() or _DEFAULT_TASK_TITLE,
                "dossier_id": matched_dossier["id"],
                "dossier_title": str(matched_dossier.get("title") or ""),
                "dossier_number": str(matched_dossier.get("file_number") or ""),
                "client_name": _first_client_name(matched_dossier),
            }
        else:
            create_data = {
                "title": sn_task["title"].strip() or _DEFAULT_TASK_TITLE,
                "dossier_id": None,
            }

        create_data.update({
            "description": sn_task["detail"][:MAX_DETAIL_LENGTH],
            "status": "terminée" if sn_task["status"] == "completed" else "à_faire",
            "priority": "haute" if sn_task["importance"] == "high" else "normale",
            "due_date": supernote_ms_to_athena_due(sn_task["due_time"]),
        })

        created, errs = task_model.create_task(create_data)
        if errs or created is None:
            log_supernote_mirror_event(
                "miroir_supernote_task_error",
                outcome="refused",
                direction="inbound",
                reason="create_refused",
            )
            counters["errors"] += 1
            continue

        new_id = created["id"]
        dav_sync.relocate_resource(
            new_id,
            old_dossier_id=None,
            new_dossier_id=created.get("dossier_id"),
            created=True,
        )
        athena_tasks_by_id[new_id] = created
        new_link = _build_link_doc(
            athena_task_id=new_id,
            supernote_task_id=sn_id,
            athena_etag=str(created.get("etag") or ""),
            supernote_update_time=sn_task["last_modified"],
            sn_title=sn_task["title"],
            sn_detail=sn_task["detail"],
            sn_status=sn_task["status"],
            sn_importance=sn_task["importance"],
            sn_due_iso=sn_task["due_iso"],
            sn_group_id=sn_task["group_id"],
            had_dossier_prefix=bool(created.get("dossier_id")),
            now=now,
        )
        _save_link(new_id, new_link)
        links_by_athena_id[new_id] = new_link
        counters["created_local"] += 1

    # ── Pass 2: Outbound (Athena -> Manta) ──────────────────────────────
    desired: dict[str, tuple[dict[str, Any], Optional[dict[str, Any]]]] = {}
    for aid, t in athena_tasks_by_id.items():
        did = t.get("dossier_id")
        if did:
            d_doc = active_by_id.get(did)
            if d_doc is None:
                continue
        else:
            d_doc = None
        st = str(t.get("status") or "")
        if st in _OPEN_STATUSES:
            desired[aid] = (t, d_doc)
        elif st == "terminée" and _completed_within_days(t, today, COMPLETED_RETENTION_DAYS):
            desired[aid] = (t, d_doc)

    # Drain tasks no longer eligible on the tablet (closed dossiers, annulée, old terminée).
    for aid, link in list(links_by_athena_id.items()):
        if aid in desired:
            continue
        if not _budget_available():
            counters["remaining"] += 1
            continue
        mutations += 1
        sn_id = str(link.get("supernote_task_id") or "").strip()
        try:
            if sn_id:
                sn_client.delete_task(sn_id)
            _delete_link(aid)
            links_by_athena_id.pop(aid, None)
            counters["drained_remote"] += 1
        except SupernoteApiError as exc:
            log_supernote_mirror_event(
                "miroir_supernote_task_error",
                outcome="failure",
                direction="outbound",
                reason=exc.reason,
                status_code=exc.status_code,
                task_id=aid,
            )
            counters["errors"] += 1

    # Create or update desired tasks on Supernote.
    for aid, (t, d_doc) in desired.items():
        fn = str(d_doc.get("file_number") or "").strip() if d_doc else ""
        want_title = _format_supernote_title(str(t.get("title") or ""), fn)
        want_detail = str(t.get("description") or "")[:MAX_DETAIL_LENGTH]
        want_status = "completed" if t.get("status") == "terminée" else "needsAction"
        want_imp = "high" if t.get("priority") == "haute" else ""
        want_due_ms = athena_due_to_supernote_ms(t.get("due_date"))
        want_due_iso = _due_iso_from_athena(t.get("due_date"))
        want_completed_ms = (
            _completed_ms_from_athena(t) if want_status == "completed" else 0
        )

        link = links_by_athena_id.get(aid)
        if link is None:
            if not _budget_available():
                counters["remaining"] += 1
                continue
            mutations += 1
            now_ms = int(time.time() * 1000)
            try:
                sn_id = sn_client.create_task(
                    title=want_title,
                    task_list_id=athena_group_id,
                    detail=want_detail,
                    status=want_status,
                    importance=want_imp or None,
                    due_time=want_due_ms,
                    completed_time=want_completed_ms,
                    last_modified=now_ms,
                )
            except SupernoteApiError as exc:
                log_supernote_mirror_event(
                    "miroir_supernote_task_error",
                    outcome="failure",
                    direction="outbound",
                    reason=exc.reason,
                    status_code=exc.status_code,
                    task_id=aid,
                )
                counters["errors"] += 1
                continue
            new_link = _build_link_doc(
                athena_task_id=aid,
                supernote_task_id=sn_id,
                athena_etag=str(t.get("etag") or ""),
                supernote_update_time=now_ms,
                sn_title=want_title,
                sn_detail=want_detail,
                sn_status=want_status,
                sn_importance=want_imp,
                sn_due_iso=want_due_iso,
                sn_group_id=athena_group_id,
                had_dossier_prefix=bool(fn),
                now=now,
            )
            _save_link(aid, new_link)
            links_by_athena_id[aid] = new_link
            counters["created_remote"] += 1
            continue

        want_tuple = (
            want_title,
            want_detail,
            want_status,
            want_imp,
            want_due_iso,
            athena_group_id,
        )
        have_tuple = (
            str(link.get("sn_title") or ""),
            str(link.get("sn_detail") or ""),
            str(link.get("sn_status") or "needsAction"),
            str(link.get("sn_importance") or ""),
            str(link.get("sn_due_iso") or ""),
            str(link.get("sn_group_id") or ""),
        )
        etag_changed = str(t.get("etag") or "") != str(link.get("athena_etag") or "")
        remote_differs = want_tuple != have_tuple or aid in force_push_ids

        if not etag_changed and not remote_differs:
            continue

        sn_id = str(link.get("supernote_task_id") or "").strip()
        new_mod_ms = int(link.get("supernote_update_time") or 0)
        if remote_differs:
            if not _budget_available():
                counters["remaining"] += 1
                continue
            mutations += 1
            new_mod_ms = max(int(time.time() * 1000), new_mod_ms + 1)
            try:
                sn_client.update_task(
                    sn_id,
                    title=want_title,
                    task_list_id=athena_group_id,
                    detail=want_detail,
                    status=want_status,
                    importance=want_imp or None,
                    due_time=want_due_ms,
                    completed_time=want_completed_ms,
                    last_modified=new_mod_ms,
                )
            except SupernoteApiError as exc:
                log_supernote_mirror_event(
                    "miroir_supernote_task_error",
                    outcome="failure",
                    direction="outbound",
                    reason=exc.reason,
                    status_code=exc.status_code,
                    task_id=aid,
                )
                counters["errors"] += 1
                continue
            counters["updated_remote"] += 1

        updated_link = _build_link_doc(
            athena_task_id=aid,
            supernote_task_id=sn_id,
            athena_etag=str(t.get("etag") or ""),
            supernote_update_time=new_mod_ms,
            sn_title=want_title,
            sn_detail=want_detail,
            sn_status=want_status,
            sn_importance=want_imp,
            sn_due_iso=want_due_iso,
            sn_group_id=athena_group_id,
            had_dossier_prefix=bool(fn),
            now=now,
        )
        _save_link(aid, updated_link)
        links_by_athena_id[aid] = updated_link

    log_supernote_mirror_event("miroir_supernote_sweep", outcome="success", **counters)
    return {"actif": True, **counters}
