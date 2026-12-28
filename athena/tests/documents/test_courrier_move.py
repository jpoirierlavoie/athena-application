"""Tests for Outlook classification, categories, and move_courriels."""

from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone
from urllib.parse import quote
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")

with mock.patch("google.cloud.firestore.Client"):
    from config import Config
    import mcp.handlers as handlers
    import mcp.tools as tools
    from mcp.write_support import ToolArgumentError
    from models import courrier as courrier_model
    from services import courrier as courrier_service
    from utils import graph_courrier

from tests._fake_firestore import install  # noqa: E402


def _fake_modules() -> list:
    return [
        m
        for n, m in sorted(sys.modules.items())
        if (n.startswith("models.") or n in ("dav.sync", "mcp.write_support"))
        and getattr(m, "db", None) is not None
    ]


class _FakeResponse:
    def __init__(self, status_code: int, payload=None, *, headers=None):
        self.status_code = status_code
        self._payload = payload
        self.headers = dict(headers or {})
        self.closed = False

    def json(self):
        if self._payload is None:
            raise ValueError("empty json")
        return self._payload

    def close(self):
        self.closed = True


class _FakeGraphMail:
    """In-memory Outlook mailFolders + messages + masterCategories harness."""

    def __init__(self, *, master_categories_403: bool = False) -> None:
        self.inbox_id = "fld-inbox"
        self.sent_id = "fld-sent"
        self.deleted_id = "fld-deleted"
        self.archive_id = "fld-archive"
        self.dossiers_id = "fld-dossiers"
        self.statut_ids = {
            "Actifs": "fld-actifs",
            "Suspendu": "fld-suspendu",
            "Services-conseils": "fld-sc",
        }
        # {folder_id: {"id", "displayName", "parent_id"}}
        self.folders: dict[str, dict] = {
            self.inbox_id: {"id": self.inbox_id, "displayName": "Inbox", "parent_id": None},
            self.sent_id: {"id": self.sent_id, "displayName": "Sent Items", "parent_id": None},
            self.deleted_id: {"id": self.deleted_id, "displayName": "Deleted Items", "parent_id": None},
            self.archive_id: {"id": self.archive_id, "displayName": "Archive", "parent_id": None},
            self.dossiers_id: {"id": self.dossiers_id, "displayName": "Dossiers", "parent_id": self.archive_id},
            "fld-actifs": {"id": "fld-actifs", "displayName": "Actifs", "parent_id": self.dossiers_id},
            "fld-suspendu": {"id": "fld-suspendu", "displayName": "Suspendu", "parent_id": self.dossiers_id},
            "fld-sc": {"id": "fld-sc", "displayName": "Services-conseils", "parent_id": self.dossiers_id},
        }
        self.messages: dict[str, dict] = {}
        self.master_categories: list[dict[str, str]] = []
        self.master_categories_403 = master_categories_403
        self.write_calls: list[tuple[str, str, dict]] = []
        self.mutate_id_on_move = False
        self._seq = 1

    def add_dossier_folder(self, statut: str, nom: str, *, fid: str | None = None) -> str:
        parent_id = self.statut_ids[statut]
        node_id = fid or f"fld-dos-{self._seq}"
        self._seq += 1
        self.folders[node_id] = {
            "id": node_id,
            "displayName": nom,
            "parent_id": parent_id,
        }
        return node_id

    def add_child_folder(self, parent_id: str, nom: str, *, fid: str | None = None) -> str:
        node_id = fid or f"fld-sub-{self._seq}"
        self._seq += 1
        self.folders[node_id] = {
            "id": node_id,
            "displayName": nom,
            "parent_id": parent_id,
        }
        return node_id

    def add_message(
        self,
        *,
        msg_id: str,
        internet_message_id: str,
        parent_folder_id: str | None = None,
        categories: list[str] | None = None,
        is_read: bool = False,
        subject: str = "Objet confidentiel client",
    ) -> str:
        self.messages[msg_id] = {
            "id": msg_id,
            "internetMessageId": internet_message_id,
            "parentFolderId": parent_folder_id or self.inbox_id,
            "categories": list(categories or []),
            "isRead": is_read,
            "subject": subject,
        }
        return courrier_model.compute_cle(internet_message_id)


@pytest.fixture
def env(monkeypatch):
    graph_courrier._reset_token_cache_for_tests()
    fake = install(monkeypatch, *_fake_modules())
    monkeypatch.setattr(Config, "COURRIER_ACTIF", True)
    monkeypatch.setattr(Config, "COURRIER_GRAPH_CLIENT_ID", "courrier-cid")
    monkeypatch.setattr(Config, "COURRIER_GRAPH_CLIENT_SECRET", "courrier-secret")
    monkeypatch.setattr(Config, "GRAPH_TENANT_ID", "tenant-id")
    monkeypatch.setattr(Config, "COURRIER_UPN", "avocat@cabinet.example")
    monkeypatch.setattr(Config, "COURRIER_ONEDRIVE_ROOT", "Dossiers")

    gm = _FakeGraphMail()
    encoded_upn = quote(Config.COURRIER_UPN, safe="")
    prefix = f"https://graph.microsoft.com/v1.0/users/{encoded_upn}"

    def _children_of(parent_id: str) -> list[dict]:
        return [
            {
                "id": f["id"],
                "displayName": f["displayName"],
                "childFolderCount": sum(
                    1 for c in gm.folders.values() if c["parent_id"] == f["id"]
                ),
            }
            for f in gm.folders.values()
            if f["parent_id"] == parent_id
        ]

    def fake_post(url, *, headers=None, params=None, data=None, json=None, timeout=30):
        del headers, params, timeout
        if url.startswith("https://login.microsoftonline.com/"):
            return _FakeResponse(
                200, {"access_token": "tok", "expires_in": 3600}
            )
        assert url.startswith(prefix), url
        rel = url[len(prefix) :]
        if rel == "/outlook/masterCategories":
            gm.write_calls.append(("POST", rel, dict(json or {})))
            if gm.master_categories_403:
                return _FakeResponse(403)
            name = str((json or {}).get("displayName") or "").strip()
            for existing in gm.master_categories:
                if existing["displayName"].strip().casefold() == name.casefold():
                    return _FakeResponse(409)
            created = {"id": f"cat-{len(gm.master_categories)+1}", **(json or {})}
            gm.master_categories.append(created)
            return _FakeResponse(201, created)

        if rel.startswith("/mailFolders/") and rel.endswith("/childFolders"):
            parent_id = rel.split("/")[2]
            gm.write_calls.append(("POST", rel, dict(json or {})))
            nom = str((json or {}).get("displayName") or "").strip()
            for child in gm.folders.values():
                if (
                    child["parent_id"] == parent_id
                    and child["displayName"].strip().casefold() == nom.casefold()
                ):
                    return _FakeResponse(409)
            fid = gm.add_dossier_folder(
                next(k for k, v in gm.statut_ids.items() if v == parent_id),
                nom,
            )
            return _FakeResponse(201, {"id": fid, "displayName": nom})

        if rel.startswith("/messages/") and rel.endswith("/move"):
            msg_id = rel.split("/")[2]
            gm.write_calls.append(("POST", rel, dict(json or {})))
            msg = gm.messages.get(msg_id)
            if msg is None:
                return _FakeResponse(404)
            dest = str((json or {}).get("destinationId") or "")
            msg["parentFolderId"] = dest
            returned_id = f"{msg_id}-mutated" if gm.mutate_id_on_move else msg_id
            return _FakeResponse(201, {**msg, "id": returned_id})

        raise AssertionError(f"Unexpected POST {url}")

    def fake_get(url, *, headers=None, params=None, timeout=30, stream=False):
        del params, timeout, stream
        assert headers and 'IdType="' in headers.get("Prefer", "") or "/outlook/masterCategories" in url
        assert url.startswith(prefix), url
        rel = url[len(prefix) :]
        if rel == "/mailFolders/Inbox":
            return _FakeResponse(
                200, {"id": gm.inbox_id, "displayName": "Boîte de réception"}
            )
        if rel == "/mailFolders/SentItems":
            return _FakeResponse(
                200, {"id": gm.sent_id, "displayName": "Éléments envoyés"}
            )
        if rel == "/mailFolders":
            return _FakeResponse(
                200,
                {
                    "value": [
                        {"id": f["id"], "displayName": f["displayName"]}
                        for f in gm.folders.values()
                        if f["parent_id"] is None
                    ]
                },
            )
        if rel.startswith("/mailFolders/") and rel.endswith("/childFolders"):
            parent_id = rel.split("/")[2]
            return _FakeResponse(200, {"value": _children_of(parent_id)})
        if rel == "/outlook/masterCategories":
            if gm.master_categories_403:
                return _FakeResponse(403)
            return _FakeResponse(200, {"value": list(gm.master_categories)})
        if rel.startswith("/messages/"):
            msg_id = rel.split("/")[2]
            msg = gm.messages.get(msg_id)
            if msg is None:
                return _FakeResponse(404)
            return _FakeResponse(200, dict(msg))
        raise AssertionError(f"Unexpected GET {url}")

    def fake_patch(url, *, headers=None, params=None, data=None, json=None, timeout=30):
        del params, data, timeout
        assert headers and 'IdType="ImmutableId"' in headers.get("Prefer", "")
        assert url.startswith(prefix), url
        rel = url[len(prefix) :]
        if rel.startswith("/messages/"):
            msg_id = rel.split("/")[2]
            body = dict(json or {})
            assert set(body.keys()) == {"categories"}
            gm.write_calls.append(("PATCH", rel, body))
            msg = gm.messages.get(msg_id)
            if msg is None:
                return _FakeResponse(404)
            msg["categories"] = list(body["categories"])
            return _FakeResponse(200, dict(msg))
        raise AssertionError(f"Unexpected PATCH {url}")

    monkeypatch.setattr(graph_courrier._session, "post", fake_post)
    monkeypatch.setattr(graph_courrier._session, "get", fake_get)
    monkeypatch.setattr(graph_courrier._session, "patch", fake_patch)

    yield fake, gm
    graph_courrier._reset_token_cache_for_tests()


def _seed_enregistre(fake, cle: str, msg_id: str, numero: str = "2026-001") -> None:
    fake.seed(
        f"courrier_messages/{cle}",
        {
            "cle": cle,
            "graph_id": msg_id,
            "etat": courrier_model.ETAT_ENREGISTRE,
            "dossier_id": "a0000000-0000-4000-8000-000000000001",
            "dossier_numero": numero,
            "fichiers": [],
            "legacy_ref": "",
            "time_entry_id": "",
            "outlook_folder_id": "",
            "saved_at": datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc),
            "moved_at": None,
            "expire_at": None,
        },
    )


# ── Low-level Graph helper tests ────────────────────────────────────────


def test_graph_move_and_category_helpers(env):
    _fake, gm = env
    encoded = quote(Config.COURRIER_UPN, safe="")
    cle = gm.add_message(
        msg_id="imm-1",
        internet_message_id="<h1@cabinet.example>",
        is_read=False,
    )
    assert cle

    assert graph_courrier.courrier_lire_courriel("missing", encoded_upn=encoded) is None
    loaded = graph_courrier.courrier_lire_courriel("imm-1", encoded_upn=encoded)
    assert loaded is not None and loaded["isRead"] is False

    assert graph_courrier.courrier_assurer_categories_maitres(encoded_upn=encoded) is True
    names = {c["displayName"] for c in gm.master_categories}
    assert names == {graph_courrier.CATEGORIE_CLASSE, graph_courrier.CATEGORIE_A_CLASSER}

    prior_writes = len(gm.write_calls)
    assert graph_courrier.courrier_assurer_categories_maitres(encoded_upn=encoded) is True
    assert len(gm.write_calls) == prior_writes

    folder, created = graph_courrier.courrier_creer_dossier_outlook(
        gm.statut_ids["Actifs"], "2026-001 - Client A", encoded_upn=encoded
    )
    assert created is True
    folder_again, created_again = graph_courrier.courrier_creer_dossier_outlook(
        gm.statut_ids["Actifs"], "2026-001 - Client A", encoded_upn=encoded
    )
    assert created_again is False and folder_again["id"] == folder["id"]


def test_graph_master_categories_403_degrades_gracefully(env):
    _fake, gm = env
    gm.master_categories_403 = True
    encoded = quote(Config.COURRIER_UPN, safe="")
    assert graph_courrier.courrier_assurer_categories_maitres(encoded_upn=encoded) is False


def test_graph_lire_courriel_raises_on_500_without_pii(env, monkeypatch):
    encoded = quote(Config.COURRIER_UPN, safe="")
    monkeypatch.setattr(
        graph_courrier._session,
        "get",
        lambda url, **kw: _FakeResponse(500),
    )
    with pytest.raises(graph_courrier.CourrierGraphError) as exc_info:
        graph_courrier.courrier_lire_courriel("imm-1", encoded_upn=encoded)
    assert exc_info.value.status_code == 500
    assert "HTTP 500" in str(exc_info.value)


# ── Switch, registry & integrity refusals ───────────────────────────────


def test_move_courriels_refused_when_switch_off(env, monkeypatch):
    fake, gm = env
    cle = gm.add_message(msg_id="imm-off", internet_message_id="<off@cabinet.example>")
    _seed_enregistre(fake, cle, "imm-off")
    monkeypatch.setattr(Config, "COURRIER_ACTIF", False)

    with pytest.raises(PermissionError):
        courrier_service.deplacer_courriels(
            [{"cle": cle, "id": "imm-off", "action": "laisser"}]
        )
    with pytest.raises(ToolArgumentError, match="COURRIER_ACTIF=false"):
        handlers.move_courriels({
            "messages": [{"cle": cle, "id": "imm-off", "action": "laisser"}],
            "idempotency_key": "k-off",
        })
    assert gm.write_calls == []


@pytest.mark.parametrize("seed_mode", ["absent", "inventorie", "expired"])
def test_classer_refused_without_enregistre_in_registry(env, seed_mode):
    fake, gm = env
    gm.add_dossier_folder("Actifs", "2026-001 - Client Test")
    cle = gm.add_message(msg_id="imm-unreg", internet_message_id="<unreg@cabinet.example>")

    if seed_mode == "inventorie":
        courrier_model.record_inventorie(cle, "imm-unreg")
    elif seed_mode == "expired":
        fake.seed(
            f"courrier_messages/{cle}",
            {
                "cle": cle,
                "graph_id": "imm-unreg",
                "etat": courrier_model.ETAT_INVENTORIE,
                "expire_at": datetime.now(timezone.utc) - timedelta(days=1),
            },
        )

    res = courrier_service.deplacer_courriels(
        [{"cle": cle, "id": "imm-unreg", "action": "classer", "dossier": "2026-001"}]
    )
    assert res["classes"] == 0 and res["echecs"] == 1
    assert "Enregistrement non constaté" in res["messages"][0]["erreur"]
    assert gm.write_calls == []


def test_classer_refused_when_dossier_numero_mismatches_registry(env):
    fake, gm = env
    gm.add_dossier_folder("Actifs", "2026-002 - Autre Dossier")
    cle = gm.add_message(msg_id="imm-dos-mis", internet_message_id="<mis@cabinet.example>")
    _seed_enregistre(fake, cle, "imm-dos-mis", numero="2026-001")

    res = courrier_service.deplacer_courriels(
        [{"cle": cle, "id": "imm-dos-mis", "action": "classer", "dossier": "2026-002"}]
    )
    assert res["echecs"] == 1 and res["classes"] == 0
    assert "déplacement refusé" in res["messages"][0]["erreur"]
    assert gm.write_calls == []


def test_cle_mismatch_refused_without_writes(env):
    fake, gm = env
    gm.add_dossier_folder("Actifs", "2026-001 - Dossier A")
    gm.add_message(msg_id="imm-real", internet_message_id="<real@cabinet.example>")
    wrong_cle = courrier_model.compute_cle("<other@cabinet.example>")
    _seed_enregistre(fake, wrong_cle, "imm-real", numero="2026-001")

    res = courrier_service.deplacer_courriels(
        [{"cle": wrong_cle, "id": "imm-real", "action": "classer", "dossier": "2026-001"}]
    )
    assert res["echecs"] == 1 and res["classes"] == 0
    assert "correspond pas" in res["messages"][0]["erreur"]
    assert gm.write_calls == []


def test_404_message_returns_introuvable_without_incident(env):
    fake, gm = env
    gm.add_dossier_folder("Actifs", "2026-001 - Dossier A")
    cle = courrier_model.compute_cle("<deleted-manually@cabinet.example>")
    _seed_enregistre(fake, cle, "imm-missing")

    res = courrier_service.deplacer_courriels(
        [{"cle": cle, "id": "imm-missing", "action": "classer", "dossier": "2026-001"}]
    )
    assert res["introuvables"] == 1
    assert res["echecs"] == 0 and res["classes"] == 0
    item = res["messages"][0]
    assert item["statut"] == "introuvable" and item["erreur"] is None
    assert gm.write_calls == []
    assert fake.peek(f"courrier_messages/{cle}")["etat"] == courrier_model.ETAT_ENREGISTRE


# ── Classer & créer dossier Outlook & laisser ───────────────────────────


def test_classer_with_existing_outlook_id_preserves_categories_and_unread(env):
    fake, gm = env
    target_fid = gm.add_dossier_folder("Suspendu", "2026-001 - Client Suspendu", fid="fld-2026-001")
    cle = gm.add_message(
        msg_id="imm-stay-unread",
        internet_message_id="<unread@cabinet.example>",
        categories=["Important", graph_courrier.CATEGORIE_A_CLASSER],
        is_read=False,
    )
    _seed_enregistre(fake, cle, "imm-stay-unread", numero="2026-001")

    res = handlers.move_courriels({
        "messages": [
            {
                "cle": cle,
                "id": "imm-stay-unread",
                "action": "classer",
                "dossier": "2026-001",
                "outlook_id": target_fid,
            }
        ],
        "idempotency_key": "move-ok-1",
    })
    assert res["classes"] == 1 and res["echecs"] == 0
    row = res["messages"][0]
    assert row["statut"] == "ok"
    assert row["statut_outlook_cible"] == "Suspendu"
    assert row["outlook_folder_id"] == target_fid
    assert row["dossier_outlook_cree"] is False
    assert row["id_immuable_verifie"] is True

    stored_msg = gm.messages["imm-stay-unread"]
    assert stored_msg["parentFolderId"] == target_fid
    assert stored_msg["isRead"] is False
    assert stored_msg["categories"] == ["Important", graph_courrier.CATEGORIE_CLASSE]

    reg = fake.peek(f"courrier_messages/{cle}")
    assert reg["etat"] == courrier_model.ETAT_CLASSE
    assert reg["outlook_folder_id"] == target_fid
    assert reg["expire_at"] is None
    assert reg["moved_at"] is not None
    assert reg["updated_via"] == "mcp"


def test_classer_creates_new_outlook_folder_once_and_reuses_in_batch(env):
    fake, gm = env
    cle1 = gm.add_message(msg_id="imm-new-1", internet_message_id="<new1@cabinet.example>")
    cle2 = gm.add_message(msg_id="imm-new-2", internet_message_id="<new2@cabinet.example>")
    _seed_enregistre(fake, cle1, "imm-new-1", numero="2026-015")
    _seed_enregistre(fake, cle2, "imm-new-2", numero="2026-015")

    res = courrier_service.deplacer_courriels([
        {
            "cle": cle1,
            "id": "imm-new-1",
            "action": "classer",
            "dossier": "2026-015",
            "outlook_creer": {"statut": "Services-conseils", "nom": "2026-015 - Avis Client"},
        },
        {
            "cle": cle2,
            "id": "imm-new-2",
            "action": "classer",
            "dossier": "2026-015",
            "outlook_creer": {"statut": "Services-conseils", "nom": "2026-015 - Avis Client"},
        },
    ])
    assert res["classes"] == 2 and res["echecs"] == 0
    assert res["messages"][0]["dossier_outlook_cree"] is True
    assert res["messages"][1]["dossier_outlook_cree"] is False
    created_fid = res["messages"][0]["outlook_folder_id"]
    assert res["messages"][1]["outlook_folder_id"] == created_fid
    assert gm.folders[created_fid]["parent_id"] == gm.statut_ids["Services-conseils"]


def test_classer_rejects_folder_outside_archive_or_wrong_dossier(env):
    fake, gm = env
    other_fid = gm.add_dossier_folder("Actifs", "2026-999 - Autre", fid="fld-999")
    cle = gm.add_message(msg_id="imm-bound", internet_message_id="<bound@cabinet.example>")
    _seed_enregistre(fake, cle, "imm-bound", numero="2026-001")

    bad_root = courrier_service.deplacer_courriels([
        {
            "cle": cle,
            "id": "imm-bound",
            "action": "classer",
            "dossier": "2026-001",
            "outlook_id": gm.deleted_id,
        }
    ])
    assert bad_root["echecs"] == 1
    assert "Archive > Dossiers" in bad_root["messages"][0]["erreur"]

    bad_prefix = courrier_service.deplacer_courriels([
        {
            "cle": cle,
            "id": "imm-bound",
            "action": "classer",
            "dossier": "2026-001",
            "outlook_id": other_fid,
        }
    ])
    assert bad_prefix["echecs"] == 1
    assert "2026-001" in bad_prefix["messages"][0]["erreur"]


def test_classer_refuses_if_graph_changes_id_after_move(env):
    fake, gm = env
    gm.mutate_id_on_move = True
    gm.add_dossier_folder("Actifs", "2026-001 - Dossier")
    cle = gm.add_message(msg_id="imm-mut", internet_message_id="<mut@cabinet.example>")
    _seed_enregistre(fake, cle, "imm-mut", numero="2026-001")

    res = courrier_service.deplacer_courriels(
        [{"cle": cle, "id": "imm-mut", "action": "classer", "dossier": "2026-001"}]
    )
    assert res["echecs"] == 1 and res["classes"] == 0
    assert "ImmutableId" in res["messages"][0]["erreur"]
    assert fake.peek(f"courrier_messages/{cle}")["etat"] == courrier_model.ETAT_ENREGISTRE


def test_laisser_tags_and_records_inventorie_without_downgrading_enregistre(env):
    fake, gm = env
    cle_fresh = gm.add_message(
        msg_id="imm-l1",
        internet_message_id="<l1@cabinet.example>",
        categories=[graph_courrier.CATEGORIE_CLASSE, "Suivi"],
        is_read=False,
    )
    cle_saved = gm.add_message(
        msg_id="imm-l2",
        internet_message_id="<l2@cabinet.example>",
        is_read=True,
    )
    _seed_enregistre(fake, cle_saved, "imm-l2")

    res = handlers.move_courriels({
        "messages": [
            {"cle": cle_fresh, "id": "imm-l1", "action": "laisser"},
            {"cle": cle_saved, "id": "imm-l2", "action": "laisser"},
        ],
        "idempotency_key": "move-laisser-1",
    })
    assert res["laisses"] == 2 and res["echecs"] == 0
    assert gm.messages["imm-l1"]["categories"] == ["Suivi", graph_courrier.CATEGORIE_A_CLASSER]
    assert gm.messages["imm-l1"]["isRead"] is False
    assert gm.messages["imm-l2"]["categories"] == [graph_courrier.CATEGORIE_A_CLASSER]

    reg_fresh = fake.peek(f"courrier_messages/{cle_fresh}")
    assert reg_fresh["etat"] == courrier_model.ETAT_INVENTORIE
    assert reg_fresh["expire_at"] is not None
    reg_saved = fake.peek(f"courrier_messages/{cle_saved}")
    assert reg_saved["etat"] == courrier_model.ETAT_ENREGISTRE
    assert reg_saved["expire_at"] is None

def test_laisser_refused_if_already_classe_and_rejects_dossier_args(env):
    fake, gm = env
    cle_cls = gm.add_message(msg_id="imm-cls", internet_message_id="<cls@cabinet.example>")
    _seed_enregistre(fake, cle_cls, "imm-cls")
    courrier_model.record_classe(cle_cls, "imm-cls", outlook_folder_id="fld-2026-001")

    res = courrier_service.deplacer_courriels([
        {"cle": cle_cls, "id": "imm-cls", "action": "laisser"},
        {"cle": cle_cls, "id": "imm-cls", "action": "laisser", "dossier": "2026-001"},
    ])
    assert res["echecs"] == 2
    assert "déjà classé" in res["messages"][0]["erreur"]
    assert "n'accepte ni `dossier`" in res["messages"][1]["erreur"]


def test_master_categories_403_adds_warning_and_proceeds(env):
    fake, gm = env
    gm.master_categories_403 = True
    gm.add_dossier_folder("Actifs", "2026-001 - Dossier")
    cle = gm.add_message(msg_id="imm-403", internet_message_id="<cat403@cabinet.example>")
    _seed_enregistre(fake, cle, "imm-403", numero="2026-001")

    res = courrier_service.deplacer_courriels(
        [{"cle": cle, "id": "imm-403", "action": "classer", "dossier": "2026-001"}]
    )
    assert res["classes"] == 1 and res["echecs"] == 0
    assert len(res["avertissements"]) == 1
    assert "MailboxSettings.ReadWrite" in res["avertissements"][0]
    assert graph_courrier.CATEGORIE_CLASSE in gm.messages["imm-403"]["categories"]


def test_move_courriels_supports_sent_items_and_rejects_essai(env):
    assert "essai" not in tools.TOOLS["move_courriels"]["input_schema"]["properties"]
    errs = tools.validate_args(
        tools.TOOLS["move_courriels"]["input_schema"],
        {
            "messages": [{"cle": "0" * 16, "id": "m1", "action": "laisser"}],
            "essai": True,
            "idempotency_key": "move-no-dry",
        },
    )
    assert errs and any("essai" in e for e in errs)

    fake, gm = env
    target_fid = gm.add_dossier_folder("Actifs", "2026-001 - Client Actif", fid="fld-2026-001")
    cle_move = gm.add_message(
        msg_id="imm-sent-cls",
        internet_message_id="<sent-cls@cabinet.example>",
        parent_folder_id=gm.sent_id,
    )
    cle_hold = gm.add_message(
        msg_id="imm-sent-hold",
        internet_message_id="<sent-hold@cabinet.example>",
        parent_folder_id=gm.sent_id,
    )
    _seed_enregistre(fake, cle_move, "imm-sent-cls", numero="2026-001")

    res = handlers.move_courriels({
        "messages": [
            {"cle": cle_move, "id": "imm-sent-cls", "action": "classer", "dossier": "2026-001"},
            {"cle": cle_hold, "id": "imm-sent-hold", "action": "laisser"},
        ],
        "idempotency_key": "move-sent-1",
    })
    assert res["classes"] == 1 and res["laisses"] == 1 and res["echecs"] == 0
    assert gm.messages["imm-sent-cls"]["parentFolderId"] == target_fid
    assert gm.messages["imm-sent-cls"]["categories"] == [graph_courrier.CATEGORIE_CLASSE]
    assert gm.messages["imm-sent-hold"]["parentFolderId"] == gm.sent_id
    assert gm.messages["imm-sent-hold"]["categories"] == [graph_courrier.CATEGORIE_A_CLASSER]


def test_budget_deferral_and_no_replay_on_partial_and_zero_pii(env):
    fake, gm = env
    gm.add_dossier_folder("Actifs", "2026-001 - Secret Client")
    cle1 = gm.add_message(
        msg_id="imm-b1",
        internet_message_id="<b1@cabinet.example>",
        subject="CONFIDENTIEL OBJET CLIENT",
    )
    cle2 = gm.add_message(
        msg_id="imm-b2",
        internet_message_id="<b2@cabinet.example>",
        subject="AUTRE OBJET CONFIDENTIEL",
    )
    _seed_enregistre(fake, cle1, "imm-b1", numero="2026-001")
    _seed_enregistre(fake, cle2, "imm-b2", numero="2026-001")

    ticks = iter([0.0, 30.0])
    deferred_res = courrier_service.deplacer_courriels(
        [
            {"cle": cle1, "id": "imm-b1", "action": "classer", "dossier": "2026-001"},
            {"cle": cle2, "id": "imm-b2", "action": "classer", "dossier": "2026-001"},
        ],
        clock=lambda: next(ticks),
        budget_secondes=25.0,
    )
    assert deferred_res["classes"] == 1 and deferred_res["differes"] == 1
    assert deferred_res["messages"][0]["statut"] == "ok"
    assert deferred_res["messages"][1]["statut"] == "differe"

    live = handlers.move_courriels({
        "messages": [
            {"cle": cle2, "id": "imm-b2", "action": "classer", "dossier": "2026-001"}
        ],
        "idempotency_key": "move-replay-key",
    })
    assert live["classes"] == 1 and live["idempotent_replay"] is False
    writes_after = len(gm.write_calls)

    replay = handlers.move_courriels({
        "messages": [
            {"cle": cle2, "id": "imm-b2", "action": "classer", "dossier": "2026-001"}
        ],
        "idempotency_key": "move-replay-key",
    })
    assert replay["idempotent_replay"] is True
    assert len(gm.write_calls) == writes_after

    dumped = repr(live) + repr(fake.peek_collection("mcp_idempotency"))
    for forbidden in ("CONFIDENTIEL", "Secret Client", "avocat@cabinet.example"):
        assert forbidden not in dumped


def test_manually_moved_or_soft_deleted_message_returns_introuvable_without_writes(env):
    fake, gm = env
    cle_deleted = gm.add_message(
        msg_id="imm-soft-del",
        internet_message_id="<softdel@cabinet.example>",
        parent_folder_id=gm.deleted_id,
    )
    _seed_enregistre(fake, cle_deleted, "imm-soft-del", numero="2026-001")

    res_classer = courrier_service.deplacer_courriels([
        {
            "cle": cle_deleted,
            "id": "imm-soft-del",
            "action": "classer",
            "dossier": "2026-001",
            "outlook_creer": {"statut": "Actifs", "nom": "2026-001 - Client Test"},
        }
    ])
    assert res_classer["introuvables"] == 1 and res_classer["echecs"] == 0
    assert res_classer["messages"][0]["statut"] == "introuvable"
    assert res_classer["messages"][0]["erreur"] is None
    assert gm.write_calls == []
    assert fake.peek(f"courrier_messages/{cle_deleted}")["etat"] == courrier_model.ETAT_ENREGISTRE

    cle_moved = gm.add_message(
        msg_id="imm-moved-hand",
        internet_message_id="<movedhand@cabinet.example>",
        parent_folder_id=gm.archive_id,
    )
    res_laisser = courrier_service.deplacer_courriels([
        {"cle": cle_moved, "id": "imm-moved-hand", "action": "laisser"}
    ])
    assert res_laisser["introuvables"] == 1 and res_laisser["echecs"] == 0
    assert res_laisser["messages"][0]["statut"] == "introuvable"
    assert gm.write_calls == []

    target_fid = gm.add_dossier_folder("Actifs", "2026-002 - Idempotent", fid="fld-2026-002")
    cle_done = gm.add_message(
        msg_id="imm-done-idem",
        internet_message_id="<doneidem@cabinet.example>",
        parent_folder_id=target_fid,
        categories=[graph_courrier.CATEGORIE_CLASSE],
    )
    _seed_enregistre(fake, cle_done, "imm-done-idem", numero="2026-002")
    courrier_model.record_classe(cle_done, "imm-done-idem", outlook_folder_id=target_fid)

    res_idem = courrier_service.deplacer_courriels([
        {"cle": cle_done, "id": "imm-done-idem", "action": "classer", "dossier": "2026-002"}
    ])
    assert res_idem["classes"] == 1 and res_idem["echecs"] == 0
    assert res_idem["messages"][0]["statut"] == "ok"


def test_tool_descriptor_and_schema_wiring():
    assert "move_courriels" in tools.WRITE_TOOLS
    assert "move_courriels" in tools.EDIT_TOOLS
    assert tools.idempotency_policy("move_courriels") == tools.IDEMPOTENCY_REQUIRED


def test_number_only_outlook_dossier_names_supported(env):
    fake, gm = env

    assert (
        tools.validate_args(
            tools.TOOLS["move_courriels"]["input_schema"],
            {
                "idempotency_key": "k-outlook-num-ok",
                "messages": [
                    {
                        "cle": "0" * 16,
                        "id": "imm-1",
                        "action": "classer",
                        "dossier": "2026-016",
                        "outlook_creer": {"statut": "Actifs", "nom": "2026-016"},
                    }
                ],
            },
        )
        == []
    )
    errs_short = tools.validate_args(
        tools.TOOLS["move_courriels"]["input_schema"],
        {
            "idempotency_key": "k-outlook-num-bad",
            "messages": [
                {
                    "cle": "0" * 16,
                    "id": "imm-1",
                    "action": "classer",
                    "dossier": "2026-016",
                    "outlook_creer": {"statut": "Actifs", "nom": "2026-01"},
                }
            ],
        },
    )
    assert errs_short

    assert courrier_service._clean_dossier_outlook_name("2026-016", "2026-016") == "2026-016"
    assert (
        courrier_service._clean_dossier_outlook_name("2026-016 - Client", "2026-016")
        == "2026-016 - Client"
    )
    for bad in ("2026-017", "2026-0160", "2026-016/sub"):
        assert courrier_service._clean_dossier_outlook_name(bad, "2026-016") is None
    assert courrier_service._clean_dossier_outlook_name("2026-016", "") is None

    fid_10 = gm.add_dossier_folder("Actifs", "2026-010", fid="fld-2026-010")
    cle_10 = gm.add_message(msg_id="imm-num-10", internet_message_id="<out10@cabinet.example>")
    _seed_enregistre(fake, cle_10, "imm-num-10", numero="2026-010")

    res_existing = handlers.move_courriels({
        "idempotency_key": "move-num-10",
        "messages": [
            {"cle": cle_10, "id": "imm-num-10", "action": "classer", "dossier": "2026-010"}
        ],
    })
    assert res_existing["classes"] == 1 and res_existing["echecs"] == 0
    assert res_existing["messages"][0]["outlook_folder_id"] == fid_10
    assert res_existing["messages"][0]["dossier_outlook_cree"] is False
    assert gm.messages["imm-num-10"]["parentFolderId"] == fid_10

    cle_16 = gm.add_message(msg_id="imm-num-16", internet_message_id="<out16@cabinet.example>")
    _seed_enregistre(fake, cle_16, "imm-num-16", numero="2026-016")

    res_create = handlers.move_courriels({
        "idempotency_key": "move-num-16",
        "messages": [
            {
                "cle": cle_16,
                "id": "imm-num-16",
                "action": "classer",
                "dossier": "2026-016",
                "outlook_creer": {"statut": "Actifs", "nom": "2026-016"},
            }
        ],
    })
    assert res_create["classes"] == 1 and res_create["echecs"] == 0
    created_fid = res_create["messages"][0]["outlook_folder_id"]
    assert res_create["messages"][0]["dossier_outlook_cree"] is True
    assert gm.folders[created_fid]["displayName"] == "2026-016"
    assert gm.messages["imm-num-16"]["parentFolderId"] == created_fid


def test_classer_in_place_for_manually_filed_and_nested_subfolder_skips_graph_move(env):
    fake, gm = env
    fid_dos = gm.add_dossier_folder("Actifs", "2026-001 - Client Actif", fid="fld-2026-001")
    fid_nested = gm.add_child_folder(fid_dos, "Correspondance adverse", fid="fld-2026-001-sub")

    cle_direct = gm.add_message(
        msg_id="imm-manual-dir",
        internet_message_id="<manual-dir@cabinet.example>",
        parent_folder_id=fid_dos,
        categories=[graph_courrier.CATEGORIE_A_CLASSER, "Urgent"],
        is_read=False,
    )
    cle_nested = gm.add_message(
        msg_id="imm-manual-nested",
        internet_message_id="<manual-nested@cabinet.example>",
        parent_folder_id=fid_nested,
        categories=[],
        is_read=True,
    )
    _seed_enregistre(fake, cle_direct, "imm-manual-dir", numero="2026-001")
    _seed_enregistre(fake, cle_nested, "imm-manual-nested", numero="2026-001")

    res = handlers.move_courriels({
        "idempotency_key": "move-inplace-1",
        "messages": [
            {
                "cle": cle_direct,
                "id": "imm-manual-dir",
                "action": "classer",
                "dossier": "2026-001",
            },
            {
                "cle": cle_nested,
                "id": "imm-manual-nested",
                "action": "classer",
                "dossier": "2026-001",
            },
        ],
    })
    assert res["classes"] == 2 and res["echecs"] == 0 and res["introuvables"] == 0

    assert not any(
        m == "POST" and p.endswith("/move") for m, p, _ in gm.write_calls
    )
    assert gm.messages["imm-manual-dir"]["parentFolderId"] == fid_dos
    assert gm.messages["imm-manual-dir"]["isRead"] is False
    assert gm.messages["imm-manual-dir"]["categories"] == [
        "Urgent",
        graph_courrier.CATEGORIE_CLASSE,
    ]
    assert gm.messages["imm-manual-nested"]["parentFolderId"] == fid_nested
    assert gm.messages["imm-manual-nested"]["isRead"] is True
    assert gm.messages["imm-manual-nested"]["categories"] == [
        graph_courrier.CATEGORIE_CLASSE
    ]

    assert res["messages"][0]["outlook_folder_id"] == fid_dos
    assert res["messages"][1]["outlook_folder_id"] == fid_nested

    reg_dir = fake.peek(f"courrier_messages/{cle_direct}")
    reg_nested = fake.peek(f"courrier_messages/{cle_nested}")
    assert reg_dir["etat"] == courrier_model.ETAT_CLASSE
    assert reg_dir["outlook_folder_id"] == fid_dos
    assert reg_nested["etat"] == courrier_model.ETAT_CLASSE
    assert reg_nested["outlook_folder_id"] == fid_nested


def test_laisser_in_place_inside_archive_dossiers_keeps_deleted_and_archive_root_introuvable(env):
    fake, gm = env
    fid_dos = gm.add_dossier_folder("Actifs", "2026-001 - Client A", fid="fld-2026-001")
    cle_mismatch = gm.add_message(
        msg_id="imm-mismatch-filed",
        internet_message_id="<mismatch@cabinet.example>",
        parent_folder_id=fid_dos,
        categories=[],
        is_read=False,
    )
    cle_deleted = gm.add_message(
        msg_id="imm-del-laisser",
        internet_message_id="<del-laisser@cabinet.example>",
        parent_folder_id=gm.deleted_id,
    )
    cle_arch_root = gm.add_message(
        msg_id="imm-arch-laisser",
        internet_message_id="<arch-laisser@cabinet.example>",
        parent_folder_id=gm.archive_id,
    )

    res = handlers.move_courriels({
        "idempotency_key": "move-laisser-inplace-1",
        "messages": [
            {"cle": cle_mismatch, "id": "imm-mismatch-filed", "action": "laisser"},
            {"cle": cle_deleted, "id": "imm-del-laisser", "action": "laisser"},
            {"cle": cle_arch_root, "id": "imm-arch-laisser", "action": "laisser"},
        ],
    })
    assert res["laisses"] == 1 and res["introuvables"] == 2 and res["echecs"] == 0
    assert res["messages"][0]["statut"] == "ok"
    assert res["messages"][1]["statut"] == "introuvable"
    assert res["messages"][2]["statut"] == "introuvable"
    assert gm.messages["imm-mismatch-filed"]["parentFolderId"] == fid_dos
    assert gm.messages["imm-mismatch-filed"]["isRead"] is False
    assert gm.messages["imm-mismatch-filed"]["categories"] == [
        graph_courrier.CATEGORIE_A_CLASSER
    ]
    assert fake.peek(f"courrier_messages/{cle_mismatch}")["etat"] == courrier_model.ETAT_INVENTORIE
    assert fake.peek(f"courrier_messages/{cle_deleted}") is None
    assert fake.peek(f"courrier_messages/{cle_arch_root}") is None


def test_e2e_classes_save_and_move_in_place_then_skipped_by_nouveaux(monkeypatch):
    from datetime import date

    from models import document as document_model
    from tests._fake_gcs import FakeBucket
    from utils import deadlines, storage_identity
    from utils.quickxorhash import quickxorhash_b64

    graph_courrier._reset_token_cache_for_tests()
    fake_db = install(monkeypatch, *_fake_modules())
    bucket = FakeBucket()
    monkeypatch.setattr(courrier_model.storage, "bucket", lambda: bucket)
    monkeypatch.setattr(document_model.storage, "bucket", lambda: bucket)
    monkeypatch.setattr(storage_identity, "owner_uid", lambda: "u1")
    monkeypatch.setattr(deadlines, "today_mtl", lambda: date(2026, 12, 2))
    monkeypatch.setattr(Config, "COURRIER_ACTIF", True)
    monkeypatch.setattr(Config, "COURRIER_GRAPH_CLIENT_ID", "cid")
    monkeypatch.setattr(Config, "COURRIER_GRAPH_CLIENT_SECRET", "sec")
    monkeypatch.setattr(Config, "GRAPH_TENANT_ID", "tid")
    monkeypatch.setattr(Config, "COURRIER_UPN", "avocat@cabinet.example")
    monkeypatch.setattr(Config, "COURRIER_ONEDRIVE_ROOT", "Dossiers")

    did = "a0000000-0000-4000-8000-000000000010"
    fake_db.seed(
        f"dossiers/{did}",
        {
            "id": did,
            "file_number": "2026-001",
            "title": "Dossier Manuel",
            "status": "actif",
            "clients": [],
            "opposing_parties": [],
            "other_parties": [],
        },
    )

    od_root_id = "od-root"
    od_dos_id = "od-2026-001"
    od_folders = {
        od_root_id: {"id": od_root_id, "name": "Dossiers", "parent_id": None, "children": {"2026-001": od_dos_id}},
        od_dos_id: {"id": od_dos_id, "name": "2026-001", "parent_id": od_root_id, "children": {}},
    }
    od_files: dict[str, dict] = {}
    seq = [1]

    def _new_id(prefix: str) -> str:
        val = f"{prefix}-{seq[0]}"
        seq[0] += 1
        return val

    gm = _FakeGraphMail()
    fid_2026_001 = gm.add_dossier_folder("Actifs", "2026-001", fid="fld-2026-001")

    imid_recu = "<manual-recu@cabinet.example>"
    imid_envoi = "<manual-envoi@cabinet.example>"
    cle_recu = courrier_model.compute_cle(imid_recu)
    cle_envoi = courrier_model.compute_cle(imid_envoi)

    gm.messages["imm-m-recu"] = {
        "id": "imm-m-recu",
        "internetMessageId": imid_recu,
        "conversationId": "c-r",
        "parentFolderId": fid_2026_001,
        "isDraft": False,
        "receivedDateTime": "2026-11-28T15:00:00Z",
        "from": {"emailAddress": {"name": "Me Adverse", "address": "adv@ex.com"}},
        "toRecipients": [{"emailAddress": {"address": "avocat@cabinet.example"}}],
        "ccRecipients": [],
        "subject": "Lettre",
        "isRead": True,
        "flag": {"flagStatus": "notFlagged"},
        "categories": [],
        "webLink": "https://outlook.office.com/mail/id/imm-m-recu",
        "uniqueBody": {"contentType": "text", "content": "Voir pièce."},
        "hasAttachments": True,
    }
    gm.messages["imm-m-envoi"] = {
        "id": "imm-m-envoi",
        "internetMessageId": imid_envoi,
        "conversationId": "c-e",
        "parentFolderId": fid_2026_001,
        "isDraft": False,
        "receivedDateTime": "2026-11-29T16:00:00Z",
        "from": {"emailAddress": {"name": "Me Jason", "address": "avocat@cabinet.example"}},
        "toRecipients": [{"emailAddress": {"address": "adv@ex.com"}}],
        "ccRecipients": [],
        "subject": "Envoi procédure",
        "isRead": True,
        "flag": {"flagStatus": "notFlagged"},
        "categories": [],
        "webLink": "https://outlook.office.com/mail/id/imm-m-envoi",
        "uniqueBody": {"contentType": "text", "content": "Veuillez recevoir."},
        "hasAttachments": True,
    }
    raw_bytes = {
        "imm-m-recu:eml": b"Subject: Lettre\r\n\r\nCorps.",
        "imm-m-recu:att1": b"%PDF-1.4\n%recu-pdf\n",
        "imm-m-envoi:eml": b"Subject: Envoi\r\n\r\nCorps.",
        "imm-m-envoi:att2": b"%PDF-1.4\n%envoi-pdf\n",
    }

    encoded_upn = quote(Config.COURRIER_UPN, safe="")
    prefix = f"https://graph.microsoft.com/v1.0/users/{encoded_upn}"

    def _item_payload(item_id: str) -> dict:
        if item_id in od_folders:
            f = od_folders[item_id]
            return {"id": f["id"], "name": f["name"], "folder": {"childCount": len(f["children"])}}
        it = od_files[item_id]
        return {
            "id": it["id"],
            "name": it["name"],
            "size": len(it["bytes"]),
            "file": {"hashes": {"quickXorHash": it["qxh"]}},
        }

    def fake_get(url, *, headers=None, params=None, timeout=30, stream=False):
        del headers, timeout, stream
        assert url.startswith(prefix), url
        rel = url[len(prefix) :]
        if rel == "/mailFolders/Inbox":
            return _FakeResponse(200, {"id": gm.inbox_id})
        if rel == "/mailFolders/SentItems":
            return _FakeResponse(200, {"id": gm.sent_id})
        if rel == "/mailFolders":
            return _FakeResponse(200, {"value": [{"id": gm.archive_id, "displayName": "Archive"}]})
        if rel.startswith("/mailFolders/") and rel.endswith("/childFolders"):
            pid = rel.split("/")[2]
            return _FakeResponse(
                200,
                {
                    "value": [
                        {
                            "id": f["id"],
                            "displayName": f["displayName"],
                            "childFolderCount": sum(
                                1 for c in gm.folders.values() if c["parent_id"] == f["id"]
                            ),
                        }
                        for f in gm.folders.values()
                        if f["parent_id"] == pid
                    ]
                },
            )
        if rel == "/outlook/masterCategories":
            return _FakeResponse(200, {"value": list(gm.master_categories)})
        if rel == "/messages":
            filt = (params or {}).get("$filter", "")
            if filt.startswith("conversationId"):
                return _FakeResponse(200, {"value": []})
            return _FakeResponse(200, {"value": list(gm.messages.values())})
        if rel.startswith("/messages/") and rel.endswith("/attachments"):
            mid = rel.split("/")[2]
            att_id = "att1" if mid == "imm-m-recu" else "att2"
            att_name = "lettre.pdf" if mid == "imm-m-recu" else "demande.pdf"
            return _FakeResponse(
                200,
                {
                    "value": [
                        {
                            "id": att_id,
                            "name": att_name,
                            "contentType": "application/pdf",
                            "size": len(raw_bytes[f"{mid}:{att_id}"]),
                            "isInline": False,
                        }
                    ]
                },
            )
        if rel.startswith("/messages/") and "/attachments/" in rel and rel.endswith("/$value"):
            parts = rel.split("/")
            mid, att_id = parts[2], parts[4]
            data = raw_bytes[f"{mid}:{att_id}"]
            resp = _FakeResponse(200, headers={"Content-Length": str(len(data))})
            resp.iter_content = lambda chunk_size=65536, d=data: iter([d])
            return resp
        if rel.startswith("/messages/") and rel.endswith("/$value"):
            mid = rel.split("/")[2]
            data = raw_bytes[f"{mid}:eml"]
            resp = _FakeResponse(200, headers={"Content-Length": str(len(data))})
            resp.iter_content = lambda chunk_size=65536, d=data: iter([d])
            return resp
        if rel.startswith("/messages/"):
            mid = rel.split("/")[2]
            return _FakeResponse(200, dict(gm.messages[mid]))
        if rel.startswith("/drive/root:/") and rel.endswith(":/children"):
            return _FakeResponse(200, {"value": [_item_payload(od_dos_id)]})
        if rel.startswith("/drive/root:/"):
            return _FakeResponse(200, _item_payload(od_root_id))
        if rel.startswith("/drive/items/") and ":/" in rel:
            from urllib.parse import unquote

            pid, seg = rel[len("/drive/items/") :].split(":/", 1)
            cur = pid
            for part in unquote(seg).split("/"):
                nxt = od_folders[cur]["children"].get(part.casefold())
                if nxt is None:
                    return _FakeResponse(404)
                cur = nxt
            return _FakeResponse(200, _item_payload(cur))
        raise AssertionError(f"Unexpected GET {rel}")

    def fake_post(url, *, headers=None, params=None, data=None, json=None, timeout=30):
        del headers, params, data, timeout
        if url.startswith("https://login.microsoftonline.com/"):
            return _FakeResponse(200, {"access_token": "tok", "expires_in": 3600})
        assert url.startswith(prefix), url
        rel = url[len(prefix) :]
        if rel == "/outlook/masterCategories":
            created = {"id": _new_id("cat"), **(json or {})}
            gm.master_categories.append(created)
            return _FakeResponse(201, created)
        if rel.startswith("/drive/items/") and rel.endswith("/children"):
            pid = rel[len("/drive/items/") : -len("/children")]
            name = str((json or {}).get("name") or "")
            if name.casefold() in od_folders[pid]["children"]:
                return _FakeResponse(409)
            nid = _new_id("odf")
            od_folders[nid] = {"id": nid, "name": name, "parent_id": pid, "children": {}}
            od_folders[pid]["children"][name.casefold()] = nid
            return _FakeResponse(201, _item_payload(nid))
        raise AssertionError(f"Unexpected POST {rel}")

    def fake_put(url, *, headers=None, params=None, data=None, timeout=30):
        del headers, params, timeout
        from urllib.parse import unquote

        rel = url[len(prefix) :]
        pid, rest = rel[len("/drive/items/") :].split(":/", 1)
        name = unquote(rest[: -len(":/content")])
        if name.casefold() in od_folders[pid]["children"]:
            return _FakeResponse(409)
        fid = _new_id("odfile")
        payload = bytes(data or b"")
        od_files[fid] = {"id": fid, "name": name, "parent_id": pid, "bytes": payload, "qxh": quickxorhash_b64(payload)}
        od_folders[pid]["children"][name.casefold()] = fid
        return _FakeResponse(201, _item_payload(fid))

    def fake_patch(url, *, headers=None, params=None, data=None, json=None, timeout=30):
        del headers, params, data, timeout
        rel = url[len(prefix) :]
        mid = rel.split("/")[2]
        gm.messages[mid]["categories"] = list((json or {}).get("categories") or [])
        return _FakeResponse(200, dict(gm.messages[mid]))

    monkeypatch.setattr(graph_courrier._session, "get", fake_get)
    monkeypatch.setattr(graph_courrier._session, "post", fake_post)
    monkeypatch.setattr(graph_courrier._session, "put", fake_put)
    monkeypatch.setattr(graph_courrier._session, "patch", fake_patch)

    listed = handlers.list_courriels({
        "premier": 0,
        "nombre": 25,
        "provenance": "classes",
        "filtre": "nouveaux",
    })
    assert [m["cle"] for m in listed["messages"]] == [cle_recu, cle_envoi]
    assert listed["messages"][0]["dossier_outlook"] == "2026-001"
    assert listed["messages"][0]["est_envoi"] is False
    assert listed["messages"][1]["dossier_outlook"] == "2026-001"
    assert listed["messages"][1]["est_envoi"] is True

    saved = handlers.save_courriels({
        "idempotency_key": "e2e-save-classes-1",
        "messages": [
            {
                "cle": cle_recu,
                "id": "imm-m-recu",
                "dossier": "2026-001",
                "dossier_onedrive": "2026-001",
                "pieces": [{"rang": 1, "id": "att1", "sous_dossier": "Correspondance"}],
            },
            {
                "cle": cle_envoi,
                "id": "imm-m-envoi",
                "dossier": "2026-001",
                "dossier_onedrive": "2026-001",
                "pieces": [{"rang": 1, "id": "att2", "sous_dossier": "Procédures"}],
            },
        ],
    })
    assert saved["traites"] == 2 and saved["echecs"] == 0
    assert len(fake_db.peek_collection("documents")) == 4

    moved = handlers.move_courriels({
        "idempotency_key": "e2e-move-classes-1",
        "messages": [
            {"cle": cle_recu, "id": "imm-m-recu", "action": "classer", "dossier": "2026-001"},
            {"cle": cle_envoi, "id": "imm-m-envoi", "action": "classer", "dossier": "2026-001"},
        ],
    })
    assert moved["classes"] == 2 and moved["echecs"] == 0
    assert gm.messages["imm-m-recu"]["categories"] == [graph_courrier.CATEGORIE_CLASSE]
    assert gm.messages["imm-m-envoi"]["categories"] == [graph_courrier.CATEGORIE_CLASSE]

    listed_after = handlers.list_courriels({
        "premier": 0,
        "nombre": 25,
        "provenance": "classes",
        "filtre": "nouveaux",
    })
    assert listed_after["messages"] == []
    assert listed_after["filtre_total"] == 0


def test_deplacer_courriels_retries_outlook_map_after_transient_error_and_excludes_dossiers_root(
    monkeypatch,
):
    install(monkeypatch, courrier_model)
    monkeypatch.setattr(Config, "COURRIER_ACTIF", True)
    monkeypatch.setattr(Config, "COURRIER_UPN", "juriste@cabinet.example")
    monkeypatch.setattr(Config, "courrier_configured", classmethod(lambda cls: True))

    cle_a = courrier_model.compute_cle("<retry-a@cabinet.example>")
    cle_b = courrier_model.compute_cle("<retry-b@cabinet.example>")
    cle_root = courrier_model.compute_cle("<root-doss@cabinet.example>")

    msgs = {
        "m-a": {
            "id": "m-a",
            "internetMessageId": "<retry-a@cabinet.example>",
            "parentFolderId": "fold-2026-001",
            "categories": [],
        },
        "m-b": {
            "id": "m-b",
            "internetMessageId": "<retry-b@cabinet.example>",
            "parentFolderId": "fold-2026-001",
            "categories": [],
        },
        "m-root": {
            "id": "m-root",
            "internetMessageId": "<root-doss@cabinet.example>",
            "parentFolderId": "doss-id",
            "categories": [],
        },
    }
    map_attempts = {"n": 0}

    def fake_get(path, *, params=None, immutable_id=True, prefer=(), follow_next=True):
        del params, immutable_id, prefer, follow_next
        if path.endswith("/mailFolders/Inbox"):
            return {"id": "inbox-id"}
        if path.endswith("/mailFolders/SentItems"):
            return {"id": "sent-id"}
        if "/messages/" in path:
            mid = path.split("/messages/", 1)[1].split("/", 1)[0]
            return dict(msgs[mid])
        if path.endswith("/mailFolders"):
            map_attempts["n"] += 1
            if map_attempts["n"] == 1:
                raise graph_courrier.CourrierGraphError("Erreur Graph transitoire", status_code=503)
            return {"value": [{"id": "arch-id", "displayName": "Archive"}]}
        if "/mailFolders/arch-id/childFolders" in path:
            return {"value": [{"id": "doss-id", "displayName": "Dossiers"}]}
        if "/mailFolders/doss-id/childFolders" in path:
            return {"value": [{"id": "st-actifs", "displayName": "Actifs"}]}
        if "/mailFolders/st-actifs/childFolders" in path:
            return {"value": [{"id": "fold-2026-001", "displayName": "2026-001", "childFolderCount": 0}]}
        if "/childFolders" in path:
            return {"value": []}
        raise AssertionError(f"unexpected {path}")

    monkeypatch.setattr(graph_courrier, "courrier_get", fake_get)
    monkeypatch.setattr(
        graph_courrier,
        "courrier_lire_courriel",
        lambda mid, **_kw: dict(msgs[mid]),
    )
    monkeypatch.setattr(graph_courrier, "courrier_assurer_categories_maitres", lambda **_kw: True)
    monkeypatch.setattr(
        graph_courrier,
        "courrier_modifier_categories_courriel",
        lambda mid, cats, **_kw: msgs[mid].__setitem__("categories", list(cats)),
    )

    res = courrier_service.deplacer_courriels([
        {"cle": cle_a, "id": "m-a", "action": "laisser"},
        {"cle": cle_b, "id": "m-b", "action": "laisser"},
        {"cle": cle_root, "id": "m-root", "action": "laisser"},
    ])
    # First message fails transiently; outlook_loaded stayed False so second retries and succeeds;
    # third sits directly in Archive > Dossiers root (outside allowlist) and is introuvable.
    assert map_attempts["n"] == 2
    assert res["messages"][0]["statut"] == "echec"
    assert res["messages"][1]["statut"] == "ok"
    assert res["messages"][2]["statut"] == "introuvable"
