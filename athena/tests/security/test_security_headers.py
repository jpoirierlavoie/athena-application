"""Unit tests for security.py response headers — CSP and Early Hints."""

import logging
import os
import re
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from flask import Flask, render_template_string

import security


def _make_app(**config) -> Flask:
    app = Flask(__name__)
    app.config["SECRET_KEY"] = "test-secret"
    app.config.update(config)
    security.init_security(app)

    @app.route("/")
    def index():
        return "<html><body>ok</body></html>"

    @app.route("/api")
    def api():
        return {"ok": True}

    @app.route("/auth/login")
    def login():
        return "<html><body>login</body></html>"

    @app.route("/offline")
    def offline():
        return "<html><body>hors ligne</body></html>"

    @app.route("/taches/test")
    def taches_test():
        return "<html><body>taches</body></html>"

    return app


def test_build_csp_shape():
    # Nonce-based script-src (Alpine 'unsafe-eval', no 'unsafe-inline'); style-src keeps 'unsafe-inline' (reCAPTCHA).
    csp = security.build_csp("TESTNONCE")
    script_src = csp.split("style-src", 1)[0]
    assert "script-src 'self' 'nonce-TESTNONCE' 'unsafe-eval'" in script_src
    assert "'unsafe-inline'" not in script_src
    assert "ajax.cloudflare.com" not in csp
    assert "cloudflareinsights" not in csp
    assert "style-src 'self' 'unsafe-inline'" in csp
    assert "object-src 'none'" in csp
    assert "firebaseio.com" not in csp
    assert csp.rstrip().endswith("report-uri /csp-report")
    assert "form-action 'self';" in csp
    assert "claude.ai" not in csp


def _form_action(csp: str) -> list[str]:
    """Extract form-action source list to avoid whole-header substring false positives."""
    for directive in csp.split(";"):
        parts = directive.split()
        if parts and parts[0] == "form-action":
            return parts[1:]
    return []


def test_consent_page_allows_the_oauth_callback_redirect():
    """OAuth consent POST redirects to Claude's callback, so form-action must allow it."""
    csp = security.build_csp("N", security._FORM_ACTION_OAUTH)
    assert "form-action 'self' https://claude.ai https://claude.com;" in csp
    assert "object-src 'none'" in csp
    assert csp.replace(security._FORM_ACTION_OAUTH, "'self'") == security.build_csp("N")


def test_form_action_is_widened_only_on_the_consent_path():
    app = _make_app(ENV="production")

    @app.route("/oauth/authorize")
    def consent():
        return "consent"

    client = app.test_client()
    consent_csp = client.get("/oauth/authorize").headers[
        "Content-Security-Policy"
    ]
    other_csp = client.get("/").headers["Content-Security-Policy"]
    assert _form_action(consent_csp) == [
        "'self'", "https://claude.ai", "https://claude.com",
    ]
    assert _form_action(other_csp) == ["'self'"]


def test_form_action_allows_loopback_outside_production():
    app = _make_app(ENV="development")

    @app.route("/oauth/authorize")
    def consent():
        return "consent"

    csp = app.test_client().get("/oauth/authorize").headers[
        "Content-Security-Policy"
    ]
    sources = _form_action(csp)
    assert "http://localhost:*" in sources
    assert "http://127.0.0.1:*" in sources


def test_form_action_covers_every_allowed_oauth_redirect_uri():
    """Pin CSP form-action against the OAuth redirect-URI allowlist."""
    import os
    from unittest import mock
    from urllib.parse import urlparse

    os.environ.setdefault("SECRET_KEY", "test-secret")
    os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
    os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
    os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")
    with mock.patch("google.cloud.firestore.Client"):
        from mcp import ALLOWED_REDIRECT_URIS

    sources = set(security._FORM_ACTION_OAUTH.split())
    for uri in ALLOWED_REDIRECT_URIS:
        parsed = urlparse(uri)
        assert f"{parsed.scheme}://{parsed.netloc}" in sources, uri


def test_csp_header_enforced_with_matching_nonce():
    app = _make_app()

    @app.route("/nonce-probe")
    def _probe():
        return render_template_string('<script nonce="{{ csp_nonce }}">1;</script>')

    resp = app.test_client().get("/nonce-probe")
    header = resp.headers["Content-Security-Policy"]
    assert "Content-Security-Policy-Report-Only" not in resp.headers
    # Header nonce must match inline <script> nonce.
    m = re.search(r"'nonce-([A-Za-z0-9_-]+)'", header)
    assert m, header
    nonce = m.group(1)
    assert f'nonce="{nonce}"'.encode() in resp.data
    assert header == security.build_csp(nonce)


def test_csp_nonce_is_per_request():
    app = _make_app()

    def _nonce():
        h = app.test_client().get("/").headers["Content-Security-Policy"]
        return re.search(r"'nonce-([A-Za-z0-9_-]+)'", h).group(1)

    assert _nonce() != _nonce()


def test_link_header_on_full_page_html():
    app = _make_app()
    resp = app.test_client().get("/")
    link = resp.headers.get("Link", "")
    assert "</static/vendor/app.62dae42f.css>; rel=preload; as=style" in link
    # Font preloads require crossorigin + type to prevent browser double-fetch.
    assert (
        'noto-sans-v42-latin-wght.woff2>; rel=preload; as=font;'
        ' type="font/woff2"; crossorigin' in link
    )
    assert (
        'material-symbols-outlined-v387-3a6b1e1d.woff2>; rel=preload; as=font;'
        ' type="font/woff2"; crossorigin' in link
    )
    assert "htmx-2.0.4.min.js>; rel=preload; as=script" in link
    assert "alpinejs-3.15.12.min.js>; rel=preload; as=script" in link
    assert "appcheck-boot" not in link
    assert "preconnect" not in link


def test_link_header_includes_appcheck_assets_when_configured():
    app = _make_app(RECAPTCHA_ENTERPRISE_SITE_KEY="test-site-key")
    resp = app.test_client().get("/")
    link = resp.headers.get("Link", "")
    assert "firebase-app-compat-10.12.2.js>; rel=preload; as=script" in link
    assert "firebase-app-check-compat-10.12.2.js>; rel=preload; as=script" in link
    assert "appcheck-boot.fee929af.js>; rel=preload; as=script" in link
    assert "<https://www.gstatic.com>; rel=preconnect" in link
    assert "<https://www.google.com>; rel=preconnect" in link


def test_login_page_gets_its_own_hint_set():
    app = _make_app()
    resp = app.test_client().get("/auth/login")
    link = resp.headers.get("Link", "")
    assert "firebase-auth-compat-10.12.2.js>; rel=preload; as=script" in link
    assert (
        'noto-sans-v42-latin-wght.woff2>; rel=preload; as=font;'
        ' type="font/woff2"; crossorigin' in link
    )
    assert (
        'material-symbols-outlined-v387-3a6b1e1d.woff2>; rel=preload; as=font;'
        ' type="font/woff2"; crossorigin' in link
    )
    assert "<https://www.gstatic.com>; rel=preconnect" in link
    assert "htmx" not in link
    assert "appcheck-boot" not in link


def test_no_link_header_for_offline_page():
    app = _make_app()
    resp = app.test_client().get("/offline")
    assert "Link" not in resp.headers


def test_no_link_header_for_htmx_partials():
    app = _make_app()
    resp = app.test_client().get("/", headers={"HX-Request": "true"})
    assert "Link" not in resp.headers


def test_no_link_header_for_non_html():
    app = _make_app()
    resp = app.test_client().get("/api")
    assert "Link" not in resp.headers


def test_no_link_header_for_404():
    app = _make_app()
    resp = app.test_client().get("/does-not-exist")
    assert resp.status_code == 404
    assert "Link" not in resp.headers


def test_baseline_security_headers_unchanged():
    app = _make_app()
    resp = app.test_client().get("/")
    assert resp.headers["Cache-Control"] == (
        "no-store, no-cache, must-revalidate, private"
    )
    assert resp.headers["X-Frame-Options"] == "DENY"
    assert resp.headers["X-Content-Type-Options"] == "nosniff"


# Size guard runs in before_request on path; 404 proves unrouted paths passed the cap.

_2MB = b"x" * (2 * 1024 * 1024)
_11MB = b"x" * (11 * 1024 * 1024)


def _post_size(path: str, body: bytes) -> int:
    app = _make_app()
    return app.test_client().post(path, data=body).status_code


def test_template_create_allows_up_to_10mb():
    assert _post_size("/gabarits/", _2MB) != 413


def test_template_create_rejects_over_10mb():
    assert _post_size("/gabarits/", _11MB) == 413


def test_template_update_allows_up_to_10mb():
    assert _post_size("/gabarits/abc-123", _2MB) != 413
    assert _post_size("/gabarits/abc-123", _11MB) == 413


def test_generation_post_stays_at_1mb():
    assert _post_size("/gabarits/generer", _2MB) == 413


def test_template_sub_routes_stay_at_1mb():
    assert _post_size("/gabarits/abc-123/delete", _2MB) == 413
    assert _post_size("/gabarits/abc-123/activer", _2MB) == 413
    assert _post_size("/gabarits/abc-123/versions/1/retablir", _2MB) == 413


def test_other_routes_still_capped_at_1mb():
    assert _post_size("/api", _2MB) == 413


_TOO_LARGE_FIELDS = {"event", "kind", "limit", "content_length", "endpoint"}


def _size_app() -> Flask:
    """Minimal app with CSRF disabled so POST body size limits are measured directly."""
    app = _make_app(WTF_CSRF_ENABLED=False)

    @app.route("/factures/<invoice_id>/envoyer", methods=["POST"])
    def envoyer_facture(invoice_id):
        return "ok"

    @app.route("/gabarits/<template_id>", methods=["POST"])
    def remplacer_gabarit(template_id):
        return "ok"

    return app


def _too_large_events(records) -> list:
    return [
        dict(r.json_fields)
        for r in records
        if r.name == "pallas.security"
        and getattr(r, "json_fields", {}).get("event") == "request_too_large"
    ]


@pytest.mark.parametrize("method, path, size, kind, limit, endpoint", [
    ("PUT", "/dav/addressbook/contact.vcf", security._DAV_MAX_BODY + 1,
     "dav", security._DAV_MAX_BODY, ""),
    ("PROPFIND", "/.well-known/carddav", security._DAV_MAX_BODY + 1,
     "dav", security._DAV_MAX_BODY, ""),
    ("POST", "/gabarits/tpl-123", security._TEMPLATE_UPLOAD_MAX + 1,
     "gabarit", security._TEMPLATE_UPLOAD_MAX, "remplacer_gabarit"),
    ("POST", "/factures/inv-123/envoyer", security._DEFAULT_MAX_BODY + 1,
     "defaut", security._DEFAULT_MAX_BODY, "envoyer_facture"),
    ("POST", "/nulle-part", security._DEFAULT_MAX_BODY + 1,
     "defaut", security._DEFAULT_MAX_BODY, ""),
])
def test_each_cap_refuses_with_ONE_request_too_large_line(
        caplog, method, path, size, kind, limit, endpoint):
    with caplog.at_level(logging.WARNING, logger="pallas.security"):
        resp = _size_app().test_client().open(
            path, method=method, data=b"x" * size)
    assert resp.status_code == 413
    events = _too_large_events(caplog.records)
    assert len(events) == 1, events
    assert events[0] == {
        "event": "request_too_large", "kind": kind, "limit": limit,
        "content_length": size, "endpoint": endpoint,
    }
    (record,) = [r for r in caplog.records if r.name == "pallas.security"]
    assert record.levelno == logging.WARNING


@pytest.mark.parametrize("method, path, size", [
    ("PUT", "/dav/addressbook/contact.vcf", security._DAV_MAX_BODY),
    ("POST", "/gabarits/tpl-123", security._TEMPLATE_UPLOAD_MAX),
    ("POST", "/factures/inv-123/envoyer", security._DEFAULT_MAX_BODY),
])
def test_a_body_AT_its_cap_passes_and_says_nothing(caplog, method, path, size):
    with caplog.at_level(logging.WARNING, logger="pallas.security"):
        resp = _size_app().test_client().open(
            path, method=method, data=b"x" * size)
    assert resp.status_code != 413
    assert _too_large_events(caplog.records) == []


def test_the_refusal_line_carries_no_host_path_query_header_or_body(caplog):
    corps = b"Tremblay " * (security._DEFAULT_MAX_BODY // 9 + 1)
    with caplog.at_level(logging.WARNING, logger="pallas.security"):
        resp = _size_app().test_client().post(
            "/factures/inv-tremblay-42/envoyer"
            "?client=Tremblay&courriel=jean@example.com",
            data=corps,
            headers={
                "Host": "athena.example.ca",
                "X-Forwarded-For": "203.0.113.9",
                "User-Agent": "sonde/1.0",
                "Cookie": "session=temoin-secret",
            },
        )
    assert resp.status_code == 413
    events = _too_large_events(caplog.records)
    assert len(events) == 1 and set(events[0]) == _TOO_LARGE_FIELDS, events
    assert events[0]["endpoint"] == "envoyer_facture"
    rendu = repr(events) + " ".join(r.getMessage() for r in caplog.records)
    for fuite in ("Tremblay", "tremblay", "jean@", "203.0.113.9",
                  "athena.example.ca", "sonde/1.0", "temoin-secret",
                  "/factures", "inv-"):
        assert fuite not in rendu, fuite


def test_origin_secret_blocks_without_header():
    app = _make_app(CF_ORIGIN_SECRET="s3cret")
    assert app.test_client().get("/").status_code == 403


def test_origin_secret_passes_with_header():
    app = _make_app(CF_ORIGIN_SECRET="s3cret")
    reponse = app.test_client().get("/", headers={"X-Origin-Auth": "s3cret"})
    assert reponse.status_code == 200


def test_origin_secret_bypassed_only_for_internal_dispatch_headers():
    # App Engine strips X-AppEngine-* externally; presence indicates internal task/cron dispatch.
    app = _make_app(CF_ORIGIN_SECRET="s3cret")
    web = app.test_client()
    assert web.get(
        "/taches/test", headers={"X-AppEngine-QueueName": "portail"}
    ).status_code == 200
    assert web.get(
        "/taches/test", headers={"X-Appengine-Cron": "true"}
    ).status_code == 200
    assert web.get("/taches/test").status_code == 403


def test_origin_secret_bypassed_for_appengine_warmup():
    """/_ah/* bypasses Cloudflare and carries no origin secret header."""
    app = _make_app(CF_ORIGIN_SECRET="s3cret")

    @app.route("/_ah/warmup")
    def warmup():
        return "", 200

    assert app.test_client().get("/_ah/warmup").status_code == 200


_ATHENA_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _read(*parts: str) -> str:
    with open(os.path.join(_ATHENA_DIR, *parts), encoding="utf-8") as fh:
        return fh.read()


def _yaml_handlers(text: str) -> list[dict]:
    """Minimal App Engine yaml handlers parser avoiding a PyYAML dependency."""
    handlers: list[dict] = []
    current: dict | None = None
    in_headers = False
    for raw in text.splitlines():
        if raw.startswith("  - url:"):
            current = {"url": raw.split(":", 1)[1].strip(), "headers": {}}
            handlers.append(current)
            in_headers = False
            continue
        if current is None or not raw.strip() or raw.lstrip().startswith("#"):
            continue
        if not raw.startswith("    "):
            current = None
            continue
        stripped = raw.strip()
        if stripped == "http_headers:":
            in_headers = True
            continue
        if ":" not in stripped:
            continue
        key, value = stripped.split(":", 1)
        value = value.strip().strip('"')
        if in_headers and raw.startswith("      "):
            current["headers"][key.strip()] = value
        else:
            in_headers = False
            current[key.strip()] = value
    return handlers


def _assert_parse_is_sane(handlers: list[dict], name: str) -> None:
    # Sanity floor preventing an empty yaml parse from passing silently.
    assert len(handlers) >= 3, f"{name}: parser found {len(handlers)} handlers"
    assert handlers[-1]["url"] == "/.*", f"{name}: last handler is not the catch-all"
    assert handlers[-1].get("script") == "auto", f"{name}: catch-all is not script:auto"


def _static_handlers(handlers: list[dict]) -> list[dict]:
    return [h for h in handlers if "static_files" in h or "static_dir" in h]


def _hsts_of(app_response_headers) -> str:
    return app_response_headers["Strict-Transport-Security"]


def test_hsts_is_the_same_string_in_all_ten_places():
    canonical = _hsts_of(_make_app().test_client().get("/").headers)

    copies: list[tuple[str, str]] = [("security.py (Flask)", canonical)]

    # Parse client.security as source to avoid importing portal config resolution.
    portail_src = _read("client", "security.py")
    found = re.findall(r'"(max-age=[^"]+)"', portail_src)
    assert found, "client/security.py: no HSTS literal found"
    copies += [("client/security.py", v) for v in found]

    for yaml_name in ("app.yaml", "portail.yaml"):
        handlers = _yaml_handlers(_read(yaml_name))
        _assert_parse_is_sane(handlers, yaml_name)
        for h in _static_handlers(handlers):
            value = h["headers"].get("Strict-Transport-Security")
            assert value, f"{yaml_name} {h['url']}: no Strict-Transport-Security"
            copies.append((f"{yaml_name} {h['url']}", value))

    assert len(copies) >= 10, f"expected at least 10 copies, found {len(copies)}"
    divergent = [(where, v) for where, v in copies if v != canonical]
    assert not divergent, f"HSTS diverges from {canonical!r}: {divergent}"


def test_hsts_value_still_satisfies_the_preload_requirements():
    """Enforce HSTS preload minimum max-age >= 31536000 and includeSubDomains."""
    value = _hsts_of(_make_app().test_client().get("/").headers)
    max_age = int(re.search(r"max-age=(\d+)", value).group(1))
    assert max_age >= 31536000, f"max-age={max_age} is below the one-year floor"
    assert "includeSubDomains" in value
    assert "preload" in value


def test_every_static_handler_carries_the_full_baseline():
    """Every static handler enforces HSTS and secure: always."""
    for yaml_name in ("app.yaml", "portail.yaml"):
        handlers = _yaml_handlers(_read(yaml_name))
        _assert_parse_is_sane(handlers, yaml_name)
        for h in _static_handlers(handlers):
            where = f"{yaml_name} {h['url']}"
            assert h.get("secure") == "always", f"{where}: missing `secure: always`"
            assert h["headers"].get("X-Content-Type-Options") == "nosniff", (
                f"{where}: missing nosniff"
            )
            assert h["headers"].get("Strict-Transport-Security"), (
                f"{where}: missing HSTS"
            )
        assert handlers[-1].get("secure") == "always", (
            f"{yaml_name}: the catch-all must still force HTTPS"
        )


def test_static_legal_pages_carry_strict_csp():
    by_url = {h["url"]: h for h in _yaml_handlers(_read("app.yaml"))}
    for url in ("/privacy", "/terms"):
        csp = by_url[url]["headers"].get("Content-Security-Policy", "")
        assert "default-src 'none'" in csp, f"{url}: missing default-src 'none'"
        assert "frame-ancestors 'none'" in csp, f"{url}: missing frame-ancestors 'none'"



def _guard_app(**config):
    _security = security

    app = Flask(__name__)
    app.config["SECRET_KEY"] = "test-secret"
    app.config["ENV"] = "production"
    app.config.setdefault("CF_ORIGIN_SECRET", "")
    app.config.setdefault("RECAPTCHA_ENTERPRISE_SITE_KEY", "")
    app.config.update(config)
    _security._WARNED_ONCE.clear()
    return app, _security


def _events(records):
    return [
        getattr(r, "json_fields", {}).get("event")
        for r in records
        if r.name == "pallas.security"
    ]


def test_the_origin_secret_guard_says_when_it_is_disabled(caplog):
    app, sec = _guard_app()
    with caplog.at_level(logging.WARNING, logger="pallas.security"):
        with app.test_request_context("/dossiers"):
            assert sec._enforce_origin_secret() is None
    assert "origin_secret_disabled" in _events(caplog.records)


def test_the_appcheck_guard_fires_on_a_NON_htmx_request(caplog):
    app, sec = _guard_app()
    with caplog.at_level(logging.WARNING, logger="pallas.security"):
        with app.test_request_context("/dossiers"):
            assert sec._verify_app_check() is None
    assert "appcheck_disabled" in _events(caplog.records)


def test_the_appcheck_guard_fires_even_on_an_exempt_path(caplog):
    app, sec = _guard_app()
    with caplog.at_level(logging.WARNING, logger="pallas.security"):
        with app.test_request_context("/auth/login"):
            assert sec._verify_app_check() is None
    assert "appcheck_disabled" in _events(caplog.records)


def test_both_guards_warn_only_once_per_process(caplog):
    app, sec = _guard_app()
    with caplog.at_level(logging.WARNING, logger="pallas.security"):
        with app.test_request_context("/dossiers"):
            for _ in range(5):
                sec._enforce_origin_secret()
                sec._verify_app_check()
    emitted = _events(caplog.records)
    assert emitted.count("origin_secret_disabled") == 1
    assert emitted.count("appcheck_disabled") == 1


def test_neither_guard_speaks_when_the_control_is_configured(caplog):
    app, sec = _guard_app(
        CF_ORIGIN_SECRET="s" * 43, RECAPTCHA_ENTERPRISE_SITE_KEY="k" * 40
    )
    with caplog.at_level(logging.WARNING, logger="pallas.security"):
        with app.test_request_context("/dossiers"):
            sec._verify_app_check()
    assert _events(caplog.records) == []


def test_neither_guard_speaks_outside_production(caplog):
    app, sec = _guard_app()
    app.config["ENV"] = "development"
    with caplog.at_level(logging.WARNING, logger="pallas.security"):
        with app.test_request_context("/dossiers"):
            sec._enforce_origin_secret()
            sec._verify_app_check()
    assert _events(caplog.records) == []


def test_the_origin_secret_guard_still_refuses_a_bad_header():
    from werkzeug.exceptions import Forbidden

    app, sec = _guard_app(CF_ORIGIN_SECRET="s" * 43)
    with app.test_request_context("/dossiers", headers={"X-Origin-Auth": "wrong"}):
        try:
            sec._enforce_origin_secret()
        except Forbidden:
            pass
        else:  # pragma: no cover
            raise AssertionError("a mismatched origin header must abort(403)")
    with app.test_request_context("/dossiers", headers={"X-Origin-Auth": "s" * 43}):
        assert sec._enforce_origin_secret() is None


def _fields(records, event):
    trouves = [
        getattr(r, "json_fields", {})
        for r in records
        if r.name == "pallas.security"
        and getattr(r, "json_fields", {}).get("event") == event
    ]
    assert len(trouves) == 1, f"{event}: {len(trouves)} enregistrements"
    return trouves[0]


def test_both_guards_carry_EXACTLY_event_and_reason(caplog):
    """Le jeu de champs reste limité à event et reason pour éviter toute fuite PII et explosion de cardinalité."""
    app, sec = _guard_app()
    with caplog.at_level(logging.WARNING, logger="pallas.security"):
        with app.test_request_context(
            "/dossiers?client=Tremblay",
            headers={"X-Forwarded-For": "203.0.113.9"},
        ):
            sec._enforce_origin_secret()
            sec._verify_app_check()

    origine = _fields(caplog.records, "origin_secret_disabled")
    appcheck = _fields(caplog.records, "appcheck_disabled")

    assert set(origine) == {"event", "reason"}, origine
    assert set(appcheck) == {"event", "reason"}, appcheck

    assert origine["reason"] == "cf_origin_secret_unset"
    assert appcheck["reason"] == "recaptcha_site_key_unset"

    for enregistrement in caplog.records:
        rendu = enregistrement.getMessage()
        assert "Tremblay" not in rendu
        assert "203.0.113.9" not in rendu


def test_origin_secret_runs_before_rate_limiter_and_csrf():
    app = _make_app(
        CF_ORIGIN_SECRET="edge-secret-token",
        RATELIMIT_ENABLED=True,
        WTF_CSRF_ENABLED=True,
    )

    @app.route("/limited-get")
    @security.limiter.limit("1 per minute")
    def limited_get():
        return {"ok": True}

    @app.route("/csrf-post", methods=["POST"])
    def csrf_post():
        return {"ok": True}

    client = app.test_client()

    for _ in range(5):
        r = client.get("/limited-get", headers={"CF-Connecting-IP": "198.51.100.77"})
        assert r.status_code == 403

    r_post = client.post("/csrf-post", headers={"CF-Connecting-IP": "198.51.100.77"})
    assert r_post.status_code == 403

    ok_resp = client.get(
        "/limited-get",
        headers={
            "CF-Connecting-IP": "198.51.100.77",
            "X-Origin-Auth": "edge-secret-token",
        },
    )
    assert ok_resp.status_code == 200

    throttled = client.get(
        "/limited-get",
        headers={
            "CF-Connecting-IP": "198.51.100.77",
            "X-Origin-Auth": "edge-secret-token",
        },
    )
    assert throttled.status_code == 429

    csrf_fail = client.post(
        "/csrf-post",
        headers={"X-Origin-Auth": "edge-secret-token"},
    )
    assert csrf_fail.status_code == 400


def test_csp_report_is_rate_limited():
    import textwrap
    from tests._real_app_probe import run_probe

    probe_env = {**os.environ}
    for name in ("ENV", "CF_ORIGIN_SECRET", "RECAPTCHA_ENTERPRISE_SITE_KEY"):
        probe_env.pop(name, None)
    probe_env.update({
        "SECRET_KEY": "test-secret",
        "FIREBASE_PROJECT_ID": "test-project",
        "FIREBASE_STORAGE_BUCKET": "test-bucket",
        "AUTHORIZED_USER_EMAIL": "test@example.com",
    })
    probe = textwrap.dedent("""
        import json
        import main
        import security

        main.app.config["CF_ORIGIN_SECRET"] = ""
        security.limiter.enabled = True
        client = main.app.test_client()
        statuses = [
            client.post(
                "/csp-report",
                json={"csp-report": {"blocked-uri": "inline"}},
                headers={"CF-Connecting-IP": "198.51.100.99"},
            ).status_code
            for _ in range(31)
        ]
        print("@@RATE@@" + json.dumps({"statuses": statuses}))
    """)
    statuses = run_probe(probe, "@@RATE@@", env=probe_env, timeout=30)["statuses"]
    assert statuses[:30] == [204] * 30
    assert statuses[30] == 429
