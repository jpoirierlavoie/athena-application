"""Unit tests for utils/tracing_setup.py — helpers + sampler config."""

import os
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import opentelemetry.trace as otel_trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from opentelemetry.trace import StatusCode

from flask import Flask

from utils import tracing_setup
from utils.tracing_setup import (
    add_attributes,
    current_trace_field,
    firestore_span,
    init_app,
    span,
    traced,
)



@pytest.fixture(scope="module", autouse=True)
def _provider() -> InMemorySpanExporter:
    """Install an in-memory TracerProvider for this module and restore OTel globals on teardown."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))

    previous = getattr(otel_trace, "_TRACER_PROVIDER", None)
    set_once = getattr(otel_trace, "_TRACER_PROVIDER_SET_ONCE", None)
    previous_done = getattr(set_once, "_done", None) if set_once else None

    otel_trace._TRACER_PROVIDER = provider  # type: ignore[attr-defined]
    if set_once is not None:
        if hasattr(set_once, "_done"):
            set_once._done = True

    yield exporter

    # Restore both globals so Once._done does not poison subsequent test modules.
    otel_trace._TRACER_PROVIDER = previous  # type: ignore[attr-defined]
    if set_once is not None and previous_done is not None:
        set_once._done = previous_done


@pytest.fixture(autouse=True)
def _clear_spans(_provider: InMemorySpanExporter) -> None:
    _provider.clear()
    yield



def test_span_emits_with_attributes(_provider: InMemorySpanExporter) -> None:
    with span("test.op", foo="bar", n=3, ignored=None):
        pass
    spans = _provider.get_finished_spans()
    assert len(spans) == 1
    s = spans[0]
    assert s.name == "test.op"
    assert s.attributes["foo"] == "bar"
    assert s.attributes["n"] == 3
    assert "ignored" not in s.attributes


def test_span_records_exception_and_sets_error_status(
    _provider: InMemorySpanExporter,
) -> None:
    raised = False
    try:
        with span("op"):
            raise ValueError("boom")
    except ValueError:
        raised = True
    assert raised, "ValueError should have propagated"

    spans = _provider.get_finished_spans()
    assert len(spans) == 1
    s = spans[0]
    assert s.status.status_code == StatusCode.ERROR
    assert "boom" in (s.status.description or "")
    assert any(
        event.name == "exception" for event in s.events
    ), "exception event missing"



def test_traced_preserves_signature_and_return(
    _provider: InMemorySpanExporter,
) -> None:
    @traced("mytest.op", domain="x")
    def add(a: int, b: int, *, scale: int = 1) -> int:
        return (a + b) * scale

    assert add(2, 3, scale=10) == 50

    spans = _provider.get_finished_spans()
    assert spans[-1].name == "mytest.op"
    assert spans[-1].attributes["domain"] == "x"


def test_traced_default_name_uses_qualname(
    _provider: InMemorySpanExporter,
) -> None:
    @traced()
    def my_func() -> int:
        return 1

    my_func()
    spans = _provider.get_finished_spans()
    assert spans[-1].name.endswith("my_func")


def test_traced_records_exception(_provider: InMemorySpanExporter) -> None:
    @traced("failing.op")
    def explode() -> None:
        raise RuntimeError("nope")

    with pytest.raises(RuntimeError):
        explode()

    spans = _provider.get_finished_spans()
    assert spans[-1].status.status_code == StatusCode.ERROR



def test_add_attributes_no_op_outside_span(
    _provider: InMemorySpanExporter,
) -> None:
    add_attributes(foo="bar")
    assert len(_provider.get_finished_spans()) == 0


def test_add_attributes_inside_span(
    _provider: InMemorySpanExporter,
) -> None:
    with span("outer"):
        add_attributes(more="info", count=5, ignored=None)
    s = _provider.get_finished_spans()[-1]
    assert s.attributes["more"] == "info"
    assert s.attributes["count"] == 5
    assert "ignored" not in s.attributes



def test_firestore_span_attributes(_provider: InMemorySpanExporter) -> None:
    with firestore_span("get", "dossiers", doc_id="d1", custom="val"):
        pass
    s = _provider.get_finished_spans()[-1]
    assert s.name == "firestore.get"
    assert s.attributes["db.system"] == "firestore"
    assert s.attributes["db.collection"] == "dossiers"
    assert s.attributes["db.document_id"] == "d1"
    assert s.attributes["custom"] == "val"


def test_firestore_span_omits_doc_id_when_none(
    _provider: InMemorySpanExporter,
) -> None:
    with firestore_span("query", "dossiers"):
        pass
    s = _provider.get_finished_spans()[-1]
    assert "db.document_id" not in s.attributes



def test_current_trace_field_with_active_span(
    _provider: InMemorySpanExporter,
) -> None:
    with span("test"):
        out = current_trace_field("athena-pallas")
    assert out is not None
    assert out.startswith("projects/athena-pallas/traces/")
    trace_id = out.rsplit("/", 1)[-1]
    assert len(trace_id) == 32
    assert all(c in "0123456789abcdef" for c in trace_id)


def test_current_trace_field_no_active_span() -> None:
    assert current_trace_field("athena-pallas") is None


def test_current_trace_field_no_project_id(
    _provider: InMemorySpanExporter,
) -> None:
    with span("test"):
        assert current_trace_field("") is None



def test_init_app_idempotent() -> None:
    app = Flask(__name__)
    app.config["ENV"] = "development"
    app.config["FIREBASE_PROJECT_ID"] = "athena-pallas"
    app.config["AUTHORIZED_USER_EMAIL"] = "test@example.com"
    app.config["SECRET_KEY"] = "test"

    init_app(app)
    init_app(app)

    assert getattr(app, "_pallas_tracing_initialized") is True



def test_sample_ratio_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TRACE_SAMPLE_RATIO", raising=False)
    assert tracing_setup._resolve_sample_ratio() == 0.1


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("0.5", 0.5),
        ("1.0", 1.0),
        ("0.0", 0.0),
        ("2.0", 1.0),
        ("-0.5", 0.0),
        ("not-a-number", 0.1),
    ],
)
def test_sample_ratio_env_override(
    monkeypatch: pytest.MonkeyPatch, raw: str, expected: float
) -> None:
    monkeypatch.setenv("TRACE_SAMPLE_RATIO", raw)
    assert tracing_setup._resolve_sample_ratio() == expected


def test_excluded_urls_includes_static_assets() -> None:
    excluded = tracing_setup.EXCLUDED_URLS
    assert "/static/.*" in excluded
    assert "/sw.js" in excluded
    assert "/manifest.json" in excluded
    assert "/.well-known/.*" in excluded



class _CapturingExporter:
    def __init__(self) -> None:
        self.batches: list = []
        self.shutdown_calls = 0
        self.flush_calls: list = []

    def export(self, spans):
        self.batches.append(list(spans))
        from opentelemetry.sdk.trace.export import SpanExportResult

        return SpanExportResult.SUCCESS

    def shutdown(self) -> None:
        self.shutdown_calls += 1

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        self.flush_calls.append(timeout_millis)
        return True


def _finished_span(**attributes):
    """Build a real ended ReadableSpan via TracerProvider."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("characterization")
    with tracer.start_as_current_span("s") as sp:
        for k, v in attributes.items():
            sp.set_attribute(k, v)
    return exporter.get_finished_spans()[0]



def test_sanitizing_exporter_actually_rewrites_attributes() -> None:
    """Assert on the attributes received by the delegate exporter, not only no-raise."""
    span_obj = _finished_span(
        **{
            "http.url": "https://athena.example/parties/?q=Tremblay",
            "note": "écrire à jean.tremblay@example.com",
        }
    )
    delegate = _CapturingExporter()

    tracing_setup._SanitizingSpanExporter(delegate).export([span_obj])

    assert len(delegate.batches) == 1
    exported = delegate.batches[0][0]
    assert exported.attributes["http.url"] == "https://athena.example/parties/"
    assert "Tremblay" not in str(dict(exported.attributes))
    assert "jean.tremblay@example.com" not in exported.attributes["note"]


def test_sanitizing_exporter_covers_every_url_key() -> None:
    attrs = {k: "https://h/p?q=secret" for k in tracing_setup._URL_ATTRIBUTE_KEYS}
    span_obj = _finished_span(**attrs)
    delegate = _CapturingExporter()

    tracing_setup._SanitizingSpanExporter(delegate).export([span_obj])

    exported = delegate.batches[0][0].attributes
    for key in tracing_setup._URL_ATTRIBUTE_KEYS:
        if key == "url.query":
            assert exported[key] == "", f"{key} must be blanked entirely"
        else:
            assert exported[key] == "https://h/p", f"{key} kept its query"
        assert "secret" not in exported[key]


def test_sanitizing_exporter_scrubs_sequence_values() -> None:
    span_obj = _finished_span(**{"tags": ("a@b.com", "plain")})
    delegate = _CapturingExporter()
    tracing_setup._SanitizingSpanExporter(delegate).export([span_obj])
    values = delegate.batches[0][0].attributes["tags"]
    assert "a@b.com" not in values
    assert "plain" in values


def test_sanitizing_exporter_delegates_lifecycle() -> None:
    delegate = _CapturingExporter()
    exporter = tracing_setup._SanitizingSpanExporter(delegate)
    exporter.shutdown()
    assert exporter.force_flush(1234) is True
    assert delegate.shutdown_calls == 1
    assert delegate.flush_calls == [1234]


def test_sanitizing_exporter_never_blocks_export_on_failure(caplog) -> None:
    """Fail-open span attribute scrub failure must still export the span and log at ERROR."""

    class _Hostile:
        __slots__ = ()  # no _attributes slot -> assignment raises
        name = "hostile"

        @property
        def attributes(self):
            return {"k": "v"}

    delegate = _CapturingExporter()
    with caplog.at_level("DEBUG", logger=tracing_setup.logger.name):
        tracing_setup._SanitizingSpanExporter(delegate).export([_Hostile()])
    assert len(delegate.batches) == 1
    assert caplog.records, "a failed sanitization must be logged, not silent"
    # ERROR level so scrub failure surfaces in production INFO logs.
    assert any(r.levelname == "ERROR" for r in caplog.records), [
        r.levelname for r in caplog.records
    ]


_PII = "écrire à jean.tremblay@example.com, 514-555-1234, H2T 1S6"
_PII_FRAGMENTS = ("jean.tremblay@example.com", "514-555-1234", "H2T 1S6")


def _assert_no_pii(attributes) -> None:
    rendered = repr(dict(attributes))
    for fragment in _PII_FRAGMENTS:
        assert fragment not in rendered, f"{fragment} leaked: {rendered}"


def _export_beside_flat_pii(**attributes):
    span_obj = _finished_span(flat=_PII, **attributes)
    delegate = _CapturingExporter()
    tracing_setup._SanitizingSpanExporter(delegate).export([span_obj])
    exported = dict(delegate.batches[0][0].attributes)
    _assert_no_pii(exported)
    return exported, exported["flat"]


def test_sanitizing_exporter_scrubs_mapping_values() -> None:
    exported, scrubbed = _export_beside_flat_pii(
        fields={"note": _PII, "count": 3, "ok": True}
    )
    assert exported["fields"] == {"note": scrubbed, "count": 3, "ok": True}


def test_sanitizing_exporter_scrubs_nested_sequences() -> None:
    exported, scrubbed = _export_beside_flat_pii(
        rows=[[_PII, "plain"], [[_PII], 7]]
    )
    assert exported["rows"] == ((scrubbed, "plain"), ((scrubbed,), 7))


def test_sanitizing_exporter_scrubs_mappings_and_sequences_in_each_other() -> None:
    exported, scrubbed = _export_beside_flat_pii(
        rows=[{"note": _PII}, {"notes": [_PII, [_PII]]}],
        fields={"notes": [_PII, [{"note": _PII}]]},
    )
    assert exported["rows"] == (
        {"note": scrubbed},
        {"notes": (scrubbed, (scrubbed,))},
    )
    assert exported["fields"] == {"notes": (scrubbed, ({"note": scrubbed},))}


def test_sanitizing_exporter_decodes_and_scrubs_bytes() -> None:
    """Decode bytes with replacement chars so invalid UTF-8 never aborts span scrubbing."""
    encoded = _PII.encode("utf-8")
    exported, scrubbed = _export_beside_flat_pii(
        raw=encoded,
        fields={"raw": encoded},
        rows=[encoded],
        garbled=b"\xff" + encoded,
    )
    assert exported["raw"] == scrubbed
    assert exported["fields"] == {"raw": scrubbed}
    assert exported["rows"] == (scrubbed,)
    assert exported["garbled"] == "\ufffd" + scrubbed


def test_sanitizing_exporter_scrubs_values_the_sdk_turned_into_text() -> None:
    class _Contact:
        def __str__(self) -> str:
            return _PII

    exported, scrubbed = _export_beside_flat_pii(contact=_Contact())
    assert exported["contact"] == scrubbed


def test_sanitizing_exporter_applies_the_url_rule_at_any_depth() -> None:
    span_obj = _finished_span(
        **{
            "request": {
                "http.url": "https://h/p?q=Tremblay",
                "url.query": "q=Tremblay",
            },
            "http.url": ("https://h/p?q=Tremblay", "https://h/o?q=Tremblay"),
        }
    )
    delegate = _CapturingExporter()
    tracing_setup._SanitizingSpanExporter(delegate).export([span_obj])
    exported = delegate.batches[0][0].attributes
    assert exported["request"] == {"http.url": "https://h/p", "url.query": ""}
    assert exported["http.url"] == ("https://h/p", "https://h/o")


def test_sanitizing_exporter_cuts_nesting_past_the_depth_cap(caplog) -> None:
    """Truncate walks past _MAX_ATTRIBUTE_DEPTH to prevent RecursionError bypassing sanitization."""
    from opentelemetry.sdk.trace import ReadableSpan

    deep: object = _PII
    for _ in range(sys.getrecursionlimit() + 100):
        deep = (deep,)
    delegate = _CapturingExporter()
    with caplog.at_level("ERROR", logger=tracing_setup.logger.name):
        tracing_setup._SanitizingSpanExporter(delegate).export(
            [ReadableSpan(name="s", attributes={"deep": deep})]
        )
    assert not caplog.records, "the scrub raised: the span shipped unsanitized"
    value, levels = delegate.batches[0][0].attributes["deep"], 0
    while isinstance(value, tuple):
        (value,) = value
        levels += 1
    _assert_no_pii({"deep": value})
    assert value == tracing_setup._TOO_DEEP
    assert levels <= tracing_setup._MAX_ATTRIBUTE_DEPTH + 1


def test_sanitizing_exporter_blanks_url_query_whatever_its_shape() -> None:
    """Blank url.query regardless of shape (str or mapping)."""
    span_obj = _finished_span(
        **{
            "url.query": {"q": "Tremblay"},
            "request": {"url.query": ["q=Tremblay"]},
        }
    )
    delegate = _CapturingExporter()
    tracing_setup._SanitizingSpanExporter(delegate).export([span_obj])
    exported = delegate.batches[0][0].attributes
    assert exported["url.query"] == ""
    assert exported["request"] == {"url.query": ""}


def test_sanitizing_exporter_fails_closed_per_attribute(caplog) -> None:
    """Per-attribute walk failure replaces only that attribute and logs ERROR."""
    from collections.abc import Mapping

    from opentelemetry.sdk.trace import ReadableSpan

    class _Exploding(Mapping):
        def __getitem__(self, key):
            raise KeyError(key)

        def __iter__(self):
            raise RuntimeError("dictionary changed size during iteration")

        def __len__(self) -> int:
            return 1

    delegate = _CapturingExporter()
    with caplog.at_level("ERROR", logger=tracing_setup.logger.name):
        tracing_setup._SanitizingSpanExporter(delegate).export(
            [ReadableSpan(name="s", attributes={"odd": _Exploding(), "flat": _PII})]
        )
    exported = dict(delegate.batches[0][0].attributes)
    assert exported["odd"] == tracing_setup._UNSANITIZABLE
    _assert_no_pii(exported)
    assert any(r.levelname == "ERROR" for r in caplog.records)



def test_span_guard_scrubs_nested_and_bytes_values(
    _provider: InMemorySpanExporter,
) -> None:
    encoded = _PII.encode("utf-8")
    with span("op", flat=_PII, fields={"note": _PII, "raw": encoded}):
        add_attributes(rows=[[_PII], {"notes": [encoded]}])
    attrs = _provider.get_finished_spans()[-1].attributes
    scrubbed = attrs["flat"]
    assert attrs["fields"] == {"note": scrubbed, "raw": scrubbed}
    assert attrs["rows"] == ((scrubbed,), {"notes": (scrubbed,)})
    _assert_no_pii(attrs)


def test_span_guard_drops_sensitive_keys_inside_mappings(
    _provider: InMemorySpanExporter,
) -> None:
    """Drop mapping entries whose keys match SENSITIVE_KEYS case-insensitively at any depth."""
    with span(
        "op",
        fields={"token": "tok-123", "note": "ok"},
        rows=[{"Password": "hunter2", "n": 1}],
    ):
        pass
    attrs = _provider.get_finished_spans()[-1].attributes
    assert attrs["fields"] == {"note": "ok"}
    assert attrs["rows"] == ({"n": 1},)


def test_span_survives_a_cyclic_attribute_value(
    _provider: InMemorySpanExporter,
) -> None:
    cyclic: list = []
    cyclic.append(cyclic)
    with span("op", cyclic=cyclic):
        pass
    value, levels = _provider.get_finished_spans()[-1].attributes["cyclic"], 0
    while isinstance(value, tuple):
        (value,) = value
        levels += 1
    assert value == tracing_setup._TOO_DEEP
    assert levels <= tracing_setup._MAX_ATTRIBUTE_DEPTH + 1


def test_span_and_add_attributes_survive_a_value_whose_walk_raises(
    _provider: InMemorySpanExporter,
) -> None:
    from collections.abc import Mapping

    class _Resized(Mapping):
        def __getitem__(self, key):
            raise KeyError(key)

        def __iter__(self):
            raise RuntimeError("dictionary changed size during iteration")

        def __len__(self) -> int:
            return 1

    with span("op", resized=_Resized(), kept="ok"):
        add_attributes(resized_too=_Resized(), kept_too="ok")
    attrs = _provider.get_finished_spans()[-1].attributes
    assert "resized" not in attrs and "resized_too" not in attrs
    assert attrs["kept"] == "ok" and attrs["kept_too"] == "ok"


def test_span_guard_drops_values_the_sdk_would_stringify(
    _provider: InMemorySpanExporter,
) -> None:
    """Drop arbitrary non-primitive values that the SDK would stringify."""
    from datetime import datetime

    from werkzeug.datastructures import Headers

    headers = Headers({"Authorization": "Basic amVhbjpodW50ZXIy"})
    with span(
        "op",
        hdrs=headers,
        when=datetime(2026, 11, 5),
        fields={"hdrs": headers, "n": 1, "none": None},
        rows=[headers, "ok"],
        kept="ok",
    ):
        add_attributes(hdrs_too=headers)
    attrs = _provider.get_finished_spans()[-1].attributes
    assert not {"hdrs", "when", "hdrs_too"} & set(attrs)
    assert attrs["fields"] == {"n": 1, "none": None}
    assert attrs["rows"] == (None, "ok")
    assert attrs["kept"] == "ok"
    assert "amVhbjpodW50ZXIy" not in repr(dict(attrs))


def test_span_guard_walks_every_sequence_and_bytes_like(
    _provider: InMemorySpanExporter,
) -> None:
    """Walk sequences and decode bytearrays/memoryviews so raw payloads are scrubbed."""
    from collections import UserList, deque

    encoded = _PII.encode("utf-8")
    with span(
        "op",
        flat=_PII,
        rows=deque([{"token": "tok-1", "note": _PII}]),
        items=UserList([{"password": "hunter2"}]),
        raw=bytearray(encoded),
        view=memoryview(encoded),
    ):
        pass
    attrs = _provider.get_finished_spans()[-1].attributes
    scrubbed = attrs["flat"]
    assert attrs["rows"] == ({"note": scrubbed},)
    assert attrs["items"] == ({},)
    assert attrs["raw"] == scrubbed and attrs["view"] == scrubbed
    _assert_no_pii(attrs)


def test_span_guard_checks_keys_as_the_sdk_names_them(
    _provider: InMemorySpanExporter,
) -> None:
    import enum

    class _Field(enum.Enum):
        TOKEN = "token"
        NOTE = "note"

        def __str__(self) -> str:
            return self.value

    with span("op", fields={_Field.TOKEN: "tok-2", _Field.NOTE: "ok"}):
        pass
    attrs = _provider.get_finished_spans()[-1].attributes
    assert attrs["fields"] == {"note": "ok"}



def test_flask_request_hook_strips_query_from_url_attributes() -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("hooks")
    with tracer.start_as_current_span("http") as sp:
        sp.set_attribute("http.url", "https://athena.example/parties/?q=Tremblay")
        sp.set_attribute("http.target", "/parties/?q=Tremblay")
        tracing_setup._flask_request_hook(sp, {"PATH_INFO": "/parties/"})
    attrs = exporter.get_finished_spans()[0].attributes
    assert attrs["http.target"] == "/parties/"
    assert attrs["http.url"] == "https://athena.example/parties/"
    assert "Tremblay" not in str(dict(attrs))


def test_flask_response_hook_reapplies_the_override() -> None:
    app = Flask(__name__)
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("hooks")
    with app.test_request_context("/dossiers/?q=Secret"):
        with tracer.start_as_current_span("http") as sp:
            sp.set_attribute("http.target", "/dossiers/?q=Secret")
            tracing_setup._flask_response_hook(sp, "200 OK", [])
    assert exporter.get_finished_spans()[0].attributes["http.target"] == "/dossiers/"


def test_requests_hook_rewrites_outbound_urls() -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("hooks")

    class _Req:
        def __init__(self, url):
            self.url = url

    cases = {
        "https://api.example.com/v1/x?token=abc": "https://api.example.com/v1/x",
        "https://storage.googleapis.com/b/o?name=users%2Fu1%2Fdossiers%2Fd1":
            "https://storage.googleapis.com",
        "https://user:pass@api.example.com/v1": "https://api.example.com/v1",
    }
    for url, expected in cases.items():
        with tracer.start_as_current_span("out") as sp:
            tracing_setup._requests_request_hook(sp, _Req(url))
        got = exporter.get_finished_spans()[-1].attributes["http.url"]
        assert got == expected, f"{url} -> {got}"
        assert "pass@" not in got



def test_build_sampler_dev_vs_production() -> None:
    from opentelemetry.sdk.trace.sampling import ParentBased

    assert tracing_setup._build_sampler(False, 1.0) is tracing_setup.ALWAYS_ON
    prod = tracing_setup._build_sampler(True, 0.1)
    assert isinstance(prod, ParentBased)


def test_build_resource_carries_service_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GAE_VERSION", "v42")
    attrs = tracing_setup._build_resource().attributes
    assert attrs["service.name"] == "pallas-athena"
    assert attrs["service.version"] == "v42"
    assert "deployment.environment.name" in attrs
    assert "deployment.environment" not in attrs


def test_is_production_from_config_or_env(monkeypatch: pytest.MonkeyPatch) -> None:
    app = Flask(__name__)
    monkeypatch.delenv("ENV", raising=False)
    app.config["ENV"] = "development"
    assert tracing_setup._is_production(app) is False
    app.config["ENV"] = "production"
    assert tracing_setup._is_production(app) is True
    app.config["ENV"] = "development"
    monkeypatch.setenv("ENV", "production")
    assert tracing_setup._is_production(app) is True


def test_production_branch_wires_otlp_through_the_sanitizer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Production branch wires OTLPSpanExporter with refreshing credentials= behind _SanitizingSpanExporter."""
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    built: list = []

    class _FakeOTLPExporter:
        def __init__(self, *a, **kw):
            built.append(kw)

        def export(self, spans):
            from opentelemetry.sdk.trace.export import SpanExportResult

            return SpanExportResult.SUCCESS

        def shutdown(self, timeout_millis: float = 30_000, **kw):
            pass

        def force_flush(self, timeout_millis: int = 30000):
            return True

    import types

    fake_exp = types.ModuleType(
        "opentelemetry.exporter.otlp.proto.grpc.trace_exporter"
    )
    fake_exp.OTLPSpanExporter = _FakeOTLPExporter
    monkeypatch.setitem(
        sys.modules,
        "opentelemetry.exporter.otlp.proto.grpc.trace_exporter",
        fake_exp,
    )
    fake_creds = types.ModuleType("opentelemetry.gcp_credential_provider")
    fake_creds.create_google_grpc_credentials = lambda: "CHANNEL-CREDS"
    monkeypatch.setitem(
        sys.modules, "opentelemetry.gcp_credential_provider", fake_creds
    )

    processors: list = []
    monkeypatch.setattr(
        TracerProvider,
        "add_span_processor",
        lambda self, p: processors.append(p),
    )

    app = Flask(__name__)
    app.config["ENV"] = "production"
    tracing_setup.init_app(app)

    assert built, "the production branch never built the OTLP exporter"
    kwargs = built[0]
    assert kwargs["credentials"] == "CHANNEL-CREDS"
    assert "headers" not in kwargs, (
        "auth must go through credentials= (refreshed per RPC), never "
        "headers= (frozen at construction — a ~1 h expiry cliff)"
    )
    assert kwargs["endpoint"] == tracing_setup.OTLP_TRACES_ENDPOINT
    assert kwargs["endpoint"].startswith("https://"), (
        "the https scheme is what forces insecure=False in the gRPC exporter"
    )

    batch = [p for p in processors if isinstance(p, BatchSpanProcessor)]
    assert batch, "production must use BatchSpanProcessor, not Simple"
    wrapped = batch[0].span_exporter
    assert isinstance(wrapped, tracing_setup._SanitizingSpanExporter)
    assert isinstance(wrapped._delegate, _FakeOTLPExporter)


def test_production_exporter_failure_is_non_fatal(
    monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    import types

    fake_exp = types.ModuleType(
        "opentelemetry.exporter.otlp.proto.grpc.trace_exporter"
    )

    def _boom(*a, **kw):
        raise RuntimeError("no credentials")

    fake_exp.OTLPSpanExporter = _boom
    monkeypatch.setitem(
        sys.modules,
        "opentelemetry.exporter.otlp.proto.grpc.trace_exporter",
        fake_exp,
    )
    # Stub google.auth.default before credentials= evaluation triggers ADC/gcloud.
    fake_creds = types.ModuleType("opentelemetry.gcp_credential_provider")
    fake_creds.create_google_grpc_credentials = lambda: "CHANNEL-CREDS"
    monkeypatch.setitem(
        sys.modules, "opentelemetry.gcp_credential_provider", fake_creds
    )

    app = Flask(__name__)
    app.config["ENV"] = "production"
    with caplog.at_level("WARNING", logger=tracing_setup.logger.name):
        tracing_setup.init_app(app)
    assert any("OTLP" in r.message for r in caplog.records)


def test_install_propagator_sets_composite_with_cloud_trace() -> None:
    from opentelemetry.propagate import get_global_textmap

    tracing_setup._install_propagator()
    fields = get_global_textmap().fields
    assert "traceparent" in fields
    assert any("cloud-trace" in f.lower() for f in fields), fields



def test_no_query_string_reaches_an_exported_span() -> None:
    """End-to-end Flask instrumentation check ensuring query strings never reach exported spans."""
    from opentelemetry.instrumentation.flask import FlaskInstrumentor

    delegate = _CapturingExporter()
    provider = TracerProvider()
    provider.add_span_processor(
        SimpleSpanProcessor(tracing_setup._SanitizingSpanExporter(delegate))
    )

    app = Flask(__name__)

    @app.route("/parties/")
    def parties():
        return "ok"

    FlaskInstrumentor().instrument_app(
        app,
        excluded_urls=tracing_setup.EXCLUDED_URLS,
        tracer_provider=provider,
        request_hook=tracing_setup._flask_request_hook,
        response_hook=tracing_setup._flask_response_hook,
    )
    try:
        assert app.test_client().get("/parties/?q=Tremblay").status_code == 200
    finally:
        FlaskInstrumentor().uninstrument_app(app)

    assert delegate.batches, "instrumentation produced no span at all"
    attrs = dict(delegate.batches[0][0].attributes)
    rendered = repr(attrs)
    assert "Tremblay" not in rendered, f"query string leaked: {rendered}"
    assert "q=" not in rendered, f"query string leaked: {rendered}"


def test_otlp_export_reaches_a_grpc_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end gRPC OTLP export check verifying gcp.project_id resource and scrubbed wire payload."""
    import grpc
    from opentelemetry.proto.collector.trace.v1 import (
        trace_service_pb2,
        trace_service_pb2_grpc,
    )
    from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import (
        OTLPSpanExporter,
    )

    # Set FIREBASE_PROJECT_ID so gcp.project_id resource attribute is non-empty.
    monkeypatch.setenv("FIREBASE_PROJECT_ID", "athena-pallas")

    received: list = []

    class _Service(trace_service_pb2_grpc.TraceServiceServicer):
        def Export(self, request, context):
            received.append(request)
            return trace_service_pb2.ExportTraceServiceResponse()

    server = grpc.server(ThreadPoolExecutor(max_workers=1))
    trace_service_pb2_grpc.add_TraceServiceServicer_to_server(_Service(), server)
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    try:
        exporter = tracing_setup._SanitizingSpanExporter(
            OTLPSpanExporter(endpoint=f"127.0.0.1:{port}", insecure=True)
        )
        provider = TracerProvider(resource=tracing_setup._build_resource())
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        tracer = provider.get_tracer("otlp-e2e")
        with tracer.start_as_current_span("GET /parties/") as sp:
            sp.set_attribute(
                "http.url", "https://athena.example/parties/?q=Tremblay"
            )
            sp.set_attribute("note", "écrire à jean.tremblay@example.com")
        provider.shutdown()
    finally:
        server.stop(None)

    assert received, "no OTLP payload reached the server"
    payload = str(received[0])

    resource_attrs = {
        kv.key: kv.value.string_value
        for kv in received[0].resource_spans[0].resource.attributes
    }
    assert resource_attrs.get("gcp.project_id") == "athena-pallas"
    assert resource_attrs["service.name"] == "pallas-athena"

    assert "Tremblay" not in payload, payload[:400]
    assert "q=" not in payload, payload[:400]
    assert "jean.tremblay@example.com" not in payload, payload[:400]
    assert "GET /parties/" in payload


def test_init_app_passes_our_hooks_to_the_instrumentors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict = {}

    class _FakeFlaskInstrumentor:
        def instrument_app(self, app, **kwargs):
            captured.update(kwargs)

    class _FakeOther:
        def instrument(self, **kwargs):
            captured.setdefault("_others", []).append(kwargs)

    import types

    for mod_name, attr, fake in (
        ("opentelemetry.instrumentation.flask", "FlaskInstrumentor", _FakeFlaskInstrumentor),
        ("opentelemetry.instrumentation.jinja2", "Jinja2Instrumentor", _FakeOther),
        ("opentelemetry.instrumentation.requests", "RequestsInstrumentor", _FakeOther),
    ):
        mod = types.ModuleType(mod_name)
        setattr(mod, attr, fake)
        monkeypatch.setitem(sys.modules, mod_name, mod)

    app = Flask(__name__)
    app.config["ENV"] = "development"
    tracing_setup.init_app(app)

    assert captured["excluded_urls"] == tracing_setup.EXCLUDED_URLS
    assert captured["request_hook"] is tracing_setup._flask_request_hook
    assert captured["response_hook"] is tracing_setup._flask_response_hook
    assert captured["tracer_provider"] is not None
    assert len(captured.get("_others", [])) == 2
