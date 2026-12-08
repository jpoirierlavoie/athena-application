"""One-way SharePoint mirroring service (Athena -> 3 SharePoint Libraries Option A).

Mirrors Athena client dossiers (``Dossiers`` library: ``Actifs/{file_number}/...``
and ``Archives/{file_number}/...`` using bare ``file_number`` only, never dossier
titles), Admin/Trust receipts & completed reconciliation statements (``Cabinet``
library: ``Comptabilité/...``), and active FR/EN Word templates & models
(``Bibliothèque`` library: ``Gabarits/{FR|EN}/...`` and ``Modèles/{FR|EN}/...``)
across three dedicated read-only SharePoint document libraries via
``Sites.Selected``, while keeping Firestore + Firebase Storage as the sole
source of truth.

Collections
-----------
``onedrive_miroir``
    Top-level bookkeeping collection (Architecture Rule 7 exception: no user
    provenance stamps, no ``etag``, no DAV UID) mapping each mirrored Athena
    entity (keyed ``{kind}:{id}``) to its target ``drive_id`` / ``library``,
    SharePoint driveItem id, parent id, filename, content hash, generation,
    pending chunked upload checkpoint, or pending deletion flag. Also stores the
    singleton ``_curseur_sync`` incremental ``updated_at`` watermark and
    rolling orphan cursor.

Security & privacy boundaries
-----------------------------
* Strictly gated behind ``Config.MIROIR_ONEDRIVE_ACTIF`` and
  ``Config.miroir_onedrive_configured()`` (all three
  ``Config.MIROIR_SHAREPOINT_*_DRIVE_ID`` values non-empty).
* Identity-verification files uploaded on contacts (under
  ``users/*/parties/...``) and transient ``staging/...`` blobs are NEVER
  mirrored: every Storage read validates against an explicit allowlist of
  object path prefixes before any byte is fetched.
* Reconciliation bank statements are mirrored ONLY when
  ``status == "complétée"`` — draft reconciliations (``"brouillon"``) are
  never mirrored.
* Never logs filenames, dossier titles, client names, or dollar amounts.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from datetime import date, datetime, timezone
from functools import lru_cache
from typing import Any, Callable, Optional, Sequence
from urllib.parse import quote

from client.config import TASKS_LOCATION
from config import Config
from firebase_admin import storage
from google.cloud.firestore_v1 import FieldFilter
from google.cloud.firestore_v1.field_path import FieldPath
from models import db
from utils import graph_courrier
from utils.logging_setup import log_onedrive_mirror_event, sanitize_log_value
from utils.noms_fichiers import (
    zip_component as _zip_component,
    zip_entry_basename as _zip_entry_basename,
)
from utils.quickxorhash import QuickXorHash, quickxorhash_b64

logger = logging.getLogger(__name__)

MIROIR_COLLECTION = "onedrive_miroir"
CURSOR_DOC_ID = "_curseur_sync"

LIB_DOSSIERS = "dossiers"
LIB_BIBLIOTHEQUE = "bibliotheque"
LIB_CABINET = "cabinet"

DOSSIERS_ACTIFS_DIR = "Actifs"
DOSSIERS_ARCHIVES_DIR = "Archives"
CLOSED_DOSSIER_STATUSES = frozenset({"fermé", "archivé"})

COMPTABILITE_DIR = "Comptabilité"
GABARITS_DIR = "Gabarits"
MODELES_DIR = "Modèles"
MODELE_KIND = "modele"
TRUST_DIR = "Fidéicommis"
ADMIN_DIR = "Administration"
RECEIPTS_DIR = "Pièces justificatives"
STATEMENTS_DIR = "Relevés bancaires"

TEMPLATE_CATEGORY_DIRS: dict[str, str] = {
    "procédure": "Procédures",
    "correspondance": "Correspondance",
    "autre": "Autre",
}
TEMPLATE_LANG_DIRS: dict[str, str] = {
    "fr": "FR",
    "en": "EN",
}

CRON_BATCH_LIMIT = 400
ORPHAN_SWEEP_BATCH = 25
SYNC_TIME_BUDGET_SECONDS = 42.0
MAX_MIRROR_BYTES = 200 * 1024 * 1024  # 200 MiB safety ceiling
MAX_RELATIVE_PATH_CHARS = 180
_MAX_FOLDER_SEGMENT_CHARS = 60
_MAX_DOSSIER_ROOT_CHARS = 40
_MAX_FOLDER_DEPTH = 5
_MIN_FILENAME_BUDGET = 26
_MIN_SUBFOLDER_SLOT = 16
_BOOTSTRAP_PAGE_SIZE = 100

_WINDOWS_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)

_MIME_EXTENSIONS: dict[str, str] = {
    "application/pdf": ".pdf",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
}

_UUID_SHORT_LEN = 8
_EPOCH_UTC = datetime.min.replace(tzinfo=timezone.utc)
_SUPPORTED_ACTIONS = frozenset({
    "sync_document",
    "delete_document",
    "sync_folder",
    "sync_dossier_tree",
    "delete_folder",
    "delete_dossier",
    "sync_template",
    "delete_template",
    "sync_receipt",
    "delete_receipt",
    "sync_reconciliation",
})


def is_active() -> bool:
    """True when SharePoint mirroring is enabled and fully configured."""
    return bool(Config.MIROIR_ONEDRIVE_ACTIF and Config.miroir_onedrive_configured())


@lru_cache(maxsize=1)
def _tasks_client():
    from google.cloud import tasks_v2

    return tasks_v2.CloudTasksClient()


# ── Optional asynchronous Cloud Tasks dispatch (admin/on-demand endpoint) ─────


def enqueue_event(action: str, **payload: Any) -> bool:
    """Enqueue an asynchronous mirror task onto Cloud Tasks.

    Kept for on-demand administrative triggers; models rely on scheduled
    incremental catch-up plus :func:`mark_deleted` tombstones rather than
    firing per-write tasks.
    """
    if action not in _SUPPORTED_ACTIONS:
        logger.warning("miroir_onedrive: unsupported action %r ignored", action)
        return False
    if not is_active():
        return False

    body: dict[str, Any] = {
        "action": action,
        "emis_at": datetime.now(timezone.utc).isoformat(),
        **{k: v for k, v in payload.items() if v is not None},
    }
    try:
        from google.cloud import tasks_v2

        client = _tasks_client()
        project_id = Config.FIREBASE_PROJECT_ID or os.environ.get("FIREBASE_PROJECT_ID", "")
        if not project_id:
            raise RuntimeError("FIREBASE_PROJECT_ID missing")
        parent = client.queue_path(project_id, TASKS_LOCATION, Config.MIROIR_ONEDRIVE_QUEUE)
        client.create_task(
            request={
                "parent": parent,
                "task": {
                    "app_engine_http_request": {
                        "http_method": tasks_v2.HttpMethod.POST,
                        "relative_uri": "/taches/onedrive/event",
                        "app_engine_routing": {"service": "default"},
                        "headers": {"Content-Type": "application/json"},
                        "body": json.dumps(body, default=str).encode("utf-8"),
                    }
                },
            }
        )
        return True
    except Exception as exc:
        log_onedrive_mirror_event(
            "miroir_onedrive_dispatch_error",
            outcome="failure",
            action=action,
            error_type=type(exc).__name__,
        )
        logger.warning(
            "miroir_onedrive enqueue_event failed for action=%s: %s",
            action,
            type(exc).__name__,
        )
        return False


def mark_deleted(kind: str, *parts: str) -> bool:
    """Best-effort tombstoning in ``onedrive_miroir`` after hard deletion."""
    try:
        if not kind or not parts or not all(str(p) for p in parts):
            return False
        key = _item_key(kind, *(str(p) for p in parts))
        if key == CURSOR_DOC_ID:
            return False
        ref = db.collection(MIROIR_COLLECTION).document(key)
        snap = ref.get()
        if not snap.exists:
            return False
        ref.set(
            {
                "pending_delete": True,
                "has_pending_upload": False,
                "pending_upload": None,
                "updated_at": datetime.now(timezone.utc),
            },
            merge=True,
        )
        return True
    except Exception as exc:
        logger.warning(
            "miroir_onedrive mark_deleted failed (%s): %s",
            sanitize_log_value(str(kind)),
            type(exc).__name__,
        )
        return False


# ── Strict Storage Path Allowlist ────────────────────────────────────────────


def _is_allowed_storage_path(path: Any, kind: str) -> bool:
    """Strict allowlist validating GCS object paths before any read.

    Refuses identity uploads (``parties/``), ``staging/``, traversal segments,
    and mismatched prefixes so Loi 25 / Barreau purge guarantees stay single-store.
    """
    if not isinstance(path, str):
        return False
    cleaned = path.strip()
    if not cleaned or cleaned.startswith("/") or ".." in cleaned.split("/"):
        return False
    parts = cleaned.split("/")
    if len(parts) < 5 or parts[0] != "users" or not parts[1]:
        return False
    if "parties" in parts or "staging" in parts or "identite" in parts:
        return False

    if kind == "document":
        return len(parts) >= 6 and parts[2] == "dossiers" and parts[4] == "documents"
    if kind == "template":
        return len(parts) >= 5 and parts[2] == "templates"
    if kind == "admin_receipt":
        return len(parts) >= 5 and parts[2] == "administration" and parts[3] != "conciliations"
    if kind == "trust_receipt":
        return len(parts) >= 5 and parts[2] == "fideicommis" and parts[3] != "conciliations"
    if kind == "admin_statement":
        return len(parts) == 6 and parts[2] == "administration" and parts[3] == "conciliations"
    if kind == "trust_statement":
        return len(parts) == 6 and parts[2] == "fideicommis" and parts[3] == "conciliations"
    return False


# ── Pure naming, path-length & hash helpers ──────────────────────────────────


def _item_key(kind: str, *parts: str) -> str:
    return ":".join((kind, *(str(p) for p in parts)))


def _short_collision_token(entity_id: str) -> str:
    short = re.sub(r"[^a-zA-Z0-9_-]", "", entity_id)[:_UUID_SHORT_LEN]
    return short or "dup"


def _collision_suffix_for(entity_id: str) -> str:
    return f" ({_short_collision_token(entity_id)})"


def _split_name_ext(filename: str) -> tuple[str, str]:
    if "." in filename:
        stem_part, ext_part = filename.rsplit(".", 1)
        clean_ext = re.sub(r"[^a-zA-Z0-9]", "", ext_part)[:10]
        if clean_ext:
            return stem_part, f".{clean_ext}"
    return filename, ""


def _safe_od_segment(raw: str, fallback: str = "element") -> str:
    cleaned = _zip_component(raw).strip()
    cleaned = re.sub(r'[~"#%&*:<>?/\\{|}\x00-\x1f]', "_", cleaned)
    cleaned = cleaned.strip(" .")
    if cleaned.startswith("~$"):
        cleaned = "_" + cleaned[2:]
    if cleaned.upper() in _WINDOWS_RESERVED_NAMES:
        cleaned = f"{cleaned}_"
    return cleaned or fallback


def _safe_folder_segment(
    raw: str,
    fallback: str = "Dossier",
    *,
    max_chars: int = _MAX_FOLDER_SEGMENT_CHARS,
) -> str:
    cleaned = _safe_od_segment(raw, fallback)
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars].rstrip(" .") or fallback
    return cleaned


def _disambiguate_folder_segment(
    raw: str,
    entity_id: str,
    *,
    max_chars: int = _MAX_FOLDER_SEGMENT_CHARS,
    fallback: str = "Dossier",
) -> str:
    suffix = _collision_suffix_for(entity_id)
    base = _safe_od_segment(raw, fallback)
    if base.endswith(suffix) and len(base) <= max_chars:
        return base
    stem_budget = max(1, max_chars - len(suffix))
    trimmed = (
        base[:stem_budget].rstrip(" .")
        or base[:stem_budget]
        or fallback[:stem_budget]
        or "d"
    )
    return f"{trimmed}{suffix}"


def _folder_segment_budget(parent_dir_segments: Sequence[str], depth_idx: int) -> int:
    """Compute safe max folder segment length so 5 nested levels still fit in 180 chars."""
    parent_overhead = sum(len(s) + 1 for s in parent_dir_segments if s)
    hard_avail = MAX_RELATIVE_PATH_CHARS - parent_overhead - 1 - _MIN_FILENAME_BUDGET
    if hard_avail < 12:
        raise ValueError(
            "Profondeur de dossiers incompatible avec la limite SharePoint de 180 caractères."
        )
    remaining_levels = max(0, _MAX_FOLDER_DEPTH - depth_idx)
    raw_budget = hard_avail - remaining_levels * _MIN_SUBFOLDER_SLOT
    return min(_MAX_FOLDER_SEGMENT_CHARS, max(min(15, hard_avail), raw_budget))


def _clean_filename(
    raw_name: str,
    *,
    ext_fallback: str = "",
    default_stem: str = "fichier",
) -> str:
    name = (raw_name or "").strip()
    ext = ""
    if "." in name:
        stem_part, ext_part = name.rsplit(".", 1)
        clean_ext = re.sub(r"[^a-zA-Z0-9]", "", ext_part)[:10].lower()
        if clean_ext:
            ext = f".{clean_ext}"
            stem = _safe_od_segment(stem_part, default_stem)
        else:
            stem = _safe_od_segment(name, default_stem)
    else:
        stem = _safe_od_segment(name, default_stem)
    if not ext and ext_fallback:
        ext = ext_fallback if ext_fallback.startswith(".") else f".{ext_fallback}"
    return f"{stem[:140]}{ext}"


def _fit_relative_path(
    dir_segments: Sequence[str],
    filename: str,
    *,
    collision_suffix: str = "",
    max_rel_chars: int = MAX_RELATIVE_PATH_CHARS,
) -> str:
    """Return a clean filename whose SharePoint relative path stays ``<= max_rel_chars``.

    Trims only the stem from the right so any leading exhibit/date prefix
    (``<= 24`` chars), the *collision_suffix*, and the extension stay intact.
    """
    dirs = [s for s in dir_segments if s]
    dir_overhead = (sum(len(s) for s in dirs) + len(dirs)) if dirs else 0
    stem, dot_ext = _split_name_ext(filename)
    stem = _safe_od_segment(stem, "fichier")

    fixed_tail = f"{collision_suffix}{dot_ext}"
    avail_stem = max_rel_chars - dir_overhead - len(fixed_tail)
    if avail_stem < 1:
        raise ValueError("Chemin relatif SharePoint dépasse la limite de 180 caractères.")

    if len(stem) > avail_stem:
        trimmed = stem[:avail_stem].rstrip(" .")
        stem = trimmed or stem[:avail_stem] or "f"

    if stem.upper() in _WINDOWS_RESERVED_NAMES and not fixed_tail:
        if avail_stem > len(stem):
            stem = f"{stem}_"
        else:
            stem = f"{stem[:-1]}_" if len(stem) > 1 else "f_"

    return f"{stem}{fixed_tail}"


def _disambiguate_filename(
    filename: str,
    entity_id: str,
    *,
    dir_segments: Sequence[str] = (),
    max_rel_chars: int = MAX_RELATIVE_PATH_CHARS,
) -> str:
    suffix = _collision_suffix_for(entity_id)
    stem, dot_ext = _split_name_ext(filename)
    if stem.endswith(suffix):
        return filename
    return _fit_relative_path(
        dir_segments,
        f"{stem}{dot_ext}",
        collision_suffix=suffix,
        max_rel_chars=max_rel_chars,
    )


def _extension_from(path: str, content_type: str = "") -> str:
    if isinstance(path, str) and "." in path.rsplit("/", 1)[-1]:
        ext = "." + path.rsplit(".", 1)[-1].lower()
        if re.fullmatch(r"\.[a-z0-9]{1,10}", ext):
            return ext
    return _MIME_EXTENSIONS.get((content_type or "").split(";", 1)[0].strip().lower(), "")


def _utc_datetime(val: Any) -> datetime:
    if isinstance(val, datetime):
        return val.astimezone(timezone.utc) if val.tzinfo else val.replace(tzinfo=timezone.utc)
    return _EPOCH_UTC


def _utc_date(val: Any) -> Optional[date]:
    if isinstance(val, datetime):
        return (val.astimezone(timezone.utc) if val.tzinfo else val).date()
    if isinstance(val, date):
        return val
    return None


def _item_quickxorhash(item: Optional[dict[str, Any]]) -> str:
    if not isinstance(item, dict):
        return ""
    file_info = item.get("file")
    if not isinstance(file_info, dict):
        return ""
    hashes = file_info.get("hashes")
    if not isinstance(hashes, dict):
        return ""
    return str(hashes.get("quickXorHash") or "")


def _item_parent_id(item: Optional[dict[str, Any]]) -> str:
    if not isinstance(item, dict):
        return ""
    pref = item.get("parentReference")
    return str(pref.get("id") or "") if isinstance(pref, dict) else ""


def _same_generation(stored: Any, live: Any) -> bool:
    if stored is None or live is None:
        return True
    return str(stored) == str(live)


def _item_matches_bytes(
    item: Optional[dict[str, Any]],
    *,
    expected_size: int,
    expected_qxh: str,
) -> bool:
    if not isinstance(item, dict) or not isinstance(item.get("file"), dict):
        return False
    size = item.get("size")
    if not isinstance(size, int) or size != expected_size:
        return False
    od_qxh = _item_quickxorhash(item)
    if not od_qxh:
        return False
    return od_qxh == expected_qxh


def _same_effective_name(
    session: "_MirrorSession",
    parent_id: str,
    target_name: str,
    current_name: str,
    entity_id: str,
    *,
    drive_id: str,
    dir_segments: Sequence[str] = (),
    is_folder: bool = False,
    max_segment_chars: int = _MAX_FOLDER_SEGMENT_CHARS,
) -> bool:
    """True if *current_name* already satisfies *target_name* (or its blocked fallback)."""
    if current_name == target_name:
        return True
    if is_folder:
        fallback_name = _disambiguate_folder_segment(
            target_name, entity_id, max_chars=max_segment_chars
        )
    else:
        fallback_name = _disambiguate_filename(
            target_name, entity_id, dir_segments=dir_segments
        )
    if current_name == fallback_name:
        return session._get_child_by_path(parent_id, target_name, drive_id=drive_id) is not None
    return False


# ── Per-run SharePoint session cache & Graph wrappers ────────────────────────


class _MirrorSession:
    """In-memory per-invocation cache targeting the three SharePoint drives."""

    def __init__(self) -> None:
        dossiers_drive_id = (Config.MIROIR_SHAREPOINT_DOSSIERS_DRIVE_ID or "").strip()
        bibliotheque_drive_id = (Config.MIROIR_SHAREPOINT_BIBLIOTHEQUE_DRIVE_ID or "").strip()
        cabinet_drive_id = (Config.MIROIR_SHAREPOINT_CABINET_DRIVE_ID or "").strip()
        if not (dossiers_drive_id and bibliotheque_drive_id and cabinet_drive_id):
            raise ValueError("MIROIR_SHAREPOINT_*_DRIVE_ID manquant.")
        self.dossiers_drive_id: str = dossiers_drive_id
        self.bibliotheque_drive_id: str = bibliotheque_drive_id
        self.cabinet_drive_id: str = cabinet_drive_id
        self._drives_by_lib: dict[str, str] = {
            LIB_DOSSIERS: dossiers_drive_id,
            LIB_BIBLIOTHEQUE: bibliotheque_drive_id,
            LIB_CABINET: cabinet_drive_id,
        }
        self._known_drive_ids: frozenset[str] = frozenset(self._drives_by_lib.values())
        self._root_cache: dict[tuple[str, str], dict[str, Any]] = {}
        self._children_cache: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self._subfolder_cache: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._dossier_root_cache: dict[str, dict[str, Any]] = {}
        self._dossier_folder_cache: dict[tuple[str, str], dict[str, Any]] = {}
        self._dossier_folder_names: dict[tuple[str, str], str] = {}
        self._dossier_doc_cache: dict[str, Optional[dict[str, Any]]] = {}
        self._dossier_folders_map_cache: dict[str, dict[str, dict[str, Any]]] = {}
        self._sibling_docs_cache: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self._account_names: dict[tuple[str, str], str] = {}
        self._register_accounts_cache: dict[str, list[dict[str, Any]]] = {}
        self._account_dir_cache: dict[tuple[str, str, str], tuple[dict[str, Any], str]] = {}

    def drive_id_for(
        self, entity_type: str, record: Optional[dict[str, Any]] = None
    ) -> str:
        if record:
            stored = str(record.get("drive_id") or "").strip()
            if stored in self._known_drive_ids:
                return stored
        if entity_type in ("dossier", "folder", "document"):
            return self.dossiers_drive_id
        if entity_type == "template":
            return self.bibliotheque_drive_id
        if entity_type in ("receipt", "reconciliation", "statement", "account_dir"):
            return self.cabinet_drive_id
        raise ValueError(f"Type d'entité SharePoint inconnu: {entity_type}")

    def get_dossier(self, dossier_id: str) -> Optional[dict[str, Any]]:
        if dossier_id not in self._dossier_doc_cache:
            d_snap = db.collection("dossiers").document(dossier_id).get()
            self._dossier_doc_cache[dossier_id] = (
                {**(d_snap.to_dict() or {}), "id": d_snap.id} if d_snap.exists else None
            )
        return self._dossier_doc_cache[dossier_id]

    def get_dossier_folders(self, dossier_id: str) -> dict[str, dict[str, Any]]:
        if dossier_id not in self._dossier_folders_map_cache:
            self._dossier_folders_map_cache[dossier_id] = _load_dossier_folders(dossier_id)
        return self._dossier_folders_map_cache[dossier_id]

    def _base_prefix(self, drive_id: str) -> str:
        return graph_courrier.drive_base_path(drive_id=drive_id)

    def invalidate_children(self, parent_id: str, *, drive_id: str) -> None:
        if parent_id and drive_id:
            self._children_cache.pop((drive_id, parent_id), None)

    def _get_item_by_id(self, item_id: str, *, drive_id: str) -> Optional[dict[str, Any]]:
        if not item_id or not drive_id:
            return None
        encoded_item = quote(item_id, safe="")
        return graph_courrier.courrier_lire_element_onedrive(
            f"{self._base_prefix(drive_id)}/items/{encoded_item}",
            params={"$select": "id,name,size,folder,file,parentReference"},
        )

    def _get_child_by_path(
        self, parent_id: str, name: str, *, drive_id: str
    ) -> Optional[dict[str, Any]]:
        encoded_parent = quote(parent_id, safe="")
        encoded_name = quote(name, safe="")
        return graph_courrier.courrier_lire_element_onedrive(
            f"{self._base_prefix(drive_id)}/items/{encoded_parent}:/{encoded_name}",
            params={"$select": "id,name,size,folder,file,parentReference"},
        )

    def list_children(
        self, parent_id: str, *, drive_id: str, refresh: bool = False
    ) -> list[dict[str, Any]]:
        cache_key = (drive_id, parent_id)
        if refresh or cache_key not in self._children_cache:
            self._children_cache[cache_key] = graph_courrier.courrier_lister_enfants_onedrive(
                parent_id,
                drive_id=drive_id,
                select="id,name,size,folder,file,parentReference",
            )
        return self._children_cache[cache_key]

    def ensure_path_root(self, rel_path: str, *, drive_id: str) -> dict[str, Any]:
        """Resolve (or create segment-by-segment) a root-relative SharePoint folder."""
        cleaned = rel_path.strip().strip("/")
        cache_key = (drive_id, cleaned)
        if cache_key in self._root_cache:
            return self._root_cache[cache_key]

        base_prefix = self._base_prefix(drive_id)
        encoded_rel = quote(cleaned, safe="/")
        existing = graph_courrier.courrier_lire_element_onedrive(
            f"{base_prefix}/root:/{encoded_rel}",
            params={"$select": "id,name,folder"},
        )
        if existing is not None and isinstance(existing.get("folder"), dict):
            self._root_cache[cache_key] = existing
            return existing

        root_drive = graph_courrier.courrier_lire_element_onedrive(
            f"{base_prefix}/root",
            params={"$select": "id,name,folder"},
        )
        if not root_drive or not root_drive.get("id"):
            raise graph_courrier.CourrierGraphError("Racine SharePoint introuvable.")

        current = root_drive
        accum: list[str] = []
        for seg in [s for s in cleaned.split("/") if s]:
            accum.append(seg)
            sub_key = (drive_id, "/".join(accum))
            if sub_key in self._root_cache:
                current = self._root_cache[sub_key]
            else:
                current = self.ensure_child_folder(str(current["id"]), seg, drive_id=drive_id)
                self._root_cache[sub_key] = current
        return current

    def ensure_child_folder(self, parent_id: str, name: str, *, drive_id: str) -> dict[str, Any]:
        clean = _safe_folder_segment(name, "Dossier")
        cache_key = (drive_id, parent_id, clean)
        if cache_key in self._subfolder_cache:
            return self._subfolder_cache[cache_key]

        item, _created = graph_courrier.courrier_creer_dossier_onedrive(
            parent_id, clean, drive_id=drive_id
        )
        self._subfolder_cache[cache_key] = item
        self.invalidate_children(parent_id, drive_id=drive_id)
        return item

    def ensure_folder_segments(
        self, base_item: dict[str, Any], segments: list[str], *, drive_id: str
    ) -> dict[str, Any]:
        current = base_item
        for seg in segments:
            current = self.ensure_child_folder(str(current["id"]), seg, drive_id=drive_id)
        return current

    def ensure_library_subpath(
        self, library: str, segments: list[str]
    ) -> tuple[dict[str, Any], list[str]]:
        drive_id = self._drives_by_lib[library]
        clean_segs = [_safe_folder_segment(s, "Sous-dossier") for s in segments if s]
        if not clean_segs:
            root_drive = graph_courrier.courrier_lire_element_onedrive(
                f"{self._base_prefix(drive_id)}/root",
                params={"$select": "id,name,folder"},
            )
            if not root_drive or not root_drive.get("id"):
                raise graph_courrier.CourrierGraphError("Racine SharePoint introuvable.")
            return root_drive, []
        first = self.ensure_path_root(clean_segs[0], drive_id=drive_id)
        target = self.ensure_folder_segments(first, clean_segs[1:], drive_id=drive_id)
        return target, clean_segs

    def dossier_status_bucket(self, dossier: dict[str, Any]) -> str:
        status = str(dossier.get("status") or "").strip().lower()
        return DOSSIERS_ARCHIVES_DIR if status in CLOSED_DOSSIER_STATUSES else DOSSIERS_ACTIFS_DIR

    def ensure_dossier_root_with_outcome(self, dossier: dict[str, Any]) -> tuple[dict[str, Any], str]:
        """Ensure ``{Actifs|Archives}/{file_number}`` inside the ``Dossiers`` library.

        Moves or renames the existing folder via ``PATCH`` whenever the dossier
        transitions between active and closed/archived status or changes ``file_number``.
        Returns ``(drive_item, outcome)`` where *outcome* is ``created``, ``updated``,
        or ``unchanged``.
        """
        dossier_id = str(dossier.get("id") or "")
        file_number = str(dossier.get("file_number") or "").strip()
        if not dossier_id or not file_number:
            raise ValueError("Dossier sans identifiant ou numéro.")

        drive_id = self.dossiers_drive_id
        bucket_dir = self.dossier_status_bucket(dossier)
        clean_desired = _safe_folder_segment(
            file_number, dossier_id[:8], max_chars=_MAX_DOSSIER_ROOT_CHARS
        )
        cached = self._dossier_root_cache.get(dossier_id)
        if cached is not None:
            cached_parent = _item_parent_id(cached)
            expected_bucket = self.ensure_path_root(bucket_dir, drive_id=drive_id)
            if cached_parent == str(expected_bucket["id"]) and cached.get("name") == clean_desired:
                return cached, "unchanged"

        bucket_folder = self.ensure_path_root(bucket_dir, drive_id=drive_id)
        target_parent_id = str(bucket_folder["id"])

        book_key = _item_key("dossier", dossier_id)
        book = _get_mirror_record(book_key)
        if (
            book
            and book.get("onedrive_item_id")
            and not book.get("pending_delete")
            and (not book.get("drive_id") or book.get("drive_id") == drive_id)
        ):
            od_item = self._get_item_by_id(str(book["onedrive_item_id"]), drive_id=drive_id)
            if od_item is not None and isinstance(od_item.get("folder"), dict):
                cur_parent = _item_parent_id(od_item)
                cur_name = str(od_item.get("name") or "")
                outcome = "unchanged"
                if cur_parent != target_parent_id or cur_name != clean_desired:
                    moved = _move_or_rename_item(
                        self,
                        drive_id=drive_id,
                        item_id=str(od_item["id"]),
                        target_parent_id=target_parent_id,
                        target_name=clean_desired,
                        fallback_disambig_id=dossier_id,
                        is_folder=True,
                        max_segment_chars=_MAX_DOSSIER_ROOT_CHARS,
                    )
                    if moved is not None and moved.get("id"):
                        od_item = moved
                        self.invalidate_children(cur_parent, drive_id=drive_id)
                        self.invalidate_children(target_parent_id, drive_id=drive_id)
                        outcome = "updated"
                if (
                    outcome != "unchanged"
                    or book.get("drive_id") != drive_id
                    or book.get("library") != LIB_DOSSIERS
                    or book.get("file_number") != file_number
                    or book.get("status_bucket") != bucket_dir
                    or book.get("parent_id") != (_item_parent_id(od_item) or target_parent_id)
                    or book.get("name") != str(od_item.get("name") or clean_desired)
                ):
                    _save_mirror_record(
                        book_key,
                        entity_type="dossier",
                        entity_id=dossier_id,
                        drive_id=drive_id,
                        library=LIB_DOSSIERS,
                        file_number=file_number,
                        status_bucket=bucket_dir,
                        onedrive_item_id=str(od_item["id"]),
                        parent_id=_item_parent_id(od_item) or target_parent_id,
                        name=str(od_item.get("name") or clean_desired),
                        pending_delete=False,
                    )
                self._dossier_root_cache[dossier_id] = od_item
                return od_item, outcome

        od_item, created_flag = graph_courrier.courrier_creer_dossier_onedrive(
            target_parent_id, clean_desired, drive_id=drive_id
        )
        self.invalidate_children(target_parent_id, drive_id=drive_id)
        _save_mirror_record(
            book_key,
            entity_type="dossier",
            entity_id=dossier_id,
            drive_id=drive_id,
            library=LIB_DOSSIERS,
            file_number=file_number,
            status_bucket=bucket_dir,
            onedrive_item_id=str(od_item["id"]),
            parent_id=target_parent_id,
            name=str(od_item.get("name") or clean_desired),
            pending_delete=False,
        )
        self._dossier_root_cache[dossier_id] = od_item
        return od_item, ("created" if created_flag else "updated")

    def ensure_dossier_root(self, dossier: dict[str, Any]) -> dict[str, Any]:
        """Ensure ``{Actifs|Archives}/{file_number}`` exists and return it."""
        od_item, _outcome = self.ensure_dossier_root_with_outcome(dossier)
        return od_item

    def _list_register_accounts(self, register: str) -> list[dict[str, Any]]:
        if register not in self._register_accounts_cache:
            col = "trust_accounts" if register == "trust" else "admin_accounts"
            rows = []
            for snap in db.collection(col).stream():
                data = snap.to_dict() or {}
                rows.append({**data, "id": str(data.get("id") or snap.id)})
            self._register_accounts_cache[register] = rows
        return self._register_accounts_cache[register]

    def account_name(self, register: str, account_id: str) -> str:
        key = (register, account_id)
        if key in self._account_names:
            return self._account_names[key]
        accounts = self._list_register_accounts(register)
        by_id = {a["id"]: a for a in accounts}
        raw_name = str((by_id.get(account_id) or {}).get("name") or account_id)
        base = _safe_folder_segment(raw_name, account_id or "Compte")
        if not account_id:
            self._account_names[key] = base
            return base
        colliding = [
            a
            for a in accounts
            if _safe_folder_segment(str(a.get("name") or a["id"]), a["id"] or "Compte").casefold()
            == base.casefold()
        ]
        if len(colliding) > 1:
            colliding.sort(key=lambda a: (_utc_datetime(a.get("created_at")), str(a.get("id") or "")))
            for idx, acct in enumerate(colliding):
                if acct["id"] == account_id and idx > 0:
                    base = _disambiguate_folder_segment(raw_name, account_id, fallback="Compte")
                    break
        self._account_names[key] = base
        return base

    def ensure_account_subpath(
        self,
        register: str,
        kind_dir: str,
        account_id: str,
        leaf_dir: str,
    ) -> tuple[dict[str, Any], list[str]]:
        drive_id = self.cabinet_drive_id
        reg_dir = ADMIN_DIR if register == "admin" else TRUST_DIR
        kind_parent, prefix_segs = self.ensure_library_subpath(
            LIB_CABINET, [COMPTABILITE_DIR, reg_dir, kind_dir]
        )
        parent_id = str(kind_parent["id"])
        desired_name = self.account_name(register, account_id)
        acct_cache_key = (register, kind_dir, account_id)
        acct_item: Optional[dict[str, Any]] = None

        cached_pair = self._account_dir_cache.get(acct_cache_key)
        if cached_pair is not None:
            cached_item, _cached_name = cached_pair
            if (
                _item_parent_id(cached_item) == parent_id
                and _same_effective_name(
                    self,
                    parent_id,
                    desired_name,
                    str(cached_item.get("name") or ""),
                    account_id or "Compte",
                    drive_id=drive_id,
                    is_folder=True,
                )
            ):
                acct_item = cached_item

        if acct_item is None:
            acct_key = _item_key("account_dir", register, kind_dir, account_id or "default")
            rec = _get_mirror_record(acct_key)
            if (
                rec
                and rec.get("onedrive_item_id")
                and not rec.get("pending_delete")
                and (not rec.get("drive_id") or rec.get("drive_id") == drive_id)
            ):
                od_id = str(rec["onedrive_item_id"])
                if not _item_owned_by_other_mirror(
                    od_id, current_key=acct_key, entity_type="account_dir", drive_id=drive_id
                ):
                    existing_od = self._get_item_by_id(od_id, drive_id=drive_id)
                    if existing_od is not None and isinstance(existing_od.get("folder"), dict):
                        cur_parent = _item_parent_id(existing_od)
                        cur_name = str(existing_od.get("name") or "")
                        moved_flag = False
                        if cur_parent != parent_id or not _same_effective_name(
                            self,
                            parent_id,
                            desired_name,
                            cur_name,
                            account_id or "Compte",
                            drive_id=drive_id,
                            is_folder=True,
                        ):
                            updated = _move_or_rename_item(
                                self,
                                drive_id=drive_id,
                                item_id=od_id,
                                target_parent_id=parent_id,
                                target_name=desired_name,
                                fallback_disambig_id=account_id or "Compte",
                                is_folder=True,
                            )
                            if updated is not None and updated.get("id"):
                                existing_od = updated
                                self.invalidate_children(parent_id, drive_id=drive_id)
                                self.invalidate_children(cur_parent, drive_id=drive_id)
                                moved_flag = True
                        acct_item = existing_od
                        actual_name = str(acct_item.get("name") or desired_name)
                        if (
                            moved_flag
                            or rec.get("drive_id") != drive_id
                            or rec.get("library") != LIB_CABINET
                            or rec.get("parent_id") != (_item_parent_id(acct_item) or parent_id)
                            or rec.get("name") != actual_name
                        ):
                            _save_mirror_record(
                                acct_key,
                                entity_type="account_dir",
                                entity_id=account_id,
                                register=register,
                                kind_dir=kind_dir,
                                drive_id=drive_id,
                                library=LIB_CABINET,
                                onedrive_item_id=str(acct_item["id"]),
                                parent_id=_item_parent_id(acct_item) or parent_id,
                                name=actual_name,
                                pending_delete=False,
                            )

            if acct_item is None:
                acct_item, created_flag = graph_courrier.courrier_creer_dossier_onedrive(
                    parent_id, desired_name, drive_id=drive_id
                )
                if not created_flag and _item_owned_by_other_mirror(
                    str(acct_item["id"]),
                    current_key=acct_key,
                    entity_type="account_dir",
                    drive_id=drive_id,
                ):
                    alt_name = _disambiguate_folder_segment(
                        desired_name, account_id or "Compte", fallback="Compte"
                    )
                    acct_item, _ = graph_courrier.courrier_creer_dossier_onedrive(
                        parent_id, alt_name, drive_id=drive_id
                    )
                self.invalidate_children(parent_id, drive_id=drive_id)
                _save_mirror_record(
                    acct_key,
                    entity_type="account_dir",
                    entity_id=account_id,
                    register=register,
                    kind_dir=kind_dir,
                    drive_id=drive_id,
                    library=LIB_CABINET,
                    onedrive_item_id=str(acct_item["id"]),
                    parent_id=parent_id,
                    name=str(acct_item.get("name") or desired_name),
                    pending_delete=False,
                )
            self._account_dir_cache[acct_cache_key] = (
                acct_item,
                str(acct_item.get("name") or desired_name),
            )

        acct_seg = str(acct_item.get("name") or desired_name)
        clean_leaf = _safe_folder_segment(leaf_dir, "Sous-dossier")
        leaf_item = self.ensure_child_folder(str(acct_item["id"]), clean_leaf, drive_id=drive_id)
        return leaf_item, [*prefix_segs, acct_seg, str(leaf_item.get("name") or clean_leaf)]

    def list_sibling_documents(
        self, dossier_id: str, folder_id: Optional[str]
    ) -> list[dict[str, Any]]:
        fid_key = str(folder_id or "")
        cache_key = (dossier_id, fid_key)
        if cache_key in self._sibling_docs_cache:
            return self._sibling_docs_cache[cache_key]

        rows: list[dict[str, Any]] = []
        if fid_key:
            snaps = (
                db.collection("documents")
                .where(filter=FieldFilter("folder_id", "==", fid_key))
                .stream()
            )
            for snap in snaps:
                data = snap.to_dict() or {}
                if str(data.get("dossier_id") or "") == dossier_id:
                    rows.append({**data, "id": str(data.get("id") or snap.id)})
        else:
            snaps = (
                db.collection("documents")
                .where(filter=FieldFilter("dossier_id", "==", dossier_id))
                .stream()
            )
            for snap in snaps:
                data = snap.to_dict() or {}
                if not (data.get("folder_id") or ""):
                    rows.append({**data, "id": str(data.get("id") or snap.id)})
        self._sibling_docs_cache[cache_key] = rows
        return rows


# ── Bookkeeping persistence (``onedrive_miroir``) ─────────────────────────────


def _get_mirror_record(key: str) -> Optional[dict[str, Any]]:
    snap = db.collection(MIROIR_COLLECTION).document(key).get()
    return {**(snap.to_dict() or {}), "id": snap.id} if snap.exists else None


def _save_mirror_record(key: str, **fields: Any) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    payload = {
        "key": key,
        "updated_at": now,
        **fields,
    }
    db.collection(MIROIR_COLLECTION).document(key).set(payload, merge=True)
    return payload


def _delete_mirror_record(key: str) -> None:
    db.collection(MIROIR_COLLECTION).document(key).delete()


def _item_owned_by_other_mirror(
    item_id: str,
    *,
    current_key: str,
    entity_type: str,
    drive_id: str = "",
) -> bool:
    if not item_id:
        return False
    snaps = (
        db.collection(MIROIR_COLLECTION)
        .where(filter=FieldFilter("onedrive_item_id", "==", item_id))
        .stream()
    )
    for snap in snaps:
        if snap.id in (current_key, CURSOR_DOC_ID):
            continue
        data = snap.to_dict() or {}
        if (
            data.get("entity_type") == entity_type
            and not data.get("pending_delete")
            and (not drive_id or not data.get("drive_id") or data.get("drive_id") == drive_id)
        ):
            return True
    return False


# ── Storage download, ranged streaming & Graph upload helpers ────────────────


def _open_verified_blob(storage_path: str, *, kind: str) -> tuple[Any, int, Any]:
    if not _is_allowed_storage_path(storage_path, kind):
        raise PermissionError("Storage path excluded by SharePoint mirror allowlist.")
    blob = storage.bucket().blob(storage_path)
    blob.reload()
    size = int(blob.size) if blob.size is not None else 0
    if size > MAX_MIRROR_BYTES:
        raise ValueError("File exceeds mirror size limit.")
    return blob, size, blob.generation


def _download_blob_bytes(blob: Any, *, generation: Any = None) -> bytes:
    if generation is not None:
        return blob.download_as_bytes(if_generation_match=generation)
    return blob.download_as_bytes()


def _download_blob_range(
    blob: Any,
    *,
    start: int,
    end: int,
    generation: Any = None,
) -> bytes:
    kwargs: dict[str, Any] = {"start": start, "end": end}
    if generation is not None:
        kwargs["if_generation_match"] = generation
    return blob.download_as_bytes(**kwargs)


def _compute_blob_qxh_streamed(blob: Any, size: int, *, generation: Any = None) -> str:
    """Compute ``QuickXorHash`` in 3.2 MiB byte-range slices without buffering whole blob."""
    if size <= 0:
        return quickxorhash_b64(b"")
    hasher = QuickXorHash()
    chunk_size = graph_courrier.ONEDRIVE_UPLOAD_CHUNK_BYTES
    for start in range(0, size, chunk_size):
        end = min(start + chunk_size, size) - 1
        chunk = _download_blob_range(blob, start=start, end=end, generation=generation)
        hasher.update(chunk)
    return hasher.b64digest()


def _clear_pending_upload(record: Optional[dict[str, Any]], mirror_key: str) -> None:
    if record and record.get("has_pending_upload"):
        _save_mirror_record(
            mirror_key,
            has_pending_upload=False,
            pending_upload=None,
        )


def _stream_upload_chunks(
    *,
    blob: Any,
    size: int,
    generation: Any,
    storage_path: str,
    upload_url: str,
    start_offset: int,
    session_name: str,
    parent_id: str,
    drive_id: str,
    conflict_behavior: str,
    mirror_key: str,
    record_meta: dict[str, Any],
    deadline: Optional[float] = None,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[Optional[dict[str, Any]], str, str]:
    """Upload GCS byte ranges into a Graph session URL with budget checkpointing."""
    chunk_size = graph_courrier.ONEDRIVE_UPLOAD_CHUNK_BYTES
    hasher = QuickXorHash() if start_offset == 0 else None
    offset = start_offset
    completed: Optional[dict[str, Any]] = None

    while offset < size:
        if deadline is not None and clock() >= deadline and offset > 0:
            _save_mirror_record(
                mirror_key,
                **record_meta,
                storage_path=storage_path,
                storage_generation=generation,
                has_pending_upload=True,
                pending_upload={
                    "upload_url": upload_url,
                    "next_offset": offset,
                    "size": size,
                    "storage_path": storage_path,
                    "storage_generation": generation,
                    "parent_id": parent_id,
                    "drive_id": drive_id,
                    "target_name": session_name,
                    "conflict_behavior": conflict_behavior,
                },
            )
            return None, "partial", ""

        end = min(offset + chunk_size, size) - 1
        chunk = _download_blob_range(blob, start=offset, end=end, generation=generation)
        if not chunk:
            raise graph_courrier.CourrierGraphError(
                "Tranche GCS vide pendant le téléversement."
            )
        if hasher is not None:
            hasher.update(chunk)
        res = graph_courrier.courrier_televerser_tranche_onedrive(
            upload_url, chunk, start=offset, total=size
        )
        offset += len(chunk)
        if res is not None:
            completed = res

    if completed is None or not completed.get("id"):
        raise graph_courrier.CourrierGraphError(
            "La session de téléversement SharePoint s'est terminée sans confirmation."
        )
    qxh = _item_quickxorhash(completed) or (hasher.b64digest() if hasher is not None else "")
    return completed, "uploaded", qxh


def _sync_small_blob(
    session: _MirrorSession,
    *,
    drive_id: str,
    blob: Any,
    size: int,
    generation: Any,
    storage_path: str,
    mirror_key: str,
    entity_type: str,
    entity_id: str,
    parent_id: str,
    target_name: str,
    dir_segments: Sequence[str],
    existing_item: Optional[dict[str, Any]],
) -> tuple[Optional[dict[str, Any]], str, str, Optional[str]]:
    data = _download_blob_bytes(blob, generation=generation)
    qxh = quickxorhash_b64(data)
    sha256_hex = hashlib.sha256(data).hexdigest()

    if existing_item is not None and existing_item.get("id"):
        od_id = str(existing_item["id"])
        od_parent = _item_parent_id(existing_item)
        od_name = str(existing_item.get("name") or "")
        if _item_matches_bytes(existing_item, expected_size=len(data), expected_qxh=qxh):
            if od_parent == parent_id and _same_effective_name(
                session,
                parent_id,
                target_name,
                od_name,
                entity_id,
                drive_id=drive_id,
                dir_segments=dir_segments,
            ):
                return existing_item, "unchanged", qxh, sha256_hex
            moved = _move_or_rename_item(
                session,
                drive_id=drive_id,
                item_id=od_id,
                target_parent_id=parent_id,
                target_name=target_name,
                fallback_disambig_id=entity_id,
                dir_segments=dir_segments,
            )
            if moved is not None:
                return moved, "updated", _item_quickxorhash(moved) or qxh, sha256_hex
        else:
            if od_parent == parent_id and _same_effective_name(
                session,
                parent_id,
                target_name,
                od_name,
                entity_id,
                drive_id=drive_id,
                dir_segments=dir_segments,
            ):
                replace_name = od_name or target_name
                replaced = graph_courrier.courrier_deposer_petit_fichier_onedrive(
                    parent_id,
                    replace_name,
                    data,
                    drive_id=drive_id,
                    conflict_behavior="replace",
                )
                if replaced is not None and replaced.get("id"):
                    return replaced, "replaced", _item_quickxorhash(replaced) or qxh, sha256_hex
            graph_courrier.courrier_supprimer_element_onedrive(
                od_id, drive_id=drive_id
            )

    existing_at_target = session._get_child_by_path(parent_id, target_name, drive_id=drive_id)
    if existing_at_target is not None:
        occ_id = str(existing_at_target.get("id") or "")
        if (
            occ_id
            and _item_matches_bytes(existing_at_target, expected_size=len(data), expected_qxh=qxh)
            and not _item_owned_by_other_mirror(
                occ_id, current_key=mirror_key, entity_type=entity_type, drive_id=drive_id
            )
        ):
            return existing_at_target, "deduplicated", qxh, sha256_hex
        candidate_name = _disambiguate_filename(
            target_name, entity_id, dir_segments=dir_segments
        )
        created = graph_courrier.courrier_deposer_petit_fichier_onedrive(
            parent_id,
            candidate_name,
            data,
            drive_id=drive_id,
            conflict_behavior="fail",
        )
        if created is None:
            created = graph_courrier.courrier_deposer_petit_fichier_onedrive(
                parent_id,
                candidate_name,
                data,
                drive_id=drive_id,
                conflict_behavior="rename",
            )
        if not created or not created.get("id"):
            raise graph_courrier.CourrierGraphError("Échec du dépôt SharePoint (conflit).")
        return created, "uploaded", _item_quickxorhash(created) or qxh, sha256_hex

    created = graph_courrier.courrier_deposer_petit_fichier_onedrive(
        parent_id,
        target_name,
        data,
        drive_id=drive_id,
        conflict_behavior="fail",
    )
    if created is not None and created.get("id"):
        return created, "uploaded", _item_quickxorhash(created) or qxh, sha256_hex

    occupant = session._get_child_by_path(parent_id, target_name, drive_id=drive_id)
    if (
        occupant is not None
        and occupant.get("id")
        and _item_matches_bytes(occupant, expected_size=len(data), expected_qxh=qxh)
        and not _item_owned_by_other_mirror(
            str(occupant["id"]),
            current_key=mirror_key,
            entity_type=entity_type,
            drive_id=drive_id,
        )
    ):
        return occupant, "deduplicated", qxh, sha256_hex

    candidate_name = _disambiguate_filename(
        target_name, entity_id, dir_segments=dir_segments
    )
    created = graph_courrier.courrier_deposer_petit_fichier_onedrive(
        parent_id,
        candidate_name,
        data,
        drive_id=drive_id,
        conflict_behavior="rename",
    )
    if not created or not created.get("id"):
        raise graph_courrier.CourrierGraphError("Échec du dépôt SharePoint après conflit.")
    return created, "uploaded", _item_quickxorhash(created) or qxh, sha256_hex


def _can_resume_pending(
    pu: Any,
    *,
    storage_path: str,
    generation: Any,
    size: int,
    parent_id: str,
    drive_id: str,
    target_name: str,
    entity_id: str,
    dir_segments: Sequence[str],
) -> bool:
    if not isinstance(pu, dict) or not pu.get("upload_url"):
        return False
    if pu.get("drive_id") != drive_id:
        return False
    if pu.get("storage_path") != storage_path:
        return False
    if not _same_generation(pu.get("storage_generation"), generation):
        return False
    if pu.get("size") != size or pu.get("parent_id") != parent_id:
        return False
    alt_name = _disambiguate_filename(target_name, entity_id, dir_segments=dir_segments)
    if pu.get("target_name") not in (target_name, alt_name):
        return False
    try:
        nxt = int(pu.get("next_offset") or 0)
    except (TypeError, ValueError):
        return False
    return 0 < nxt < size


def _sync_large_blob(
    session: _MirrorSession,
    *,
    drive_id: str,
    blob: Any,
    size: int,
    generation: Any,
    storage_path: str,
    mirror_key: str,
    entity_type: str,
    entity_id: str,
    parent_id: str,
    target_name: str,
    dir_segments: Sequence[str],
    existing_item: Optional[dict[str, Any]],
    record: Optional[dict[str, Any]],
    record_meta: dict[str, Any],
    deadline: Optional[float] = None,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[Optional[dict[str, Any]], str, str, Optional[str]]:
    # 1) Resume in-progress chunked upload if metadata matches
    if record and record.get("has_pending_upload"):
        pu = record.get("pending_upload")
        if _can_resume_pending(
            pu,
            storage_path=storage_path,
            generation=generation,
            size=size,
            parent_id=parent_id,
            drive_id=drive_id,
            target_name=target_name,
            entity_id=entity_id,
            dir_segments=dir_segments,
        ):
            try:
                upload_url = str(pu["upload_url"])
                remote_offset = graph_courrier.courrier_etat_session_onedrive(upload_url)
                if remote_offset is None or remote_offset <= 0 or remote_offset >= size:
                    _clear_pending_upload(record, mirror_key)
                else:
                    item, outcome, qxh = _stream_upload_chunks(
                        blob=blob,
                        size=size,
                        generation=generation,
                        storage_path=storage_path,
                        upload_url=upload_url,
                        start_offset=remote_offset,
                        session_name=str(pu["target_name"]),
                        parent_id=parent_id,
                        drive_id=drive_id,
                        conflict_behavior=str(pu.get("conflict_behavior") or "fail"),
                        mirror_key=mirror_key,
                        record_meta=record_meta,
                        deadline=deadline,
                        clock=clock,
                    )
                    return item, outcome, qxh, None
            except graph_courrier.CourrierGraphError as exc:
                if exc.status_code not in (404, 410, 416):
                    raise
                _clear_pending_upload(record, mirror_key)
        else:
            _clear_pending_upload(record, mirror_key)

    if deadline is not None and clock() >= deadline:
        return None, "deferred", "", None

    # 2) Existing item at old or matching location when content/generation changed
    replace_name: Optional[str] = None
    if existing_item is not None and existing_item.get("id"):
        od_id = str(existing_item["id"])
        od_parent = _item_parent_id(existing_item)
        od_name = str(existing_item.get("name") or "")
        qxh_streamed = _compute_blob_qxh_streamed(blob, size, generation=generation)
        if _item_matches_bytes(existing_item, expected_size=size, expected_qxh=qxh_streamed):
            if od_parent == parent_id and _same_effective_name(
                session,
                parent_id,
                target_name,
                od_name,
                entity_id,
                drive_id=drive_id,
                dir_segments=dir_segments,
            ):
                return existing_item, "unchanged", qxh_streamed, None
            moved = _move_or_rename_item(
                session,
                drive_id=drive_id,
                item_id=od_id,
                target_parent_id=parent_id,
                target_name=target_name,
                fallback_disambig_id=entity_id,
                dir_segments=dir_segments,
            )
            if moved is not None:
                return moved, "updated", _item_quickxorhash(moved) or qxh_streamed, None
        else:
            if od_parent == parent_id and _same_effective_name(
                session,
                parent_id,
                target_name,
                od_name,
                entity_id,
                drive_id=drive_id,
                dir_segments=dir_segments,
            ):
                replace_name = od_name or target_name
            else:
                graph_courrier.courrier_supprimer_element_onedrive(
                    od_id, drive_id=drive_id
                )

    session_name = replace_name or target_name
    conflict_behavior = "replace" if replace_name else "fail"

    if not replace_name:
        occupant = session._get_child_by_path(parent_id, target_name, drive_id=drive_id)
        if occupant is not None:
            occ_id = str(occupant.get("id") or "")
            qxh_streamed = _compute_blob_qxh_streamed(blob, size, generation=generation)
            if (
                occ_id
                and _item_matches_bytes(
                    occupant, expected_size=size, expected_qxh=qxh_streamed
                )
                and not _item_owned_by_other_mirror(
                    occ_id, current_key=mirror_key, entity_type=entity_type, drive_id=drive_id
                )
            ):
                return occupant, "deduplicated", qxh_streamed, None
            session_name = _disambiguate_filename(
                target_name, entity_id, dir_segments=dir_segments
            )

    if deadline is not None and clock() >= deadline:
        return None, "deferred", "", None

    upload_url = graph_courrier.courrier_ouvrir_session_onedrive(
        parent_id,
        session_name,
        drive_id=drive_id,
        conflict_behavior=conflict_behavior,
    )
    if upload_url is not None:
        try:
            item, outcome, qxh = _stream_upload_chunks(
                blob=blob,
                size=size,
                generation=generation,
                storage_path=storage_path,
                upload_url=upload_url,
                start_offset=0,
                session_name=session_name,
                parent_id=parent_id,
                drive_id=drive_id,
                conflict_behavior=conflict_behavior,
                mirror_key=mirror_key,
                record_meta=record_meta,
                deadline=deadline,
                clock=clock,
            )
            if outcome == "uploaded" and replace_name:
                outcome = "replaced"
            return item, outcome, qxh, None
        except graph_courrier.CourrierGraphError as exc:
            if not (
                conflict_behavior == "fail"
                and (exc.status_code == 409 or exc.reason == "conflict")
            ):
                raise

    # 409 conflict on session open or final chunk: check occupant fail-closed, else disambiguate
    occupant = session._get_child_by_path(parent_id, target_name, drive_id=drive_id)
    qxh_streamed = _compute_blob_qxh_streamed(blob, size, generation=generation)
    if (
        occupant is not None
        and occupant.get("id")
        and _item_matches_bytes(occupant, expected_size=size, expected_qxh=qxh_streamed)
        and not _item_owned_by_other_mirror(
            str(occupant["id"]),
            current_key=mirror_key,
            entity_type=entity_type,
            drive_id=drive_id,
        )
    ):
        return occupant, "deduplicated", qxh_streamed, None

    candidate_name = _disambiguate_filename(
        target_name, entity_id, dir_segments=dir_segments
    )
    fallback_url = graph_courrier.courrier_ouvrir_session_onedrive(
        parent_id,
        candidate_name,
        drive_id=drive_id,
        conflict_behavior="rename",
    )
    if fallback_url is None:
        raise graph_courrier.CourrierGraphError("Échec du dépôt SharePoint après conflit.")
    item, outcome, qxh = _stream_upload_chunks(
        blob=blob,
        size=size,
        generation=generation,
        storage_path=storage_path,
        upload_url=fallback_url,
        start_offset=0,
        session_name=candidate_name,
        parent_id=parent_id,
        drive_id=drive_id,
        conflict_behavior="rename",
        mirror_key=mirror_key,
        record_meta=record_meta,
        deadline=deadline,
        clock=clock,
    )
    return item, outcome, qxh or qxh_streamed, None


def _sync_blob_to_sharepoint(
    session: _MirrorSession,
    *,
    drive_id: str,
    storage_kind: str,
    storage_path: str,
    mirror_key: str,
    entity_type: str,
    entity_id: str,
    parent_id: str,
    target_name: str,
    dir_segments: Sequence[str],
    record_meta: dict[str, Any],
    existing_item: Optional[dict[str, Any]],
    record: Optional[dict[str, Any]],
    deadline: Optional[float] = None,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[Optional[dict[str, Any]], str, str, Optional[str], Any]:
    """Mirror any allowed GCS blob to SharePoint (metadata skip, small PUT, or ranged session)."""
    blob, size, generation = _open_verified_blob(storage_path, kind=storage_kind)

    if (
        existing_item is not None
        and existing_item.get("id")
        and record
        and not record.get("has_pending_upload")
        and not record.get("pending_delete")
        and record.get("storage_path") == storage_path
        and _same_generation(record.get("storage_generation"), generation)
        and existing_item.get("size") == size
    ):
        cur_parent = _item_parent_id(existing_item)
        cur_name = str(existing_item.get("name") or "")
        qxh = _item_quickxorhash(existing_item) or str(record.get("quickxorhash") or "")
        if cur_parent == parent_id and _same_effective_name(
            session,
            parent_id,
            target_name,
            cur_name,
            entity_id,
            drive_id=drive_id,
            dir_segments=dir_segments,
        ):
            return existing_item, "unchanged", qxh, None, generation
        moved = _move_or_rename_item(
            session,
            drive_id=drive_id,
            item_id=str(existing_item["id"]),
            target_parent_id=parent_id,
            target_name=target_name,
            fallback_disambig_id=entity_id,
            dir_segments=dir_segments,
        )
        if moved is not None and moved.get("id"):
            return (
                moved,
                "updated",
                _item_quickxorhash(moved) or qxh,
                None,
                generation,
            )
        existing_item = None

    if size <= graph_courrier.ONEDRIVE_SIMPLE_MAX_BYTES:
        if deadline is not None and clock() >= deadline:
            return None, "deferred", "", None, generation
        item, outcome, qxh, sha_hex = _sync_small_blob(
            session,
            drive_id=drive_id,
            blob=blob,
            size=size,
            generation=generation,
            storage_path=storage_path,
            mirror_key=mirror_key,
            entity_type=entity_type,
            entity_id=entity_id,
            parent_id=parent_id,
            target_name=target_name,
            dir_segments=dir_segments,
            existing_item=existing_item,
        )
        return item, outcome, qxh, sha_hex, generation

    item, outcome, qxh, sha_hex = _sync_large_blob(
        session,
        drive_id=drive_id,
        blob=blob,
        size=size,
        generation=generation,
        storage_path=storage_path,
        mirror_key=mirror_key,
        entity_type=entity_type,
        entity_id=entity_id,
        parent_id=parent_id,
        target_name=target_name,
        dir_segments=dir_segments,
        existing_item=existing_item,
        record=record,
        record_meta=record_meta,
        deadline=deadline,
        clock=clock,
    )
    return item, outcome, qxh, sha_hex, generation


def _move_or_rename_item(
    session: _MirrorSession,
    *,
    drive_id: str,
    item_id: str,
    target_parent_id: str,
    target_name: str,
    fallback_disambig_id: str,
    dir_segments: Sequence[str] = (),
    is_folder: bool = False,
    max_segment_chars: int = _MAX_FOLDER_SEGMENT_CHARS,
) -> Optional[dict[str, Any]]:
    try:
        return graph_courrier.courrier_mettre_a_jour_element_onedrive(
            item_id,
            drive_id=drive_id,
            name=target_name,
            parent_item_id=target_parent_id,
        )
    except graph_courrier.CourrierGraphError as exc:
        if exc.reason != "conflict":
            raise
        if is_folder:
            alt_name = _disambiguate_folder_segment(
                target_name, fallback_disambig_id, max_chars=max_segment_chars
            )
        else:
            alt_name = _disambiguate_filename(
                target_name, fallback_disambig_id, dir_segments=dir_segments
            )
        return graph_courrier.courrier_mettre_a_jour_element_onedrive(
            item_id,
            drive_id=drive_id,
            name=alt_name,
            parent_item_id=target_parent_id,
        )


# ── Dossier folder sync & delete ─────────────────────────────────────────────


def _load_dossier_folders(dossier_id: str) -> dict[str, dict[str, Any]]:
    folders: dict[str, dict[str, Any]] = {}
    for snap in (
        db.collection("folders")
        .where(filter=FieldFilter("dossier_id", "==", dossier_id))
        .stream()
    ):
        data = snap.to_dict() or {}
        fid = str(data.get("id") or snap.id)
        folders[fid] = {**data, "id": fid}
    return folders


def _folder_chain_segments(
    session: _MirrorSession,
    dossier: dict[str, Any],
    folder_id: Optional[str],
    *,
    folders_by_id: Optional[dict[str, dict[str, Any]]] = None,
) -> tuple[dict[str, Any], list[str]]:
    dossier_root = session.ensure_dossier_root(dossier)
    bucket_dir = session.dossier_status_bucket(dossier)
    root_name = str(dossier_root.get("name") or _safe_od_segment(str(dossier.get("file_number") or "")))
    dir_segments = [bucket_dir, root_name]
    if not folder_id:
        return dossier_root, dir_segments

    dossier_id = str(dossier["id"])
    if folders_by_id is None:
        folders_by_id = session.get_dossier_folders(dossier_id)

    chain: list[dict[str, Any]] = []
    seen: set[str] = set()
    cur_id: Optional[str] = str(folder_id)
    while cur_id and cur_id not in seen:
        seen.add(cur_id)
        f = folders_by_id.get(cur_id)
        if f is None:
            break
        chain.append(f)
        cur_id = f.get("parent_folder_id") or None
    chain.reverse()

    current_parent = dossier_root
    for idx, f in enumerate(chain, start=1):
        current_parent, _ = _sync_single_folder_with_outcome(
            session,
            dossier_id,
            f,
            current_parent,
            folders_by_id=folders_by_id,
            parent_dir_segments=dir_segments,
            depth_idx=idx,
        )
        dir_segments.append(
            str(
                current_parent.get("name")
                or _safe_folder_segment(str(f.get("name") or ""), f["id"][:8])
            )
        )
    return current_parent, dir_segments


def _sync_folder_chain(
    session: _MirrorSession,
    dossier: dict[str, Any],
    folder_id: Optional[str],
    *,
    folders_by_id: Optional[dict[str, dict[str, Any]]] = None,
) -> dict[str, Any]:
    """Ensure the dossier root and every ancestor folder exist in SharePoint."""
    item, _segments = _folder_chain_segments(
        session, dossier, folder_id, folders_by_id=folders_by_id
    )
    return item


def _resolve_folder_target_name(
    folder: dict[str, Any],
    folders_by_id: dict[str, dict[str, Any]],
    seg_budget: int,
) -> str:
    fid = str(folder["id"])
    raw_name = str(folder.get("name") or "")
    base = _safe_folder_segment(raw_name, fid[:8], max_chars=seg_budget)
    parent_key = folder.get("parent_folder_id") or ""
    colliding = [
        s
        for s in folders_by_id.values()
        if (s.get("parent_folder_id") or "") == parent_key
        and _safe_folder_segment(
            str(s.get("name") or ""), str(s["id"])[:8], max_chars=seg_budget
        ).casefold()
        == base.casefold()
    ]
    if len(colliding) <= 1:
        return base
    colliding.sort(key=lambda s: (_utc_datetime(s.get("created_at")), str(s.get("id") or "")))
    for idx, sib in enumerate(colliding):
        if str(sib.get("id") or "") == fid:
            if idx == 0:
                return base
            return _disambiguate_folder_segment(raw_name, fid, max_chars=seg_budget)
    return base


def _sync_single_folder_with_outcome(
    session: _MirrorSession,
    dossier_id: str,
    folder: dict[str, Any],
    parent_od_item: dict[str, Any],
    *,
    folders_by_id: Optional[dict[str, dict[str, Any]]] = None,
    parent_dir_segments: Sequence[str] = (),
    depth_idx: int = 1,
) -> tuple[dict[str, Any], str]:
    fid = str(folder["id"])
    drive_id = session.dossiers_drive_id
    parent_od_id = str(parent_od_item["id"])
    seg_budget = (
        _folder_segment_budget(parent_dir_segments, depth_idx)
        if parent_dir_segments
        else _MAX_FOLDER_SEGMENT_CHARS
    )
    clean_name = (
        _resolve_folder_target_name(folder, folders_by_id, seg_budget)
        if folders_by_id is not None
        else _safe_folder_segment(str(folder.get("name") or ""), fid[:8], max_chars=seg_budget)
    )
    cached = session._dossier_folder_cache.get((dossier_id, fid))
    if (
        cached is not None
        and _item_parent_id(cached) == parent_od_id
        and _same_effective_name(
            session,
            parent_od_id,
            clean_name,
            str(cached.get("name") or ""),
            fid,
            drive_id=drive_id,
            is_folder=True,
            max_segment_chars=seg_budget,
        )
    ):
        return cached, "unchanged"

    mirror_key = _item_key("folder", fid)
    record = _get_mirror_record(mirror_key)

    if (
        record
        and record.get("onedrive_item_id")
        and (not record.get("drive_id") or record.get("drive_id") == drive_id)
    ):
        od_id = str(record["onedrive_item_id"])
        if not _item_owned_by_other_mirror(
            od_id, current_key=mirror_key, entity_type="folder", drive_id=drive_id
        ):
            od_item = session._get_item_by_id(od_id, drive_id=drive_id)
            if od_item is not None and isinstance(od_item.get("folder"), dict):
                cur_parent = _item_parent_id(od_item)
                cur_name = str(od_item.get("name") or "")
                outcome = "unchanged"
                if cur_parent != parent_od_id or not _same_effective_name(
                    session,
                    parent_od_id,
                    clean_name,
                    cur_name,
                    fid,
                    drive_id=drive_id,
                    is_folder=True,
                    max_segment_chars=seg_budget,
                ):
                    updated = _move_or_rename_item(
                        session,
                        drive_id=drive_id,
                        item_id=od_id,
                        target_parent_id=parent_od_id,
                        target_name=clean_name,
                        fallback_disambig_id=fid,
                        is_folder=True,
                        max_segment_chars=seg_budget,
                    )
                    if updated is not None:
                        od_item = updated
                        session.invalidate_children(parent_od_id, drive_id=drive_id)
                        session.invalidate_children(cur_parent, drive_id=drive_id)
                        outcome = "updated"
                if (
                    outcome != "unchanged"
                    or bool(record.get("pending_delete"))
                    or record.get("drive_id") != drive_id
                    or record.get("library") != LIB_DOSSIERS
                    or record.get("parent_id") != (_item_parent_id(od_item) or parent_od_id)
                    or record.get("name") != str(od_item.get("name") or clean_name)
                ):
                    _save_mirror_record(
                        mirror_key,
                        entity_type="folder",
                        entity_id=fid,
                        dossier_id=dossier_id,
                        drive_id=drive_id,
                        library=LIB_DOSSIERS,
                        onedrive_item_id=str(od_item["id"]),
                        parent_id=_item_parent_id(od_item) or parent_od_id,
                        name=str(od_item.get("name") or clean_name),
                        pending_delete=False,
                    )
                session._dossier_folder_cache[(dossier_id, fid)] = od_item
                return od_item, outcome

    created, created_flag = graph_courrier.courrier_creer_dossier_onedrive(
        parent_od_id, clean_name, drive_id=drive_id
    )
    if not created_flag and _item_owned_by_other_mirror(
        str(created["id"]), current_key=mirror_key, entity_type="folder", drive_id=drive_id
    ):
        alt_name = _disambiguate_folder_segment(
            str(folder.get("name") or ""), fid, max_chars=seg_budget
        )
        created, _ = graph_courrier.courrier_creer_dossier_onedrive(
            parent_od_id, alt_name, drive_id=drive_id
        )
        if _item_owned_by_other_mirror(
            str(created["id"]), current_key=mirror_key, entity_type="folder", drive_id=drive_id
        ):
            raise graph_courrier.CourrierGraphError(
                "Conflit de dossier SharePoint entre deux dossiers Athéna.",
                status_code=409,
                reason="conflict",
            )
    session.invalidate_children(parent_od_id, drive_id=drive_id)
    _save_mirror_record(
        mirror_key,
        entity_type="folder",
        entity_id=fid,
        dossier_id=dossier_id,
        drive_id=drive_id,
        library=LIB_DOSSIERS,
        onedrive_item_id=str(created["id"]),
        parent_id=parent_od_id,
        name=str(created.get("name") or clean_name),
        pending_delete=False,
    )
    session._dossier_folder_cache[(dossier_id, fid)] = created
    return created, ("created" if created_flag else "updated")


def _sync_folder_internal(session: _MirrorSession, dossier_id: str, folder_id: str) -> str:
    if not dossier_id or not folder_id:
        return "skipped_invalid"
    dossier = session.get_dossier(dossier_id)
    if dossier is None:
        return "skipped_missing"
    folders = session.get_dossier_folders(dossier_id)
    if folder_id not in folders:
        return "skipped_missing"
    _sync_folder_chain(session, dossier, folder_id, folders_by_id=folders)
    return "synced"


def _sync_dossier_tree_internal(session: _MirrorSession, dossier_id: str) -> str:
    if not dossier_id:
        return "skipped_invalid"
    dossier = session.get_dossier(dossier_id)
    if dossier is None:
        return "skipped_missing"
    session.ensure_dossier_root(dossier)
    folders = session.get_dossier_folders(dossier_id)

    depths: dict[str, int] = {}

    def _depth(fid: str, seen: set[str]) -> int:
        if fid in depths:
            return depths[fid]
        if fid in seen:
            return 999
        seen.add(fid)
        parent = (folders[fid].get("parent_folder_id") or "") if fid in folders else ""
        d = 0 if not parent or parent not in folders else 1 + _depth(parent, seen)
        depths[fid] = d
        return d

    for fid in sorted(folders, key=lambda x: _depth(x, set())):
        _sync_folder_chain(session, dossier, fid, folders_by_id=folders)
    return "synced"


def _delete_folder_internal(
    session: _MirrorSession,
    *,
    dossier_id: str,
    folder_ids: list[str],
    moved_document_ids: list[str],
    deleted_document_ids: list[str],
) -> str:
    session._dossier_folders_map_cache.pop(dossier_id, None)
    for doc_id in moved_document_ids or []:
        _sync_document_internal(session, str(doc_id))

    for doc_id in deleted_document_ids or []:
        _delete_document_internal(session, str(doc_id))

    for fid in reversed(folder_ids or []):
        session._dossier_folder_cache.pop((dossier_id, str(fid)), None)
        key = _item_key("folder", str(fid))
        rec = _get_mirror_record(key)
        if rec and rec.get("onedrive_item_id"):
            graph_courrier.courrier_supprimer_element_onedrive(
                str(rec["onedrive_item_id"]), drive_id=session.drive_id_for("folder", rec)
            )
        if rec is not None:
            _delete_mirror_record(key)

    return "deleted"


def _delete_dossier_internal(
    session: _MirrorSession,
    dossier_id: str,
    folder_ids: list[str],
) -> str:
    if not dossier_id:
        return "skipped_invalid"
    session._dossier_root_cache.pop(dossier_id, None)
    session._dossier_doc_cache.pop(dossier_id, None)
    session._dossier_folders_map_cache.pop(dossier_id, None)
    for fid in reversed(folder_ids or []):
        session._dossier_folder_cache.pop((dossier_id, str(fid)), None)
        key = _item_key("folder", str(fid))
        rec = _get_mirror_record(key)
        if rec and rec.get("onedrive_item_id"):
            graph_courrier.courrier_supprimer_element_onedrive(
                str(rec["onedrive_item_id"]), drive_id=session.drive_id_for("folder", rec)
            )
        if rec is not None:
            _delete_mirror_record(key)
    book_key = _item_key("dossier", dossier_id)
    book = _get_mirror_record(book_key)
    deleted_any = bool(folder_ids)
    if book and book.get("onedrive_item_id"):
        graph_courrier.courrier_supprimer_element_onedrive(
            str(book["onedrive_item_id"]), drive_id=session.drive_id_for("dossier", book)
        )
        deleted_any = True
    if book is not None:
        _delete_mirror_record(book_key)
    return "deleted" if deleted_any else "skipped_unmapped"


# ── Dossier document sync & delete ───────────────────────────────────────────


def _resolve_document_target_name(
    session: _MirrorSession,
    doc: dict[str, Any],
    dir_segments: Sequence[str],
) -> str:
    """Resolve fitted filename with deterministic case-insensitive sibling collision suffix."""
    doc_id = str(doc["id"])
    dossier_id = str(doc.get("dossier_id") or "")
    folder_id = doc.get("folder_id") or None
    base_name = _fit_relative_path(dir_segments, _zip_entry_basename(doc))
    lower_base = base_name.lower()

    siblings = [
        s
        for s in session.list_sibling_documents(dossier_id, folder_id)
        if s.get("storage_path") and _is_allowed_storage_path(s.get("storage_path"), "document")
    ]
    colliding = [
        s
        for s in siblings
        if _fit_relative_path(dir_segments, _zip_entry_basename(s)).lower() == lower_base
    ]
    if len(colliding) <= 1:
        return base_name

    colliding.sort(key=lambda s: (_utc_datetime(s.get("created_at")), str(s.get("id") or "")))
    for idx, sib in enumerate(colliding):
        if str(sib.get("id") or "") == doc_id:
            if idx == 0:
                return base_name
            return _fit_relative_path(
                dir_segments,
                _zip_entry_basename(doc),
                collision_suffix=_collision_suffix_for(doc_id),
            )
    return base_name


def _sync_document_internal(
    session: _MirrorSession,
    document_id: str,
    *,
    deadline: Optional[float] = None,
    clock: Callable[[], float] = time.monotonic,
) -> str:
    if not document_id:
        return "skipped_invalid"
    doc_snap = db.collection("documents").document(document_id).get()
    if not doc_snap.exists:
        return "skipped_missing"
    doc = {**(doc_snap.to_dict() or {}), "id": doc_snap.id}
    dossier_id = str(doc.get("dossier_id") or "")
    storage_path = str(doc.get("storage_path") or "")
    if not dossier_id or not storage_path:
        return "skipped_missing"

    if not _is_allowed_storage_path(storage_path, "document"):
        log_onedrive_mirror_event(
            "miroir_onedrive_excluded_skipped",
            outcome="refused",
            reason="excluded_path",
            entity_type="document",
            entity_id=sanitize_log_value(document_id),
        )
        return "skipped_excluded"

    dossier = session.get_dossier(dossier_id)
    if dossier is None:
        return "skipped_missing"

    drive_id = session.dossiers_drive_id
    target_parent_od, dir_segments = _folder_chain_segments(
        session, dossier, doc.get("folder_id") or None
    )
    target_parent_id = str(target_parent_od["id"])
    target_name = _resolve_document_target_name(session, doc, dir_segments)
    mirror_key = _item_key("doc", document_id)
    record = _get_mirror_record(mirror_key)

    existing_item: Optional[dict[str, Any]] = None
    if (
        record
        and record.get("onedrive_item_id")
        and not record.get("pending_delete")
        and (not record.get("drive_id") or record.get("drive_id") == drive_id)
    ):
        existing_item = session._get_item_by_id(
            str(record["onedrive_item_id"]), drive_id=drive_id
        )

    record_meta = {
        "entity_type": "document",
        "entity_id": document_id,
        "dossier_id": dossier_id,
        "drive_id": drive_id,
        "library": LIB_DOSSIERS,
    }
    item, outcome, qxh, _sha, generation = _sync_blob_to_sharepoint(
        session,
        drive_id=drive_id,
        storage_kind="document",
        storage_path=storage_path,
        mirror_key=mirror_key,
        entity_type="document",
        entity_id=document_id,
        parent_id=target_parent_id,
        target_name=target_name,
        dir_segments=dir_segments,
        record_meta=record_meta,
        existing_item=existing_item,
        record=record,
        deadline=deadline,
        clock=clock,
    )
    if outcome in ("partial", "deferred") or item is None:
        return outcome

    _save_mirror_record(
        mirror_key,
        **record_meta,
        storage_path=storage_path,
        storage_generation=generation,
        onedrive_item_id=str(item["id"]),
        parent_id=_item_parent_id(item) or target_parent_id,
        name=str(item.get("name") or target_name),
        quickxorhash=_item_quickxorhash(item) or qxh,
        has_pending_upload=False,
        pending_upload=None,
        pending_delete=False,
    )
    return outcome


def _delete_document_internal(
    session: _MirrorSession,
    document_id: str,
    *,
    onedrive_item_id: Optional[str] = None,
) -> str:
    if not document_id:
        return "skipped_invalid"
    mirror_key = _item_key("doc", document_id)
    record = _get_mirror_record(mirror_key)
    target_id = str(
        (record or {}).get("onedrive_item_id") or onedrive_item_id or ""
    ).strip()
    if target_id:
        graph_courrier.courrier_supprimer_element_onedrive(
            target_id, drive_id=session.drive_id_for("document", record)
        )
    if record is not None:
        _delete_mirror_record(mirror_key)
    return "deleted" if target_id else "skipped_unmapped"


# ── Templates (``Bibliothèque/{Gabarits|Modèles}/{FR|EN}/{category}/...``) ──


def _sync_template_stream(
    session: _MirrorSession,
    tpl: dict[str, Any],
    *,
    lang: str,
    deadline: Optional[float] = None,
    clock: Callable[[], float] = time.monotonic,
) -> str:
    tpl_id = str(tpl["id"])
    storage_key = "en_storage_path" if lang == "en" else "storage_path"
    sha_key = "en_sha256" if lang == "en" else "sha256"
    storage_path = str(tpl.get(storage_key) or "")
    mirror_key = _item_key("template", tpl_id, lang)
    record = _get_mirror_record(mirror_key)
    drive_id = session.bibliotheque_drive_id

    if not storage_path:
        if record and record.get("onedrive_item_id"):
            graph_courrier.courrier_supprimer_element_onedrive(
                str(record["onedrive_item_id"]),
                drive_id=session.drive_id_for("template", record),
            )
            _delete_mirror_record(mirror_key)
            return "deleted"
        return "skipped_no_stream"

    if not _is_allowed_storage_path(storage_path, "template"):
        log_onedrive_mirror_event(
            "miroir_onedrive_excluded_skipped",
            outcome="refused",
            reason="excluded_path",
            entity_type="template",
            entity_id=sanitize_log_value(tpl_id),
        )
        return "skipped_excluded"

    kind_dir = MODELES_DIR if str(tpl.get("kind") or "") == MODELE_KIND else GABARITS_DIR
    lang_dir = TEMPLATE_LANG_DIRS[lang]
    cat_dir = TEMPLATE_CATEGORY_DIRS.get(str(tpl.get("category") or "autre"), "Autre")
    target_folder, dir_segments = session.ensure_library_subpath(
        LIB_BIBLIOTHEQUE, [kind_dir, lang_dir, cat_dir]
    )
    target_parent_id = str(target_folder["id"])
    raw_name = f"{_safe_od_segment(str(tpl.get('name') or ''), tpl_id[:8])}.docx"
    target_name = _fit_relative_path(dir_segments, raw_name)
    sha256 = str(tpl.get(sha_key) or "")

    existing_item: Optional[dict[str, Any]] = None
    if (
        record
        and record.get("onedrive_item_id")
        and not record.get("pending_delete")
        and (not record.get("drive_id") or record.get("drive_id") == drive_id)
    ):
        existing_item = session._get_item_by_id(
            str(record["onedrive_item_id"]), drive_id=drive_id
        )

    if (
        existing_item is not None
        and record
        and not record.get("has_pending_upload")
        and sha256
        and record.get("sha256") == sha256
    ):
        cur_parent = _item_parent_id(existing_item)
        cur_name = str(existing_item.get("name") or "")
        if cur_parent == target_parent_id and _same_effective_name(
            session,
            target_parent_id,
            target_name,
            cur_name,
            tpl_id,
            drive_id=drive_id,
            dir_segments=dir_segments,
        ):
            return "unchanged"
        moved = _move_or_rename_item(
            session,
            drive_id=drive_id,
            item_id=str(existing_item["id"]),
            target_parent_id=target_parent_id,
            target_name=target_name,
            fallback_disambig_id=tpl_id,
            dir_segments=dir_segments,
        )
        if moved is not None and moved.get("id"):
            _save_mirror_record(
                mirror_key,
                entity_type="template",
                entity_id=tpl_id,
                lang=lang,
                drive_id=drive_id,
                library=LIB_BIBLIOTHEQUE,
                storage_path=storage_path,
                sha256=sha256,
                onedrive_item_id=str(moved["id"]),
                parent_id=_item_parent_id(moved) or target_parent_id,
                name=str(moved.get("name") or target_name),
                quickxorhash=_item_quickxorhash(moved) or str(record.get("quickxorhash") or ""),
                has_pending_upload=False,
                pending_upload=None,
                pending_delete=False,
            )
            return "updated"
        existing_item = None

    record_meta = {
        "entity_type": "template",
        "entity_id": tpl_id,
        "lang": lang,
        "drive_id": drive_id,
        "library": LIB_BIBLIOTHEQUE,
    }
    item, outcome, qxh, sha_hex, generation = _sync_blob_to_sharepoint(
        session,
        drive_id=drive_id,
        storage_kind="template",
        storage_path=storage_path,
        mirror_key=mirror_key,
        entity_type="template",
        entity_id=tpl_id,
        parent_id=target_parent_id,
        target_name=target_name,
        dir_segments=dir_segments,
        record_meta=record_meta,
        existing_item=existing_item,
        record=record,
        deadline=deadline,
        clock=clock,
    )
    if outcome in ("partial", "deferred") or item is None:
        return outcome

    _save_mirror_record(
        mirror_key,
        **record_meta,
        storage_path=storage_path,
        storage_generation=generation,
        sha256=sha256 or sha_hex or str((record or {}).get("sha256") or ""),
        onedrive_item_id=str(item["id"]),
        parent_id=_item_parent_id(item) or target_parent_id,
        name=str(item.get("name") or target_name),
        quickxorhash=_item_quickxorhash(item) or qxh,
        has_pending_upload=False,
        pending_upload=None,
        pending_delete=False,
    )
    return outcome


def _sync_template_internal(
    session: _MirrorSession,
    template_id: str,
    *,
    deadline: Optional[float] = None,
    clock: Callable[[], float] = time.monotonic,
) -> str:
    if not template_id:
        return "skipped_invalid"
    snap = db.collection("doc_templates").document(template_id).get()
    if not snap.exists:
        return "skipped_missing"
    tpl = {**(snap.to_dict() or {}), "id": snap.id}
    outcomes = []
    for lang in ("fr", "en"):
        res = _sync_template_stream(
            session, tpl, lang=lang, deadline=deadline, clock=clock
        )
        outcomes.append(res)
        if res in ("partial", "deferred"):
            return res
    return "synced" if any(o != "unchanged" and not o.startswith("skipped") for o in outcomes) else outcomes[0]


def _delete_template_internal(session: _MirrorSession, template_id: str) -> str:
    if not template_id:
        return "skipped_invalid"
    deleted_any = False
    for lang in ("fr", "en"):
        mirror_key = _item_key("template", template_id, lang)
        rec = _get_mirror_record(mirror_key)
        if rec and rec.get("onedrive_item_id"):
            graph_courrier.courrier_supprimer_element_onedrive(
                str(rec["onedrive_item_id"]), drive_id=session.drive_id_for("template", rec)
            )
            deleted_any = True
        if rec is not None:
            _delete_mirror_record(mirror_key)
    return "deleted" if deleted_any else "skipped_unmapped"


# ── Accounting receipts & completed reconciliations (``Cabinet`` library) ───


def _sync_receipt_internal(
    session: _MirrorSession,
    register: str,
    tx_id: str,
    *,
    deadline: Optional[float] = None,
    clock: Callable[[], float] = time.monotonic,
) -> str:
    if register not in ("admin", "trust") or not tx_id:
        return "skipped_invalid"
    col = "admin_transactions" if register == "admin" else "trust_transactions"
    snap = db.collection(col).document(tx_id).get()
    if not snap.exists:
        return "skipped_missing"
    tx = {**(snap.to_dict() or {}), "id": snap.id}
    storage_path = str(tx.get("receipt_storage_path") or "")
    mirror_key = _item_key("receipt", register, tx_id)
    record = _get_mirror_record(mirror_key)
    drive_id = session.cabinet_drive_id
    if not storage_path:
        if record and record.get("onedrive_item_id"):
            graph_courrier.courrier_supprimer_element_onedrive(
                str(record["onedrive_item_id"]), drive_id=session.drive_id_for("receipt", record)
            )
            _delete_mirror_record(mirror_key)
            return "deleted"
        return "skipped_no_receipt"

    kind = f"{register}_receipt"
    if not _is_allowed_storage_path(storage_path, kind):
        log_onedrive_mirror_event(
            "miroir_onedrive_excluded_skipped",
            outcome="refused",
            reason="excluded_path",
            entity_type="receipt",
            entity_id=sanitize_log_value(tx_id),
        )
        return "skipped_excluded"

    account_id = str(tx.get("account_id") or "")
    tx_day = _utc_date(tx.get("date"))
    month_dir = tx_day.strftime("%Y-%m") if tx_day else "sans-date"

    target_folder, dir_segments = session.ensure_account_subpath(
        register, RECEIPTS_DIR, account_id, month_dir
    )
    target_parent_id = str(target_folder["id"])
    seq = tx.get("sequence")
    prefix = f"{int(seq):04d}" if isinstance(seq, int) and seq >= 0 else tx_id[:_UUID_SHORT_LEN]
    ext = _extension_from(storage_path, str(tx.get("receipt_file_type") or ""))
    clean_receipt = _clean_filename(
        str(tx.get("receipt_filename") or "recu"),
        ext_fallback=ext,
        default_stem="recu",
    )
    target_name = _fit_relative_path(dir_segments, f"{prefix}_{clean_receipt}")

    existing_item: Optional[dict[str, Any]] = None
    if (
        record
        and record.get("onedrive_item_id")
        and not record.get("pending_delete")
        and (not record.get("drive_id") or record.get("drive_id") == drive_id)
    ):
        existing_item = session._get_item_by_id(
            str(record["onedrive_item_id"]), drive_id=drive_id
        )

    record_meta = {
        "entity_type": "receipt",
        "entity_id": tx_id,
        "register": register,
        "drive_id": drive_id,
        "library": LIB_CABINET,
    }
    item, outcome, qxh, _sha, generation = _sync_blob_to_sharepoint(
        session,
        drive_id=drive_id,
        storage_kind=kind,
        storage_path=storage_path,
        mirror_key=mirror_key,
        entity_type="receipt",
        entity_id=tx_id,
        parent_id=target_parent_id,
        target_name=target_name,
        dir_segments=dir_segments,
        record_meta=record_meta,
        existing_item=existing_item,
        record=record,
        deadline=deadline,
        clock=clock,
    )
    if outcome in ("partial", "deferred") or item is None:
        return outcome

    _save_mirror_record(
        mirror_key,
        **record_meta,
        storage_path=storage_path,
        storage_generation=generation,
        onedrive_item_id=str(item["id"]),
        parent_id=_item_parent_id(item) or target_parent_id,
        name=str(item.get("name") or target_name),
        quickxorhash=_item_quickxorhash(item) or qxh,
        has_pending_upload=False,
        pending_upload=None,
        pending_delete=False,
    )
    return outcome


def _delete_receipt_internal(session: _MirrorSession, register: str, tx_id: str) -> str:
    if register not in ("admin", "trust") or not tx_id:
        return "skipped_invalid"
    mirror_key = _item_key("receipt", register, tx_id)
    record = _get_mirror_record(mirror_key)
    target_id = str((record or {}).get("onedrive_item_id") or "").strip()
    if target_id:
        graph_courrier.courrier_supprimer_element_onedrive(
            target_id, drive_id=session.drive_id_for("receipt", record)
        )
    if record is not None:
        _delete_mirror_record(mirror_key)
    return "deleted" if target_id else "skipped_unmapped"


def _delete_reconciliation_internal(
    session: _MirrorSession, register: str, rec_id: str
) -> str:
    if register not in ("admin", "trust") or not rec_id:
        return "skipped_invalid"
    mirror_key = _item_key("statement", register, rec_id)
    record = _get_mirror_record(mirror_key)
    target_id = str((record or {}).get("onedrive_item_id") or "").strip()
    if target_id:
        graph_courrier.courrier_supprimer_element_onedrive(
            target_id, drive_id=session.drive_id_for("reconciliation", record)
        )
    if record is not None:
        _delete_mirror_record(mirror_key)
    return "deleted" if target_id else "skipped_unmapped"


def _sync_reconciliation_internal(
    session: _MirrorSession,
    register: str,
    rec_id: str,
    *,
    deadline: Optional[float] = None,
    clock: Callable[[], float] = time.monotonic,
) -> str:
    """Mirror a reconciliation bank statement ONLY when status == 'complétée'."""
    if register not in ("admin", "trust") or not rec_id:
        return "skipped_invalid"
    col = "admin_reconciliations" if register == "admin" else "trust_reconciliations"
    snap = db.collection(col).document(rec_id).get()
    if not snap.exists:
        return "skipped_missing"
    rec = {**(snap.to_dict() or {}), "id": snap.id}

    # Fail-closed exclusion: drafts ("brouillon") MUST NEVER be mirrored.
    if rec.get("status") != "complétée":
        return "skipped_not_completed"

    storage_path = str(rec.get("statement_storage_path") or "")
    if not storage_path:
        return "skipped_no_statement"

    kind = f"{register}_statement"
    if not _is_allowed_storage_path(storage_path, kind):
        log_onedrive_mirror_event(
            "miroir_onedrive_excluded_skipped",
            outcome="refused",
            reason="excluded_path",
            entity_type="reconciliation",
            entity_id=sanitize_log_value(rec_id),
        )
        return "skipped_excluded"

    drive_id = session.cabinet_drive_id
    account_id = str(rec.get("account_id") or "")
    period_day = _utc_date(rec.get("period_end"))
    year_dir = period_day.strftime("%Y") if period_day else "sans-annee"
    day_stamp = period_day.strftime("%Y-%m-%d") if period_day else "sans-date"
    ext = _extension_from(storage_path, str(rec.get("statement_file_type") or "")) or ".pdf"

    target_folder, dir_segments = session.ensure_account_subpath(
        register, STATEMENTS_DIR, account_id, year_dir
    )
    target_parent_id = str(target_folder["id"])
    target_name = _fit_relative_path(
        dir_segments, f"releve-{day_stamp}-{rec_id[:_UUID_SHORT_LEN]}{ext}"
    )

    mirror_key = _item_key("statement", register, rec_id)
    record = _get_mirror_record(mirror_key)
    statement_id = str(rec.get("statement_id") or "")
    existing_item: Optional[dict[str, Any]] = None
    if (
        record
        and record.get("onedrive_item_id")
        and not record.get("pending_delete")
        and (not record.get("drive_id") or record.get("drive_id") == drive_id)
    ):
        existing_item = session._get_item_by_id(
            str(record["onedrive_item_id"]), drive_id=drive_id
        )

    record_meta = {
        "entity_type": "reconciliation",
        "entity_id": rec_id,
        "register": register,
        "statement_id": statement_id,
        "drive_id": drive_id,
        "library": LIB_CABINET,
    }
    item, outcome, qxh, _sha, generation = _sync_blob_to_sharepoint(
        session,
        drive_id=drive_id,
        storage_kind=kind,
        storage_path=storage_path,
        mirror_key=mirror_key,
        entity_type="reconciliation",
        entity_id=rec_id,
        parent_id=target_parent_id,
        target_name=target_name,
        dir_segments=dir_segments,
        record_meta=record_meta,
        existing_item=existing_item,
        record=record,
        deadline=deadline,
        clock=clock,
    )
    if outcome in ("partial", "deferred") or item is None:
        return outcome

    _save_mirror_record(
        mirror_key,
        **record_meta,
        storage_path=storage_path,
        storage_generation=generation,
        onedrive_item_id=str(item["id"]),
        parent_id=_item_parent_id(item) or target_parent_id,
        name=str(item.get("name") or target_name),
        quickxorhash=_item_quickxorhash(item) or qxh,
        has_pending_upload=False,
        pending_upload=None,
        pending_delete=False,
    )
    return outcome


# ── Event dispatcher & incremental cron sweep ────────────────────────────────


_ACTION_LOG_EVENTS: dict[str, str] = {
    "sync_document": "miroir_onedrive_doc_sync",
    "delete_document": "miroir_onedrive_doc_delete",
    "sync_folder": "miroir_onedrive_folder_sync",
    "sync_dossier_tree": "miroir_onedrive_folder_sync",
    "delete_folder": "miroir_onedrive_folder_delete",
    "delete_dossier": "miroir_onedrive_folder_delete",
    "sync_template": "miroir_onedrive_template_sync",
    "delete_template": "miroir_onedrive_template_delete",
    "sync_receipt": "miroir_onedrive_receipt_sync",
    "delete_receipt": "miroir_onedrive_receipt_sync",
    "sync_reconciliation": "miroir_onedrive_statement_sync",
}


def _doc_sync_log_action(outcome: str) -> str:
    if outcome in ("uploaded", "replaced"):
        return "uploaded"
    if outcome == "deduplicated":
        return "dedup_hash"
    if outcome == "updated":
        return "moved_or_renamed"
    return "noop"


def _folder_sync_log_action(outcome: str) -> str:
    if outcome == "created":
        return "created"
    if outcome in ("updated", "synced"):
        return "updated"
    return "noop"


def handle_event(payload: dict[str, Any]) -> dict[str, Any]:
    """Execute one asynchronous Cloud Tasks mirror event."""
    action = str((payload or {}).get("action") or "")
    if action not in _SUPPORTED_ACTIONS:
        log_onedrive_mirror_event(
            "miroir_onedrive_dispatch_error",
            outcome="refused",
            reason="unknown_action",
            action=sanitize_log_value(action or "unknown"),
        )
        return {"ok": False, "outcome": "refused", "reason": "unknown_action"}
    if not is_active():
        return {"ok": True, "outcome": "disabled"}

    session = _MirrorSession()
    log_fields: dict[str, Any] = {}
    if action == "sync_document":
        doc_id = str(payload.get("document_id") or "")
        outcome = _sync_document_internal(session, doc_id)
        rec = _get_mirror_record(_item_key("doc", doc_id)) if doc_id else None
        log_fields = {
            "document_id": sanitize_log_value(doc_id),
            "dossier_id": sanitize_log_value(str((rec or {}).get("dossier_id") or "")),
            "action": _doc_sync_log_action(outcome),
        }
    elif action == "delete_document":
        doc_id = str(payload.get("document_id") or "")
        rec = _get_mirror_record(_item_key("doc", doc_id)) if doc_id else None
        outcome = _delete_document_internal(
            session,
            doc_id,
            onedrive_item_id=payload.get("onedrive_item_id"),
        )
        log_fields = {
            "document_id": sanitize_log_value(doc_id),
            "dossier_id": sanitize_log_value(str((rec or {}).get("dossier_id") or "")),
            "deleted": outcome == "deleted",
        }
    elif action == "sync_folder":
        dossier_id = str(payload.get("dossier_id") or "")
        folder_id = str(payload.get("folder_id") or "")
        outcome = _sync_folder_internal(session, dossier_id, folder_id)
        log_fields = {
            "folder_id": sanitize_log_value(folder_id),
            "dossier_id": sanitize_log_value(dossier_id),
            "action": _folder_sync_log_action(outcome),
        }
    elif action == "sync_dossier_tree":
        dossier_id = str(payload.get("dossier_id") or "")
        outcome = _sync_dossier_tree_internal(session, dossier_id)
        log_fields = {
            "folder_id": "",
            "dossier_id": sanitize_log_value(dossier_id),
            "action": _folder_sync_log_action(outcome),
        }
    elif action == "delete_folder":
        dossier_id = str(payload.get("dossier_id") or "")
        fids = [str(x) for x in (payload.get("folder_ids") or [])]
        moved = [str(x) for x in (payload.get("moved_document_ids") or [])]
        deleted = [str(x) for x in (payload.get("deleted_document_ids") or [])]
        outcome = _delete_folder_internal(
            session,
            dossier_id=dossier_id,
            folder_ids=fids,
            moved_document_ids=moved,
            deleted_document_ids=deleted,
        )
        log_fields = {
            "dossier_id": sanitize_log_value(dossier_id),
            "folder_count": len(fids),
            "doc_count": len(moved) + len(deleted),
        }
    elif action == "delete_dossier":
        dossier_id = str(payload.get("dossier_id") or "")
        fids = [str(x) for x in (payload.get("folder_ids") or [])]
        outcome = _delete_dossier_internal(session, dossier_id, fids)
        log_fields = {
            "dossier_id": sanitize_log_value(dossier_id),
            "folder_count": len(fids),
            "doc_count": 0,
        }
    elif action == "sync_template":
        tpl_id = str(payload.get("template_id") or "")
        outcome = _sync_template_internal(session, tpl_id)
        log_fields = {
            "template_id": sanitize_log_value(tpl_id),
            "lang": "fr+en",
            "action": outcome,
        }
    elif action == "delete_template":
        tpl_id = str(payload.get("template_id") or "")
        outcome = _delete_template_internal(session, tpl_id)
        log_fields = {
            "template_id": sanitize_log_value(tpl_id),
            "deleted_count": 1 if outcome == "deleted" else 0,
        }
    elif action == "sync_receipt":
        reg = str(payload.get("register") or "")
        tx_id = str(payload.get("tx_id") or "")
        outcome = _sync_receipt_internal(session, reg, tx_id)
        log_fields = {
            "register": sanitize_log_value(reg),
            "transaction_id": sanitize_log_value(tx_id),
            "action": outcome,
        }
    elif action == "delete_receipt":
        reg = str(payload.get("register") or "")
        tx_id = str(payload.get("tx_id") or "")
        outcome = _delete_receipt_internal(session, reg, tx_id)
        log_fields = {
            "register": sanitize_log_value(reg),
            "transaction_id": sanitize_log_value(tx_id),
            "action": outcome,
        }
    elif action == "sync_reconciliation":
        reg = str(payload.get("register") or "")
        rec_id = str(payload.get("reconciliation_id") or "")
        outcome = _sync_reconciliation_internal(session, reg, rec_id)
        log_fields = {
            "register": sanitize_log_value(reg),
            "reconciliation_id": sanitize_log_value(rec_id),
            "action": outcome,
        }
    else:  # pragma: no cover - guarded by _SUPPORTED_ACTIONS
        outcome = "refused"

    if outcome != "skipped_excluded":
        log_event = _ACTION_LOG_EVENTS[action]
        reason = "not_completed" if outcome == "skipped_not_completed" else outcome
        log_onedrive_mirror_event(
            log_event,
            outcome="success",
            reason=reason,
            **log_fields,
        )
    return {"ok": True, "action": action, "outcome": outcome}


def _load_sync_cursor() -> dict[str, Any]:
    snap = db.collection(MIROIR_COLLECTION).document(CURSOR_DOC_ID).get()
    data = (snap.to_dict() or {}) if snap.exists else {}
    return {
        "watermarks": dict(data.get("watermarks") or {}),
        "bootstrap_cursors": dict(data.get("bootstrap_cursors") or {}),
        "bootstrap_started": dict(data.get("bootstrap_started") or {}),
        "orphan_cursor": str(data.get("orphan_cursor") or ""),
    }


def _save_sync_cursor(
    watermarks: dict[str, Any],
    orphan_cursor: str,
    bootstrap_cursors: Optional[dict[str, str]] = None,
    bootstrap_started: Optional[dict[str, Any]] = None,
) -> None:
    db.collection(MIROIR_COLLECTION).document(CURSOR_DOC_ID).set(
        {
            "key": CURSOR_DOC_ID,
            "watermarks": watermarks,
            "bootstrap_cursors": dict(bootstrap_cursors or {}),
            "bootstrap_started": dict(bootstrap_started or {}),
            "orphan_cursor": orphan_cursor,
            "updated_at": datetime.now(timezone.utc),
        },
        merge=True,
    )


def _process_pending_delete_row(
    session: _MirrorSession,
    m_snap_id: str,
    m: dict[str, Any],
) -> str:
    live_m = _get_mirror_record(m_snap_id)
    if live_m is None or not live_m.get("pending_delete"):
        return "unchanged"
    m = live_m
    etype = str(m.get("entity_type") or "")
    eid = str(m.get("entity_id") or "")
    reg = str(m.get("register") or "")
    if etype == "document" and eid:
        return _delete_document_internal(session, eid)
    if etype == "template" and eid:
        return _delete_template_internal(session, eid)
    if etype == "receipt" and eid and reg in ("admin", "trust"):
        return _delete_receipt_internal(session, reg, eid)
    if etype == "reconciliation" and eid and reg in ("admin", "trust"):
        return _delete_reconciliation_internal(session, reg, eid)
    if etype == "folder" and eid:
        if db.collection("folders").document(eid).get().exists:
            _save_mirror_record(m_snap_id, pending_delete=False)
            return "unchanged"
        if m.get("onedrive_item_id"):
            graph_courrier.courrier_supprimer_element_onedrive(
                str(m["onedrive_item_id"]), drive_id=session.drive_id_for("folder", m)
            )
        _delete_mirror_record(m_snap_id)
        return "deleted"
    if etype == "dossier" and eid:
        if db.collection("dossiers").document(eid).get().exists:
            _save_mirror_record(m_snap_id, pending_delete=False)
            return "unchanged"
        return _delete_dossier_internal(session, eid, [])
    if m.get("onedrive_item_id"):
        target_drive = (
            str(m.get("drive_id") or "").strip()
            if str(m.get("drive_id") or "").strip() in session._known_drive_ids
            else session.drive_id_for(etype, m)
        )
        graph_courrier.courrier_supprimer_element_onedrive(
            str(m["onedrive_item_id"]), drive_id=target_drive
        )
    _delete_mirror_record(m_snap_id)
    return "deleted"


def _delete_orphan_if_missing(
    session: _MirrorSession,
    m_snap_id: str,
    m: dict[str, Any],
) -> str:
    etype = str(m.get("entity_type") or "")
    eid = str(m.get("entity_id") or "")
    reg = str(m.get("register") or "")
    if etype == "document" and eid:
        d_snap = db.collection("documents").document(eid).get()
        if not d_snap.exists or not _is_allowed_storage_path(
            (d_snap.to_dict() or {}).get("storage_path"), "document"
        ):
            return _delete_document_internal(session, eid)
    elif etype == "template" and eid:
        if not db.collection("doc_templates").document(eid).get().exists:
            return _delete_template_internal(session, eid)
    elif etype == "folder" and eid:
        if not db.collection("folders").document(eid).get().exists:
            if m.get("onedrive_item_id"):
                graph_courrier.courrier_supprimer_element_onedrive(
                    str(m["onedrive_item_id"]), drive_id=session.drive_id_for("folder", m)
                )
            _delete_mirror_record(m_snap_id)
            return "deleted"
    elif etype == "account_dir" and eid and reg in ("admin", "trust"):
        col = "admin_accounts" if reg == "admin" else "trust_accounts"
        if not db.collection(col).document(eid).get().exists:
            if m.get("onedrive_item_id"):
                graph_courrier.courrier_supprimer_element_onedrive(
                    str(m["onedrive_item_id"]), drive_id=session.drive_id_for("account_dir", m)
                )
            _delete_mirror_record(m_snap_id)
            return "deleted"
    elif etype == "receipt" and eid and reg in ("admin", "trust"):
        col = "admin_transactions" if reg == "admin" else "trust_transactions"
        t_snap = db.collection(col).document(eid).get()
        if not t_snap.exists or not (t_snap.to_dict() or {}).get("receipt_storage_path"):
            return _delete_receipt_internal(session, reg, eid)
    elif etype == "reconciliation" and eid and reg in ("admin", "trust"):
        col = "admin_reconciliations" if reg == "admin" else "trust_reconciliations"
        r_snap = db.collection(col).document(eid).get()
        r_data = r_snap.to_dict() or {} if r_snap.exists else {}
        if (
            not r_snap.exists
            or r_data.get("status") != "complétée"
            or not r_data.get("statement_storage_path")
        ):
            return _delete_reconciliation_internal(session, reg, eid)
    elif etype == "dossier" and eid:
        if not db.collection("dossiers").document(eid).get().exists:
            return _delete_dossier_internal(session, eid, [])
    return "unchanged"


def executer_rattrapage_cron(
    *,
    limit: int = CRON_BATCH_LIMIT,
    budget_seconds: float = SYNC_TIME_BUDGET_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Incremental catch-up sweep aligning SharePoint with Athena state within time budget."""
    if not is_active():
        return {"actif": False, "synced": 0, "deleted": 0, "errors": 0}

    session = _MirrorSession()
    cap = max(1, int(limit or CRON_BATCH_LIMIT))
    start_ts = clock()
    deadline: Optional[float] = (
        start_ts + float(budget_seconds) if budget_seconds and budget_seconds > 0 else None
    )
    sweep_started_at = datetime.now(timezone.utc)

    stats = {
        "actif": True,
        "scanned": 0,
        "synced": 0,
        "deleted": 0,
        "skipped": 0,
        "errors": 0,
        "truncated": False,
        "dossiers": 0,
        "docs": 0,
        "templates": 0,
        "receipts": 0,
        "statements": 0,
    }

    def _hit_cap() -> bool:
        if (stats["synced"] + stats["deleted"]) >= cap:
            return True
        if deadline is not None and clock() >= deadline:
            return True
        return False

    def _tally(outcome: str, *, bucket: Optional[str] = None) -> None:
        stats["scanned"] += 1
        if outcome in ("uploaded", "replaced", "updated", "synced", "deduplicated", "created"):
            stats["synced"] += 1
            if bucket:
                stats[bucket] += 1
        elif outcome == "deleted":
            stats["deleted"] += 1
        elif outcome == "partial":
            stats["truncated"] = True
        elif outcome.startswith("skipped") or outcome == "unchanged":
            stats["skipped"] += 1

    cursor = _load_sync_cursor()
    watermarks: dict[str, Any] = cursor["watermarks"]
    bootstrap_cursors: dict[str, str] = cursor["bootstrap_cursors"]
    bootstrap_started: dict[str, Any] = cursor["bootstrap_started"]
    orphan_cursor: str = cursor["orphan_cursor"]

    # 1a. Tombstoned files/receipts/templates/statements first (frees colliding names)
    pending_deletes = [
        (snap.id, snap.to_dict() or {})
        for snap in db.collection(MIROIR_COLLECTION)
        .where(filter=FieldFilter("pending_delete", "==", True))
        .stream()
        if snap.id != CURSOR_DOC_ID
    ]
    container_deletes: list[tuple[str, dict[str, Any]]] = []
    for m_id, m_data in pending_deletes:
        if m_data.get("entity_type") in ("folder", "dossier"):
            container_deletes.append((m_id, m_data))
            continue
        if _hit_cap():
            stats["truncated"] = True
            break
        try:
            _tally(_process_pending_delete_row(session, m_id, m_data))
        except Exception as exc:
            stats["errors"] += 1
            logger.warning(
                "cron miroir_onedrive pending_delete %s failed: %s",
                sanitize_log_value(m_id),
                type(exc).__name__,
            )

    # 2. Resume in-progress chunked uploads before scanning new items
    if not stats["truncated"] and not _hit_cap():
        for p_snap in (
            db.collection(MIROIR_COLLECTION)
            .where(filter=FieldFilter("has_pending_upload", "==", True))
            .stream()
        ):
            if p_snap.id == CURSOR_DOC_ID:
                continue
            if _hit_cap():
                stats["truncated"] = True
                break
            m = p_snap.to_dict() or {}
            etype = str(m.get("entity_type") or "")
            eid = str(m.get("entity_id") or "")
            reg = str(m.get("register") or "")
            try:
                if etype == "document" and eid:
                    out = _sync_document_internal(session, eid, deadline=deadline, clock=clock)
                    _tally(out, bucket="docs")
                elif etype == "template" and eid:
                    out = _sync_template_internal(session, eid, deadline=deadline, clock=clock)
                    _tally(out, bucket="templates")
                elif etype == "receipt" and eid and reg in ("admin", "trust"):
                    out = _sync_receipt_internal(session, reg, eid, deadline=deadline, clock=clock)
                    _tally(out, bucket="receipts")
                elif etype == "reconciliation" and eid and reg in ("admin", "trust"):
                    out = _sync_reconciliation_internal(
                        session, reg, eid, deadline=deadline, clock=clock
                    )
                    _tally(out, bucket="statements")
                else:
                    _clear_pending_upload(m, p_snap.id)
                if stats["truncated"]:
                    break
            except Exception as exc:
                stats["errors"] += 1
                logger.warning(
                    "cron miroir_onedrive resume %s failed: %s",
                    sanitize_log_value(p_snap.id),
                    type(exc).__name__,
                )

    # 3. Incremental updated_at watermark sweep across source collections
    def _coerce_ts(val: Any) -> Optional[datetime]:
        if isinstance(val, datetime):
            return _utc_datetime(val)
        if isinstance(val, str):
            try:
                return _utc_datetime(datetime.fromisoformat(val))
            except ValueError:
                return None
        return None

    def _run_collection(col_name: str, handler: Callable[[str, dict[str, Any]], str], *, bucket: Optional[str] = None) -> None:
        if stats["truncated"] or _hit_cap():
            stats["truncated"] = True
            return

        wm = _coerce_ts(watermarks.get(col_name))
        if wm is None:
            boot_start = _coerce_ts(bootstrap_started.get(col_name)) or sweep_started_at
            bootstrap_started[col_name] = boot_start
            col_ref = db.collection(col_name)
            cur_after = str(bootstrap_cursors.get(col_name) or "")
            last_ok_id: Optional[str] = None
            had_error = False
            stopped_early = False
            exhausted = False

            while True:
                if _hit_cap():
                    stats["truncated"] = True
                    stopped_early = True
                    break
                page_q = col_ref.order_by(FieldPath.document_id()).limit(_BOOTSTRAP_PAGE_SIZE)
                if cur_after:
                    page_q = page_q.start_after([col_ref.document(cur_after)])
                page_snaps = list(page_q.stream())
                if not page_snaps:
                    exhausted = True
                    break
                for snap in page_snaps:
                    if _hit_cap():
                        stats["truncated"] = True
                        stopped_early = True
                        break
                    data = snap.to_dict() or {}
                    try:
                        out = handler(snap.id, {**data, "id": data.get("id") or snap.id})
                        if out in ("partial", "deferred"):
                            stats["truncated"] = True
                            stopped_early = True
                            break
                        _tally(out, bucket=bucket)
                        if not had_error:
                            last_ok_id = snap.id
                    except Exception as exc:
                        had_error = True
                        stats["errors"] += 1
                        logger.warning(
                            "cron miroir_onedrive %s %s failed: %s",
                            col_name,
                            sanitize_log_value(snap.id),
                            type(exc).__name__,
                        )
                if stopped_early or had_error:
                    break
                cur_after = page_snaps[-1].id
                if len(page_snaps) < _BOOTSTRAP_PAGE_SIZE:
                    exhausted = True
                    break

            if stopped_early or had_error or not exhausted:
                if last_ok_id is not None:
                    bootstrap_cursors[col_name] = last_ok_id
            else:
                watermarks[col_name] = boot_start
                bootstrap_cursors.pop(col_name, None)
                bootstrap_started.pop(col_name, None)
            return

        query = (
            db.collection(col_name)
            .where(filter=FieldFilter("updated_at", ">=", wm))
            .order_by("updated_at")
        )
        max_ok_ts: Optional[datetime] = None
        had_error = False
        for snap in query.stream():
            if _hit_cap():
                stats["truncated"] = True
                break
            data = snap.to_dict() or {}
            row_ts = data.get("updated_at")
            try:
                out = handler(snap.id, {**data, "id": data.get("id") or snap.id})
                if out in ("partial", "deferred"):
                    stats["truncated"] = True
                    break
                _tally(out, bucket=bucket)
                if (
                    not had_error
                    and isinstance(row_ts, datetime)
                    and (max_ok_ts is None or _utc_datetime(row_ts) > max_ok_ts)
                ):
                    max_ok_ts = _utc_datetime(row_ts)
            except Exception as exc:
                had_error = True
                stats["errors"] += 1
                logger.warning(
                    "cron miroir_onedrive %s %s failed: %s",
                    col_name,
                    sanitize_log_value(snap.id),
                    type(exc).__name__,
                )

        if max_ok_ts is not None:
            watermarks[col_name] = max_ok_ts

    def _handle_dossier(did: str, d: dict[str, Any]) -> str:
        _od_item, outcome = session.ensure_dossier_root_with_outcome(d)
        return outcome

    def _handle_folder(fid: str, f: dict[str, Any]) -> str:
        did = str(f.get("dossier_id") or "")
        return _sync_folder_internal(session, did, fid) if did else "skipped_missing"

    def _handle_doc(doc_id: str, _d: dict[str, Any]) -> str:
        return _sync_document_internal(session, doc_id, deadline=deadline, clock=clock)

    def _handle_tpl(tpl_id: str, _t: dict[str, Any]) -> str:
        return _sync_template_internal(session, tpl_id, deadline=deadline, clock=clock)

    def _make_receipt_handler(reg: str) -> Callable[[str, dict[str, Any]], str]:
        def _h(tx_id: str, tx: dict[str, Any]) -> str:
            if not tx.get("receipt_storage_path"):
                rec = _get_mirror_record(_item_key("receipt", reg, tx_id))
                return _delete_receipt_internal(session, reg, tx_id) if rec else "skipped_no_receipt"
            return _sync_receipt_internal(session, reg, tx_id, deadline=deadline, clock=clock)
        return _h

    def _make_statement_handler(reg: str) -> Callable[[str, dict[str, Any]], str]:
        def _h(rec_id: str, rec: dict[str, Any]) -> str:
            if rec.get("status") != "complétée":
                return "skipped_not_completed"
            if not rec.get("statement_storage_path"):
                return "skipped_no_statement"
            return _sync_reconciliation_internal(session, reg, rec_id, deadline=deadline, clock=clock)
        return _h

    _run_collection("dossiers", _handle_dossier, bucket="dossiers")
    _run_collection("folders", _handle_folder)
    _run_collection("documents", _handle_doc, bucket="docs")
    _run_collection("doc_templates", _handle_tpl, bucket="templates")
    _run_collection("admin_transactions", _make_receipt_handler("admin"), bucket="receipts")
    _run_collection("trust_transactions", _make_receipt_handler("trust"), bucket="receipts")
    _run_collection("admin_reconciliations", _make_statement_handler("admin"), bucket="statements")
    _run_collection("trust_reconciliations", _make_statement_handler("trust"), bucket="statements")

    # 1b. Tombstoned folders/dossiers AFTER moved survivor documents synced out cleanly
    if container_deletes and not stats["truncated"] and stats["errors"] == 0 and not _hit_cap():
        # Folders deepest/id first, dossiers last
        container_deletes.sort(
            key=lambda pair: 1 if pair[1].get("entity_type") == "dossier" else 0
        )
        for m_id, m_data in container_deletes:
            if _hit_cap():
                stats["truncated"] = True
                break
            try:
                _tally(_process_pending_delete_row(session, m_id, m_data))
            except Exception as exc:
                stats["errors"] += 1
                logger.warning(
                    "cron miroir_onedrive container_delete %s failed: %s",
                    sanitize_log_value(m_id),
                    type(exc).__name__,
                )

    # 4. Bounded rolling orphan sweep (25 rows/run, server-side document-ID cursor)
    if not stats["truncated"] and not _hit_cap():
        miroir_ref = db.collection(MIROIR_COLLECTION)
        fetch_limit = ORPHAN_SWEEP_BATCH + 2

        def _fetch_orphan_page(after_id: str) -> list[Any]:
            q = miroir_ref.order_by(FieldPath.document_id()).limit(fetch_limit)
            if after_id:
                q = q.start_after([miroir_ref.document(after_id)])
            return list(q.stream())

        raw_page = _fetch_orphan_page(orphan_cursor)
        if not raw_page and orphan_cursor:
            raw_page = _fetch_orphan_page("")

        candidates: list[tuple[str, dict[str, Any]]] = []
        last_scanned_id = ""
        more_after = len(raw_page) == fetch_limit
        for snap in raw_page:
            data = snap.to_dict() or {}
            if snap.id == CURSOR_DOC_ID or data.get("pending_delete"):
                last_scanned_id = snap.id
                continue
            if len(candidates) >= ORPHAN_SWEEP_BATCH:
                more_after = True
                break
            candidates.append((snap.id, data))
            last_scanned_id = snap.id
        else:
            if len(raw_page) < fetch_limit:
                more_after = False

        if not candidates:
            orphan_cursor = last_scanned_id if more_after and last_scanned_id else ""
        else:
            processed_last_id = ""
            stopped_orphan = False
            for m_id, m_data in candidates:
                if _hit_cap():
                    stats["truncated"] = True
                    stopped_orphan = True
                    break
                processed_last_id = m_id
                try:
                    out = _delete_orphan_if_missing(session, m_id, m_data)
                    if out != "unchanged":
                        _tally(out)
                except Exception as exc:
                    stats["errors"] += 1
                    logger.warning(
                        "cron miroir_onedrive orphan cleanup %s failed: %s",
                        sanitize_log_value(m_id),
                        type(exc).__name__,
                    )
            if stopped_orphan:
                orphan_cursor = processed_last_id or orphan_cursor
            elif more_after:
                orphan_cursor = processed_last_id
            else:
                orphan_cursor = ""

    _save_sync_cursor(watermarks, orphan_cursor, bootstrap_cursors, bootstrap_started)

    log_onedrive_mirror_event(
        "miroir_onedrive_sweep",
        outcome="failure" if stats["errors"] else "success",
        dossiers=stats["dossiers"],
        docs=stats["docs"],
        templates=stats["templates"],
        receipts=stats["receipts"],
        statements=stats["statements"],
        errors=stats["errors"],
        scanned=stats["scanned"],
        synced=stats["synced"],
        deleted=stats["deleted"],
        truncated=stats["truncated"],
    )
    return stats
