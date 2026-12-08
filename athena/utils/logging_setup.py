"""Centralized logging setup for Pallas Athena.

This module is the single entry point for everything observability-related:

* ``init_app(flask_app)`` configures a Cloud Logging handler in production
  (via ``google.cloud.logging.handlers.CloudLoggingHandler`` named
  ``pallas-athena`` — which, unlike the deprecated ``AppEngineHandler``,
  routes ``record.json_fields`` into the LogEntry ``jsonPayload``) or a
  stderr stream handler locally, attaches the context and redaction
  filters, and registers a ``before_request`` hook that populates the
  per-request context.
* Every record emitted through the standard ``logging`` framework carries
  a stable set of structured fields — ``request_id``, ``trace``,
  ``auth_context``, ``route``, ``method``, ``is_htmx`` — merged into
  ``record.json_fields`` by ``ContextFilter``.
* ``RedactionFilter`` enforces the spec's "Do not log PII" rule
  (CLAUDE.md, Security Rules) at the filter layer: sensitive keys are
  replaced with ``"<redacted>"`` and free-text email / phone / postal-code
  matches are scrubbed — in ``json_fields``, in the formatted message
  (``%``-style args are pre-interpolated so the scrub sees the final
  text), and in rendered exception tracebacks.  Control characters are
  escaped to visible sequences (``\n`` → ``\\n``) so user-controlled
  values cannot forge log entries (CWE-117).  Quebec court file
  numbers are preserved by default (public information once filed) —
  flip ``REDACT_COURT_FILE_NUMBERS`` to ``True`` to redact them too.
* ``sanitize_log_value`` is the call-site companion: wrap user-controlled
  values (URL path segments, request fields) interpolated into log
  messages.
* Typed helpers emit through dedicated logger names (``pallas.auth``,
  ``pallas.dossier``, ``pallas.dav``, ``pallas.security``,
  ``pallas.unexpected``, ``pallas.settings``, ``pallas.trust``, …) so that
  log-based metrics filter cleanly by ``logName``.  **``__all__`` below is
  the inventory** — there are thirteen, and this paragraph used to name five,
  which made it useless as a registration checklist.

To add a new event type: extend the relevant ``Literal`` (or add a new
helper for a new domain), then document it in ``OBSERVABILITY.md``.
"""

import contextvars
import json
import logging
import os
import re
import sys
import uuid
from typing import Any, Iterable, Literal, Optional

from flask import Flask, has_request_context, request, session


# ── Public configuration ────────────────────────────────────────────────

# The Cloud Logging log name of both services: ``_build_handler`` names its
# ``CloudLoggingHandler`` with it. Every log-based counter filters on it (the
# ``logName`` of each file under the repo root's ``monitoring/metrics/``), so
# renaming it silently zeroes them all; ``tests/test_monitoring_definitions.py``
# pins the files to this constant, and ``tests/test_deployment_inventory.py``
# pins ``utils/deployment_inventory.APP_LOG_NAME`` (the docs' copy) to it.
APP_LOG_NAME = "pallas-athena"

REDACT_COURT_FILE_NUMBERS: bool = False

SENSITIVE_KEYS: set[str] = {
    "authorization",
    "cookie",
    "set-cookie",
    "session",
    "password",
    "password_hash",
    "secret",
    "api_key",
    "token",
    "id_token",
    "access_token",
    "refresh_token",
    "private_key",
    "dav_password_hash",
    "csrf_token",
    "firebase_token",
    "secret_value",
    # Credentials & secrets defense-in-depth:
    "client_secret",
    "cf_origin_secret",
    "origin_secret",
    "graph_client_secret",
    "courrier_graph_client_secret",
    "flask_secret_key",
    "portail_secret_key",
    "code_verifier",
    "code_challenge",
    "upload_url",
    "appcheck_debug_token",
    "debug_token",
    "app_check_token",
    "verification_code",
    "signature",
    "credential",
    "credentials",
}


# ── Request-scoped context (ContextVar) ─────────────────────────────────

_log_context: contextvars.ContextVar[dict[str, Any]] = contextvars.ContextVar(
    "pallas_log_context", default={}
)


def bind_context(**fields: Any) -> None:
    """Merge fields into the current logging context.

    Use this from background tasks, scripts, or webhook handlers that
    run outside a Flask request context.
    """
    current = dict(_log_context.get())
    current.update(fields)
    _log_context.set(current)


def clear_context() -> None:
    """Reset the logging context to empty."""
    _log_context.set({})


# ── Trace correlation (read from active OTel span) ──────────────────────
#
# We deliberately do *not* parse ``X-Cloud-Trace-Context`` ourselves.  The
# OTel composite propagator installed by ``tracing_setup`` extracts that
# header (and W3C ``traceparent``) into the active span context, so reading
# the active span here yields the same trace ID and avoids divergence
# between the Cloud Logging ``trace`` field and Cloud Trace.


# ── Auth context derivation ─────────────────────────────────────────────

_DAV_PREFIX = "/dav/"
_MCP_PATH = "/mcp"
_ANON_PREFIXES: tuple[str, ...] = (
    "/auth/",
    "/static/",
    "/.well-known/",
)


def _derive_auth_context(path: str) -> str:
    """Classify the request as ``session`` / ``dav_basic`` / ``mcp_bearer`` / ``anonymous``.

    The classification is based on the request path and (for non-public
    paths) the presence of a Firebase session.  We never include the
    user's email or UID — the spec is single-user and that would just
    duplicate PII across every record.
    """
    if path.startswith(_DAV_PREFIX):
        return "dav_basic"
    if path.startswith("/calendrier-partage/"):
        return "public_feed"
    if path == _MCP_PATH or path.startswith(_MCP_PATH + "/"):
        return "mcp_bearer"
    for prefix in _ANON_PREFIXES:
        if path.startswith(prefix):
            return "anonymous"
    if has_request_context():
        try:
            if session.get("user_id"):
                return "session"
        except Exception as exc:
            log_security_event(
                "session_lookup_failure",
                "warning",
                reason=type(exc).__name__,
                path=path,
            )
    return "anonymous"


# ── Filters ─────────────────────────────────────────────────────────────

class ContextFilter(logging.Filter):
    """Inject request-scoped context into ``record.json_fields``.

    Reads the current ``ContextVar`` snapshot.  Fields that the call site
    already supplied via ``extra={"json_fields": {...}}`` take precedence
    over context fields — that lets a single call override
    ``request_id`` for chained worker correlation, etc.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        existing = getattr(record, "json_fields", None)
        if not isinstance(existing, dict):
            existing = {}
        ctx = dict(_log_context.get())
        merged: dict[str, Any] = {**ctx, **existing}
        record.json_fields = merged
        return True


class RedactionFilter(logging.Filter):
    """Strip PII and secrets from log records before they are emitted.

    Runs after :class:`ContextFilter`.  Drops keys in :data:`SENSITIVE_KEYS`
    replacing values with ``"<redacted>"`` so the field shape is preserved for
    log-based metrics.  Matching is **exact whole-key membership** after
    ``.lower()`` (see :meth:`_redact_field`) — NOT a substring test.  So a
    field named ``secret`` is dropped while ``client_secret`` would not be:
    add the exact key to :data:`SENSITIVE_KEYS` rather than relying on a
    resemblance, and never widen this to a substring scan.  Walks string values and
    redacts emails, E.164 / North American phone numbers, and Canadian
    postal codes.  Truncates strings longer than :data:`MAX_LEN`.

    Coverage: ``record.json_fields`` (recursively), dict messages, plain
    string messages, ``%``-style ``args`` (pre-interpolated so the scrub
    sees the final message), exception tracebacks (pre-rendered into
    ``record.exc_text``), and the request URL Cloud Logging attaches
    (``record._http_request``), which loses its query string and fragment.
    """

    EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
    POSTAL_RE = re.compile(r"\b[A-Za-z]\d[A-Za-z]\s?\d[A-Za-z]\d\b")
    COURT_FILE_RE = re.compile(r"\b\d{3}-\d{2}-\d{6}-\d{3}\b")
    SHARED_FEED_RE = re.compile(r"/calendrier-partage/[^\s/?#]+")
    PHONE_RE = re.compile(
        r"\+\d{10,15}"
        r"|\(\d{3}\)\s*\d{3}[-.\s]?\d{4}"
        r"|\b\d{3}[-.]\d{3}[-.]\d{4}\b"
        r"|\b1?\d{10}\b"
    )
    # C0 + DEL + C1 control characters and the Unicode line/paragraph
    # separators. Newlines in a log message enable log forging on
    # plain-text handlers (CWE-117); C1 \x85 (NEL) and U+2028/U+2029 are
    # included because str.splitlines() and some log viewers treat them as
    # line boundaries too. Escaped to visible sequences rather than
    # stripped so an injection attempt remains visible in the record.
    CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
    _CONTROL_ESCAPES = {"\n": "\\n", "\r": "\\r", "\t": "\\t"}
    MAX_LEN = 2048

    # Used only to render exc_info into text (thread-safe: delegates to
    # the ``traceback`` module).
    _EXC_FORMATTER = logging.Formatter()

    def filter(self, record: logging.LogRecord) -> bool:
        json_fields = getattr(record, "json_fields", None)
        if isinstance(json_fields, dict):
            record.json_fields = self._redact_value(json_fields)
        if isinstance(record.msg, dict):
            record.msg = self._redact_value(record.msg)
        elif record.args:
            # %-style args are interpolated at emit time — *after* filters
            # run — so scrubbing record.msg alone would leak the arg
            # values.  Pre-format here so the redaction regexes see the
            # final message, then drop the args so handlers don't
            # re-interpolate.
            try:
                record.msg = self._redact_string(record.getMessage())
                record.args = None
            except Exception:
                # Malformed %-interpolation: leave the record untouched
                # and let the handler's own error handling surface it.
                pass
        elif isinstance(record.msg, str):
            record.msg = self._redact_string(record.msg)
        if record.exc_info:
            # Tracebacks render at format time (after filters) from
            # ``exc_info``, so exception messages embedding emails or
            # paths would ship verbatim.  Pre-render the traceback here,
            # scrub it line by line (per-line so MAX_LEN truncation never
            # swallows the whole stack), cache it in ``exc_text`` and
            # clear ``exc_info``.  Both the Cloud Logging handler and the
            # stderr handler format via stdlib ``Formatter.format``, which
            # appends ``exc_text`` verbatim whenever it is set — so both
            # paths emit the redacted traceback.
            #
            # Trade-off: Cloud Error Reporting groups errors by stack
            # trace, so scrubbing PII embedded in exception messages may
            # split or merge some error groups.  Accepted — shipping PII
            # to Cloud Logging is the worse failure mode.
            try:
                exc_text = record.exc_text or self._EXC_FORMATTER.formatException(
                    record.exc_info
                )
                # Split on "\n" only — NOT splitlines(), which also treats
                # \v \f \x1c-\x1e \x85 U+2028/U+2029 as boundaries and would
                # re-emit them as real newlines after the join, bypassing
                # control-character neutralization (verified forgeable via
                # a crafted exception message). With a plain split those
                # bytes stay inside a line and _redact_string escapes them.
                record.exc_text = "\n".join(
                    self._redact_string(line) for line in exc_text.split("\n")
                )
                record.exc_info = None
            except Exception:
                # Never let redaction break logging itself; worst case the
                # handler renders the raw exc_info as before.
                pass
        self._strip_request_query(record)
        return True

    @staticmethod
    def _strip_request_query(record: logging.LogRecord) -> None:
        """Drop the query string and fragment of the attached request URL.

        google-cloud-logging's CloudLoggingFilter — added by
        CloudLoggingHandler's own __init__, so it runs before this filter —
        copies ``flask.request.url`` into ``record._http_request``, which
        ships as the entry's ``httpRequest.requestUrl``. The query is free
        text (a search, ``?q=Tremblay``, carries a client's name, which no
        regex here matches), so it never leaves; the path stays. A new dict,
        never the caller's: an ``extra={"http_request": ...}`` is copied in
        as-is.
        """
        http_request = getattr(record, "_http_request", None)
        if not isinstance(http_request, dict):
            return
        url = http_request.get("requestUrl")
        if not isinstance(url, str):
            return
        stripped = url.split("?", 1)[0].split("#", 1)[0]
        stripped = RedactionFilter.SHARED_FEED_RE.sub(
            "/calendrier-partage/<redacted>", stripped
        )
        if stripped == url:
            return
        record._http_request = {**http_request, "requestUrl": stripped}
        # The structured (stdout) handler prints this rendering instead.
        if hasattr(record, "_http_request_str"):
            record._http_request_str = json.dumps(
                record._http_request, ensure_ascii=False
            )

    def _redact_value(self, value: Any) -> Any:
        if isinstance(value, dict):
            # Neutralize control chars in string KEYS too (values are scrubbed
            # via _redact_field → _redact_string). The redaction decision still
            # uses the ORIGINAL key, so SENSITIVE_KEYS matching is unaffected —
            # only the emitted key is escaped, closing a CWE-117 gap where a
            # newline in an attacker-influenced nested key could reach a
            # plain-text handler unescaped.
            return {
                (self._neutralize_controls(k) if isinstance(k, str) else k):
                self._redact_field(k, v)
                for k, v in value.items()
            }
        if isinstance(value, list):
            return [self._redact_value(v) for v in value]
        if isinstance(value, tuple):
            return tuple(self._redact_value(v) for v in value)
        if isinstance(value, str):
            return self._redact_string(value)
        return value

    def _redact_field(self, key: str, value: Any) -> Any:
        if isinstance(key, str) and key.lower() in SENSITIVE_KEYS:
            return "<redacted>"
        return self._redact_value(value)

    @classmethod
    def _escape_control(cls, m: "re.Match[str]") -> str:
        ch = m.group(0)
        mapped = cls._CONTROL_ESCAPES.get(ch)
        if mapped is not None:
            return mapped
        o = ord(ch)
        return f"\\x{o:02x}" if o <= 0xFF else f"\\u{o:04x}"

    def _neutralize_controls(self, s: str) -> str:
        return self.CONTROL_RE.sub(self._escape_control, s)

    def _redact_string(self, s: str) -> str:
        if len(s) > self.MAX_LEN:
            return f"<truncated, {len(s)} chars>"
        # Control neutralization runs LAST: the PII regexes rely on \s
        # matching raw control whitespace (a phone split across "\n" must
        # still redact), and the \x00 court-file placeholder tokens below
        # are restored before the controls pass ever sees the string.
        s = self.SHARED_FEED_RE.sub("/calendrier-partage/<redacted>", s)
        if REDACT_COURT_FILE_NUMBERS:
            s = self.COURT_FILE_RE.sub("<court-file>", s)
            s = self.EMAIL_RE.sub("<email>", s)
            s = self.POSTAL_RE.sub("<postal>", s)
            s = self.PHONE_RE.sub("<phone>", s)
            return self._neutralize_controls(s)
        # Preserve court file numbers: stash them in placeholders, redact
        # the rest, then restore.  This keeps phone / postal regexes from
        # over-matching segments inside a court file number.
        placeholders: list[tuple[str, str]] = []

        def _swap(m: re.Match[str]) -> str:
            token = f"\x00CFN{len(placeholders)}\x00"
            placeholders.append((token, m.group(0)))
            return token

        s = self.COURT_FILE_RE.sub(_swap, s)
        s = self.EMAIL_RE.sub("<email>", s)
        s = self.POSTAL_RE.sub("<postal>", s)
        s = self.PHONE_RE.sub("<phone>", s)
        for token, original in placeholders:
            s = s.replace(token, original)
        return self._neutralize_controls(s)


def sanitize_log_value(value: Any) -> str:
    """Return ``value`` as a single-line string safe to interpolate in a log.

    Strips CR/LF so user-controlled values (URL path segments, request
    fields) cannot forge log entries (CWE-117). The plain ``str.replace``
    chain is deliberate — CodeQL's log-injection query recognizes it as a
    sanitizer, so taint is cut at the call site. :class:`RedactionFilter`
    also neutralizes control characters centrally; this helper exists so
    the fix is visible where the untrusted value enters the log call.
    """
    s = str(value)
    return s.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")


# ── Init ────────────────────────────────────────────────────────────────

def _is_production(flask_app: Flask) -> bool:
    return (
        flask_app.config.get("ENV") == "production"
        or os.environ.get("ENV") == "production"
    )


def _build_handler(flask_app: Flask) -> logging.Handler:
    if _is_production(flask_app):
        try:
            import google.cloud.logging
            from google.cloud.logging.handlers import CloudLoggingHandler

            client = google.cloud.logging.Client()
            # CloudLoggingHandler, NOT AppEngineHandler: the latter (now
            # deprecated) str-formats every record in ``emit`` and drops
            # ``record.json_fields`` entirely, so all our structured events
            # shipped as ``textPayload`` with a null ``jsonPayload`` —
            # log-based metrics filtering on ``jsonPayload.event`` matched
            # nothing. CloudLoggingHandler routes ``json_fields`` into the
            # LogEntry ``jsonPayload`` (with the human message under
            # ``message``), keeps the ``pallas-athena`` log name, detects
            # the ``gae_app`` monitored resource, and infers the trace from
            # the active OTel span for native Cloud Trace correlation.
            return CloudLoggingHandler(client, name=APP_LOG_NAME)
        except Exception as exc:
            # Fall through to stderr if Cloud Logging is unreachable —
            # we never want logging configuration to fail the boot.
            sys.stderr.write(
                f"[pallas-athena] Cloud Logging unavailable, "
                f"falling back to stderr handler: {exc!r}\n"
            )
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(
        logging.Formatter(
            fmt="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S",
        )
    )
    return handler


# google-cloud-storage ≥ 3.12.1 warns, through logger
# "google.cloud.storage.blob", when a ranged download returns more bytes than
# requested — and formats the bucket and the OBJECT name into the message. An
# object name ends in the client's file name (users/{uid}/dossiers/{id}/
# documents/{doc}/{filename}, staging/{uid}/{uuid}/{filename}), and the
# RedactionFilter does not scrub names. This filter keeps the warning (a
# signal worth having) and its byte count, and withholds both names. It sits
# on that logger itself, installed at import so both services carry it: a
# filter on a parent logger would not apply (logger filters are not
# inherited).
GCS_EXTRA_BYTES_PREFIX = "storage: received %d more bytes than requested"


class _StorageObjectNameFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if (
            isinstance(record.msg, str)
            and record.msg.startswith(GCS_EXTRA_BYTES_PREFIX)
            and isinstance(record.args, tuple)
            and record.args
        ):
            record.msg = (
                GCS_EXTRA_BYTES_PREFIX
                + " from GCS (bucket and object names withheld)"
            )
            record.args = (record.args[0],)
        return True


GCS_OBJECT_NAME_FILTER = _StorageObjectNameFilter()
logging.getLogger("google.cloud.storage.blob").addFilter(GCS_OBJECT_NAME_FILTER)


def init_app(flask_app: Flask) -> None:
    """Configure logging for the Flask app.  Idempotent.

    * Attaches one handler (Cloud Logging in production, stderr otherwise)
      with :class:`ContextFilter` then :class:`RedactionFilter`.
    * Registers a ``before_request`` hook that populates the request
      context (request id, trace, auth_context, route, method, is_htmx).
    * Registers a ``teardown_request`` hook that clears the context.
    """
    if getattr(flask_app, "_pallas_logging_initialized", False):
        return
    flask_app._pallas_logging_initialized = True  # type: ignore[attr-defined]

    project_id = flask_app.config.get(
        "FIREBASE_PROJECT_ID"
    ) or os.environ.get("FIREBASE_PROJECT_ID", "")

    handler = _build_handler(flask_app)
    handler.addFilter(ContextFilter())
    handler.addFilter(RedactionFilter())

    root_logger = logging.getLogger()
    for existing in list(root_logger.handlers):
        root_logger.removeHandler(existing)
    root_logger.addHandler(handler)
    root_logger.setLevel(
        logging.INFO if _is_production(flask_app) else logging.DEBUG
    )

    @flask_app.before_request
    def _populate_request_context() -> None:
        path = request.path
        url_rule = request.url_rule
        route = url_rule.rule if url_rule is not None else path
        request_id = (
            request.headers.get("X-Request-Id") or uuid.uuid4().hex
        )
        ctx: dict[str, Any] = {
            "request_id": request_id,
            "auth_context": _derive_auth_context(path),
            "route": route,
            "method": request.method,
            "is_htmx": bool(request.headers.get("HX-Request")),
        }
        # Trace ID comes from the active OTel span (populated by the
        # Flask instrumentation, which extracts ``X-Cloud-Trace-Context``
        # / W3C ``traceparent`` via the global propagator).  Imported
        # locally to avoid a hard dep cycle if tracing is not installed.
        try:
            from utils.tracing_setup import current_trace_field

            trace = current_trace_field(project_id)
        except Exception:  # pragma: no cover — tracing optional
            trace = None
        if trace:
            ctx["trace"] = trace
        _log_context.set(ctx)

    @flask_app.teardown_request
    def _clear_request_context(exc: Optional[BaseException] = None) -> None:
        _log_context.set({})


# ── Typed event helpers ─────────────────────────────────────────────────

_PALLAS_AUTH = logging.getLogger("pallas.auth")
_PALLAS_DOSSIER = logging.getLogger("pallas.dossier")
_PALLAS_DAV = logging.getLogger("pallas.dav")
_PALLAS_SECURITY = logging.getLogger("pallas.security")
_PALLAS_UNEXPECTED = logging.getLogger("pallas.unexpected")
_PALLAS_MCP = logging.getLogger("pallas.mcp")
_PALLAS_TEMPLATES = logging.getLogger("pallas.templates")
_PALLAS_TRUST = logging.getLogger("pallas.trust")
_PALLAS_ADMIN_LEDGER = logging.getLogger("pallas.admin_ledger")
_PALLAS_PORTAIL = logging.getLogger("pallas.portail")
_PALLAS_BOOKINGS = logging.getLogger("pallas.bookings")
_PALLAS_HEARING = logging.getLogger("pallas.hearing")
_PALLAS_SETTINGS = logging.getLogger("pallas.settings")
_PALLAS_INVOICE = logging.getLogger("pallas.invoice")
_PALLAS_PROTOCOL = logging.getLogger("pallas.protocol")
_PALLAS_PARTIE = logging.getLogger("pallas.partie")
_PALLAS_COURRIER = logging.getLogger("pallas.courrier")
_PALLAS_ONEDRIVE = logging.getLogger("pallas.onedrive")


AuthEvent = Literal[
    "login",
    "logout",
    "mfa_challenge",
    "mfa_success",
    "auth_failure",
    "appcheck_failure",
    "rate_limit_hit",
    # « Paramètres → Sécurité » (2026-09-07). Tout s'y joue dans le
    # navigateur, contre Google : `firebase-admin` 7.7.0 n'a AUCUNE surface
    # MFA, donc sans ces lignes le serveur n'apprendrait RIEN d'un
    # changement de mot de passe ou de second facteur — et pour un logiciel
    # qui tient des dossiers privilégiés, « quand le facteur a-t-il changé,
    # depuis quelle adresse » est exactement ce qu'on veut après coup.
    # Vocabulaire FERMÉ : la route refuse tout ce qui n'est pas ici.
    "password_changed",
    "mfa_enrolled",
    "mfa_unenrolled",
    "mfa_unenroll_failed_zero_factors",
    # 2026-09-13 : un échec d'inscription ne laissait AUCUNE trace — la
    # route n'était appelée que sur les succès. Il porte `error_code_client`,
    # le code Firebase tel que le navigateur l'a vu.
    "mfa_enroll_failed",
    "reauth_failed",
]
DossierEvent = Literal[
    "created",
    "updated",
    "archived",
    "viewed",
    "deleted",
    "court_file_parsed",
    "budget_saved",
    "budget_exported",
    # Lot 3a (étape 2) : un enregistrement de budget refusé parce qu'une
    # version plus récente a été enregistrée depuis que le formulaire a été
    # rendu. Numéros de version seulement.
    "budget_version_conflict",
    # Reclassement de phase (août 2026). La SEULE écriture que
    # l'application accepte sur une ligne déjà facturée — donc la seule
    # dont une trace vaut d'être gardée, même si la phase ne porte aucun
    # chiffre. Codes et identifiants uniquement.
    "phase_reclassified",
    # Dossiers système (lot 2A, T2, 2026-09-27). « Projets » et « Reçus du
    # portail » sont désormais trouvés par leur rôle ; un dossier créé par
    # NOM avant ce lot est adopté UNE fois, et cette ligne le dit.
    # Identifiants et comptes seulement.
    "system_folder_adopted",
    # L'arborescence par défaut (2026-09-30) : les dix-huit dossiers de
    # classement d'un dossier — créés ou complétés (comptes par nœud), restés
    # incomplets (un refus, ou des nœuds qu'on n'a pas pu placer), et un
    # ancien « Projets » / « Reçus du portail » rangé sous « Travaux » /
    # « Correspondance ». Identifiants, rôles et comptes seulement — jamais un nom.
    "default_folder_tree_created",
    "default_folder_tree_incomplete",
    "system_folder_relocated",
    # Visibilité DavX5 d'un dossier (lot 4a, services/dossier_dav). Un
    # changement de statut qui fait entrer ou sortir la collection du
    # téléphone, une purge (ou un rétablissement) restée INCOMPLÈTE — à
    # ERROR, c'est la ligne qui dit « des éléments sont restés sur le
    # téléphone » —, et une resynchronisation demandée. Identifiants,
    # statuts, sens et comptes seulement — jamais un titre.
    "dossier_status_changed",
    "dossier_dav_visibility_incomplete",
    "dossier_dav_resynced",
    # Lot 4b : le connecteur a rafraîchi les noms de parties qu'un ou
    # plusieurs dossiers gardent (update_dossier_party, refresh_names) — un
    # lot, donc des COMPTES : `mcp_write` n'a pas d'entité unique à nommer.
    "dossier_party_names_refreshed",
]
# Séries récurrentes d'audiences. Un seul clic y crée ou détruit jusqu'à 60
# documents, frappe autant de pierres tombales et pousse autant de VEVENT vers
# le téléphone : sans ces événements, l'opération la plus conséquente du
# Calendrier ne laisserait AUCUNE trace (routes/hearings n'en émettait pas).
HearingSeriesEvent = Literal[
    "series_created",
    "series_deleted",
    "series_unlinked",
]
# Contacts (lot 4a). A compliance confirmation turns a Claude inscription
# into the lawyer's attestation (D7) — the one KYC act worth a trace of its
# own. IDs and field names only: never a name, a note or a status text.
PartieEvent = Literal[
    "kyc_confirmed",
    # Lot 4b : le connecteur a INSCRIT une vérification (record_kyc_status)
    # — présumée jusqu'au « Confirmer » du juriste. Champ et drapeaux
    # seulement : jamais le statut en clair d'un contact nommé, jamais une
    # note.
    "kyc_recorded",
    # Lot 2 of the compliance work (2026-11): a contact's proofs of identity
    # (routes/parties). Ids, the file type and the size only — never a
    # display name, a file name, a storage path or a signed URL. Filed by
    # THIS call (never a replay), renamed when the name changed, deleted
    # when THIS call removed the record (beside its one audit_events row).
    "id_proof_filed",
    "id_proof_renamed",
    "id_proof_deleted",
]
DavOperation = Literal[
    "propfind",
    "report",
    "get",
    "put",
    "delete",
    "mkcol",
    "sync_collection",
]
# "root" (fixes of lot 4): the /dav/ discovery PROPFIND, which logs only when
# it could not read what it must list (503, reason lecture_indisponible).
DavCollectionType = Literal["addressbook", "calendar", "tasks", "dossier",
                            "root"]
SecurityEvent = Literal[
    "csrf_failure",
    "request_too_large",
    "appspot_blocked",
    "csp_violation",
    "appcheck_failure",
    "session_lookup_failure",
    "redirect_rejected",
    # The two fail-open controls, saying so (2026-09-07). Until now this
    # vocabulary had no CONFIGURATION event at all: `appcheck_failure` is the
    # opposite of these — it fires when a token FAILS verification, i.e. when
    # the control is working. A control that has silently disabled itself
    # emitted nothing queryable, and `scripts/check_config.py` was the only
    # thing that would report it. Nothing ran that, which is how
    # `cf-origin-secret` came to not exist for months with nothing signalling
    # it. These land in `jsonPayload.event`, so a log-based metric can alert
    # with nobody looking at a screen.
    #
    # Both warn ONCE per process: they describe a deployment, not a request.
    "appcheck_disabled",
    "origin_secret_disabled",
]
SecuritySeverity = Literal["warning", "error", "critical"]
McpEvent = Literal[
    "mcp_client_registered",
    "mcp_consent",
    "mcp_token_issued",
    "mcp_token_refused",
    "mcp_token_revoked",
    "mcp_family_revoked",
    "mcp_auth_failure",
    "mcp_brake_engaged",
    "mcp_initialize",
    "mcp_tool_call",
    # Write tools (Phase L). IDs and counts only — a note's title and body
    # are privileged legal work product and are NEVER logged (RedactionFilter
    # does not auto-scrub titles or free text).
    "mcp_note_written",
    "mcp_write_refused",

    # Analyse documentaire (août 2026). Identifiants et CODES seulement —
    # jamais le résumé, jamais un nom de partie extrait, jamais une ligne
    # du document : le contenu est privilégié, et tout l'objet de l'outil
    # est qu'il l'a lu.
    "mcp_document_analysed",
    # The generalized write audit line. endpoint.py has emitted it since
    # July 2026 and OBSERVABILITY.md has documented it just as long — only
    # this Literal lied, so a reader checking the type concluded the event
    # did not exist.
    "mcp_write",
    # Le lot de reclassement de phase. `mcp_write` se déclenche bien, mais
    # avec `entity_id: None` — honnête, un lot n'a pas d'entité unique —,
    # d'où cette ligne de COMPTES à côté. Jamais de liste d'identifiants.
    "mcp_phase_bulk",
    # Les créateurs en lot (create_time_entries_bulk / create_expenses_bulk).
    # Même raison que `mcp_phase_bulk` : `mcp_write` part avec
    # `entity_id: None`, donc les COMPTES vivent ici. Jamais de liste
    # d'identifiants, jamais une description, jamais un montant.
    "mcp_entry_bulk",
    # The idempotency store (mcp_idempotency) could not be read or written.
    # Under the `optional` policy the write went ahead regardless (the store
    # fails OPEN); under `required` the call was refused (fails CLOSED). `op`
    # says which operation, `error_type` the exception's class — never its
    # text, which can carry the stored result. Replaced two raw
    # `logger.warning`.
    "mcp_idempotency_store_failure",
    # A write COMMITTED, then a later step of the same call failed; the
    # client was told « ENREGISTRÉE — NE PAS RÉESSAYER ». WARNING (this
    # helper cannot emit ERROR) — the ERROR with the traceback is the
    # `unexpected` line run_write logs beside it. Ids and counts only.
    "mcp_write_partial",
    # Lot 2A (T7): move_documents refiled a batch. `mcp_write` fires with
    # `entity_id: None` (a batch has no single entity), so the counts live
    # here — the `mcp_phase_bulk` precedent. Never an id list, never a name.
    "mcp_documents_moved",
    # Lot 2A (T9): the upload ticket. `mcp_upload_opened` — begin_upload
    # opened a ticket (ticket_id, purpose, size_bytes, ext, template_mode,
    # dossier_id). `mcp_upload_finalized` — a ticket SETTLED: filed
    # (success; document_id | template_id, already_finalized) or refused
    # (reason ∈ the ticket's refusal codes, `settled`). Never the upload
    # URL, the MD5, a file name, nor an identifier the leak scan found.
    "mcp_upload_opened",
    "mcp_upload_finalized",
]
McpOutcome = Literal["success", "failure", "refused"]
SettingsEvent = Literal[
    # Le profil du cabinet (settings/cabinet). Un enregistrement change en
    # silence l'en-tête de chaque document généré, les numéros de taxe de
    # toute facture future et le télécopieur de chaque procédure : `updated_at`
    # dit QUAND, jamais QUOI. D'où la liste de NOMS de champs — jamais de
    # valeurs : le filtre de rédaction masque courriels et téléphones, mais
    # PAS les noms de personnes, et `nom` en est un.
    "cabinet_updated",
    "cabinet_refused",
    # Les réglages d'intégration (settings/integrations). Mêmes raisons, plus
    # une : un mot-clé d'objet mal réglé arrête la synchro Bookings en
    # silence, donc savoir QUAND les champs ont bougé est la première chose
    # qu'on veut en diagnostiquant « plus rien n'entre ».
    "integrations_updated",
    "integrations_refused",
    # Les réglages de rendez-vous et réunions Teams (settings/rendez_vous).
    # Mêmes règles : noms de champs modifiés seulement, jamais les libellés
    # ou ordres du jour.
    "rendez_vous_reglages_updated",
    "rendez_vous_reglages_refused",
    # Flux .ics partagé assaini (1j) : événements sans jeton ni PII.
    "shared_calendar_token_rotated",
    "shared_calendar_token_revoked",
    "shared_calendar_rejected",
]
TemplateEvent = Literal[
    "template_uploaded",
    "template_updated",
    "template_deleted",
    "template_activated",
    "template_deactivated",
    "template_version_restored",
    "template_edit_conflict",
    "document_generated",
    "generation_failed",
]
TrustEvent = Literal[
    "trust_transaction_created",
    "trust_transaction_cleared",
    "trust_transaction_reversed",
    "trust_overdraft_refused",
    "trust_transaction_refused",
    # Lot 5a (step 3) — the fee payment, ONE transaction for the trust
    # entry, its administration recette and the invoice's payment.
    "trust_fee_payment_recorded",
    "trust_fee_payment_refused",
    "trust_fee_payment_reversed",
    "trust_reconciliation_completed",
    "trust_reconciliation_variance",
    "trust_reconciliation_abandoned",
    # 2026-11-10 — the bank statement a reconciliation rests on
    # (models/releve_conciliation): ids, size and type, never a file name.
    "trust_reconciliation_statement_attached",
    "trust_reconciliation_statement_removed",
    "trust_receipt_attached",
    "trust_export",
]
TrustOutcome = Literal["success", "refused"]
# Comptabilité d'administration (August 2026) — the operations-account /
# corporate-card sibling of the trust register. Same discipline: IDs, counts
# and cents deltas never appear; supplier names and descriptions are NEVER
# logged (RedactionFilter does not auto-scrub names).
AdminLedgerEvent = Literal[
    "admin_transaction_created",
    "admin_transaction_updated",
    "admin_transaction_deleted",
    "admin_transaction_cleared",
    "admin_transaction_reversed",
    "admin_transaction_refused",
    "admin_card_payment_created",
    "admin_receipt_attached",
    # 2026-09-30 : la COPIE d'une pièce justificative de dépense, versée au
    # dossier lié (Mandat › Déboursés) — identifiants seulement, jamais un
    # nom de fichier.
    "admin_receipt_filed",
    "admin_invoice_payment_projected",
    "admin_reconciliation_completed",
    "admin_reconciliation_variance",
    "admin_reconciliation_abandoned",
    # 2026-11-10 — the bank (or card) statement a reconciliation rests on
    # (models/releve_conciliation): ids, size and type, never a file name.
    "admin_reconciliation_statement_attached",
    "admin_reconciliation_statement_removed",
    "admin_export",
]
AdminLedgerOutcome = Literal["success", "refused", "failure"]
# Invoice lifecycle (lot 0b, 2026-09-26). Before this family a status change
# and a void — the two operations that decide whether an invoice's hours can
# be billed again — left NO trace at all. IDs, statuses, counts and machine
# reasons only: never an invoice number, an amount, a client name.
# Lot 3a (2026-09-28) adds the creation and the draft correction — the two
# writes that decide what an invoice says before it leaves.
# 2026-11-11 (lot 2 of « Factures : retard, radiation, intérêts »): the
# daily lateness sweep's one counter line, emitted by its own helper,
# log_invoice_overdue_sweep — a run has no invoice of its own.
# 2026-11-12 (lot 3a): the two write-off doors' lines, emitted by their own
# typed helper, log_invoice_write_off, whose signature holds no amount and
# no free text — so none can ride along.
InvoiceEvent = Literal[
    "invoice_created",
    "invoice_status_changed",
    "invoice_voided",
    "invoice_draft_updated",
    "invoice_refused",
    "invoice_overdue_sweep",
    "invoice_written_off",
    "invoice_write_off_reversed",
    "invoice_interest_charged",
    "invoice_interest_reversed",
]
InvoiceOutcome = Literal["success", "refused"]
InvoiceWriteOffEvent = Literal["invoice_written_off", "invoice_write_off_reversed"]
InvoiceInterestEvent = Literal["invoice_interest_charged", "invoice_interest_reversed"]
InvoiceSweepOutcome = Literal["success", "failure"]
# Protocol steps and their linked-task cascade (lot 0b, 2026-09-26). A step
# status change rewrites a DAV-exposed task behind the caller's back; before
# this family neither the change nor a cascade that deliberately left the
# task alone (a cancelled task is never un-cancelled) left a trace. IDs,
# statuses and machine reasons only: never a step or task title.
ProtocolEvent = Literal[
    "step_status_set",
    "step_status_refused",
    "cascade_task_skipped",
    "protocol_created",
    "protocol_refused",
    "linked_tasks_created",
    "task_move_refused",
    "task_reopen_refused",
    "protocol_updated",
    "step_added",
    "step_updated",
    "step_refused",
    "linked_tasks_aligned",
]
ProtocolOutcome = Literal["success", "refused"]
# Portail client (spec L1). One vocabulary for BOTH processes: the portal
# service emits the portail_* client-facing events, the main service emits
# the task/reconciliation/courriel/réception ones — Cloud Logging separates
# them by resource.labels.module_id. IDs and counts only: a client's email,
# a file name, or a display label must NEVER appear (RedactionFilter only
# auto-scrubs emails/phones/postal — names and filenames pass through).
PortailEvent = Literal[
    "session_creee",
    "session_refusee",
    "televersement_ouvert",
    "televersement_rejete",
    "soumission_finalisee",
    "renvoi_demande",
    "tache_enfilee",
    "tache_enfilage_echec",
    "tache_recue",
    "reconciliation_execute",
    "reconciliation_reparation",
    "lot_abandonne",
    "courriel_envoye",
    "courriel_echec",
    "accuse_envoye",
    "manifeste_ecrit",
    "document_verse",
    "document_refuse",
    # Le blob de quarantaine ne correspond plus au manifeste au moment du
    # versement (taille ou empreinte SHA-512) — anomalie d'intégrité,
    # émise en ERROR (outcome="failure") à dessein.
    "versement_divergence",
    "lot_traite",
    "invitation_emise",
    "invitation_revoquee",
    # Formulaire d'ouverture (L3). Compteurs et identifiants seulement : ni
    # nom, ni adresse, ni nom de partie adverse — le filtre de rédaction ne
    # scrute PAS automatiquement les noms.
    "intake_etape",
    "intake_soumis",
    "intake_confirmation_envoyee",
    "intake_partie_creee",
    "intake_partie_mise_a_jour",
    "intake_adverse_cree",
    "intake_refuse",
    # Prise de rendez-vous sur le portail (Lot 2). Identifiants et codes
    # machine seulement — jamais le nom du demandeur, des parties adverses
    # ni le sujet.
    "demande_rdv_recue",
    "demande_rdv_ignoree",
    "rdv_creneau_retenu",
    "rdv_creneau_pris",
    "rdv_invite_confirme",
    "rdv_reporte",
    "rdv_annule_client",
]
PortailOutcome = Literal["success", "failure", "refused"]
# Bookings sync (spec L2). Same discipline as portail: IDs, opaque Graph
# identifiers and counts only — a client's email domain is acceptable (the
# RedactionFilter scrubs full addresses), a client's NAME is not.
BookingsEvent = Literal[
    "bookings_sync_execute",
    "bookings_sync_erreur_graph",
    # Un mot-clé sans entrée dans la carte des types retombe sur le défaut.
    # C'était un `logger.warning` NU, donc invisible au flux `pallas.bookings`
    # qu'un tableau de bord surveille — tolérable tant que la carte vivait
    # dans `config.py`, et PROBABLE depuis qu'elle s'édite dans l'application.
    "bookings_mot_cle_non_mappe",
    "reception_rdv_confirme",
    "reception_rdv_refuse",
    "reception_rdv_divergence_traitee",
    # Miroir Outlook (même boîte, mêmes passages cron, même discipline PII —
    # un sujet d'événement embarque le nom d'un client, JAMAIS journalisé).
    "miroir_outlook_execute",
    "miroir_outlook_erreur_graph",
    # Réunions Microsoft Teams (Lot 1) & disponibilités portail (Lot 2) :
    # identifiants opaques, drapeaux, codes HTTP et compteurs seulement —
    # jamais un sujet ou un nom.
    "teams_reunion_creee",
    "teams_reunion_modifiee",
    "teams_reunion_annulee",
    "teams_reunion_erreur_graph",
    "teams_connexion_verifiee",
    "disponibilites_synchronisees",
    "disponibilites_sync_echec",
    # Transcriptions & résumés Copilot post-réunion (Lot 3) : IDs, booléens
    # et compteurs uniquement — jamais de contenu ni nom client.
    "teams_transcription_preparee",
    "teams_transcription_aucune",
    "teams_transcription_erreur_graph",
    "teams_transcription_versee",
    "teams_transcription_ecartee",
]
BookingsOutcome = Literal["success", "failure", "refused"]
# Courrier intake. Counts, booleans, technical `cle` keys, dossier numbers and
# machine codes ONLY — never email subjects, addresses, sender/recipient names,
# filenames, folder names, or descriptions.
CourrierEvent = Literal[
    "courrier_connexion",
    "courrier_inventaire",
    "courrier_enregistrement",
    "courrier_classement",
]
CourrierOutcome = Literal["success", "failure", "refused"]
# One-way OneDrive mirror (Athena -> OneDrive, 2b). Entity IDs, action codes,
# HTTP status codes, and counts ONLY — never filenames, folder names, client
# names, or amounts.
MiroirOneDriveEvent = Literal[
    "miroir_onedrive_doc_sync",
    "miroir_onedrive_doc_delete",
    "miroir_onedrive_folder_sync",
    "miroir_onedrive_folder_delete",
    "miroir_onedrive_template_sync",
    "miroir_onedrive_template_delete",
    "miroir_onedrive_receipt_sync",
    "miroir_onedrive_statement_sync",
    "miroir_onedrive_sweep",
    "miroir_onedrive_dispatch_error",
    "miroir_onedrive_excluded_skipped",
]
MiroirOneDriveOutcome = Literal["success", "failure", "refused"]


def _emit(
    logger: logging.Logger,
    level: int,
    message: str,
    fields: dict[str, Any],
    *,
    exc_info: bool = False,
) -> None:
    logger.log(
        level,
        message,
        exc_info=exc_info,
        extra={"json_fields": fields},
    )


def log_auth_event(
    event: AuthEvent,
    outcome: Literal["success", "failure"],
    *,
    reason: Optional[str] = None,
    **extra: Any,
) -> None:
    """Emit an authentication / authorization event.

    Failures default to ``WARNING``, successes to ``INFO``.  The ``reason``
    kwarg is the place for a short machine-stable string ("token_invalid",
    "mfa_missing", "rate_limit_exceeded") — never a user email or token.
    """
    fields: dict[str, Any] = {"event": event, "outcome": outcome, **extra}
    if reason is not None:
        fields["reason"] = reason
    level = logging.WARNING if outcome == "failure" else logging.INFO
    _emit(_PALLAS_AUTH, level, event, fields)


def log_dossier_event(
    event: DossierEvent,
    dossier_id: str,
    *,
    level: int = logging.INFO,
    **extra: Any,
) -> None:
    """Emit a dossier lifecycle event — at INFO unless *level* says otherwise.

    *level* exists for ``dossier_dav_visibility_incomplete`` (ERROR): a drain
    that left resources on the phone is not routine, and the typed helper
    must be able to say so without a raw ``logger.error``.
    """
    fields: dict[str, Any] = {
        "event": event,
        "dossier_id": dossier_id,
        **extra,
    }
    _emit(_PALLAS_DOSSIER, level, event, fields)


def log_partie_event(
    event: PartieEvent,
    partie_id: str,
    **extra: Any,
) -> None:
    """Emit a contact event at INFO — ids and field names only.

    The redaction filter scrubs emails, phones and postal codes, but NOT a
    name or a note: never pass one here.
    """
    fields: dict[str, Any] = {
        "event": event,
        "partie_id": partie_id,
        **extra,
    }
    _emit(_PALLAS_PARTIE, logging.INFO, event, fields)


def log_hearing_series_event(
    event: HearingSeriesEvent,
    serie_id: str,
    **extra: Any,
) -> None:
    """Emit a recurring-series lifecycle event at INFO.

    IDs and COUNTS only — never the title. The redaction filter scrubs emails,
    phones, postal codes and court file numbers, but NOT names or free text,
    and a hearing title routinely carries a client's name.
    """
    fields: dict[str, Any] = {
        "event": event,
        "serie_id": serie_id,
        **extra,
    }
    _emit(_PALLAS_HEARING, logging.INFO, event, fields)


def log_dav_operation(
    operation: DavOperation,
    collection_type: DavCollectionType,
    *,
    dossier_id: Optional[str] = None,
    object_count: Optional[int] = None,
    duration_ms: Optional[float] = None,
    status_code: Optional[int] = None,
    ctag_bumped: Optional[bool] = None,
    **extra: Any,
) -> None:
    """Emit a DAV operation event at INFO.

    Only non-``None`` optional fields are included so that log-based
    metrics filtering on, e.g., ``ctag_bumped`` don't pick up
    structurally-empty records.
    """
    fields: dict[str, Any] = {
        "event": "dav_operation",
        "operation": operation,
        "collection_type": collection_type,
    }
    if dossier_id is not None:
        fields["dossier_id"] = dossier_id
    if object_count is not None:
        fields["object_count"] = object_count
    if duration_ms is not None:
        fields["duration_ms"] = duration_ms
    if status_code is not None:
        fields["status_code"] = status_code
    if ctag_bumped is not None:
        fields["ctag_bumped"] = ctag_bumped
    fields.update(extra)
    _emit(_PALLAS_DAV, logging.INFO, operation, fields)


def log_security_event(
    event: SecurityEvent,
    severity: SecuritySeverity,
    **extra: Any,
) -> None:
    """Emit a security event at ``severity`` (warning / error / critical)."""
    level_map = {
        "warning": logging.WARNING,
        "error": logging.ERROR,
        "critical": logging.CRITICAL,
    }
    fields: dict[str, Any] = {"event": event, **extra}
    _emit(_PALLAS_SECURITY, level_map[severity], event, fields)


def log_mcp_event(
    event: McpEvent,
    outcome: McpOutcome,
    *,
    client_id: Optional[str] = None,
    tool: Optional[str] = None,
    reason: Optional[str] = None,
    **extra: Any,
) -> None:
    """Emit an MCP connector event (OAuth, bearer auth, tool calls).

    Failures and refusals default to ``WARNING``, successes to ``INFO``.
    ``reason`` carries a short machine-stable string ("invalid_grant",
    "insufficient_scope", "invalid_token") — never a token, code, or
    verifier.
    Only non-``None`` optional fields are included so log-based metrics
    filtering on, e.g., ``tool`` don't pick up structurally-empty records.
    """
    fields: dict[str, Any] = {"event": event, "outcome": outcome, **extra}
    if client_id is not None:
        fields["client_id"] = client_id
    if tool is not None:
        fields["tool"] = tool
    if reason is not None:
        fields["reason"] = reason
    level = logging.INFO if outcome == "success" else logging.WARNING
    _emit(_PALLAS_MCP, level, event, fields)


def log_template_event(
    event: TemplateEvent,
    *,
    template_id: Optional[str] = None,
    dossier_id: Optional[str] = None,
    **extra: Any,
) -> None:
    """Emit a gabarit lifecycle / generation event (Phase H).

    ``generation_failed`` emits at WARNING (with a machine-stable
    ``reason`` in **extra), everything else at INFO. Never pass field
    VALUES (client PII) — placeholder names, counts and IDs only.
    """
    fields: dict[str, Any] = {"event": event, **extra}
    if template_id is not None:
        fields["template_id"] = template_id
    if dossier_id is not None:
        fields["dossier_id"] = dossier_id
    level = logging.WARNING if event == "generation_failed" else logging.INFO
    _emit(_PALLAS_TEMPLATES, level, event, fields)


def log_settings_event(
    event: SettingsEvent,
    *,
    fields_changed: Optional[list] = None,
    **extra: Any,
) -> None:
    """Emit a firm-profile / settings event.

    ``*_refused`` emits at WARNING, everything else at INFO. Pass
    ``fields_changed`` as a list of field NAMES
    (``models.settings.changed_field_names``) — never their values.
    """
    fields: dict[str, Any] = {"event": event, **extra}
    if fields_changed is not None:
        fields["fields_changed"] = list(fields_changed)
        fields["fields_changed_count"] = len(fields_changed)
    level = logging.WARNING if event.endswith("_refused") else logging.INFO
    _emit(_PALLAS_SETTINGS, level, event, fields)


def log_trust_event(
    event: TrustEvent,
    outcome: TrustOutcome = "success",
    *,
    transaction_id: Optional[str] = None,
    dossier_id: Optional[str] = None,
    account_id: Optional[str] = None,
    reconciliation_id: Optional[str] = None,
    reason: Optional[str] = None,
    **extra: Any,
) -> None:
    """Emit a trust-accounting (fidéicommis) event — logger ``pallas.trust``.

    ``success`` emits at INFO, everything else at WARNING. ``reason`` is a short
    machine-stable string ("insufficient_cleared_balance", "unbalanced",
    "account_not_found") — **never** an account-holder name, client string, or
    dollar amount. The ``RedactionFilter`` does NOT auto-scrub names or amounts
    (only emails/phones/postal/court-file), so keep them out of the fields.
    ``variance_cents`` passed in **extra is the single exception — a control
    failure with no client attached, useless without the number. Only
    non-``None`` optional fields are included so log-based metrics filtering on,
    e.g., ``account_id`` don't pick up structurally-empty records.
    """
    fields: dict[str, Any] = {"event": event, "outcome": outcome, **extra}
    if transaction_id is not None:
        fields["transaction_id"] = transaction_id
    if dossier_id is not None:
        fields["dossier_id"] = dossier_id
    if account_id is not None:
        fields["account_id"] = account_id
    if reconciliation_id is not None:
        fields["reconciliation_id"] = reconciliation_id
    if reason is not None:
        fields["reason"] = reason
    level = logging.INFO if outcome == "success" else logging.WARNING
    _emit(_PALLAS_TRUST, level, event, fields)


def log_admin_ledger_event(
    event: AdminLedgerEvent,
    outcome: AdminLedgerOutcome = "success",
    *,
    transaction_id: Optional[str] = None,
    account_id: Optional[str] = None,
    invoice_id: Optional[str] = None,
    reconciliation_id: Optional[str] = None,
    reason: Optional[str] = None,
    **extra: Any,
) -> None:
    """Emit an administration-ledger event — logger ``pallas.admin_ledger``.

    Mirrors :func:`log_trust_event`: ``success`` emits at INFO, everything
    else at WARNING. ``reason`` is a short machine-stable string — never a
    supplier name, a description, or a dollar amount (``variance_cents`` in
    **extra keeps the trust exception: a control failure is useless without
    the number). Only non-``None`` optional fields are included.
    """
    fields: dict[str, Any] = {"event": event, "outcome": outcome, **extra}
    if transaction_id is not None:
        fields["transaction_id"] = transaction_id
    if account_id is not None:
        fields["account_id"] = account_id
    if invoice_id is not None:
        fields["invoice_id"] = invoice_id
    if reconciliation_id is not None:
        fields["reconciliation_id"] = reconciliation_id
    if reason is not None:
        fields["reason"] = reason
    level = logging.INFO if outcome == "success" else logging.WARNING
    _emit(_PALLAS_ADMIN_LEDGER, level, event, fields)


def log_portail_event(
    event: PortailEvent,
    outcome: PortailOutcome = "success",
    *,
    invitation_id: Optional[str] = None,
    batch: Optional[str] = None,
    dossier_id: Optional[str] = None,
    document_id: Optional[str] = None,
    reason: Optional[str] = None,
    **extra: Any,
) -> None:
    """Emit a client-portal event — logger ``pallas.portail``.

    ``success`` emits at INFO, ``refused`` at WARNING, ``failure`` at ERROR
    (a ``failure`` means lost work is possible — enqueue failures and every
    reconciliation repair must be visible in error dashboards, spec L1 §8.4).
    ``reason`` is a short machine-stable string ("expired", "revoked",
    "extension_refused", "quota_files") — **never** a client's name, email,
    or a file name; the RedactionFilter does not auto-scrub those. Counters
    (``files_count``, ``lots_vus``, ``lots_repares``, ``retry_count``) travel
    in **extra. Only non-``None`` optional IDs are included.
    """
    fields: dict[str, Any] = {"event": event, "outcome": outcome, **extra}
    if invitation_id is not None:
        fields["invitation_id"] = invitation_id
    if batch is not None:
        fields["batch"] = batch
    if dossier_id is not None:
        fields["dossier_id"] = dossier_id
    if document_id is not None:
        fields["document_id"] = document_id
    if reason is not None:
        fields["reason"] = reason
    level = {
        "success": logging.INFO,
        "refused": logging.WARNING,
        "failure": logging.ERROR,
    }[outcome]
    _emit(_PALLAS_PORTAIL, level, event, fields)


def log_bookings_event(
    event: BookingsEvent,
    outcome: BookingsOutcome = "success",
    *,
    hearing_id: Optional[str] = None,
    reason: Optional[str] = None,
    **extra: Any,
) -> None:
    """Emit a Bookings-sync / rendez-vous event — logger ``pallas.bookings``.

    ``success`` emits at INFO, ``refused`` at WARNING, ``failure`` at ERROR (a
    Graph outage is a ``failure`` — the sync missed a cycle). Counters
    (``vus``, ``detectes``, ``crees``, ``modifies``, ``annules``,
    ``divergences``) travel in **extra. ``reason`` is a short machine-stable
    string ("graph_error", "not_configured") — **never** a client's name or a
    meeting subject; the RedactionFilter does not auto-scrub those. Only
    non-``None`` optional fields are included.
    """
    fields: dict[str, Any] = {"event": event, "outcome": outcome, **extra}
    if hearing_id is not None:
        fields["hearing_id"] = hearing_id
    if reason is not None:
        fields["reason"] = reason
    level = {
        "success": logging.INFO,
        "refused": logging.WARNING,
        "failure": logging.ERROR,
    }[outcome]
    _emit(_PALLAS_BOOKINGS, level, event, fields)


def log_invoice_event(
    event: InvoiceEvent,
    invoice_id: str,
    *,
    outcome: InvoiceOutcome = "success",
    reason: Optional[str] = None,
    **extra: Any,
) -> None:
    """Emit an invoice lifecycle event — logger ``pallas.invoice``.

    ``success`` emits at INFO, ``refused`` at WARNING. ``reason`` is a short
    machine-stable code (``paiement_inscrit``, ``stale_etag``…) — never the
    French refusal, which can quote an amount. The ``RedactionFilter`` does
    not scrub amounts or names, so neither belongs in the fields.
    """
    fields: dict[str, Any] = {
        "event": event,
        "outcome": outcome,
        "invoice_id": invoice_id,
        **extra,
    }
    if reason is not None:
        fields["reason"] = reason
    level = logging.INFO if outcome == "success" else logging.WARNING
    _emit(_PALLAS_INVOICE, level, event, fields)


def log_invoice_overdue_sweep(
    outcome: InvoiceSweepOutcome = "success",
    *,
    reason: Optional[str] = None,
    **counts: Any,
) -> None:
    """Emit the daily lateness sweep's ONE line — logger ``pallas.invoice``,
    event ``invoice_overdue_sweep`` (``routes/taches_factures``, 2026-11-11).

    ``success`` emits at INFO with the run's counts (``seen``, ``overdue``,
    ``marked``, ``refused``, ``errors``, ``remaining``) in **counts;
    ``failure`` at ERROR — the strict read of the sent invoices failed or was
    truncated, and nothing was written — with ``reason`` and the exception's
    class (``error_type``), never its text. Counts and machine codes only:
    never an invoice number, an amount or a client name. Each invoice the run
    marks leaves its own ``invoice_status_changed`` line (cause
    ``echeance``)."""
    fields: dict[str, Any] = {
        "event": "invoice_overdue_sweep",
        "outcome": outcome,
        **counts,
    }
    if reason is not None:
        fields["reason"] = reason
    level = logging.INFO if outcome == "success" else logging.ERROR
    _emit(_PALLAS_INVOICE, level, "invoice_overdue_sweep", fields)


def log_invoice_write_off(
    event: InvoiceWriteOffEvent,
    invoice_id: str,
    *,
    write_off_id: str,
    tax_claimed: bool,
    via: str,
    status: str,
    dossier_id: str = "",
    reverses_id: Optional[str] = None,
) -> None:
    """Emit a committed write-off door's ONE line — logger
    ``pallas.invoice``, at INFO (lot 3a, ``models/invoice``):
    ``invoice_written_off`` (« Radier le solde ») or
    ``invoice_write_off_reversed`` (« Annuler la radiation »).

    Ids, the tax flag, the writer's path (``web``, ``script``…) and the
    invoice's status after: ``write_off_id`` is the event the commit
    appended, ``reverses_id`` — on a reversal — the radiation it cancels.
    TYPED on purpose, with no ``**extra``: never an amount (written off, or
    its TPS/TVQ) and never the reason, a free text — the ``RedactionFilter``
    scrubs neither. A refusal is an ``invoice_refused`` line (``operation``
    ``write_off`` or ``write_off_reversal``)."""
    fields: dict[str, Any] = {
        "event": event,
        "outcome": "success",
        "invoice_id": invoice_id,
        "write_off_id": write_off_id,
        "tax_claimed": bool(tax_claimed),
        "via": via,
        "status": status,
    }
    if dossier_id:
        fields["dossier_id"] = dossier_id
    if reverses_id:
        fields["reverses_id"] = reverses_id
    _emit(_PALLAS_INVOICE, logging.INFO, event, fields)


def log_invoice_interest(
    event: InvoiceInterestEvent,
    invoice_id: str,
    *,
    interest_id: str,
    via: str,
    status: str,
    dossier_id: str = "",
    reverses_id: Optional[str] = None,
) -> None:
    """Emit a committed interest-notice door's ONE line — logger
    ``pallas.invoice``, at INFO (lot 4a, ``models/invoice``):
    ``invoice_interest_charged`` (« Facturer des intérêts ») or
    ``invoice_interest_reversed`` (« Annuler l'avis d'intérêts »).

    IDs, writer path, and invoice status only: NEVER amounts, rates, or
    free-text reasons (zero PII).
    """
    fields: dict[str, Any] = {
        "event": event,
        "outcome": "success",
        "invoice_id": invoice_id,
        "interest_id": interest_id,
        "via": via,
        "status": status,
    }
    if dossier_id:
        fields["dossier_id"] = dossier_id
    if reverses_id:
        fields["reverses_id"] = reverses_id
    _emit(_PALLAS_INVOICE, logging.INFO, event, fields)


def log_protocol_event(
    event: ProtocolEvent,
    protocol_id: str,
    *,
    outcome: ProtocolOutcome = "success",
    reason: Optional[str] = None,
    **extra: Any,
) -> None:
    """Emit a protocol-step event — logger ``pallas.protocol``.

    ``success`` emits at INFO, ``refused`` at WARNING. ``reason`` is a short
    machine-stable code (``tache_annulee``, ``etape_introuvable``…) — never
    the French message. IDs and statuses only: a step or task TITLE names
    the case, and the ``RedactionFilter`` does not scrub names or free text.
    """
    fields: dict[str, Any] = {
        "event": event,
        "outcome": outcome,
        "protocol_id": protocol_id,
        **extra,
    }
    if reason is not None:
        fields["reason"] = reason
    level = logging.INFO if outcome == "success" else logging.WARNING
    _emit(_PALLAS_PROTOCOL, level, event, fields)


def log_courrier_event(
    event: CourrierEvent,
    outcome: CourrierOutcome = "success",
    *,
    reason: Optional[str] = None,
    **counts: Any,
) -> None:
    """Emit a Courrier intake event — logger ``pallas.courrier``.

    ``success`` emits at INFO, ``refused`` at WARNING, ``failure`` at ERROR.
    Carries counts, booleans, status codes and machine reasons ONLY — never
    email subjects, email addresses, sender/recipient names, filenames, folder
    names, or time-entry descriptions (zero-PII invariant, Loi 25).
    """
    fields: dict[str, Any] = {"event": event, "outcome": outcome, **counts}
    if reason is not None:
        fields["reason"] = reason
    level = {
        "success": logging.INFO,
        "refused": logging.WARNING,
        "failure": logging.ERROR,
    }[outcome]
    _emit(_PALLAS_COURRIER, level, event, fields)


def log_onedrive_mirror_event(
    event: MiroirOneDriveEvent,
    outcome: MiroirOneDriveOutcome = "success",
    *,
    reason: Optional[str] = None,
    **counts: Any,
) -> None:
    """Emit a OneDrive mirror event — logger ``pallas.onedrive`` (zero PII)."""
    fields: dict[str, Any] = {"event": event, "outcome": outcome, **counts}
    if reason is not None:
        fields["reason"] = reason
    level = {
        "success": logging.INFO,
        "refused": logging.WARNING,
        "failure": logging.ERROR,
    }[outcome]
    _emit(_PALLAS_ONEDRIVE, level, event, fields)


def log_unexpected(
    message: str,
    *,
    exc_info: bool = True,
    **extra: Any,
) -> None:
    """Emit an unhandled-exception event at ERROR with traceback.

    Defaults to ``exc_info=True`` so it can be called bare from inside
    an ``except`` block.  This is what ``main.py``'s ``errorhandler(Exception)``
    invokes.

    The traceback is pre-rendered and PII-scrubbed by
    :class:`RedactionFilter` before emission (see the filter for the
    Cloud Error Reporting grouping trade-off).
    """
    fields: dict[str, Any] = {"event": "unexpected", **extra}
    _emit(
        _PALLAS_UNEXPECTED,
        logging.ERROR,
        message,
        fields,
        exc_info=exc_info,
    )


__all__: Iterable[str] = (
    "APP_LOG_NAME",
    "REDACT_COURT_FILE_NUMBERS",
    "SENSITIVE_KEYS",
    "ContextFilter",
    "RedactionFilter",
    "bind_context",
    "clear_context",
    "init_app",
    "log_admin_ledger_event",
    "log_auth_event",
    "log_bookings_event",
    "log_courrier_event",
    "log_dav_operation",
    "log_dossier_event",
    "log_hearing_series_event",
    "log_mcp_event",
    "log_onedrive_mirror_event",
    "log_portail_event",
    "log_protocol_event",
    "log_security_event",
    "log_settings_event",
    "log_template_event",
    "log_trust_event",
    "log_unexpected",
    "sanitize_log_value",
)
