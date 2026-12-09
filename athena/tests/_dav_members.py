"""Patch dav/dossier_collections strict readers with in-memory hearings, tasks, and notes,
scoped by dossier_id and filtered through hearing confirmation defaults."""

from typing import Iterable


def _scoped(rows: Iterable[dict], dossier_id: str) -> list[dict]:
    if dossier_id:
        return [r for r in rows if r.get("dossier_id") == dossier_id]
    return [r for r in rows if not r.get("dossier_id")]


def patch_members(monkeypatch, dc, *, hearings=(), tasks=(), notes=()) -> None:
    """Point dc's six strict member readers at in-memory row lists."""
    from models import hearing as hearing_model

    hearings, tasks, notes = list(hearings), list(tasks), list(notes)

    def _hearings(dossier_id, *, include_unconfirmed):
        return hearing_model._filter_confirmation(
            _scoped(hearings, dossier_id), include_unconfirmed)

    monkeypatch.setattr(dc, "list_hearings_strict", _hearings)
    monkeypatch.setattr(
        dc, "list_hearings_without_dossier_strict",
        lambda *, include_unconfirmed: _hearings("", include_unconfirmed=include_unconfirmed))
    monkeypatch.setattr(dc, "list_tasks_strict", lambda dossier_id: _scoped(tasks, dossier_id))
    monkeypatch.setattr(dc, "list_tasks_without_dossier_strict", lambda: _scoped(tasks, ""))

    def _notes(dossier_id, *, include_analyse):
        rows = _scoped(notes, dossier_id)
        return rows if include_analyse else [n for n in rows if not n.get("is_analyse")]

    monkeypatch.setattr(dc, "list_notes_strict", _notes)
    monkeypatch.setattr(
        dc, "list_notes_without_dossier_strict",
        lambda *, include_analyse: _notes("", include_analyse=include_analyse))
