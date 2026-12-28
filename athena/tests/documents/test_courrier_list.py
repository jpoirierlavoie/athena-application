"""Tests for courrier_apercu, streaming bytes, services/courrier, and list_courriels."""

import io
import os
import sys
import zipfile
from datetime import date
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
    from models import courrier as courrier_model
    from services import courrier as courrier_service
    from utils import courrier_apercu, deadlines, graph_courrier

from tests._fake_firestore import install  # noqa: E402


# ── Synthetic fixture builders ───────────────────────────────────────────────


def _pdf(pages: list[str]) -> bytes:
    from reportlab.lib.pagesizes import letter
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=letter)
    for page_text in pages:
        if page_text:
            t = c.beginText(72, 720)
            for line in page_text.split("\n"):
                t.textLine(line)
            c.drawText(t)
        c.showPage()
    c.save()
    return buf.getvalue()


def _encrypted_pdf() -> bytes:
    from pypdf import PdfReader, PdfWriter

    writer = PdfWriter()
    writer.append(PdfReader(io.BytesIO(_pdf(["Contenu confidentiel"]))))
    writer.encrypt("secret123")
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def _docx(document_xml: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", document_xml)
    return buf.getvalue()


class _StreamResponse:
    def __init__(self, status_code: int, *, chunks=None, payload=None, headers=None):
        self.status_code = status_code
        self._chunks = list(chunks or [])
        self._payload = payload
        self.headers = headers or {}
        self.closed = False
        self.iter_called = False

    def iter_content(self, chunk_size=65536):
        self.iter_called = True
        for chunk in self._chunks:
            yield chunk

    def json(self):
        return self._payload

    def close(self):
        self.closed = True


@pytest.fixture(autouse=True)
def _courrier_env(monkeypatch):
    graph_courrier._reset_token_cache_for_tests()
    monkeypatch.setattr(Config, "GRAPH_TENANT_ID", "tenant-id")
    monkeypatch.setattr(Config, "COURRIER_GRAPH_CLIENT_ID", "client-id")
    monkeypatch.setattr(Config, "COURRIER_GRAPH_CLIENT_SECRET", "client-secret")
    monkeypatch.setattr(Config, "COURRIER_UPN", "juriste@cabinet.example")
    monkeypatch.setattr(Config, "COURRIER_ONEDRIVE_ROOT", "Dossiers")
    yield
    graph_courrier._reset_token_cache_for_tests()


# ── courrier_apercu: skip triage & preview extraction ────────────────────────


def test_motif_ignore_piece_classifies_without_downloading():
    assert (
        courrier_apercu.motif_ignore_piece(
            {
                "@odata.type": "#microsoft.graph.referenceAttachment",
                "isInline": True,
                "name": "doc.pdf",
                "size": 100,
            }
        )
        == "lien_infonuagique"
    )
    assert (
        courrier_apercu.motif_ignore_piece({"isInline": True, "name": "logo.png", "size": 50000})
        == "incorporee"
    )
    assert (
        courrier_apercu.motif_ignore_piece({"isInline": False, "name": "audience.ICS", "size": 500})
        == "calendrier_contact"
    )
    assert (
        courrier_apercu.motif_ignore_piece({"isInline": False, "name": "me.vcf", "size": 500})
        == "calendrier_contact"
    )
    assert (
        courrier_apercu.motif_ignore_piece({"isInline": False, "name": "image1.png", "size": 1200})
        == "image_signature"
    )
    assert (
        courrier_apercu.motif_ignore_piece(
            {"isInline": False, "name": "IMAGE02.JPG", "size": 29 * 1024}
        )
        == "image_signature"
    )
    assert (
        courrier_apercu.motif_ignore_piece(
            {"isInline": False, "name": "image1.png", "size": 30 * 1024}
        )
        is None
    )
    assert (
        courrier_apercu.motif_ignore_piece({"isInline": False, "name": "contrat.png", "size": 500})
        is None
    )
    assert (
        courrier_apercu.motif_ignore_piece({"isInline": False, "name": "image1.png", "size": True})
        is None
    )


def test_peut_extraire_apercu_extensions_mimes_and_item_attachment():
    assert courrier_apercu.peut_extraire_apercu("acte.PDF", "application/octet-stream") is True
    assert courrier_apercu.peut_extraire_apercu("memo.docx") is True
    assert courrier_apercu.peut_extraire_apercu("notes.txt") is True
    assert courrier_apercu.peut_extraire_apercu("tableau.csv") is True
    assert courrier_apercu.peut_extraire_apercu("sans_extension", "text/csv; charset=utf-8") is True

    assert (
        courrier_apercu.peut_extraire_apercu(
            "message.eml",
            "application/octet-stream",
            "#microsoft.graph.itemAttachment",
        )
        is False
    )
    assert courrier_apercu.peut_extraire_apercu("photo.jpg", "image/jpeg") is False
    assert courrier_apercu.peut_extraire_apercu("feuille.xlsx", "application/octet-stream") is False
    assert courrier_apercu.peut_extraire_apercu("scan.heic", "image/heic") is False

def test_extraire_apercu_pdf_docx_txt_csv_and_failure_reasons():
    page1_long = "PageUn " + ("abcde " * 90)
    pdf_bytes = _pdf([page1_long, "PageDeuxTexteExclu"])
    text, motif = courrier_apercu.extraire_apercu(pdf_bytes, "jugement.pdf")
    assert motif is None
    assert len(text) == 400
    assert text.startswith("PageUn")
    assert "PageDeuxTexteExclu" not in text

    assert courrier_apercu.extraire_apercu(_encrypted_pdf(), "scelle.pdf") == ("", "chiffre")
    assert courrier_apercu.extraire_apercu(_pdf([""]), "scan.pdf") == ("", "aucun_texte")
    assert courrier_apercu.extraire_apercu(b"not a pdf", "brise.pdf") == ("", "illisible")

    docx_ok = _docx(
        "<w:document><w:body><w:p><w:r><w:t>"
        + ("Paragraphe " * 60)
        + "</w:t></w:r></w:p></w:body></w:document>"
    )
    d_text, d_motif = courrier_apercu.extraire_apercu(docx_ok, "projet.docx")
    assert d_motif is None and len(d_text) == 400
    assert courrier_apercu.extraire_apercu(_docx("<w:document><w:body/></w:document>"), "vide.docx") == ("", "aucun_texte")
    assert courrier_apercu.extraire_apercu(b"bad-zip", "brise.docx") == ("", "illisible")

    long_utf8 = ("é" * 65536 + " suite").encode("utf-8")
    t_text, t_motif = courrier_apercu.extraire_apercu(long_utf8, "long.txt")
    assert t_motif is None and len(t_text) == 400 and t_text.startswith("é")

    cp1252_csv = "Montant;Honoraires payés\r\n150,00;oui".encode("cp1252")
    assert courrier_apercu.extraire_apercu(cp1252_csv, "honoraires.csv") == (
        "Montant;Honoraires payés\n150,00;oui",
        None,
    )
    assert courrier_apercu.extraire_apercu(b"abc\x00def", "piege.txt") == ("", "illisible")
    assert courrier_apercu.extraire_apercu(b"   \r\n  ", "blanc.txt") == ("", "aucun_texte")


# ── graph_courrier: courrier_get_bytes & follow_next=False ───────────────────


def test_courrier_get_bytes_enforces_header_and_stream_caps_and_closes(monkeypatch):
    monkeypatch.setattr(
        graph_courrier,
        "jeton_courrier",
        lambda: graph_courrier.TokenInfo("tok", None, ("Mail.ReadWrite",)),
    )

    resp_header_too_big = _StreamResponse(
        200,
        chunks=[b"abc"],
        headers={"Content-Length": "11"},
    )
    monkeypatch.setattr(graph_courrier._session, "get", lambda *a, **kw: resp_header_too_big)
    with pytest.raises(graph_courrier.CourrierGraphError) as exc_info:
        graph_courrier.courrier_get_bytes("/users/u/messages/m/attachments/a/$value", max_bytes=10)
    assert exc_info.value.reason == "too_large"
    assert resp_header_too_big.closed is True
    assert resp_header_too_big.iter_called is False

    resp_stream_too_big = _StreamResponse(
        200,
        chunks=[b"12345", b"678901", b"unused"],
    )
    monkeypatch.setattr(graph_courrier._session, "get", lambda *a, **kw: resp_stream_too_big)
    with pytest.raises(graph_courrier.CourrierGraphError) as exc_info2:
        graph_courrier.courrier_get_bytes("/users/u/messages/m/attachments/a/$value", max_bytes=10)
    assert exc_info2.value.reason == "too_large"
    assert resp_stream_too_big.closed is True

    resp_ok = _StreamResponse(200, chunks=[b"hello ", b"", b"world"])
    monkeypatch.setattr(graph_courrier._session, "get", lambda *a, **kw: resp_ok)
    assert (
        graph_courrier.courrier_get_bytes("/users/u/messages/m/attachments/a/$value", max_bytes=11)
        == b"hello world"
    )
    assert resp_ok.closed is True


def test_courrier_get_follow_next_false_stops_on_first_page(monkeypatch):
    monkeypatch.setattr(
        graph_courrier,
        "jeton_courrier",
        lambda: graph_courrier.TokenInfo("tok", None, ("Mail.ReadWrite",)),
    )
    calls = []

    def fake_get(url, **kw):
        calls.append(url)
        return _StreamResponse(
            200,
            payload={
                "value": [{"id": "m1"}],
                "@odata.nextLink": "https://graph.microsoft.com/v1.0/users/u/messages?$skip=1",
            },
        )

    monkeypatch.setattr(graph_courrier._session, "get", fake_get)
    res = graph_courrier.courrier_get("/users/u/messages", follow_next=False)
    assert len(calls) == 1
    assert [m["id"] for m in res["value"]] == ["m1"]


# ── services/courrier & handlers.list_courriels ──────────────────────────────


def test_list_courriels_full_mapping_threads_html_previews_and_read_only(monkeypatch):
    fake = install(monkeypatch, courrier_model)
    seen_calls = []
    byte_calls = []

    long_html = "<p>Bonjour <b>Maître</b></p><!-- secret --><script>x()</script><p>" + ("Mot " * 500) + "</p>"
    csv_bytes = "Ligne;Valeur\n1;Test".encode("utf-8")

    def fake_get(path, *, params=None, immutable_id=True, prefer=(), follow_next=True):
        seen_calls.append((path, params, immutable_id, prefer, follow_next))
        if path.endswith("/mailFolders/Inbox"):
            return {"id": "inbox-id", "totalItemCount": 1}
        if path.endswith("/mailFolders/Inbox/messages"):
            return {
                "value": [
                    {
                        "id": "msg-imm-1",
                        "internetMessageId": "<thread-msg@cabinet.example>",
                        "conversationId": "conv-'quoted'",
                        "receivedDateTime": "2026-11-20T18:45:00Z",
                        "from": {"emailAddress": {"name": "Greffe", "address": "greffe@ex.com"}},
                        "toRecipients": [{"emailAddress": {"address": "juriste@cabinet.example"}}],
                        "ccRecipients": [],
                        "subject": "Avis d'audience",
                        "isRead": False,
                        "flag": {"flagStatus": "flagged"},
                        "categories": [],
                        "webLink": "https://outlook.office.com/mail/id/msg-imm-1",
                        "uniqueBody": {"contentType": "html", "content": long_html},
                        "hasAttachments": True,
                    }
                ]
            }
        if path.endswith("/attachments"):
            return {
                "value": [
                    {
                        "id": "a1",
                        "name": "rapport.csv",
                        "contentType": "text/csv",
                        "size": len(csv_bytes),
                        "isInline": False,
                    },
                    {
                        "id": "a2",
                        "name": "gros_dossier.pdf",
                        "contentType": "application/pdf",
                        "size": courrier_apercu.APERCU_MAX_BYTES + 1,
                        "isInline": False,
                    },
                    {
                        "id": "a3",
                        "name": "stream_piege.txt",
                        "contentType": "text/plain",
                        "size": 100,
                        "isInline": False,
                    },
                    {
                        "id": "a4",
                        "name": "partage.pdf",
                        "contentType": "application/pdf",
                        "size": 500,
                        "isInline": False,
                        "@odata.type": "#microsoft.graph.referenceAttachment",
                    },
                ]
            }
        if path.endswith("/messages") and params and "$filter" in params:
            assert "conv-''quoted''" in params["$filter"]
            return {
                "value": [
                    {"id": "msg-imm-1", "parentFolderId": "inbox-id"},
                    {"id": "sib-inbox", "parentFolderId": "inbox-id"},
                    {"id": "sib-dossier", "parentFolderId": "fold-2026-001"},
                    {"id": "sib-statut", "parentFolderId": "st-actifs"},
                    {"id": "sib-autre", "parentFolderId": "sent-id"},
                ]
            }
        if path.endswith("/mailFolders"):
            return {"value": [{"id": "arch-id", "displayName": "archive"}]}
        if "/mailFolders/arch-id/childFolders" in path:
            return {"value": [{"id": "doss-id", "displayName": "Dossiers"}]}
        if "/mailFolders/doss-id/childFolders" in path:
            return {
                "value": [
                    {"id": "st-actifs", "displayName": "Actifs"},
                    {"id": "st-susp", "displayName": "Suspendu"},
                ]
            }
        if "/mailFolders/st-actifs/childFolders" in path:
            return {
                "value": [
                    {"id": "fold-2026-001", "displayName": "2026-001 - Dossier Beta"},
                    {"id": "fold-misc", "displayName": "Divers"},
                ]
            }
        if "/childFolders" in path:
            return {"value": []}
        if path.endswith("/children"):
            return {
                "value": [
                    {"id": "od-1", "name": "2026-001 - Un", "folder": {}},
                    {"id": "od-2", "name": "2026-001 - Doublon", "folder": {}},
                    {"id": "od-file", "name": "2026-001.txt", "file": {}},
                ]
            }
        if "/drive/root:/" in path:
            return {"id": "od-root", "folder": {}}
        raise AssertionError(f"unexpected call {path}")

    def fake_get_bytes(path, *, max_bytes, immutable_id=True):
        byte_calls.append(path)
        if "/a3/" in path:
            raise graph_courrier.CourrierGraphError("trop volumineux", reason="too_large")
        return csv_bytes

    monkeypatch.setattr(graph_courrier, "courrier_get", fake_get)
    monkeypatch.setattr(graph_courrier, "courrier_get_bytes", fake_get_bytes)

    res = handlers.list_courriels({"premier": 0, "nombre": 5})

    inbox_msg_calls = [c for c in seen_calls if c[0].endswith("/mailFolders/Inbox/messages")]
    assert len(inbox_msg_calls) == 1
    _, params, imm, prefer, follow_next = inbox_msg_calls[0]
    assert params["$orderby"] == "receivedDateTime asc"
    assert params["$skip"] == 0 and params["$top"] == 5
    assert imm is True
    assert 'outlook.body-content-type="text"' in prefer
    assert follow_next is False

    assert len(res["messages"]) == 1
    msg = res["messages"][0]
    assert msg["recu"] == "2026-11-20 13:45"
    assert msg["texte"].startswith("Bonjour Maître")
    assert "secret" not in msg["texte"] and "x()" not in msg["texte"]
    assert len(msg["texte"]) == 1500
    assert msg["fil"] == {"boite": 1, "2026-001": 1, "statut:Actifs": 1, "autre": 1}

    assert len(byte_calls) == 2
    assert all("/a1/" in p or "/a3/" in p for p in byte_calls)
    assert msg["pieces"][0]["apercu"] == "Ligne;Valeur\n1;Test"
    assert msg["pieces"][1]["apercu_omis"] == "taille_depassee"
    assert msg["pieces"][2]["apercu_omis"] == "taille_depassee"
    assert msg["pieces"][3]["ignore"] == "lien_infonuagique"
    assert msg["pieces"][3]["apercu_omis"] == "ignoree"

    assert res["onedrive"] is None
    assert any("Services-conseils" in w for w in res["avertissements"])
    assert fake.commits == []


def test_list_courriels_budget_stops_after_at_least_one_message(monkeypatch):
    install(monkeypatch, courrier_model)

    def fake_get(path, *, params=None, immutable_id=True, prefer=(), follow_next=True):
        if path.endswith("/mailFolders/Inbox"):
            return {"id": "inbox-id", "totalItemCount": 4}
        if path.endswith("/mailFolders/Inbox/messages"):
            return {
                "value": [
                    {
                        "id": f"m{i}",
                        "internetMessageId": f"<m{i}@cabinet.example>",
                        "conversationId": "",
                        "receivedDateTime": "2026-11-20T12:00:00Z",
                        "from": {"emailAddress": {"name": "A", "address": "a@ex.com"}},
                        "subject": f"Msg {i}",
                        "hasAttachments": False,
                    }
                    for i in (1, 2, 3)
                ]
            }
        if path.endswith("/mailFolders"):
            return {"value": []}
        if path.endswith("/children"):
            return {"value": []}
        if "/drive/root:/" in path:
            return {"id": "od-root", "folder": {}}
        raise AssertionError(f"unexpected {path}")

    monkeypatch.setattr(graph_courrier, "courrier_get", fake_get)

    ticks = iter([0.0, 30.0, 30.0])
    res = courrier_service.inventorier_courriels(
        premier=0,
        nombre=5,
        budget_secondes=25.0,
        clock=lambda: next(ticks),
    )
    assert res["nombre_retourne"] == 1
    assert res["prochain"] == 1
    assert res["budget_atteint"] is True
    assert res["suite"] is True


def test_list_courriels_fails_closed_on_unconfigured_graph_or_firestore_error(monkeypatch):
    install(monkeypatch, courrier_model)

    monkeypatch.setattr(Config, "COURRIER_UPN", "")
    with pytest.raises(handlers.ToolArgumentError, match="pas configuré"):
        handlers.list_courriels({})

    monkeypatch.setattr(Config, "COURRIER_UPN", "juriste@cabinet.example")

    def fake_get(path, *, params=None, immutable_id=True, prefer=(), follow_next=True):
        if path.endswith("/mailFolders/Inbox"):
            return {"id": "inbox-id", "totalItemCount": 1}
        if path.endswith("/mailFolders/Inbox/messages"):
            return {
                "value": [
                    {
                        "id": "m1",
                        "internetMessageId": "<m1@cabinet.example>",
                        "receivedDateTime": "2026-11-20T12:00:00Z",
                        "hasAttachments": True,
                    }
                ]
            }
        if path.endswith("/attachments"):
            return {"value": [{"id": "a1", "name": "piece.pdf", "contentType": "application/pdf", "size": 500}]}
        if path.endswith("/mailFolders"):
            return {"value": []}
        if path.endswith("/children"):
            return {"value": []}
        if "/drive/root:/" in path:
            return {"id": "od-root", "folder": {}}
        return {"value": []}

    monkeypatch.setattr(graph_courrier, "courrier_get", fake_get)
    monkeypatch.setattr(
        graph_courrier,
        "courrier_get_bytes",
        mock.Mock(side_effect=graph_courrier.CourrierGraphError("secret detail", status_code=502)),
    )
    with pytest.raises(handlers.ToolArgumentError, match="HTTP 502"):
        handlers.list_courriels({})

    monkeypatch.setattr(graph_courrier, "courrier_get_bytes", lambda *a, **kw: _pdf(["ok"]))
    monkeypatch.setattr(
        courrier_model,
        "get_courrier_messages_map_strict",
        mock.Mock(side_effect=RuntimeError("firestore unreachable")),
    )
    with pytest.raises(handlers.ToolArgumentError, match="échoué"):
        handlers.list_courriels({})


def test_list_courriels_filtre_nouveaux_and_a_classer_skip_bytes_and_advance_cursor(monkeypatch):
    fake = install(monkeypatch, courrier_model)
    byte_calls = []

    cle_held = courrier_model.compute_cle("<held@cabinet.example>")
    cle_classed = courrier_model.compute_cle("<classed@cabinet.example>")
    fake.seed(
        f"courrier_messages/{cle_classed}",
        {
            "cle": cle_classed,
            "graph_id": "m-classed",
            "etat": courrier_model.ETAT_CLASSE,
            "dossier_id": "d1",
            "dossier_numero": "2026-001",
            "fichiers": [],
            "legacy_ref": "",
            "time_entry_id": "",
            "outlook_folder_id": "f1",
            "saved_at": None,
            "moved_at": None,
            "expire_at": None,
        },
    )

    raw_inbox = [
        {
            "id": "m-held",
            "internetMessageId": "<held@cabinet.example>",
            "conversationId": "c-held",
            "receivedDateTime": "2026-11-18T15:00:00Z",
            "from": {"emailAddress": {"name": "Inconnu", "address": "x@ex.com"}},
            "categories": [graph_courrier.CATEGORIE_A_CLASSER],
            "uniqueBody": {"contentType": "text", "content": "Retenu"},
            "hasAttachments": True,
        },
        {
            "id": "m-classed",
            "internetMessageId": "<classed@cabinet.example>",
            "conversationId": "c-cls",
            "receivedDateTime": "2026-11-19T15:00:00Z",
            "from": {"emailAddress": {"name": "Client", "address": "c@ex.com"}},
            "categories": [graph_courrier.CATEGORIE_CLASSE],
            "uniqueBody": {"contentType": "text", "content": "Déjà classé"},
            "hasAttachments": True,
        },
        {
            "id": "m-new",
            "internetMessageId": "<new@cabinet.example>",
            "conversationId": "c-new",
            "receivedDateTime": "2026-11-20T15:00:00Z",
            "from": {"emailAddress": {"name": "Confrère", "address": "av@ex.com"}},
            "categories": [],
            "uniqueBody": {"contentType": "text", "content": "Nouveau courriel"},
            "hasAttachments": True,
        },
    ]

    def fake_get(path, *, params=None, immutable_id=True, prefer=(), follow_next=True):
        del immutable_id, prefer, follow_next
        if path.endswith("/mailFolders/Inbox"):
            return {"id": "inbox-id", "totalItemCount": len(raw_inbox)}
        if path.endswith("/mailFolders/Inbox/messages"):
            skip = int((params or {}).get("$skip", 0))
            top = int((params or {}).get("$top", 25))
            return {"value": raw_inbox[skip : skip + top]}
        if path.endswith("/attachments"):
            msg_id = path.split("/messages/", 1)[1].split("/", 1)[0]
            return {
                "value": [
                    {
                        "id": f"att-{msg_id}",
                        "name": f"{msg_id}.pdf",
                        "contentType": "application/pdf",
                        "size": 1000,
                        "isInline": False,
                    }
                ]
            }
        if path.endswith("/messages") and params and "$filter" in params:
            return {"value": []}
        if path.endswith("/mailFolders") or "/childFolders" in path or path.endswith("/children"):
            return {"value": []}
        if "/drive/root:/" in path:
            return {"id": "od-root", "folder": {}}
        raise AssertionError(f"unexpected {path}")

    def fake_get_bytes(path, *, max_bytes, immutable_id=True):
        del max_bytes, immutable_id
        byte_calls.append(path)
        return _pdf(["Contenu pièce"])

    monkeypatch.setattr(graph_courrier, "courrier_get", fake_get)
    monkeypatch.setattr(graph_courrier, "courrier_get_bytes", fake_get_bytes)

    res_new = handlers.list_courriels({"premier": 0, "nombre": 1, "filtre": "nouveaux"})
    assert res_new["provenance"] == "recus"
    assert res_new["filtre"] == "nouveaux"
    assert res_new["filtre_total"] == 1
    assert [m["id"] for m in res_new["messages"]] == ["m-new"]
    assert res_new["prochain"] == 3
    assert res_new["suite"] is False
    assert byte_calls == [p for p in byte_calls if "/m-new/" in p]
    assert len(byte_calls) == 1

    byte_calls.clear()
    res_held = handlers.list_courriels({"premier": 0, "nombre": 25, "filtre": "a_classer"})
    assert res_held["filtre"] == "a_classer"
    assert res_held["filtre_total"] == 1
    assert [m["cle"] for m in res_held["messages"]] == [cle_held]
    assert res_held["messages"][0]["pieces"][0]["id"] == "att-m-held"
    assert res_held["messages"][0]["pieces"][0]["apercu"] == ""
    assert res_held["messages"][0]["pieces"][0]["apercu_omis"] == "non_demande"
    assert byte_calls == []


def test_list_courriels_sent_items_depuis_and_input_validation(monkeypatch):
    install(monkeypatch, courrier_model)
    seen_queries = []

    def fake_get(path, *, params=None, immutable_id=True, prefer=(), follow_next=True):
        del immutable_id, prefer, follow_next
        if path.endswith("/mailFolders/SentItems"):
            return {"id": "sent-folder-id", "totalItemCount": 900}
        if path.endswith("/mailFolders/SentItems/messages"):
            seen_queries.append((path, dict(params or {})))
            return {
                "value": [
                    {
                        "id": "sent-1",
                        "internetMessageId": "<sent-1@cabinet.example>",
                        "conversationId": "conv-s1",
                        "sentDateTime": "2026-11-19T14:00:00Z",
                        "from": {"emailAddress": {"name": "Me Jason Poirier Lavoie", "address": "me@cabinet.example"}},
                        "toRecipients": [{"emailAddress": {"address": "client@ex.com"}}],
                        "categories": [],
                        "uniqueBody": {"contentType": "text", "content": "Voir ci-joint."},
                        "hasAttachments": False,
                    }
                ]
            }
        if path.endswith("/messages") and params and "$filter" in params:
            return {"value": [{"id": "sent-1", "parentFolderId": "sent-folder-id"}, {"id": "sent-2", "parentFolderId": "sent-folder-id"}]}
        if path.endswith("/mailFolders") or "/childFolders" in path or path.endswith("/children"):
            return {"value": []}
        if "/drive/root:/" in path:
            return {"id": "od-root", "folder": {}}
        raise AssertionError(f"unexpected {path}")

    monkeypatch.setattr(graph_courrier, "courrier_get", fake_get)

    res = handlers.list_courriels({
        "premier": 0,
        "nombre": 10,
        "provenance": "envoyes",
        "filtre": "nouveaux",
        "depuis": "2026-11-19",
    })
    assert res["provenance"] == "envoyes"
    assert res["filtre"] == "nouveaux"
    assert res["filtre_total"] == 1
    assert res["suite"] is False
    assert seen_queries[0][1]["$filter"] == "receivedDateTime ge 2026-11-19T05:00:00Z"
    assert res["messages"][0]["recu"] == "2026-11-19 09:00"
    assert res["messages"][0]["fil"] == {"envoyes": 1}

    with pytest.raises(handlers.ToolArgumentError, match="provenance"):
        handlers.list_courriels({"provenance": "brouillons"})
    with pytest.raises(handlers.ToolArgumentError, match="filtre"):
        handlers.list_courriels({"filtre": "inconnu"})
    with pytest.raises(handlers.ToolArgumentError, match="depuis"):
        handlers.list_courriels({"depuis": "2026-02-30"})


def test_list_courriels_classes_rolling_window_nested_subfolders_est_envoi_and_skips(monkeypatch):
    fake = install(monkeypatch, courrier_model)
    monkeypatch.setattr(deadlines, "today_mtl", lambda: date(2026, 12, 2))

    cle_classed = courrier_model.compute_cle("<already-cls@cabinet.example>")
    fake.seed(
        f"courrier_messages/{cle_classed}",
        {
            "cle": cle_classed,
            "graph_id": "m-cls-done",
            "etat": courrier_model.ETAT_CLASSE,
            "dossier_id": "d1",
            "dossier_numero": "2026-001",
            "fichiers": [],
            "legacy_ref": "",
            "time_entry_id": "",
            "outlook_folder_id": "fold-2026-001",
            "saved_at": None,
            "moved_at": None,
            "expire_at": None,
        },
    )

    seen_queries: list[tuple[str, dict]] = []
    seen_cles_read: list[str] = []
    byte_calls: list[str] = []

    orig_strict_map = courrier_model.get_courrier_messages_map_strict

    def spy_strict_map(cles, **kw):
        batch = list(cles)
        seen_cles_read.extend(batch)
        return orig_strict_map(batch, **kw)

    monkeypatch.setattr(courrier_model, "get_courrier_messages_map_strict", spy_strict_map)

    raw_all_messages = [
        {
            "id": "m-inbox",
            "internetMessageId": "<in-inbox@cabinet.example>",
            "parentFolderId": "inbox-id",
            "isDraft": False,
            "receivedDateTime": "2026-11-20T12:00:00Z",
            "from": {"emailAddress": {"name": "Externe", "address": "ext@ex.com"}},
            "hasAttachments": True,
        },
        {
            "id": "m-sent",
            "internetMessageId": "<in-sent@cabinet.example>",
            "parentFolderId": "sent-id",
            "isDraft": False,
            "receivedDateTime": "2026-11-20T12:05:00Z",
            "from": {"emailAddress": {"name": "Juriste", "address": "juriste@cabinet.example"}},
            "hasAttachments": True,
        },
        {
            "id": "m-deleted",
            "internetMessageId": "<in-deleted@cabinet.example>",
            "parentFolderId": "deleted-id",
            "isDraft": False,
            "receivedDateTime": "2026-11-20T12:10:00Z",
            "from": {"emailAddress": {"name": "Externe", "address": "ext@ex.com"}},
            "hasAttachments": True,
        },
        {
            "id": "m-archive-root",
            "internetMessageId": "<in-arch-root@cabinet.example>",
            "parentFolderId": "arch-id",
            "isDraft": False,
            "receivedDateTime": "2026-11-20T12:15:00Z",
            "from": {"emailAddress": {"name": "Externe", "address": "ext@ex.com"}},
            "hasAttachments": True,
        },
        {
            "id": "m-admin-custom",
            "internetMessageId": "<in-admin@cabinet.example>",
            "parentFolderId": "fold-admin",
            "isDraft": False,
            "receivedDateTime": "2026-11-20T12:20:00Z",
            "from": {"emailAddress": {"name": "Admin", "address": "admin@ex.com"}},
            "hasAttachments": True,
        },
        {
            "id": "m-draft-inside",
            "internetMessageId": "<draft@cabinet.example>",
            "parentFolderId": "fold-2026-001",
            "isDraft": True,
            "receivedDateTime": "2026-11-20T12:25:00Z",
            "from": {"emailAddress": {"name": "Juriste", "address": "juriste@cabinet.example"}},
            "hasAttachments": True,
        },
        {
            "id": "m-cls-done",
            "internetMessageId": "<already-cls@cabinet.example>",
            "parentFolderId": "fold-2026-001",
            "isDraft": False,
            "receivedDateTime": "2026-11-20T12:30:00Z",
            "from": {"emailAddress": {"name": "Client", "address": "client@ex.com"}},
            "categories": [graph_courrier.CATEGORIE_CLASSE],
            "hasAttachments": True,
        },
        {
            "id": "m-a-classer",
            "internetMessageId": "<mismatch-held@cabinet.example>",
            "parentFolderId": "fold-2026-001",
            "isDraft": False,
            "receivedDateTime": "2026-11-20T12:35:00Z",
            "from": {"emailAddress": {"name": "Client", "address": "client@ex.com"}},
            "categories": [graph_courrier.CATEGORIE_A_CLASSER],
            "hasAttachments": True,
        },
        {
            "id": "m-recu-2026-001",
            "internetMessageId": "<recu-filed@cabinet.example>",
            "conversationId": "conv-r1",
            "parentFolderId": "fold-2026-001",
            "isDraft": False,
            "receivedDateTime": "2026-11-21T15:00:00Z",
            "from": {"emailAddress": {"name": "Me Adverse", "address": "adv@ex.com"}},
            "toRecipients": [{"emailAddress": {"address": "juriste@cabinet.example"}}],
            "subject": "Re: Mise en demeure",
            "uniqueBody": {"contentType": "text", "content": "Voir pièce."},
            "hasAttachments": True,
        },
        {
            "id": "m-envoi-nested",
            "internetMessageId": "<sent-nested@cabinet.example>",
            "conversationId": "conv-s1",
            "parentFolderId": "fold-2026-001-sub",
            "isDraft": False,
            "receivedDateTime": "2026-11-22T15:00:00Z",
            "from": {"emailAddress": {"name": "Me Jason", "address": "JURISTE@CABINET.EXAMPLE"}},
            "toRecipients": [{"emailAddress": {"address": "adv@ex.com"}}],
            "subject": "Transmission procédure",
            "uniqueBody": {"contentType": "text", "content": "Ci-joint."},
            "hasAttachments": True,
        },
        {
            "id": "m-in-actifs-parent",
            "internetMessageId": "<in-actifs@cabinet.example>",
            "conversationId": "conv-a1",
            "parentFolderId": "st-actifs",
            "isDraft": False,
            "receivedDateTime": "2026-11-23T15:00:00Z",
            "from": {"emailAddress": {"name": "Client", "address": "client@ex.com"}},
            "subject": "À ranger",
            "uniqueBody": {"contentType": "text", "content": "Déposé sous Actifs."},
            "hasAttachments": False,
        },
    ]

    def fake_get(path, *, params=None, immutable_id=True, prefer=(), follow_next=True):
        del immutable_id, prefer, follow_next
        if path.endswith("/messages") and params and "$orderby" in params:
            seen_queries.append((path, dict(params)))
            skip = int(params.get("$skip", 0))
            top = int(params.get("$top", 50))
            return {"value": raw_all_messages[skip : skip + top]}
        if path.endswith("/attachments"):
            msg_id = path.split("/messages/", 1)[1].split("/", 1)[0]
            return {
                "value": [
                    {
                        "id": f"att-{msg_id}",
                        "name": f"{msg_id}.pdf",
                        "contentType": "application/pdf",
                        "size": 500,
                        "isInline": False,
                    }
                ]
            }
        if path.endswith("/messages") and params and "$filter" in params:
            return {"value": []}
        if path.endswith("/mailFolders"):
            return {
                "value": [
                    {"id": "arch-id", "displayName": "Archive"},
                    {"id": "fold-admin", "displayName": "Admin"},
                ]
            }
        if "/mailFolders/arch-id/childFolders" in path:
            return {"value": [{"id": "doss-id", "displayName": "Dossiers"}]}
        if "/mailFolders/doss-id/childFolders" in path:
            return {
                "value": [
                    {"id": "st-actifs", "displayName": "Actifs"},
                    {"id": "st-susp", "displayName": "Suspendu"},
                    {"id": "st-sc", "displayName": "Services-conseils"},
                ]
            }
        if "/mailFolders/st-actifs/childFolders" in path:
            return {
                "value": [
                    {
                        "id": "fold-2026-001",
                        "displayName": "2026-001 - Client Test",
                        "childFolderCount": 1,
                    }
                ]
            }
        if "/mailFolders/fold-2026-001/childFolders" in path:
            return {
                "value": [
                    {
                        "id": "fold-2026-001-sub",
                        "displayName": "Sous-dossier",
                        "childFolderCount": 0,
                    }
                ]
            }
        if "/childFolders" in path:
            return {"value": []}
        if path.endswith("/children"):
            return {"value": [{"id": "od-2026-001", "name": "2026-001", "folder": {}}]}
        if "/drive/root:/" in path:
            return {"id": "od-root", "folder": {}}
        raise AssertionError(f"unexpected {path}")

    def fake_get_bytes(path, *, max_bytes, immutable_id=True):
        del max_bytes, immutable_id
        byte_calls.append(path)
        return _pdf(["Aperçu pièce"])

    monkeypatch.setattr(graph_courrier, "courrier_get", fake_get)
    monkeypatch.setattr(graph_courrier, "courrier_get_bytes", fake_get_bytes)

    res = handlers.list_courriels({
        "premier": 0,
        "nombre": 25,
        "provenance": "classes",
        "filtre": "nouveaux",
    })

    assert len(seen_queries) == 1
    assert seen_queries[0][0].endswith("/messages")
    assert seen_queries[0][1]["$filter"] == "receivedDateTime ge 2026-11-18T05:00:00Z"
    assert seen_queries[0][1]["$orderby"] == "receivedDateTime asc"
    assert seen_queries[0][1]["$top"] == 50

    assert res["provenance"] == "classes"
    assert res["filtre"] == "nouveaux"
    assert res["suite"] is False
    assert res["filtre_total"] == 3
    assert [e["id"] for e in res["outlook"]["statuts"]["Actifs"]["dossiers"]] == [
        "fold-2026-001"
    ]
    assert [m["id"] for m in res["messages"]] == [
        "m-recu-2026-001",
        "m-envoi-nested",
        "m-in-actifs-parent",
    ]
    by_id = {m["id"]: m for m in res["messages"]}
    assert by_id["m-recu-2026-001"]["dossier_outlook"] == "2026-001"
    assert by_id["m-recu-2026-001"]["est_envoi"] is False
    assert by_id["m-envoi-nested"]["dossier_outlook"] == "2026-001"
    assert by_id["m-envoi-nested"]["est_envoi"] is True
    assert by_id["m-in-actifs-parent"]["dossier_outlook"] is None
    assert by_id["m-in-actifs-parent"]["est_envoi"] is False

    skipped_cles = {
        courrier_model.compute_cle(imid)
        for imid in (
            "<in-inbox@cabinet.example>",
            "<in-sent@cabinet.example>",
            "<in-deleted@cabinet.example>",
            "<in-arch-root@cabinet.example>",
            "<in-admin@cabinet.example>",
            "<draft@cabinet.example>",
        )
    }
    assert skipped_cles.isdisjoint(seen_cles_read)
    assert len(byte_calls) == 2
    assert all(
        "/m-recu-2026-001/" in p or "/m-envoi-nested/" in p for p in byte_calls
    )

    seen_queries.clear()
    handlers.list_courriels({
        "premier": 0,
        "nombre": 25,
        "provenance": "classes",
        "filtre": "tous",
        "depuis": "2026-11-01",
    })
    assert seen_queries[0][1]["$filter"] == "receivedDateTime ge 2026-11-01T04:00:00Z"

def test_list_courriels_classes_pagination_and_missing_dossiers_folder(monkeypatch):
    install(monkeypatch, courrier_model)
    monkeypatch.setattr(deadlines, "today_mtl", lambda: date(2026, 12, 2))

    def fake_get_page2(path, *, params=None, immutable_id=True, prefer=(), follow_next=True):
        del immutable_id, prefer, follow_next
        if path.endswith("/messages") and params and "$orderby" in params:
            assert params["$skip"] == 50
            return {
                "value": [
                    {
                        "id": "m-outside",
                        "internetMessageId": "<out-p2@cabinet.example>",
                        "parentFolderId": "inbox-id",
                        "isDraft": False,
                        "receivedDateTime": "2026-11-25T15:00:00Z",
                    },
                    {
                        "id": "m-inside-p2",
                        "internetMessageId": "<in-p2@cabinet.example>",
                        "parentFolderId": "fold-2026-002",
                        "isDraft": False,
                        "receivedDateTime": "2026-11-25T16:00:00Z",
                        "from": {"emailAddress": {"name": "Client", "address": "c@ex.com"}},
                        "uniqueBody": {"contentType": "text", "content": "Suite page 2"},
                        "hasAttachments": False,
                    },
                ]
            }
        if path.endswith("/messages") and params and "$filter" in params:
            return {"value": []}
        if path.endswith("/mailFolders"):
            return {"value": [{"id": "arch-id", "displayName": "Archive"}]}
        if "/mailFolders/arch-id/childFolders" in path:
            return {"value": [{"id": "doss-id", "displayName": "Dossiers"}]}
        if "/mailFolders/doss-id/childFolders" in path:
            return {"value": [{"id": "st-actifs", "displayName": "Actifs"}]}
        if "/mailFolders/st-actifs/childFolders" in path:
            return {
                "value": [{"id": "fold-2026-002", "displayName": "2026-002", "childFolderCount": 0}]
            }
        if "/childFolders" in path:
            return {"value": []}
        raise AssertionError(f"unexpected {path}")

    monkeypatch.setattr(graph_courrier, "courrier_get", fake_get_page2)
    res_p2 = handlers.list_courriels({
        "premier": 50,
        "nombre": 10,
        "provenance": "classes",
        "filtre": "nouveaux",
    })
    assert res_p2["outlook"] is None
    assert res_p2["onedrive"] is None
    assert res_p2["suite"] is False
    assert res_p2["prochain"] == 52
    assert [m["id"] for m in res_p2["messages"]] == ["m-inside-p2"]
    assert res_p2["messages"][0]["dossier_outlook"] == "2026-002"

    def fake_get_missing(path, *, params=None, immutable_id=True, prefer=(), follow_next=True):
        del params, immutable_id, prefer, follow_next
        if path.endswith("/mailFolders"):
            return {"value": []}
        if "/drive/root:/" in path:
            return {"id": "od-root", "folder": {}}
        if path.endswith("/children"):
            return {"value": []}
        raise AssertionError(f"unexpected {path}")

    monkeypatch.setattr(graph_courrier, "courrier_get", fake_get_missing)
    res_missing = handlers.list_courriels({
        "premier": 0,
        "nombre": 25,
        "provenance": "classes",
        "filtre": "nouveaux",
    })
    assert res_missing["messages"] == []
    assert res_missing["suite"] is False
    assert res_missing["filtre_total"] == 0
    assert res_missing["prochain"] == 0
    assert any("Archive" in w for w in res_missing["avertissements"])


def test_list_courriels_classes_excludes_dossiers_root_clamps_max_premier_and_bounds_tree(monkeypatch):
    from services import courrier as courrier_service

    install(monkeypatch, courrier_model)
    monkeypatch.setattr(deadlines, "today_mtl", lambda: date(2026, 12, 2))

    nested_calls: list[str] = []

    def fake_get(path, *, params=None, immutable_id=True, prefer=(), follow_next=True):
        del immutable_id, prefer, follow_next
        if path.endswith("/mailFolders/Inbox"):
            return {"id": "inbox-id", "totalItemCount": 1}
        if path.endswith("/mailFolders/Inbox/messages"):
            return {"value": []}
        if path.endswith("/messages") and params and "$orderby" in params:
            skip = int(params.get("$skip", 0))
            if skip == 0:
                return {
                    "value": [
                        {
                            "id": "m-root-dossiers",
                            "internetMessageId": "<root-dossiers@cabinet.example>",
                            "parentFolderId": "doss-id",
                            "isDraft": False,
                            "receivedDateTime": "2026-11-25T14:00:00Z",
                            "from": {"emailAddress": {"name": "Client", "address": "c@ex.com"}},
                            "hasAttachments": False,
                        },
                        {
                            "id": "m-under-actifs",
                            "internetMessageId": "<under-actifs@cabinet.example>",
                            "parentFolderId": "fold-2026-001",
                            "isDraft": False,
                            "receivedDateTime": "2026-11-25T15:00:00Z",
                            "from": {"emailAddress": {"name": "Client", "address": "c@ex.com"}},
                            "uniqueBody": {"contentType": "text", "content": "OK"},
                            "hasAttachments": False,
                        },
                    ]
                }
            # Full page at premier=10000 with more messages remaining
            return {
                "value": [
                    {
                        "id": f"m-cap-{i}",
                        "internetMessageId": f"<cap-{i}@cabinet.example>",
                        "parentFolderId": "fold-2026-001",
                        "isDraft": False,
                        "receivedDateTime": "2026-11-25T16:00:00Z",
                        "from": {"emailAddress": {"name": "Client", "address": "c@ex.com"}},
                        "uniqueBody": {"contentType": "text", "content": "Cap"},
                        "hasAttachments": False,
                    }
                    for i in range(50)
                ]
            }
        if path.endswith("/messages") and params and "$filter" in params:
            return {"value": []}
        if path.endswith("/mailFolders"):
            return {"value": [{"id": "arch-id", "displayName": "Archive"}]}
        if "/mailFolders/arch-id/childFolders" in path:
            return {"value": [{"id": "doss-id", "displayName": "Dossiers"}]}
        if "/mailFolders/doss-id/childFolders" in path:
            return {"value": [{"id": "st-actifs", "displayName": "Actifs"}]}
        if "/mailFolders/st-actifs/childFolders" in path:
            return {
                "value": [
                    {
                        "id": "fold-2026-001",
                        "displayName": "2026-001",
                        "childFolderCount": 2,
                    }
                ]
            }
        if "/mailFolders/fold-2026-001/childFolders" in path:
            nested_calls.append(path)
            return {"value": []}
        if "/childFolders" in path:
            return {"value": []}
        raise AssertionError(f"unexpected {path}")

    monkeypatch.setattr(graph_courrier, "courrier_get", fake_get)

    # 1) Ordinary Inbox inventory skips nested subfolder traversal.
    nested_calls.clear()
    inbox_res = courrier_service.inventorier_courriels(premier=0, nombre=5, provenance="recus")
    assert inbox_res["messages"] == []
    assert nested_calls == []

    # 2) provenance="classes" excludes messages directly in Archive > Dossiers root.
    res_classes = courrier_service.inventorier_courriels(
        premier=0, nombre=10, provenance="classes", filtre="tous"
    )
    assert [m["id"] for m in res_classes["messages"]] == ["m-under-actifs"]
    assert len(nested_calls) == 1

    # 3) At premier=MAX_PREMIER with more items remaining, never advertise prochain > MAX_PREMIER with suite=True.
    res_cap = courrier_service.inventorier_courriels(
        premier=courrier_service.MAX_PREMIER,
        nombre=1,
        provenance="classes",
        filtre="tous",
    )
    assert res_cap["prochain"] <= courrier_service.MAX_PREMIER
    assert res_cap["suite"] is False
    assert any("Plafond de pagination" in w for w in res_cap["avertissements"])

    # 4) Budget exhaustion during nested traversal returns incomplete budget_atteint without scanning.
    ticks = iter([0.0, 30.0, 30.0])
    res_budget = courrier_service.inventorier_courriels(
        premier=0,
        nombre=10,
        provenance="classes",
        filtre="tous",
        budget_secondes=5.0,
        clock=lambda: next(ticks, 30.0),
    )
    assert res_budget["budget_atteint"] is True
    assert res_budget["suite"] is True
    assert res_budget["messages"] == []
    assert res_budget["prochain"] == 0
