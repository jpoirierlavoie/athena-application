"""Document management routes — upload, list, detail, edit, delete, download.

Includes folder management routes for hierarchical document organization.
"""

import logging
import uuid
from typing import Optional

from firebase_admin import storage
from google.cloud.exceptions import NotFound
from flask import (
    Blueprint,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.utils import secure_filename

from auth import login_required
from config import Config
from models.audit_event import record_deletion
from security import safe_internal_redirect, sanitize
from pagination import (
    PAGE_SIZE,
    cursor_pagination,
    paginate,
    parse_trail,
    resolve_page,
    total_pages_of,
)
from models.dossier import (
    get_dossier,
    get_dossier_strict,
    list_dossiers,
    list_dossiers_for_picker,
)
from models import document as document_model
from models.document import (
    ALLOWED_EXTENSIONS,
    CATEGORY_CHOICES,
    CATEGORY_LABELS,
    DELETE_NOT_FOUND,
    MAX_FILE_SIZE,
    MOVE_NOT_FOUND,
    VALID_CATEGORIES,
    build_folder_zip_url,
    delete_document,
    format_file_size,
    get_document,
    get_document_strict,
    get_file_icon,
    get_signed_url,
    UPLOAD_DEFAULT_CATEGORY,
    ingest_blob_as_document,
    list_documents,
    move_document,
    move_documents_bulk,
    update_metadata,
    update_analyse,
)
from models import concurrency
from routes import edit_conflict
from routes._helpers import is_htmx, redirect_after_post
from utils import storage_identity
from utils.logging_setup import log_unexpected, sanitize_log_value

logger = logging.getLogger(__name__)
from models.folder import (
    create_folder,
    delete_folder,
    get_folder,
    get_folder_breadcrumb,
    get_folder_tree,
    list_folders,
    move_folder,
    rename_folder,
)

documents_bp = Blueprint("documents", __name__, url_prefix="/documents")

# The only types detail.html renders inline (PDF iframe, image <img>).
# Everything else — ZIP, .eml, .msg included — is served exclusively as
# an attachment through the download route: the inline signed URL is
# simply never minted for them (which also saves an IAM signBlob call).
_PREVIEWABLE_TYPES = {
    "application/pdf",
    "image/jpeg",
    "image/png",
    "image/tiff",
    "image/webp",
    "image/gif",
    "image/bmp",
}


_is_htmx = is_htmx


def _attach_computed_fields(documents: list[dict]) -> None:
    """Attach display helpers to document dicts."""
    for d in documents:
        d["_file_size_fmt"] = format_file_size(d.get("file_size", 0))
        d["_file_icon"] = get_file_icon(d.get("file_type", ""))


def _attach_folder_counts(folders: list[dict], dossier_id: str) -> None:
    """Attach direct and subtree folder counts in one pass (degrades to 0 on error)."""
    from models.folder import is_system_folder, subtree_index

    # Whole-tree read needed for system-folder detection below.
    all_folders: list[dict] = []
    try:
        index = subtree_index(dossier_id, folders_out=all_folders)
    except Exception:
        logger.warning("folder counts unavailable for the browser")
        index = {}
        all_folders = []
    # Fail safe to current-level folders when subtree read fails.
    context = all_folders or folders
    for f in folders:
        counts = index.get(f["id"]) or {}
        f["_item_count"] = counts.get("direct", 0)
        f["_subtree_documents"] = counts.get("documents", 0)
        f["_subtree_folders"] = counts.get("folders", 0)
        # Subtree fingerprint catches concurrent moves into folder before delete.
        f["_subtree_fingerprint"] = counts.get("fingerprint", "")
        # System folders cannot rename (judged across full dossier tree).
        f["_system"] = is_system_folder(f, context)


# ── List / Browser ───────────────────────────────────────────────────────


@documents_bp.route("/")
@login_required
def document_list() -> str:
    """Render the document browser with folder navigation."""
    dossier_id = request.args.get("dossier_id", "").strip()
    folder_id = request.args.get("folder_id", "").strip() or None
    category_filter = request.args.get("category", "").strip()
    search = request.args.get("q", "").strip()
    sort_by = request.args.get("sort", "created_at")
    page = request.args.get("page", 1, type=int)
    lecture_impossible = False
    sans_date = 0
    pagination = None

    # Default browse path uses cursor pagination; search/custom sorts use full read.
    landing = not dossier_id and not search and sort_by not in ("name", "size")

    if landing:
        documents, pagination, lecture_impossible, sans_date = _landing_page(
            category_filter or None)
        folders_list = []
        breadcrumb = []
    elif dossier_id and not search:
        documents = list_documents(
            dossier_id=dossier_id,
            folder_id=folder_id,
            category=category_filter or None,
            sort_by=sort_by,
        )
        folders_list = list_folders(dossier_id, parent_folder_id=folder_id)
        _attach_folder_counts(folders_list, dossier_id)
        breadcrumb = get_folder_breadcrumb(dossier_id, folder_id)
    elif dossier_id and search:
        documents = list_documents(
            dossier_id=dossier_id,
            category=category_filter or None,
            search=search,
            sort_by=sort_by,
        )
        folders_list = []
        breadcrumb = []
    else:
        documents = list_documents(
            dossier_id=None,
            category=category_filter or None,
            search=search or None,
            sort_by=sort_by,
        )
        folders_list = []
        breadcrumb = []

    _attach_computed_fields(documents)

    if not landing:
        documents, pagination = paginate(documents, page)
        pagination["url"] = url_for("documents.document_list")
        pagination["target"] = "#browser-content"
        if folder_id:
            pagination["extra_vals"] = {"folder_id": folder_id}

    ctx = {
        "documents": documents,
        "folders": folders_list,
        "breadcrumb": breadcrumb,
        "dossier_id": dossier_id,
        "folder_id": folder_id,
        "category_filter": category_filter,
        "search": search,
        "sort_by": sort_by,
        "category_labels": CATEGORY_LABELS,
        "valid_categories": VALID_CATEGORIES,
        "pagination": pagination,
        "erreur": sanitize(request.args.get("erreur", ""), max_length=300),
        "message": sanitize(request.args.get("message", ""), max_length=300),
        "lecture_impossible": lecture_impossible,
        "sans_date": sans_date,
        "retry_url": url_for("documents.document_list",
                             category=category_filter or None),
    }

    if _is_htmx():
        return render_template("documents/_browser.html", **ctx)

    # Fail-open dossier selector (displays unavailable instead of empty on read error).
    try:
        ctx["dossiers"] = list_dossiers_for_picker()
    except Exception:
        log_unexpected("document_list: dossier picker read failed")
        ctx["dossiers"] = None
    return render_template("documents/list.html", **ctx)


def _landing_page(category: Optional[str]) -> tuple:
    """Fetch cursor-paginated landing page (strict page read, fail-open totals)."""
    cursor = request.args.get("cursor", "") or None
    trail = parse_trail(request.args.get("trail", ""))
    total = document_model.count_documents_page(category)
    page_no, page_offset = resolve_page(
        request.args.get("page", type=int),
        total_pages_of(total),
        has_cursor=bool(cursor),
    )
    if page_offset:
        # Reset cursor trail on direct page leap.
        cursor, trail = None, []
    try:
        documents, next_cursor = document_model.list_documents_page(
            category=category, limit=PAGE_SIZE, cursor=cursor,
            offset=page_offset)
    except Exception:
        log_unexpected("document_list: landing page read failed")
        return [], None, True, 0
    # Count unordered documents (missing created_at) when both counts exist.
    everything = document_model.count_documents_unordered(category)
    sans_date = (everything - total
                 if total is not None and everything is not None
                 and everything > total else 0)
    pagination = cursor_pagination(
        cursor=cursor,
        trail=trail,
        next_cursor=next_cursor,
        url=url_for("documents.document_list"),
        target="#browser-content",
        page=page_no,
        total=total,
    )
    return documents, pagination, False, sans_date


# ── Detail ────────────────────────────────────────────────────────────────


@documents_bp.route("/<document_id>")
@login_required
def document_detail(document_id: str) -> str:
    """Render the document detail/viewer page."""
    doc = get_document(document_id)
    if not doc:
        # Forward ?erreur= to browser list when detail cannot display the document.
        erreur = sanitize(request.args.get("erreur", ""), max_length=300)
        return redirect(url_for("documents.document_list",
                                erreur=erreur or None))

    doc["_file_size_fmt"] = format_file_size(doc.get("file_size", 0))
    doc["_file_icon"] = get_file_icon(doc.get("file_type", ""))

    if doc.get("file_type", "") in _PREVIEWABLE_TYPES:
        signed_url = get_signed_url(document_id)
    else:
        signed_url = None

    # Folder breadcrumb for context
    dossier_id = doc.get("dossier_id", "")
    folder_breadcrumb = get_folder_breadcrumb(dossier_id, doc.get("folder_id"))

    # Folder tree for the move modal
    folder_tree = get_folder_tree(dossier_id) if dossier_id else []

    # Fail-open analysis audit log (display history only).
    analyses = document_model.list_analyses(document_id)

    linked_hearing = None
    if doc.get("hearing_id"):
        from models.hearing import get_hearing
        cand_hearing = get_hearing(doc["hearing_id"])
        if (
            cand_hearing
            and dossier_id
            and (cand_hearing.get("dossier_id") or "") == dossier_id
        ):
            linked_hearing = cand_hearing

    return render_template(
        "documents/detail.html",
        analyses=analyses,
        document=doc,
        linked_hearing=linked_hearing,
        # Derived analysis category shown as hint when differing from lawyer choice.
        categorie_suggeree=document_model.analysis_category_divergence(doc),
        erreur=sanitize(request.args.get("erreur", ""), max_length=300),
        signed_url=signed_url,
        category_labels=CATEGORY_LABELS,
        folder_breadcrumb=folder_breadcrumb,
        folder_tree=folder_tree,
        return_to=safe_internal_redirect(request.args.get("return_to"), ""),
    )


# ── Download ──────────────────────────────────────────────────────────────


@documents_bp.route("/<document_id>/download")
@login_required
def document_download(document_id: str) -> str:
    """Redirect to a signed download URL."""
    signed_url = get_signed_url(document_id, download=True)
    if not signed_url:
        return redirect(url_for("documents.document_list"))
    return redirect(signed_url)


@documents_bp.route("/zip")
@login_required
def folder_zip():
    """Compose le zip du dossier de classement courant dans GCS puis
    redirige vers l'URL signée (les octets ne transitent jamais par
    l'application — plafond de 32 Mo par réponse). Sans folder_id :
    tout le dossier."""
    dossier_id = request.args.get("dossier_id", "").strip()
    folder_id = request.args.get("folder_id", "").strip() or None
    if not dossier_id:
        return redirect(url_for("documents.document_list"))
    try:
        uid = storage_identity.request_uid()
    except storage_identity.StorageIdentityUnavailable as exc:
        url, errors = None, [storage_identity.public_message(exc)]
    else:
        url, errors = build_folder_zip_url(dossier_id, folder_id, uid)
    if not url:
        return redirect(url_for(
            "documents.document_list",
            dossier_id=dossier_id, folder_id=folder_id or "",
            erreur=" ".join(errors) or "Archive impossible.",
        ))
    return redirect(url)


# ── Upload ────────────────────────────────────────────────────────────────

# Single message config key for uncertain upload finalizations.
UPLOAD_UNCERTAIN = (
    "Le versement n'a pas pu être confirmé : vérifiez la liste des "
    "documents du dossier ; s'il n'y figure pas, retirez-le de cette "
    "liste (×) et ajoutez-le de nouveau."
)
# Read failures fail closed (503) rather than pretending absence.
STAGED_READ_FAILED = "Lecture du fichier téléversé impossible. Réessayez."
DOSSIER_READ_FAILED = "Lecture du dossier impossible. Réessayez."


@documents_bp.route("/upload", methods=["GET"])
@login_required
def document_upload_form() -> str:
    """Render the upload form."""
    dossier_id = request.args.get("dossier_id", "").strip()
    folder_id = request.args.get("folder_id", "").strip() or None
    dossier = get_dossier(dossier_id) if dossier_id else None

    # Folder breadcrumb for context
    folder_breadcrumb = []
    if dossier_id and folder_id:
        folder_breadcrumb = get_folder_breadcrumb(dossier_id, folder_id)

    return render_template(
        "documents/upload.html",
        dossier=dossier,
        dossiers=list_dossiers(),
        # CHOICES omits legacy procès_verbal at upload while keeping existing labels.
        category_choices=CATEGORY_CHOICES,
        folder_id=folder_id,
        folder_breadcrumb=folder_breadcrumb,
        errors=[],
        # Validate return_to at render time before JS assigns window.location.
        return_to=safe_internal_redirect(
            request.args.get("return_to", ""), ""
        ),
        # CSP: pass server config as JSON script tag.
        televersement_config={"incertain": UPLOAD_UNCERTAIN},
    )


def _upload_metadata(donnees: dict) -> dict:
    """The upload form's metadata, as both upload endpoints read it — one
    builder, so the session-open check judges exactly what the
    finalization will write (the folder aside: it needs a read)."""
    tags_raw = str(donnees.get("tags") or "")
    return {
        "category": str(donnees.get("category") or "autre").strip(),
        "tags": [t.strip() for t in tags_raw.split(",") if t.strip()],
        "display_name": str(donnees.get("display_name") or "").strip(),
        # The document's OWN date (PV, jugement…) — optional, distinct
        # from the upload instant.
        "document_date": str(donnees.get("document_date") or "").strip(),
        "hearing_id": str(donnees.get("hearing_id") or "").strip() or None,
    }


def _check_upload_hearing(hearing_id: Optional[str], dossier_id: str) -> Optional[tuple[dict, int]]:
    """Validate optional *hearing_id* against *dossier_id* using a strict read."""
    if not hearing_id:
        return None
    if not document_model.is_addressable_id(hearing_id):
        return {"erreur": "Événement du calendrier invalide."}, 422
    from models.hearing import get_hearing_strict
    try:
        hearing = get_hearing_strict(hearing_id)
    except Exception as exc:
        log_unexpected(
            "documents: hearing unreadable",
            exc_info=False,
            hearing_id=sanitize_log_value(hearing_id),
            error_type=type(exc).__name__,
        )
        return {"erreur": "Lecture de l'événement du calendrier impossible. Réessayez."}, 503
    if hearing is None:
        return {"erreur": "Événement du calendrier introuvable."}, 422
    if not dossier_id or (hearing.get("dossier_id") or "") != dossier_id:
        return {"erreur": "Ce document n'appartient pas au même dossier que l'événement."}, 422
    return None


@documents_bp.route("/api/televersement", methods=["POST"])
@login_required
def api_televersement():
    """Open resumable GCS upload session under staging/{uid}/ (200 MB limit; bypasses 32 MB App Engine cap)."""
    donnees = request.get_json(silent=True) or {}
    nom = str(donnees.get("name") or "")
    try:
        size = int(donnees.get("size"))
    except (TypeError, ValueError):
        size = -1

    ext = "." + nom.rsplit(".", 1)[1].lower() if "." in nom else ""
    if ext not in ALLOWED_EXTENSIONS:
        return jsonify({"erreur": (
            f"Type de fichier non autorisé. Formats acceptés : "
            f"{document_model._ACCEPTED_FORMATS_LABEL}."
        )}), 422
    if size <= 0 or size > MAX_FILE_SIZE:
        return jsonify({
            "erreur": "Chaque fichier doit faire entre 1 octet et 200 Mo."
        }), 422
    # Pre-validate submitted form metadata before starting upload when present.
    erreurs_meta = document_model.record_metadata_errors(
        _upload_metadata(donnees)
    )
    if erreurs_meta:
        return jsonify({"erreur": " ".join(erreurs_meta)}), 422

    hearing_err = _check_upload_hearing(
        str(donnees.get("hearing_id") or "").strip() or None,
        str(donnees.get("dossier_id") or "").strip(),
    )
    if hearing_err:
        payload, code = hearing_err
        return jsonify(payload), code

    # Browser MIME is untrusted; bytes are sniffed on finalization.
    ct = "".join(
        c for c in str(donnees.get("content_type") or "")
        if 32 <= ord(c) < 127
    )[:100] or "application/octet-stream"
    try:
        user_id = storage_identity.request_uid()
    except storage_identity.StorageIdentityUnavailable as exc:
        return jsonify({"erreur": storage_identity.public_message(exc)}), 503
    printable = "".join(ch for ch in nom if ch.isprintable())
    safe = secure_filename(printable) or "document"
    objet = f"staging/{user_id}/{uuid.uuid4()}/{safe}"
    # Force https CORS origin in prod (upstream TLS terminates without ProxyFix).
    scheme = "https" if Config.ENV == "production" else (request.scheme or "http")
    try:
        blob = storage.bucket().blob(objet)
        # Enforce size ceiling and CORS origin on the resumable upload session.
        url = blob.create_resumable_upload_session(
            content_type=ct, size=size, origin=f"{scheme}://{request.host}",
        )
    except Exception:
        logger.exception("documents: resumable-session open failed")
        return jsonify({
            "erreur": "Erreur lors de l'ouverture du téléversement. Réessayez."
        }), 503
    return jsonify({"url": url, "objet": objet})


@documents_bp.route("/api/finaliser", methods=["POST"])
@login_required
def api_finaliser():
    """Verify staged bytes, ingest to canonical storage, and consume staging except on uncertain 503."""
    donnees = request.get_json(silent=True) or {}
    objet = str(donnees.get("objet") or "")
    nom = str(donnees.get("name") or "").strip() or "document"
    dossier_id = str(donnees.get("dossier_id") or "").strip()

    try:
        user_id = storage_identity.request_uid()
    except storage_identity.StorageIdentityUnavailable as exc:
        return jsonify({"erreur": storage_identity.public_message(exc)}), 503
    if not objet.startswith(f"staging/{user_id}/"):
        # Restrict to caller's staging/{uid}/{uuid4}/{name}; UUIDv4 reserves document id.
        return jsonify({"erreur": "Requête invalide."}), 400
    # Validate staging/{uid}/{uuid4}/{name}; UUIDv4 reserves document id for idempotency.
    segments = objet.split("/")
    if (len(segments) != 4 or not segments[3]
            or not document_model.is_canonical_uuid4(segments[2])):
        return jsonify({"erreur": "Requête invalide."}), 400
    document_id = segments[2]
    # Strict dossier read avoids mistaking outages for missing selection.
    if not document_model.is_addressable_id(dossier_id):
        return jsonify({"erreur": "Veuillez sélectionner un dossier."}), 422
    try:
        dossier = get_dossier_strict(dossier_id)
    except Exception as exc:
        log_unexpected("documents: dossier unreadable", exc_info=False,
                       dossier_id=sanitize_log_value(dossier_id),
                       error_type=type(exc).__name__)
        return jsonify({"erreur": DOSSIER_READ_FAILED}), 503
    if dossier is None:
        return jsonify({"erreur": "Veuillez sélectionner un dossier."}), 422

    hearing_err = _check_upload_hearing(
        str(donnees.get("hearing_id") or "").strip() or None,
        dossier_id,
    )
    if hearing_err:
        payload, code = hearing_err
        return jsonify(payload), code

    try:
        blob = storage.bucket().blob(objet)
        blob.reload()
    except NotFound as exc:
        # Strict check on reserved id makes replayed finalizations idempotent.
        try:
            deja = get_document_strict(document_id)
        except Exception as read_exc:
            log_unexpected("documents: reserved document unreadable",
                           exc_info=False,
                           document_id=sanitize_log_value(document_id),
                           error_type=type(read_exc).__name__)
            # Uncertain outcome returns 503 so upload page retries once idempotently.
            return jsonify({"erreur": UPLOAD_UNCERTAIN, "incertain": True}), 503
        if deja and deja.get("dossier_id") == dossier_id:
            return jsonify({"ok": True, "document_id": deja["id"]})
        # Log exception class only (error text contains staging filename).
        logger.error("documents: staging blob reload failed: %s",
                     type(exc).__name__)
        return jsonify({
            "erreur": "Fichier téléversé introuvable. Réessayez."
        }), 422
    except Exception as exc:
        # Read failure leaves staging object untouched (503, error class only).
        logger.error("documents: staging blob reload failed: %s",
                     type(exc).__name__)
        return jsonify({"erreur": STAGED_READ_FAILED}), 503

    metadata = {
        **_upload_metadata(donnees),
        "folder_id": str(donnees.get("folder_id") or "").strip() or None,
    }
    document, errors = ingest_blob_as_document(
        blob,
        dossier_id,
        dossier.get("file_number", ""),
        nom,
        metadata,
        user_id,
        document_id=document_id,
        # Preserve lawyer choice when category differs from upload default.
        lawyer_set_category=(
            metadata.get("category") != UPLOAD_DEFAULT_CATEGORY),
    )
    if document is None and concurrency.is_outcome_uncertain(errors):
        # Keep staging object on uncertain 503 commit so one retry settles idempotently.
        return jsonify({"erreur": UPLOAD_UNCERTAIN, "incertain": True}), 503
    if document is None and concurrency.READ_UNAVAILABLE_ERROR in errors:
        return jsonify({"erreur": concurrency.READ_UNAVAILABLE_ERROR}), 503
    try:
        blob.delete()
    except Exception:
        logger.warning("documents: staging cleanup failed")
    if errors or document is None:
        return jsonify({
            "erreur": " ".join(errors) or "Téléversement impossible."
        }), 422
    return jsonify({"ok": True, "document_id": document["id"]})


# ── Edit metadata ─────────────────────────────────────────────────────────


def _analyse_form_context() -> dict:
    """Les vocabulaires FERMÉS que le formulaire d'analyse propose.

    Ils viennent des modules PURS (`utils/analyse_taxonomies`,
    `utils/analyse_protection`), jamais d'un littéral recopié : le juriste
    choisit exactement dans la table que le code valide, et une entrée
    ajoutée à la table paraît au formulaire sans qu'on y touche.
    """
    from utils import analyse_protection as prot
    from utils import analyse_taxonomies as tax

    sous_natures = sorted(
        (
            {
                "code": code,
                "libelle": entree.libelle,
                "nature": entree.nature,
                "famille": entree.famille,
            }
            for code, entree in tax.SOUS_NATURES.items()
        ),
        key=lambda r: (r["famille"], r["libelle"]),
    )
    return {
        "analyse_sous_natures": sous_natures,
        "analyse_privileges": [
            {"code": code, "libelle": getattr(p, "portee", "") or code,
             "niveau": getattr(p, "niveau", None)}
            for code, p in prot.PRIVILEGES.items()
        ],
        "analyse_niveaux": [
            (n, tax.NIVEAU_LABELS.get(n, str(n))) for n in (0, 1, 2, 3)
        ],
        "analyse_moyens_preuve": [
            (code, libelle, ancrage)
            for code, (libelle, ancrage) in tax.MOYENS_PREUVE.items()
        ],
        "analyse_qualifications": [
            (code, libelle, ancrage)
            for code, (libelle, ancrage) in tax.QUALIFICATIONS_ECRIT.items()
        ],
        "analyse_qualites": list(tax.QUALITES_RECONNAISSANCE),
    }


def _analyse_from_form(f) -> dict:
    """Ce que le formulaire porte de l'analyse, champ par champ.

    Tout est TOUJOURS porté quand la section est présente — un champ vidé
    efface, comme la date du document et les notes internes. C'est ce qui
    permet de retirer une mention que l'analyse avait inventée.
    """
    from models.document import (
        _ANALYSE_BOOLEENS, _ANALYSE_LISTES, _ANALYSE_TEXTES,
    )

    champs: dict = {
        "sous_nature": f.get("analyse_sous_nature", "").strip(),
        "privileges": f.getlist("analyse_privileges"),
        "niveau_protection": f.get("analyse_niveau_protection", "").strip(),
    }
    for cle in _ANALYSE_TEXTES:
        champs[cle] = f.get(f"analyse_{cle}", "").strip()
    for cle in _ANALYSE_LISTES:
        champs[cle] = f.get(f"analyse_{cle}", "").strip()
    for cle in _ANALYSE_BOOLEENS:
        champs[cle] = f.get(f"analyse_{cle}") == "1"
    return champs


@documents_bp.route("/<document_id>/edit")
@login_required
def document_edit(document_id: str) -> str:
    """Render the metadata edit form."""
    doc = get_document(document_id)
    if not doc:
        return redirect(url_for("documents.document_list"))

    return render_template(
        "documents/edit.html",
        document=doc,
        category_labels=CATEGORY_LABELS,
        errors=[],
        return_to=safe_internal_redirect(request.args.get("return_to"), ""),
        **_analyse_form_context(),
    )


def _analyse_for_display(champs: dict) -> dict:
    """The submitted analysis, in the SHAPE the form renders from.

    ``_analyse_from_form`` hands the model what the model parses — the four
    list fields as comma-separated strings, the level as a string. The form
    renders from the stored shape (lists joined, the level compared with an
    int), so a re-render fed the raw submission would print « A, ,, B » and
    lose the selected level. A refused save must show what was typed.
    """
    from models.document import _ANALYSE_LISTES

    shown = dict(champs)
    for cle in _ANALYSE_LISTES:
        brut = shown.get(cle)
        if isinstance(brut, str):
            shown[cle] = [x.strip() for x in brut.split(",") if x.strip()]
    niveau = str(shown.get("niveau_protection") or "").strip()
    shown["niveau_protection"] = int(niveau) if niveau.isdigit() else None
    return shown


def _metadata_for_display(data: dict) -> dict:
    """The submitted metadata, in the shape the form renders from — the
    date input submits a string, and the form calls ``strftime`` on it."""
    from models.document import _coerce_document_date

    return {**data,
            "document_date": _coerce_document_date(data.get("document_date"))}


# The banner's outcome when the metadata write committed and only the
# analysis — the SECOND of the form's two writes — was refused.
_ANALYSE_NOT_SAVED = (
    "Les renseignements de base ont été enregistrés, mais pas l'analyse : "
    "vos valeurs d'analyse sont conservées ci-dessous."
)
# The same fact when the analysis was refused for a FIELD (no banner then:
# the error list says why, and this line says what did land).
_METADATA_SAVED_ANALYSE_REFUSED = (
    "Les renseignements de base ont été enregistrés ; l'analyse ne l'a pas "
    "été, pour la raison ci-dessous — vos valeurs d'analyse sont conservées."
)
_ANALYSE_WITHOUT_SUB_NATURE = (
    "Choisissez une sous-nature pour enregistrer une analyse : les autres "
    "champs d'analyse en dépendent, et ils n'ont pas été enregistrés."
)

# The two analysis fields rendered as a <textarea>; every other text field
# is an <input type="text">, whose value the browser posts WITHOUT line
# breaks (the HTML value sanitization algorithm strips them).
_ANALYSE_TEXTAREAS = ("resume", "dispositif")


def _form_text(key: str, value: object) -> str:
    """*value* as the edit form round-trips it: CRLF folded, a text input's
    line breaks dropped, outer whitespace stripped."""
    text = str(value if value is not None else "")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if key not in _ANALYSE_TEXTAREAS:
        text = text.replace("\n", "")
    return text.strip()


def _analyse_changes(stored: dict, champs: dict) -> dict:
    """Return submitted analysis fields that differ from stored values (pure)."""
    from models.document import _ANALYSE_BOOLEENS, _ANALYSE_LISTES

    changes: dict = {}
    for key, value in champs.items():
        if key == "privileges":
            if set(value or []) != set(stored.get("privileges") or []):
                changes[key] = value
        elif key == "niveau_protection":
            text = str(value or "").strip()
            submitted = int(text) if text.isdigit() else (text or None)
            if submitted != stored.get("niveau_protection"):
                changes[key] = value
        elif key in _ANALYSE_LISTES:
            shown = ", ".join(str(x) for x in (stored.get(key) or []))
            if _form_text(key, value) != _form_text(key, shown):
                changes[key] = value
        elif key in _ANALYSE_BOOLEENS:
            if bool(value) != bool(stored.get(key)):
                changes[key] = value
        elif _form_text(key, value) != _form_text(key, stored.get(key)):
            changes[key] = value
    return changes


@documents_bp.route("/<document_id>/edit", methods=["POST"])
@login_required
def document_update(document_id: str) -> str:
    """Handle metadata and analysis edits via chained etags; write analysis only on changes."""
    f = request.form
    tags_raw = f.get("tags", "").strip()
    return_to = safe_internal_redirect(f.get("return_to"), "")
    expected = edit_conflict.submitted_etag()

    data = {
        "display_name": f.get("display_name", "").strip(),
        "category": f.get("category", "autre").strip(),
        "tags": [t.strip() for t in tags_raw.split(",") if t.strip()] if tags_raw else [],
        # Carried by presence so an emptied input clears the stored field.
        "notes_internes": f.get("notes_internes", "").strip(),
        "document_date": f.get("document_date", "").strip(),
    }
    # analyse_presente distinguishes closed section from explicitly cleared fields.
    champs = (
        _analyse_from_form(f) if f.get("analyse_presente") == "1" else None
    )

    saved, errors, metadata_written = update_metadata(
        document_id, data, expected_etag=expected
    )
    # Chain analysis write onto the etag returned by the metadata write.
    form_etag = (
        concurrency.etag_of(saved)
        if saved is not None and expected is not None else expected
    )

    # Write analysis only when edited (update_analyse confirms and logs whatever it saves).
    analyse_refused = False
    if saved is not None and champs is not None:
        stored = saved.get("analyse") or {}
        changes = _analyse_changes(stored, champs)
        if changes and (stored.get("sous_nature") or "sous_nature" in changes):
            _, erreurs_analyse = update_analyse(
                document_id, changes, par=_signer(),
                expected_etag=form_etag,
            )
            errors = erreurs_analyse or []
        elif changes:
            # Values typed into the analysis of a document never analysed,
            # without the sub-nature everything else derives from.
            errors = [_ANALYSE_WITHOUT_SUB_NATURE]
        analyse_refused = bool(errors)

    if errors:
        errors, conflict, etag = edit_conflict.resolve_refusal(
            errors,
            submitted=form_etag,
            reread=lambda: get_document(document_id),
            compare_url=url_for(
                "documents.document_detail", document_id=document_id
            ),
            # Exactly what was saved: the metadata write committed only
            # when it CHANGED something — a save that changed nothing
            # wrote nothing, and « enregistrés » would be false.
            outcome=(
                _ANALYSE_NOT_SAVED if metadata_written
                else edit_conflict.NOTHING_SAVED
            ),
        )
        if analyse_refused and metadata_written and conflict is None:
            errors = [_METADATA_SAVED_ANALYSE_REFUSED] + errors
        existing = get_document(document_id) or {}
        existing.update(_metadata_for_display(data))
        if champs is not None:
            existing["analyse"] = {
                **(existing.get("analyse") or {}),
                **_analyse_for_display(champs),
            }
        existing["etag"] = etag
        return render_template(
            "documents/edit.html",
            document=existing,
            category_labels=CATEGORY_LABELS,
            errors=errors,
            conflict=conflict,
            return_to=return_to,
            **_analyse_form_context(),
        )

    return redirect_after_post(return_to or url_for(
        "documents.document_detail", document_id=document_id))


# ── Move document ─────────────────────────────────────────────────────────


_MOVE_STALE = (
    "Ce document a été modifié depuis l'affichage de la page — reclassé ou "
    "renommé ailleurs, par exemple par le connecteur. Il n'a PAS été "
    "déplacé : vérifiez son dossier de classement ci-dessous, puis "
    "déplacez-le de nouveau."
)


@documents_bp.route("/<document_id>/move", methods=["POST"])
@login_required
def document_move(document_id: str) -> str:
    """Move a document to a different folder with strict read and etag check (Rule 8 redirects)."""
    try:
        doc = get_document_strict(document_id)
    except Exception as exc:
        log_unexpected("document move: read failed", exc_info=False,
                       document_id=sanitize_log_value(document_id),
                       error_type=type(exc).__name__)
        return redirect_after_post(url_for(
            "documents.document_detail", document_id=document_id,
            erreur=concurrency.READ_UNAVAILABLE_ERROR))
    if not doc:
        return redirect_after_post(url_for(
            "documents.document_list", erreur=MOVE_NOT_FOUND))

    dossier_id = doc["dossier_id"]
    target_folder_id = request.form.get("target_folder_id", "").strip() or None

    updated_doc, errors, _moved = move_document(
        dossier_id, document_id, target_folder_id,
        expected_etag=edit_conflict.submitted_etag(),
    )
    if concurrency.is_stale(errors):
        errors = [_MOVE_STALE]

    # Rule 8: redirect refusal back to document detail banner.
    return redirect_after_post(url_for(
        "documents.document_detail", document_id=document_id,
        **({"erreur": errors[0]} if errors else {}),
    ))


_BULK_PARAMS_MISSING = "Paramètres manquants."


@documents_bp.route("/move-bulk", methods=["POST"])
@login_required
def document_move_bulk() -> str:
    """Bulk-move documents to a target folder via 302 redirect (Rule 8)."""
    dossier_id = request.form.get("dossier_id", "").strip()
    target_folder_id = request.form.get("target_folder_id", "").strip() or None
    doc_ids = request.form.getlist("document_ids")

    if not dossier_id or not doc_ids:
        return redirect_after_post(url_for(
            "documents.document_list", dossier_id=dossier_id or None,
            erreur=_BULK_PARAMS_MISSING), follow=True)

    # Deduplicate repeated checkbox IDs before calling model.
    rows, errors = move_documents_bulk(
        dossier_id, list(dict.fromkeys(doc_ids)), target_folder_id)
    moved = sum(1 for r in rows if r["outcome"] == "moved")
    errors = errors or [r["reason"] for r in rows if r["outcome"] == "refused"]

    return redirect_after_post(url_for(
        "documents.document_list", dossier_id=dossier_id,
        folder_id=(target_folder_id or "") if moved else "",
        **({"erreur": errors[0]} if errors else {}),
        **({"message": f"{moved} document(s) déplacé(s)."} if moved else {}),
    ), follow=True)


# ── Delete ────────────────────────────────────────────────────────────────


@documents_bp.route("/<document_id>/delete", methods=["POST"])
@login_required
def document_delete(document_id: str) -> str:
    """Delete a document and redirect (Rule 8); record deletion trail from deleted_out."""
    # Fail-open target lookup only; never use for the audit trail.
    seen = get_document(document_id) or {}
    # Validated ONCE, here — both branches below take this value.
    return_to = safe_internal_redirect(request.form.get("return_to"), "")

    deleted: dict = {}
    success, error = delete_document(document_id, deleted_out=deleted)

    if success:
        # Append-only deletion trail (Storage blob is deleted with the document).
        record_deletion(
            "document", document_id,
            dossier_id=deleted.get("dossier_id") or "",
            title=deleted.get("display_name") or "",
            status=deleted.get("category") or "",
        )

    if success or error == DELETE_NOT_FOUND:
        where = deleted or seen
        dossier_id = where.get("dossier_id") or ""
        if dossier_id:
            fallback = url_for("documents.document_list", dossier_id=dossier_id,
                               folder_id=where.get("folder_id") or "")
        else:
            fallback = url_for("documents.document_list")
        target = return_to or fallback
    else:
        # Redirect refusal back to detail preserving return_to.
        target = url_for(
            "documents.document_detail", document_id=document_id,
            erreur=error, return_to=return_to or None,
        )

    # Rule 8: HTMX receives 200 + HX-Redirect.
    return redirect_after_post(target)


# ── Folder CRUD routes ───────────────────────────────────────────────────


# Redirect missing-dossier folder errors to browser banner (Rule 8).
_DOSSIER_REQUIRED = "Dossier juridique requis."


@documents_bp.route("/folders/create", methods=["POST"])
@login_required
def folder_create() -> str:
    """Create a new folder."""
    dossier_id = request.form.get("dossier_id", "").strip()
    name = request.form.get("name", "").strip()
    parent_folder_id = request.form.get("parent_folder_id", "").strip() or None

    if not dossier_id:
        return redirect_after_post(url_for(
            "documents.document_list", erreur=_DOSSIER_REQUIRED), follow=True)

    folder, errors = create_folder(dossier_id, name, parent_folder_id)

    # Rule 8: 302 redirect preserves HTMX fragment swap (follow=True) and carries ?erreur=.
    return redirect_after_post(url_for(
        "documents.document_list", dossier_id=dossier_id,
        folder_id=parent_folder_id or "",
        **({"erreur": errors[0]} if errors else {}),
    ), follow=True)


@documents_bp.route("/folders/<folder_id>/rename", methods=["POST"])
@login_required
def folder_rename(folder_id: str) -> str:
    """Rename a folder."""
    dossier_id = request.form.get("dossier_id", "").strip()
    new_name = request.form.get("new_name", "").strip()

    if not dossier_id:
        return redirect_after_post(url_for(
            "documents.document_list", erreur=_DOSSIER_REQUIRED), follow=True)

    # Read parent before rename so refusals return to the current folder level.
    existing = get_folder(dossier_id, folder_id)
    # Concurrency etag check (Rule 7).
    folder, errors, _changed = rename_folder(
        dossier_id, folder_id, new_name,
        expected_etag=edit_conflict.submitted_etag(),
    )

    parent_id = (folder or existing or {}).get("parent_folder_id")
    return redirect_after_post(url_for(
        "documents.document_list", dossier_id=dossier_id,
        folder_id=parent_id or "",
        **({"erreur": errors[0]} if errors else {}),
    ), follow=True)


@documents_bp.route("/folders/<folder_id>/move", methods=["POST"])
@login_required
def folder_move(folder_id: str) -> str:
    """Move folder to new parent; redirect refusals to current level (Rule 8)."""
    dossier_id = request.form.get("dossier_id", "").strip()
    new_parent_folder_id = request.form.get("new_parent_folder_id", "").strip() or None

    if not dossier_id:
        return redirect_after_post(url_for(
            "documents.document_list", erreur=_DOSSIER_REQUIRED), follow=True)

    # Display-only parent lookup before move.
    existing = get_folder(dossier_id, folder_id)
    folder, errors, _changed = move_folder(
        dossier_id, folder_id, new_parent_folder_id,
        expected_etag=edit_conflict.submitted_etag(),
    )

    if errors:
        return redirect_after_post(url_for(
            "documents.document_list", dossier_id=dossier_id,
            folder_id=(existing or {}).get("parent_folder_id") or "",
            erreur=errors[0]), follow=True)
    return redirect_after_post(url_for(
        "documents.document_list", dossier_id=dossier_id,
        folder_id=new_parent_folder_id or ""), follow=True)


@documents_bp.route("/folders/<folder_id>/delete", methods=["POST"])
@login_required
def folder_delete_route(folder_id: str) -> str:
    """Delete a folder, moving files out or deleting subtree per opt-in form."""
    dossier_id = request.form.get("dossier_id", "").strip()
    contents = request.form.get("contents", "").strip()

    if not dossier_id:
        return redirect_after_post(url_for(
            "documents.document_list", erreur=_DOSSIER_REQUIRED), follow=True)

    # Get parent before deleting
    folder_data = get_folder(dossier_id, folder_id)
    parent_id = folder_data.get("parent_folder_id") if folder_data else None

    # Verify announced subtree counts and fingerprint to catch concurrent moves.
    expected, malformed = _submitted_subtree_counts()
    if malformed:
        success, error, rapport = False, _COUNTS_MALFORMED, {
            "folders": [], "documents": [], "moved": 0,
        }
    else:
        success, error, rapport = delete_folder(
            dossier_id, folder_id, contents=contents, **expected,
        )

    # Log one deletion row per entity outside success check (blob deletes are non-atomic).
    for doc in rapport.get("documents", []):
        record_deletion(
            "document", doc.get("id", ""),
            dossier_id=dossier_id,
            title=doc.get("display_name", "") or doc.get("filename", ""),
            status=doc.get("category", ""),
        )
    for folder in rapport.get("folders", []):
        record_deletion(
            "folder", folder.get("id", ""),
            dossier_id=dossier_id,
            title=folder.get("name", ""),
            status="contenu supprimé" if rapport.get("documents") else "",
        )

    message = _folder_delete_message(rapport) if success else ""
    if not success and error and _orphan_phrase(rapport):
        # Include orphan count if folder transaction failed after blob deletion.
        error = f"{error} {_orphan_phrase(rapport)}"

    # Rule 8: 302 redirect carries ?message=/?erreur= so HTMX swaps browser fragment.
    return redirect_after_post(url_for(
        "documents.document_list", dossier_id=dossier_id,
        folder_id=parent_id or "",
        **({"message": message} if message else {"erreur": error} if error else {}),
    ), follow=True)


_COUNTS_MALFORMED = (
    "Requête invalide : le décompte transmis par le formulaire est "
    "illisible. Rien n'a été supprimé — rechargez la page, puis confirmez "
    "de nouveau."
)


_HEX_DIGITS = frozenset("0123456789abcdef")


def _submitted_subtree_counts() -> tuple[dict, bool]:
    """``({expected_documents?, expected_folders?, expected_fingerprint?},
    malformed)`` from the delete dialog. An absent field is left out (no
    check on it); a present count must be a non-negative integer, a present
    fingerprint the 64 lowercase hex digits of a sha256."""
    expected: dict = {}
    for field in ("expected_documents", "expected_folders"):
        raw = request.form.get(field)
        if raw is None:
            continue
        raw = raw.strip()
        if not (raw.isascii() and raw.isdigit()) or len(raw) > 9:
            return {}, True
        expected[field] = int(raw)
    raw = request.form.get("expected_fingerprint")
    if raw is not None:
        raw = raw.strip()
        if len(raw) != 64 or not set(raw) <= _HEX_DIGITS:
            return {}, True
        expected["expected_fingerprint"] = raw
    return expected, False


def _folder_delete_message(rapport: dict) -> str:
    """« 4 dossiers et 23 fichiers supprimés » — ce qui a réellement disparu."""
    dossiers = len(rapport.get("folders", []))
    fichiers = len(rapport.get("documents", []))
    deplaces = int(rapport.get("moved", 0))
    parts = [f"{dossiers} dossier{'s' if dossiers != 1 else ''}"]
    if fichiers:
        parts.append(f"{fichiers} fichier{'s' if fichiers != 1 else ''}")
    phrase = " et ".join(parts) + (" supprimés" if fichiers or dossiers != 1 else " supprimé")
    if deplaces:
        phrase += (
            f" — {deplaces} fichier{'s' if deplaces != 1 else ''} "
            f"déplacé{'s' if deplaces != 1 else ''} vers le dossier parent"
        )
    orphelins = _orphan_phrase(rapport)
    if orphelins:
        phrase += ". " + orphelins.rstrip(".")
    return phrase


def _orphan_phrase(rapport: dict) -> str:
    """Format warning phrase when storage failed to delete already-unlinked files."""
    orphelins = int(rapport.get("orphaned_files", 0) or 0)
    if not orphelins:
        return ""
    if orphelins == 1:
        return (
            "Le stockage n'a pas pu effacer 1 fichier : il n'est plus "
            "accessible dans l'application, mais ses octets restent en "
            "stockage."
        )
    return (
        f"Le stockage n'a pas pu effacer {orphelins} fichiers : ils ne sont "
        "plus accessibles dans l'application, mais leurs octets restent en "
        "stockage."
    )


# ── Folder tree API (for move modal) ─────────────────────────────────────


@documents_bp.route("/folder-tree")
@login_required
def folder_tree_partial() -> str:
    """Return folder tree HTML for move modal."""
    dossier_id = request.args.get("dossier_id", "").strip()
    if not dossier_id:
        return ""
    tree = get_folder_tree(dossier_id)
    return render_template(
        "documents/_folder_tree.html",
        folder_tree=tree,
        dossier_id=dossier_id,
    )

_CONFIRM_STALE = (
    "Ce document a été modifié depuis l'affichage de la page — une "
    "nouvelle analyse, par exemple. Rien n'a été confirmé : relisez "
    "l'analyse ci-dessous, puis confirmez de nouveau."
)


@documents_bp.route("/<document_id>/analyse/confirmer", methods=["POST"])
@login_required
def analyse_confirmer(document_id: str):
    """Confirm presumed analysis classification as the lawyer (sole path setting `confirme`)."""
    # Confirm against displayed etag so concurrent re-analysis rejects stale confirmation.
    expected = edit_conflict.submitted_etag()
    # auth.py stores user email in session["email"].
    _, erreurs = document_model.confirmer_analyse(
        document_id, _signer(), expected_etag=expected
    )
    if concurrency.is_stale(erreurs):
        erreurs = [_CONFIRM_STALE]
    # Rule 8: redirect refusals at 2xx for HTMX.
    return redirect(url_for(
        "documents.document_detail", document_id=document_id,
        **({"erreur": erreurs[0]} if erreurs else {}),
    ))


def _signer() -> str:
    """Who is confirming: the signed-in lawyer's email (``auth.py`` sets
    ``session["email"]``). One helper, so no route reads another key."""
    return str(session.get("email") or "")


_CATEGORY_CONFIRM_STALE = (
    "Ce document a été modifié depuis l'affichage de la page. Rien n'a été "
    "confirmé : relisez sa catégorie ci-dessous, puis confirmez de nouveau."
)


@documents_bp.route("/<document_id>/categorie/confirmer", methods=["POST"])
@login_required
def categorie_confirmer(document_id: str):
    """Confirm connector-assigned category (`category_source == 'mcp'`) as the lawyer."""
    expected = edit_conflict.submitted_etag()
    _, erreurs = document_model.confirmer_categorie(
        document_id, _signer(), expected_etag=expected
    )
    if concurrency.is_stale(erreurs):
        erreurs = [_CATEGORY_CONFIRM_STALE]
    return redirect(url_for(
        "documents.document_detail", document_id=document_id,
        **({"erreur": erreurs[0]} if erreurs else {}),
    ))
