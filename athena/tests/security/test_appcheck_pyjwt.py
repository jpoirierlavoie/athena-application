"""App Check verifier tests against pinned pyjwt: RS256 verification, unknown-kid
cooldown, HS256 algorithm confusion rejection, and kid-free failure logs."""

import io
import json
import logging
import os
import pathlib
import sys
import time
import types

import pytest

_ATHENA = pathlib.Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(_ATHENA))

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")

import jwt  # noqa: E402
import jwt.jwks_client  # noqa: E402
from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402
from firebase_admin import app_check  # noqa: E402
from flask import Flask  # noqa: E402

PROJECT = "test-project"
ISSUER = "https://firebaseappcheck.googleapis.com/123456"
KID = "cle-1"
FORGED_KID = "kid-choisi-par-l-attaquant"


@pytest.fixture(scope="module")
def rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def jwks_server(rsa_key, monkeypatch):
    """Run pyjwt fetch_data with a mocked HTTP opener and return fetched URLs."""
    public_jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(rsa_key.public_key()))
    public_jwk.update({"kid": KID, "use": "sig", "alg": "RS256"})
    body = json.dumps({"keys": [public_jwk]}).encode("utf-8")
    fetched: list[str] = []

    def _serve(req, *args, **kwargs):
        fetched.append(req.full_url)
        return io.BytesIO(body)

    class _Opener:
        def open(self, req, *args, **kwargs):
            return _serve(req)

    # Patch both opener and urlopen transports to prevent outbound fetches across pyjwt versions.
    request_module = jwt.jwks_client.urllib.request
    monkeypatch.setattr(request_module, "build_opener", lambda *handlers: _Opener())
    monkeypatch.setattr(request_module, "urlopen", _serve)
    return fetched


@pytest.fixture
def service(jwks_server):
    # Fresh service per test so JWKS cache and cooldown state start clean.
    stand_in_app = types.SimpleNamespace(
        project_id=PROJECT,
        options={},
        credential=types.SimpleNamespace(get_credential=lambda: None),
    )
    return app_check._AppCheckService(stand_in_app)


def _claims() -> dict:
    now = int(time.time())
    return {
        "iss": ISSUER,
        "aud": ["projects/123456", f"projects/{PROJECT}"],
        "sub": "1:123456:web:abcdef",
        "iat": now,
        "exp": now + 300,
    }


def _rs256(rsa_key, kid: str = KID) -> str:
    return jwt.encode(
        _claims(), rsa_key, algorithm="RS256", headers={"kid": kid, "typ": "JWT"}
    )


def test_the_pin_carries_the_refetch_cooldown():
    major, minor = (int(x) for x in jwt.__version__.split(".")[:2])
    assert (major, minor) >= (2, 14), (
        "pyjwt < 2.14 re-fetches the JWKS for every unknown kid "
        "(CVE-2026-101917) — see requirements.in"
    )


def test_a_valid_rs256_token_verifies(service, rsa_key):
    claims = service.verify_token(_rs256(rsa_key))
    assert claims["app_id"] == "1:123456:web:abcdef"


def test_unknown_kids_no_longer_cost_one_fetch_each(service, rsa_key, jwks_server):
    service.verify_token(_rs256(rsa_key))
    assert len(jwks_server) == 1

    for i in range(20):
        with pytest.raises(Exception):
            service.verify_token(_rs256(rsa_key, kid=f"{FORGED_KID}-{i}"))
    assert len(jwks_server) <= 2, (
        f"{len(jwks_server)} JWKS fetches for 20 forged kids — the cooldown "
        "is gone"
    )

    before = len(jwks_server)
    service.verify_token(_rs256(rsa_key))
    assert len(jwks_server) == before


def test_an_hs256_token_signed_with_the_public_key_is_refused(service, rsa_key):
    public_pem = rsa_key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    # pyjwt refuses PEM as an HMAC secret; verify the verifier rejects the forged token too.
    import base64
    import hashlib
    import hmac

    def _b64(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    header = _b64(json.dumps({"alg": "HS256", "kid": KID, "typ": "JWT"}).encode())
    payload = _b64(json.dumps(_claims()).encode())
    signing_input = f"{header}.{payload}".encode("ascii")
    signature = _b64(hmac.new(public_pem, signing_input, hashlib.sha256).digest())
    forged = f"{header}.{payload}.{signature}"

    with pytest.raises(ValueError):
        service.verify_token(forged)


def test_a_wrong_audience_is_a_value_error_raised_from_the_pyjwt_class(
        service, rsa_key):
    """firebase-admin wraps pyjwt rejections in ValueError; cause_type names the wrapped class."""
    claims = {**_claims(), "aud": ["projects/autre-projet"]}
    token = jwt.encode(claims, rsa_key, algorithm="RS256",
                       headers={"kid": KID, "typ": "JWT"})
    with pytest.raises(ValueError) as excinfo:
        service.verify_token(token)
    assert isinstance(excinfo.value.__cause__, jwt.InvalidAudienceError)



def _raise_with_kid(token):
    raise jwt.PyJWKClientError(
        f'Unable to find a signing key that matches: "{FORGED_KID}"'
    )


def _raise_wrapped_audience(token):
    try:
        raise jwt.InvalidAudienceError(f"Audience doesn't match {FORGED_KID}")
    except jwt.InvalidAudienceError as inner:
        raise ValueError(f"The provided App Check token has incorrect "
                         f"\"aud\" (audience) claim: {FORGED_KID}") from inner


def _logged_text(caplog) -> str:
    parts = []
    for record in caplog.records:
        parts.append(record.getMessage())
        parts.append(repr(getattr(record, "json_fields", "")))
    return "\n".join(parts)


def test_the_main_service_never_logs_the_forged_kid(monkeypatch, caplog):
    import security

    monkeypatch.setattr(app_check, "verify_token", _raise_with_kid)
    app = Flask(__name__)
    app.config["RECAPTCHA_ENTERPRISE_SITE_KEY"] = "site-key"
    app.before_request(security._verify_app_check)

    @app.route("/partiel")
    def partiel():
        return "ok"

    with caplog.at_level(logging.WARNING):
        resp = app.test_client().get(
            "/partiel",
            headers={"HX-Request": "true", "X-Firebase-AppCheck": "jeton"},
        )
    assert resp.status_code == 401
    text = _logged_text(caplog)
    assert "appcheck_failure" in text
    assert "PyJWKClientError" in text
    assert FORGED_KID not in text


@pytest.mark.parametrize("which", ["main", "portal"])
def test_the_failure_line_names_the_wrapped_class_never_its_text(
        monkeypatch, caplog, which):
    monkeypatch.setattr(app_check, "verify_token", _raise_wrapped_audience)
    app = Flask(__name__)
    app.config["RECAPTCHA_ENTERPRISE_SITE_KEY"] = "site-key"
    if which == "main":
        import security

        app.before_request(security._verify_app_check)
        path, method, headers = "/partiel", "get", {"HX-Request": "true"}
    else:
        from client import security as portail_security

        app.before_request(portail_security.verify_app_check)
        path, method, headers = "/api/renvoi", "post", {}

    @app.route(path, methods=["GET", "POST"])
    def target():
        return "ok"

    with caplog.at_level(logging.WARNING):
        resp = getattr(app.test_client(), method)(
            path, headers={**headers, "X-Firebase-AppCheck": "jeton"})
    assert resp.status_code == 401
    (fields,) = [r.json_fields for r in caplog.records
                 if getattr(r, "json_fields", {}).get("event") == "appcheck_failure"]
    assert fields["error_type"] == "ValueError"
    assert fields["cause_type"] == "InvalidAudienceError"
    assert FORGED_KID not in _logged_text(caplog)


def test_the_portal_never_logs_the_forged_kid(monkeypatch, caplog):
    from client import security as portail_security

    monkeypatch.setattr(app_check, "verify_token", _raise_with_kid)
    app = Flask(__name__)
    app.config["RECAPTCHA_ENTERPRISE_SITE_KEY"] = "site-key"
    app.before_request(portail_security.verify_app_check)

    @app.route("/api/renvoi", methods=["POST"])
    def renvoi():
        return "ok"

    with caplog.at_level(logging.WARNING):
        resp = app.test_client().post(
            "/api/renvoi", headers={"X-Firebase-AppCheck": "jeton"}
        )
    assert resp.status_code == 401
    text = _logged_text(caplog)
    assert "appcheck_failure" in text
    assert "PyJWKClientError" in text
    assert FORGED_KID not in text
