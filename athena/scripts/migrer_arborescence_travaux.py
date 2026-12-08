"""One-shot migration: rationalize default folder tree to 4 roots / 18 folders.

Migrates existing dossiers from the 2026-09-30 layout (5 roots including
``Interne`` and ``Autres``) to the rationalized 4-root / 18-folder tree:

* Renames ``Interne`` -> ``Travaux`` in place (keeping key/role ``interne``
  so deterministic folder IDs never fork).
* Stamps ``Correspondance`` with ``system_role="correspondance"`` (creating it
  at its deterministic ID if missing) and moves ``Reçus du portail``,
  ``Documents du client``, and ``Engagements`` under ``Correspondance``.
* Moves any stray documents sitting directly inside ``Autres`` into
  ``Correspondance > Documents du client`` (listing every affected dossier
  file_number, document ID, and display_name), moves custom subfolders there
  when depth/name checks pass, and deletes the empty ``Autres`` folder.
* Runs ``models.folder.ensure_default_tree(dossier_id, relocate=True)`` to
  fill any remaining missing folders from the 18-folder tree.

Direct model-bypass declaration (Architecture Rule 2 / ``GEMINI.md``):
    This one-shot migration script writes ``folders`` and ``documents`` records
    transactionally around ``models/folder`` and ``models/document`` so folder
    renames, relocations (including system folders), stray-document moves, and
    the removal of legacy ``Autres`` happen atomically with regenerated ``etag``
    and ``provenance.update_fields(now)`` / ``provenance.create_fields(now)``
    stamps. Neither ``folders`` nor ``documents`` is DavX5-synced, so no DAV
    CTag bump applies; deleting ``Autres`` appends one post-commit
    ``audit_events`` row via ``models.audit_event.record_deletion``.

Dry-run by DEFAULT (reads strictly, writes nothing). Pass ``--apply`` to commit.

    python -m scripts.migrer_arborescence_travaux                 # dry-run
    python -m scripts.migrer_arborescence_travaux --apply         # write
    python -m scripts.migrer_arborescence_travaux --dossier ID    # one dossier
    python -m scripts.migrer_arborescence_travaux --statuts actif,en_attente
"""

from __future__ import annotations

import argparse
import os
import sys
import unicodedata
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _load_env() -> str:
    """Load ``.env`` if found without overriding inline env variables."""
    try:
        from dotenv import find_dotenv, load_dotenv
    except ImportError:
        return ""
    path = find_dotenv(usecwd=True)
    if path:
        load_dotenv(path)
    return path or ""


_ENV_PATH = _load_env()

from google.cloud import firestore  # noqa: E402
from google.cloud.firestore_v1.base_query import FieldFilter  # noqa: E402
from models import db, provenance  # noqa: E402
from models import folder as folder_model  # noqa: E402
from models.audit_event import record_deletion  # noqa: E402
from models.dossier import COLLECTION as DOSSIERS, VALID_STATUSES  # noqa: E402

_LEGACY_AUTRES_NAMESPACE = folder_model._SYSTEM_FOLDER_NAMESPACE


def _safe_console() -> None:
    try:
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        # A stream that cannot be reconfigured keeps its encoding — nothing to repair.
        pass


def _fold(name: object) -> str:
    if not isinstance(name, str):
        return ""
    return unicodedata.normalize("NFC", name).strip().casefold()


def _legacy_autres_id(dossier_id: str) -> str:
    return str(uuid.uuid5(_LEGACY_AUTRES_NAMESPACE, f"{dossier_id}:autres"))


def _read_dossiers(dossier_id: Optional[str]) -> list[dict]:
    if dossier_id:
        snap = db.collection(DOSSIERS).document(dossier_id).get()
        if not snap.exists:
            raise LookupError(dossier_id)
        data = snap.to_dict() or {}
        return [{
            "id": snap.id,
            "ref": str(data.get("file_number") or "").strip() or snap.id,
            "status": data.get("status") or "",
        }]
    out = []
    for snap in db.collection(DOSSIERS).stream():
        data = snap.to_dict() or {}
        out.append({
            "id": snap.id,
            "ref": str(data.get("file_number") or "").strip() or snap.id,
            "status": data.get("status") or "",
        })
    return out


def _read_dossier_documents(dossier_id: str, transaction=None) -> list[dict]:
    q = db.collection("documents").where(filter=FieldFilter("dossier_id", "==", dossier_id))
    return [
        {**(s.to_dict() or {}), "id": (s.to_dict() or {}).get("id") or s.id}
        for s in (q.stream(transaction=transaction) if transaction is not None else q.stream())
    ]


def _read_dossier_folders(dossier_id: str, transaction=None) -> list[dict]:
    q = db.collection(folder_model.COLLECTION).where(
        filter=FieldFilter("dossier_id", "==", dossier_id)
    )
    return [
        {**(s.to_dict() or {}), "id": (s.to_dict() or {}).get("id") or s.id}
        for s in (q.stream(transaction=transaction) if transaction is not None else q.stream())
    ]


@dataclass
class _FolderWrite:
    kind: str  # "create" | "update" | "delete"
    folder_id: str
    fields: dict = field(default_factory=dict)


@dataclass
class _DocWrite:
    doc_id: str
    display_name: str
    fields: dict = field(default_factory=dict)


@dataclass
class MigrationPlan:
    folder_writes: list[_FolderWrite] = field(default_factory=list)
    doc_writes: list[_DocWrite] = field(default_factory=list)
    renamed_interne: bool = False
    adopted_correspondance: bool = False
    moved_folders: list[str] = field(default_factory=list)
    moved_docs: list[tuple[str, str]] = field(default_factory=list)
    deleted_autres: Optional[dict] = None
    blocked: list[tuple[str, str]] = field(default_factory=list)
    resulting_folders: list[dict] = field(default_factory=list)

    @property
    def has_writes(self) -> bool:
        return bool(self.folder_writes or self.doc_writes)


def _plan_migration(
    dossier_id: str,
    folders: list[dict],
    documents: list[dict],
) -> MigrationPlan:
    plan = MigrationPlan()
    working = [dict(f) for f in folders if isinstance(f, dict) and f.get("id")]
    docs_working = [dict(d) for d in documents if isinstance(d, dict) and d.get("id")]

    def _by_id() -> dict[str, dict]:
        return {f["id"]: f for f in working}

    def _apply_folder_update(fid: str, fields: dict) -> dict:
        target = next(f for f in working if f["id"] == fid)
        merged = {**target, **fields}
        working[:] = [merged if f["id"] == fid else f for f in working]
        plan.folder_writes.append(_FolderWrite("update", fid, dict(fields)))
        return merged

    def _apply_folder_create(fid: str, fields: dict) -> dict:
        row = dict(fields)
        working.append(row)
        plan.folder_writes.append(_FolderWrite("create", fid, row))
        return row

    def _can_place_under(folder: dict, target_parent_id: Optional[str]) -> Optional[str]:
        by_id = _by_id()
        children = folder_model._children_index(working)
        fid = folder["id"]
        if target_parent_id is not None:
            if target_parent_id not in by_id:
                return "parent"
            if folder_model._is_within(fid, target_parent_id, by_id):
                return "relocation_cycle"
            if (
                folder_model._depth(target_parent_id, by_id)
                + 1
                + folder_model._subtree_height(fid, children)
                > folder_model.MAX_NESTING_DEPTH
            ):
                return "relocation_depth"
        if folder_model._name_taken(
            working, target_parent_id, str(folder.get("name") or ""), exclude_id=fid
        ):
            return "relocation_duplicate"
        return None

    # 1. Resolve or create Correspondance (system_role="correspondance")
    corr_det = folder_model.node_folder_id(dossier_id, "correspondance")
    corr_stamped = [f for f in working if f.get("system_role") == folder_model.SYSTEM_ROLE_CORRESPONDANCE]
    corr = None
    if corr_stamped:
        at_det = [f for f in corr_stamped if f["id"] == corr_det]
        corr = at_det[0] if at_det else min(corr_stamped, key=folder_model._age_key)
    if corr is None:
        corr = _by_id().get(corr_det)
    if corr is None:
        root_same = folder_model._same_name_candidates(working, None, "Correspondance")
        if root_same:
            corr = root_same[0]
    if corr is None:
        corr = _apply_folder_create(
            corr_det,
            {
                "id": corr_det,
                "dossier_id": dossier_id,
                "name": "Correspondance",
                "parent_folder_id": None,
                "order": 0,
                "system_role": folder_model.SYSTEM_ROLE_CORRESPONDANCE,
            },
        )
    else:
        role_cur = corr.get("system_role") or ""
        if role_cur and role_cur != folder_model.SYSTEM_ROLE_CORRESPONDANCE:
            plan.blocked.append(("correspondance", "conflict"))
            plan.resulting_folders = working
            return plan
        if role_cur != folder_model.SYSTEM_ROLE_CORRESPONDANCE:
            corr = _apply_folder_update(
                corr["id"], {"system_role": folder_model.SYSTEM_ROLE_CORRESPONDANCE}
            )
            plan.adopted_correspondance = True
    corr_id = corr["id"]

    # 2. Rename Interne -> Travaux in place
    interne_det = folder_model.node_folder_id(dossier_id, "interne")
    interne_stamped = [f for f in working if f.get("system_role") == folder_model.SYSTEM_ROLE_INTERNE]
    interne = None
    if interne_stamped:
        at_det = [f for f in interne_stamped if f["id"] == interne_det]
        interne = at_det[0] if at_det else min(interne_stamped, key=folder_model._age_key)
    if interne is None:
        interne = _by_id().get(interne_det)
    if interne is not None and _fold(interne.get("name")) == "interne":
        parent_id = interne.get("parent_folder_id") or None
        if folder_model._name_taken(working, parent_id, "Travaux", exclude_id=interne["id"]):
            plan.blocked.append(("travaux", "duplicate"))
        else:
            _apply_folder_update(interne["id"], {"name": "Travaux"})
            plan.renamed_interne = True

    # 3. Locate legacy Autres
    autres_det = _legacy_autres_id(dossier_id)
    autres_candidates = [
        f
        for f in working
        if f.get("system_role") == "autres" or f["id"] == autres_det
    ]
    autres = (
        next((f for f in autres_candidates if f["id"] == autres_det), None)
        or (min(autres_candidates, key=folder_model._age_key) if autres_candidates else None)
    )
    autres_id = autres["id"] if autres is not None else None

    # Locate Procédures (parent of legacy Engagements)
    proc_det = folder_model.node_folder_id(dossier_id, "procedures")
    proc = _by_id().get(proc_det) or next(
        (
            f
            for f in sorted(working, key=folder_model._age_key)
            if not f.get("parent_folder_id") and _fold(f.get("name")) == "procédures"
        ),
        None,
    )
    proc_id = proc["id"] if proc is not None else None

    # 4. Relocate Reçus du portail, Documents du client, Engagements under Correspondance
    portail_det = folder_model.node_folder_id(dossier_id, "portail")
    portail = folder_model._role_holders(working).get(folder_model.SYSTEM_ROLE_PORTAIL) or _by_id().get(portail_det)
    doc_client_det = folder_model.node_folder_id(dossier_id, "documents_client")
    doc_client = _by_id().get(doc_client_det)
    if doc_client is None and autres_id:
        under_autres = [
            f
            for f in sorted(working, key=folder_model._age_key)
            if (f.get("parent_folder_id") or None) == autres_id
            and _fold(f.get("name")) == "documents du client"
        ]
        if under_autres:
            doc_client = under_autres[0]

    engagements_det = folder_model.node_folder_id(dossier_id, "engagements")
    engagements = _by_id().get(engagements_det)
    if engagements is None and proc_id:
        under_proc = [
            f
            for f in sorted(working, key=folder_model._age_key)
            if (f.get("parent_folder_id") or None) == proc_id
            and _fold(f.get("name")) == "engagements"
        ]
        if under_proc:
            engagements = under_proc[0]

    for key, label, target_f in (
        ("portail", folder_model.PORTAL_FOLDER_NAME, portail),
        ("documents_client", "Documents du client", doc_client),
        ("engagements", "Engagements", engagements),
    ):
        if target_f is None:
            continue
        updates: dict = {}
        if key == "portail" and target_f.get("system_role") != folder_model.SYSTEM_ROLE_PORTAIL:
            if target_f.get("system_role"):
                plan.blocked.append((key, "conflict"))
                continue
            updates["system_role"] = folder_model.SYSTEM_ROLE_PORTAIL
        if (target_f.get("parent_folder_id") or None) != corr_id:
            reason = _can_place_under(target_f, corr_id)
            if reason is not None:
                plan.blocked.append((key, reason))
                target_f = None
            else:
                updates["parent_folder_id"] = corr_id
                plan.moved_folders.append(label)
        if target_f is not None and updates:
            updated = _apply_folder_update(target_f["id"], updates)
            if key == "documents_client":
                doc_client = updated

    # 5. Handle stray documents and custom subfolders sitting directly in Autres
    if autres_id is not None:
        stray_docs = [d for d in docs_working if d.get("folder_id") == autres_id]
        portail_id = portail["id"] if portail is not None else ""
        doc_client_id_existing = doc_client["id"] if doc_client is not None else ""
        remaining_subs = [
            f
            for f in working
            if (f.get("parent_folder_id") or None) == autres_id
            and f["id"] not in {portail_id, doc_client_id_existing}
        ]
        if stray_docs or remaining_subs:
            # Ensure Documents du client exists under Correspondance
            dest_dc = next(
                (
                    f
                    for f in working
                    if (f.get("parent_folder_id") or None) == corr_id
                    and (f["id"] == doc_client_det or _fold(f.get("name")) == "documents du client")
                ),
                None,
            )
            if dest_dc is None:
                if folder_model._name_taken(working, corr_id, "Documents du client"):
                    plan.blocked.append(("documents_client", "duplicate"))
                else:
                    dest_dc = _apply_folder_create(
                        doc_client_det,
                        {
                            "id": doc_client_det,
                            "dossier_id": dossier_id,
                            "name": "Documents du client",
                            "parent_folder_id": corr_id,
                            "order": 0,
                            "system_role": "",
                        },
                    )
            if dest_dc is not None:
                dest_dc_id = dest_dc["id"]
                for d in stray_docs:
                    d["folder_id"] = dest_dc_id
                    dname = str(d.get("display_name") or d.get("filename") or d["id"])
                    plan.doc_writes.append(
                        _DocWrite(d["id"], dname, {"folder_id": dest_dc_id})
                    )
                    plan.moved_docs.append((d["id"], dname))
                for sub in remaining_subs:
                    reason = _can_place_under(sub, dest_dc_id)
                    if reason is not None:
                        plan.blocked.append((f"sous-dossier:{sub['name']}", reason))
                    else:
                        _apply_folder_update(sub["id"], {"parent_folder_id": dest_dc_id})
                        plan.moved_folders.append(str(sub.get("name") or sub["id"]))

        # 6. Delete Autres only if completely empty of remaining folders and documents
        leftover_folders = [
            f for f in working if (f.get("parent_folder_id") or None) == autres_id
        ]
        leftover_docs = [d for d in docs_working if d.get("folder_id") == autres_id]
        if not leftover_folders and not leftover_docs:
            working[:] = [f for f in working if f["id"] != autres_id]
            plan.folder_writes.append(_FolderWrite("delete", autres_id))
            plan.deleted_autres = autres

    plan.resulting_folders = working
    return plan


def _apply_migration(dossier_id: str) -> MigrationPlan:
    @firestore.transactional
    def _tx(transaction) -> MigrationPlan:
        folders = _read_dossier_folders(dossier_id, transaction=transaction)
        documents = _read_dossier_documents(dossier_id, transaction=transaction)
        plan = _plan_migration(dossier_id, folders, documents)
        if not plan.has_writes:
            return plan
        now = datetime.now(timezone.utc)
        for fw in plan.folder_writes:
            ref = db.collection(folder_model.COLLECTION).document(fw.folder_id)
            if fw.kind == "create":
                transaction.create(ref, {**fw.fields, **provenance.create_fields(now)})
            elif fw.kind == "update":
                transaction.update(ref, {**fw.fields, **provenance.update_fields(now)})
            elif fw.kind == "delete":
                transaction.delete(ref)
        for dw in plan.doc_writes:
            ref = db.collection("documents").document(dw.doc_id)
            transaction.update(ref, {**dw.fields, **provenance.update_fields(now)})
        return plan

    committed = _tx(db.transaction())
    for fw in committed.folder_writes:
        provenance.note_commit(folder_model.COLLECTION, fw.folder_id)
    for dw in committed.doc_writes:
        provenance.note_commit("documents", dw.doc_id)
    if committed.deleted_autres is not None:
        record_deletion(
            "folder",
            committed.deleted_autres["id"],
            dossier_id=dossier_id,
            title=str(committed.deleted_autres.get("name") or "Autres"),
            status="migration_arborescence",
        )
    return committed


def _parse_statuts(raw: Optional[str]) -> tuple[Optional[set], list[str]]:
    if raw is None:
        return None, []
    wanted = {
        unicodedata.normalize("NFC", s).strip().lower()
        for s in raw.split(",")
        if s.strip()
    }
    unknown = sorted(s for s in wanted if s not in VALID_STATUSES)
    if not wanted or unknown:
        return None, [
            "Statut inconnu : " + (", ".join(unknown) or "(aucun)")
            + ". Statuts valides : " + ", ".join(VALID_STATUSES) + "."
        ]
    return wanted, []


def _treat(dossier: dict, apply: bool) -> dict:
    did = dossier["id"]
    try:
        folders = _read_dossier_folders(did)
        documents = _read_dossier_documents(did)
    except Exception:
        return {"errors": [folder_model.READ_ERROR]}

    planned_mig = _plan_migration(did, folders, documents)
    if apply and planned_mig.has_writes:
        try:
            mig = _apply_migration(did)
        except Exception as exc:
            return {"errors": [f"Migration échouée ({type(exc).__name__})."]}
    else:
        mig = planned_mig

    if apply:
        tree_report, tree_errors = folder_model.ensure_default_tree(did, relocate=True)
        if tree_report is None:
            return {"errors": tree_errors or [folder_model.CREATE_ERROR]}
    else:
        tree_report = folder_model.plan_default_tree_from(
            did, mig.resulting_folders, relocate=True
        )

    blocked = list(mig.blocked) + list(tree_report.blocked)
    return {
        "mig": mig,
        "tree": tree_report,
        "blocked": blocked,
        "errors": [],
    }


def _project() -> str:
    project = getattr(db, "project", None)
    return project if isinstance(project, str) else ""


def main(argv: list[str]) -> int:
    _safe_console()
    parser = argparse.ArgumentParser(
        description="Migre l'arborescence des dossiers vers 4 racines (Mandat, Procédures, Correspondance, Travaux)."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Simulation (défaut).")
    mode.add_argument("--apply", action="store_true", help="Écrit la migration.")
    parser.add_argument("--dossier", metavar="ID", help="Ne traiter que ce dossier.")
    parser.add_argument("--statuts", metavar="S1,S2", help="Statuts séparés par des virgules.")
    args = parser.parse_args(argv)

    statuts, errors = _parse_statuts(args.statuts)
    if errors:
        print(f"[ECHEC] {errors[0]}")
        return 1

    project = _project()
    if project:
        print(f"Projet Firestore : {project}")
    if _ENV_PATH:
        print(f"Fichier .env lu : {_ENV_PATH}")

    try:
        dossiers = _read_dossiers((args.dossier or "").strip() or None)
    except LookupError:
        print("[ECHEC] Dossier introuvable — rien n'a été écrit.")
        return 1
    except Exception as exc:
        print(f"[ECHEC] Lecture des dossiers impossible ({type(exc).__name__}) — rien n'a été écrit.")
        return 1

    if not dossiers:
        if statuts is None:
            print("[ECHEC] Aucun dossier lu — vérifiez le projet visé (GOOGLE_CLOUD_PROJECT).")
            return 1
        print("[!] Aucun dossier lu.")
    if statuts is not None:
        dossiers = [d for d in dossiers if d["status"] in statuts]
    dossiers.sort(key=lambda d: (d["ref"], d["id"]))

    apply = bool(args.apply)
    print("ÉCRITURE" if apply else "SIMULATION — ce que --apply ferait ; rien n'est écrit")

    treated = failed = blocked_total = moved_docs_total = 0
    for dossier in dossiers:
        res = _treat(dossier, apply)
        if res["errors"]:
            failed += 1
            print(f"  [ECHEC] {dossier['ref']} : {' '.join(res['errors'])}")
            continue
        treated += 1
        mig: MigrationPlan = res["mig"]
        tree: folder_model.TreeReport = res["tree"]
        blocked = res["blocked"]
        blocked_total += len(blocked)
        moved_docs_total += len(mig.moved_docs)

        created = len(tree.created)
        moved_count = len(mig.moved_folders) + len(tree.relocated)
        up_to_date = (
            not mig.has_writes
            and not tree.pending
            and not blocked
        )
        print(
            f"  {dossier['ref']} : renommé Travaux {'oui' if mig.renamed_interne else 'non'}"
            f" · dossiers déplacés {moved_count}"
            f" · fichiers déplacés {len(mig.moved_docs)}"
            f" · Autres supprimé {'oui' if mig.deleted_autres else 'non'}"
            f" · créés {created}"
            f" · bloqués {len(blocked)}"
            + (" (à jour)" if up_to_date else "")
        )
        for doc_id, display_name in mig.moved_docs:
            verb = "déplacé" if apply else "à déplacer"
            print(
                f"      fichier {verb} [{dossier['ref']}] {doc_id} : {display_name} -> Correspondance > Documents du client"
            )
        for key, reason in blocked:
            print(f"      [!] bloqué : {key} ({reason})")

    print()
    print(
        f"Dossiers traités : {treated} · en échec : {failed} · "
        f"fichiers déplacés : {moved_docs_total} · bloqués : {blocked_total}"
    )
    if not apply:
        print("SIMULATION — rien n'a été écrit. Relancez avec --apply pour écrire.")
    return 1 if failed or blocked_total else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
