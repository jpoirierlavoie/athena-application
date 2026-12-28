"""Supernote VFS sync: handwritten notes (``Manta -> Athena``) and dossier briefcase (``Athena -> Manta``).

Maintains bare ``file_number`` folders under ``/Note/Athéna/`` and
``/Document/Athéna/`` for active dossiers, ingests quiet & OCR-completed
handwritten ``.note`` / ``.txt`` files into Athena Notes (with linked rendered
PDFs under ``Travaux / Notes manuscrites`` and PC-edit preservation), and
mirrors ``00 - Aperçu.pdf``, ``Notes/``, and the 25 most recent filed ``.eml``
``Courriels/`` incrementally within App Engine's request time budget.
Bookkeeping rows live in ``supernote_miroir`` under keyed IDs
(``note:{sn_file_id}``, ``brief:{dossier_id}``; Rules 6 & 7 exception).
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import time
from datetime import datetime, timezone
from typing import Any, Optional

from firebase_admin import storage
from google.cloud.firestore_v1.base_query import FieldFilter

from dav import sync as dav_sync
from models import (
    db,
    document as document_model,
    dossier as dossier_model,
    folder as folder_model,
    hearing as hearing_model,
    note as note_model,
    protocol as protocol_model,
)
from tz import MTL, to_mtl
from utils import deadlines, storage_identity, supernote_pdf
from utils.logging_setup import log_supernote_mirror_event
from utils.noms_fichiers import extraire_prefixe_dossier
from utils.supernote_client import SupernoteApiError, SupernoteClient

COLLECTION = "supernote_miroir"
NOTE_KEY_PREFIX = "note:"
BRIEF_KEY_PREFIX = "brief:"
GENERAL_BRIEF_KEY = "_general"

ATHENA_ROOT_FOLDER = "Athéna"
GENERAL_FOLDER = "Général"
ARCHIVES_FOLDER = "_Archives"
BRIEF_NOTES_FOLDER = "Notes"
BRIEF_COURRIELS_FOLDER = "Courriels"
MANUSCRITS_SUBFOLDER = "Notes manuscrites"
APERCU_FILENAME = "00 - Aperçu.pdf"
ANALYSE_FILENAME = "00 - Théorie de la cause.pdf"
NOTE_PDF_RENDER_VERSION = "v2"

DEFAULT_QUIET_WINDOW_MS = 10 * 60 * 1000
MAX_BRIEFCASE_COURRIELS = 25
MAX_TXT_BYTES = 2 * 1024 * 1024
_CLOSED_DOSSIER_STATUSES = frozenset({"fermé", "archivé"})

# Linear regexes (CWE-1333): fixed character classes, zero nested quantifiers.
_DEFAULT_STEM_RE = re.compile(r"\A(?:Note[_-])?([0-9]{4})([0-9]{2})([0-9]{2})[_-]([0-9]{2})([0-9]{2})([0-9]{2})\Z")
_PDF_LINK_RE = re.compile(r"/documents/[A-Za-z0-9_-]{8,64}")
_ILLEGAL_VFS_CHARS = frozenset('<>:"/\\|?*')


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _clean_for_model_text(value: str, *, max_length: int = 200) -> str:
    """Replace ``<`` / ``>`` with guillemets so strict document validators never reject OCR text."""
    cleaned = str(value or "").replace("<", "‹").replace(">", "›")
    cleaned = " ".join(cleaned.split()).strip()
    return cleaned[:max_length]


def _safe_pdf_filename(stem: str, *, max_stem: int = 86) -> str:
    cleaned = "".join(
        " " if (ch in _ILLEGAL_VFS_CHARS or ord(ch) < 32) else ch
        for ch in str(stem or "")
    )
    cleaned = " ".join(cleaned.split()).strip(" .")
    if not cleaned:
        cleaned = "Document"
    return f"{cleaned[:max_stem].rstrip(' .')}.pdf"


def _strip_dossier_prefix(raw: str) -> tuple[str, str]:
    """Extract leading ``[YYYY-NNN]`` or ``YYYY-NNN`` prefix linearly."""
    cleaned = str(raw or "").strip()
    if not cleaned:
        return "", ""
    if cleaned.startswith("[") and len(cleaned) >= 10 and cleaned[9] == "]":
        cand = extraire_prefixe_dossier(cleaned[1:9])
        if cand:
            return cand, cleaned[10:].lstrip(" \t-–—_:").strip()
    cand = extraire_prefixe_dossier(cleaned)
    if cand:
        return cand, cleaned[len(cand):].lstrip(" \t-–—_:").strip()
    return "", cleaned


def _is_strict_file_number(name: str) -> bool:
    cleaned = str(name or "").strip()
    return bool(cleaned) and extraire_prefixe_dossier(cleaned) == cleaned


def _item_is_folder(item: dict[str, Any]) -> bool:
    return str(item.get("isFolder") or "N").upper() == "Y"


def _folder_map(items: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {
        str(it.get("fileName") or "").strip(): it
        for it in items
        if _item_is_folder(it) and str(it.get("fileName") or "").strip()
    }


def _file_map(items: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {
        str(it.get("fileName") or "").strip(): it
        for it in items
        if not _item_is_folder(it) and str(it.get("fileName") or "").strip()
    }


def _ensure_subfolder(
    sn_client: SupernoteClient,
    parent_id: int,
    name: str,
    existing_folders: dict[str, dict[str, Any]],
) -> int:
    hit = existing_folders.get(name)
    if hit is not None and hit.get("id"):
        return int(hit["id"])
    created = sn_client.create_folder(parent_id, name)
    fid = int(created["id"])
    existing_folders[name] = {
        "id": str(fid),
        "directoryId": str(parent_id),
        "fileName": name,
        "isFolder": "Y",
    }
    return fid


def _resolve_dossier_by_fn_strict(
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
    doc = dossier_model.get_dossier_by_file_number(fn)
    cache[fn] = doc
    return doc


def _extract_heading_title(
    meta: Optional[dict[str, Any]],
    title_transcripts: dict[str, str],
) -> str:
    if not isinstance(meta, dict) or not title_transcripts:
        return ""
    raw_titles = meta.get("titles")
    if not isinstance(raw_titles, list):
        return ""

    def _sort_key(entry: dict[str, Any]) -> tuple[int, int]:
        page = int(entry.get("pageIndex") or 0)
        rect = entry.get("rect")
        top = int(rect[1]) if isinstance(rect, list) and len(rect) >= 2 else 0
        return (page, top)

    ordered = sorted(
        (t for t in raw_titles if isinstance(t, dict)),
        key=_sort_key,
    )
    for entry in ordered:
        bmd5 = str(entry.get("bitmapMd5") or "").strip()
        if bmd5 and bmd5 in title_transcripts:
            cand = str(title_transcripts[bmd5] or "").strip().lstrip("#").strip()
            if cand:
                return cand
    return ""


def _first_meaningful_line(pages: list[dict[str, Any]]) -> str:
    for p in pages:
        text = str(p.get("text") or "")
        for raw in text.replace("\r\n", "\n").split("\n"):
            line = raw.strip().lstrip("#*-•> ").strip()
            if line:
                return line
    return ""


def _derive_note_title(
    *,
    file_name: str,
    pages: list[dict[str, Any]],
    meta: Optional[dict[str, Any]],
    title_transcripts: dict[str, str],
    create_time_ms: int,
    now: datetime,
) -> str:
    stem = file_name.rsplit(".", 1)[0] if "." in file_name else file_name
    ts_match = _DEFAULT_STEM_RE.match(stem)

    if not ts_match:
        _, stripped_custom = _strip_dossier_prefix(stem)
        chosen = stripped_custom or stem
        return _clean_for_model_text(chosen, max_length=120) or "Note manuscrite"

    heading = _extract_heading_title(meta, title_transcripts)
    if heading:
        _, clean_heading = _strip_dossier_prefix(heading)
        cand = _clean_for_model_text(clean_heading or heading, max_length=90)
        if cand:
            return cand

    first_line = _first_meaningful_line(pages)
    if first_line:
        _, clean_line = _strip_dossier_prefix(first_line)
        cand = _clean_for_model_text(clean_line or first_line, max_length=90)
        if cand:
            return cand

    y, mo, d, hh, mm = ts_match.group(1), ts_match.group(2), ts_match.group(3), ts_match.group(4), ts_match.group(5)
    if create_time_ms > 0:
        dt = datetime.fromtimestamp(create_time_ms / 1000.0, tz=MTL)
        return f"Note manuscrite — {dt.strftime('%Y-%m-%d %H:%M')}"
    if y:
        return f"Note manuscrite — {y}-{mo}-{d} {hh}:{mm}"
    mtl_now = to_mtl(now) or now
    return f"Note manuscrite — {mtl_now.strftime('%Y-%m-%d %H:%M')}"


def _format_pages_markdown(
    pages: list[dict[str, Any]],
    *,
    pdf_doc_id: str = "",
) -> str:
    non_empty = [
        (int(p.get("pageIndex") or idx), str(p.get("text") or "").strip())
        for idx, p in enumerate(pages)
        if str(p.get("text") or "").strip()
    ]
    header = (
        f"*[Voir l'original manuscrit (PDF)](/documents/{pdf_doc_id})*\n\n"
        if pdf_doc_id
        else ""
    )
    if len(non_empty) == 1:
        return (header + non_empty[0][1]).strip()
    blocks = [f"*Page {page_idx + 1}*\n\n{body}" for page_idx, body in non_empty]
    return (header + "\n\n---\n\n".join(blocks)).strip()


def _page_hash_map(pages: list[dict[str, Any]]) -> dict[str, str]:
    out: dict[str, str] = {}
    for idx, p in enumerate(pages):
        body = str(p.get("text") or "").strip()
        if not body:
            continue
        key = str(p.get("pageId") or f"p{int(p.get('pageIndex') or idx)}")
        out[key] = _sha256_text(body)
    return out


def _refresh_pdf_link_in_content(content: str, new_pdf_doc_id: str) -> str:
    if not new_pdf_doc_id:
        return content
    target = f"/documents/{new_pdf_doc_id}"
    if _PDF_LINK_RE.search(content):
        return _PDF_LINK_RE.sub(target, content, count=1)
    return f"*[Voir l'original manuscrit (PDF)]({target})*\n\n{content}".strip()


def _ensure_manuscrits_folder_id(dossier_id: str) -> Optional[str]:
    travaux, errs = folder_model.ensure_tree_folder(dossier_id, "interne")
    if errs or not travaux or not travaux.get("id"):
        return None
    parent_id = travaux["id"]
    existing = folder_model._all_folders(dossier_id)
    for f in existing:
        if (f.get("parent_folder_id") or None) == parent_id and (
            (f.get("name") or "").strip().lower() == MANUSCRITS_SUBFOLDER.lower()
        ):
            return f["id"]
    created, c_errs = folder_model.create_folder(
        dossier_id, MANUSCRITS_SUBFOLDER, parent_id
    )
    if created and created.get("id"):
        return created["id"]
    if c_errs:
        for f in folder_model._all_folders(dossier_id):
            if (f.get("parent_folder_id") or None) == parent_id and (
                (f.get("name") or "").strip().lower() == MANUSCRITS_SUBFOLDER.lower()
            ):
                return f["id"]
    return None


def _upload_handwritten_pdf(
    sn_client: SupernoteClient,
    *,
    sn_file_id: str,
    dossier_doc: dict[str, Any],
    note_title: str,
    file_name: str,
    prev_pdf_doc_id: str,
) -> Optional[str]:
    """Export rendered ``.note`` PDF and file it into ``Travaux / Notes manuscrites``."""
    pdf_bytes = sn_client.export_note_pdf(sn_file_id)
    if not pdf_bytes or not pdf_bytes.startswith(b"%PDF"):
        return None
    uid = storage_identity.owner_uid()
    folder_id = _ensure_manuscrits_folder_id(dossier_doc["id"])
    stem = file_name.rsplit(".", 1)[0] if "." in file_name else file_name
    safe_pdf_name = _safe_pdf_filename(stem)
    display_name = _clean_for_model_text(f"Manuscrit — {note_title}", max_length=280)
    doc, errs = document_model.upload_document(
        dossier_id=dossier_doc["id"],
        dossier_file_number=str(dossier_doc.get("file_number") or ""),
        file_stream=io.BytesIO(pdf_bytes),
        filename=safe_pdf_name,
        file_size=len(pdf_bytes),
        metadata={
            "display_name": display_name,
            "category": "autre",
            "folder_id": folder_id,
            "genere_depuis": "Note manuscrite Supernote",
        },
        user_id=uid,
        category_source="mcp",
    )
    if errs or doc is None:
        log_supernote_mirror_event(
            "miroir_supernote_note_error",
            outcome="refused",
            reason="pdf_upload_refused",
            dossier_id=dossier_doc["id"],
        )
        return None
    if prev_pdf_doc_id and prev_pdf_doc_id != doc["id"]:
        try:
            document_model.delete_document(prev_pdf_doc_id)
        except Exception as exc:
            # Post-commit cleanup never raises; log IDs and error class only.
            log_supernote_mirror_event(
                "miroir_supernote_note_error",
                outcome="failure",
                reason="pdf_cleanup_failed",
                dossier_id=dossier_doc["id"],
                error_type=type(exc).__name__,
            )
    return doc["id"]


def _archive_or_delete_closed_note_folder(
    sn_client: SupernoteClient,
    *,
    note_athena_id: int,
    folder_name: str,
    folder_id: int,
    note_athena_folders: dict[str, dict[str, Any]],
) -> bool:
    """Delete empty closed-dossier ``/Note/Athéna/{fn}``; move non-empty to ``_Archives``."""
    children = sn_client.list_directory(folder_id)
    if not children:
        sn_client.delete_items([folder_id], note_athena_id)
        return False

    archives_id = _ensure_subfolder(
        sn_client, note_athena_id, ARCHIVES_FOLDER, note_athena_folders
    )
    archive_folders = _folder_map(sn_client.list_directory(archives_id))
    existing_target = archive_folders.get(folder_name)
    if existing_target is None:
        sn_client.move_items([folder_id], note_athena_id, archives_id)
        return True

    target_id = int(existing_target["id"])
    child_ids = [int(c["id"]) for c in children if c.get("id")]
    if child_ids:
        sn_client.move_items(child_ids, folder_id, target_id)
    if not sn_client.list_directory(folder_id):
        sn_client.delete_items([folder_id], note_athena_id)
    return True


def _list_active_protocols_strict(
    dossier_id: str,
) -> tuple[Optional[dict[str, Any]], Optional[dict[str, Any]]]:
    """Return ``(active_instance_protocol, active_ouverture_protocol)`` strictly."""
    query = db.collection(protocol_model.COLLECTION).where(
        filter=FieldFilter("dossier_id", "==", dossier_id)
    )
    instance_proto: Optional[dict[str, Any]] = None
    ouverture_proto: Optional[dict[str, Any]] = None
    for snap in query.stream():
        raw = snap.to_dict() or {}
        if raw.get("status") != "actif":
            continue
        pid = str(raw.get("id") or snap.id)
        track = protocol_model.track_of(raw)
        if track == protocol_model.TRACK_INSTANCE and instance_proto is None:
            instance_proto = protocol_model.get_protocol_strict(pid)
        elif track == protocol_model.TRACK_OUVERTURE and ouverture_proto is None:
            ouverture_proto = protocol_model.get_protocol_strict(pid)
    return instance_proto, ouverture_proto


def _list_upcoming_hearings_strict(
    dossier_id: str, *, now: datetime
) -> list[dict[str, Any]]:
    """Return upcoming non-cancelled hearings for *dossier_id* strictly (single-field index)."""
    today_mtl_date = deadlines.today_mtl()
    floor_utc = datetime(
        today_mtl_date.year, today_mtl_date.month, today_mtl_date.day,
        0, 0, tzinfo=MTL,
    ).astimezone(timezone.utc)
    query = db.collection(hearing_model.COLLECTION).where(
        filter=FieldFilter("dossier_id", "==", dossier_id)
    )
    out: list[dict[str, Any]] = []
    for snap in query.stream():
        doc = hearing_model._migrate_hearing(snap.to_dict() or {})
        if doc.get("status") in ("annulée", "terminée"):
            continue
        if doc.get("confirmation") in ("refusée", "annulée_client"):
            continue
        start = doc.get("start_datetime")
        if not isinstance(start, datetime):
            continue
        start_utc = (
            start.replace(tzinfo=timezone.utc)
            if start.tzinfo is None
            else start.astimezone(timezone.utc)
        )
        if start_utc >= floor_utc:
            out.append((start_utc, doc))
    out.sort(key=lambda pair: pair[0])
    return [doc for _, doc in out]


def _list_recent_eml_documents_strict(
    dossier_id: str, *, limit: int = MAX_BRIEFCASE_COURRIELS
) -> list[dict[str, Any]]:
    """Return up to *limit* most recent filed ``.eml`` documents for *dossier_id* strictly."""
    query = db.collection(document_model.COLLECTION).where(
        filter=FieldFilter("dossier_id", "==", dossier_id)
    )
    emails: list[dict[str, Any]] = []
    for snap in query.stream():
        doc = document_model._migrate_category(snap.to_dict() or {})
        if not doc.get("id"):
            doc["id"] = snap.id
        ft = str(doc.get("file_type") or "").lower()
        fn = str(doc.get("filename") or "").lower()
        if ft == "message/rfc822" or fn.endswith(".eml"):
            emails.append(doc)

    epoch = datetime.min.replace(tzinfo=timezone.utc)

    def _sort_key(d: dict[str, Any]) -> tuple[datetime, str]:
        dt = d.get("document_date") or d.get("created_at") or epoch
        if isinstance(dt, datetime) and dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (dt if isinstance(dt, datetime) else epoch, str(d.get("id") or ""))

    emails.sort(key=_sort_key, reverse=True)
    return emails[:limit]


def _apercu_fingerprint(
    dossier: dict[str, Any],
    prescription: dict[str, Any],
    instance_proto: Optional[dict[str, Any]],
    ouverture_proto: Optional[dict[str, Any]],
    open_tasks: list[dict[str, Any]],
    upcoming_hearings: list[dict[str, Any]],
) -> str:
    def _proto_sig(p: Optional[dict[str, Any]]) -> Any:
        if not p:
            return None
        return {
            "id": p.get("id"),
            "etag": p.get("etag"),
            "steps": [
                (s.get("id"), s.get("etag"), s.get("status"))
                for s in (p.get("steps") or [])
            ],
        }

    eff = prescription.get("date_effective")
    payload = {
        "v": 2,
        "dossier_etag": dossier.get("etag"),
        "prescription": [
            prescription.get("status"),
            eff.date().isoformat() if isinstance(eff, datetime) else str(eff or ""),
        ],
        "instance": _proto_sig(instance_proto),
        "ouverture": _proto_sig(ouverture_proto),
        "tasks": sorted(
            (str(t.get("id") or ""), str(t.get("etag") or ""))
            for t in open_tasks
        ),
        "hearings": sorted(
            (str(h.get("id") or ""), str(h.get("etag") or ""))
            for h in upcoming_hearings
        ),
    }
    return _sha256_text(json.dumps(payload, sort_keys=True, ensure_ascii=False))


def _assign_unique_filenames(
    items: list[tuple[str, str]],
) -> dict[str, str]:
    """Resolve ``[(record_id, base_stem)]`` to unique ``{record_id: filename.pdf}``."""
    proposed: dict[str, str] = {}
    counts: dict[str, int] = {}
    for rec_id, raw_name in items:
        fname = raw_name if raw_name.lower().endswith(".pdf") else _safe_pdf_filename(raw_name)
        proposed[rec_id] = fname
        key = fname.lower()
        counts[key] = counts.get(key, 0) + 1

    out: dict[str, str] = {}
    for rec_id, fname in proposed.items():
        if counts[fname.lower()] == 1:
            out[rec_id] = fname
        else:
            stem = fname[:-4] if fname.lower().endswith(".pdf") else fname
            out[rec_id] = _safe_pdf_filename(f"{stem} ({rec_id[:6]})")
    return out


def _note_target_stem(note: dict[str, Any]) -> str:
    if note.get("is_analyse"):
        return ANALYSE_FILENAME
    title = str(note.get("title") or "").strip() or "Note"
    if note.get("dateless") or not isinstance(note.get("created_at"), datetime):
        return f"Sans date — {title}"
    mtl = to_mtl(note["created_at"]) or note["created_at"]
    return f"{mtl.date().isoformat()} — {title}"


def _courriel_target_stem(doc: dict[str, Any]) -> str:
    name = (
        str(doc.get("display_name") or "").strip()
        or str(doc.get("filename") or "").rsplit(".", 1)[0]
        or "Courriel"
    )
    dt = doc.get("document_date") or doc.get("created_at")
    if isinstance(dt, datetime):
        day = (
            dt.date().isoformat()
            if doc.get("document_date") is not None
            else (to_mtl(dt) or dt).date().isoformat()
        )
        return f"{day} — {name}"
    return name


def _reconcile_notes_folder(
    sn_client: SupernoteClient,
    *,
    notes_dir_id: int,
    notes: list[dict[str, Any]],
    state_notes: dict[str, dict[str, str]],
    file_number_label: str,
    dossier_log_id: str,
    counters: dict[str, int],
    has_time,
) -> bool:
    """Sync *notes* incrementally as ``Noto Serif`` PDFs inside *notes_dir_id*."""
    state_dirty = False
    remote_notes_files = _file_map(sn_client.list_directory(notes_dir_id))
    note_filenames = _assign_unique_filenames([
        (str(n["id"]), _note_target_stem(n)) for n in notes if n.get("id")
    ])
    live_note_ids = set(note_filenames)

    # Prune deleted or renamed note PDFs
    for old_nid in list(state_notes):
        old_info = state_notes.get(old_nid) or {}
        old_fname = str(old_info.get("file_name") or "")
        new_fname = note_filenames.get(old_nid, "")
        if old_nid not in live_note_ids or (old_fname and old_fname != new_fname):
            if old_fname and old_fname in remote_notes_files:
                try:
                    sn_client.delete_items(
                        [int(remote_notes_files[old_fname]["id"])], notes_dir_id
                    )
                    remote_notes_files.pop(old_fname, None)
                    counters["briefcase_deleted"] += 1
                except SupernoteApiError as exc:
                    log_supernote_mirror_event(
                        "miroir_supernote_briefcase_error",
                        outcome="failure",
                        reason=exc.reason,
                        status_code=exc.status_code,
                        dossier_id=dossier_log_id,
                    )
                    counters["errors"] += 1
                    continue
            if old_nid not in live_note_ids:
                state_notes.pop(old_nid, None)
                state_dirty = True

    for n in notes:
        nid = str(n.get("id") or "")
        if not nid or nid not in note_filenames:
            continue
        target_fname = note_filenames[nid]
        want_hash = _sha256_text(
            f"{NOTE_PDF_RENDER_VERSION}|{n.get('etag') or ''}|{target_fname}"
        )
        prev_info = state_notes.get(nid) or {}
        if (
            prev_info.get("hash") == want_hash
            and prev_info.get("file_name") == target_fname
            and target_fname in remote_notes_files
        ):
            continue
        if not has_time():
            counters["remaining"] += 1
            break
        try:
            cat_lbl = note_model.CATEGORY_LABELS.get(str(n.get("category") or ""), "")
            pdf_bytes = supernote_pdf.render_note_pdf(
                n, file_number=file_number_label, category_label=cat_lbl
            )
            sn_client.upload_bytes(notes_dir_id, target_fname, pdf_bytes)
            state_notes[nid] = {"hash": want_hash, "file_name": target_fname}
            state_dirty = True
            counters["briefcase_uploaded"] += 1
        except SupernoteApiError as exc:
            log_supernote_mirror_event(
                "miroir_supernote_briefcase_error",
                outcome="failure",
                reason=exc.reason,
                status_code=exc.status_code,
                dossier_id=dossier_log_id,
            )
            counters["errors"] += 1

    return state_dirty


def executer_synchro_fichiers(
    sn_client: SupernoteClient,
    *,
    active_dossiers: list[dict[str, Any]],
    active_by_id: dict[str, dict[str, Any]],
    active_by_fn: dict[str, dict[str, Any]],
    athena_tasks_by_id: dict[str, dict[str, Any]],
    now: datetime,
    deadline_mono: float,
    quiet_window_ms: int = DEFAULT_QUIET_WINDOW_MS,
) -> dict[str, int]:
    """Run Pass 3 (handwritten notes ``Manta -> Athena``) and Pass 4 (briefcase ``Athena -> Manta``)."""
    counters = {
        "notes_imported": 0,
        "notes_updated": 0,
        "notes_deferred": 0,
        "briefcase_uploaded": 0,
        "briefcase_deleted": 0,
        "folders_archived": 0,
        "errors": 0,
        "remaining": 0,
    }

    def _has_time() -> bool:
        return time.monotonic() < deadline_mono

    # ── Strict root & bookkeeping reads (fail-closed before any write) ──
    root_items = sn_client.list_directory(0)
    root_folders = _folder_map(root_items)
    note_root = root_folders.get("Note")
    doc_root = root_folders.get("Document")
    if note_root is None or doc_root is None:
        raise SupernoteApiError("missing_system_roots", status_code=200)
    note_root_id = int(note_root["id"])
    doc_root_id = int(doc_root["id"])

    note_links: dict[str, dict[str, Any]] = {}
    brief_states: dict[str, dict[str, Any]] = {}
    for snap in db.collection(COLLECTION).stream():
        data = snap.to_dict() or {}
        if snap.id.startswith(NOTE_KEY_PREFIX):
            sn_fid = snap.id[len(NOTE_KEY_PREFIX):]
            if sn_fid:
                note_links[sn_fid] = data
        elif snap.id.startswith(BRIEF_KEY_PREFIX):
            did = snap.id[len(BRIEF_KEY_PREFIX):]
            if did:
                brief_states[did] = data

    dossier_fn_cache: dict[str, Optional[dict[str, Any]]] = {}

    # ── Ensure /Note/Athéna & /Document/Athéna roots ────────────────────
    note_root_folders = _folder_map(sn_client.list_directory(note_root_id))
    doc_root_folders = _folder_map(sn_client.list_directory(doc_root_id))
    note_athena_id = _ensure_subfolder(
        sn_client, note_root_id, ATHENA_ROOT_FOLDER, note_root_folders
    )
    doc_athena_id = _ensure_subfolder(
        sn_client, doc_root_id, ATHENA_ROOT_FOLDER, doc_root_folders
    )

    # ── Pass 3A: /Note/Athéna folder tree (reopen restore, create, archive)
    note_athena_items = sn_client.list_directory(note_athena_id)
    note_athena_folders = _folder_map(note_athena_items)

    # Restore archived /Note/Athéna/_Archives/{fn} if a dossier reopened.
    if ARCHIVES_FOLDER in note_athena_folders:
        archives_id = int(note_athena_folders[ARCHIVES_FOLDER]["id"])
        archive_folders = _folder_map(sn_client.list_directory(archives_id))
        for fn in sorted(active_by_fn):
            if fn not in note_athena_folders and fn in archive_folders:
                arch_entry = archive_folders[fn]
                sn_client.move_items([int(arch_entry["id"])], archives_id, note_athena_id)
                note_athena_folders[fn] = {
                    **arch_entry,
                    "directoryId": str(note_athena_id),
                }

    # Ensure Général and active dossier note folders exist.
    general_note_dir_id = _ensure_subfolder(
        sn_client, note_athena_id, GENERAL_FOLDER, note_athena_folders
    )
    for fn in sorted(active_by_fn):
        _ensure_subfolder(sn_client, note_athena_id, fn, note_athena_folders)

    # Handle closed-dossier folders under /Note/Athéna/ (delete empty; archive non-empty).
    for fname, fitem in list(note_athena_folders.items()):
        if fname in (ARCHIVES_FOLDER, GENERAL_FOLDER) or fname in active_by_fn:
            continue
        if not _is_strict_file_number(fname):
            continue
        closed_doc = _resolve_dossier_by_fn_strict(fname, active_by_fn, dossier_fn_cache)
        if closed_doc is None or closed_doc.get("status") not in _CLOSED_DOSSIER_STATUSES:
            continue
        archived = _archive_or_delete_closed_note_folder(
            sn_client,
            note_athena_id=note_athena_id,
            folder_name=fname,
            folder_id=int(fitem["id"]),
            note_athena_folders=note_athena_folders,
        )
        note_athena_folders.pop(fname, None)
        if archived:
            counters["folders_archived"] += 1

    # ── Pass 3B: Handwritten note ingestion (/Note/Athéna, Général & active folders)
    candidates: list[tuple[dict[str, Any], str]] = []
    for item in note_athena_items:
        if not _item_is_folder(item):
            name = str(item.get("fileName") or "").strip()
            if name.lower().endswith((".note", ".txt")):
                candidates.append((item, ""))
    # Scan /Note/Athéna/Général/ plus 1 level of worksheet subfolders inside it.
    for item in sn_client.list_directory(general_note_dir_id):
        if _item_is_folder(item):
            sub_id = item.get("id")
            if sub_id:
                for sub_item in sn_client.list_directory(int(sub_id)):
                    if not _item_is_folder(sub_item):
                        sname = str(sub_item.get("fileName") or "").strip()
                        if sname.lower().endswith((".note", ".txt")):
                            candidates.append((sub_item, ""))
        else:
            name = str(item.get("fileName") or "").strip()
            if name.lower().endswith((".note", ".txt")):
                candidates.append((item, ""))
    for fn in sorted(active_by_fn):
        folder_entry = note_athena_folders.get(fn)
        if not folder_entry or not folder_entry.get("id"):
            continue
        for item in sn_client.list_directory(int(folder_entry["id"])):
            if not _item_is_folder(item):
                name = str(item.get("fileName") or "").strip()
                if name.lower().endswith((".note", ".txt")):
                    candidates.append((item, fn))

    now_ms = int(now.timestamp() * 1000)
    ready_note_ids: list[str] = []
    changed_candidates: list[tuple[dict[str, Any], str]] = []

    for item, folder_fn in candidates:
        sn_fid = str(item.get("id") or "").strip()
        if not sn_fid:
            continue
        fname = str(item.get("fileName") or "").strip()
        md5 = str(item.get("md5") or "").strip()
        link = note_links.get(sn_fid)
        if (
            link is not None
            and str(link.get("sn_md5") or "") == md5
            and str(link.get("sn_file_name") or "") == fname
            and str(link.get("folder_fn") or "") == folder_fn
        ):
            continue
        update_ms = int(item.get("updateTime") or 0)
        if update_ms > 0 and (now_ms - update_ms) < quiet_window_ms:
            counters["notes_deferred"] += 1
            continue
        changed_candidates.append((item, folder_fn))
        if fname.lower().endswith(".note"):
            ready_note_ids.append(sn_fid)

    proc_statuses = (
        sn_client.get_processing_statuses(ready_note_ids)
        if ready_note_ids
        else {}
    )

    for item, folder_fn in changed_candidates:
        if not _has_time():
            counters["remaining"] += 1
            continue
        sn_fid = str(item.get("id") or "").strip()
        fname = str(item.get("fileName") or "").strip()
        md5 = str(item.get("md5") or "").strip()
        create_ms = int(item.get("createTime") or 0)
        is_note = fname.lower().endswith(".note")

        meta: Optional[dict[str, Any]] = None
        title_transcripts: dict[str, str] = {}
        pages: list[dict[str, Any]] = []

        if is_note:
            st_val = str(proc_statuses.get(sn_fid) or "").upper()
            if st_val in ("PENDING", "PROCESSING", ""):
                counters["notes_deferred"] += 1
                continue
            if st_val == "FAILED":
                log_supernote_mirror_event(
                    "miroir_supernote_note_error",
                    outcome="failure",
                    reason="ocr_failed",
                    supernote_file_id=sn_fid,
                )
                counters["errors"] += 1
                continue
            try:
                transcript = sn_client.get_note_transcript(sn_fid)
                meta = sn_client.get_note_metadata(sn_fid)
            except SupernoteApiError as exc:
                log_supernote_mirror_event(
                    "miroir_supernote_note_error",
                    outcome="failure",
                    reason=exc.reason,
                    status_code=exc.status_code,
                    supernote_file_id=sn_fid,
                )
                counters["errors"] += 1
                continue
            if not transcript:
                counters["notes_deferred"] += 1
                continue
            pages = list(transcript.get("pages") or [])
            title_transcripts = dict(transcript.get("titles") or {})
        else:
            try:
                raw_bytes = sn_client.download_file_bytes(sn_fid, max_bytes=MAX_TXT_BYTES)
            except SupernoteApiError as exc:
                log_supernote_mirror_event(
                    "miroir_supernote_note_error",
                    outcome="failure",
                    reason=exc.reason,
                    status_code=exc.status_code,
                    supernote_file_id=sn_fid,
                )
                counters["errors"] += 1
                continue
            txt = raw_bytes.decode("utf-8", errors="replace").strip()
            if txt:
                pages = [{"pageIndex": 0, "pageId": "txt-0", "text": txt}]

        if not any(str(p.get("text") or "").strip() for p in pages):
            counters["notes_deferred"] += 1
            continue

        # Dossier matching: folder -> filename prefix -> first OCR line prefix -> Général
        matched_dossier: Optional[dict[str, Any]] = None
        if folder_fn:
            matched_dossier = _resolve_dossier_by_fn_strict(
                folder_fn, active_by_fn, dossier_fn_cache
            )
        if matched_dossier is None:
            stem = fname.rsplit(".", 1)[0] if "." in fname else fname
            fn_from_name, _ = _strip_dossier_prefix(stem)
            if fn_from_name:
                matched_dossier = _resolve_dossier_by_fn_strict(
                    fn_from_name, active_by_fn, dossier_fn_cache
                )
        if matched_dossier is None:
            first_line = _first_meaningful_line(pages)
            fn_from_line, _ = _strip_dossier_prefix(first_line)
            if fn_from_line:
                matched_dossier = _resolve_dossier_by_fn_strict(
                    fn_from_line, active_by_fn, dossier_fn_cache
                )

        dossier_id = matched_dossier["id"] if matched_dossier is not None else ""
        note_title = _derive_note_title(
            file_name=fname,
            pages=pages,
            meta=meta,
            title_transcripts=title_transcripts,
            create_time_ms=create_ms,
            now=now,
        )
        new_hashes = _page_hash_map(pages)
        link = note_links.get(sn_fid)
        prev_pdf_doc_id = str((link or {}).get("athena_pdf_doc_id") or "")
        pdf_doc_id = prev_pdf_doc_id

        existing_note: Optional[dict[str, Any]] = None
        if link and link.get("athena_note_id"):
            existing_note = note_model.get_note_strict(str(link["athena_note_id"]))

        # Upload or refresh linked handwritten PDF when attached to a dossier.
        pdf_dossier = matched_dossier
        if existing_note is not None and existing_note.get("etag") != str(
            (link or {}).get("athena_etag") or ""
        ):
            # PC-edited note keeps its existing dossier_id.
            existing_did = str(existing_note.get("dossier_id") or "")
            if existing_did and existing_did != dossier_id:
                pdf_dossier = active_by_id.get(existing_did) or dossier_model.get_dossier_strict(existing_did)
        if is_note and pdf_dossier is not None:
            should_upload_pdf = (
                not prev_pdf_doc_id
                or str((link or {}).get("sn_md5") or "") != md5
                or str((link or {}).get("pdf_dossier_id") or "") != pdf_dossier["id"]
            )
            if should_upload_pdf:
                try:
                    uploaded_id = _upload_handwritten_pdf(
                        sn_client,
                        sn_file_id=sn_fid,
                        dossier_doc=pdf_dossier,
                        note_title=(
                            str(existing_note.get("title") or note_title)
                            if existing_note is not None
                            else note_title
                        ),
                        file_name=fname,
                        prev_pdf_doc_id=prev_pdf_doc_id,
                    )
                    if uploaded_id:
                        pdf_doc_id = uploaded_id
                except (SupernoteApiError, storage_identity.StorageIdentityUnavailable) as exc:
                    log_supernote_mirror_event(
                        "miroir_supernote_note_error",
                        outcome="failure",
                        reason=getattr(exc, "reason", "pdf_export_failed"),
                        supernote_file_id=sn_fid,
                    )
                    counters["errors"] += 1

        if existing_note is None:
            body = _format_pages_markdown(pages, pdf_doc_id=pdf_doc_id)
            create_payload: dict[str, Any] = {
                "title": note_title,
                "content": body,
                "category": "autre",
                "dossier_id": dossier_id,
                "dossier_file_number": str((matched_dossier or {}).get("file_number") or ""),
                "dossier_title": str((matched_dossier or {}).get("title") or ""),
            }
            created_note, errs = note_model.create_note(create_payload)
            if errs or created_note is None:
                log_supernote_mirror_event(
                    "miroir_supernote_note_error",
                    outcome="refused",
                    reason="note_create_refused",
                    supernote_file_id=sn_fid,
                )
                counters["errors"] += 1
                continue
            dav_sync.relocate_resource(
                created_note["id"],
                old_dossier_id=None,
                new_dossier_id=dossier_id or None,
                created=True,
            )
            saved_note = created_note
            counters["notes_imported"] += 1
        else:
            pc_edited = str(existing_note.get("etag") or "") != str(
                (link or {}).get("athena_etag") or ""
            )
            old_did = str(existing_note.get("dossier_id") or "") or None
            if not pc_edited:
                patch: dict[str, Any] = {
                    "title": note_title,
                    "content": _format_pages_markdown(pages, pdf_doc_id=pdf_doc_id),
                    "dossier_id": dossier_id,
                    "dossier_file_number": str((matched_dossier or {}).get("file_number") or ""),
                    "dossier_title": str((matched_dossier or {}).get("title") or ""),
                }
            else:
                # Preserve lawyer's PC-edited title, dossier, and prior text; append only new/changed pages.
                old_hashes = dict((link or {}).get("page_hashes") or {})
                changed_blocks: list[str] = []
                for idx, p in enumerate(pages):
                    p_body = str(p.get("text") or "").strip()
                    if not p_body:
                        continue
                    pkey = str(p.get("pageId") or f"p{int(p.get('pageIndex') or idx)}")
                    if old_hashes.get(pkey) != new_hashes.get(pkey):
                        pno = int(p.get("pageIndex") or idx) + 1
                        changed_blocks.append(f"*Page {pno}*\n\n{p_body}")
                cur_content = _refresh_pdf_link_in_content(
                    str(existing_note.get("content") or ""),
                    pdf_doc_id,
                )
                if changed_blocks:
                    stamp_mtl = (to_mtl(now) or now).strftime("%Y-%m-%d %H:%M")
                    addition = (
                        f"\n\n---\n\n*Ajouts manuscrits Supernote ({stamp_mtl})*\n\n"
                        + "\n\n---\n\n".join(changed_blocks)
                    )
                    new_content = (cur_content + addition).strip()
                else:
                    new_content = cur_content
                patch = {"content": new_content}

            updated_note, errs = note_model.update_note(
                existing_note["id"],
                patch,
                expected_etag=existing_note.get("etag"),
            )
            if errs or updated_note is None:
                log_supernote_mirror_event(
                    "miroir_supernote_note_error",
                    outcome="refused",
                    reason="note_update_refused",
                    note_id=existing_note["id"],
                )
                counters["errors"] += 1
                continue
            new_did = str(updated_note.get("dossier_id") or "") or None
            dav_sync.relocate_resource(
                updated_note["id"],
                old_dossier_id=old_did,
                new_dossier_id=new_did,
            )
            saved_note = updated_note
            counters["notes_updated"] += 1

        new_link_doc = {
            "supernote_file_id": sn_fid,
            "athena_note_id": saved_note["id"],
            "athena_etag": str(saved_note.get("etag") or ""),
            "athena_pdf_doc_id": pdf_doc_id,
            "pdf_dossier_id": (pdf_dossier["id"] if pdf_dossier is not None and pdf_doc_id else ""),
            "sn_md5": md5,
            "sn_file_name": fname,
            "folder_fn": folder_fn,
            "page_hashes": new_hashes,
            "updated_at": now,
        }
        db.collection(COLLECTION).document(f"{NOTE_KEY_PREFIX}{sn_fid}").set(new_link_doc)
        note_links[sn_fid] = new_link_doc

    # ── Pass 4A: Delete closed-dossier folders under /Document/Athéna/ ──
    doc_athena_folders = _folder_map(sn_client.list_directory(doc_athena_id))
    for fname, fitem in list(doc_athena_folders.items()):
        if fname in active_by_fn or not _is_strict_file_number(fname):
            continue
        closed_doc = _resolve_dossier_by_fn_strict(fname, active_by_fn, dossier_fn_cache)
        if closed_doc is None or closed_doc.get("status") not in _CLOSED_DOSSIER_STATUSES:
            continue
        sn_client.delete_items([int(fitem["id"])], doc_athena_id)
        doc_athena_folders.pop(fname, None)
        cid = closed_doc.get("id")
        if cid and cid in brief_states:
            db.collection(COLLECTION).document(f"{BRIEF_KEY_PREFIX}{cid}").delete()
            brief_states.pop(cid, None)
        counters["briefcase_deleted"] += 1

    # ── Pass 4B: Incremental read-only dossier briefcase (Athena -> Manta)
    open_tasks_by_dossier: dict[str, list[dict[str, Any]]] = {}
    for t in athena_tasks_by_id.values():
        if str(t.get("status") or "") not in ("à_faire", "en_cours"):
            continue
        did = str(t.get("dossier_id") or "")
        if did:
            open_tasks_by_dossier.setdefault(did, []).append(t)

    for d_doc in sorted(active_dossiers, key=lambda d: str(d.get("file_number") or "")):
        did = str(d_doc.get("id") or "")
        fn = str(d_doc.get("file_number") or "").strip()
        if not did or not fn:
            continue
        if not _has_time():
            counters["remaining"] += 1
            continue

        # Strict reads for this dossier before any mutations
        notes = note_model.list_notes_strict(did, include_analyse=True)
        instance_proto, ouverture_proto = _list_active_protocols_strict(did)
        upcoming_hearings = _list_upcoming_hearings_strict(did, now=now)
        recent_emails = _list_recent_eml_documents_strict(
            did, limit=MAX_BRIEFCASE_COURRIELS
        )
        open_tasks = open_tasks_by_dossier.get(did, [])
        prescription = dossier_model.derive_prescription(d_doc)

        dossier_dir_id = _ensure_subfolder(
            sn_client, doc_athena_id, fn, doc_athena_folders
        )
        dossier_items = sn_client.list_directory(dossier_dir_id)
        dossier_subfolders = _folder_map(dossier_items)
        dossier_files = _file_map(dossier_items)

        notes_dir_id = _ensure_subfolder(
            sn_client, dossier_dir_id, BRIEF_NOTES_FOLDER, dossier_subfolders
        )
        courriels_dir_id = _ensure_subfolder(
            sn_client, dossier_dir_id, BRIEF_COURRIELS_FOLDER, dossier_subfolders
        )

        prev_state = brief_states.get(did) or {}
        state_apercu_hash = str(prev_state.get("apercu_hash") or "")
        state_notes: dict[str, dict[str, str]] = (
            dict(prev_state.get("notes"))
            if isinstance(prev_state.get("notes"), dict)
            else {}
        )
        state_courriels: dict[str, dict[str, str]] = (
            dict(prev_state.get("courriels"))
            if isinstance(prev_state.get("courriels"), dict)
            else {}
        )
        state_dirty = False

        # 1. 00 - Aperçu.pdf
        want_apercu_hash = _apercu_fingerprint(
            d_doc, prescription, instance_proto, ouverture_proto, open_tasks, upcoming_hearings
        )
        if want_apercu_hash != state_apercu_hash or APERCU_FILENAME not in dossier_files:
            if not _has_time():
                counters["remaining"] += 1
            else:
                try:
                    pdf_bytes = supernote_pdf.render_dossier_apercu_pdf(
                        d_doc,
                        prescription=prescription,
                        instance_protocol=instance_proto,
                        ouverture_protocol=ouverture_proto,
                        open_tasks=open_tasks,
                        upcoming_hearings=upcoming_hearings,
                        generated_at=now,
                    )
                    sn_client.upload_bytes(dossier_dir_id, APERCU_FILENAME, pdf_bytes)
                    state_apercu_hash = want_apercu_hash
                    state_dirty = True
                    counters["briefcase_uploaded"] += 1
                except SupernoteApiError as exc:
                    log_supernote_mirror_event(
                        "miroir_supernote_briefcase_error",
                        outcome="failure",
                        reason=exc.reason,
                        status_code=exc.status_code,
                        dossier_id=did,
                    )
                    counters["errors"] += 1

        # 2. Notes/*.pdf
        if _reconcile_notes_folder(
            sn_client,
            notes_dir_id=notes_dir_id,
            notes=notes,
            state_notes=state_notes,
            file_number_label=fn,
            dossier_log_id=did,
            counters=counters,
            has_time=_has_time,
        ):
            state_dirty = True

        # 3. Courriels/*.pdf (top 25 most recent .eml documents)
        remote_email_files = _file_map(sn_client.list_directory(courriels_dir_id))
        email_filenames = _assign_unique_filenames([
            (str(e["id"]), _courriel_target_stem(e)) for e in recent_emails if e.get("id")
        ])
        live_email_ids = set(email_filenames)

        for old_eid in list(state_courriels):
            old_info = state_courriels.get(old_eid) or {}
            old_fname = str(old_info.get("file_name") or "")
            new_fname = email_filenames.get(old_eid, "")
            if old_eid not in live_email_ids or (old_fname and old_fname != new_fname):
                if old_fname and old_fname in remote_email_files:
                    try:
                        sn_client.delete_items(
                            [int(remote_email_files[old_fname]["id"])], courriels_dir_id
                        )
                        remote_email_files.pop(old_fname, None)
                        counters["briefcase_deleted"] += 1
                    except SupernoteApiError as exc:
                        log_supernote_mirror_event(
                            "miroir_supernote_briefcase_error",
                            outcome="failure",
                            reason=exc.reason,
                            status_code=exc.status_code,
                            dossier_id=did,
                        )
                        counters["errors"] += 1
                        continue
                if old_eid not in live_email_ids:
                    state_courriels.pop(old_eid, None)
                    state_dirty = True

        for edoc in recent_emails:
            eid = str(edoc.get("id") or "")
            if not eid or eid not in email_filenames:
                continue
            target_fname = email_filenames[eid]
            spath = str(edoc.get("storage_path") or "").strip()
            if not spath:
                continue
            if int(edoc.get("file_size") or 0) > document_model.DOCUMENT_TEXT_MAX_BYTES:
                continue
            want_hash = _sha256_text(f"{spath}|{target_fname}")
            prev_info = state_courriels.get(eid) or {}
            if (
                prev_info.get("hash") == want_hash
                and prev_info.get("file_name") == target_fname
                and target_fname in remote_email_files
            ):
                continue
            if not _has_time():
                counters["remaining"] += 1
                break
            try:
                eml_bytes = storage.bucket().blob(spath).download_as_bytes()
                pdf_bytes = supernote_pdf.render_courriel_pdf(
                    eml_bytes,
                    display_name=str(edoc.get("display_name") or ""),
                    document_date=edoc.get("document_date") or edoc.get("created_at"),
                    file_number=fn,
                )
                sn_client.upload_bytes(courriels_dir_id, target_fname, pdf_bytes)
                state_courriels[eid] = {"hash": want_hash, "file_name": target_fname}
                state_dirty = True
                counters["briefcase_uploaded"] += 1
            except Exception as exc:
                log_supernote_mirror_event(
                    "miroir_supernote_briefcase_error",
                    outcome="failure",
                    reason=getattr(exc, "reason", type(exc).__name__),
                    status_code=getattr(exc, "status_code", None),
                    dossier_id=did,
                )
                counters["errors"] += 1

        if state_dirty:
            new_brief = {
                "dossier_id": did,
                "file_number": fn,
                "apercu_hash": state_apercu_hash,
                "notes": state_notes,
                "courriels": state_courriels,
                "updated_at": now,
            }
            db.collection(COLLECTION).document(f"{BRIEF_KEY_PREFIX}{did}").set(new_brief)
            brief_states[did] = new_brief

    # ── Pass 4C: General notes briefcase (/Document/Athéna/Général/) ────
    if _has_time():
        general_notes = note_model.list_notes_without_dossier_strict(
            include_analyse=False
        )
        general_doc_dir_id = _ensure_subfolder(
            sn_client, doc_athena_id, GENERAL_FOLDER, doc_athena_folders
        )
        prev_gen = brief_states.get(GENERAL_BRIEF_KEY) or {}
        gen_state_notes: dict[str, dict[str, str]] = (
            dict(prev_gen.get("notes"))
            if isinstance(prev_gen.get("notes"), dict)
            else {}
        )
        if _reconcile_notes_folder(
            sn_client,
            notes_dir_id=general_doc_dir_id,
            notes=general_notes,
            state_notes=gen_state_notes,
            file_number_label=GENERAL_FOLDER,
            dossier_log_id=GENERAL_BRIEF_KEY,
            counters=counters,
            has_time=_has_time,
        ):
            new_gen_brief = {
                "dossier_id": "",
                "file_number": GENERAL_FOLDER,
                "notes": gen_state_notes,
                "updated_at": now,
            }
            db.collection(COLLECTION).document(
                f"{BRIEF_KEY_PREFIX}{GENERAL_BRIEF_KEY}"
            ).set(new_gen_brief)
            brief_states[GENERAL_BRIEF_KEY] = new_gen_brief
    else:
        counters["remaining"] += 1

    return counters
