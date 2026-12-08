"""Première couverture directe de `_sniff_content_type` (décision 2026-08-11 :
ZIP + .eml + .msg versables) + `_validate_file` + `upload_document` bout-en-bout.

Les deux signatures de conteneur sont ambiguës (PK = tout zip, OLE2 = tout
document composé) : l'extension tranche, et tout couple non prévu est refusé
— fail-closed. `.eml` n'a aucune signature : heuristique d'en-tête RFC 5322
SANS regex (doctrine de linéarité CWE-1333), évaluée en DERNIER pour qu'une
magie réelle gagne toujours sur elle.
"""

import io
import os
import sys
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")

with mock.patch("google.cloud.firestore.Client"):
    import models.document as doc


_DOCX_MIME = (
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
)
_OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 24
_PK = b"\x50\x4b\x03\x04" + b"\x00" * 26


def _sniff(data: bytes, ext: str):
    return doc._sniff_content_type(io.BytesIO(data), ext)


# ── Magies réelles (comportement historique inchangé) ────────────────────


@pytest.mark.parametrize("data,ext,attendu", [
    (b"%PDF-1.7 ...", ".pdf", "application/pdf"),
    (b"\xff\xd8\xff\xe0" + b"\x00" * 8, ".jpg", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n" + b"\x00" * 8, ".png", "image/png"),
    (b"\x49\x49\x2a\x00" + b"\x00" * 8, ".tif", "image/tiff"),
    (b"\x4d\x4d\x00\x2a" + b"\x00" * 8, ".tiff", "image/tiff"),
])
def test_sniff_magies_reelles(data, ext, attendu):
    assert _sniff(data, ext) == attendu


# ── PK (zip) : l'extension tranche ───────────────────────────────────────


def test_sniff_pk_par_extension():
    assert _sniff(_PK, ".docx") == _DOCX_MIME
    assert _sniff(_PK, ".zip") == "application/zip"
    assert _sniff(_PK, ".xlsx") == (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    assert _sniff(_PK, ".pptx") == (
        "application/vnd.openxmlformats-officedocument.presentationml.presentation"
    )
    assert _sniff(_PK, ".odt") == "application/vnd.oasis.opendocument.text"
    assert _sniff(_PK, ".ods") == "application/vnd.oasis.opendocument.spreadsheet"
    assert _sniff(_PK, ".odp") == "application/vnd.oasis.opendocument.presentation"
    # Macro-enabled Office (.docm/.xlsm/.pptm) and unknown ZIPs remain strictly refused.
    assert _sniff(_PK, ".pptm") is None
    assert _sniff(_PK, ".xlsm") is None
    assert _sniff(_PK, ".docm") is None
    assert _sniff(_PK, ".jar") is None
    assert _sniff(_PK, "") is None


def test_sniff_zip_vide_refuse():
    # Une archive VIDE commence PK\x05\x06 (pas PK\x03\x04) — aucune valeur
    # probante, refus délibéré.
    assert _sniff(b"\x50\x4b\x05\x06" + b"\x00" * 18, ".zip") is None


# ── OLE : l'extension tranche ────────────────────────────────────────────


def test_sniff_ole_par_extension():
    assert _sniff(_OLE, ".doc") == "application/msword"
    assert _sniff(_OLE, ".msg") == "application/vnd.ms-outlook"
    assert _sniff(_OLE, ".xls") == "application/vnd.ms-excel"
    assert _sniff(_OLE, ".ppt") == "application/vnd.ms-powerpoint"
    assert _sniff(_OLE, ".pdf") is None


# ── .eml : heuristique d'en-tête, fail-closed ────────────────────────────


@pytest.mark.parametrize("data", [
    b"Return-Path: <a@b.example>\r\nFrom: a@b.example\r\n\r\ncorps",
    b"From: a@b.example\nTo: c@d.example\n\ncorps",
    b"\xef\xbb\xbfDate: Mon, 10 Aug 2026 08:00:00 -0400\r\n\r\nx",  # BOM
])
def test_sniff_eml_accepte(data):
    assert _sniff(data, ".eml") == "message/rfc822"


@pytest.mark.parametrize("data", [
    b"",
    b"\x00\x01\x02\x03 binaire",
    b"bonjour tout le monde, aucun en-tete ici\n",
    b": valeur sans nom\r\n",
    b"From a@b.example Sat Jan  5 09:14:16 2008\n",  # mbox : espace avant ':'
    b"X" * 100 + b": nom d'en-tete trop long (> 77)\n",
])
def test_sniff_eml_fail_closed(data):
    assert _sniff(data, ".eml") is None


def test_sniff_eml_exige_l_extension():
    # La forme d'en-tête seule ne suffit jamais pour .eml : l'extension .eml
    # est requise (un .txt ne sniffe jamais message/rfc822, et .bin est None).
    assert _sniff(b"From: a@b.example\n", ".txt") == "text/plain"
    assert _sniff(b"From: a@b.example\n", ".bin") is None
    assert _sniff(b"From: a@b.example\n", ".pdf") is None


def test_sniff_magie_reelle_gagne_sur_eml():
    # Un PDF renommé .eml sniffe PDF — le contrôle d'accord extension le
    # refusera ensuite dans upload_document, avec le bon message.
    assert _sniff(b"%PDF-1.4 x", ".eml") == "application/pdf"


def test_sniff_repositionne_le_flux():
    # La sonde est passée de 8 à 512 octets — le flux doit toujours être
    # rendu au début (le même objet part ensuite vers upload_from_file).
    flux = io.BytesIO(b"Return-Path: <a@b>\r\n" + b"y" * 4096)
    assert doc._sniff_content_type(flux, ".eml") == "message/rfc822"
    assert flux.tell() == 0


# ── _validate_file : les nouvelles extensions ────────────────────────────


def test_validate_file_nouvelles_extensions():
    for nom in (
        "pieces.zip", "courriel.eml", "message.msg", "classeur.xls",
        "classeur.xlsx", "notes.txt", "tableau.csv", "diapos.ppt",
        "diapos.pptx", "texte.odt", "feuille.ods", "pres.odp", "acte.rtf",
        "notes.md", "photo.heic", "photo.heif", "image.webp", "anim.gif",
        "scan.bmp", "audio.mp3", "memo.m4a", "son.wav", "voix.ogg",
        "lossless.flac", "video.mp4", "clip.mov", "extrait.webm",
        "film.mkv", "capture.avi", "archive.7z", "archive.rar",
    ):
        assert doc._validate_file(nom, 100) == []
    for nom in (
        "classeur.xlsm", "macro.docm", "slides.pptm", "page.html",
        "page.htm", "vecteur.svg", "prog.exe", "script.ps1", "app.js",
    ):
        erreurs = doc._validate_file(nom, 100)
        assert erreurs and "Format" in erreurs[0] and "PDF" in erreurs[0]


# ── upload_document bout-en-bout (stockage + Firestore mockés) ───────────


def _mock_storage(monkeypatch):
    blob = mock.Mock()
    bucket = mock.Mock()
    bucket.blob.return_value = blob
    monkeypatch.setattr(doc.storage, "bucket", lambda: bucket)
    monkeypatch.setattr(
        doc, "db",
        mock.Mock(collection=lambda n: mock.Mock(document=lambda i: mock.Mock())),
    )
    return blob


def test_upload_document_zip_bout_en_bout(monkeypatch):
    blob = _mock_storage(monkeypatch)
    contenu = _PK + b"\x00" * 64
    document, erreurs = doc.upload_document(
        "d1", "2026-001", io.BytesIO(contenu), "pieces.zip",
        len(contenu), {"category": "pièce"}, "u1",
    )
    assert erreurs == []
    assert document["file_type"] == "application/zip"
    assert (
        blob.upload_from_file.call_args.kwargs["content_type"]
        == "application/zip"
    )
    # Revue 2026-08-11 : disposition posée sur l'OBJET, si bien qu'un URL
    # signé sans override de requête sert quand même en pièce jointe.
    assert blob.content_disposition == "attachment"


def test_upload_document_xlsx_bout_en_bout(monkeypatch):
    # Excel (2026-08-13) : sniffé comme conteneur PK désambiguïsé, et servi
    # en pièce jointe seulement (non prévisualisable).
    blob = _mock_storage(monkeypatch)
    contenu = _PK + b"\x00" * 64
    document, erreurs = doc.upload_document(
        "d1", "2026-001", io.BytesIO(contenu), "classeur.xlsx",
        len(contenu), {"category": "pièce"}, "u1",
    )
    assert erreurs == []
    assert document["file_type"] == (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    assert blob.content_disposition == "attachment"


def test_upload_document_eml_bout_en_bout(monkeypatch):
    blob = _mock_storage(monkeypatch)
    contenu = b"From: client@exemple.com\r\nSubject: Piece\r\n\r\nBonjour"
    document, erreurs = doc.upload_document(
        "d1", "2026-001", io.BytesIO(contenu), "courriel.eml",
        len(contenu), {"category": "pièce"}, "u1",
    )
    assert erreurs == []
    assert document["file_type"] == "message/rfc822"
    assert blob.content_disposition == "attachment"


def test_upload_document_refuse_desaccord_extension(monkeypatch):
    blob = _mock_storage(monkeypatch)
    document, erreurs = doc.upload_document(
        "d1", "2026-001", io.BytesIO(_OLE), "piece.pdf",
        len(_OLE), {"category": "pièce"}, "u1",
    )
    assert document is None
    assert erreurs and "aucun format autorisé" in erreurs[0]
    blob.upload_from_file.assert_not_called()


# ── ingest_blob_as_document (copie GCS→GCS — décision 2026-08-12) ────────
# Les octets ne transitent jamais par l'application : validation sur les
# métadonnées + une sonde de 512 octets, copie par rewrite côté GCS.


def _source_blob(octets: bytes, size=None):
    blob = mock.MagicMock()
    blob.size = len(octets) if size is None else size
    blob.download_as_bytes.return_value = octets[:512]
    return blob


def _mock_dest(monkeypatch):
    dest = mock.MagicMock()
    dest.rewrite.return_value = (None, 0, 0)
    bucket = mock.MagicMock()
    bucket.blob.return_value = dest
    monkeypatch.setattr(doc.storage, "bucket", lambda: bucket)
    monkeypatch.setattr(
        doc, "db",
        mock.Mock(collection=lambda n: mock.Mock(document=lambda i: mock.Mock())),
    )
    return dest


def test_ingest_blob_zip(monkeypatch):
    dest = _mock_dest(monkeypatch)
    source = _source_blob(_PK + b"\x00" * 64)
    document, erreurs = doc.ingest_blob_as_document(
        source, "d1", "2026-001", "pieces.zip", {"category": "pièce"}, "u1",
    )
    assert erreurs == []
    assert document["file_type"] == "application/zip"
    assert document["file_size"] == source.size
    # Sonde bornée — jamais le corps entier.
    source.download_as_bytes.assert_called_once_with(start=0, end=511)
    # Création SEULEMENT (lot 2A, T1) : une destination qui existe déjà
    # n'est jamais écrasée — changé délibérément, le rewrite n'avait pas
    # de précondition.
    dest.rewrite.assert_called_once_with(source, if_generation_match=0)
    # La destination porte le type SNIFFÉ (jamais le déclaré de la source)
    # + la discipline attachment des types non prévisualisables.
    assert dest.content_type == "application/zip"
    assert dest.content_disposition == "attachment"
    dest.patch.assert_called_once()


def test_ingest_blob_boucle_de_rewrite(monkeypatch):
    # Un objet volumineux exige plusieurs passes de rewrite (jeton).
    dest = _mock_dest(monkeypatch)
    dest.rewrite.side_effect = [("jeton", 0, 0), (None, 0, 0)]
    source = _source_blob(_PK + b"\x00" * 64, size=150 * 1024 * 1024)
    document, erreurs = doc.ingest_blob_as_document(
        source, "d1", "2026-001", "pieces.zip", {"category": "pièce"}, "u1",
    )
    assert erreurs == []
    assert document["file_size"] == 150 * 1024 * 1024
    assert dest.rewrite.call_count == 2
    assert dest.rewrite.call_args_list[1].kwargs.get("token") == "jeton"
    # La continuation répète la précondition de la première passe.
    assert all(c.kwargs.get("if_generation_match") == 0
               for c in dest.rewrite.call_args_list)


def test_ingest_blob_refuse_plus_de_200_mo(monkeypatch):
    dest = _mock_dest(monkeypatch)
    source = _source_blob(_PK, size=201 * 1024 * 1024)
    document, erreurs = doc.ingest_blob_as_document(
        source, "d1", "2026-001", "pieces.zip", {"category": "pièce"}, "u1",
    )
    assert document is None
    assert erreurs and "200 Mo" in erreurs[0]
    dest.rewrite.assert_not_called()


def test_ingest_blob_refuse_mauvais_contenu(monkeypatch):
    dest = _mock_dest(monkeypatch)
    source = _source_blob(_OLE)          # OLE nommé .pdf → sniff None
    document, erreurs = doc.ingest_blob_as_document(
        source, "d1", "2026-001", "piece.pdf", {"category": "pièce"}, "u1",
    )
    assert document is None
    assert erreurs and "aucun format autorisé" in erreurs[0]
    dest.rewrite.assert_not_called()


def test_ingest_blob_pdf_sans_disposition(monkeypatch):
    # Un type prévisualisable ne reçoit PAS l'attachment forcé.
    dest = _mock_dest(monkeypatch)
    source = _source_blob(b"%PDF-1.7 contenu")
    document, erreurs = doc.ingest_blob_as_document(
        source, "d1", "2026-001", "piece.pdf", {"category": "pièce"}, "u1",
    )
    assert erreurs == []
    assert dest.content_type == "application/pdf"
    assert dest.content_disposition != "attachment"


@pytest.mark.parametrize("ext,expected_mime,data", [
    (".txt", "text/plain", "Notes d'audience Québec\r\n".encode("utf-8")),
    (".txt", "text/plain", b"\xef\xbb\xbfAvec BOM\n"),
    (".csv", "text/csv", "col1;col2\nÉté;12,50\n".encode("cp1252")),
    (".txt", "text/plain", ("a" * 511 + "é").encode("utf-8")[:512]),
])
def test_sniff_txt_et_csv_acceptes(ext, expected_mime, data):
    assert _sniff(data, ext) == expected_mime


@pytest.mark.parametrize("data", [
    b"",
    b"\xef\xbb\xbf",
    b"abc\x00def",
    b"abc\x07bip",
    b"abc\x7fdel",
    b"%PDF-1.7 faux txt",
    _PK + b"zip",
    b"\xff\x81\xfe\xfd",
])
def test_sniff_txt_et_csv_refusent_binaire_et_magie(data):
    assert _sniff(data, ".txt") not in ("text/plain", "text/csv")
    assert _sniff(data, ".csv") not in ("text/plain", "text/csv")


def test_upload_et_ingest_txt_csv_attachment_only(monkeypatch):
    blob = _mock_storage(monkeypatch)
    contenu = "col1,col2\nvaleur,12\n".encode("utf-8")
    document, erreurs = doc.upload_document(
        "d1", "2026-001", io.BytesIO(contenu), "rapport.csv",
        len(contenu), {"category": "pièce"}, "u1",
    )
    assert erreurs == []
    assert document["file_type"] == "text/csv"
    assert blob.content_disposition == "attachment"
    assert doc.get_file_icon("text/csv") == "sheet"
    assert doc.get_file_icon("text/plain") == "file"

    dest = _mock_dest(monkeypatch)
    source = _source_blob("Résumé simple.\r\n".encode("utf-8"))
    ingested, errs2 = doc.ingest_blob_as_document(
        source, "d1", "2026-001", "notes.txt", {"category": "autre"}, "u1",
    )
    assert errs2 == []
    assert ingested["file_type"] == "text/plain"
    assert dest.content_type == "text/plain"
    assert dest.content_disposition == "attachment"


# ── Widened safe inert types (2026-12, 39 extensions total) ──────────────


def test_portail_and_athena_allowed_extensions_aligned():
    from client.config import PORTAIL_EXTENSIONS

    assert len(doc.ALLOWED_EXTENSIONS) == 39
    assert {f".{ext}" for ext in PORTAIL_EXTENSIONS} == set(doc.ALLOWED_EXTENSIONS)


@pytest.mark.parametrize("ext,magic,expected_mime", [
    (".ppt", _OLE, "application/vnd.ms-powerpoint"),
    (".pptx", _PK, "application/vnd.openxmlformats-officedocument.presentationml.presentation"),
    (".odt", _PK, "application/vnd.oasis.opendocument.text"),
    (".ods", _PK, "application/vnd.oasis.opendocument.spreadsheet"),
    (".odp", _PK, "application/vnd.oasis.opendocument.presentation"),
    (".rtf", b"{\\rtf1\\ansi\\deff0 Bonjour}", "application/rtf"),
    (".md", b"# Titre\n\nParagraphe Markdown.\n", "text/markdown"),
    (".heic", b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00heicmif1", "image/heic"),
    (".heif", b"\x00\x00\x00\x18ftypmif1\x00\x00\x00\x00mif1heic", "image/heif"),
    (".webp", b"RIFF\x24\x00\x00\x00WEBPVP8 ", "image/webp"),
    (".gif", b"GIF89a\x01\x00\x01\x00\x00", "image/gif"),
    (
        ".bmp",
        b"BM"
        + (70).to_bytes(4, "little")
        + b"\x00\x00\x00\x00"
        + (54).to_bytes(4, "little")
        + (40).to_bytes(4, "little")
        + b"\x01\x00\x00\x00\x01\x00\x00\x00\x01\x00\x18\x00"
        + b"\x00" * 24,
        "image/bmp",
    ),
    (".mp3", b"ID3\x04\x00\x00\x00\x00\x00\x00", "audio/mpeg"),
    (".mp3", b"\xff\xfb\x90\x64" + b"\x00" * 16, "audio/mpeg"),
    (".m4a", b"\x00\x00\x00\x18ftypM4A \x00\x00\x00\x00M4A isom", "audio/mp4"),
    (".wav", b"RIFF\x24\x00\x00\x00WAVEfmt ", "audio/wav"),
    (".ogg", b"OggS\x00\x02\x00\x00\x00\x00\x00\x00\x00\x00", "audio/ogg"),
    (".flac", b"fLaC\x00\x00\x00\x22" + b"\x00" * 16, "audio/flac"),
    (".mp4", b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2", "video/mp4"),
    (".mov", b"\x00\x00\x00\x14ftypqt  \x20\x05\x03\x00qt  ", "video/quicktime"),
    (".mov", b"\x00\x00\x00\x20moov\x00\x00\x00\x00", "video/quicktime"),
    (".webm", b"\x1a\x45\xdf\xa3\x93\x42\x82\x84webm", "video/webm"),
    (".mkv", b"\x1a\x45\xdf\xa3\x93\x42\x82\x88matroska", "video/x-matroska"),
    (".avi", b"RIFF\x24\x00\x00\x00AVI LIST", "video/x-msvideo"),
    (".7z", b"7z\xbc\xaf\x27\x1c\x00\x04" + b"\x00" * 16, "application/x-7z-compressed"),
    (".rar", b"Rar!\x1a\x07\x00" + b"\x00" * 16, "application/vnd.rar"),
    (".rar", b"Rar!\x1a\x07\x01\x00" + b"\x00" * 16, "application/vnd.rar"),
])
def test_sniff_24_nouveaux_formats_surs(ext, magic, expected_mime):
    assert _sniff(magic, ext) == expected_mime
    assert doc.get_file_icon(expected_mime) in {
        "pdf", "word", "sheet", "image", "archive", "mail", "file"
    }


def test_sniff_nouveaux_formats_refus_usurpation_et_extensions_dangereuses():
    # Binary magic spoofed as text/markdown must still refuse
    assert _sniff(b"%PDF-1.7", ".md") == "application/pdf"
    assert _sniff(b"RIFF\x24\x00\x00\x00XXXX", ".wav") is None
    assert _sniff(b"ID3\x04\x00\x00", ".wav") == "audio/mpeg"
    # Plain text containing "ftyp" at offset 4 must not spoof ISO-BMFF.
    assert _sniff(b"Noteftyp: bonjour\n", ".txt") == "text/plain"
    # Plain CSV/text starting with "BM" (e.g. BMO bank statements) must not sniff as BMP.
    assert _sniff(b"BMO,Compte,Solde\n2026-04-01,Courant,1000.00\n", ".csv") == "text/csv"
    assert _sniff(b"BMO releve mensuel du compte\n", ".txt") == "text/plain"
    assert _sniff(b"BM123456789012345678", ".bmp") is None
    # Active/dangerous formats remain rejected
    for blocked in (".html", ".htm", ".svg", ".docm", ".xlsm", ".pptm", ".exe", ".ps1", ".js"):
        assert blocked not in doc.ALLOWED_EXTENSIONS
    assert "image/heic" in doc._ATTACHMENT_ONLY_TYPES
    assert "video/mp4" in doc._ATTACHMENT_ONLY_TYPES
    assert "application/rtf" in doc._ATTACHMENT_ONLY_TYPES
    assert "image/webp" not in doc._ATTACHMENT_ONLY_TYPES
