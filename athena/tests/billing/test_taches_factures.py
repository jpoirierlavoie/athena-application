"""Daily overdue invoice cron sweep, kill switch, strict read guards, cron.yaml schedule, and read-only preview alignment."""

import logging
import os
import pathlib
import re
import sys
import textwrap
from datetime import date, datetime, timedelta, timezone
from unittest import mock
from zoneinfo import ZoneInfo

import pytest
from google.api_core import exceptions as gexc

_ATHENA = pathlib.Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(_ATHENA))

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")

with mock.patch("google.cloud.firestore.Client"):
    from models import full_reads
    from models import invoice as invoice_model
    import routes.taches_factures as tf
    import routes.tasks as tasks_routes
    import scripts.apercu_factures_echues as apercu

from flask import Flask  # noqa: E402

from config import Config  # noqa: E402
from tests._fake_firestore import install  # noqa: E402
from tests._frozen_clock import freeze_deadlines  # noqa: E402
from tests._real_app_probe import run_probe  # noqa: E402
from tz import MTL  # noqa: E402
from utils.format_fr import format_cents_fr  # noqa: E402

UTC = timezone.utc
CRON = {"X-Appengine-Cron": "true"}
URL = "/taches/factures/retards"
TODAY = date(2031, 3, 5)
RUN = datetime(2031, 3, 5, 9, 0, tzinfo=MTL).astimezone(UTC)
TORONTO = ZoneInfo("America/Toronto")


def _mtl(*parts: int) -> datetime:
    return datetime(*parts, tzinfo=MTL).astimezone(UTC)


def _toronto(*parts: int, fold: int = 0) -> datetime:
    """Montreal wall-clock instant in ``America/Toronto`` with DST ``fold`` disambiguation."""
    return datetime(*parts, tzinfo=TORONTO, fold=fold).astimezone(UTC)


def _fake_modules() -> list:
    return [m for n, m in sorted(sys.modules.items())
            if (n.startswith("models.") or n == "dav.sync")
            and getattr(m, "db", None) is not None]


@pytest.fixture
def fake(monkeypatch):
    f = install(monkeypatch, *_fake_modules())
    freeze_deadlines(monkeypatch, RUN)
    monkeypatch.setattr(Config, "FACTURES_RETARD_ACTIF", True)
    return f


@pytest.fixture
def client(fake):
    app = Flask(__name__)
    app.register_blueprint(tf.taches_factures_bp)
    return app.test_client()


def _seed(fake, iid: str, *, due: date | None, status: str = "envoyée",
          paid: int = 0, **over) -> None:
    doc = {
        "id": iid, "invoice_number": f"2031-F{iid[-3:]}", "status": status,
        "dossier_id": "dos-9", "dossier_file_number": "2031-009",
        "client_id": "cli-9", "client_name": "Cliente Exemple",
        "date": datetime(2031, 1, 6, tzinfo=UTC),
        "due_date": (datetime(due.year, due.month, due.day, tzinfo=UTC)
                     if due else None),
        "total": 57312, "retainer_applied": 0, "amount_due": 57312,
        "amount_paid": paid, "etag": f"etag-{iid}", "created_via": "web",
    }
    doc.update(over)
    fake.seed(f"invoices/{iid}", doc)


def _seed_run(fake) -> None:
    _seed(fake, "inv-001", due=date(2031, 3, 1))
    _seed(fake, "inv-002", due=date(2031, 3, 4))
    _seed(fake, "inv-003", due=date(2031, 3, 5))
    _seed(fake, "inv-004", due=date(2031, 2, 1))
    _seed(fake, "inv-005", due=date(2031, 2, 1), paid=57312)
    _seed(fake, "inv-006", due=date(2031, 2, 1), status="en_retard")
    _seed(fake, "inv-007", due=date(2031, 2, 1), status="brouillon")
    _seed(fake, "inv-008", due=date(2031, 2, 1), status="payée", paid=57312)


def _status(fake, iid: str) -> str:
    return fake.peek(f"invoices/{iid}")["status"]


def _sweep_lines(caplog) -> list[dict]:
    return [r.json_fields for r in caplog.records
            if getattr(r, "json_fields", {}).get("event") == "invoice_overdue_sweep"]


def _run(client, caplog=None):
    if caplog is None:
        return client.get(URL, headers=CRON)
    with caplog.at_level(logging.INFO, logger="pallas.invoice"):
        return client.get(URL, headers=CRON)



@pytest.mark.parametrize("headers", [{}, {"X-Appengine-Cron": "false"},
                                     {"X-Appengine-Cron": "True"},
                                     {"X-AppEngine-QueueName": "portail"}],
                         ids=["none", "false", "capitalised", "a-queue"])
def test_403_without_the_cron_header_and_nothing_read(fake, client, headers):
    _seed_run(fake)
    fake.reset_logs()
    assert client.get(URL, headers=headers).status_code == 403
    assert fake.reads == [] and fake.commits == []


def test_the_switch_off_reads_and_writes_nothing(fake, client, monkeypatch, caplog):
    _seed_run(fake)
    monkeypatch.setattr(Config, "FACTURES_RETARD_ACTIF", False)
    fake.reset_logs()
    resp = _run(client, caplog)
    assert resp.status_code == 200 and resp.get_json() == {"actif": False}
    assert fake.reads == [] and fake.commits == []
    assert _sweep_lines(caplog) == []
    assert _status(fake, "inv-004") == "envoyée"

_SWITCH_LINE = re.compile(r'  FACTURES_RETARD_ACTIF: "(true|false)"')


def _switch_value(app_yaml: str) -> str:
    """The switch's value in *app_yaml* — once it is proved set by exactly
    one line outside the comments, in the form config.py reads."""
    lines = [line for line in app_yaml.splitlines()
             if "FACTURES_RETARD_ACTIF" in line
             and not line.lstrip().startswith("#")]
    assert len(lines) == 1, lines
    found = _SWITCH_LINE.fullmatch(lines[0])
    assert found, lines[0]
    return found.group(1)


def test_the_switch_follows_the_outlook_mirror_precedent():
    """Switch setting follows the single-line config convention without pinning active deploy state."""
    config = (_ATHENA / "config.py").read_text(encoding="utf-8")
    for name in ("MIROIR_OUTLOOK_ACTIF", "FACTURES_RETARD_ACTIF"):
        assert (f'os.environ.get("{name}", "true").lower() == "true"'
                in config), name
    assert _switch_value((_ATHENA / "app.yaml").read_text(encoding="utf-8")) in (
        "true", "false")


@pytest.mark.parametrize("value", ["true", "false"], ids=["switch-on", "rollback"])
def test_the_runbooks_one_line_commit_passes_this_suite(value):
    """Toggling ``FACTURES_RETARD_ACTIF`` in ``app.yaml`` keeps tests green under both ``true`` and ``false``."""
    lines = (_ATHENA / "app.yaml").read_text(encoding="utf-8").splitlines()
    setting = f'FACTURES_RETARD_ACTIF: "{value}"'
    edited = [f"  {setting}" if _SWITCH_LINE.fullmatch(line) else line
              for line in lines]
    assert len(edited) == len(lines)
    assert sum(a != b for a, b in zip(lines, edited)) <= 1
    assert _switch_value("\n".join(edited)) == value



def _fail_invoice_queries(monkeypatch, fake) -> list:
    server = fake._fake_server
    real = server.run_query
    failures = []

    def failing(request, metadata=None, **kwargs):
        query = request["structured_query"]._pb
        if any(f.collection_id == "invoices" for f in query.from_):
            failures.append(1)
            raise gexc.ServiceUnavailable("injected query failure")
        return real(request, metadata=metadata, **kwargs)

    monkeypatch.setattr(server, "run_query", failing)
    return failures


def test_a_failed_read_writes_nothing_and_says_so(fake, client, monkeypatch, caplog):
    _seed_run(fake)
    failures = _fail_invoice_queries(monkeypatch, fake)
    fake.reset_logs()
    resp = _run(client, caplog)
    assert failures
    assert resp.status_code == 200
    assert resp.get_json() == {"actif": True, "erreur": "lecture"}
    assert fake.commits == []
    (line,) = _sweep_lines(caplog)
    assert line == {"event": "invoice_overdue_sweep", "outcome": "failure",
                    "reason": "lecture", "error_type": "ServiceUnavailable"}
    (record,) = [r for r in caplog.records
                 if getattr(r, "json_fields", {}).get("event") == "invoice_overdue_sweep"]
    assert record.levelno == logging.ERROR


def test_a_truncated_read_writes_nothing(fake, client, monkeypatch, caplog):
    """Past the read's cap the rows are not the collection: never « these
    are all the sent invoices »."""
    _seed_run(fake)
    monkeypatch.setattr(full_reads, "FULL_READ_CAP", 2)
    fake.reset_logs()
    resp = _run(client, caplog)
    assert resp.get_json() == {"actif": True, "erreur": "lecture"}
    assert fake.commits == []
    (line,) = _sweep_lines(caplog)
    assert line["error_type"] == "TruncatedRead"


def test_the_read_is_one_strict_equality_on_the_sent_status(fake):
    """A single-field equality and no order: the automatic index serves it
    (firestore.indexes.json declares no override on invoices.status)."""
    _seed_run(fake)
    rows = invoice_model.list_sent_invoices_strict()
    assert sorted(r["id"] for r in rows) == [
        "inv-001", "inv-002", "inv-003", "inv-004", "inv-005"]
    import json
    indexes = json.loads((_ATHENA.parent / "firestore.indexes.json").read_text(
        encoding="utf-8"))
    assert not [o for o in indexes.get("fieldOverrides", [])
                if o.get("collectionGroup") == "invoices"
                and o.get("fieldPath") == "status"]



def test_it_marks_exactly_the_overdue_longest_late_first(fake, client, caplog):
    _seed_run(fake)
    fake.reset_logs()
    resp = _run(client, caplog)
    counts = {"seen": 5, "overdue": 3, "marked": 3, "refused": 0,
              "errors": 0, "remaining": 0}
    assert resp.status_code == 200
    assert resp.get_json() == {"actif": True, **counts}
    assert [_status(fake, f"inv-00{n}") for n in range(1, 9)] == [
        "en_retard", "en_retard", "envoyée", "en_retard", "envoyée",
        "en_retard", "brouillon", "payée"]
    marked = [path for c in fake.commits for _op, path in c.ops]
    assert marked == ["invoices/inv-004", "invoices/inv-001", "invoices/inv-002"]
    assert all(c.transaction is not None for c in fake.commits)
    (line,) = _sweep_lines(caplog)
    assert line == {"event": "invoice_overdue_sweep", "outcome": "success",
                    **counts}


def test_every_mark_is_stamped_cron_and_says_the_due_date_caused_it(
        fake, client, caplog):
    _seed_run(fake)
    _run(client, caplog)
    stored = fake.peek("invoices/inv-004")
    assert stored["updated_via"] == "cron" and stored["created_via"] == "web"
    assert stored["etag"] != "etag-inv-004"
    changes = [r.json_fields for r in caplog.records
               if getattr(r, "json_fields", {}).get("event") == "invoice_status_changed"]
    assert len(changes) == 3
    for line in changes:
        assert (line["from_status"], line["to_status"]) == ("envoyée", "en_retard")
        assert (line["cause"], line["via"]) == ("echeance", "cron")


def test_a_second_run_is_idempotent(fake, client, caplog):
    _seed_run(fake)
    _run(client)
    fake.reset_logs()
    resp = _run(client, caplog)
    assert resp.get_json() == {"actif": True, "seen": 2, "overdue": 0,
                               "marked": 0, "refused": 0, "errors": 0,
                               "remaining": 0}
    assert fake.commits == []
    (line,) = _sweep_lines(caplog)
    assert line["marked"] == 0


def test_the_cap_and_the_remaining_count(fake, client):
    assert invoice_model.OVERDUE_SWEEP_CAP == 100
    for n in range(103):
        _seed(fake, f"inv-{n:03d}", due=date(2030, 11, 1) + timedelta(days=n))
    first = _run(client).get_json()
    assert (first["seen"], first["overdue"], first["marked"], first["remaining"]) == (
        103, 103, 100, 3)
    waiting = sorted(iid for iid, doc in fake.peek_collection("invoices").items()
                     if doc["status"] == "envoyée")
    assert waiting == ["inv-100", "inv-101", "inv-102"]
    second = _run(client).get_json()
    assert (second["seen"], second["marked"], second["remaining"]) == (3, 3, 0)
    fake.reset_logs()
    third = _run(client).get_json()
    assert (third["seen"], third["marked"]) == (0, 0) and fake.commits == []


def test_an_invoice_changed_since_the_read_is_refused_never_overwritten(
        fake, client, monkeypatch, caplog):
    """Invoices modified after read fail etag checks during sweep and wait for the next run."""
    _seed_run(fake)
    real = invoice_model.list_sent_invoices_strict

    def read_then_change():
        rows = real()
        fake.external_write("invoices/inv-001", {
            **fake.peek("invoices/inv-001"), "status": "payée",
            "amount_paid": 57312, "etag": "etag-paid"})
        fake.external_write("invoices/inv-002", {
            **fake.peek("invoices/inv-002"), "notes": "Relance envoyée.",
            "etag": "etag-edited"})
        return rows

    monkeypatch.setattr(invoice_model, "list_sent_invoices_strict", read_then_change)
    body = _run(client, caplog).get_json()
    assert (body["marked"], body["refused"], body["errors"]) == (1, 2, 0)
    assert _status(fake, "inv-001") == "payée"
    assert fake.peek("invoices/inv-001")["etag"] == "etag-paid"
    assert _status(fake, "inv-002") == "envoyée"
    assert fake.peek("invoices/inv-002")["etag"] == "etag-edited"
    assert _status(fake, "inv-004") == "en_retard"
    refusals = [r.json_fields for r in caplog.records
                if getattr(r, "json_fields", {}).get("event") == "invoice_refused"]
    assert sorted((r["invoice_id"], r["reason"]) for r in refusals) == [
        ("inv-001", "stale_etag"), ("inv-002", "stale_etag")]
    monkeypatch.setattr(invoice_model, "list_sent_invoices_strict", real)
    assert _run(client).get_json()["marked"] == 1
    assert _status(fake, "inv-002") == "en_retard"


def test_a_run_in_the_evening_band_marks_nothing_due_that_day(
        fake, client, monkeypatch):
    """Sweep judges overdue boundaries strictly on Montreal calendar day, never UTC day."""
    _seed(fake, "inv-031", due=date(2031, 3, 4))
    freeze_deadlines(monkeypatch,
                     datetime(2031, 3, 4, 21, 30, tzinfo=MTL).astimezone(UTC))
    fake.reset_logs()
    body = _run(client).get_json()
    assert (body["seen"], body["overdue"], body["marked"], body["refused"]) == (
        1, 0, 0, 0)
    assert fake.commits == [] and _status(fake, "inv-031") == "envoyée"


def test_errors_are_counted_and_the_run_goes_on(fake, client, monkeypatch, caplog):
    _seed_run(fake)
    _seed(fake, "inv-011", due=date(2031, 2, 3), amount_due="1 234,56")
    _seed(fake, "inv-012", due=date(2031, 2, 3))
    _seed(fake, "inv-013", due=date(2031, 2, 3))

    def refuse_inv_012(info):
        if any(path == "invoices/inv-012" for _op, path in info.ops):
            raise gexc.PermissionDenied("injected commit failure")

    remove = fake.add_commit_hook(refuse_inv_012)
    real = invoice_model.update_status_report

    def raise_on_inv_013(invoice_id, *a, **k):
        if invoice_id == "inv-013":
            raise RuntimeError("a defect")
        return real(invoice_id, *a, **k)

    monkeypatch.setattr(invoice_model, "update_status_report", raise_on_inv_013)
    try:
        body = _run(client, caplog).get_json()
    finally:
        remove()
    assert body == {"actif": True, "seen": 8, "overdue": 5, "marked": 3,
                    "refused": 0, "errors": 3, "remaining": 0}
    assert [_status(fake, i) for i in ("inv-011", "inv-012", "inv-013")] == [
        "envoyée"] * 3
    assert {_status(fake, i) for i in ("inv-001", "inv-002", "inv-004")} == {
        "en_retard"}
    lines = {r.getMessage(): r.json_fields for r in caplog.records
             if getattr(r, "json_fields", {}).get("event") == "unexpected"}
    assert sorted(lines) == ["invoice lateness unreadable",
                             "invoice overdue sweep: mark raised",
                             "invoice status update failed"]
    assert {message: line["invoice_id"] for message, line in lines.items()} == {
        "invoice lateness unreadable": "inv-011",
        "invoice status update failed": "inv-012",
        "invoice overdue sweep: mark raised": "inv-013",
    }
    assert lines["invoice lateness unreadable"]["field"] == "amount_due"
    assert not [r for r in caplog.records
                if "1 234,56" in logging.Formatter().format(r)]



def _adapter(*blueprints):
    app = Flask(__name__)
    for bp in blueprints:
        app.register_blueprint(bp)
    return app.url_map.bind("localhost")


@pytest.mark.parametrize("order", ["tasks-first", "sweep-first"])
def test_the_route_never_collides_with_the_task_list(order):
    """Literal ``/taches/factures/retards`` takes priority over ``/taches/<task_id>``."""
    bps = [tasks_routes.tasks_bp, tf.taches_factures_bp]
    if order == "sweep-first":
        bps.reverse()
    adapter = _adapter(*bps)
    assert adapter.match(URL, method="GET")[0] == "taches_factures.retards"
    task_id = "0b5e6f3a-1c2d-4e5f-8a9b-0c1d2e3f4a5b"
    assert adapter.match(f"/taches/{task_id}", method="GET")[0] == "tasks.task_detail"
    assert adapter.match(f"/taches/{task_id}/edit", method="GET")[0] == "tasks.task_edit"
    from werkzeug.exceptions import MethodNotAllowed
    with pytest.raises(MethodNotAllowed):
        adapter.match(URL, method="POST")


_REAL_APP_PROBE = textwrap.dedent('''
    import json

    import main
    from config import Config
    from security import csrf

    app = main.app
    exempt = {getattr(b, "name", b) for b in csrf._exempt_blueprints}
    bp = app.blueprints.get("taches_factures")
    endpoint, _args = app.url_map.bind("localhost").match(
        "/taches/factures/retards", method="GET")
    print("@@TACHES_FACTURES@@" + json.dumps({
        "registered": bp is not None,
        "import_name": bp.import_name if bp is not None else None,
        "exempt": "taches_factures" in exempt,
        "endpoint": endpoint,
        "rules": sorted(r.rule for r in app.url_map.iter_rules()
                        if r.endpoint.startswith("taches_factures.")),
        "switch_default": Config.FACTURES_RETARD_ACTIF,
    }))
''')


def test_the_real_app_registers_the_sweep_csrf_exempt():
    env = {**os.environ}
    env.pop("ENV", None)
    env.pop("FACTURES_RETARD_ACTIF", None)
    found = run_probe(_REAL_APP_PROBE, "@@TACHES_FACTURES@@", env=env, timeout=120)
    assert found == {
        "registered": True, "import_name": "routes.taches_factures",
        "exempt": True, "endpoint": "taches_factures.retards",
        "rules": ["/taches/factures/retards"],
        "switch_default": True,
    }


def _cron_jobs() -> list[dict]:
    """Parse flat ``cron.yaml`` entries without adding a YAML dependency."""
    jobs: list[dict] = []
    for raw in (_ATHENA.parent / "cron.yaml").read_text(encoding="utf-8").splitlines():
        line = raw.split(" #", 1)[0].rstrip()
        if not line.strip() or line.lstrip().startswith("#") or line == "cron:":
            continue
        if line.startswith("- "):
            jobs.append({})
            line = line[2:]
        key, _, value = line.strip().partition(":")
        jobs[-1][key.strip()] = value.strip()
    return jobs


def test_cron_yaml_schedules_the_sweep_at_nine_montreal_time():
    """``cron.yaml`` uses canonical ``America/Toronto`` timezone (aliased by ``America/Montreal``)."""
    (job,) = [j for j in _cron_jobs() if j.get("url") == URL]
    assert job["schedule"] == "every day 09:00"
    from utils import cron_schedule
    assert job["schedule"] == cron_schedule.daily_en("factures")
    assert cron_schedule.DAILY_JOBS["factures"] == URL
    assert apercu.SWEEP_TIME == cron_schedule.daily_time()
    assert job["schedule"] == f"every day {apercu.SWEEP_TIME:%H:%M}"
    assert job["timezone"] == "America/Toronto"
    assert job["timezone"] == TORONTO.key
    assert job["target"] == "default"
    # Every other job keeps its entry: the file REPLACES the whole table.
    assert {j["url"] for j in _cron_jobs()} >= {
        "/taches/portail/reconciliation", "/taches/bookings/sync",
        "/taches/outlook/sync", URL}


def test_cron_yamls_zone_keeps_the_apps_clock_all_year():
    """Verify ``America/Toronto`` matches ``tz.MTL`` across every DST transition."""
    start = datetime(2031, 1, 1, tzinfo=UTC)
    for hours in range(366 * 24):
        instant = start + timedelta(hours=hours)
        assert (instant.astimezone(TORONTO).utcoffset()
                == instant.astimezone(MTL).utcoffset()), instant
    assert _toronto(2031, 3, 9, 9, 0) == datetime(2031, 3, 9, 13, 0, tzinfo=UTC)
    assert _toronto(2031, 3, 8, 9, 0) == datetime(2031, 3, 8, 14, 0, tzinfo=UTC)
    assert _toronto(2031, 11, 2, 9, 0) == datetime(2031, 11, 2, 14, 0, tzinfo=UTC)
    assert _toronto(2031, 11, 1, 9, 0) == datetime(2031, 11, 1, 13, 0, tzinfo=UTC)


def test_no_text_restates_the_job_count():
    """cron.yaml is the one list of the jobs (« One source per list »): the
    texts that said « three » no longer count them."""
    texts = {
        "cron.yaml": (_ATHENA.parent / "cron.yaml").read_text(encoding="utf-8"),
        "DEPLOYMENT.md": (_ATHENA.parent / "DEPLOYMENT.md").read_text(encoding="utf-8"),
        "deployment_inventory": (_ATHENA / "utils" / "deployment_inventory.py"
                                 ).read_text(encoding="utf-8"),
        "deployment_probe": (_ATHENA / "utils" / "deployment_probe.py"
                             ).read_text(encoding="utf-8"),
    }
    for name, text in texts.items():
        flat = " ".join(text.split()).lower()
        for stale in ("trois tâches cron", "three cron jobs",
                      "carrying three jobs", "compte trois", "all three cron"):
            assert stale not in flat, (name, stale)


def _header(day: str) -> str:
    """Build the expected preview header line for the scheduled 09:00 run."""
    return (
        f"Aperçu du prochain balayage des factures échues : le {day}, à 9 h "
        "(heure de Montréal). LECTURE SEULE : rien n'a été écrit.")

_TODAY_RUN = (
    "Ce balayage est celui d'aujourd'hui, à 9 h : trop tôt pour un "
    "interrupteur envoyé après cet aperçu, à moins que sa version ne serve "
    "avant cette heure. Sinon, relancez cet aperçu après 9 h : il nommera le "
    "balayage du lendemain.")


def _closing(day: str) -> list[str]:
    """Build the expected preview closing lines for readiness and cap wording."""
    return [
        "Ce balayage ne marque cette liste que si l'interrupteur "
        "FACTURES_RETARD_ACTIF est allumé en production — son commit envoyé, "
        f"sa version servie — avant le {day} à 9 h. Sinon, son premier "
        "balayage sera celui d'un jour suivant, et les factures devenues "
        "échues entre-temps, que cette liste ne montre pas, seront marquées "
        "elles aussi, ce jour-là ou les suivants : relancez alors cet aperçu "
        "après ce 9 h, et revoyez sa liste avant le balayage qu'il nommera.",
        "Relancez-le aussi après toute facture passée à « envoyée » d'ici là "
        "(un brouillon envoyé, une facture rouverte ou dont le retard est "
        f"retiré) : en retard le {day}, elle serait marquée sans avoir paru "
        "ici.",
    ]


def _unjudged_line(ids: str) -> str:
    """Build the expected preview warning line for unreadable invoices."""
    count = len(ids.split(", "))
    return (
        f"{count} facture(s) dont le retard ne peut être jugé (un montant "
        "stocké illisible) — le balayage les compterait en erreur et n'y "
        f"toucherait pas : {ids}. Réparez-les, puis relancez cet aperçu : une "
        "fois réparée, une facture en retard s'ajoute à la liste de l'aperçu.")


@pytest.mark.parametrize("preview_at,runs_today", [
    (_mtl(2031, 3, 4, 14, 0), False),
    (_mtl(2031, 3, 4, 9, 1), False),
    (_mtl(2031, 3, 5, 0, 0), True),
    (_mtl(2031, 3, 5, 8, 59), True),
], ids=["eve-afternoon", "eve-0901", "midnight", "0859"])
def test_the_preview_lists_what_the_next_run_marks_and_writes_nothing(
        fake, client, monkeypatch, capsys, preview_at, runs_today):
    _seed_run(fake)
    _seed(fake, "inv-021", due=date(2031, 2, 8), legacy_ref="facture:2030-118",
          imported=True, invoice_number="2030-118")
    freeze_deadlines(monkeypatch, preview_at)
    fake.reset_logs()
    assert apercu.main([]) == 0
    out = capsys.readouterr().out
    assert fake.commits == []
    lines = out.splitlines()
    table = [line for line in lines if line.count(" | ") == 5][1:]
    balance = format_cents_fr(57312)
    assert table == [
        f"2031-F004 | 2031-02-01 | 2031-02-03 | 30 | {balance} | non",
        f"2030-118 | 2031-02-08 | 2031-02-10 | 23 | {balance} | oui",
        f"2031-F001 | 2031-03-01 | 2031-03-03 | 2 | {balance} | non",
        f"2031-F002 | 2031-03-04 | 2031-03-04 | 1 | {balance} | non",
    ]
    assert lines[0] == _header("2031-03-05")
    assert lines.count(_TODAY_RUN) == int(runs_today)
    assert lines[1] == (_TODAY_RUN if runs_today else "Factures envoyées lues : 6.")
    assert "Factures envoyées lues : 6." in lines
    assert (f"4 facture(s) en retard ce jour-là, "
            f"{format_cents_fr(4 * 57312)} de solde en tout.") in lines
    assert ("Dont 1 payable(s) jusqu'au 2031-03-04 inclusivement, en retard "
            "à compter du 2031-03-05 seulement.") in lines
    assert ("Le prochain balayage en marquerait 4 (au plus 100 par balayage, "
            "les plus anciennes d'abord).") in lines
    assert lines[-2:] == _closing("2031-03-05")
    freeze_deadlines(monkeypatch, RUN)
    fake.reset_logs()
    assert _run(client).get_json()["marked"] == 4
    marked = [path.split("/")[1] for c in fake.commits for _op, path in c.ops]
    assert marked == ["inv-004", "inv-021", "inv-001", "inv-002"]


def test_an_invoice_payable_on_the_previews_day_is_late_by_its_run(
        fake, client, monkeypatch, capsys):
    _seed(fake, "inv-031", due=date(2031, 3, 7))
    freeze_deadlines(monkeypatch, _mtl(2031, 3, 7, 16, 0))
    assert apercu.main([]) == 0
    out = capsys.readouterr().out
    assert "aucune" not in out.lower()
    assert out.splitlines()[0] == _header("2031-03-08")
    assert "Le prochain balayage en marquerait 1 " in out
    freeze_deadlines(monkeypatch, _mtl(2031, 3, 8, 9, 0))
    assert _run(client).get_json()["marked"] == 1
    assert _status(fake, "inv-031") == "en_retard"


@pytest.mark.parametrize("now,day", [
    (_mtl(2031, 3, 4, 14, 0), date(2031, 3, 5)),
    (_mtl(2031, 3, 4, 19, 30), date(2031, 3, 5)),
    (_mtl(2031, 3, 4, 23, 59), date(2031, 3, 5)),
    (_mtl(2031, 3, 5, 0, 0), date(2031, 3, 5)),
    (_mtl(2031, 3, 5, 8, 59), date(2031, 3, 5)),
    (_mtl(2031, 3, 5, 9, 0), date(2031, 3, 6)),
    (_mtl(2031, 3, 5, 9, 1), date(2031, 3, 6)),
    (_mtl(2031, 7, 16, 8, 59), date(2031, 7, 16)),
    (_mtl(2031, 7, 16, 9, 0), date(2031, 7, 17)),
    (_toronto(2031, 3, 9, 8, 59), date(2031, 3, 9)),
    (_toronto(2031, 3, 9, 9, 0), date(2031, 3, 10)),
    (_toronto(2031, 3, 9, 9, 30), date(2031, 3, 10)),
    (_toronto(2031, 11, 2, 1, 30, fold=1), date(2031, 11, 2)),
    (_toronto(2031, 11, 2, 8, 30), date(2031, 11, 2)),
    (_toronto(2031, 11, 2, 9, 0), date(2031, 11, 3)),
], ids=["afternoon", "evening-utc-turned", "2359", "midnight", "0859", "0900",
        "0901", "edt-0859", "edt-0900", "spring-0859", "spring-0900",
        "spring-0930", "fall-0130-twice", "fall-0830", "fall-0900"])
def test_the_next_sweep_day_is_read_on_montreals_clock(now, day):
    """Next scheduled sweep day computes on Montreal wall-clock time rather than UTC or a fixed offset."""
    assert apercu.next_sweep_day(now) == day


@pytest.mark.parametrize("now,today", [
    (_mtl(2031, 3, 4, 23, 59), False),
    (_mtl(2031, 3, 4, 19, 10), False),
    (_mtl(2031, 3, 5, 0, 0), True),
    (_mtl(2031, 3, 5, 8, 59), True),
    (_mtl(2031, 3, 5, 8, 59, 59, 999999), True),
    (_mtl(2031, 3, 5, 9, 0), False),
    (_mtl(2031, 3, 5, 9, 1), False),
    (_mtl(2031, 7, 16, 8, 59), True),
    (_mtl(2031, 7, 16, 9, 0), False),
    (_toronto(2031, 3, 9, 8, 59), True),
    (_toronto(2031, 3, 9, 9, 0), False),
    (_toronto(2031, 3, 9, 9, 30), False),
    (_toronto(2031, 11, 2, 1, 30, fold=1), True),
    (_toronto(2031, 11, 2, 8, 30), True),
    (_toronto(2031, 11, 2, 9, 0), False),
], ids=["2359", "utc-small-hours", "midnight", "0859", "0859-59", "0900",
        "0901", "edt-0859", "edt-0900", "spring-0859", "spring-0900",
        "spring-0930", "fall-0130-twice", "fall-0830", "fall-0900"])
def test_the_next_run_is_today_only_before_nine(now, today):
    assert apercu.next_run_is_today(now) is today
    assert today == (apercu.next_sweep_day(now) == now.astimezone(MTL).date())


@pytest.mark.parametrize("preview_at,day,today,days,run_at", [
    (_toronto(2031, 3, 9, 8, 59), "2031-03-09", True, 2,
     _toronto(2031, 3, 9, 9, 0)),
    (_toronto(2031, 3, 9, 9, 0), "2031-03-10", False, 3,
     _toronto(2031, 3, 10, 9, 0)),
    (_toronto(2031, 11, 2, 8, 30), "2031-11-02", True, 2,
     _toronto(2031, 11, 2, 9, 0)),
    (_toronto(2031, 11, 2, 9, 30), "2031-11-03", False, 3,
     _toronto(2031, 11, 3, 9, 0)),
], ids=["spring-0859", "spring-0900", "fall-0830", "fall-0930"])
def test_on_both_changes_of_time_the_preview_names_the_schedulers_run(
        fake, client, monkeypatch, capsys, preview_at, day, today, days, run_at):
    _seed(fake, "inv-401", due=date(2031, 3, 7))
    _seed(fake, "inv-402", due=date(2031, 10, 31))
    fresh = "2031-F401" if day.startswith("2031-03") else "2031-F402"
    freeze_deadlines(monkeypatch, preview_at)
    assert apercu.main([]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == _header(day)
    assert lines.count(_TODAY_RUN) == int(today)
    table = [line for line in lines if line.count(" | ") == 5][1:]
    (row,) = [line for line in table if line.startswith(fresh + " ")]
    assert row.split(" | ")[3] == str(days)
    assert lines[-2:] == _closing(day)
    freeze_deadlines(monkeypatch, run_at)
    fake.reset_logs()
    assert _run(client).get_json()["marked"] == len(table)


_LATE_ROW = {"id": "i0", "number": "N0", "due": date(2031, 2, 3),
             "prorogued": date(2031, 2, 3), "days": 30, "balance_cents": 100,
             "imported": False}
_FRESH_ROW = {**_LATE_ROW, "id": "i100", "number": "N100",
              "due": date(2031, 3, 4), "prorogued": date(2031, 3, 4), "days": 1}
_SHAPES = {
    "none": ([], []),
    "unjudged-only": ([], ["bad-1"]),
    "late": ([_LATE_ROW], []),
    "late-and-unjudged": ([_LATE_ROW], ["bad-1"]),
    "over-the-cap": ([{**_LATE_ROW, "id": f"i{n}", "number": f"N{n}"}
                      for n in range(100)] + [_FRESH_ROW], []),
}


def _body(shape: str) -> list[str]:
    one = format_cents_fr(100)
    head = "Facture | échéance | reportée au | jours de retard | solde | importée"
    late = [head, f"N0 | 2031-02-03 | 2031-02-03 | 30 | {one} | non", "",
            f"1 facture(s) en retard ce jour-là, {one} de solde en tout.",
            ("Le prochain balayage en marquerait 1 (au plus 100 par balayage, "
             "les plus anciennes d'abord).")]
    return {
        "none": [("Aucune facture envoyée ne serait en retard ce jour-là : le "
                  "prochain balayage n'en marquerait aucune.")],
        "unjudged-only": [
            ("Le retard de 1 facture(s) n'a pu être jugé (ci-dessous) ; aucune "
             "autre ne serait en retard ce jour-là : le prochain balayage n'en "
             "marquerait aucune."), "", _unjudged_line("bad-1")],
        "late": late,
        "late-and-unjudged": [*late, "", _unjudged_line("bad-1")],
        "over-the-cap": [
            head,
            *[f"N{n} | 2031-02-03 | 2031-02-03 | 30 | {one} | non"
              for n in range(100)],
            f"N100 | 2031-03-04 | 2031-03-04 | 1 | {one} | non",
            "",
            f"101 facture(s) en retard ce jour-là, {format_cents_fr(10100)} "
            "de solde en tout.",
            ("Dont 1 payable(s) jusqu'au 2031-03-04 inclusivement, en retard à "
             "compter du 2031-03-05 seulement."),
            ("Le prochain balayage en marquerait 100 (au plus 100 par balayage, "
             "les plus anciennes d'abord) ; 1 attendrait les balayages "
             "suivants.")],
    }[shape]


@pytest.mark.parametrize("runs_today", [False, True], ids=["after-9h", "before-9h"])
@pytest.mark.parametrize("shape", list(_SHAPES))
def test_every_preview_names_its_run_and_what_its_list_holds_by(
        shape, runs_today):
    rows, unjudged = _SHAPES[shape]
    lines = apercu.report(rows, unjudged, day=TODAY, runs_today=runs_today,
                          seen=3, cap=100)
    assert lines == [
        _header("2031-03-05"),
        *([_TODAY_RUN] if runs_today else []),
        "Factures envoyées lues : 3.", "",
        *_body(shape),
        "", *_closing("2031-03-05"),
    ]


def test_the_preview_names_the_remainder_and_the_unjudged():
    rows = [{**_LATE_ROW, "id": f"i{n}", "number": f"N{n}"} for n in range(4)]
    lines = apercu.report(rows[:3], ["bad-1"], day=TODAY, runs_today=False,
                          seen=4, cap=2)
    text = "\n".join(lines)
    assert ("Le prochain balayage en marquerait 2 (au plus 2 par balayage, les "
            "plus anciennes d'abord) ; 1 attendrait les balayages suivants."
            ) in lines
    assert _unjudged_line("bad-1") in lines
    assert "aucune" not in text.lower()
    assert not [line for line in lines if line.startswith("Dont ")]
    lines = apercu.report(rows, [], day=TODAY, runs_today=False, seen=4, cap=2)
    assert ("Le prochain balayage en marquerait 2 (au plus 2 par balayage, les "
            "plus anciennes d'abord) ; 2 attendraient les balayages suivants."
            ) in lines


def test_the_preview_with_nothing_late_says_so():
    lines = apercu.report([], [], day=TODAY, runs_today=False, seen=2, cap=100)
    assert lines[3] == (
        "Aucune facture envoyée ne serait en retard ce jour-là : le "
        "prochain balayage n'en marquerait aucune.")


def test_the_preview_never_says_none_is_late_over_the_unjudged():
    """Preview never reports zero late invoices when unreadable records remain unjudged."""
    lines = apercu.report([], ["bad-1"], day=TODAY, runs_today=False, seen=2,
                          cap=100)
    text = "\n".join(lines)
    assert "Aucune facture envoyée" not in text
    assert lines[3] == (
        "Le retard de 1 facture(s) n'a pu être jugé (ci-dessous) ; aucune "
        "autre ne serait en retard ce jour-là : le prochain balayage n'en "
        "marquerait aucune.")
    assert "bad-1" in text and "illisible" in text


def test_a_failed_read_raises_never_prints_none(fake, monkeypatch, capsys):
    _seed_run(fake)
    _fail_invoice_queries(monkeypatch, fake)
    with pytest.raises(gexc.ServiceUnavailable):
        apercu.main([])
    assert "aucune" not in capsys.readouterr().out.lower()


def test_the_preview_takes_no_argument_and_reads_nothing_then(fake, capsys):
    fake.reset_logs()
    assert apercu.main(["--apply"]) == 2
    assert fake.reads == [] and fake.commits == []



def test_a_preview_before_nine_says_so_and_its_rerun_lists_the_first_run(
        fake, client, monkeypatch, capsys, caplog):
    _seed(fake, "inv-101", due=date(2031, 3, 3))
    _seed(fake, "inv-102", due=date(2031, 3, 5))
    freeze_deadlines(monkeypatch, _mtl(2031, 3, 5, 8, 50))
    assert apercu.main([]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[:2] == [_header("2031-03-05"), _TODAY_RUN]
    assert ("Le prochain balayage en marquerait 1 (au plus 100 par balayage, "
            "les plus anciennes d'abord).") in lines
    monkeypatch.setattr(Config, "FACTURES_RETARD_ACTIF", False)
    freeze_deadlines(monkeypatch, RUN)
    assert _run(client, caplog).get_json() == {"actif": False}
    assert _sweep_lines(caplog) == []
    freeze_deadlines(monkeypatch, _mtl(2031, 3, 5, 9, 55))
    assert apercu.main([]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == _header("2031-03-06")
    assert _TODAY_RUN not in lines
    assert ("Le prochain balayage en marquerait 2 (au plus 100 par balayage, "
            "les plus anciennes d'abord).") in lines
    assert lines[-2:] == _closing("2031-03-06")
    monkeypatch.setattr(Config, "FACTURES_RETARD_ACTIF", True)
    freeze_deadlines(monkeypatch, _mtl(2031, 3, 6, 9, 0))
    fake.reset_logs()
    assert _run(client).get_json()["marked"] == 2
    assert [_status(fake, i) for i in ("inv-101", "inv-102")] == [
        "en_retard", "en_retard"]


def test_a_failed_first_run_reads_like_no_line_and_the_rerun_lists_the_next(
        fake, client, monkeypatch, capsys, caplog):
    _seed(fake, "inv-301", due=date(2031, 3, 3))
    _seed(fake, "inv-302", due=date(2031, 3, 5))
    freeze_deadlines(monkeypatch, _mtl(2031, 3, 4, 14, 0))
    assert apercu.main([]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == _header("2031-03-05")
    table = [line for line in lines if line.count(" | ") == 5][1:]
    assert [row.split(" | ")[0] for row in table] == ["2031-F301"]
    server = fake._fake_server
    working = server.run_query
    failures = _fail_invoice_queries(monkeypatch, fake)
    freeze_deadlines(monkeypatch, RUN)
    fake.reset_logs()
    assert _run(client, caplog).get_json() == {"actif": True, "erreur": "lecture"}
    assert failures and fake.commits == []
    assert [line["outcome"] for line in _sweep_lines(caplog)] == ["failure"]
    monkeypatch.setattr(server, "run_query", working)
    freeze_deadlines(monkeypatch, _mtl(2031, 3, 5, 10, 0))
    assert apercu.main([]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == _header("2031-03-06")
    table = [line for line in lines if line.count(" | ") == 5][1:]
    assert [row.split(" | ")[0] for row in table] == ["2031-F301", "2031-F302"]
    freeze_deadlines(monkeypatch, _mtl(2031, 3, 6, 9, 0))
    fake.reset_logs()
    body = _run(client).get_json()
    assert (body["marked"], body["remaining"]) == (2, 0)
    assert [_status(fake, i) for i in ("inv-301", "inv-302")] == [
        "en_retard", "en_retard"]


def test_past_the_cap_a_later_first_run_leaves_the_newest_to_the_next(
        fake, client, monkeypatch, capsys):
    monkeypatch.setattr(invoice_model, "OVERDUE_SWEEP_CAP", 2)
    _seed(fake, "inv-501", due=date(2031, 2, 3))
    _seed(fake, "inv-502", due=date(2031, 2, 10))
    _seed(fake, "inv-503", due=date(2031, 3, 3))
    _seed(fake, "inv-504", due=date(2031, 3, 5))
    freeze_deadlines(monkeypatch, _mtl(2031, 3, 4, 14, 0))
    assert apercu.main([]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert ("Le prochain balayage en marquerait 2 (au plus 2 par balayage, "
            "les plus anciennes d'abord) ; 1 attendrait les balayages "
            "suivants.") in lines
    assert lines[-2:] == _closing("2031-03-05")
    monkeypatch.setattr(Config, "FACTURES_RETARD_ACTIF", False)
    freeze_deadlines(monkeypatch, RUN)
    assert _run(client).get_json() == {"actif": False}
    monkeypatch.setattr(Config, "FACTURES_RETARD_ACTIF", True)
    freeze_deadlines(monkeypatch, _mtl(2031, 3, 6, 9, 0))
    fake.reset_logs()
    first = _run(client).get_json()
    assert (first["overdue"], first["marked"], first["remaining"]) == (4, 2, 2)
    marked = [path.split("/")[1] for c in fake.commits for _op, path in c.ops]
    assert marked == ["inv-501", "inv-502"]
    assert _status(fake, "inv-504") == "envoyée"
    freeze_deadlines(monkeypatch, _mtl(2031, 3, 7, 9, 0))
    assert _run(client).get_json()["marked"] == 2
    assert [_status(fake, i) for i in ("inv-503", "inv-504")] == [
        "en_retard", "en_retard"]


def test_a_repaired_invoice_joins_the_rerun_and_the_run_marks_the_last_list(
        fake, client, monkeypatch, capsys):
    _seed(fake, "inv-111", due=date(2031, 2, 3))
    _seed(fake, "inv-112", due=date(2031, 3, 3))
    _seed(fake, "inv-119", due=date(2031, 1, 6), amount_due="1 234,56")
    freeze_deadlines(monkeypatch, _mtl(2031, 3, 4, 14, 0))
    assert apercu.main([]) == 0
    out = capsys.readouterr().out
    assert "Le prochain balayage en marquerait 2 " in out
    assert _unjudged_line("inv-119") in out.splitlines()
    fake.external_write("invoices/inv-119", {
        **fake.peek("invoices/inv-119"), "amount_due": 57312})
    freeze_deadlines(monkeypatch, _mtl(2031, 3, 4, 16, 0))
    assert apercu.main([]) == 0
    out = capsys.readouterr().out
    assert "Le prochain balayage en marquerait 3 " in out
    assert f"2031-F119 | 2031-01-06 | 2031-01-06 | 58 | {format_cents_fr(57312)}" in out
    assert "Réparez-les" not in out
    freeze_deadlines(monkeypatch, RUN)
    fake.reset_logs()
    assert _run(client).get_json()["marked"] == 3
    assert _status(fake, "inv-119") == "en_retard"
