"""Shared Firestore fault-injection helpers simulating lost document commit responses
and subsequent read outages on tests/_fake_firestore.py."""

from google.api_core.exceptions import AlreadyExists


def _record_id(server, write) -> str:
    rel = server.rel(server._write_name(getattr(write, "_pb", write)))
    parts = rel.split("/")
    if len(parts) == 2 and parts[0] == "documents":
        return parts[1]
    return ""


def lose_answer_then_unreadable(fake, monkeypatch, *, land=True, skip_ids=(),
                                retry_answers_exists=False) -> dict:
    """Simulate a commit write whose response is lost (optionally landing) followed by read failures."""
    server = fake._fake_server
    real_commit, real_get = server.commit, server.batch_get_documents
    state = {"armed": True, "dead": None}

    def _commit(request, metadata=None, **kwargs):
        if state["armed"]:
            for write in request.get("writes") or []:
                record_id = _record_id(server, write)
                if record_id and record_id not in skip_ids:
                    state["armed"], state["dead"] = False, record_id
                    if retry_answers_exists:
                        real_commit(request, metadata=metadata, **kwargs)
                        raise AlreadyExists("409 Document already exists")
                    if land:
                        real_commit(request, metadata=metadata, **kwargs)
                    raise RuntimeError("connection reset")
        return real_commit(request, metadata=metadata, **kwargs)

    def _get(request, metadata=None, **kwargs):
        dead = state["dead"]
        if dead and any(server.rel(str(name)) == f"documents/{dead}"
                        for name in request.get("documents") or []):
            raise RuntimeError("firestore unreadable")
        return real_get(request, metadata=metadata, **kwargs)

    monkeypatch.setattr(server, "commit", _commit)
    monkeypatch.setattr(server, "batch_get_documents", _get)
    return state


def unreadable_after_commit(fake, monkeypatch, record_id: str) -> dict:
    """Fail all subsequent reads of record_id after its commit until state['dead'] is cleared."""
    server = fake._fake_server
    real_commit, real_get = server.commit, server.batch_get_documents
    state = {"dead": None}

    def _commit(request, metadata=None, **kwargs):
        response = real_commit(request, metadata=metadata, **kwargs)
        if any(_record_id(server, w) == record_id
               for w in request.get("writes") or []):
            state["dead"] = record_id
        return response

    def _get(request, metadata=None, **kwargs):
        dead = state["dead"]
        if dead and any(server.rel(str(name)) == f"documents/{dead}"
                        for name in request.get("documents") or []):
            raise RuntimeError("firestore unreadable")
        return real_get(request, metadata=metadata, **kwargs)

    monkeypatch.setattr(server, "commit", _commit)
    monkeypatch.setattr(server, "batch_get_documents", _get)
    return state


def unreadable_documents(fake, monkeypatch, *paths: str) -> dict:
    """Fail reads on paths until state['paths'] is cleared, recording refused paths."""
    server = fake._fake_server
    real_get = server.batch_get_documents
    state = {"paths": set(paths), "refused": []}

    def _get(request, metadata=None, **kwargs):
        for name in request.get("documents") or []:
            rel = server.rel(str(name))
            if rel in state["paths"]:
                state["refused"].append(rel)
                raise RuntimeError("firestore unreadable")
        return real_get(request, metadata=metadata, **kwargs)

    monkeypatch.setattr(server, "batch_get_documents", _get)
    return state
