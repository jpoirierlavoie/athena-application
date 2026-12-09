"""Protocol orchestration shared across web routes and the MCP connector.

Model rules live in ``models/protocol.py``; this service handles dossier
snapshots on creation, linked-task deadline alignment when steps move, and
post-commit DAV CTag bumps. Never raises once the model write commits.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Iterable, Optional

from dav.sync import bump_ctag, collection_for
from models import concurrency
from models import protocol as protocol_model
from models import task as task_model
from utils.logging_setup import log_protocol_event, log_unexpected

DEFAULT_TITLE = "Protocole de l'instance"

# The outcomes of aligning ONE linked task, in the report's key order.
ALIGN_OUTCOMES: tuple[str, ...] = (
    "aligned",     # moved with its step (and its collection bumped)
    "unchanged",   # already on the new date
    "diverged",    # its due date was not the step's old one: left alone
    "closed",      # terminée / annulée: a closed task's date is history
    "missing",     # not found — or unreadable (get_task fails open)
    "failed",      # the write was refused, raised, or lost two races
)


def _day(value) -> Optional[date]:
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(timezone.utc)
        return value.date()
    if isinstance(value, date):
        return value
    return None


def _empty_alignment() -> dict:
    return {key: 0 for key in ALIGN_OUTCOMES}


# ── Creation ────────────────────────────────────────────────────────────


def create_protocol(
    dossier: dict,
    protocol_type: str,
    start_date: Optional[datetime],
    *,
    title: str = "",
    notes: str = "",
    inscription_variation: str = "",
    create_linked_tasks: bool = False,
) -> tuple[Optional[dict], list[str], dict]:
    """Create a protocol from *dossier* snapshot; optionally create linked tasks."""
    report = {"tasks_created": 0, "tasks_linked": 0, "tasks_failed": 0}
    default_title = (
        "Protocole préjudiciaire" if protocol_type == "prejudiciaire"
        else DEFAULT_TITLE
    )
    data: dict = {
        "title": (title or "").strip() or default_title,
        "court": dossier.get("tribunal", "") or "",
        "dossier_file_number": dossier.get("file_number", "") or "",
        "dossier_title": dossier.get("title", "") or "",
        "notes": (notes or "").strip(),
    }
    if inscription_variation:
        data["inscription_variation"] = inscription_variation
    protocol, errors = protocol_model.create_protocol(
        dossier.get("id", ""), protocol_type, start_date, data,
        auto_create_tasks=False,
    )
    if protocol is None:
        return None, errors, report
    if create_linked_tasks and protocol.get("steps"):
        made = protocol_model.create_linked_tasks(
            protocol["id"], protocol, protocol["steps"])
        report = {"tasks_created": made["created"],
                  "tasks_linked": made["linked"],
                  "tasks_failed": made["failed"]}
    return protocol, [], report


def _stored_step(protocol_id: str, step_id: str) -> Optional[dict]:
    protocol = protocol_model.get_protocol(protocol_id) or {}
    return next(
        (s for s in protocol.get("steps", []) or [] if s.get("id") == step_id),
        None,
    )


def add_step(
    protocol_id: str,
    step_data: dict,
    *,
    create_linked_task: bool = False,
) -> tuple[Optional[dict], list[str], dict]:
    """Add a step on an active protocol; optionally create/link its task and refresh etag."""
    report = {"task_created": False, "task_linked": False}
    step, errors = protocol_model.add_step(protocol_id, step_data)
    if step is None or not create_linked_task:
        return step, errors, report
    protocol = protocol_model.get_protocol(protocol_id)
    if not protocol:
        log_unexpected("protocol step: linked task skipped, protocol unreadable",
                       protocol_id=protocol_id, step_id=step.get("id"))
        return step, [], report
    made = protocol_model.create_linked_tasks(protocol_id, protocol, [step])
    report = {"task_created": made["created"] == 1,
              "task_linked": made["linked"] == 1}
    return _stored_step(protocol_id, step["id"]) or step, [], report


# ── Edits ───────────────────────────────────────────────────────────────


def update_step(
    protocol_id: str,
    step_id: str,
    data: dict,
    *,
    expected_etag: Optional[str] = None,
) -> tuple[Optional[dict], list[str], dict]:
    """Edit a step on an active protocol and align its linked task if the deadline moved."""
    step, errors = protocol_model.update_step(
        protocol_id, step_id, data, expected_etag=expected_etag)
    if step is None:
        return None, errors, {**_empty_alignment(), "tasks": []}
    moved = step.pop("_deadline_changed", None)
    counts, tasks = _empty_alignment(), []
    if moved is not None and step.get("linked_task_id"):
        counts, tasks = align_linked_tasks_detailed([{
            "step_id": step_id,
            "old": moved["old"],
            "new": moved["new"],
            "linked_task_id": step["linked_task_id"],
        }], protocol_id=protocol_id)
    return step, [], {**counts, "tasks": tasks}


def set_step_status(
    protocol_id: str,
    step_id: str,
    target: str,
    *,
    expected_etag: Optional[str] = None,
) -> tuple[Optional[dict], list[str], dict]:
    """Delegate step status transition (non-toggle) to ``models/protocol``."""
    return protocol_model.set_step_status(
        protocol_id, step_id, target, expected_etag=expected_etag)


def update_protocol(
    protocol_id: str,
    data: dict,
    *,
    expected_etag: Optional[str] = None,
) -> tuple[Optional[dict], list[str], dict]:
    """Edit a protocol and align linked tasks of any recomputed steps."""
    protocol, errors = protocol_model.update_protocol(
        protocol_id, data, expected_etag=expected_etag)
    report = {"moved": 0, "preserved_completed": 0, "preserved_confirmed": 0,
              **_empty_alignment(), "moved_steps": [], "preserved_steps": [],
              "tasks": []}
    if protocol is None:
        return None, errors, report
    recompute = protocol.pop("_recompute", None) or {"moved": [],
                                                    "preserved": []}
    report["moved"] = len(recompute["moved"])
    for entry in recompute["preserved"]:
        report[f"preserved_{entry['reason']}"] += 1
    counts, tasks = align_linked_tasks_detailed(recompute["moved"],
                                                protocol_id=protocol_id)
    report.update(counts)
    report["moved_steps"] = [dict(e) for e in recompute["moved"]]
    report["preserved_steps"] = [dict(e) for e in recompute["preserved"]]
    report["tasks"] = tasks
    return protocol, [], report


# ── Alignment ───────────────────────────────────────────────────────────


def _align_one(task_id: str, old, new) -> tuple[str, Optional[str]]:
    """CAS-move *task_id* from *old* to *new* only if its due date still matches *old*."""
    for _attempt in range(2):
        task = task_model.get_task(task_id)
        if task is None:
            return "missing", None
        if task.get("status") in ("terminée", "annulée"):
            return "closed", None
        due = _day(task.get("due_date"))
        if due == _day(new):
            return "unchanged", None
        if due != _day(old):
            return "diverged", None
        doc, errors = task_model.update_task(
            task_id, {"due_date": new},
            expected_etag=concurrency.etag_of(task),
        )
        if errors and concurrency.is_stale(errors):
            continue
        if errors or doc is None:
            return "failed", None
        return "aligned", doc.get("dossier_id")
    return "failed", None


def align_linked_tasks(
    moved: Iterable[dict], *, protocol_id: str = ""
) -> dict:
    """Align linked tasks still sitting on moved steps' old dates; return outcome counts."""
    counts, _tasks = align_linked_tasks_detailed(moved,
                                                 protocol_id=protocol_id)
    return counts


def align_linked_tasks_detailed(
    moved: Iterable[dict], *, protocol_id: str = ""
) -> tuple[dict, list[dict]]:
    """Like :func:`align_linked_tasks`, also returning per-task outcomes and ``ctag_bumped`` flags (never raises)."""
    report = _empty_alignment()
    entries: list[dict] = []
    touched: set[str] = set()
    for entry in moved:
        task_id = entry.get("linked_task_id")
        if not task_id:
            continue
        try:
            outcome, dossier_id = _align_one(
                task_id, entry.get("old"), entry.get("new"))
        except Exception:
            log_unexpected("protocol: linked task alignment failed",
                           protocol_id=protocol_id, task_id=task_id)
            outcome, dossier_id = "failed", None
        report[outcome] += 1
        collection = collection_for(dossier_id) if outcome == "aligned" else ""
        if collection:
            touched.add(collection)
        entries.append({"task_id": task_id,
                        "step_id": entry.get("step_id", ""),
                        "outcome": outcome, "collection": collection})
    bumped: dict[str, bool] = {}
    for name in sorted(touched):
        try:
            bump_ctag(name)
            bumped[name] = True
        except Exception:
            bumped[name] = False
            log_unexpected("protocol: linked task alignment CTag bump failed",
                           protocol_id=protocol_id)
    tasks = [
        {"task_id": e["task_id"], "step_id": e["step_id"],
         "outcome": e["outcome"],
         "ctag_bumped": bool(e["collection"]) and bumped.get(
             e["collection"], False)}
        for e in entries
    ]
    if any(report.values()):
        log_protocol_event(
            "linked_tasks_aligned", protocol_id,
            outcome="refused" if report["failed"] or report["missing"]
            else "success",
            **report,
        )
    return report, tasks
