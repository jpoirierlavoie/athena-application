"""Centralized OpenTelemetry tracing setup for Pallas Athena.

This module is the tracing counterpart to ``logging_setup.py``:

* ``init_app(flask_app)`` configures a ``TracerProvider``, attaches a
  ``BatchSpanProcessor`` exporting to Cloud Trace in production (or a
  ``SimpleSpanProcessor`` exporting to the console in dev), installs the
  composite W3C / X-Cloud-Trace-Context propagator, and applies
  auto-instrumentation for Flask, ``requests`` (so ``firebase-admin``
  outbound calls are captured), and Jinja2 (HTMX-heavy template rendering).
* The ``span``, ``traced``, ``add_attributes``, and ``firestore_span``
  helpers are the public manual-instrumentation surface.  See
  ``OBSERVABILITY.md`` for span name conventions and the canonical DAV
  instrumentation example.
* PII controls (see ``OBSERVABILITY.md`` § "PII controls in traces"):
  instrumentation hooks strip query strings from captured URLs, a
  sanitizing exporter wrapper scrubs every string in every exported span
  attribute (inside mappings and nested sequences too, bytes decoded) with
  the logging layer's redaction patterns, and the manual helpers drop
  ``SENSITIVE_KEYS`` attributes and scrub values the same way.

Sampling defaults to 10% in production and in dev alike
(``DEFAULT_SAMPLE_RATIO``; ``.env.example`` sets the same 0.1). The
``TRACE_SAMPLE_RATIO`` env var overrides — set to ``"1.0"`` for a debugging
session (in dev that switches to ``AlwaysOn``, so every local request
reaches the console exporter), ``"0.0"`` to disable.

Memory note: F2 has 768 MB.  ``BatchSpanProcessor`` uses a bounded queue
(default max 2048).  Tune via ``OTEL_BSP_MAX_QUEUE_SIZE`` if instance
memory pressure shows up post-deploy.
"""

import logging
import os
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from functools import wraps
from typing import Any, Callable, Iterable, Iterator, Optional
from urllib.parse import urlsplit

from flask import Flask, request as flask_request
from opentelemetry import trace as otel_trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    ConsoleSpanExporter,
    SimpleSpanProcessor,
    SpanExporter,
    SpanExportResult,
)
from opentelemetry.sdk.trace.sampling import (
    ALWAYS_ON,
    ParentBased,
    Sampler,
    TraceIdRatioBased,
)

# Reuse the logging layer's redaction patterns and sensitive-key set so
# logs and traces enforce the same PII policy (single source of truth).
# Safe to import at module level: ``logging_setup`` only imports this
# module lazily inside a function, so there is no circular import.
from utils.logging_setup import SENSITIVE_KEYS, RedactionFilter

logger = logging.getLogger(__name__)

_REDACTION = RedactionFilter()


# ── Config ──────────────────────────────────────────────────────────────

DEFAULT_SAMPLE_RATIO: float = 0.1

# Google's OTLP ingestion endpoint (the successor to the deprecated Cloud
# Trace exporter). The gRPC exporter parses this URL and keeps only the
# netloc — the `/v1/traces` path is HTTP semantics and is discarded — but the
# `https://` scheme is load-bearing: it is what forces `insecure=False`.
# Traces only; the endpoint accepts no metrics or logs.
OTLP_TRACES_ENDPOINT: str = "https://telemetry.googleapis.com:443/v1/traces"

# Flask paths excluded from auto-instrumentation — purely static / no-logic
# requests that would create span noise without informational value.
EXCLUDED_URLS: str = ",".join(
    [
        "/static/.*",
        "/sw.js",
        "/manifest.json",
        "/favicon.ico",
        "/.well-known/.*",
        "/robots.txt",
    ]
)


def _is_production(flask_app: Flask) -> bool:
    return (
        flask_app.config.get("ENV") == "production"
        or os.environ.get("ENV") == "production"
    )


def _resolve_sample_ratio() -> float:
    """Read ``TRACE_SAMPLE_RATIO`` env var, clamped to ``[0.0, 1.0]``."""
    raw = os.getenv("TRACE_SAMPLE_RATIO")
    if raw is None or raw == "":
        return DEFAULT_SAMPLE_RATIO
    try:
        ratio = float(raw)
    except ValueError:
        logger.warning(
            "Invalid TRACE_SAMPLE_RATIO=%r; falling back to default %.2f",
            raw,
            DEFAULT_SAMPLE_RATIO,
        )
        return DEFAULT_SAMPLE_RATIO
    if ratio < 0.0:
        return 0.0
    if ratio > 1.0:
        return 1.0
    return ratio


def _build_resource() -> Resource:
    """Service identity attached to every span.

    ``deployment.environment.name`` is the STABLE semantic-convention key;
    the bare ``deployment.environment`` it replaced is deprecated upstream.

    ``gcp.project_id`` is the ROUTING key for the OTLP endpoint — it is what
    tells telemetry.googleapis.com which project the spans belong to. It is
    set here by hand and NOT by the GCP resource detector: the detector emits
    ``cloud.account.id``, ``cloud.platform``, ``faas.*`` and
    ``cloud.availability_zone``, but never ``gcp.project_id`` (Google's
    MIGRATION.md claims otherwise; reading the detector's source disproves
    it). What happens when the attribute is ABSENT is documented nowhere —
    rejected? dropped? inferred from the credentials? — so it is not a bet
    worth taking.

    ``Resource.create`` also merges any *detected* resource attributes — but
    since SDK 1.42 (PR #5145) detectors are only loaded when
    ``OTEL_EXPERIMENTAL_RESOURCE_DETECTORS`` is set, which app.yaml /
    portail.yaml do (``gcp``). Google's own migration guide claims the GCP
    detector is picked up automatically; that is FALSE on 1.42+, and the
    failure is silent — you simply get no GCP resource labels.
    """
    return Resource.create(
        {
            "service.name": "pallas-athena",
            "service.version": os.getenv("GAE_VERSION", "local"),
            "deployment.environment.name": os.getenv("ENV", "development"),
            "gcp.project_id": os.getenv("FIREBASE_PROJECT_ID", ""),
        }
    )


def _build_sampler(production: bool, ratio: float) -> Sampler:
    if not production and ratio >= 1.0:
        return ALWAYS_ON
    # ParentBased respects an upstream sampling decision when one exists,
    # falling back to the ratio sampler at the trace root.  This keeps
    # multi-service traces coherent.
    return ParentBased(root=TraceIdRatioBased(ratio))


def _install_propagator() -> None:
    """Install a composite propagator so both W3C ``traceparent`` and the
    GCP ``X-Cloud-Trace-Context`` header are honored on inbound requests.

    Without this, requests arriving via the GCP load balancer (which sets
    ``X-Cloud-Trace-Context``) won't have their trace context extracted
    and the trace IDs in Cloud Logging won't line up with traces in
    Cloud Trace.
    """
    try:
        from opentelemetry.propagate import set_global_textmap
        from opentelemetry.propagators.composite import CompositePropagator
        from opentelemetry.trace.propagation.tracecontext import (
            TraceContextTextMapPropagator,
        )
        from opentelemetry.propagators.cloud_trace_propagator import (
            CloudTraceFormatPropagator,
        )

        set_global_textmap(
            CompositePropagator(
                [
                    TraceContextTextMapPropagator(),
                    CloudTraceFormatPropagator(),
                ]
            )
        )
    except Exception as exc:  # pragma: no cover — defensive
        logger.warning("Trace propagator setup failed: %s", exc)


# ── PII controls (hooks + sanitizing exporter) ──────────────────────────
#
# Three layers keep PII out of exported spans:
#   1. Flask / requests instrumentation hooks strip query strings from
#      captured URL attributes (client-name searches like
#      ``/parties/?q=Tremblay``, Storage URLs whose ``name=`` param embeds
#      uid / dossier / filename).
#   2. ``_SanitizingSpanExporter`` re-checks every span at export time:
#      query strings stripped from URL-like keys, plus the same email /
#      phone / postal scrub the logging ``RedactionFilter`` applies, on
#      every string at any depth of a value (see
#      ``_sanitize_attribute_value``).
#   3. The manual helpers (``span`` / ``add_attributes`` /
#      ``firestore_span``) drop ``SENSITIVE_KEYS`` attributes and scrub
#      values by the same walk (see ``_guard_attribute``).

# Attribute keys whose values are URLs / targets and may carry a query
# string (old and new HTTP semantic conventions).
_URL_ATTRIBUTE_KEYS: frozenset = frozenset(
    {
        "http.target",
        "http.url",
        "http.route",
        "url.full",
        "url.path",
        "url.query",
    }
)

# Deepest nesting the scrub walks into an attribute value (a mapping or a
# list/tuple holding another, and so on). A legitimate value nests a level or
# two; whatever sits deeper is replaced by ``_TOO_DEEP``, so the walk ends on
# any value, a caller's cyclic one included. Unbounded, it would raise
# RecursionError: at export inside the per-span except, which ships the span
# UNSANITIZED; at set time on a cyclic value, which would then cost its
# attribute. 16 also leaves room under protobuf's default 100-level parse
# limit: an OTLP request holding a mapping nested 32 deep no longer parses
# back (checked with protobuf 6.33).
_MAX_ATTRIBUTE_DEPTH: int = 16
_TOO_DEEP: str = "<truncated, too deep>"
# What the exporter ships in place of an attribute whose scrub raised: that
# attribute fails closed, the span's others keep their scrub.
_UNSANITIZABLE: str = "<unsanitizable>"


def _strip_query(value: str) -> str:
    """Drop the query string (and fragment) from a URL or request target."""
    stripped = value.split("?", 1)[0].split("#", 1)[0]
    return _REDACTION.SHARED_FEED_RE.sub("/calendrier-partage/<redacted>", stripped)


def _scrub_string(value: str) -> str:
    """Apply the logging email / phone / postal scrub to a span value.

    Calls the shared ``RedactionFilter`` instance so the regexes (and the
    court-file-number preservation logic) are not duplicated here.
    """
    return _REDACTION._redact_string(value)


def _decode_bytes(value: bytes) -> str:
    """Decode a bytes value so the string scrub can read it.

    UTF-8, as SDK 1.44.0 decoded bytes itself before 1.45.0 began storing
    them as given. An undecodable byte becomes U+FFFD instead of raising
    (1.44.0 dropped such an attribute), so the rest is still scrubbed.
    """
    return value.decode("utf-8", errors="replace")


def _is_sensitive_key(key: Any) -> bool:
    """Exact whole-key match, case-insensitive, as the logging layer's."""
    return isinstance(key, str) and key.lower() in SENSITIVE_KEYS


def _sanitize_attribute_value(key: str, value: Any, depth: int = 0) -> Any:
    """Sanitize a single span attribute value for export.

    Since SDK 1.45.0 a value may be a mapping, a nested sequence or bytes,
    all stored as given (1.44.0 dropped the first two and decoded bytes), so
    this walks every mapping value and every level of list/tuple, decoding
    bytes first: each string inside takes the same path as a plain string
    value. A mapping's keys are field names, like attribute keys: kept
    verbatim, each governing its own value (a URL key inside a mapping loses
    its query too), while a sequence's items fall under the sequence's key.
    ``url.query`` holds nothing but a query, so it is blanked whatever its
    shape (a mapping of parsed arguments included).
    """
    if depth > _MAX_ATTRIBUTE_DEPTH:
        return _TOO_DEEP
    if key == "url.query" and value is not None:
        return ""
    if isinstance(value, bytes):
        value = _decode_bytes(value)
    if isinstance(value, str):
        if key in _URL_ATTRIBUTE_KEYS:
            value = _strip_query(value)
        return _scrub_string(value)
    if isinstance(value, Mapping):
        return {
            k: _sanitize_attribute_value(k, v, depth + 1)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return tuple(
            _sanitize_attribute_value(key, v, depth + 1) for v in value
        )
    return value


def _guard_attribute(key: str, value: Any, depth: int = 0) -> Optional[Any]:
    """Cheap PII guard for hand-written span attributes.

    Returns ``None`` (meaning: drop the attribute) when the key is in the
    logging layer's :data:`SENSITIVE_KEYS`; scrubs email / phone / postal
    matches from string values otherwise. Walks a value as the SDK will
    store it: bytes, bytearray and memoryview decoded (the SDK would keep
    the last two as tuples of byte values, which no regex reads), every
    mapping value and every item of any sequence reached, a mapping key
    judged by the name the SDK gives it (``str()`` of a non-string key);
    an entry whose key is sensitive is dropped, as such an attribute is.
    Any other type is dropped too: SDK 1.45 would store its ``str()``
    (1.44.0 dropped it), and a repr is free text — ``request.headers``
    renders as « Authorization: Basic … ».
    """
    if _is_sensitive_key(key):
        return None
    if depth > _MAX_ATTRIBUTE_DEPTH:
        return _TOO_DEEP
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        value = _decode_bytes(bytes(value))
    if isinstance(value, str):
        return _scrub_string(value)
    if isinstance(value, Mapping):
        guarded = {}
        for k, v in value.items():
            name = k if isinstance(k, str) else str(k)
            if _is_sensitive_key(name):
                continue
            safe = _guard_attribute(name, v, depth + 1)
            if safe is None and v is not None:
                continue  # a type the SDK would str(): dropped
            guarded[name] = safe
        return guarded
    if isinstance(value, Sequence):
        return tuple(_guard_attribute(key, v, depth + 1) for v in value)
    return None


def _override_url_attributes(span_obj: Any, path: str) -> None:
    """Force a request span's URL attributes to the path only (no query)."""
    if span_obj is None:
        return
    try:
        if hasattr(span_obj, "is_recording") and not span_obj.is_recording():
            return
        span_obj.set_attribute("http.target", path)
        attrs = getattr(span_obj, "attributes", None)
        if attrs and "http.url" in attrs:
            span_obj.set_attribute(
                "http.url", _strip_query(str(attrs["http.url"]))
            )
    except Exception:  # pragma: no cover — never fail a request for tracing
        pass


def _flask_request_hook(span_obj: Any, environ: dict) -> None:
    """Overwrite the Flask span's captured target with the path only.

    ``FlaskInstrumentor`` captures ``http.target`` (and sometimes
    ``http.url``) *including* the query string, which leaks client-name
    searches such as ``/parties/?q=Tremblay``.  The hook runs while the
    span is still recording.  Note: the installed instrumentation version
    re-applies its collected attributes right after this hook, so the
    response hook below repeats the override and the sanitizing exporter
    guarantees it at export time.
    """
    _override_url_attributes(span_obj, environ.get("PATH_INFO", "/") or "/")


def _flask_response_hook(
    span_obj: Any, status: str, response_headers: list
) -> None:
    """Re-apply the path-only override once the response is finalized."""
    try:
        path = flask_request.environ.get("PATH_INFO", "/") or "/"
    except Exception:  # pragma: no cover — outside request context
        return
    _override_url_attributes(span_obj, path)


def _requests_request_hook(span_obj: Any, request_obj: Any) -> None:
    """Rewrite outbound ``http.url`` to ``scheme://host/path``.

    Firebase Storage URLs embed uid / dossier / filename in the ``name=``
    query param (and in the object path for the JSON API), so for any
    ``*storage.googleapis.com`` host the path is stripped too — only
    scheme + host are kept.
    """
    if span_obj is None:
        return
    try:
        if hasattr(span_obj, "is_recording") and not span_obj.is_recording():
            return
        url = getattr(request_obj, "url", None)
        if not url:
            return
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        # Rebuild from hostname (+port), never netloc — netloc would
        # reintroduce inline user:pass@ credentials that the default
        # instrumentation path strips via remove_url_credentials.
        authority = host + (f":{parts.port}" if parts.port else "")
        if host == "storage.googleapis.com" or host.endswith(".storage.googleapis.com"):
            sanitized = f"{parts.scheme}://{authority}"
        else:
            sanitized = f"{parts.scheme}://{authority}{parts.path}"
        span_obj.set_attribute("http.url", sanitized)
    except Exception:  # pragma: no cover — never fail a request for tracing
        pass


class _SanitizingSpanExporter(SpanExporter):
    """Defense-in-depth PII scrub applied to every span before export.

    Strips query strings from URL-like attribute keys and applies the
    logging email / phone / postal redaction to every string in an
    attribute value, at any depth of mappings and sequences, bytes decoded
    first; then delegates to the wrapped exporter (Cloud Trace in
    production, console in dev).
    """

    def __init__(self, delegate: SpanExporter) -> None:
        self._delegate = delegate

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        for span_obj in spans:
            try:
                attrs = span_obj.attributes
                if attrs:
                    sanitized = {}
                    for k, v in attrs.items():
                        try:
                            sanitized[k] = _sanitize_attribute_value(k, v)
                        except Exception:
                            # Fail closed for this attribute alone: the span's
                            # others keep their scrub. Its key is a field name.
                            sanitized[k] = _UNSANITIZABLE
                            logger.error(
                                "Span attribute sanitization FAILED for %r — "
                                "replaced by a placeholder",
                                k,
                                exc_info=True,
                            )
                    span_obj._attributes = sanitized

                # Sanitize status description (never ship raw exception text)
                status = span_obj.status
                if status and status.description:
                    try:
                        from opentelemetry.trace import Status
                        span_obj._status = Status(
                            status.status_code,
                            _scrub_string(status.description),
                        )
                    except Exception:
                        logger.error(
                            "Span status sanitization FAILED",
                            exc_info=True,
                        )

                # Sanitize span events (exception events, tracebacks, custom events)
                events = getattr(span_obj, "events", None)
                if events:
                    try:
                        from opentelemetry.sdk.trace import Event
                        new_events = []
                        for ev in events:
                            ev_attrs = ev.attributes or {}
                            sanitized_ev_attrs = {
                                k: _sanitize_attribute_value(k, v)
                                for k, v in ev_attrs.items()
                                if not _is_sensitive_key(k)
                            }
                            new_events.append(
                                Event(
                                    name=ev.name,
                                    attributes=sanitized_ev_attrs,
                                    timestamp=ev.timestamp,
                                )
                            )
                        span_obj._events = new_events
                    except Exception:
                        logger.error(
                            "Span events sanitization FAILED",
                            exc_info=True,
                        )
            except Exception:  # never block the export
                logger.error(
                    "Span attribute sanitization FAILED — spans may carry "
                    "unsanitized values",
                    exc_info=True,
                )
        return self._delegate.export(spans)

    def shutdown(self, timeout_millis: float = 30_000, **kwargs) -> None:
        # The signature accepts (and forwards) a timeout because
        # ``BatchProcessor.shutdown`` decides BY INTROSPECTION
        # (``inspect.getfullargspec``) whether to hand the exporter its
        # remaining time budget — a bare ``shutdown(self)`` silently opts out
        # of it. Harmless while the OTLP gRPC exporter ignores the value, but
        # this wrapper must stay transparent: shutdown can already block up
        # to 30 s draining the queue against an unreachable endpoint, which
        # is the gunicorn --graceful-timeout boundary.
        try:
            self._delegate.shutdown(timeout_millis=timeout_millis, **kwargs)
        except TypeError:
            # Delegates that take no timeout (ConsoleSpanExporter, the test
            # doubles) — call the plain form rather than failing shutdown.
            self._delegate.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self._delegate.force_flush(timeout_millis)


def init_app(flask_app: Flask) -> None:
    """Configure OpenTelemetry tracing for the Flask app.  Idempotent.

    * Installs a ``TracerProvider`` with a Resource describing the service.
    * In production: ``BatchSpanProcessor`` → Cloud Trace exporter.
      In dev: ``SimpleSpanProcessor`` → console exporter.
    * Sampling: ``TRACE_SAMPLE_RATIO`` env var, default 0.1 (10%).
    * Auto-instruments Flask, ``requests``, Jinja2.
    """
    if getattr(flask_app, "_pallas_tracing_initialized", False):
        return
    flask_app._pallas_tracing_initialized = True  # type: ignore[attr-defined]

    production = _is_production(flask_app)
    ratio = _resolve_sample_ratio()
    sampler = _build_sampler(production, ratio)

    provider = TracerProvider(resource=_build_resource(), sampler=sampler)

    if production:
        try:
            from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import (
                OTLPSpanExporter,
            )
            from opentelemetry.gcp_credential_provider import (
                create_google_grpc_credentials,
            )

            provider.add_span_processor(
                BatchSpanProcessor(
                    _SanitizingSpanExporter(
                        OTLPSpanExporter(
                            endpoint=OTLP_TRACES_ENDPOINT,
                            # `credentials=` is the ONLY auth path that
                            # refreshes. NEVER move this to `headers=`: the
                            # exporter freezes headers into a tuple at
                            # construction and reuses it for every RPC, so a
                            # Bearer token there expires after ~1 h — and
                            # UNAUTHENTICATED is not a retryable code, so
                            # export dies permanently while the app keeps
                            # serving. This helper builds the composite
                            # channel credentials whose AuthMetadataPlugin
                            # gRPC invokes per RPC, re-minting the token.
                            credentials=create_google_grpc_credentials(),
                        )
                    )
                )
            )
        except Exception as exc:
            logger.warning(
                "OTLP trace exporter unavailable (%s); spans will not "
                "be exported.  Tracing is non-fatal — continuing.",
                exc,
            )
    else:
        # Sanitize in dev too so the console output matches what would
        # actually be exported in production.
        provider.add_span_processor(
            SimpleSpanProcessor(_SanitizingSpanExporter(ConsoleSpanExporter()))
        )

    # ``set_tracer_provider`` is set-once; setting our provider before any
    # auto-instrumentation runs ensures every span is associated with this
    # provider.  Subsequent calls (e.g., from tests) are silently ignored
    # by the OTel API.
    otel_trace.set_tracer_provider(provider)

    _install_propagator()

    try:
        from opentelemetry.instrumentation.flask import FlaskInstrumentor
        from opentelemetry.instrumentation.jinja2 import Jinja2Instrumentor
        from opentelemetry.instrumentation.requests import RequestsInstrumentor

        FlaskInstrumentor().instrument_app(
            flask_app,
            excluded_urls=EXCLUDED_URLS,
            tracer_provider=provider,
            request_hook=_flask_request_hook,
            response_hook=_flask_response_hook,
        )
        # ``requests`` and Jinja2 instrumentors are global (not per-app).
        # OTel's instrumentors silently no-op on re-instrumentation, so it
        # is safe to call here even across multiple ``create_app`` paths.
        RequestsInstrumentor().instrument(
            tracer_provider=provider,
            request_hook=_requests_request_hook,
        )
        Jinja2Instrumentor().instrument(tracer_provider=provider)
    except Exception as exc:
        logger.warning("OTel auto-instrumentation failed: %s", exc)


# ── Manual instrumentation helpers ──────────────────────────────────────

def _tracer():
    """Lazy tracer accessor — picks up the current global provider."""
    return otel_trace.get_tracer("pallas")


@contextmanager
def span(name: str, **attributes: Any) -> Iterator[Any]:
    """Open a manual span as a context manager.

    Attributes whose value is ``None`` are dropped so callers can pass
    optional fields directly without ``if v is not None`` ladders.
    Attributes whose key is in the logging layer's ``SENSITIVE_KEYS`` are
    dropped, and string values are PII-scrubbed, inside mappings and
    sequences too (cheap guard for hand-written spans, see
    :func:`_guard_attribute`).

    Records the exception and sets ``Status(ERROR)`` if the wrapped block
    raises, then re-raises.
    """
    with _tracer().start_as_current_span(name) as s:
        for k, v in attributes.items():
            if v is None:
                continue
            # The guard walks the caller's value, so it runs inside the try
            # as well: an odd value costs its attribute, never the request.
            try:
                v = _guard_attribute(k, v)
                if v is not None:
                    s.set_attribute(k, v)
            except Exception:  # pragma: no cover — defensive against odd values
                pass
        try:
            yield s
        except Exception as exc:
            s.record_exception(exc)
            s.set_status(
                otel_trace.Status(
                    otel_trace.StatusCode.ERROR,
                    _scrub_string(str(exc)),
                )
            )
            raise


def traced(
    name: Optional[str] = None,
    **default_attributes: Any,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Decorate a function to run inside a span.

    The span name defaults to ``<module>.<qualname>`` if not given.
    Default attributes apply to every invocation.
    """

    def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        span_name = name or f"{fn.__module__}.{fn.__qualname__}"

        @wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            with span(span_name, **default_attributes):
                return fn(*args, **kwargs)

        return wrapper

    return decorator


def add_attributes(**attributes: Any) -> None:
    """Add attributes to the currently-active span, if any.

    Quietly no-ops when no span is recording — safe to call from utility
    code that may run outside a request context.  Applies the same
    sensitive-key drop + string scrub as :func:`span`.
    """
    current = otel_trace.get_current_span()
    if current is None:
        return
    if hasattr(current, "is_recording") and not current.is_recording():
        return
    for k, v in attributes.items():
        if v is None:
            continue
        try:  # guard inside the try, as in span()
            v = _guard_attribute(k, v)
            if v is not None:
                current.set_attribute(k, v)
        except Exception:  # pragma: no cover
            pass


@contextmanager
def firestore_span(
    operation: str,
    collection: str,
    doc_id: Optional[str] = None,
    **extra: Any,
) -> Iterator[Any]:
    """Wrap a Firestore call in a span with standardized attributes.

    Use sparingly — only on hot paths or where the call is the canonical
    next operation in a DAV request.  See ``OBSERVABILITY.md`` for the
    standard attribute set.
    """
    attrs: dict[str, Any] = {
        "db.system": "firestore",
        "db.collection": collection,
    }
    if doc_id is not None:
        attrs["db.document_id"] = doc_id
    attrs.update(extra)
    with span(f"firestore.{operation}", **attrs) as s:
        yield s


def current_trace_field(project_id: str) -> Optional[str]:
    """Return ``projects/{project_id}/traces/{trace_id}`` for the active span.

    This is what ``logging_setup`` injects as the ``trace`` field on every
    record, so logs and traces correlate in the Cloud Logging UI.
    Returns ``None`` if no span is active or the project ID is empty.
    """
    if not project_id:
        return None
    span_obj = otel_trace.get_current_span()
    if span_obj is None:
        return None
    ctx = span_obj.get_span_context()
    if not ctx or not ctx.trace_id:
        return None
    return f"projects/{project_id}/traces/{format(ctx.trace_id, '032x')}"


__all__: Iterable[str] = (
    "DEFAULT_SAMPLE_RATIO",
    "EXCLUDED_URLS",
    "add_attributes",
    "current_trace_field",
    "firestore_span",
    "init_app",
    "span",
    "traced",
)
