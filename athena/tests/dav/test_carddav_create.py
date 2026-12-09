"""CardDAV contact creation invariants: client URL id/UID preservation, create-only race guard, and href round-trip."""

import os
import sys
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")

with mock.patch("google.cloud.firestore.Client"):
    import dav.carddav as carddav
    import dav.sync as dav_sync
    from models import partie as pm

from flask import Flask  # noqa: E402

from tests._fake_firestore import install  # noqa: E402

# Imported before fake-store installation so sys.modules sweep patches each module's db.
_ = (dav_sync,)

AUTH = {"Authorization": "Basic dGVzdEBleGFtcGxlLmNvbTpwdw=="}
RID = "5b2d8c1e-4f3a-4e7b-9c0d-1a2b3c4d5e6f"
HREF = f"/dav/addressbook/{RID}.vcf"


def _vcard(uid: str = "phone-vcard-uid-42", last: str = "Tremblay",
           first: str = "Jean") -> str:
    return "\r\n".join([
        "BEGIN:VCARD", "VERSION:4.0", f"UID:{uid}",
        f"FN:{first} {last}", f"N:{last};{first};;;",
        "EMAIL:jean@exemple.ca", "END:VCARD", "",
    ])


def _fake_modules() -> list:
    return [m for n, m in sorted(sys.modules.items())
            if (n.startswith("models.") or n == "dav.sync")
            and getattr(m, "db", None) is not None]


@pytest.fixture
def fake(monkeypatch):
    return install(monkeypatch, *_fake_modules())


@pytest.fixture
def client(fake, monkeypatch):
    monkeypatch.setattr("dav.dav_auth._check_credentials", lambda u, p: True)
    monkeypatch.setattr("dav.dav_auth._check_success_cache", lambda u, p: True)
    app = Flask(__name__)
    app.config["SECRET_KEY"] = "test-secret"
    app.register_blueprint(carddav.carddav_bp)
    return app.test_client()


def _put(client, href: str, body: str, **headers):
    return client.put(href, data=body.encode("utf-8"),
                      headers={**AUTH, "Content-Type": "text/vcard",
                               **headers})


def test_a_phone_created_contact_is_served_back_at_its_own_href(fake, client):
    resp = _put(client, HREF, _vcard())
    assert resp.status_code == 201

    got = client.get(HREF, headers=AUTH)
    assert got.status_code == 200
    body = got.get_data(as_text=True)
    assert "UID:phone-vcard-uid-42" in body
    assert "Tremblay" in body
    assert got.headers["ETag"] == resp.headers["ETag"]


def test_the_stored_contact_keeps_the_url_id_and_the_phone_uid(fake, client):
    _put(client, HREF, _vcard())
    stored = fake.peek(f"parties/{RID}")
    assert stored is not None, fake.peek_collection("parties")
    assert stored["id"] == RID
    assert stored["vcard_uid"] == "phone-vcard-uid-42"
    assert stored["dav_href"] == HREF
    assert list(fake.peek_collection("parties")) == [RID]


def test_a_second_put_on_the_new_href_updates_instead_of_duplicating(
    fake, client
):
    first = _put(client, HREF, _vcard())
    second = _put(client, HREF, _vcard(last="Tremblay-Roy"),
                  **{"If-Match": first.headers["ETag"]})
    assert second.status_code == 204
    assert list(fake.peek_collection("parties")) == [RID]
    assert fake.peek(f"parties/{RID}")["last_name"] == "Tremblay-Roy"


def test_a_create_racing_an_existing_contact_is_refused_never_overwritten(
    fake, client, monkeypatch
):
    """get_partie fails open, so create() enforces 412 against concurrent creation."""
    fake.seed(f"parties/{RID}", {**pm._default_doc(), "id": RID,
                                 "type": "individual",
                                 "contact_role": "client",
                                 "last_name": "Existant",
                                 "vcard_uid": "u0", "etag": "e0"})
    before = fake.peek(f"parties/{RID}")
    monkeypatch.setattr(carddav, "get_partie_strict", lambda i: None)
    resp = _put(client, HREF, _vcard())
    assert resp.status_code == 412
    assert fake.peek(f"parties/{RID}") == before


@pytest.mark.parametrize("bad", ["__reserved__", "x" * 129, "."])
def test_an_unusable_resource_name_is_refused_before_any_write(
    fake, client, bad
):
    resp = _put(client, f"/dav/addressbook/{bad}.vcf", _vcard())
    assert resp.status_code == 400
    assert fake.peek_collection("parties") == {}


def test_create_partie_without_a_dav_id_never_honours_a_caller_id(fake):
    """Only CardDAV's explicit dav_id keyword selects document id; payload id/vcard_uid is ignored."""
    fake.seed("parties/victim", {**pm._default_doc(), "id": "victim",
                                 "type": "individual",
                                 "contact_role": "client",
                                 "last_name": "Ne pas écraser", "etag": "v0"})
    doc, errors = pm.create_partie({
        "id": "victim", "vcard_uid": "forged", "type": "individual",
        "contact_role": "client", "last_name": "Autre",
    })
    assert errors == []
    assert doc["id"] != "victim" and doc["vcard_uid"] != "forged"
    assert fake.peek("parties/victim")["last_name"] == "Ne pas écraser"


def test_an_unusable_phone_uid_is_replaced_not_stored_altered(fake, client):
    """Unusable phone UID is replaced verbatim rather than stored sanitized (which would duplicate)."""
    resp = _put(client, HREF, _vcard(uid="<b>uid</b>"))
    assert resp.status_code == 201
    stored = fake.peek(f"parties/{RID}")
    assert stored["id"] == RID
    assert stored["vcard_uid"] != "<b>uid</b>" and stored["vcard_uid"]


def test_one_rule_for_every_dav_created_id():
    """Tasks and contacts validate client-chosen DAV ids through one shared rule."""
    from models import dav_ids
    from models import task as task_model

    assert task_model.valid_resource_id is dav_ids.valid_resource_id
    assert task_model.DAV_ID_TAKEN == dav_ids.DAV_ID_TAKEN
    assert pm.dav_ids is dav_ids
    assert carddav.valid_resource_id is dav_ids.valid_resource_id


# ── Valid URI path segment round-trip ───────────────────────────────────
# DAV emits unencoded hrefs while Flask decodes URLs, so only valid raw path segments are accepted.

_NEEDS_ENCODING = ["a%20b", "a%25b", "a%3Fb", "a%23b", "caf%C3%A9",
                   "a%22b", "a%3Cb%3E", "a%5Bb%5D", "a%5Cb", "a%7Bb%7D"]


@pytest.mark.parametrize("quoted", _NEEDS_ENCODING)
def test_a_name_that_needs_percent_encoding_is_refused_before_any_write(
    fake, client, quoted
):
    resp = _put(client, f"/dav/addressbook/{quoted}.vcf", _vcard())
    assert resp.status_code == 400
    assert fake.peek_collection("parties") == {}


@pytest.mark.parametrize("name, ok", [
    (RID, True),
    ("abc@example.com", True),
    ("urn:uuid:5b2d8c1e", True),
    ("A-z_0.9~!$&'()*+,;=", True),
    ("x" * 128, True),
    ("a b", False),
    ("a%b", False),
    ("a?b", False),
    ("a#b", False),
    ("café", False),
    ('a"b', False),
    ("a<b>", False),
    ("a" + chr(92) + "b", False),
    ("a|b", False),
])
def test_the_resource_id_rule_is_the_uri_path_segment_set(name, ok):
    from models import dav_ids

    assert dav_ids.valid_resource_id(name) is ok


def test_an_accepted_name_is_listed_back_exactly_as_the_client_put_it(
    fake, client
):
    name = "abc@example.com"
    assert _put(client, f"/dav/addressbook/{name}.vcf", _vcard()).status_code == 201
    report = (
        b'<?xml version="1.0" encoding="utf-8"?>'
        b'<d:sync-collection xmlns:d="DAV:"><d:sync-token/>'
        b"<d:prop><d:getetag/></d:prop></d:sync-collection>"
    )
    resp = client.open("/dav/addressbook/", method="REPORT", data=report,
                       headers={**AUTH, "Depth": "1"})
    assert resp.status_code == 207
    assert f">/dav/addressbook/{name}.vcf</".encode() in resp.data


def test_the_href_parsers_strip_only_the_trailing_extension():
    """Href parsers strip trailing .vcf only so valid ids containing '.vcf' still resolve."""
    import dav.dossier_collections as dc

    assert carddav._extract_id_from_href(
        "/dav/addressbook/a.vcf.b.vcf") == "a.vcf.b"
    assert dc._extract_resource_id(
        "/dav/dossier-d1/a.ics.b.ics") == "a.ics.b"
    assert carddav._extract_id_from_href(f"/dav/addressbook/{RID}.vcf") == RID
