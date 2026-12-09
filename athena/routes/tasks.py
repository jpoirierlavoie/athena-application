"""Task management routes — list, detail, create, edit, delete, toggle."""

from datetime import datetime, timezone

from tz import MTL

from flask import (
    Blueprint,
    Response,
    redirect,
    render_template,
    request,
    url_for,
)

from auth import login_required
from dav.sync import bump_ctag, collection_for, record_tombstone, relocate_resource
from models.audit_event import record_deletion
from utils import deadlines
from security import safe_internal_redirect, sanitize
from models.task import (
    CATEGORY_LABELS,
    PRIORITY_COLORS,
    PRIORITY_LABELS,
    STATUS_LABELS,
    TASK_NOT_FOUND,
    VALID_CATEGORIES,
    VALID_PRIORITIES,
    VALID_STATUSES,
    create_task,
    delete_task,
    get_task,
    get_task_strict,
    list_tasks,
    list_tasks_by_status,
    set_task_completion,
    sort_tasks_for_display,
    update_task,
)
from models.concurrency import READ_UNAVAILABLE_ERROR
from models.dossier import (
    get_dossier,
    get_dossiers_bulk,
)
from models.hearing import get_hearing, get_hearing_strict
from models.record_ids import is_addressable_id
from models.protocol import get_current_phase_for_dossier
from utils import dav_classification, phases
from routes import edit_conflict
from routes._helpers import (
    dossier_search_fragment,
    enrich_dossier_labels,
    is_htmx,
    parse_date_input,
    redirect_after_post,
)

tasks_bp = Blueprint("tasks", __name__, url_prefix="/taches")


GENERAL_FILTER = "general"


def _model_dossier(value: str):
    """Map filter value to ``dossier_id`` (``Général`` filters Python-side)."""
    return None if (not value or value == GENERAL_FILTER) else value


def _stamp_overdue(*task_lists: list[dict]) -> None:
    """Stamp ``_overdue`` using Montréal civil day and prorogued deadlines."""
    today = deadlines.today_mtl()
    for tasks in task_lists:
        for t in tasks:
            t["_overdue"] = t.get("status") not in (
                "terminée", "annulée"
            ) and deadlines.is_past_due(t.get("due_date"), today=today)


_is_htmx = is_htmx


_parse_date = parse_date_input


def _template_context() -> dict:
    """Return shared template context for task views."""
    return {
        "priority_labels": PRIORITY_LABELS,
        "priority_colors": PRIORITY_COLORS,
        "status_labels": STATUS_LABELS,
        "category_labels": CATEGORY_LABELS,
        "valid_priorities": VALID_PRIORITIES,
        "valid_statuses": VALID_STATUSES,
        "valid_categories": VALID_CATEGORIES,
        "phases_payload": phases.form_payload(),
        "phase_labels": phases.PHASE_LABELS,
        "sous_phase_labels": phases.SOUS_PHASE_LABELS,
        "valid_classifications": dav_classification.VALID_CLASSIFICATIONS,
        "classification_labels": dav_classification.CLASSIFICATION_LABELS_FR,
        "effective_classification": dav_classification.effective_classification,
        "today": datetime.now(MTL).strftime("%Y-%m-%d"),
    }


def _enrich_dossier_info(data: dict) -> tuple[dict, list[str]]:
    """Attach denormalized dossier labels; refuse unknown dossier IDs instead of blanking to Général."""
    data, errors = enrich_dossier_labels(
        data,
        strict=True,
        resolver=get_dossier,
        not_found_error=(
            "Dossier introuvable. Choisissez un dossier existant, ou laissez "
            "le champ vide pour classer la tâche dans « Général »."
        ),
    )
    data["dossier_id"] = data.get("dossier_id") or None
    return data, errors


def _form_data() -> dict:
    """Extract task fields from the submitted form."""
    f = request.form
    data = {
        "dossier_id": f.get("dossier_id", "").strip() or None,
        "title": f.get("title", "").strip(),
        "description": f.get("description", "").strip(),
        "priority": f.get("priority", "normale"),
        "status": f.get("status", "à_faire"),
        "category": f.get("category", "autre"),
        "phase": f.get("phase", ""),
        "sous_phase": f.get("sous_phase", ""),
        "due_date": _parse_date(f.get("due_date", "")),
        "related_note_id": f.get("related_note_id", "").strip() or None,
    }
    if "hearing_id" in f:
        data["hearing_id"] = f.get("hearing_id", "").strip() or None
    raw_cls = f.get("classification", "").strip()
    if raw_cls:
        data["classification"] = raw_cls
    return data


def _validate_hearing_link(
    hearing_id: str | None,
    dossier_id: str | None,
    *,
    allow_missing: bool = False,
) -> tuple[dict | None, list[str]]:
    """Verify optional *hearing_id* exists (strictly) and matches *dossier_id*."""
    if not hearing_id:
        return None, []
    if not is_addressable_id(hearing_id):
        return None, ["Événement du calendrier invalide."]
    try:
        hearing = get_hearing_strict(hearing_id)
    except Exception:
        return None, [READ_UNAVAILABLE_ERROR]
    if not hearing:
        if allow_missing:
            return None, []
        return None, ["Événement du calendrier introuvable."]
    h_dossier = hearing.get("dossier_id") or ""
    if h_dossier and (dossier_id or "") != h_dossier:
        return hearing, ["Cette tâche n'appartient pas au même dossier que l'événement."]
    return hearing, []


# ── Dossier search (for autocomplete in forms) ───────────────────────────


@tasks_bp.route("/dossier-search")
@login_required
def dossier_search() -> str:
    """HTMX autocomplete endpoint for dossier selection."""
    return dossier_search_fragment(request.args.get("q", ""))


# ── List ─────────────────────────────────────────────────────────────────


def _grouped_tasks(
    dossier_filter: str,
    status_filter: str,
    priority_filter: str,
    category_filter: str,
) -> tuple[list[dict], list[dict], list[dict]]:
    """Return ``(active, completed, cancelled)`` tasks; drops invalid query filters."""
    if priority_filter not in VALID_PRIORITIES:
        priority_filter = ""
    if category_filter not in VALID_CATEGORIES:
        category_filter = ""

    general_only = dossier_filter == GENERAL_FILTER
    if general_only:
        dossier_filter = ""
    if priority_filter or category_filter:
        # Priority/category filter Python-side, so only those paths scan unfiltered.
        tasks = list_tasks(
            dossier_id=dossier_filter or None,
            status_filter=status_filter or None,
            priority_filter=priority_filter or None,
            category_filter=category_filter or None,
        )
        if general_only:
            tasks = [t for t in tasks if not t.get("dossier_id")]
        active = [t for t in tasks if t.get("status") in ("à_faire", "en_cours")]
        completed = [t for t in tasks if t.get("status") == "terminée"]
        cancelled = [t for t in tasks if t.get("status") == "annulée"]
        return active, completed, cancelled

    dossier_id = dossier_filter or None
    # Default view fetches only active statuses unless a specific status is filtered.
    statuses = (
        (status_filter,)
        if status_filter in VALID_STATUSES
        else ("à_faire", "en_cours")
    )

    active: list[dict] = []
    completed: list[dict] = []
    cancelled: list[dict] = []
    for status in statuses:
        group = list_tasks_by_status(status, dossier_id=dossier_id)
        if status in ("à_faire", "en_cours"):
            active.extend(group)
        elif status == "terminée":
            completed = group
        else:
            cancelled = group

    if general_only:
        active = [t for t in active if not t.get("dossier_id")]
        completed = [t for t in completed if not t.get("dossier_id")]
        cancelled = [t for t in cancelled if not t.get("dossier_id")]

    return (
        sort_tasks_for_display(active),
        sort_tasks_for_display(completed),
        sort_tasks_for_display(cancelled),
    )


@tasks_bp.route("/")
@login_required
def task_list() -> str:
    """Render the task list view, grouped by status."""
    dossier_filter = request.args.get("dossier", "").strip()
    status_filter = request.args.get("status", "").strip()
    priority_filter = request.args.get("priority", "").strip()
    category_filter = request.args.get("category", "").strip()

    active_tasks, completed_tasks, cancelled_tasks = _grouped_tasks(
        dossier_filter, status_filter, priority_filter, category_filter
    )

    _stamp_overdue(active_tasks, completed_tasks, cancelled_tasks)
    ctx = _template_context()
    ctx.update(
        active_tasks=active_tasks,
        completed_tasks=completed_tasks,
        cancelled_tasks=cancelled_tasks,
        dossier_filter=dossier_filter,
        status_filter=status_filter,
        priority_filter=priority_filter,
        category_filter=category_filter,
        erreur=sanitize(request.args.get("erreur", ""), max_length=300),
    )

    if _is_htmx():
        return render_template("tasks/_task_rows.html", **ctx)

    return render_template("tasks/list.html", **ctx)


# ── Create ───────────────────────────────────────────────────────────────


@tasks_bp.route("/new")
@login_required
def task_new() -> str:
    """Render the empty task form."""
    ctx = _template_context()
    dossier_id = request.args.get("dossier_id", "").strip()
    related_note_id = request.args.get("related_note_id", "").strip()
    hearing_id = request.args.get("hearing_id", "").strip()
    prefilled = None
    linked_hearing = get_hearing(hearing_id) if hearing_id else None

    if related_note_id:
        from models.note import get_note
        note = get_note(related_note_id)
        if note:
            dossier_id = note.get("dossier_id", "")
            dossier = get_dossier(dossier_id) if dossier_id else None
            prefilled = {
                "related_note_id": related_note_id,
                "dossier_id": dossier_id,
                "dossier_file_number": dossier.get("file_number", "") if dossier else "",
                "dossier_title": dossier.get("title", "") if dossier else "",
            }

    if linked_hearing:
        h_dossier_id = linked_hearing.get("dossier_id", "") or dossier_id
        dossier = get_dossier(h_dossier_id) if h_dossier_id else None
        prefilled = {
            **(prefilled or {}),
            "hearing_id": linked_hearing["id"],
            "dossier_id": h_dossier_id or "",
            "dossier_file_number": dossier.get("file_number", "") if dossier else "",
            "dossier_title": dossier.get("title", "") if dossier else "",
        }
    elif not prefilled and dossier_id:
        dossier = get_dossier(dossier_id)
        if dossier:
            prefilled = {
                "dossier_id": dossier["id"],
                "dossier_file_number": dossier.get("file_number", ""),
                "dossier_title": dossier.get("title", ""),
            }

    if prefilled and prefilled.get("dossier_id"):
        phase_default, sous_default = get_current_phase_for_dossier(
            prefilled["dossier_id"]
        )
        ctx.update(phase_default=phase_default, sous_phase_default=sous_default)

    ctx.update(
        task=prefilled,
        linked_hearing=linked_hearing,
        errors=[],
        return_to=safe_internal_redirect(request.args.get("return_to"), ""),
    )
    return render_template("tasks/form.html", **ctx)


@tasks_bp.route("/", methods=["POST"])
@login_required
def task_create() -> str:
    """Handle new task form submission."""
    data = _form_data()
    data, link_errors = _enrich_dossier_info(data)
    linked_hearing, hearing_errors = _validate_hearing_link(
        data.get("hearing_id"), data.get("dossier_id")
    )
    link_errors = link_errors + hearing_errors
    return_to = safe_internal_redirect(request.form.get("return_to"), "")

    task, errors = (None, link_errors) if link_errors else create_task(data)

    if errors:
        ctx = _template_context()
        data["dossier_file_number"] = data.get("dossier_file_number", request.form.get("dossier_display", ""))
        data["dossier_title"] = data.get("dossier_title", "")
        ctx.update(
            task=data,
            linked_hearing=linked_hearing,
            errors=errors,
            return_to=return_to,
        )
        return render_template("tasks/form.html", **ctx)

    bump_ctag(collection_for(task.get("dossier_id")))

    return redirect_after_post(return_to or url_for("tasks.task_list"))


# ── Detail ───────────────────────────────────────────────────────────────


@tasks_bp.route("/<task_id>")
@login_required
def task_detail(task_id: str) -> str:
    """Render task detail view (forward ``?erreur=`` to list if task unavailable)."""
    erreur = sanitize(request.args.get("erreur", ""), max_length=300)
    task = get_task(task_id)
    if not task:
        return redirect(url_for("tasks.task_list", erreur=erreur or None))

    _stamp_overdue([task])
    ctx = _template_context()
    ctx["task"] = task
    ctx["erreur"] = erreur
    ctx["return_to"] = safe_internal_redirect(request.args.get("return_to"), "")

    # Resolve related note for display
    related_note = None
    if task.get("related_note_id"):
        from models.note import get_note
        related_note = get_note(task["related_note_id"])
    ctx["related_note"] = related_note
    ctx["linked_hearing"] = (
        get_hearing(task["hearing_id"]) if task.get("hearing_id") else None
    )

    return render_template("tasks/detail.html", **ctx)


# ── Edit ─────────────────────────────────────────────────────────────────


@tasks_bp.route("/<task_id>/edit")
@login_required
def task_edit(task_id: str) -> str:
    """Render the edit form pre-filled with task data."""
    task = get_task(task_id)
    if not task:
        return redirect(url_for("tasks.task_list"))

    ctx = _template_context()
    ctx.update(
        task=task,
        linked_hearing=(
            get_hearing(task["hearing_id"]) if task.get("hearing_id") else None
        ),
        errors=[],
        return_to=safe_internal_redirect(request.args.get("return_to"), ""),
    )
    return render_template("tasks/form.html", **ctx)


@tasks_bp.route("/<task_id>", methods=["POST"])
@login_required
def task_update(task_id: str) -> str:
    """Handle edit form submission with strict pre-read for DAV relocation."""
    try:
        existing_task = get_task_strict(task_id)
        read_errors: list[str] = []
    except Exception:
        existing_task, read_errors = None, [READ_UNAVAILABLE_ERROR]
    old_dossier_id = existing_task.get("dossier_id") if existing_task else None

    expected = edit_conflict.submitted_etag()
    data = _form_data()
    data, link_errors = _enrich_dossier_info(data)
    link_errors = read_errors + link_errors
    return_to = safe_internal_redirect(request.form.get("return_to"), "")

    effective_hearing_id = (
        data["hearing_id"]
        if "hearing_id" in data
        else (existing_task.get("hearing_id") if existing_task else None)
    )
    linked_hearing = None
    if not link_errors and effective_hearing_id:
        existing_hid = (existing_task.get("hearing_id") if existing_task else None) or None
        linked_hearing, hearing_errors = _validate_hearing_link(
            effective_hearing_id,
            data.get("dossier_id"),
            allow_missing=(effective_hearing_id == existing_hid),
        )
        if not hearing_errors and linked_hearing is None:
            data["hearing_id"] = None
            effective_hearing_id = None
        link_errors = link_errors + hearing_errors

    task, errors = (
        (None, link_errors) if link_errors
        else update_task(task_id, data, expected_etag=expected)
    )

    if errors:
        errors, conflict, data["etag"] = edit_conflict.resolve_refusal(
            errors,
            submitted=expected,
            reread=lambda: get_task(task_id),
            compare_url=url_for("tasks.task_detail", task_id=task_id),
        )
        data["id"] = task_id
        data["dossier_file_number"] = data.get("dossier_file_number", request.form.get("dossier_display", ""))
        data["dossier_title"] = data.get("dossier_title", "")
        if "hearing_id" not in data and existing_task:
            data["hearing_id"] = existing_task.get("hearing_id")
        if linked_hearing is None and effective_hearing_id:
            linked_hearing = get_hearing(effective_hearing_id)
        ctx = _template_context()
        ctx.update(
            task=data,
            linked_hearing=linked_hearing,
            errors=errors,
            conflict=conflict,
            return_to=return_to,
        )
        return render_template("tasks/form.html", **ctx)

    # Tombstone old collection and clear target tombstone when dossier moves.
    relocate_resource(
        task_id,
        old_dossier_id=old_dossier_id,
        new_dossier_id=task.get("dossier_id"),
    )

    return redirect_after_post(
        return_to or url_for("tasks.task_detail", task_id=task_id))


# ── Delete ───────────────────────────────────────────────────────────────


@tasks_bp.route("/<task_id>/delete", methods=["POST"])
@login_required
def task_delete(task_id: str) -> str:
    """Delete task, record DAV tombstone from ``deleted_out``, and redirect refusals to detail."""
    return_to = safe_internal_redirect(request.form.get("return_to"), "")

    existing_task: dict = {}
    success, error = delete_task(task_id, deleted_out=existing_task)
    dossier_id = existing_task.get("dossier_id")

    if success:
        scope = collection_for(dossier_id)
        record_tombstone(scope, task_id)
        bump_ctag(scope)
        record_deletion(
            "task", task_id,
            dossier_id=dossier_id or "",
            title=(existing_task or {}).get("title", ""),
            status=(existing_task or {}).get("status", ""),
        )

    if not success and error != TASK_NOT_FOUND:
        return redirect_after_post(url_for(
            "tasks.task_detail", task_id=task_id, erreur=error,
            return_to=return_to or None,
        ))
    return redirect_after_post(return_to or url_for("tasks.task_list"))


# ── Toggle complete (HTMX) ──────────────────────────────────────────────


def _toggle_target(task_id: str) -> str:
    """Return submitted ``target`` status or opposite of stored status."""
    target = request.form.get("target")
    if target is not None:
        return target.strip()
    existing = get_task(task_id) or {}
    return "à_faire" if existing.get("status") == "terminée" else "terminée"


@tasks_bp.route("/<task_id>/toggle", methods=["POST"])
@login_required
def task_toggle(task_id: str) -> str:
    """Set a task done or open, as the clicked control asked.

    Never a toggle: a stale list asking for the state the task is already
    in writes nothing and bumps no CTag (``set_task_completion``). Returns
    the updated task list for HTMX.
    """
    task, errors, changed = set_task_completion(
        task_id, _toggle_target(task_id)
    )

    if errors:
        if not _is_htmx():
            return redirect_after_post(url_for(
                "tasks.task_detail", task_id=task_id, erreur=errors[0]))
        # Use follow=True so HTMX follows the redirect to render updated rows fragment with banner.
        return redirect_after_post(url_for(
            "tasks.task_list", erreur=errors[0],
            dossier=request.form.get("dossier", "").strip(),
            status=request.form.get("status", "").strip(),
            priority=request.form.get("priority", "").strip(),
            category=request.form.get("category", "").strip(),
        ), follow=True)

    if changed:
        bump_ctag(collection_for(task.get("dossier_id")))

    if _is_htmx():
        # Re-fetch with active filters (posted via hx-include on the toggle
        # buttons) — same bounded grouping as the list view.
        dossier_filter = request.form.get("dossier", "").strip()
        status_filter = request.form.get("status", "").strip()
        priority_filter = request.form.get("priority", "").strip()
        category_filter = request.form.get("category", "").strip()

        active_tasks, completed_tasks, cancelled_tasks = _grouped_tasks(
            dossier_filter, status_filter, priority_filter, category_filter
        )

        _stamp_overdue(active_tasks, completed_tasks, cancelled_tasks)
        ctx = _template_context()
        ctx.update(
            active_tasks=active_tasks,
            completed_tasks=completed_tasks,
            cancelled_tasks=cancelled_tasks,
            dossier_filter=dossier_filter,
            status_filter=status_filter,
            priority_filter=priority_filter,
            category_filter=category_filter,
        )
        return render_template("tasks/_task_rows.html", **ctx)

    # Non-HTMX (e.g. detail page form): redirect back to the task detail
    return redirect_after_post(url_for("tasks.task_detail", task_id=task_id))


# ── Export ───────────────────────────────────────────────────────────────


_EXPORT_COLUMNS_CSV = [
    ("title", "Titre"),
    ("dossier_file_number", "Dossier"),
    ("priority", "Priorité"),
    ("category", "Catégorie"),
    ("sous_phase", "Phase"),
    ("status", "Statut"),
    ("due_date", "Échéance"),
]

_EXPORT_COLUMNS_PDF = [
    ("title", "Titre", 3.0),
    ("priority", "Priorité", 0.8),
    ("category", "Catégorie", 1.0),
    ("sous_phase", "Phase", 1.2),
    ("status", "Statut", 0.8),
    ("due_date", "Échéance", 1.0),
]

# Exclude "" so legacy rows without a phase export empty rather than a placeholder label.
_PHASE_EXPORT_LABELS = {
    code: label for code, label in phases.SOUS_PHASE_LABELS.items() if code
}

_PRIORITY_RANK = {"haute": 0, "normale": 1, "basse": 2}


def _filtered_tasks() -> list[dict]:
    """Fetch tasks honouring the current query-string filters."""
    return list_tasks(
        dossier_id=_model_dossier(request.args.get("dossier", "").strip()),
        status_filter=request.args.get("status", "").strip() or None,
        priority_filter=request.args.get("priority", "").strip() or None,
        category_filter=request.args.get("category", "").strip() or None,
    )


def _get_export_tasks() -> list[dict]:
    """Fetch and pre-process tasks for export (CSV — flat, label-mapped)."""
    from utils.export_csv import prepare_export_rows

    return prepare_export_rows(
        _filtered_tasks(),
        label_maps={
            "priority": PRIORITY_LABELS,
            "category": CATEGORY_LABELS,
            "status": STATUS_LABELS,
            "sous_phase": _PHASE_EXPORT_LABELS,
        },
    )


def _get_export_task_groups() -> list[tuple[str, list[dict]]]:
    """Group filtered tasks by dossier for the grouped PDF report.

    - Group label: "<file_number> — <title>" or "Sans dossier".
    - Group order: dossier file_number ascending; "Sans dossier" last.
    - Within-group order: due_date ascending (None last), then priority desc.
    - Single batched dossier fetch keeps titles fresh and avoids N+1 reads.
    """
    from utils.export_csv import prepare_export_rows

    tasks = _filtered_tasks()
    if not tasks:
        return []

    referenced_ids = [t["dossier_id"] for t in tasks if t.get("dossier_id")]
    dossiers_by_id = get_dossiers_bulk(referenced_ids) if referenced_ids else {}

    buckets: dict[str | None, list[dict]] = {}
    for task in tasks:
        key = task.get("dossier_id") or None
        buckets.setdefault(key, []).append(task)

    def task_sort_key(t: dict):
        due = t.get("due_date")
        priority_rank = _PRIORITY_RANK.get(t.get("priority", ""), 99)
        # Tasks without a due date sort after dated ones; priority ascending
        # rank means Haute (0) < Normale (1) < Basse (2) → highest priority first.
        return (
            1 if due is None else 0,
            due if due is not None else datetime.max.replace(tzinfo=timezone.utc),
            priority_rank,
        )

    def group_label_for(dossier_id: str | None, sample_task: dict) -> str:
        if dossier_id is None:
            return "Sans dossier"
        live = dossiers_by_id.get(dossier_id)
        if live:
            file_no = live.get("file_number", "") or sample_task.get("dossier_file_number", "")
            title = live.get("title", "") or sample_task.get("dossier_title", "")
        else:
            # Dossier deleted but tasks linger — fall back to denormalized values.
            file_no = sample_task.get("dossier_file_number", "")
            title = sample_task.get("dossier_title", "")
        if file_no and title:
            return f"{file_no} — {title}"
        return file_no or title or "Dossier inconnu"

    def group_sort_key(item: tuple[str | None, list[dict]]):
        dossier_id, group_tasks = item
        if dossier_id is None:
            return (1, "")  # "Sans dossier" → last
        live = dossiers_by_id.get(dossier_id) or {}
        file_no = live.get("file_number") or group_tasks[0].get("dossier_file_number", "")
        return (0, file_no)

    groups: list[tuple[str, list[dict]]] = []
    for dossier_id, group_tasks in sorted(buckets.items(), key=group_sort_key):
        sorted_tasks = sorted(group_tasks, key=task_sort_key)
        labelled = prepare_export_rows(
            sorted_tasks,
            label_maps={
                "priority": PRIORITY_LABELS,
                "category": CATEGORY_LABELS,
                "status": STATUS_LABELS,
                "sous_phase": _PHASE_EXPORT_LABELS,
            },
        )
        groups.append((group_label_for(dossier_id, group_tasks[0]), labelled))
    return groups


@tasks_bp.route("/export/csv")
@login_required
def export_csv_route() -> Response:
    """Export tasks as CSV."""
    from utils.export_csv import export_csv

    rows = _get_export_tasks()
    date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return export_csv(
        rows=rows,
        columns=_EXPORT_COLUMNS_CSV,
        filename=f"taches_{date_str}.csv",
    )


@tasks_bp.route("/export/pdf")
@login_required
def export_pdf_route() -> Response:
    """Export tasks as a PDF report grouped by dossier."""
    from utils.export_pdf import export_pdf_grouped

    groups = _get_export_task_groups()
    date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return export_pdf_grouped(
        groups=groups,
        columns=_EXPORT_COLUMNS_PDF,
        title="Tâches",
        filename=f"taches_{date_str}.pdf",
    )
