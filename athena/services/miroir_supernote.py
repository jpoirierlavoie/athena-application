"""Two-way Supernote Manta To-Do mirror (``Athéna <-> Supernote``).

Maintains one To-Do list per active dossier (``YYYY-NNN — Client``) plus
``Athéna — Général`` with unprefixed task titles, syncing open tasks
(``à_faire``, ``en_cours``) and draining completed/closed tasks off the tablet.
Bookkeeping collection ``supernote_miroir`` uses keyed IDs (``_meta`` and
``task:{athena_task_id}``) and omits ``etag`` (Architecture Rules 6 & 7
bookkeeping exception). All reads fail closed so transient Supernote or
Firestore errors never cancel tasks or drain the tablet.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from google.cloud.firestore_v1.base_query import FieldFilter

from config import Config
from dav import sync as dav_sync
from models import db, dossier as dossier_model, task as task_model
from services import miroir_supernote_fichiers
from tz import MTL
from utils.logging_setup import log_supernote_mirror_event
from utils.noms_fichiers import extraire_prefixe_dossier
from utils.supernote_client import (
    MAX_TITLE_LENGTH,
    SupernoteApiError,
    SupernoteClient,
    decode_task_link_path,
)

COLLECTION = "supernote_miroir"
META_DOC_ID = "_meta"
TASK_KEY_PREFIX = "task:"
GENERAL_GROUP_TITLE = "Athéna — Général"
LEGACY_GROUP_TITLE = "Athéna"
MAX_DETAIL_LENGTH = 2000
_PLAFOND_MUTATIONS = 150
SYNC_TIME_BUDGET_SECONDS = 40.0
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


def _first_client_name(dossier_doc: Optional[dict[str, Any]]) -> str:
    if not dossier_doc:
        return ""
    clients = dossier_doc.get("clients") or []
    if clients and isinstance(clients[0], dict):
        return str(clients[0].get("name") or "")
    return ""


def _format_dossier_group_title(dossier_doc: dict[str, Any]) -> str:
    fn = str(dossier_doc.get("file_number") or "").strip()
    label = (_first_client_name(dossier_doc) or str(dossier_doc.get("title") or "")).strip()
    full = f"{fn} — {label}" if (fn and label) else (fn or label or "Dossier")
    return full[:MAX_TITLE_LENGTH]


def _format_task_title(base_title: str) -> str:
    return (str(base_title or "").strip() or "Tâche")[:MAX_TITLE_LENGTH]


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
        "updated_at": now,
    }


def _save_link(athena_task_id: str, link_doc: dict[str, Any]) -> None:
    db.collection(COLLECTION).document(f"{TASK_KEY_PREFIX}{athena_task_id}").set(link_doc)


def _delete_link(athena_task_id: str) -> None:
    db.collection(COLLECTION).document(f"{TASK_KEY_PREFIX}{athena_task_id}").delete()


def _save_meta(
    *,
    general_group_id: str,
    dossier_groups: dict[str, dict[str, str]],
    legacy_group_id: str,
    now: datetime,
) -> None:
    db.collection(COLLECTION).document(META_DOC_ID).set({
        "general_group_id": general_group_id,
        "dossier_groups": dossier_groups,
        "legacy_group_id": legacy_group_id,
        "updated_at": now,
    })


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


def _get_dossier_by_id_strict(
    dossier_id: str,
    active_by_id: dict[str, dict[str, Any]],
    cache: dict[str, Optional[dict[str, Any]]],
) -> Optional[dict[str, Any]]:
    did = str(dossier_id or "").strip()
    if not did:
        return None
    if did in active_by_id:
        return active_by_id[did]
    if did in cache:
        return cache[did]
    snap = db.collection(dossier_model.COLLECTION).document(did).get()
    if snap.exists:
        doc = snap.to_dict() or {}
        if not doc.get("id"):
            doc["id"] = snap.id
        cache[did] = doc
    else:
        cache[did] = None
    return cache[did]


def _build_default_client() -> SupernoteClient:
    return SupernoteClient(
        Config.SUPERNOTE_URL,
        Config.SUPERNOTE_API_KEY,
        cf_client_id=Config.SUPERNOTE_CF_ACCESS_CLIENT_ID,
        cf_client_secret=Config.SUPERNOTE_CF_ACCESS_SECRET,
    )


def _ensure_active_groups(
    client: SupernoteClient,
    groups: list[dict[str, Any]],
    active_dossiers: list[dict[str, Any]],
    meta_doc: dict[str, Any],
    now: datetime,
) -> tuple[str, dict[str, dict[str, str]], str, int]:
    """Ensure ``Athéna — Général`` and one list per active dossier exist on Supernote."""
    remote_by_id: dict[str, dict[str, Any]] = {}
    remote_by_title: dict[str, str] = {}
    for g in groups:
        gid = str(g.get("taskListId") or "").strip()
        if not gid:
            continue
        remote_by_id[gid] = g
        gtitle = str(g.get("title") or "").strip()
        if gtitle and gtitle not in remote_by_title:
            remote_by_title[gtitle] = gid

    stored_general = str(meta_doc.get("general_group_id") or "").strip()
    legacy_group_id = str(
        meta_doc.get("legacy_group_id") or meta_doc.get("athena_group_id") or ""
    ).strip()
    if legacy_group_id and legacy_group_id not in remote_by_id:
        legacy_group_id = ""
    if not legacy_group_id and LEGACY_GROUP_TITLE in remote_by_title:
        legacy_group_id = remote_by_title[LEGACY_GROUP_TITLE]

    groups_created = 0
    if stored_general and stored_general in remote_by_id:
        general_group_id = stored_general
        if (remote_by_id[general_group_id].get("title") or "").strip() != GENERAL_GROUP_TITLE:
            client.update_group(general_group_id, GENERAL_GROUP_TITLE)
    elif GENERAL_GROUP_TITLE in remote_by_title:
        general_group_id = remote_by_title[GENERAL_GROUP_TITLE]
    else:
        general_group_id = client.create_group(GENERAL_GROUP_TITLE)
        groups_created += 1

    raw_stored_dgroups = meta_doc.get("dossier_groups")
    stored_dossier_groups: dict[str, dict[str, str]] = (
        dict(raw_stored_dgroups) if isinstance(raw_stored_dgroups, dict) else {}
    )
    dossier_groups: dict[str, dict[str, str]] = {}
    claimed_gids: set[str] = {general_group_id}

    # Retain stored mappings for closed dossiers still present on Supernote so
    # Pass 1 can import any new tasks from them before end-of-pass cleanup.
    active_ids = {d["id"] for d in active_dossiers if d.get("id")}
    for did, entry in stored_dossier_groups.items():
        if did in active_ids or not isinstance(entry, dict):
            continue
        gid = str(entry.get("group_id") or "").strip()
        if gid and gid in remote_by_id:
            dossier_groups[did] = {
                "group_id": gid,
                "title": str(entry.get("title") or ""),
            }
            claimed_gids.add(gid)

    for d_doc in sorted(
        active_dossiers, key=lambda d: str(d.get("file_number") or "")
    ):
        did = d_doc.get("id")
        if not did:
            continue
        want_title = _format_dossier_group_title(d_doc)
        prev_entry = stored_dossier_groups.get(did)
        prev_gid = (
            str(prev_entry.get("group_id") or "").strip()
            if isinstance(prev_entry, dict)
            else ""
        )
        if prev_gid and prev_gid in remote_by_id and prev_gid not in claimed_gids:
            gid = prev_gid
            if (remote_by_id[gid].get("title") or "").strip() != want_title:
                client.update_group(gid, want_title)
        elif (
            want_title in remote_by_title
            and remote_by_title[want_title] not in claimed_gids
        ):
            gid = remote_by_title[want_title]
        else:
            gid = client.create_group(want_title)
            groups_created += 1
        dossier_groups[did] = {"group_id": gid, "title": want_title}
        claimed_gids.add(gid)

    _save_meta(
        general_group_id=general_group_id,
        dossier_groups=dossier_groups,
        legacy_group_id=legacy_group_id,
        now=now,
    )
    return general_group_id, dossier_groups, legacy_group_id, groups_created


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


def executer_synchro(
    client: Optional[SupernoteClient] = None,
    *,
    quiet_window_ms: int = miroir_supernote_fichiers.DEFAULT_QUIET_WINDOW_MS,
    mark_hold_ms: int = miroir_supernote_fichiers.DEFAULT_MARK_HOLD_MS,
    budget_seconds: float = SYNC_TIME_BUDGET_SECONDS,
    transcribe_page_fn: Optional[Callable[..., str]] = None,
) -> dict[str, Any]:
    """Run one full Athena <-> Supernote sync pass (To-Do, handwritten notes, briefcase).

    Any Firestore or Supernote read error raises before any mutation occurs.
    """
    sn_client = client or _build_default_client()
    now = datetime.now(timezone.utc)
    deadline_mono = time.monotonic() + float(budget_seconds)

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
    dossier_id_cache: dict[str, Optional[dict[str, Any]]] = {}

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

    (
        general_group_id,
        dossier_groups,
        legacy_group_id,
        groups_created,
    ) = _ensure_active_groups(sn_client, groups, active_dossiers, meta_doc, now)

    managed_group_to_dossier_id: dict[str, Optional[str]] = {
        general_group_id: None,
    }
    if legacy_group_id and legacy_group_id != general_group_id:
        managed_group_to_dossier_id[legacy_group_id] = None
    for did, info in dossier_groups.items():
        gid = str(info.get("group_id") or "").strip()
        if gid:
            managed_group_to_dossier_id[gid] = did

    # Track live Supernote task -> group_id to guarantee delete_group never
    # runs on a non-empty list (Supernote deletes groups by cascading tasks).
    live_task_groups: dict[str, str] = {
        sn_id: sn_task["group_id"] for sn_id, sn_task in sn_by_id.items()
    }

    counters = {
        "active_dossiers": len(active_by_id),
        "groups_created": groups_created,
        "groups_deleted": 0,
        "created_remote": 0,
        "updated_remote": 0,
        "drained_remote": 0,
        "created_local": 0,
        "updated_local": 0,
        "cancelled_local": 0,
        "conflicts": 0,
        "notes_imported": 0,
        "notes_updated": 0,
        "notes_deferred": 0,
        "marks_imported": 0,
        "marks_updated": 0,
        "briefcase_uploaded": 0,
        "briefcase_deleted": 0,
        "rapports_uploaded": 0,
        "folders_archived": 0,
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
                    live_task_groups.pop(sn_id, None)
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

        # Already closed in Athena (annulée or terminée): let Pass 2 drain it.
        if str(athena_task.get("status") or "") not in _OPEN_STATUSES:
            continue

        old_group_id = str(link.get("sn_group_id") or legacy_group_id or "")
        cur_sig = (
            sn_task["title"],
            sn_task["detail"],
            sn_task["status"],
            sn_task["importance"],
            sn_task["due_iso"],
            sn_task["group_id"],
        )
        old_sig = (
            str(link.get("sn_title") or ""),
            str(link.get("sn_detail") or ""),
            str(link.get("sn_status") or "needsAction"),
            str(link.get("sn_importance") or ""),
            str(link.get("sn_due_iso") or ""),
            old_group_id,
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
        old_fn = str(athena_task.get("dossier_number") or "").strip()
        group_moved = sn_task["group_id"] != old_group_id

        patch: dict[str, Any] = {
            "status": target_status,
            "priority": target_priority,
            "due_date": supernote_ms_to_athena_due(sn_task["due_time"]),
            "description": sn_task["detail"][:MAX_DETAIL_LENGTH],
        }

        matched_by_prefix = (
            _resolve_dossier_by_file_number_strict(
                prefix_fn, active_by_fn, dossier_fn_cache
            )
            if prefix_fn
            else None
        )
        if matched_by_prefix is not None:
            patch["title"] = stripped_title or str(
                athena_task.get("title") or _DEFAULT_TASK_TITLE
            )
            patch["dossier_id"] = matched_by_prefix["id"]
            patch["dossier_title"] = str(matched_by_prefix.get("title") or "")
            patch["dossier_number"] = str(matched_by_prefix.get("file_number") or "")
            patch["client_name"] = _first_client_name(matched_by_prefix)
            force_push_ids.add(aid)
        elif group_moved:
            target_gid = sn_task["group_id"]
            if target_gid == general_group_id or target_gid == "":
                patch["dossier_id"] = None
                patch["dossier_title"] = ""
                patch["dossier_number"] = ""
                patch["client_name"] = ""
            elif target_gid in managed_group_to_dossier_id:
                target_did = managed_group_to_dossier_id[target_gid]
                if target_did is None:
                    patch["dossier_id"] = None
                    patch["dossier_title"] = ""
                    patch["dossier_number"] = ""
                    patch["client_name"] = ""
                else:
                    target_d = _get_dossier_by_id_strict(
                        target_did, active_by_id, dossier_id_cache
                    )
                    if target_d is not None:
                        patch["dossier_id"] = target_d["id"]
                        patch["dossier_title"] = str(target_d.get("title") or "")
                        patch["dossier_number"] = str(target_d.get("file_number") or "")
                        patch["client_name"] = _first_client_name(target_d)
            else:
                # Moved to an unmanaged personal list: keep Athena dossier and restore on Pass 2.
                force_push_ids.add(aid)
            cleaned_title = (
                stripped_title if (prefix_fn and prefix_fn == old_fn) else sn_task["title"]
            )
            patch["title"] = cleaned_title or str(
                athena_task.get("title") or _DEFAULT_TASK_TITLE
            )
        else:
            cleaned_title = (
                stripped_title if (prefix_fn and prefix_fn == old_fn) else sn_task["title"]
            )
            patch["title"] = cleaned_title or str(
                athena_task.get("title") or _DEFAULT_TASK_TITLE
            )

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
            now=now,
        )
        _save_link(aid, new_link)
        links_by_athena_id[aid] = new_link
        counters["updated_local"] += 1

    # Unmapped Supernote tasks: import from any Athena-managed list or eligible Inbox tasks.
    for sn_id, sn_task in sn_by_id.items():
        if sn_id in mapped_sn_ids:
            continue
        in_managed_group = sn_task["group_id"] in managed_group_to_dossier_id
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
        if matched_dossier is None and in_managed_group:
            gid_dossier_id = managed_group_to_dossier_id.get(sn_task["group_id"])
            if gid_dossier_id:
                matched_dossier = _get_dossier_by_id_strict(
                    gid_dossier_id, active_by_id, dossier_id_cache
                )

        eligible = in_managed_group or (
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
            now=now,
        )
        _save_link(new_id, new_link)
        links_by_athena_id[new_id] = new_link
        counters["created_local"] += 1

    # ── Pass 2: Outbound (Athena -> Manta, open tasks only) ─────────────
    desired: dict[str, tuple[dict[str, Any], Optional[dict[str, Any]]]] = {}
    for aid, t in athena_tasks_by_id.items():
        if str(t.get("status") or "") not in _OPEN_STATUSES:
            continue
        did = t.get("dossier_id")
        if did:
            d_doc = active_by_id.get(did)
            if d_doc is None:
                continue
        else:
            d_doc = None
        desired[aid] = (t, d_doc)

    # Drain tasks no longer eligible on the tablet (completed, cancelled, closed dossiers).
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
                live_task_groups.pop(sn_id, None)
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

    # Create or update desired open tasks in their target Supernote list.
    for aid, (t, d_doc) in desired.items():
        want_group_id = (
            dossier_groups[d_doc["id"]]["group_id"]
            if d_doc is not None
            else general_group_id
        )
        want_title = _format_task_title(str(t.get("title") or ""))
        want_detail = str(t.get("description") or "")[:MAX_DETAIL_LENGTH]
        want_status = "needsAction"
        want_imp = "high" if t.get("priority") == "haute" else ""
        want_due_ms = athena_due_to_supernote_ms(t.get("due_date"))
        want_due_iso = _due_iso_from_athena(t.get("due_date"))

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
                    task_list_id=want_group_id,
                    detail=want_detail,
                    status=want_status,
                    importance=want_imp or None,
                    due_time=want_due_ms,
                    completed_time=0,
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
            live_task_groups[sn_id] = want_group_id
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
                sn_group_id=want_group_id,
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
            want_group_id,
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
                    task_list_id=want_group_id,
                    detail=want_detail,
                    status=want_status,
                    importance=want_imp or None,
                    due_time=want_due_ms,
                    completed_time=0,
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
            live_task_groups[sn_id] = want_group_id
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
            sn_group_id=want_group_id,
            now=now,
        )
        _save_link(aid, updated_link)
        links_by_athena_id[aid] = updated_link

    # ── Safe cleanup of empty obsolete / legacy groups ──────────────────
    if counters["errors"] == 0 and counters["remaining"] == 0:
        occupied_group_ids = {gid for gid in live_task_groups.values() if gid}
        meta_dirty = False
        for did in list(dossier_groups):
            if did in active_by_id:
                continue
            gid = str(dossier_groups[did].get("group_id") or "").strip()
            if gid and gid in occupied_group_ids:
                continue
            if gid:
                try:
                    sn_client.delete_group(gid)
                    counters["groups_deleted"] += 1
                except SupernoteApiError as exc:
                    log_supernote_mirror_event(
                        "miroir_supernote_task_error",
                        outcome="failure",
                        direction="outbound",
                        reason=exc.reason,
                        status_code=exc.status_code,
                    )
                    counters["errors"] += 1
                    continue
            dossier_groups.pop(did, None)
            meta_dirty = True

        active_gids = {
            str(v.get("group_id") or "").strip() for v in dossier_groups.values()
        } | {general_group_id}
        if (
            legacy_group_id
            and legacy_group_id not in active_gids
            and legacy_group_id not in occupied_group_ids
        ):
            try:
                sn_client.delete_group(legacy_group_id)
                legacy_group_id = ""
                counters["groups_deleted"] += 1
                meta_dirty = True
            except SupernoteApiError as exc:
                log_supernote_mirror_event(
                    "miroir_supernote_task_error",
                    outcome="failure",
                    direction="outbound",
                    reason=exc.reason,
                    status_code=exc.status_code,
                )
                counters["errors"] += 1

        if meta_dirty:
            _save_meta(
                general_group_id=general_group_id,
                dossier_groups=dossier_groups,
                legacy_group_id=legacy_group_id,
                now=now,
            )

    # ── Passes 3 & 4: Handwritten notes, .pdf.mark annotations, briefcase & reports
    if hasattr(sn_client, "list_directory"):
        file_counts = miroir_supernote_fichiers.executer_synchro_fichiers(
            sn_client,
            active_dossiers=active_dossiers,
            active_by_id=active_by_id,
            active_by_fn=active_by_fn,
            athena_tasks_by_id=athena_tasks_by_id,
            now=now,
            deadline_mono=deadline_mono,
            quiet_window_ms=quiet_window_ms,
            mark_hold_ms=mark_hold_ms,
            transcribe_page_fn=transcribe_page_fn,
        )
        for key in (
            "notes_imported",
            "notes_updated",
            "notes_deferred",
            "marks_imported",
            "marks_updated",
            "briefcase_uploaded",
            "briefcase_deleted",
            "rapports_uploaded",
            "folders_archived",
            "errors",
            "remaining",
        ):
            counters[key] += int(file_counts.get(key) or 0)

    log_supernote_mirror_event("miroir_supernote_sweep", outcome="success", **counters)
    return {"actif": True, **counters}
