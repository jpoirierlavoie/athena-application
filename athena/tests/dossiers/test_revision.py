"""Write-once note revision snapshots (models/revision.py): schema, caller-transaction staging, strict reads, and deletion retention."""

import ast
import os
import pathlib
import sys
from datetime import datetime, timedelta, timezone
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")

with mock.patch("google.cloud.firestore.Client"):
    from models import concurrency, provenance
    from models import revision as rev

from tests._fake_firestore import install  # noqa: E402

ATHENA = pathlib.Path(__file__).resolve().parent.parent.parent
NOW = datetime(2026, 9, 25, 14, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def fake(monkeypatch):
    return install(monkeypatch, rev)


def _build(**over):
    kwargs = {
        "parent_collection": "notes",
        "parent_id": "n1",
        "field": "content",
        "previous_value": "Ancien texte",
        "previous_etag": "e-old",
        "new_etag": "e-new",
        "now": NOW,
    }
    kwargs.update(over)
    return rev.build_revision(**kwargs)


# ── 1. La forme ────────────────────────────────────────────────────────────


def test_the_shape_is_the_rule_7_exception():
    ref, data = _build()
    assert set(data) == {
        "id", "parent_collection", "parent_id", "field", "previous_value",
        "previous_length", "previous_etag", "new_etag", "via", "tool",
        "created_at",
    }
    assert "updated_at" not in data and "etag" not in data
    assert data["created_at"] == NOW
    assert data["previous_length"] == len("Ancien texte")
    assert ref.id == data["id"] and len(data["id"]) == 36
    assert ref.path == f"notes/n1/{rev.SUBCOLLECTION}/{data['id']}"


def test_two_revisions_never_share_an_id():
    assert _build()[1]["id"] != _build()[1]["id"]


def test_the_writer_comes_from_the_provenance_context():
    _, outside = _build()
    assert outside["via"] == "script" and outside["tool"] == ""
    with provenance.writing_via("mcp", tool="edit_analyse"):
        _, inside = _build()
    assert inside["via"] == "mcp" and inside["tool"] == "edit_analyse"


def test_an_empty_previous_value_and_a_legacy_etag_are_legitimate():
    """Empty prior content and missing legacy etag remain valid versions to snapshot."""
    _, data = _build(previous_value="", previous_etag="")
    assert data["previous_value"] == "" and data["previous_etag"] == ""


@pytest.mark.parametrize("field", rev.VALID_FIELDS)
def test_every_declared_field_is_accepted(field):
    # A delete snapshot names no new version: new_etag is empty.
    new_etag = "" if field == rev.DELETE_FIELD else "e-new"
    assert _build(field=field, new_etag=new_etag)[1]["field"] == field


def test_a_delete_snapshot_names_no_new_version():
    """Delete snapshots omit new_etag; empty new_etag elsewhere fails validation."""
    _, data = _build(field=rev.DELETE_FIELD, new_etag="")
    assert data["new_etag"] == ""
    with pytest.raises(rev.RevisionRefused):
        _build(field=rev.DELETE_FIELD, new_etag="e-new")


# ── 2. L'écriture passe par la transaction de l'appelant ──────────────────


def test_building_a_revision_writes_nothing(fake):
    _build()
    assert fake.commits == []


def test_a_guarded_commit_writes_the_revision_and_the_replacement_together(fake):
    fake.seed("notes/n1", {"id": "n1", "content": "Ancien texte", "etag": "e-old"})
    ref, data = _build()
    note_ref = fake.collection("notes").document("n1")
    concurrency.commit_document(
        note_ref,
        {"id": "n1", "content": "Nouveau texte", "etag": "e-new"},
        expected_etag="e-old",
        read_etag="e-old",
        extra_sets=[(ref, data)],
    )
    assert fake.peek("notes/n1")["content"] == "Nouveau texte"
    stored = fake.peek(ref.path)
    assert stored["previous_value"] == "Ancien texte"
    assert stored["new_etag"] == fake.peek("notes/n1")["etag"]
    assert len(fake.commits) == 1
    assert {path for _, path in fake.commits[0].ops} == {"notes/n1", ref.path}


def test_a_stale_replacement_leaves_no_revision_behind(fake):
    """Revisions stage inside caller transaction so failed etag check leaves no revision."""
    fake.seed("notes/n1", {"id": "n1", "content": "Autre texte", "etag": "e-live"})
    ref, data = _build()
    with pytest.raises(concurrency.StaleWrite):
        concurrency.commit_document(
            fake.collection("notes").document("n1"),
            {"id": "n1", "content": "Nouveau texte", "etag": "e-new"},
            expected_etag="e-old",
            extra_sets=[(ref, data)],
        )
    assert fake.peek(ref.path) is None
    assert fake.peek("notes/n1")["content"] == "Autre texte"
    assert fake.peek_collection(f"notes/n1/{rev.SUBCOLLECTION}") == {}


# ── 3. Les refus, avant toute mise en file ────────────────────────────────


def test_the_snapshot_cap_is_inclusive():
    at_cap = "x" * rev.MAX_SNAPSHOT_CHARS
    assert _build(previous_value=at_cap)[1]["previous_length"] == len(at_cap)
    with pytest.raises(rev.RevisionRefused):
        _build(previous_value=at_cap + "x")


def test_the_cap_keeps_a_worst_case_snapshot_under_the_document_limit():
    """Cap ensures 4-byte UTF-8 worst case stays below Firestore's 1 MiB document limit."""
    assert rev.MAX_SNAPSHOT_CHARS * 4 < 1024 * 1024


@pytest.mark.parametrize("over", [
    {"parent_collection": "dossiers"},
    {"parent_collection": "Notes"},
    {"field": "title"},
    {"field": "bloc:I"},
    {"parent_id": ""},
    {"parent_id": "a/b"},
    {"parent_id": ".."},
    {"parent_id": "__name__"},
    {"parent_id": None},
    {"previous_value": None},
    {"previous_value": ["liste"]},
    {"previous_etag": None},
    {"new_etag": ""},
    {"now": datetime(2026, 9, 25, 14, 0)},
    {"now": "2026-09-25"},
])
def test_a_malformed_revision_is_refused_before_it_is_staged(fake, over):
    with pytest.raises(rev.RevisionRefused):
        _build(**over)
    assert fake.commits == []


def test_the_refusal_is_a_value_error():
    assert issubclass(rev.RevisionRefused, ValueError)


# ── 4. Les lectures ───────────────────────────────────────────────────────


def _seed_revisions(fake, n=3, parent="n1"):
    ids = []
    for i in range(n):
        ref, data = _build(
            parent_id=parent, previous_value=f"version {i}",
            now=NOW + timedelta(minutes=i),
        )
        fake.seed(ref.path, data)
        ids.append(data["id"])
    return ids


def test_the_listing_is_newest_first_and_leaves_the_text_out(fake):
    ids = _seed_revisions(fake)
    rows = rev.list_revisions("notes", "n1")
    assert [r["id"] for r in rows] == list(reversed(ids))
    assert all("previous_value" not in r for r in rows)
    assert rows[0]["previous_length"] == len("version 2")


def test_the_listing_can_carry_the_text(fake):
    _seed_revisions(fake)
    rows = rev.list_revisions("notes", "n1", include_values=True)
    assert rows[0]["previous_value"] == "version 2"


def test_the_listing_stays_inside_its_parent(fake):
    _seed_revisions(fake, parent="n1")
    _seed_revisions(fake, n=2, parent="n2")
    assert len(rev.list_revisions("notes", "n1")) == 3
    assert len(rev.list_revisions("notes", "n2")) == 2


def test_the_listing_is_bounded(fake):
    _seed_revisions(fake, n=5)
    assert len(rev.list_revisions("notes", "n1", limit=2)) == 2
    assert len(rev.list_revisions("notes", "n1", limit=0)) == 5
    assert len(rev.list_revisions("notes", "n1", limit=10_000)) == 5


def test_the_listing_needs_no_composite_index(fake, monkeypatch):
    """Single-field order_by with no filter uses automatic subcollection index."""
    seen = []
    server = fake._fake_server
    real = server.run_query

    def spy(request, metadata=None, **kwargs):
        seen.append(request["structured_query"]._pb)
        return real(request, metadata=metadata, **kwargs)

    monkeypatch.setattr(server, "run_query", spy)
    _seed_revisions(fake)
    rev.list_revisions("notes", "n1")
    assert len(seen) == 1
    sq = seen[0]
    assert [o.field.field_path for o in sq.order_by] == ["created_at"]
    assert not sq.HasField("where")


def test_the_listing_fails_open_and_says_so(fake, monkeypatch):
    def boom(*_a, **_kw):
        raise RuntimeError("firestore down")

    monkeypatch.setattr(fake._fake_server, "run_query", boom)
    logged = []
    monkeypatch.setattr(rev, "log_unexpected",
                        lambda msg, **kw: logged.append((msg, kw)))
    assert rev.list_revisions("notes", "n1") == []
    assert logged and logged[0][1] == {"parent_collection": "notes"}


def test_the_listing_of_an_undeclared_parent_is_empty(fake):
    assert rev.list_revisions("dossiers", "d1") == []
    assert rev.list_revisions("notes", "a/b") == []


def test_one_revision_is_read_with_its_text(fake):
    ids = _seed_revisions(fake)
    got = rev.get_revision("notes", "n1", ids[0])
    assert got["previous_value"] == "version 0"
    assert rev.get_revision("notes", "n1", "absent") is None
    assert rev.get_revision("notes", "n2", ids[0]) is None


def test_reading_one_revision_raises_rather_than_inventing_an_absence(
    fake, monkeypatch
):
    def boom(*_a, **_kw):
        raise RuntimeError("firestore down")

    monkeypatch.setattr(fake._fake_server, "batch_get_documents", boom)
    with pytest.raises(RuntimeError):
        rev.get_revision("notes", "n1", "r1")
    with pytest.raises(rev.RevisionRefused):
        rev.get_revision("notes", "n1", "a/b")


# ── 5. Aucun verbe ne modifie ni n'efface une révision ────────────────────

_WRITE_ATTRS = {
    "set", "update", "delete", "create", "add", "commit", "batch",
    "transaction", "bulk_writer", "recursive_delete",
}


def _module_tree(path: pathlib.Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"))


def test_the_module_defines_no_mutating_verb():
    tree = _module_tree(ATHENA / "models" / "revision.py")
    names = [n.name for n in ast.walk(tree)
             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    assert names, "the sweep found no function at all"
    for name in names:
        assert not name.startswith(("update", "delete", "remove", "purge",
                                    "edit", "replace", "set_")), name


def test_the_module_makes_no_write_call():
    """build_revision returns a pair for caller staging and never writes directly."""
    tree = _module_tree(ATHENA / "models" / "revision.py")
    calls = [n.func.attr for n in ast.walk(tree)
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)]
    assert "collection" in calls, "the sweep is not reading the module"
    assert not (set(calls) & _WRITE_ATTRS), set(calls) & _WRITE_ATTRS


def _reaches_the_subcollection(node: ast.AST) -> bool:
    """Matches .collection('revisions') or .collection(revision.SUBCOLLECTION) calls."""
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr == "collection" and node.args):
        return False
    arg = node.args[0]
    if isinstance(arg, ast.Constant):
        return arg.value == rev.SUBCOLLECTION
    return (
        isinstance(arg, ast.Attribute) and arg.attr == "SUBCOLLECTION"
        and isinstance(arg.value, ast.Name)
        and arg.value.id in ("revision", "rev", "revision_model")
    )


def test_no_other_module_reaches_the_revisions_subcollection():
    """Revisions stay retained on note deletion; only models/revision addresses the subcollection."""
    offenders = []
    scanned = 0
    for path in ATHENA.rglob("*.py"):
        rel = path.relative_to(ATHENA).as_posix()
        if rel.startswith(("tests/", "venv/", ".venv/")) or "/site-packages/" in rel:
            continue
        if rel == "models/revision.py":
            continue
        scanned += 1
        for node in ast.walk(_module_tree(path)):
            if _reaches_the_subcollection(node):
                offenders.append(f"{rel}:{node.lineno}")
    assert scanned > 50, "the sweep did not walk the source tree"
    assert offenders == []


@pytest.mark.parametrize("snippet, flagged", [
    ('db.collection("notes").document(i).collection("revisions")', True),
    ('ref.collection(revision.SUBCOLLECTION).document(r).delete()', True),
    ('ref.collection(rev.SUBCOLLECTION)', True),
    ('ref.collection("analyses")', False),
    ('ref.collection(SUBCOLLECTION)', False),
    ('merged["revisions"] = revisions[-25:]', False),
])
def test_the_subcollection_sweep_catches_what_it_claims(snippet, flagged):
    tree = ast.parse(snippet)
    assert any(_reaches_the_subcollection(n) for n in ast.walk(tree)) is flagged


def _cascades_blindly(node: ast.AST) -> bool:
    """Matches recursive_delete(ref) or zero-argument ref.collections() calls."""
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
        return False
    if node.func.attr == "recursive_delete":
        return True
    return node.func.attr == "collections" and not node.args and not node.keywords


def test_no_module_cascades_into_subcollections_blindly():
    """Forbids recursive_delete / zero-arg collections() walks that would erase retained note revisions."""
    offenders, scanned = [], 0
    for path in ATHENA.rglob("*.py"):
        rel = path.relative_to(ATHENA).as_posix()
        if rel.startswith(("tests/", "venv/", ".venv/")) or "/site-packages/" in rel:
            continue
        scanned += 1
        for node in ast.walk(_module_tree(path)):
            if _cascades_blindly(node):
                offenders.append(f"{rel}:{node.lineno}")
    assert scanned > 50, "the sweep did not walk the source tree"
    assert offenders == []


@pytest.mark.parametrize("snippet, flagged", [
    ("db.recursive_delete(note_ref)", True),
    ("for sub in note_ref.collections():\n    pass", True),
    ('ref.collection("revisions")', False),
    ("db.collections", False),
    ('client.collections("x")', False),
])
def test_the_blind_cascade_sweep_catches_what_it_claims(snippet, flagged):
    tree = ast.parse(snippet)
    assert any(_cascades_blindly(n) for n in ast.walk(tree)) is flagged


# ── 6. Callers always pass non-None expected_etag ──────────────────────
# commit_document/commit_delete are atomic with extra_sets only when expected_etag is non-None.

_GUARDED_COMMITS = ("commit_document", "commit_delete")


def revision_caller_violations(source: str, label: str) -> list[str]:
    """Functions calling build_revision without a guarded commit_document/commit_delete expected_etag."""
    violations = []
    for fn in ast.walk(ast.parse(source)):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        calls = [n for n in ast.walk(fn) if isinstance(n, ast.Call)]

        def _named(call, name):
            f = call.func
            return (isinstance(f, ast.Name) and f.id == name) or (
                isinstance(f, ast.Attribute) and f.attr == name)

        if not any(_named(c, "build_revision") for c in calls):
            continue
        commits = [c for c in calls
                   if any(_named(c, name) for name in _GUARDED_COMMITS)]
        if not commits:
            violations.append(f"{label}:{fn.name} builds a revision it never commits "
                              "through commit_document or commit_delete")
        for c in commits:
            etag = next((k.value for k in c.keywords if k.arg == "expected_etag"), None)
            if etag is None or (isinstance(etag, ast.Constant) and etag.value is None):
                violations.append(f"{label}:{fn.name}:{c.lineno} guarded commit "
                                  "without an expected_etag (legacy, non-atomic)")
    return violations


def test_every_revision_is_committed_on_the_guarded_path():
    offenders = []
    for path in ATHENA.rglob("*.py"):
        rel = path.relative_to(ATHENA).as_posix()
        if rel.startswith(("tests/", "venv/", ".venv/")) or "/site-packages/" in rel:
            continue
        if rel == "models/revision.py":
            continue
        offenders += revision_caller_violations(path.read_text(encoding="utf-8"), rel)
    assert offenders == []


@pytest.mark.parametrize("snippet, flagged", [
    ("def f(ref, d, e):\n"
     "    r = revision.build_revision(**kw)\n"
     "    concurrency.commit_document(ref, d, expected_etag=e, extra_sets=[r])\n",
     False),
    ("def f(ref, d):\n"
     "    r = build_revision(**kw)\n"
     "    commit_document(ref, d, expected_etag=None, extra_sets=[r])\n",
     True),
    ("def f(ref, d):\n"
     "    r = build_revision(**kw)\n"
     "    commit_document(ref, d, extra_sets=[r])\n",
     True),
    ("def f(ref):\n"
     "    r, data = build_revision(**kw)\n"
     "    r.set(data)\n",
     True),
    ("def f(ref, d):\n    commit_document(ref, d, expected_etag=None)\n", False),
    ("def f(ref, e):\n"
     "    r = revision.build_revision(**kw)\n"
     "    concurrency.commit_delete(ref, expected_etag=e, extra_sets=[r])\n",
     False),
    ("def f(ref):\n"
     "    r = build_revision(**kw)\n"
     "    commit_delete(ref, expected_etag=None, extra_sets=[r])\n",
     True),
])
def test_the_guarded_path_sweep_catches_what_it_claims(snippet, flagged):
    assert bool(revision_caller_violations(snippet, "snippet")) is flagged
