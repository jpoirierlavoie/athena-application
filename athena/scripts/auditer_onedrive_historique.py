"""Read-only audit of legacy personal OneDrive folders vs Athena documents.

Inspects ``Config.COURRIER_ONEDRIVE_ROOT`` (or ``--root``) under
``Config.COURRIER_UPN`` via Microsoft Graph GET endpoints only (zero writes to
OneDrive, Firestore, or GCS) and classifies every OneDrive file into:

* ``present_identique``: present in the corresponding Athena dossier with an
  identical ``QuickXorHash``.
* ``nom_identique_contenu_different``: same filename exists in the Athena
  dossier, but size or ``QuickXorHash`` differs.
* ``absent_athena``: dossier exists in Athena, file is not present in Athena.
* ``dossier_inconnu_athena``: top-level OneDrive folder does not match any
  Athena ``file_number``.

Usage::

    cd athena
    python -m scripts.auditer_onedrive_historique
    python -m scripts.auditer_onedrive_historique --root Dossiers --dossier 2026-001 --json audit.json
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
import sys
from collections import deque
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _load_env() -> None:
    try:
        from dotenv import find_dotenv, load_dotenv

        path = find_dotenv(usecwd=True)
        if path:
            load_dotenv(path)
    except ImportError:
        # python-dotenv is optional; environment variables may be supplied directly.
        pass
    if os.environ.get("FIREBASE_PROJECT_ID"):
        os.environ.setdefault("GOOGLE_CLOUD_PROJECT", os.environ["FIREBASE_PROJECT_ID"])


_load_env()

import firebase_admin  # noqa: E402
from config import Config  # noqa: E402
from firebase_admin import storage  # noqa: E402
from google.cloud.firestore_v1 import FieldFilter  # noqa: E402
from models import db  # noqa: E402
from services.miroir_onedrive import MIROIR_COLLECTION, _is_allowed_storage_path  # noqa: E402
from utils import graph_courrier  # noqa: E402
from utils.noms_fichiers import extraire_prefixe_dossier, zip_entry_basename  # noqa: E402
from utils.quickxorhash import QuickXorHash  # noqa: E402

CATEGORIES = (
    "present_identique",
    "nom_identique_contenu_different",
    "absent_athena",
    "dossier_inconnu_athena",
)


def _ensure_firebase_app() -> None:
    try:
        firebase_admin.get_app()
    except ValueError:
        firebase_admin.initialize_app(
            options={"storageBucket": Config.FIREBASE_STORAGE_BUCKET}
        )


def _stream_blob_qxh_from_blob(blob: Any, size: int) -> str:
    if size <= 0:
        return QuickXorHash().b64digest()
    chunk_size = graph_courrier.ONEDRIVE_UPLOAD_CHUNK_BYTES
    hasher = QuickXorHash()
    kwargs: dict[str, Any] = {}
    if blob.generation is not None:
        kwargs["if_generation_match"] = blob.generation
    for start in range(0, size, chunk_size):
        end = min(start + chunk_size, size) - 1
        hasher.update(blob.download_as_bytes(start=start, end=end, **kwargs))
    return hasher.b64digest()


def _stream_blob_qxh(storage_path: str) -> str:
    if not _is_allowed_storage_path(storage_path, "document"):
        return ""
    blob = storage.bucket().blob(storage_path)
    blob.reload()
    size = int(blob.size) if blob.size is not None else 0
    return _stream_blob_qxh_from_blob(blob, size)


def _candidate_names_for_doc(doc: dict[str, Any]) -> set[str]:
    names: set[str] = set()
    cleaned = zip_entry_basename(doc)
    if cleaned:
        names.add(cleaned.lower())
    raw_fn = str(doc.get("filename") or "").strip()
    if raw_fn:
        names.add(raw_fn.lower())
    return names


def _walk_onedrive_folder_readonly(
    encoded_upn: str,
    root_item_id: str,
    *,
    dossier_filter: str = "",
) -> list[dict[str, Any]]:
    files: list[dict[str, Any]] = []
    top_children = graph_courrier.courrier_lister_enfants_onedrive(
        root_item_id,
        encoded_upn=encoded_upn,
        select="id,name,size,folder,file",
    )

    top_dirs: list[tuple[str, str, str]] = []
    for item in top_children:
        name = str(item.get("name") or "")
        if not name:
            continue
        folder_meta = item.get("folder")
        if isinstance(folder_meta, dict):
            fn = extraire_prefixe_dossier(name) or ""
            if dossier_filter and fn != dossier_filter:
                continue
            top_dirs.append((str(item["id"]), name, fn))
        elif isinstance(item.get("file"), dict):
            if dossier_filter:
                continue
            hashes = (item.get("file") or {}).get("hashes") or {}
            files.append(
                {
                    "onedrive_item_id": str(item.get("id") or ""),
                    "name": name,
                    "path": name,
                    "file_number": "",
                    "size": item.get("size"),
                    "quickxorhash": str(hashes.get("quickXorHash") or ""),
                }
            )

    def _walk_subtree(seed: tuple[str, str, str]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        queue: deque[tuple[str, str, str]] = deque([seed])
        while queue:
            folder_id, rel_path, fn = queue.popleft()
            children = graph_courrier.courrier_lister_enfants_onedrive(
                folder_id,
                encoded_upn=encoded_upn,
                select="id,name,size,folder,file",
            )
            for child in children:
                cname = str(child.get("name") or "")
                if not cname:
                    continue
                cpath = f"{rel_path}/{cname}"
                c_folder = child.get("folder")
                if isinstance(c_folder, dict):
                    queue.append((str(child["id"]), cpath, fn))
                elif isinstance(child.get("file"), dict):
                    hashes = (child.get("file") or {}).get("hashes") or {}
                    out.append(
                        {
                            "onedrive_item_id": str(child.get("id") or ""),
                            "name": cname,
                            "path": cpath,
                            "file_number": fn,
                            "size": child.get("size"),
                            "quickxorhash": str(hashes.get("quickXorHash") or ""),
                        }
                    )
        return out

    if len(top_dirs) > 1:
        with ThreadPoolExecutor(max_workers=6) as pool:
            for sub in pool.map(_walk_subtree, top_dirs):
                files.extend(sub)
    else:
        for seed in top_dirs:
            files.extend(_walk_subtree(seed))
    return files


def audit_onedrive_historique(
    *, dossier_filter: str = "", root_override: str = ""
) -> dict[str, Any]:
    """Compare legacy OneDrive files against Athena Firestore/GCS state (read-only)."""
    if not Config.courrier_configured():
        raise RuntimeError("Configuration Courrier/OneDrive historique manquante.")

    encoded_upn = quote(Config.COURRIER_UPN, safe="")
    raw_root = root_override.strip() if root_override and root_override.strip() else (Config.COURRIER_ONEDRIVE_ROOT or "Dossiers")
    root_rel = raw_root.strip("/")
    encoded_rel = quote(root_rel, safe="/")
    root_path = (
        f"/users/{encoded_upn}/drive/root:/{encoded_rel}"
        if root_rel
        else f"/users/{encoded_upn}/drive/root"
    )
    root_item = graph_courrier.courrier_lire_element_onedrive(
        root_path, params={"$select": "id,name,folder"}
    )
    if root_item is None or not root_item.get("id"):
        od_files: list[dict[str, Any]] = []
    else:
        od_files = _walk_onedrive_folder_readonly(
            encoded_upn, str(root_item["id"]), dossier_filter=dossier_filter.strip()
        )

    dossier_by_fn: dict[str, str] = {}
    if dossier_filter.strip():
        snaps = (
            db.collection("dossiers")
            .where(filter=FieldFilter("file_number", "==", dossier_filter.strip()))
            .stream()
        )
    else:
        snaps = db.collection("dossiers").stream()
    for snap in snaps:
        d = snap.to_dict() or {}
        fn = str(d.get("file_number") or "").strip()
        if fn:
            dossier_by_fn[fn] = str(d.get("id") or snap.id)

    docs_by_dossier: dict[str, list[dict[str, Any]]] = {}
    if dossier_filter.strip():
        for did in set(dossier_by_fn.values()):
            docs_by_dossier[did] = [
                {**(s.to_dict() or {}), "id": s.id}
                for s in db.collection("documents")
                .where(filter=FieldFilter("dossier_id", "==", did))
                .stream()
            ]
    else:
        for s in db.collection("documents").stream():
            d = s.to_dict() or {}
            did = str(d.get("dossier_id") or "")
            if did:
                docs_by_dossier.setdefault(did, []).append({**d, "id": s.id})

    # Preload cached QuickXorHash values by storage_path from onedrive_miroir
    miroir_qxh: dict[str, str] = {}
    for m_snap in (
        db.collection(MIROIR_COLLECTION)
        .where(filter=FieldFilter("entity_type", "==", "document"))
        .stream()
    ):
        m = m_snap.to_dict() or {}
        sp = str(m.get("storage_path") or "")
        qh = str(m.get("quickxorhash") or "")
        if sp and qh:
            miroir_qxh[sp] = qh

    # Pre-verify candidate GCS hashes in parallel (zero PII printed)
    print(f"[audit] walked {len(od_files)} OneDrive files; loading GCS checks...", file=sys.stderr, flush=True)
    to_check: list[tuple[str, str]] = []
    seen_paths: set[str] = set()
    for f in od_files:
        did = dossier_by_fn.get(f["file_number"], "") if f["file_number"] else ""
        if not did:
            continue
        od_name_lower = f["name"].lower()
        od_size = f.get("size")
        od_qxh = str(f.get("quickxorhash") or "")
        if not od_qxh or not isinstance(od_size, int):
            continue
        candidates = docs_by_dossier.get(did, [])
        matches = [d for d in candidates if od_name_lower in _candidate_names_for_doc(d)]
        pool_docs = matches if matches else [d for d in candidates if d.get("file_size") == od_size]
        for d in pool_docs:
            sp = str(d.get("storage_path") or "")
            if sp and sp not in seen_paths and _is_allowed_storage_path(sp, "document"):
                seen_paths.add(sp)
                to_check.append((sp, od_qxh))

    qxh_cache: dict[str, str] = {}

    def _compute_entry(pair: tuple[str, str]) -> tuple[str, str]:
        spath, hint_qxh = pair
        blob = storage.bucket().blob(spath)
        blob.reload()
        if blob.size is None:
            return spath, ""
        cached_mir = miroir_qxh.get(spath, "")
        if cached_mir and cached_mir == hint_qxh:
            return spath, cached_mir
        return spath, _stream_blob_qxh_from_blob(blob, int(blob.size))

    if len(to_check) > 1:
        with ThreadPoolExecutor(max_workers=8) as pool:
            for spath, qh in pool.map(_compute_entry, to_check):
                qxh_cache[spath] = qh
    else:
        for pair in to_check:
            spath, qh = _compute_entry(pair)
            qxh_cache[spath] = qh

    def _doc_matches_qxh(doc: dict[str, Any], expected_qxh: str) -> bool:
        spath = str(doc.get("storage_path") or "")
        if not spath or not _is_allowed_storage_path(spath, "document"):
            return False
        if spath in qxh_cache:
            return qxh_cache[spath] == expected_qxh
        spath, qh = _compute_entry((spath, expected_qxh))
        qxh_cache[spath] = qh
        return qh == expected_qxh

    counts = {cat: 0 for cat in CATEGORIES}
    items: list[dict[str, Any]] = []

    for f in od_files:
        fn = f["file_number"]
        did = dossier_by_fn.get(fn, "") if fn else ""
        if not did:
            cat = "dossier_inconnu_athena"
            counts[cat] += 1
            items.append({**f, "status": cat, "matched_document_id": None})
            continue

        candidates = docs_by_dossier.get(did, [])
        od_name_lower = f["name"].lower()
        od_size = f.get("size")
        od_qxh = str(f.get("quickxorhash") or "")

        name_matches = [d for d in candidates if od_name_lower in _candidate_names_for_doc(d)]
        matched_doc_id: Optional[str] = None
        cat = "absent_athena"

        for d in name_matches:
            if od_qxh and isinstance(od_size, int) and d.get("file_size") in (None, od_size):
                if _doc_matches_qxh(d, od_qxh):
                    cat = "present_identique"
                    matched_doc_id = str(d["id"])
                    break
        if cat == "absent_athena" and not name_matches and od_qxh and isinstance(od_size, int):
            for d in candidates:
                if d.get("file_size") == od_size and _doc_matches_qxh(d, od_qxh):
                    cat = "present_identique"
                    matched_doc_id = str(d["id"])
                    break

        if cat == "absent_athena" and name_matches:
            cat = "nom_identique_contenu_different"
            matched_doc_id = str(name_matches[0]["id"])

        counts[cat] += 1
        items.append({**f, "status": cat, "matched_document_id": matched_doc_id})

    counts["total_onedrive_files"] = len(od_files)
    return {
        "root_path": root_rel,
        "dossier_filter": dossier_filter.strip() or None,
        "counts": counts,
        "items": items,
    }


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Audit en lecture seule du OneDrive historique c. Athéna."
    )
    parser.add_argument(
        "--dossier",
        default="",
        help="Filtrer sur un numéro de dossier exact (ex. 2026-001).",
    )
    parser.add_argument(
        "--root",
        default="",
        help="Dossier racine OneDrive historique (défaut: COURRIER_ONEDRIVE_ROOT).",
    )
    parser.add_argument(
        "--json",
        dest="json_path",
        default="",
        help="Chemin du rapport JSON détaillé (optionnel).",
    )
    args = parser.parse_args(argv)

    _ensure_firebase_app()
    report = audit_onedrive_historique(
        dossier_filter=args.dossier, root_override=args.root
    )
    if args.json_path:
        Path(args.json_path).write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    counts = report["counts"]
    print(f"root_path={report['root_path']}")
    print(f"total_onedrive_files={counts['total_onedrive_files']}")
    for cat in CATEGORIES:
        print(f"{cat}={counts[cat]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
