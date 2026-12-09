"""Tests des réglages d'intégration (settings/integrations) : mappage dérivé depuis
Config, distinction absent/illisible et partage exact du pliage avec graph_calendrier."""

import ast
import io
import os
import sys
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")

with mock.patch("google.cloud.firestore.Client"):
    from config import Config
    from models import integrations as I
    from models.hearing import VALID_HEARING_TYPES_EXTRAJUDICIAIRE
    from utils import integrations_defaults as D

_ROOT = Path(__file__).resolve().parents[2]


# Fake store enforcing Firestore dict/list constraints (unlike MagicMock).

class _Snap:
    def __init__(self, data):
        self._data = data
        self.exists = data is not None

    def to_dict(self):
        return self._data


class _Doc:
    def __init__(self, store, key):
        self._store, self._key = store, key

    def get(self):
        if self._store.get("__raise__"):
            raise RuntimeError("firestore down")
        return _Snap(self._store.get(self._key))

    def set(self, payload):
        if self._store.get("__raise_write__"):
            raise RuntimeError("firestore down")
        for k, v in payload.items():
            if isinstance(v, tuple):
                raise TypeError(
                    f"Firestore refuse un tuple ({k}) — il faut une liste"
                )
        self._store[self._key] = dict(payload)


class _Coll:
    def __init__(self, store):
        self._store = store

    def document(self, key):
        return _Doc(self._store, key)


class _DB:
    def __init__(self, store):
        self._store = store

    def collection(self, _name):
        return _Coll(self._store)


@pytest.fixture()
def store(monkeypatch):
    st: dict = {}
    monkeypatch.setattr(I, "db", _DB(st), raising=True)
    return st


def _valid(**over) -> dict:
    base = {
        "bookings_subject_keywords": ("Consultation", "Rencontre"),
        "bookings_type_par_mot_cle": {
            "consultation": "consultation",
            "rencontre": "rencontre",
        },
        "bookings_type_defaut": "consultation",
        "bookings_sync_lookahead_days": 90,
        "bookings_sync_lookback_days": 1,
        "bookings_debug_payload": False,
        "miroir_outlook_lookahead_days": 365,
        "miroir_outlook_lookback_days": 30,
        "graph_sender_name": "Poirier Lavoie, avocat",
    }
    base.update(over)
    return base


def test_every_field_maps_to_a_real_config_attribute():
    for name in I._FIELDS:
        assert hasattr(Config, name.upper()), f"Config.{name.upper()} absent"


def test_the_nine_four_line_is_exhaustive_and_disjoint():
    editable = set(D.EDITABLE_FIELDS)
    deploy = set(D.DEPLOY_ONLY_FIELDS)
    kill = set(D.KILL_SWITCHES)
    assert len(editable) == 9
    assert len(deploy) == 11
    assert not editable & deploy
    assert not editable & kill
    assert not deploy & kill
    for name in deploy | kill:
        assert hasattr(Config, name.upper()), f"Config.{name.upper()} absent"


def test_the_two_classmethod_inputs_are_all_deploy_only():
    """Config n'est jamais instancié : les clés de graph/bookings/teams restent des constantes de classe."""
    inputs = {
        "graph_tenant_id", "graph_client_id", "graph_client_secret",
        "graph_sender_upn", "bookings_juriste_upn",
        "bookings_juriste_object_id",
    }
    assert not inputs & set(D.EDITABLE_FIELDS)


def test_seed_reproduces_config():
    seed = I._seed_from_config()
    assert set(seed) == set(I._FIELDS)
    for name in I._FIELDS:
        assert seed[name] == getattr(Config, name.upper())


def test_absent_document_seeds_and_says_absent(store):
    rec, prov = I.get_integrations_state()
    assert prov == "absent"
    assert rec["bookings_type_defaut"] == Config.BOOKINGS_TYPE_DEFAUT


def test_unreadable_store_seeds_and_says_unreadable(store):
    store["__raise__"] = True
    rec, prov = I.get_integrations_state()
    assert prov == "unreadable"
    assert rec["bookings_subject_keywords"] == Config.BOOKINGS_SUBJECT_KEYWORDS


def test_a_non_mapping_payload_is_unreadable_not_ok(store):
    """Un instantané MagicMock non-dict se lit ILLISIBLE, jamais ok."""
    store["integrations"] = ["pas", "un", "mapping"]
    rec, prov = I.get_integrations_state()
    assert prov == "unreadable"
    assert isinstance(rec, dict)


def test_absent_is_not_confused_with_unreadable(store):
    _, absent = I.get_integrations_state()
    store["__raise__"] = True
    _, unreadable = I.get_integrations_state()
    assert absent == "absent"
    assert unreadable == "unreadable"
    assert absent != unreadable


def test_write_then_read_round_trips(store):
    doc, errors = I.update_integrations(_valid())
    assert errors == []
    rec, prov = I.get_integrations_state()
    assert prov == "store"
    assert rec["bookings_subject_keywords"] == ("Consultation", "Rencontre")
    assert rec["miroir_outlook_lookahead_days"] == 365


def test_keywords_are_stored_as_a_list_never_a_tuple(store):
    _, errors = I.update_integrations(_valid())
    assert errors == []
    assert isinstance(store["integrations"]["bookings_subject_keywords"], list)


def test_write_is_REFUSED_while_the_store_is_unreadable(store):
    """Refuser toute écriture quand le document existant est illisible."""
    store["__raise__"] = True
    doc, errors = I.update_integrations(_valid())
    assert doc is None
    assert any("illisible" in e for e in errors)
    assert "integrations" not in store


def test_a_cleared_display_name_stays_cleared(store):
    I.update_integrations(_valid(graph_sender_name="Cabinet"))
    I.update_integrations(_valid(graph_sender_name=""))
    rec, _ = I.get_integrations_state()
    assert rec["graph_sender_name"] == ""


def test_normalize_is_presence_gated(store):
    """La normalisation est régie par présence : aucune clé absente n'est injectée."""
    partial = {"graph_sender_name": "X"}
    out = I._normalize(dict(partial))
    assert set(out) == {"graph_sender_name"}


def test_a_partial_save_keeps_the_other_stored_values(store):
    I.update_integrations(_valid(miroir_outlook_lookback_days=45))
    doc, errors = I.update_integrations({"graph_sender_name": "Autre"})
    assert errors == []
    assert doc["miroir_outlook_lookback_days"] == 45
    assert doc["graph_sender_name"] == "Autre"


@pytest.mark.parametrize("raw", ["", " , ", ",,", "   "])
def test_an_empty_keyword_set_is_refused(store, raw):
    doc, errors = I.update_integrations(
        _valid(bookings_subject_keywords=D.parse_keywords(raw))
    )
    assert doc is None
    assert any("mot-clé" in e for e in errors)
    assert "integrations" not in store


def test_the_refusal_names_the_consequence(store):
    _, errors = I.update_integrations(_valid(bookings_subject_keywords=()))
    joined = " ".join(errors)
    assert "annulées côté client" in joined


def test_a_keyword_containing_a_comma_is_refused(store):
    doc, errors = I.update_integrations(
        _valid(bookings_subject_keywords=("Consultation, longue",))
    )
    assert doc is None
    assert any("virgule" in e for e in errors)


@pytest.mark.parametrize(
    "field,bad",
    [
        ("bookings_sync_lookahead_days", 0),
        ("bookings_sync_lookahead_days", 1826),
        ("miroir_outlook_lookahead_days", 0),
        ("miroir_outlook_lookahead_days", 99999),
        ("bookings_sync_lookback_days", -1),
        ("miroir_outlook_lookback_days", 366),
    ],
)
def test_day_counts_are_range_checked(store, field, bad):
    doc, errors = I.update_integrations(_valid(**{field: bad}))
    assert doc is None
    assert any(field in e for e in errors)


def test_a_lookahead_of_zero_is_refused_not_accepted(store):
    doc, _ = I.update_integrations(_valid(miroir_outlook_lookahead_days=0))
    assert doc is None


def test_a_judiciaire_type_is_refused_in_the_map(store):
    doc, errors = I.update_integrations(
        _valid(bookings_type_par_mot_cle={"consultation": "audience"})
    )
    assert doc is None
    assert any("extrajudiciaire" in e for e in errors)


def test_a_judiciaire_default_type_is_refused(store):
    doc, errors = I.update_integrations(_valid(bookings_type_defaut="instruction"))
    assert doc is None
    assert any("extrajudiciaire" in e for e in errors)


def test_an_empty_default_type_is_refused(store):
    doc, errors = I.update_integrations(_valid(bookings_type_defaut=""))
    assert doc is None
    assert any("défaut" in e for e in errors)


def test_every_extrajudiciaire_type_is_accepted(store):
    for t in VALID_HEARING_TYPES_EXTRAJUDICIAIRE:
        doc, errors = I.update_integrations(_valid(bookings_type_defaut=t))
        assert errors == [], f"{t} refusé : {errors}"


def test_map_keys_are_folded_with_the_predicate_fold(store):
    doc, errors = I.update_integrations(
        _valid(bookings_type_par_mot_cle={"Médiation": "rencontre"})
    )
    assert errors == []
    assert "mediation" in doc["bookings_type_par_mot_cle"]


def test_the_fold_is_the_one_the_predicate_uses():
    """graph_calendrier._plier et la carte stockée doivent partager la même fonction de pliage."""
    from utils import graph_calendrier as gc
    assert gc._plier is D.plier


def test_the_fold_is_NOT_the_rapprochement_fold():
    """Le pliage d'intégration est distinct de celui de rapprochement (qui enlève la ponctuation)."""
    from utils import rapprochement as R
    assert R._plier("Béton-Nord inc.") != D.plier("Béton-Nord inc.")


def test_nfc_and_nfd_fold_to_the_same_key():
    assert D.plier("Réunion") == D.plier("Réunion")


def test_an_unmapped_keyword_warns_but_does_not_refuse(store):
    doc, errors = I.update_integrations(
        _valid(
            bookings_subject_keywords=("Consultation", "Médiation"),
            bookings_type_par_mot_cle={"consultation": "consultation"},
        )
    )
    assert errors == []
    assert I.unmapped_keywords(doc) == ["Médiation"]


def test_a_fully_mapped_record_warns_about_nothing(store):
    doc, _ = I.update_integrations(_valid())
    assert I.unmapped_keywords(doc) == []


def test_changed_field_names_returns_names_only():
    before = _valid()
    after = _valid(graph_sender_name="Autre", miroir_outlook_lookback_days=45)
    names = I.changed_field_names(before, after)
    assert names == ["graph_sender_name", "miroir_outlook_lookback_days"]
    for n in names:
        assert "Autre" not in n


def test_integrations_defaults_imports_only_stdlib():
    """integrations_defaults reste limité à la stdlib afin que config.py puisse l'importer sans Firestore."""
    src = io.open(_ROOT / "utils" / "integrations_defaults.py", encoding="utf-8").read()
    tree = ast.parse(src)
    mods: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                mods.add(node.module.split(".")[0])
    forbidden = mods & {"models", "config", "flask", "google", "security"}
    assert not forbidden, f"imports interdits : {forbidden}"
    assert mods <= {"unicodedata", "typing", "re"}, mods


def test_defaults_cover_every_editable_field():
    assert set(D.DEFAULTS) == set(D.EDITABLE_FIELDS)


def test_blank_never_yields_a_zero_day_count():
    for key in D.JOURS_FIELDS:
        low, _ = D.JOURS_BORNES[key]
        assert I._BLANK[key] >= low >= 0
        assert I._BLANK[key] > 0 or low == 0


def test_keyword_round_trip():
    raw = "Consultation, Rencontre"
    assert D.format_keywords(D.parse_keywords(raw)) == raw


def test_type_map_round_trip():
    raw = "consultation = consultation\nrencontre = rencontre"
    assert D.format_type_map(D.parse_type_map(raw)) == raw


def test_a_type_map_line_without_equals_is_skipped_not_guessed():
    assert D.parse_type_map("consultation\nrencontre = rencontre") == {
        "rencontre": "rencontre"
    }


def test_parse_int_refuses_a_bool():
    assert D.parse_int(True, 90) == 90
    assert D.parse_int("45", 90) == 45
    assert D.parse_int("bruit", 90) == 90
