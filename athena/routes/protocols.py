"""Protocol management routes — create, detail, edit, steps, completion."""

from datetime import datetime, timezone

from flask import (
    Blueprint,
    redirect,
    render_template,
    request,
    url_for,
)

from auth import login_required
from security import safe_internal_redirect, sanitize
from utils import deadlines, phases
from utils.logging_setup import log_unexpected, sanitize_log_value
from models.audit_event import record_deletion
from models.concurrency import READ_UNAVAILABLE_ERROR
from models.dossier import get_dossier
from models.protocol import (
    CLOSED_BY_AUTO,
    INSCRIPTION_VARIATIONS,
    KEY_MILESTONE_LABELS,
    PROTOCOL_NOT_FOUND,
    PROTOCOL_TYPE_COLORS,
    PROTOCOL_TYPE_LABELS,
    PROTOCOL_TYPE_SHORT_LABELS,
    PROTOCOL_TYPE_TRIBUNAL,
    STATUS_LABELS,
    STEP_NOT_FOUND,
    STEP_STATUS_COLORS,
    STEP_STATUS_LABELS,
    TRACK_INSTANCE,
    VALID_PROTOCOL_TYPES,
    VALID_STATUSES,
    check_overdue_steps,
    date_needs_confirmation,
    delete_protocol,
    delete_step,
    get_protocol,
    get_protocol_for_dossier,
    get_protocol_strict,
    list_protocols,
    pretrial_headings_for,
    regime_mismatch,
    resolve_step_actor_badge,
    track_of,
)
from routes import edit_conflict
from routes._helpers import is_htmx, parse_date_input, redirect_after_post
from services import protocoles as protocol_service

protocols_bp = Blueprint("protocols", __name__, url_prefix="/protocoles")


_is_htmx = is_htmx


_parse_date = parse_date_input


def _template_context() -> dict:
    """Return shared template context for protocol views."""
    return {
        "protocol_type_labels": PROTOCOL_TYPE_LABELS,
        "protocol_type_short_labels": PROTOCOL_TYPE_SHORT_LABELS,
        "protocol_type_colors": PROTOCOL_TYPE_COLORS,
        "status_labels": STATUS_LABELS,
        "step_status_labels": STEP_STATUS_LABELS,
        "step_status_colors": STEP_STATUS_COLORS,
        "valid_protocol_types": VALID_PROTOCOL_TYPES,
        "valid_statuses": VALID_STATUSES,
        "phase_labels": phases.PHASE_LABELS,
        "sous_phase_labels": phases.SOUS_PHASE_LABELS,
        "inscription_variations": INSCRIPTION_VARIATIONS,
        "key_milestone_labels": KEY_MILESTONE_LABELS,
    }


def _regime_mismatches(dossier: dict | None) -> dict[str, bool]:
    """Per-template mismatch flags for the wizard's radio-card warnings."""
    return {
        t: regime_mismatch(t, dossier)
        for t in (*PROTOCOL_TYPE_TRIBUNAL, "prejudiciaire")
    }


# ── List ────────────────────────────────────────────────────────────────


@protocols_bp.route("/")
@login_required
def protocol_list() -> str:
    """Render the protocol list view."""
    status_filter = request.args.get("status", "").strip()
    type_filter = request.args.get("type", "").strip()

    protocols = list_protocols(
        status_filter=status_filter or None,
        protocol_type_filter=type_filter or None,
    )

    ctx = _template_context()
    ctx.update(
        protocols=protocols,
        status_filter=status_filter,
        type_filter=type_filter,
    )

    if _is_htmx():
        return render_template("protocols/_protocol_rows.html", **ctx)

    return render_template("protocols/list.html", **ctx)


# ── Create (wizard flow) ───────────────────────────────────────────────


@protocols_bp.route("/new")
@login_required
def protocol_new() -> str:
    """Render the protocol creation page. Requires dossier_id query param."""
    dossier_id = request.args.get("dossier_id", "")
    if not dossier_id:
        return redirect(url_for("dossiers.dossier_list"))

    dossier = get_dossier(dossier_id)
    if not dossier:
        return redirect(url_for("dossiers.dossier_list"))

    # Check if dossier already has an active protocol
    existing = get_protocol_for_dossier(dossier_id, active_only=True)
    if existing:
        return redirect(
            url_for("protocols.protocol_detail", protocol_id=existing["id"])
        )

    ctx = _template_context()
    ctx.update(
        dossier=dossier, protocol=None, errors=[],
        regime_mismatches=_regime_mismatches(dossier),
        default_start_date=deadlines.today_mtl().isoformat(),
    )
    return render_template("protocols/form.html", **ctx)


@protocols_bp.route("/", methods=["POST"])
@login_required
def protocol_create() -> str:
    """Handle protocol creation form submission."""
    f = request.form
    dossier_id = f.get("dossier_id", "").strip()
    protocol_type = f.get("protocol_type", "").strip()
    start_date = _parse_date(f.get("start_date", ""))
    if protocol_type == "prejudiciaire" and start_date is None:
        t = deadlines.today_mtl()
        start_date = datetime(t.year, t.month, t.day, tzinfo=timezone.utc)
    auto_create_tasks = f.get("auto_create_tasks") == "on"
    inscription_variation = f.get("inscription_variation", "").strip()

    dossier = get_dossier(dossier_id) if dossier_id else None
    if not dossier:
        ctx = _template_context()
        ctx.update(dossier=None, protocol=None, errors=["Dossier introuvable."])
        return render_template("protocols/form.html", **ctx)

    # Service sets snapshot fields; create_linked_tasks stays explicit.
    protocol, errors, report = protocol_service.create_protocol(
        dossier, protocol_type, start_date,
        title=f.get("title", ""), notes=f.get("notes", ""),
        inscription_variation=inscription_variation,
        create_linked_tasks=auto_create_tasks,
    )

    if errors:
        ctx = _template_context()
        shown = {
            "title": f.get("title", "").strip()
            or protocol_service.DEFAULT_TITLE,
            "notes": f.get("notes", "").strip(),
            "protocol_type": protocol_type,
            "start_date": start_date,
            "inscription_variation": inscription_variation,
        }
        ctx.update(dossier=dossier, protocol=shown, errors=errors,
                   regime_mismatches=_regime_mismatches(dossier),
                   default_start_date=deadlines.today_mtl().isoformat())
        return render_template("protocols/form.html", **ctx)

    params = {}
    if report["tasks_failed"] or report["tasks_linked"] < report["tasks_created"]:
        params["message"] = (
            "Protocole créé. Certaines tâches liées n'ont pas pu être "
            "créées ou rattachées à leur étape — vérifiez les étapes sans "
            "« Voir la tâche liée »."
        )
    return redirect_after_post(url_for(
        "protocols.protocol_detail", protocol_id=protocol["id"], **params))


# ── Detail ──────────────────────────────────────────────────────────────


@protocols_bp.route("/<protocol_id>")
@login_required
def protocol_detail(protocol_id: str) -> str:
    """Render protocol detail view; cap message length for multi-branch alignment notices."""
    return _render_detail(
        protocol_id,
        erreur=sanitize(request.args.get("erreur", ""), max_length=300),
        message=sanitize(request.args.get("message", ""), max_length=1000),
    )


INACTIVE_STEPS_BANNER = (
    "Ce protocole n'est pas actif : réactivez-le (Modifier le protocole → "
    "Statut « Actif ») avant de modifier ses étapes."
)
AUTO_CLOSED_REOPEN_HINT = (
    "Rouvrir une étape complétée le réactive aussi : il a été fermé par sa "
    "dernière étape."
)


def _render_detail(
    protocol_id: str,
    *,
    erreur: str = "",
    message: str = "",
    conflict: dict | None = None,
    step_form: dict | None = None,
):
    """Render protocol detail page (or 200 conflict re-render with ``step_form``)."""
    protocol = get_protocol(protocol_id)
    if not protocol:
        return redirect(url_for("dossiers.dossier_list"))
    if protocol.get("status") == "actif":
        check_overdue_steps(protocol_id)
        protocol = get_protocol(protocol_id)
        if not protocol:
            return redirect(url_for("dossiers.dossier_list"))

    dossier = (
        get_dossier(protocol["dossier_id"])
        if protocol.get("dossier_id") else None
    )

    ctx = _template_context()
    ctx["protocol"] = protocol
    ctx["dossier"] = dossier
    ctx["erreur"] = erreur
    ctx["message"] = message
    ctx["conflict"] = conflict
    ctx["step_form"] = step_form
    status = protocol.get("status", "")
    ctx["steps_editable"] = status in ("actif", "brouillon")
    ctx["steps_completable"] = status == "actif"
    ctx["is_draft"] = status == "brouillon"
    ctx["is_inactive"] = status in ("suspendu", "complété")
    ctx["steps_reopenable"] = (
        status == "complété" and protocol.get("closed_by") == CLOSED_BY_AUTO
    )
    ctx["inactive_banner"] = INACTIVE_STEPS_BANNER
    ctx["auto_closed_hint"] = AUTO_CLOSED_REOPEN_HINT
    ctx["pretrial_headings"] = pretrial_headings_for(protocol)
    ctx["is_instance_litigation"] = (
        track_of(protocol) == TRACK_INSTANCE
        and protocol.get("protocol_type") != "prejudiciaire"
    )

    # Compute progress
    steps = protocol.get("steps", [])
    total = len(steps)
    completed = sum(1 for s in steps if s.get("status") == "complété")
    ctx["progress_pct"] = int((completed / total * 100) if total > 0 else 0)
    ctx["steps_completed"] = completed
    ctx["steps_total"] = total

    # Days remaining + dynamic actor badge per step
    today = deadlines.today_mtl()
    unilateral_reply_deadline = None
    for step in steps:
        deadline = step.get("deadline_date")
        if deadline and step.get("status") != "complété":
            step["_days_remaining"] = deadlines.days_until(deadline, today=today)
        else:
            step["_days_remaining"] = None
        step["_needs_confirmation"] = date_needs_confirmation(protocol, step)
        step["_actor_badge"] = resolve_step_actor_badge(step, dossier)
        if (
            protocol.get("inscription_variation") == "unilaterale"
            and step.get("key_milestone") == "inscription"
            and deadline is not None
        ):
            base_date = deadline.date() if hasattr(deadline, "date") else deadline
            unilateral_reply_deadline = deadlines.compute_deadline(
                base_date, 15, direction="after",
            )
    ctx["unilateral_reply_deadline"] = unilateral_reply_deadline

    return render_template("protocols/detail.html", **ctx)


# ── Edit protocol metadata ─────────────────────────────────────────────


@protocols_bp.route("/<protocol_id>/edit")
@login_required
def protocol_edit(protocol_id: str) -> str:
    """Render the protocol edit form."""
    protocol = get_protocol(protocol_id)
    if not protocol:
        return redirect(url_for("dossiers.dossier_list"))

    dossier = get_dossier(protocol["dossier_id"]) if protocol.get("dossier_id") else None

    ctx = _template_context()
    ctx.update(protocol=protocol, dossier=dossier, errors=[], edit_mode=True)
    return render_template("protocols/form.html", **ctx)


def _count(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _alignment_notice(report: dict) -> list[str]:
    """What happened to the linked tasks of the steps that moved."""
    parts = []
    if report.get("aligned"):
        parts.append(_count(report["aligned"], "tâche liée a suivi son étape",
                            "tâches liées ont suivi leur étape") + ".")
    diverged = report.get("diverged", 0)
    if diverged == 1:
        parts.append("1 tâche liée garde sa propre échéance, modifiée à la "
                     "main : elle n'a pas été déplacée.")
    elif diverged:
        parts.append(f"{diverged} tâches liées gardent leur propre échéance, "
                     "modifiée à la main : elles n'ont pas été déplacées.")
    stuck = report.get("failed", 0) + report.get("missing", 0)
    if stuck:
        parts.append(
            _count(stuck, "tâche liée n'a pas pu être mise à jour",
                   "tâches liées n'ont pas pu être mises à jour")
            + " — vérifiez depuis la fiche de la tâche.")
    return parts


def _update_notice(report: dict) -> str:
    """The banner after a protocol save, or ``""`` when nothing moved."""
    preserved = report.get("preserved_completed", 0) + report.get(
        "preserved_confirmed", 0)
    if not report.get("moved") and not preserved:
        return ""
    parts = [
        "Date de début modifiée : "
        + _count(report.get("moved", 0), "échéance recalculée",
                 "échéances recalculées") + "."
    ]
    if preserved:
        parts.append(
            _count(preserved, "échéance conservée", "échéances conservées")
            + " (étape complétée ou date confirmée).")
    parts += _alignment_notice(report)
    return " ".join(parts)


def _protocol_submitted_etag() -> str | None:
    if request.form.get(edit_conflict.FIELD) is not None:
        return edit_conflict.submitted_etag()
    return edit_conflict.submitted_etag("protocol_expected_etag")


@protocols_bp.route("/<protocol_id>", methods=["POST"])
@login_required
def protocol_update(protocol_id: str) -> str:
    """Handle protocol metadata edit with optimistic concurrency check."""
    expected = _protocol_submitted_etag()
    f = request.form
    data = {
        "title": f.get("title", "").strip(),
        "notes": f.get("notes", "").strip(),
    }
    if "inscription_variation" in f:
        data["inscription_variation"] = f.get("inscription_variation", "").strip()
    # Only include status when posted so forms without it never reactivate closed protocols.
    if f.get("status"):
        data["status"] = f.get("status", "")
    new_start_date = _parse_date(f.get("start_date", ""))
    if new_start_date:
        data["start_date"] = new_start_date

    protocol = get_protocol(protocol_id)
    if not protocol:
        return redirect(url_for("dossiers.dossier_list"))

    _updated, errors, report = protocol_service.update_protocol(
        protocol_id, data, expected_etag=expected)

    if errors:
        errors, conflict, etag = edit_conflict.resolve_refusal(
            errors,
            submitted=expected,
            reread=lambda: get_protocol(protocol_id),
            compare_url=url_for("protocols.protocol_detail",
                                protocol_id=protocol_id),
        )
        shown = {**protocol, **data, "id": protocol_id, "etag": etag}
        dossier = get_dossier(protocol["dossier_id"]) if protocol.get("dossier_id") else None
        ctx = _template_context()
        ctx.update(protocol=shown, dossier=dossier, errors=errors,
                   conflict=conflict, edit_mode=True)
        return render_template("protocols/form.html", **ctx)

    notice = _update_notice(report)
    if f.get("status") == "actif" and protocol.get("status") == "brouillon":
        notice = notice or "Protocole activé."
    return redirect_after_post(url_for(
        "protocols.protocol_detail", protocol_id=protocol_id,
        **({"message": notice} if notice else {})))


def _back_url(protocol_id: str, **params) -> str:
    base = safe_internal_redirect(
        request.form.get("return_to", ""),
        url_for("protocols.protocol_detail", protocol_id=protocol_id),
    )
    if params:
        sep = "&" if "?" in base else "?"
        from urllib.parse import urlencode
        return base + sep + urlencode(params)
    return base


@protocols_bp.route("/<protocol_id>/inscription", methods=["POST"])
@login_required
def protocol_inscription_update(protocol_id: str) -> str:
    """Update the setting-down (mise en état / inscription) variation."""
    expected = _protocol_submitted_etag()
    variation = request.form.get("inscription_variation", "").strip()
    _updated, errors, _report = protocol_service.update_protocol(
        protocol_id, {"inscription_variation": variation},
        expected_etag=expected,
    )
    if errors:
        return redirect_after_post(_back_url(
            protocol_id, erreur=" ".join(errors),
        ))
    return redirect_after_post(_back_url(protocol_id))


@protocols_bp.route("/<protocol_id>/preparation", methods=["POST"])
@login_required
def protocol_pretrial_update(protocol_id: str) -> str:
    """Save editable Art. 174 C.p.c. pre-trial readiness proposed headings."""
    expected = _protocol_submitted_etag()
    f = request.form
    keys = f.getlist("heading_key")
    titles = f.getlist("heading_title")
    notes_list = f.getlist("heading_notes")
    checked = set(f.getlist("heading_completed"))
    headings: list[dict] = []
    for idx, raw_title in enumerate(titles):
        title = raw_title.strip()
        if not title:
            continue
        key = keys[idx].strip() if idx < len(keys) else f"item_{idx + 1}"
        notes = notes_list[idx].strip() if idx < len(notes_list) else ""
        headings.append({
            "key": key or f"item_{idx + 1}",
            "title": title,
            "notes": notes,
            "completed": str(idx) in checked or key in checked,
        })
    new_title = f.get("new_heading_title", "").strip()
    if new_title:
        headings.append({
            "key": f"custom_{len(headings) + 1}",
            "title": new_title,
            "notes": f.get("new_heading_notes", "").strip(),
            "completed": False,
        })

    _updated, errors, _report = protocol_service.update_protocol(
        protocol_id, {"pretrial_headings": headings},
        expected_etag=expected,
    )
    if errors:
        return redirect_after_post(_back_url(
            protocol_id, erreur=" ".join(errors),
        ))
    return redirect_after_post(_back_url(protocol_id))


# ── Delete protocol ─────────────────────────────────────────────────────


@protocols_bp.route("/<protocol_id>/delete", methods=["POST"])
@login_required
def protocol_delete(protocol_id: str) -> str:
    """Strict-read before deleting protocol; redirect refusals back to protocol page."""
    try:
        protocol = get_protocol_strict(protocol_id)
    except Exception as exc:
        log_unexpected("protocol delete: read failed", exc_info=False,
                       protocol_id=sanitize_log_value(protocol_id),
                       error_type=type(exc).__name__)
        return redirect_after_post(url_for(
            "protocols.protocol_detail", protocol_id=protocol_id,
            erreur=READ_UNAVAILABLE_ERROR))
    if protocol is None:
        return redirect_after_post(url_for("dossiers.dossier_list"))
    dossier_id = protocol.get("dossier_id")

    success, error = delete_protocol(protocol_id)

    if success:
        record_deletion(
            "protocol", protocol_id,
            dossier_id=dossier_id or "",
            title=(protocol or {}).get("title", ""),
            status=(protocol or {}).get("protocol_type", ""),
        )

    if not success and error != PROTOCOL_NOT_FOUND:
        return redirect_after_post(url_for(
            "protocols.protocol_detail", protocol_id=protocol_id,
            erreur=error))
    return redirect_after_post(
        url_for("dossiers.dossier_detail", dossier_id=dossier_id)
        if dossier_id
        else url_for("dossiers.dossier_list")
    )


# ── Step operations ─────────────────────────────────────────────────────


@protocols_bp.route("/<protocol_id>/steps", methods=["POST"])
@login_required
def step_add(protocol_id: str) -> str:
    """Add a new custom step to the protocol."""
    f = request.form
    step_data = {
        "title": f.get("title", "").strip(),
        "description": f.get("description", "").strip(),
        "cpc_reference": f.get("cpc_reference", "").strip(),
        "deadline_date": _parse_date(f.get("deadline_date", "")),
        "phase": f.get("phase", ""),
    }

    _step, errors, _report = protocol_service.add_step(
        protocol_id, step_data, create_linked_task=False)

    return redirect_after_post(url_for(
        "protocols.protocol_detail", protocol_id=protocol_id,
        **({"erreur": errors[0]} if errors else {})))


def _stored_step(protocol_id: str, step_id: str) -> dict | None:
    protocol = get_protocol(protocol_id) or {}
    return next((s for s in protocol.get("steps", []) or []
                 if s.get("id") == step_id), None)


@protocols_bp.route("/<protocol_id>/steps/<step_id>", methods=["POST"])
@login_required
def step_update(protocol_id: str, step_id: str) -> str:
    """Update a step with optimistic concurrency (re-renders 200 inline form on refusal)."""
    expected = edit_conflict.submitted_etag()
    f = request.form
    data = {}

    if f.get("deadline_date") is not None:
        data["deadline_date"] = _parse_date(f.get("deadline_date", ""))
    if f.get("notes") is not None:
        data["notes"] = f.get("notes", "").strip()
    if f.get("title") is not None:
        data["title"] = f.get("title", "").strip()
    if f.get("description") is not None:
        data["description"] = f.get("description", "").strip()
    # Status changes are restricted to ``step_complete`` (``set_step_status``) so task cascade runs.
    if f.get("confirm_date"):
        data["confirm_date"] = True

    step, errors, report = protocol_service.update_step(
        protocol_id, step_id, data, expected_etag=expected)

    if errors:
        errors, conflict, etag = edit_conflict.resolve_refusal(
            errors,
            submitted=expected,
            reread=lambda: _stored_step(protocol_id, step_id),
            compare_url=url_for("protocols.protocol_detail",
                                protocol_id=protocol_id),
        )
        return _render_detail(
            protocol_id,
            erreur=" ".join(errors),
            conflict=conflict,
            step_form={
                "step_id": step_id,
                "deadline_date": f.get("deadline_date"),
                "notes": f.get("notes"),
                "confirm_date": bool(f.get("confirm_date")),
                "etag": etag,
            },
        )

    notice = ""
    if report.get("aligned") or report.get("diverged") or report.get(
            "failed") or report.get("missing"):
        notice = " ".join(["Échéance modifiée."] + _alignment_notice(report))
    return redirect_after_post(url_for(
        "protocols.protocol_detail", protocol_id=protocol_id,
        **({"message": notice} if notice else {})))


def _step_target(protocol_id: str, step_id: str) -> str:
    """Return submitted target state or fall back to opposite of stored status."""
    target = request.form.get("target")
    if target is not None:
        return target.strip()
    protocol = get_protocol(protocol_id) or {}
    step = next(
        (s for s in protocol.get("steps", []) if s.get("id") == step_id), {}
    )
    return "à_venir" if step.get("status") == "complété" else "complété"


# What the lawyer is told after a click, beyond the step itself.
_STEP_ALREADY = {
    "complété": "Cette étape était déjà complétée — rien n'a été changé.",
    "à_venir": "Cette étape était déjà ouverte — rien n'a été changé.",
}
_TASK_SYNC_NOTICE = {
    "skipped_cancelled": (
        "La tâche liée est annulée : elle n'a pas été modifiée."
    ),
    "failed": (
        "La tâche liée n'a pas pu être mise à jour — vérifiez-la depuis sa "
        "fiche."
    ),
    "missing": (
        "La tâche liée est introuvable ou n'a pas pu être lue : elle n'a pas "
        "été modifiée."
    ),
}


def _step_notice(target: str, outcome: dict) -> str:
    """The French banner for a committed (or no-op) step click, or ``""``."""
    if not outcome.get("changed"):
        return _STEP_ALREADY.get(target, "")
    parts = []
    notice = _TASK_SYNC_NOTICE.get(outcome.get("task_sync", ""))
    if notice:
        parts.append("Étape mise à jour. " + notice)
    if outcome.get("protocol_closed"):
        parts.append(
            "Toutes les étapes sont complétées : le protocole est maintenant "
            "complété."
        )
    if outcome.get("protocol_reopened"):
        parts.append(
            "Le protocole, fermé à sa dernière étape, est de nouveau actif."
        )
    return " ".join(parts)


@protocols_bp.route("/<protocol_id>/steps/<step_id>/complete", methods=["POST"])
@login_required
def step_complete(protocol_id: str, step_id: str) -> str:
    """Set step completion state explicitly (idempotent target rather than toggle)."""
    target = _step_target(protocol_id, step_id)
    _step, errors, outcome = protocol_service.set_step_status(
        protocol_id, step_id, target)

    params = {}
    if errors:
        params["erreur"] = errors[0]
    else:
        notice = _step_notice(target, outcome)
        if notice:
            params["message"] = notice

    return redirect_after_post(_back_url(protocol_id, **params))


@protocols_bp.route("/<protocol_id>/steps/<step_id>/delete", methods=["POST"])
@login_required
def step_delete(protocol_id: str, step_id: str) -> str:
    """Strict-read before deleting custom step; redirect refusals back to protocol page."""
    try:
        protocol = get_protocol_strict(protocol_id)
    except Exception as exc:
        log_unexpected("protocol step delete: read failed", exc_info=False,
                       protocol_id=sanitize_log_value(protocol_id),
                       error_type=type(exc).__name__)
        return redirect_after_post(url_for(
            "protocols.protocol_detail", protocol_id=protocol_id,
            erreur=READ_UNAVAILABLE_ERROR))
    if protocol is None:
        return redirect_after_post(url_for("dossiers.dossier_list"))
    step = next(
        (s for s in (protocol or {}).get("steps", []) if s.get("id") == step_id),
        None,
    )
    success, error = delete_step(protocol_id, step_id)

    if success:
        record_deletion(
            "protocol_step", step_id,
            dossier_id=(protocol or {}).get("dossier_id", "") or "",
            title=(step or {}).get("title", ""),
            status=(step or {}).get("status", ""),
        )

    refused = not success and error not in (STEP_NOT_FOUND, PROTOCOL_NOT_FOUND)
    return redirect_after_post(url_for(
        "protocols.protocol_detail", protocol_id=protocol_id,
        **({"erreur": error} if refused else {})))
