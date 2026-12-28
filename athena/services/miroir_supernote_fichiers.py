"""Supernote VFS sync: handwritten notes & ``.pdf.mark`` annotations (``Manta -> Athena``) and dossier briefcase / firm reports (``Athena -> Manta``).

Maintains bare ``file_number`` folders under ``/Note/Athéna/`` and
``/Document/Athéna/`` for active dossiers plus ``Général`` (and
``/Document/Athéna/Général/Rapports/``), ingests quiet & OCR-completed
handwritten ``.note`` / ``.txt`` files and ``.pdf.mark`` annotations into
Athena Notes (with visual PDFs in ``Travaux / Notes manuscrites`` or
``/notes/{id}/manuscrit``), and mirrors ``00 - Aperçu.pdf``, ``Notes/``, the 25
most recent filed ``.eml`` ``Courriels/``, and firm reports incrementally
within App Engine's request time budget. Bookkeeping rows live in
``supernote_miroir`` under keyed IDs (``note:{sn_file_id}``,
``mark:{sn_mark_file_id}``, ``brief:{dossier_id}``; Rules 6 & 7 exception).
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from firebase_admin import storage
from google.cloud.firestore_v1.base_query import FieldFilter

from config import Config
from dav import sync as dav_sync
from models import (
    db,
    document as document_model,
    dossier as dossier_model,
    expense as expense_model,
    financial_statements as fs_model,
    folder as folder_model,
    hearing as hearing_model,
    invoice as invoice_model,
    note as note_model,
    protocol as protocol_model,
    time_entry as time_entry_model,
)
from services import financial_statements as statements_service
from tz import MTL, to_mtl
from utils import (
    cabinet as cabinet_util,
    deadlines,
    financial_statements_pdf,
    periods,
    storage_identity,
    supernote_mark,
    supernote_pdf,
    vertex_annotations,
)
from utils.logging_setup import log_supernote_mirror_event
from utils.noms_fichiers import extraire_prefixe_dossier
from utils.supernote_client import SupernoteApiError, SupernoteClient
from utils.supernote_mark import SupernoteMarkError
from utils.vertex_annotations import VertexAnnotationError

COLLECTION = "supernote_miroir"
NOTE_KEY_PREFIX = "note:"
MARK_KEY_PREFIX = "mark:"
BRIEF_KEY_PREFIX = "brief:"
GENERAL_BRIEF_KEY = "_general"

ATHENA_ROOT_FOLDER = "Athéna"
GENERAL_FOLDER = "Général"
RAPPORTS_FOLDER = "Rapports"
ARCHIVES_FOLDER = "_Archives"
BRIEF_NOTES_FOLDER = "Notes"
BRIEF_COURRIELS_FOLDER = "Courriels"
MANUSCRITS_SUBFOLDER = "Notes manuscrites"
APERCU_FILENAME = "00 - Aperçu.pdf"
ANALYSE_FILENAME = "00 - Théorie de la cause.pdf"
NOTE_PDF_RENDER_VERSION = "v2"
ANNOTATION_TITLE_PREFIX = "Annotations — "

RAPPORT_TABLEAU_BORD_FILENAME = "01 - Tableau de bord et échéances.pdf"
RAPPORT_REPERTOIRE_FILENAME = "02 - Répertoire des dossiers actifs.pdf"
RAPPORT_WIP_AR_FILENAME = "03 - Travaux en cours et comptes à recevoir.pdf"
RAPPORT_ETATS_FINANCIERS_FILENAME = "04 - États financiers.pdf"

DEFAULT_QUIET_WINDOW_MS = 10 * 60 * 1000
DEFAULT_MARK_HOLD_MS = 24 * 60 * 60 * 1000
MAX_BRIEFCASE_COURRIELS = 25
MAX_TXT_BYTES = 2 * 1024 * 1024
_CLOSED_DOSSIER_STATUSES = frozenset({"fermé", "archivé"})

# Linear regexes (CWE-1333): fixed character classes, zero nested quantifiers.
_DEFAULT_STEM_RE = re.compile(r"\A(?:Note[_-])?([0-9]{4})([0-9]{2})([0-9]{2})[_-]([0-9]{2})([0-9]{2})([0-9]{2})\Z")
_PDF_LINK_RE = re.compile(r"/(?:documents|notes)/[A-Za-z0-9_-]{8,64}(?:/manuscrit)?")
_REPORT_PREFIX_RE = re.compile(r"\A[0-9]{2}\s*-\s*")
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


def _upload_dossier_pdf_attachment(
    pdf_bytes: bytes,
    *,
    dossier_doc: dict[str, Any],
    display_name: str,
    file_name: str,
    genere_depuis: str,
    prev_pdf_doc_id: str,
) -> Optional[str]:
    """File a handwritten or annotated PDF under ``Travaux / Notes manuscrites``."""
    if not pdf_bytes or not pdf_bytes.startswith(b"%PDF"):
        return None
    uid = storage_identity.owner_uid()
    folder_id = _ensure_manuscrits_folder_id(dossier_doc["id"])
    stem = file_name.rsplit(".", 1)[0] if "." in file_name else file_name
    safe_pdf_name = _safe_pdf_filename(stem)
    doc, errs = document_model.upload_document(
        dossier_id=dossier_doc["id"],
        dossier_file_number=str(dossier_doc.get("file_number") or ""),
        file_stream=io.BytesIO(pdf_bytes),
        filename=safe_pdf_name,
        file_size=len(pdf_bytes),
        metadata={
            "display_name": _clean_for_model_text(display_name, max_length=280),
            "category": "autre",
            "folder_id": folder_id,
            "genere_depuis": genere_depuis,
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
    return _upload_dossier_pdf_attachment(
        pdf_bytes,
        dossier_doc=dossier_doc,
        display_name=f"Manuscrit — {note_title}",
        file_name=file_name,
        genere_depuis="Note manuscrite Supernote",
        prev_pdf_doc_id=prev_pdf_doc_id,
    )


def _refresh_target_link_in_content(
    content: str,
    target_url: str,
    *,
    label: str,
) -> str:
    if not target_url:
        return content
    if _PDF_LINK_RE.search(content):
        return _PDF_LINK_RE.sub(target_url, content, count=1)
    return f"*[{label}]({target_url})*\n\n{content}".strip()


def _is_annotation_note(note: dict[str, Any], annotation_note_ids: set[str]) -> bool:
    nid = str(note.get("id") or "")
    title = str(note.get("title") or "")
    return (nid in annotation_note_ids) or title.startswith(ANNOTATION_TITLE_PREFIX)


def _default_transcribe_page(
    page_pdf_bytes: bytes,
    *,
    page_number: int,
    document_label: str = "",
) -> str:
    return vertex_annotations.transcribe_annotated_pdf_page(
        page_pdf_bytes,
        project_id=str(getattr(Config, "FIREBASE_PROJECT_ID", "") or ""),
        page_number=page_number,
        document_label=document_label,
    )


def _can_replace_managed_pdf(
    sn_client: SupernoteClient,
    *,
    dir_id: int,
    file_name: str,
    protected_pdf_keys: set[tuple[int, str]],
    removable_mark_ids: dict[tuple[int, str], tuple[int, str]],
    mark_links: dict[str, dict[str, Any]],
    dossier_log_id: str,
    counters: dict[str, int],
) -> bool:
    """Return True if *file_name* can be overwritten/pruned; clears expired ``.mark`` first."""
    key = (dir_id, file_name)
    if key in protected_pdf_keys:
        return False
    expired = removable_mark_ids.get(key)
    if expired is not None:
        mark_int_id, mark_str_id = expired
        try:
            sn_client.delete_items([mark_int_id], dir_id)
        except SupernoteApiError as exc:
            log_supernote_mirror_event(
                "miroir_supernote_briefcase_error",
                outcome="failure",
                reason=exc.reason,
                status_code=exc.status_code,
                dossier_id=dossier_log_id,
            )
            counters["errors"] += 1
            return False
        db.collection(COLLECTION).document(f"{MARK_KEY_PREFIX}{mark_str_id}").delete()
        mark_links.pop(mark_str_id, None)
        removable_mark_ids.pop(key, None)
    return True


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
    protected_pdf_keys: Optional[set[tuple[int, str]]] = None,
    removable_mark_ids: Optional[dict[tuple[int, str], tuple[int, str]]] = None,
    mark_links: Optional[dict[str, dict[str, Any]]] = None,
) -> bool:
    """Sync *notes* incrementally as ``Noto Serif`` PDFs inside *notes_dir_id*."""
    prot = protected_pdf_keys if protected_pdf_keys is not None else set()
    rem = removable_mark_ids if removable_mark_ids is not None else {}
    mlinks = mark_links if mark_links is not None else {}

    state_dirty = False
    remote_notes_files = _file_map(sn_client.list_directory(notes_dir_id))
    note_filenames = _assign_unique_filenames([
        (str(n["id"]), _note_target_stem(n)) for n in notes if n.get("id")
    ])
    live_note_ids = set(note_filenames)

    # Prune deleted or renamed note PDFs (deferring if protected by active .mark)
    for old_nid in list(state_notes):
        old_info = state_notes.get(old_nid) or {}
        old_fname = str(old_info.get("file_name") or "")
        new_fname = note_filenames.get(old_nid, "")
        if old_nid not in live_note_ids or (old_fname and old_fname != new_fname):
            if old_fname and old_fname in remote_notes_files:
                if not _can_replace_managed_pdf(
                    sn_client,
                    dir_id=notes_dir_id,
                    file_name=old_fname,
                    protected_pdf_keys=prot,
                    removable_mark_ids=rem,
                    mark_links=mlinks,
                    dossier_log_id=dossier_log_id,
                    counters=counters,
                ):
                    continue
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
        if not _can_replace_managed_pdf(
            sn_client,
            dir_id=notes_dir_id,
            file_name=target_fname,
            protected_pdf_keys=prot,
            removable_mark_ids=rem,
            mark_links=mlinks,
            dossier_log_id=dossier_log_id,
            counters=counters,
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


def _list_firm_upcoming_hearings_strict(
    *, today_mtl_date, days: int = 60
) -> list[dict[str, Any]]:
    """Return upcoming non-cancelled hearings across all dossiers over *days* strictly."""
    floor_utc = datetime(
        today_mtl_date.year, today_mtl_date.month, today_mtl_date.day,
        0, 0, tzinfo=MTL,
    ).astimezone(timezone.utc)
    horizon_utc = floor_utc + timedelta(days=days + 1)
    query = (
        db.collection(hearing_model.COLLECTION)
        .where(filter=FieldFilter("start_datetime", ">=", floor_utc))
        .where(filter=FieldFilter("start_datetime", "<=", horizon_utc))
    )
    out: list[tuple[datetime, dict[str, Any]]] = []
    for snap in query.stream():
        doc = hearing_model._migrate_hearing(snap.to_dict() or {})
        if not doc.get("id"):
            doc["id"] = snap.id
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
        if floor_utc <= start_utc <= horizon_utc:
            out.append((start_utc, doc))
    out.sort(key=lambda pair: (pair[0], str(pair[1].get("id") or "")))
    return [doc for _, doc in out]


def _collect_firm_wip_and_ar_strict(
    *,
    today_mtl_date,
    active_by_id: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int, int, str]:
    """Read unbilled WIP and sent/overdue invoices strictly (single-field indexes)."""
    wip_by_dossier: dict[str, dict[str, Any]] = {}
    wip_sig: list[tuple[str, str, int]] = []

    for snap in db.collection(time_entry_model.COLLECTION).where(
        filter=FieldFilter("invoiced", "==", False)
    ).stream():
        row = snap.to_dict() or {}
        if not row.get("billable"):
            continue
        did = str(row.get("dossier_id") or "")
        amt = int(row.get("amount") or 0)
        hrs = float(row.get("hours") or 0.0)
        entry = wip_by_dossier.setdefault(
            did,
            {
                "dossier_id": did,
                "file_number": str(row.get("dossier_file_number") or "").strip(),
                "label": str(row.get("dossier_title") or "").strip(),
                "hours": 0.0,
                "time_cents": 0,
                "expense_cents": 0,
                "total_cents": 0,
            },
        )
        entry["hours"] += hrs
        entry["time_cents"] += amt
        entry["total_cents"] += amt
        wip_sig.append(("t", str(row.get("id") or snap.id), amt))

    for snap in db.collection(expense_model.COLLECTION).where(
        filter=FieldFilter("invoiced", "==", False)
    ).stream():
        row = snap.to_dict() or {}
        did = str(row.get("dossier_id") or "")
        amt = int(row.get("amount") or 0)
        entry = wip_by_dossier.setdefault(
            did,
            {
                "dossier_id": did,
                "file_number": str(row.get("dossier_file_number") or "").strip(),
                "label": str(row.get("dossier_title") or "").strip(),
                "hours": 0.0,
                "time_cents": 0,
                "expense_cents": 0,
                "total_cents": 0,
            },
        )
        entry["expense_cents"] += amt
        entry["total_cents"] += amt
        wip_sig.append(("e", str(row.get("id") or snap.id), amt))

    wip_rows: list[dict[str, Any]] = []
    for did, entry in wip_by_dossier.items():
        if entry["total_cents"] <= 0 and entry["hours"] <= 0:
            continue
        d_doc = active_by_id.get(did)
        if d_doc is not None:
            entry["file_number"] = str(d_doc.get("file_number") or entry["file_number"])
            clients = d_doc.get("clients") or []
            cname = str(clients[0].get("name") or "") if clients and isinstance(clients[0], dict) else ""
            dtitle = str(d_doc.get("title") or "")
            entry["label"] = f"{cname} — {dtitle}" if (cname and dtitle) else (cname or dtitle or entry["label"])
        entry["hours"] = round(entry["hours"], 1)
        wip_rows.append(entry)
    wip_rows.sort(key=lambda r: (-int(r["total_cents"]), str(r["file_number"])))
    total_wip_cents = sum(int(r["total_cents"]) for r in wip_rows)

    invoice_rows: list[dict[str, Any]] = []
    inv_sig: list[tuple[str, str, int, str]] = []
    seen_inv: set[str] = set()
    for status_val in ("en_retard", "envoyée"):
        for snap in db.collection(invoice_model.COLLECTION).where(
            filter=FieldFilter("status", "==", status_val)
        ).stream():
            inv = snap.to_dict() or {}
            iid = str(inv.get("id") or snap.id)
            if iid in seen_inv:
                continue
            seen_inv.add(iid)
            bal = int(invoice_model.balance_of(inv))
            if bal <= 0:
                continue
            overdue = invoice_model.is_overdue(inv, today=today_mtl_date)
            days_late = invoice_model.days_overdue(inv, today=today_mtl_date) if overdue else 0
            invoice_rows.append({
                "id": iid,
                "invoice_number": str(inv.get("invoice_number") or ""),
                "dossier_file_number": str(inv.get("dossier_file_number") or ""),
                "client_name": str(inv.get("client_name") or ""),
                "date": inv.get("date"),
                "due_date": inv.get("due_date"),
                "overdue": overdue or status_val == "en_retard",
                "days_overdue": days_late,
                "balance_cents": bal,
            })
            inv_sig.append((iid, str(inv.get("etag") or ""), bal, str(days_late)))

    invoice_rows.sort(
        key=lambda r: (
            not r["overdue"],
            -int(r["days_overdue"]),
            str(r["invoice_number"]),
        )
    )
    total_ar_cents = sum(int(r["balance_cents"]) for r in invoice_rows)
    fingerprint = _sha256_text(json.dumps(
        {
            "v": 1,
            "day": today_mtl_date.isoformat(),
            "wip": sorted(wip_sig),
            "inv": sorted(inv_sig),
        },
        sort_keys=True,
    ))
    return wip_rows, invoice_rows, total_wip_cents, total_ar_cents, fingerprint


def _ingest_pdf_marks(
    sn_client: SupernoteClient,
    *,
    doc_athena_id: int,
    doc_athena_folders: dict[str, dict[str, Any]],
    active_by_fn: dict[str, dict[str, Any]],
    mark_links: dict[str, dict[str, Any]],
    now: datetime,
    now_ms: int,
    quiet_window_ms: int,
    mark_hold_ms: int,
    has_time,
    transcribe_page_fn: Callable[..., str],
    counters: dict[str, int],
) -> tuple[set[tuple[int, str]], dict[tuple[int, str], tuple[int, str]]]:
    """Scan ``/Document/Athéna/`` for ``.pdf.mark`` sidecars, flatten & OCR contextually."""
    protected_pdf_keys: set[tuple[int, str]] = set()
    removable_mark_ids: dict[tuple[int, str], tuple[int, str]] = {}
    today_iso = deadlines.today_mtl().isoformat()

    # Collect (dir_id, base_pdf_item, mark_item, dossier_doc, is_periodic_report)
    mark_pairs: list[tuple[int, dict[str, Any], dict[str, Any], Optional[dict[str, Any]], bool]] = []

    def _scan_dir(
        dir_id: int,
        dossier_doc: Optional[dict[str, Any]],
        *,
        is_periodic_dir: bool,
        recurse_once: bool,
    ) -> None:
        items = sn_client.list_directory(dir_id)
        files_by_name = _file_map(items)
        for fname, mitem in files_by_name.items():
            if not fname.lower().endswith(".pdf.mark"):
                continue
            base_name = fname[:-5]
            base_item = files_by_name.get(base_name)
            if base_item is None:
                continue
            is_periodic = is_periodic_dir or (base_name == APERCU_FILENAME)
            mark_pairs.append((dir_id, base_item, mitem, dossier_doc, is_periodic))
        if recurse_once:
            for sub_name, sub_item in _folder_map(items).items():
                if sub_name == ARCHIVES_FOLDER:
                    continue
                _scan_dir(
                    int(sub_item["id"]),
                    dossier_doc,
                    is_periodic_dir=(dossier_doc is None and sub_name == RAPPORTS_FOLDER),
                    recurse_once=False,
                )

    for folder_name, fitem in sorted(doc_athena_folders.items()):
        if folder_name == GENERAL_FOLDER:
            _scan_dir(int(fitem["id"]), None, is_periodic_dir=False, recurse_once=True)
        elif folder_name in active_by_fn:
            _scan_dir(
                int(fitem["id"]),
                active_by_fn[folder_name],
                is_periodic_dir=False,
                recurse_once=True,
            )

    for dir_id, base_item, mark_item, dossier_doc, is_periodic in mark_pairs:
        mark_fid = str(mark_item.get("id") or "").strip()
        base_fid = str(base_item.get("id") or "").strip()
        base_fname = str(base_item.get("fileName") or "").strip()
        if not mark_fid or not base_fid or not base_fname:
            continue
        mark_md5 = str(mark_item.get("md5") or "").strip()
        base_md5 = str(base_item.get("md5") or "").strip()
        update_ms = int(mark_item.get("updateTime") or 0)
        pdf_key = (dir_id, base_fname)

        if update_ms > 0 and (now_ms - update_ms) < quiet_window_ms:
            counters["notes_deferred"] += 1
            protected_pdf_keys.add(pdf_key)
            continue

        link = mark_links.get(mark_fid)
        if link is not None and str(link.get("last_md5") or "") == mark_md5:
            if bool(link.get("has_ink")) and update_ms > 0 and (now_ms - update_ms) < mark_hold_ms:
                protected_pdf_keys.add(pdf_key)
            else:
                removable_mark_ids[pdf_key] = (int(mark_fid), mark_fid)
            continue

        if not has_time():
            counters["remaining"] += 1
            protected_pdf_keys.add(pdf_key)
            continue

        base_stem = base_fname[:-4] if base_fname.lower().endswith(".pdf") else base_fname
        log_did = dossier_doc["id"] if dossier_doc is not None else GENERAL_BRIEF_KEY
        try:
            mark_bytes = sn_client.download_file_bytes(mark_fid)
            base_pdf_bytes = sn_client.download_file_bytes(base_fid)
            flat = supernote_mark.flatten_pdf_with_mark(base_pdf_bytes, mark_bytes)
        except (SupernoteApiError, SupernoteMarkError) as exc:
            log_supernote_mirror_event(
                "miroir_supernote_note_error",
                outcome="failure",
                reason=getattr(exc, "reason", "mark_flatten_failed"),
                status_code=getattr(exc, "status_code", None),
                supernote_file_id=mark_fid,
                dossier_id=log_did,
            )
            counters["errors"] += 1
            protected_pdf_keys.add(pdf_key)
            continue

        if flat is None:
            empty_link = {
                "sn_mark_file_id": mark_fid,
                "sn_pdf_file_id": base_fid,
                "last_md5": mark_md5,
                "last_pdf_md5": base_md5,
                "last_update_ms": update_ms,
                "has_ink": False,
                "athena_note_id": str((link or {}).get("athena_note_id") or ""),
                "athena_pdf_doc_id": str((link or {}).get("athena_pdf_doc_id") or ""),
                "dossier_id": dossier_doc["id"] if dossier_doc is not None else "",
                "page_hashes": {},
                "page_ocr": {},
                "updated_at": now,
            }
            db.collection(COLLECTION).document(f"{MARK_KEY_PREFIX}{mark_fid}").set(empty_link)
            mark_links[mark_fid] = empty_link
            removable_mark_ids[pdf_key] = (int(mark_fid), mark_fid)
            continue

        # Incremental per-page contextual OCR (reuse unchanged pages)
        prev_hashes = dict((link or {}).get("page_hashes") or {})
        prev_ocr = dict((link or {}).get("page_ocr") or {})
        new_hashes: dict[str, str] = {}
        new_ocr: dict[str, str] = {}
        ocr_failed = False
        for ap in flat.annotated_pages:
            p_key = str(ap.page_number)
            new_hashes[p_key] = ap.page_hash
            if prev_hashes.get(p_key) == ap.page_hash and prev_ocr.get(p_key):
                new_ocr[p_key] = str(prev_ocr[p_key])
                continue
            try:
                transcript = transcribe_page_fn(
                    ap.single_page_pdf,
                    page_number=ap.page_number,
                    document_label=base_stem,
                )
            except VertexAnnotationError as exc:
                log_supernote_mirror_event(
                    "miroir_supernote_note_error",
                    outcome="failure",
                    reason=exc.reason,
                    status_code=exc.status_code,
                    supernote_file_id=mark_fid,
                    dossier_id=log_did,
                )
                counters["errors"] += 1
                protected_pdf_keys.add(pdf_key)
                ocr_failed = True
                break
            new_ocr[p_key] = str(transcript or "").strip()

        if ocr_failed:
            continue

        sections = [
            f"### Page {ap.page_number}\n\n{new_ocr[str(ap.page_number)]}"
            for ap in flat.annotated_pages
            if new_ocr.get(str(ap.page_number))
        ]
        body_core = "\n\n---\n\n".join(sections)

        existing_note: Optional[dict[str, Any]] = None
        if link and link.get("athena_note_id"):
            existing_note = note_model.get_note_strict(str(link["athena_note_id"]))

        clean_stem = _REPORT_PREFIX_RE.sub("", base_stem).strip() or base_stem
        if existing_note is not None:
            note_title = str(existing_note.get("title") or "").strip() or f"{ANNOTATION_TITLE_PREFIX}{clean_stem}"
        elif is_periodic:
            note_title = _clean_for_model_text(
                f"{ANNOTATION_TITLE_PREFIX}{clean_stem} ({today_iso})",
                max_length=180,
            )
        else:
            note_title = _clean_for_model_text(
                f"{ANNOTATION_TITLE_PREFIX}{base_stem}",
                max_length=180,
            )

        category = (
            "analyse"
            if (is_periodic or base_fname == ANALYSE_FILENAME)
            else "autre"
        )
        prev_pdf_doc_id = str((link or {}).get("athena_pdf_doc_id") or "")
        pdf_doc_id = prev_pdf_doc_id
        saved_note: Optional[dict[str, Any]] = None

        try:
            if dossier_doc is not None:
                uploaded_id = _upload_dossier_pdf_attachment(
                    flat.flattened_pdf,
                    dossier_doc=dossier_doc,
                    display_name=f"Annoté — {base_stem}",
                    file_name=f"{base_stem} (annoté).pdf",
                    genere_depuis="PDF annoté Supernote",
                    prev_pdf_doc_id=prev_pdf_doc_id,
                )
                if uploaded_id:
                    pdf_doc_id = uploaded_id
                content = (
                    f"*[Voir le PDF annoté](/documents/{pdf_doc_id})*\n\n{body_core}"
                    if pdf_doc_id
                    else body_core
                )
                if existing_note is None:
                    created_note, errs = note_model.create_note({
                        "title": note_title,
                        "content": content,
                        "category": category,
                        "dossier_id": dossier_doc["id"],
                        "dossier_file_number": str(dossier_doc.get("file_number") or ""),
                        "dossier_title": str(dossier_doc.get("title") or ""),
                    })
                    if errs or created_note is None:
                        raise SupernoteMarkError("note_create_refused")
                    dav_sync.relocate_resource(
                        created_note["id"],
                        old_dossier_id=None,
                        new_dossier_id=dossier_doc["id"],
                        created=True,
                    )
                    saved_note = created_note
                    counters["marks_imported"] += 1
                else:
                    updated_note, errs = note_model.update_note(
                        existing_note["id"],
                        {"content": content},
                        expected_etag=existing_note.get("etag"),
                    )
                    if errs or updated_note is None:
                        raise SupernoteMarkError("note_update_refused")
                    dav_sync.bump_ctag(dav_sync.collection_for(dossier_doc["id"]))
                    saved_note = updated_note
                    counters["marks_updated"] += 1
            else:
                uid = storage_identity.owner_uid()
                if existing_note is None:
                    created_note, errs = note_model.create_note({
                        "title": note_title,
                        "content": body_core,
                        "category": category,
                        "dossier_id": "",
                    })
                    if errs or created_note is None:
                        raise SupernoteMarkError("note_create_refused")
                    note_model.upload_note_manuscrit_pdf(
                        created_note["id"], flat.flattened_pdf, user_id=uid
                    )
                    linked_content = (
                        f"*[Voir le PDF annoté](/notes/{created_note['id']}/manuscrit)*\n\n{body_core}"
                    )
                    updated_note, u_errs = note_model.update_note(
                        created_note["id"],
                        {"content": linked_content},
                        expected_etag=created_note.get("etag"),
                    )
                    saved_note = updated_note if (not u_errs and updated_note is not None) else created_note
                    dav_sync.relocate_resource(
                        saved_note["id"],
                        old_dossier_id=None,
                        new_dossier_id=None,
                        created=True,
                    )
                    counters["marks_imported"] += 1
                else:
                    note_model.upload_note_manuscrit_pdf(
                        existing_note["id"], flat.flattened_pdf, user_id=uid
                    )
                    linked_content = (
                        f"*[Voir le PDF annoté](/notes/{existing_note['id']}/manuscrit)*\n\n{body_core}"
                    )
                    updated_note, errs = note_model.update_note(
                        existing_note["id"],
                        {"content": linked_content},
                        expected_etag=existing_note.get("etag"),
                    )
                    if errs or updated_note is None:
                        raise SupernoteMarkError("note_update_refused")
                    dav_sync.bump_ctag(dav_sync.collection_for(None))
                    saved_note = updated_note
                    counters["marks_updated"] += 1
        except (SupernoteMarkError, storage_identity.StorageIdentityUnavailable, ValueError) as exc:
            log_supernote_mirror_event(
                "miroir_supernote_note_error",
                outcome="failure",
                reason=getattr(exc, "reason", type(exc).__name__),
                supernote_file_id=mark_fid,
                dossier_id=log_did,
            )
            counters["errors"] += 1
            protected_pdf_keys.add(pdf_key)
            continue

        new_mark_doc = {
            "sn_mark_file_id": mark_fid,
            "sn_pdf_file_id": base_fid,
            "last_md5": mark_md5,
            "last_pdf_md5": base_md5,
            "last_update_ms": update_ms,
            "has_ink": True,
            "athena_note_id": saved_note["id"] if saved_note is not None else "",
            "athena_pdf_doc_id": pdf_doc_id,
            "dossier_id": dossier_doc["id"] if dossier_doc is not None else "",
            "page_hashes": new_hashes,
            "page_ocr": new_ocr,
            "updated_at": now,
        }
        db.collection(COLLECTION).document(f"{MARK_KEY_PREFIX}{mark_fid}").set(new_mark_doc)
        mark_links[mark_fid] = new_mark_doc

        if update_ms <= 0 or (now_ms - update_ms) < mark_hold_ms:
            protected_pdf_keys.add(pdf_key)
        else:
            removable_mark_ids[pdf_key] = (int(mark_fid), mark_fid)

    return protected_pdf_keys, removable_mark_ids


def _reconcile_firm_reports(
    sn_client: SupernoteClient,
    *,
    rapports_dir_id: int,
    state_rapports: dict[str, dict[str, str]],
    active_dossiers: list[dict[str, Any]],
    active_by_id: dict[str, dict[str, Any]],
    athena_tasks_by_id: dict[str, dict[str, Any]],
    prescriptions_by_dossier: dict[str, dict[str, Any]],
    protocols_by_dossier: dict[str, tuple[Optional[dict[str, Any]], Optional[dict[str, Any]]]],
    hearings_by_dossier: dict[str, list[dict[str, Any]]],
    now: datetime,
    has_time,
    protected_pdf_keys: set[tuple[int, str]],
    removable_mark_ids: dict[tuple[int, str], tuple[int, str]],
    mark_links: dict[str, dict[str, Any]],
    counters: dict[str, int],
) -> bool:
    """Incrementally sync the 4 Firm Reports under ``/Document/Athéna/Général/Rapports/``."""
    state_dirty = False
    today = deadlines.today_mtl()
    remote_files = _file_map(sn_client.list_directory(rapports_dir_id))

    def _maybe_upload(report_key: str, file_name: str, want_hash: str, render_fn) -> None:
        nonlocal state_dirty
        prev = state_rapports.get(report_key) or {}
        if (
            prev.get("hash") == want_hash
            and prev.get("file_name") == file_name
            and file_name in remote_files
        ):
            return
        if not _can_replace_managed_pdf(
            sn_client,
            dir_id=rapports_dir_id,
            file_name=file_name,
            protected_pdf_keys=protected_pdf_keys,
            removable_mark_ids=removable_mark_ids,
            mark_links=mark_links,
            dossier_log_id=GENERAL_BRIEF_KEY,
            counters=counters,
        ):
            return
        if not has_time():
            counters["remaining"] += 1
            return
        try:
            pdf_bytes = render_fn()
            sn_client.upload_bytes(rapports_dir_id, file_name, pdf_bytes)
            state_rapports[report_key] = {"hash": want_hash, "file_name": file_name}
            state_dirty = True
            counters["rapports_uploaded"] += 1
        except Exception as exc:
            log_supernote_mirror_event(
                "miroir_supernote_briefcase_error",
                outcome="failure",
                reason=getattr(exc, "reason", type(exc).__name__),
                status_code=getattr(exc, "status_code", None),
                dossier_id=GENERAL_BRIEF_KEY,
            )
            counters["errors"] += 1

    # 1. 01 - Tableau de bord et échéances.pdf
    firm_hearings = _list_firm_upcoming_hearings_strict(today_mtl_date=today, days=60)
    urgent_tasks: list[dict[str, Any]] = []
    for t in athena_tasks_by_id.values():
        if str(t.get("status") or "") not in ("à_faire", "en_cours"):
            continue
        due = t.get("due_date")
        if not due:
            continue
        days_left = deadlines.days_until(due, today=today)
        if days_left is not None and days_left <= 14:
            urgent_tasks.append({
                "id": str(t.get("id") or ""),
                "etag": str(t.get("etag") or ""),
                "title": str(t.get("title") or ""),
                "dossier_number": str(t.get("dossier_number") or ""),
                "priority": str(t.get("priority") or "normale"),
                "due_date": due,
                "overdue": deadlines.is_past_due(due, today=today),
                "days_left": days_left,
            })
    urgent_tasks.sort(key=lambda x: (not x["overdue"], x["days_left"], x["title"].lower()))

    urgent_steps: list[dict[str, Any]] = []
    for d_doc in active_dossiers:
        did = str(d_doc.get("id") or "")
        fn = str(d_doc.get("file_number") or "")
        inst_p, ouv_p = protocols_by_dossier.get(did, (None, None))
        for proto in (inst_p, ouv_p):
            if not proto:
                continue
            for step in proto.get("steps") or []:
                if step.get("status") == "complété":
                    continue
                due = step.get("deadline_date")
                if not due:
                    continue
                days_left = deadlines.days_until(due, today=today)
                if days_left is not None and days_left <= 21:
                    urgent_steps.append({
                        "id": str(step.get("id") or ""),
                        "etag": str(step.get("etag") or ""),
                        "dossier_file_number": fn,
                        "title": str(step.get("title") or ""),
                        "cpc_reference": str(step.get("cpc_reference") or ""),
                        "status": str(step.get("status") or ""),
                        "deadline_date": due,
                        "overdue": deadlines.is_past_due(due, today=today),
                        "days_left": days_left,
                    })
    urgent_steps.sort(key=lambda x: (not x["overdue"], x["days_left"], x["dossier_file_number"]))

    prescription_alerts: list[dict[str, Any]] = []
    for d_doc in active_dossiers:
        did = str(d_doc.get("id") or "")
        presc = prescriptions_by_dossier.get(did) or {}
        p_stat = str(presc.get("status") or "")
        p_eff = presc.get("date_effective")
        days_rem = (
            deadlines.days_until(p_eff, today=today, regime=deadlines.CIVIL)
            if p_eff is not None
            else None
        )
        if p_stat in ("echue", "a_verifier") or (days_rem is not None and days_rem <= 90):
            prescription_alerts.append({
                "id": did,
                "file_number": str(d_doc.get("file_number") or ""),
                "title": str(d_doc.get("title") or ""),
                "status": p_stat,
                "date_effective": p_eff,
                "days_remaining": days_rem,
            })
    prescription_alerts.sort(
        key=lambda x: (
            x["days_remaining"] if x["days_remaining"] is not None else 99999,
            x["file_number"],
        )
    )

    tb_hash = _sha256_text(json.dumps(
        {
            "v": 1,
            "day": today.isoformat(),
            "hearings": [(str(h.get("id") or ""), str(h.get("etag") or "")) for h in firm_hearings],
            "tasks": [(t["id"], t["etag"]) for t in urgent_tasks],
            "steps": [(s["id"], s["etag"], s["status"]) for s in urgent_steps],
            "presc": [
                (p["id"], p["status"], str(p["days_remaining"]))
                for p in prescription_alerts
            ],
        },
        sort_keys=True,
    ))
    _maybe_upload(
        "tableau_bord",
        RAPPORT_TABLEAU_BORD_FILENAME,
        tb_hash,
        lambda: supernote_pdf.render_cabinet_tableau_bord_pdf(
            upcoming_hearings=firm_hearings,
            urgent_tasks=urgent_tasks,
            urgent_steps=urgent_steps,
            prescription_alerts=prescription_alerts,
            generated_at=now,
        ),
    )

    # 2. 02 - Répertoire des dossiers actifs.pdf
    dossier_rows: list[dict[str, Any]] = []
    rep_sig: list[Any] = []
    for d_doc in sorted(active_dossiers, key=lambda d: str(d.get("file_number") or "")):
        did = str(d_doc.get("id") or "")
        clients = [c for c in (d_doc.get("clients") or []) if isinstance(c, dict)]
        opposing = [o for o in (d_doc.get("opposing_parties") or []) if isinstance(o, dict)]
        client_name = str(clients[0].get("name") or "") if clients else ""
        opp_bits: list[str] = []
        if opposing:
            opp_name = str(opposing[0].get("name") or "").strip()
            opp_av = str(opposing[0].get("avocat_name") or "").strip()
            if opp_name:
                opp_bits.append(opp_name)
            if opp_av:
                opp_bits.append(f"Proc. : {opp_av}")
        inst_p, ouv_p = protocols_by_dossier.get(did, (None, None))
        active_p = inst_p or ouv_p
        stage = ""
        next_due = ""
        if active_p:
            open_steps = [s for s in (active_p.get("steps") or []) if s.get("status") != "complété"]
            if open_steps:
                stage = str(open_steps[0].get("title") or "")
                if open_steps[0].get("deadline_date"):
                    d_iso = supernote_pdf._fmt_date(open_steps[0]["deadline_date"])
                    next_due = f"{d_iso} — {stage}"
        d_hearings = hearings_by_dossier.get(did) or []
        if d_hearings and not next_due:
            h0 = d_hearings[0]
            next_due = f"{supernote_pdf._fmt_instant_mtl(h0.get('start_datetime'))} — {h0.get('title') or 'Audience'}"
        presc = prescriptions_by_dossier.get(did) or {}
        dossier_rows.append({
            "file_number": str(d_doc.get("file_number") or ""),
            "client": client_name,
            "title": str(d_doc.get("title") or ""),
            "opposing": " / ".join(opp_bits),
            "status": str(d_doc.get("status") or ""),
            "stage": stage,
            "next_deadline": next_due,
            "prescription_status": str(presc.get("status") or ""),
            "prescription_date": presc.get("date_effective"),
        })
        rep_sig.append((did, str(d_doc.get("etag") or ""), stage, next_due, str(presc.get("status") or "")))

    rep_hash = _sha256_text(json.dumps({"v": 1, "rows": rep_sig}, sort_keys=True))
    _maybe_upload(
        "repertoire",
        RAPPORT_REPERTOIRE_FILENAME,
        rep_hash,
        lambda: supernote_pdf.render_cabinet_repertoire_dossiers_pdf(
            dossier_rows=dossier_rows,
            generated_at=now,
        ),
    )

    # 3. 03 - Travaux en cours et comptes à recevoir.pdf
    wip_rows, invoice_rows, total_wip_cents, total_ar_cents, wip_hash = (
        _collect_firm_wip_and_ar_strict(
            today_mtl_date=today,
            active_by_id=active_by_id,
        )
    )
    _maybe_upload(
        "wip_ar",
        RAPPORT_WIP_AR_FILENAME,
        wip_hash,
        lambda: supernote_pdf.render_cabinet_wip_ar_pdf(
            wip_rows=wip_rows,
            invoice_rows=invoice_rows,
            total_wip_cents=total_wip_cents,
            total_ar_cents=total_ar_cents,
            generated_at=now,
        ),
    )

    # 4. 04 - États financiers.pdf (current running month via single authority)
    period = (
        periods.month_of(today)
        if today >= fs_model.BOOKS_START
        else periods.default_period(today, fs_model.BOOKS_START)
    )
    statements, view, _counts = statements_service.build(period, today=today, now=now)
    if fs_model.pdf_refusal(statements):
        log_supernote_mirror_event(
            "miroir_supernote_briefcase_error",
            outcome="failure",
            reason="etats_financiers_unavailable",
            dossier_id=GENERAL_BRIEF_KEY,
        )
    else:
        fin_hash = _sha256_text(json.dumps(
            {
                "v": 1,
                "period": period.slug,
                "sections": view["sections"],
                "points": view["points"],
            },
            sort_keys=True,
            default=str,
        ))
        def _render_fin() -> bytes:
            cab = cabinet_util.cabinet_dict()
            firm = cab.get("organisation") or cab.get("nom") or ""
            return financial_statements_pdf.render_financial_statements_pdf_bytes(
                sections=view["sections"] + [view["points"]],
                period_label=periods.label_fr(period),
                span=periods.span_fr(period),
                as_of_line=view["as_of_line"],
                firm_name=firm,
                generated_at=statements.now,
                notices=[view["computed_line"], view["floors_heading"], *view["floors"]],
            )

        _maybe_upload(
            "etats_financiers",
            RAPPORT_ETATS_FINANCIERS_FILENAME,
            fin_hash,
            _render_fin,
        )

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
    mark_hold_ms: int = DEFAULT_MARK_HOLD_MS,
    transcribe_page_fn: Optional[Callable[..., str]] = None,
) -> dict[str, int]:
    """Run Pass 3 (notes & ``.pdf.mark`` ``Manta -> Athena``) and Pass 4 (briefcase & reports)."""
    counters = {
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
    transcribe_fn = transcribe_page_fn or _default_transcribe_page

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
    mark_links: dict[str, dict[str, Any]] = {}
    brief_states: dict[str, dict[str, Any]] = {}
    for snap in db.collection(COLLECTION).stream():
        data = snap.to_dict() or {}
        if snap.id.startswith(NOTE_KEY_PREFIX):
            sn_fid = snap.id[len(NOTE_KEY_PREFIX):]
            if sn_fid:
                note_links[sn_fid] = data
        elif snap.id.startswith(MARK_KEY_PREFIX):
            sn_mfid = snap.id[len(MARK_KEY_PREFIX):]
            if sn_mfid:
                mark_links[sn_mfid] = data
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

        # Attach rendered handwritten PDF for Général .note notebooks via /notes/{id}/manuscrit.
        if is_note and pdf_dossier is None and saved_note is not None:
            should_upload_gen_pdf = (
                str((link or {}).get("sn_md5") or "") != md5
                or not str((link or {}).get("general_pdf_attached") or "")
            )
            if should_upload_gen_pdf:
                try:
                    gen_pdf_bytes = sn_client.export_note_pdf(sn_fid)
                    if gen_pdf_bytes and gen_pdf_bytes.startswith(b"%PDF"):
                        uid = storage_identity.owner_uid()
                        note_model.upload_note_manuscrit_pdf(
                            saved_note["id"], gen_pdf_bytes, user_id=uid
                        )
                        target_url = f"/notes/{saved_note['id']}/manuscrit"
                        refreshed_content = _refresh_target_link_in_content(
                            str(saved_note.get("content") or ""),
                            target_url,
                            label="Voir l'original manuscrit (PDF)",
                        )
                        if refreshed_content != str(saved_note.get("content") or ""):
                            upd_n, u_errs = note_model.update_note(
                                saved_note["id"],
                                {"content": refreshed_content},
                                expected_etag=saved_note.get("etag"),
                            )
                            if not u_errs and upd_n is not None:
                                saved_note = upd_n
                                dav_sync.bump_ctag(dav_sync.collection_for(None))
                except (SupernoteApiError, storage_identity.StorageIdentityUnavailable, ValueError) as exc:
                    log_supernote_mirror_event(
                        "miroir_supernote_note_error",
                        outcome="failure",
                        reason=getattr(exc, "reason", "pdf_export_failed"),
                        supernote_file_id=sn_fid,
                    )
                    counters["errors"] += 1

        new_link_doc = {
            "supernote_file_id": sn_fid,
            "athena_note_id": saved_note["id"],
            "athena_etag": str(saved_note.get("etag") or ""),
            "athena_pdf_doc_id": pdf_doc_id,
            "pdf_dossier_id": (pdf_dossier["id"] if pdf_dossier is not None and pdf_doc_id else ""),
            "general_pdf_attached": bool(is_note and pdf_dossier is None),
            "sn_md5": md5,
            "sn_file_name": fname,
            "folder_fn": folder_fn,
            "page_hashes": new_hashes,
            "updated_at": now,
        }
        db.collection(COLLECTION).document(f"{NOTE_KEY_PREFIX}{sn_fid}").set(new_link_doc)
        note_links[sn_fid] = new_link_doc

    # ── Pass 3M: Ingest .pdf.mark annotations BEFORE Pass 4 mutates PDFs ──
    doc_athena_folders = _folder_map(sn_client.list_directory(doc_athena_id))
    protected_pdf_keys, removable_mark_ids = _ingest_pdf_marks(
        sn_client,
        doc_athena_id=doc_athena_id,
        doc_athena_folders=doc_athena_folders,
        active_by_fn=active_by_fn,
        mark_links=mark_links,
        now=now,
        now_ms=now_ms,
        quiet_window_ms=quiet_window_ms,
        mark_hold_ms=mark_hold_ms,
        has_time=_has_time,
        transcribe_page_fn=transcribe_fn,
        counters=counters,
    )
    annotation_note_ids = {
        str(m.get("athena_note_id") or "")
        for m in mark_links.values()
        if m.get("athena_note_id")
    }

    # ── Pass 4A: Delete closed-dossier folders under /Document/Athéna/ ──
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

    prescriptions_by_dossier: dict[str, dict[str, Any]] = {}
    protocols_by_dossier: dict[str, tuple[Optional[dict[str, Any]], Optional[dict[str, Any]]]] = {}
    hearings_by_dossier: dict[str, list[dict[str, Any]]] = {}

    for d_doc in sorted(active_dossiers, key=lambda d: str(d.get("file_number") or "")):
        did = str(d_doc.get("id") or "")
        fn = str(d_doc.get("file_number") or "").strip()
        if not did or not fn:
            continue
        if not _has_time():
            counters["remaining"] += 1
            continue

        # Strict reads for this dossier before any mutations
        all_dossier_notes = note_model.list_notes_strict(did, include_analyse=True)
        notes = [n for n in all_dossier_notes if not _is_annotation_note(n, annotation_note_ids)]
        instance_proto, ouverture_proto = _list_active_protocols_strict(did)
        upcoming_hearings = _list_upcoming_hearings_strict(did, now=now)
        recent_emails = _list_recent_eml_documents_strict(
            did, limit=MAX_BRIEFCASE_COURRIELS
        )
        open_tasks = open_tasks_by_dossier.get(did, [])
        prescription = dossier_model.derive_prescription(d_doc)
        prescriptions_by_dossier[did] = prescription
        protocols_by_dossier[did] = (instance_proto, ouverture_proto)
        hearings_by_dossier[did] = upcoming_hearings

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
            if not _can_replace_managed_pdf(
                sn_client,
                dir_id=dossier_dir_id,
                file_name=APERCU_FILENAME,
                protected_pdf_keys=protected_pdf_keys,
                removable_mark_ids=removable_mark_ids,
                mark_links=mark_links,
                dossier_log_id=did,
                counters=counters,
            ):
                pass
            elif not _has_time():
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
            protected_pdf_keys=protected_pdf_keys,
            removable_mark_ids=removable_mark_ids,
            mark_links=mark_links,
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
                    if not _can_replace_managed_pdf(
                        sn_client,
                        dir_id=courriels_dir_id,
                        file_name=old_fname,
                        protected_pdf_keys=protected_pdf_keys,
                        removable_mark_ids=removable_mark_ids,
                        mark_links=mark_links,
                        dossier_log_id=did,
                        counters=counters,
                    ):
                        continue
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
            if not _can_replace_managed_pdf(
                sn_client,
                dir_id=courriels_dir_id,
                file_name=target_fname,
                protected_pdf_keys=protected_pdf_keys,
                removable_mark_ids=removable_mark_ids,
                mark_links=mark_links,
                dossier_log_id=did,
                counters=counters,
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

    # ── Pass 4C & 4D: General notes & Firm Reports (/Document/Athéna/Général/)
    if _has_time():
        all_general_notes = note_model.list_notes_without_dossier_strict(
            include_analyse=False
        )
        general_notes = [
            n for n in all_general_notes if not _is_annotation_note(n, annotation_note_ids)
        ]
        general_doc_dir_id = _ensure_subfolder(
            sn_client, doc_athena_id, GENERAL_FOLDER, doc_athena_folders
        )
        general_subfolders = _folder_map(sn_client.list_directory(general_doc_dir_id))
        rapports_dir_id = _ensure_subfolder(
            sn_client, general_doc_dir_id, RAPPORTS_FOLDER, general_subfolders
        )
        prev_gen = brief_states.get(GENERAL_BRIEF_KEY) or {}
        gen_state_notes: dict[str, dict[str, str]] = (
            dict(prev_gen.get("notes"))
            if isinstance(prev_gen.get("notes"), dict)
            else {}
        )
        gen_state_rapports: dict[str, dict[str, str]] = (
            dict(prev_gen.get("rapports"))
            if isinstance(prev_gen.get("rapports"), dict)
            else {}
        )
        notes_dirty = _reconcile_notes_folder(
            sn_client,
            notes_dir_id=general_doc_dir_id,
            notes=general_notes,
            state_notes=gen_state_notes,
            file_number_label=GENERAL_FOLDER,
            dossier_log_id=GENERAL_BRIEF_KEY,
            counters=counters,
            has_time=_has_time,
            protected_pdf_keys=protected_pdf_keys,
            removable_mark_ids=removable_mark_ids,
            mark_links=mark_links,
        )
        rapports_dirty = False
        if _has_time():
            rapports_dirty = _reconcile_firm_reports(
                sn_client,
                rapports_dir_id=rapports_dir_id,
                state_rapports=gen_state_rapports,
                active_dossiers=active_dossiers,
                active_by_id=active_by_id,
                athena_tasks_by_id=athena_tasks_by_id,
                prescriptions_by_dossier=prescriptions_by_dossier,
                protocols_by_dossier=protocols_by_dossier,
                hearings_by_dossier=hearings_by_dossier,
                now=now,
                has_time=_has_time,
                protected_pdf_keys=protected_pdf_keys,
                removable_mark_ids=removable_mark_ids,
                mark_links=mark_links,
                counters=counters,
            )
        else:
            counters["remaining"] += 1

        if notes_dirty or rapports_dirty:
            new_gen_brief = {
                "dossier_id": "",
                "file_number": GENERAL_FOLDER,
                "notes": gen_state_notes,
                "rapports": gen_state_rapports,
                "updated_at": now,
            }
            db.collection(COLLECTION).document(
                f"{BRIEF_KEY_PREFIX}{GENERAL_BRIEF_KEY}"
            ).set(new_gen_brief)
            brief_states[GENERAL_BRIEF_KEY] = new_gen_brief
    else:
        counters["remaining"] += 1

    return counters
