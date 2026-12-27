"""Tests purs de deployment_inventory et deployment_report : tables partagées,
recettes gcloud, complétude des secrets/env et cohérence documentaire."""

import ast
import io
import os
import pathlib
import re
import sys

import pytest

_ATHENA = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_ROOT = os.path.dirname(_ATHENA)
sys.path.insert(0, _ATHENA)

from utils.deployment_inventory import (  # noqa: E402
    APPENGINE_INTERNAL_CIDR,
    API_SERVICES,
    FAIL_OPEN_ENV,
    OWNER_FINGERPRINT_RE,
    ORIGIN_EXTERNAL,
    ORIGIN_GENERATED,
    ORIGIN_PASSWORD,
    OWNER_LITERALS,
    PHASE_ORDER,
    PORTAIL_BUCKET_SUFFIX,
    PORTAIL_DB_NAME,
    PORTAIL_QUEUE_NAME,
    QUARANTINE_LIFECYCLE,
    REQUIRED_APIS,
    REQUIRED_ENV,
    SCAN_FILES,
    SECRET_BACKED_ENV,
    SECRETS,
    RESOURCES,
    SECRET_IDS,
    SHAPE_FAIL,
    SHAPE_WARN,
    WRITABLE_SECRET_IDS,
    expected_length_fr,
    gcloud_recipe,
    provisioning_plan,
    secret_by_id,
    services_enable_block,
    stray_whitespace,
)
from utils.deployment_report import (  # noqa: E402
    FAIL,
    OK,
    WARN,
    Report,
    render_json,
    render_text,
)

_STDLIB_OK = {"re", "dataclasses", "typing", "enum"}


def _top_level_imports(rel_path: str) -> set:
    tree = ast.parse(io.open(os.path.join(_ATHENA, rel_path), encoding="utf-8").read())
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module.split(".")[0])
    return names


@pytest.mark.parametrize(
    "module", ["utils/deployment_inventory.py", "utils/deployment_report.py"]
)
def test_the_shared_modules_import_only_the_standard_library(module):
    extra = _top_level_imports(module) - _STDLIB_OK
    assert not extra, f"{module} importe hors stdlib : {sorted(extra)}"


def test_the_inventory_calls_no_builtin_open():
    """Vérifie par l'AST qu'aucune fonction n'appelle open()."""
    tree = ast.parse(
        io.open(os.path.join(_ATHENA, "utils", "deployment_inventory.py"),
                encoding="utf-8").read()
    )
    appels = [
        node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    ]
    assert "open" not in appels
    assert "eval" not in appels and "exec" not in appels


def test_there_are_six_secrets_not_four():
    assert len(SECRETS) == 9
    assert set(SECRET_IDS) == {
        "flask-secret-key",
        "portail-secret-key",
        "firebase-api-key",
        "dav-password-hash",
        "cf-origin-secret",
        "graph-client-secret",
        "courrier-graph-client-secret",
        "supernote-cf-access-secret",
        "supernote-api-key",
    }


def test_secret_ids_are_unique():
    assert len(set(SECRET_IDS)) == len(SECRET_IDS)


def test_the_two_hard_secrets_are_required():
    assert secret_by_id("flask-secret-key").required
    assert secret_by_id("portail-secret-key").required


def test_exactly_four_secrets_are_writable():
    assert set(WRITABLE_SECRET_IDS) == {
        "firebase-api-key",
        "dav-password-hash",
        "cf-origin-secret",
        "graph-client-secret",
        "courrier-graph-client-secret",
        "supernote-cf-access-secret",
        "supernote-api-key",
    }


@pytest.mark.parametrize("sid", ["flask-secret-key", "portail-secret-key"])
def test_the_refused_secrets_carry_their_reason(sid):
    secret = secret_by_id(sid)
    assert secret.writable is False
    assert len(secret.refusal) > 80


def test_every_secret_names_its_consequence():
    for secret in SECRETS:
        assert secret.consequence.strip(), secret.secret_id
        assert secret.label.strip(), secret.secret_id


def test_a_real_bcrypt_hash_is_accepted():
    import bcrypt

    shape = secret_by_id("dav-password-hash").shape
    for _ in range(3):
        assert shape(bcrypt.hashpw(b"mot-de-passe", bcrypt.gensalt()).decode()) is None


def test_a_bcrypt_hash_with_a_trailing_newline_is_refused():
    """Utiliser \\Z plutôt que $ pour refuser un saut de ligne final sur une empreinte bcrypt."""
    import bcrypt

    shape = secret_by_id("dav-password-hash").shape
    bon = bcrypt.hashpw(b"x", bcrypt.gensalt()).decode()
    assert shape(bon) is None
    for suffixe in ("\n", "\r\n", " ", "\t"):
        assert shape(bon + suffixe), repr(suffixe)


@pytest.mark.parametrize(
    "mauvais", ["motdepasse", "", "$2b$12$trop-court", "x" * 60]
)
def test_a_non_bcrypt_value_is_refused(mauvais):
    assert secret_by_id("dav-password-hash").shape(mauvais)


def test_the_bcrypt_error_never_echoes_the_value():
    err = secret_by_id("dav-password-hash").shape("SENTINELLE-SECRETE")
    assert err and "SENTINELLE-SECRETE" not in err.message


def test_a_bcrypt_cost_written_in_unicode_digits_is_refused():
    """Refuser les chiffres Unicode (re.ASCII sur \\d) dans les coûts bcrypt."""
    faux = "$2b$" + "\u0661\u0662" + "$" + "a" * 53
    assert len(faux) == 60, "le cas ne vaut que s'il a la BONNE longueur"
    verdict = secret_by_id("dav-password-hash").shape(faux)
    assert verdict and verdict.severity == SHAPE_FAIL


def _origine():
    return secret_by_id("cf-origin-secret").shape


def test_twenty_real_tokens_are_accepted():
    import secrets

    shape = _origine()
    for _ in range(20):
        assert shape(secrets.token_urlsafe(32)) is None


@pytest.mark.parametrize(
    "mauvais,pourquoi",
    [
        ("é", "lettre accentuée"),
        ("\u2019", "apostrophe typographique (Word)"),
        ("\u00a0", "espace insécable"),
        ("\u200b", "espace de largeur nulle"),
    ],
)
def test_a_non_ascii_character_FAILS_because_it_is_a_500_storm(mauvais, pourquoi):
    """Un caractère non-ASCII fait lever hmac.compare_digest (TypeError -> 500)."""
    valeur = "a" * 42 + mauvais
    verdict = _origine()(valeur)
    assert verdict and verdict.severity == SHAPE_FAIL, pourquoi


@pytest.mark.parametrize("mauvais", ["\x00", "\n", "\x1f", "\x7f"])
def test_a_control_character_FAILS_because_a_header_cannot_carry_it(mauvais):
    """Un caractère de contrôle intérieur rend l'en-tête HTTP intransmissible."""
    verdict = _origine()("a" * 20 + mauvais + "b" * 21)
    assert verdict and verdict.severity == SHAPE_FAIL


def test_an_interior_space_WARNS_rather_than_FAILS():
    """Une espace intérieure reste valide (WARN mais pas FAIL)."""
    verdict = _origine()("a" * 21 + " " + "b" * 21)
    assert verdict and verdict.severity == SHAPE_WARN
    assert "espace" in verdict.message


def test_standard_base64_WARNS_rather_than_FAILS():
    verdict = _origine()("a" * 40 + "+/=")
    assert verdict and verdict.severity == SHAPE_WARN


def test_a_length_outside_the_bounds_still_FAILS():
    assert _origine()("court").severity == SHAPE_FAIL
    assert _origine()("a" * 129).severity == SHAPE_FAIL


def test_no_token_verdict_ever_echoes_the_value():
    for valeur in ("SENTINELLE\u2019SECRETE", "SENTINELLE SECRETE" + "a" * 25,
                   "SENTINELLE\x00SECRETE" + "a" * 22, "SENTINELLE"):
        verdict = _origine()(valeur)
        assert verdict, valeur
        assert "SENTINELLE" not in verdict.message, verdict.message


def test_a_clean_value_has_no_stray_whitespace():
    assert stray_whitespace("abc123") is None
    assert stray_whitespace("") is None


@pytest.mark.parametrize(
    "value,cote",
    [("abc\n", "fin"), ("abc ", "fin"), (" abc", "début"), ("\tabc", "début")],
)
def test_stray_whitespace_names_the_side(value, cote):
    message = stray_whitespace(value)
    assert message and cote in message


def test_stray_whitespace_reports_both_sides():
    message = stray_whitespace(" abc\n")
    assert message and "début" in message and "fin" in message


def test_stray_whitespace_never_echoes_the_value():
    message = stray_whitespace("SENTINELLE\n")
    assert message and "SENTINELLE" not in message



def _lignes_de_recette():
    for sid in SECRET_IDS:
        for commentaire, commande in gcloud_recipe(sid, "projet-essai"):
            yield sid, commentaire, commande


def _lignes_d_ecriture():
    for sid, _c, commande in _lignes_de_recette():
        if "secrets versions add" in commande:
            yield sid, commande


def test_every_secret_has_a_recipe():
    for sid in SECRET_IDS:
        assert gcloud_recipe(sid, "p"), sid


def test_every_write_line_pipes_from_a_newline_free_producer():
    """Utiliser printf '%s' ou sys.stdout.write sans saut de ligne (gcloud stocke verbatim)."""
    for sid, commande in _lignes_d_ecriture():
        assert ("printf '%s'" in commande) or ("sys.stdout.write" in commande), sid
        assert "echo " not in commande, sid
        assert "print(" not in commande, sid
        assert "<<" not in commande, sid


def test_no_command_anywhere_uses_echo_or_a_heredoc():
    for sid, _c, commande in _lignes_de_recette():
        assert "echo " not in commande, (sid, commande)
        assert "<<" not in commande, (sid, commande)


def test_every_write_line_uses_data_file_and_never_data_equals():
    for sid, commande in _lignes_d_ecriture():
        assert "--data-file=-" in commande, sid
        assert "--data=" not in commande, sid


def test_every_write_line_adds_a_VERSION_never_creates_a_secret():
    for sid, commande in _lignes_d_ecriture():
        assert "secrets versions add" in commande, sid
    for sid, _c, commande in _lignes_de_recette():
        assert "secrets create" not in commande, sid


def test_every_recipe_reads_the_stored_value_back():
    """Chaque recette relit la valeur stockée après écriture."""
    for sid in SECRET_IDS:
        commandes = [c for _c, c in gcloud_recipe(sid, "p")]
        relectures = [c for c in commandes if "versions access" in c]
        assert relectures, sid
        for c in relectures:
            assert "wc -c" in c, sid
            assert "versions access latest" not in c, (
                sid, "la relecture vise `latest` au lieu de la version écrite"
            )
            assert "$VERSION" in c, (sid, "la version écrite n'est pas relue")


def test_every_recipe_lets_the_SHELL_compare_rather_than_the_eye():
    """Le shell compare automatiquement la longueur attendue après lecture."""
    for sid in SECRET_IDS:
        commandes = [c for _c, c in gcloud_recipe(sid, "p")]
        ecritures = [c for c in commandes if "versions add" in c]
        assert len(ecritures) == 1, sid
        ecriture = ecritures[0]

        assert "wc -c" in ecriture, (sid, "l'écriture ne mesure rien")
        assert "if [" in ecriture, (sid, "l'écriture n'est pas gardée")
        i_if = ecriture.index("if [")
        i_add = ecriture.index("versions add")
        assert i_if < i_add, (sid, "l'écriture précède sa propre garde")
        i_else = ecriture.index("else")
        assert i_add < i_else, (sid, "l'écriture est dans la branche d'échec")
        assert "ANNULÉE" in ecriture, (sid, "l'échec ne se nomme pas")


def test_the_written_version_is_CAPTURED_so_the_readback_can_target_it():
    """Capturer la version écrite pour éviter que latest masque un échec d'écriture."""
    for sid in SECRET_IDS:
        ecriture = next(
            c for _c, c in gcloud_recipe(sid, "p") if "versions add" in c
        )
        assert "VERSION=$(" in ecriture, (sid, "la version n'est pas capturée")
        assert "--format='value(name)'" in ecriture, sid
        assert 'VERSION=""' in ecriture, (
            sid, "un échec laisse VERSION d'une exécution antérieure"
        )


def test_the_shell_bounds_are_DERIVED_from_the_same_Shape_that_judges_the_value():
    """Dériver les bornes shell depuis Shape pour garantir l'alignement."""
    for secret in SECRETS:
        if secret.shape is None:
            continue
        lo, hi = secret.shape.minimum, secret.shape.maximum
        texte = " ".join(c for _c, c in gcloud_recipe(secret.secret_id, "p"))
        if lo == hi:
            assert f'-eq {lo}' in texte, secret.secret_id
        else:
            assert f'-ge {lo}' in texte and f'-le {hi}' in texte, secret.secret_id


def test_the_dav_recipe_never_puts_a_password_on_the_command_line():
    commandes = " ".join(c for _c, c in gcloud_recipe("dav-password-hash", "p"))
    assert "getpass" in commandes
    assert "YOUR_DAV_PASSWORD" not in commandes
    assert "hashpw(b'" not in commandes


def test_no_recipe_invokes_an_interpreter_BY_NAME():
    """Passer par $PY résolu par sonde d'exécution (python3 sur Windows peut ouvrir le Microsoft Store)."""
    for sid in SECRET_IDS:
        for _c, commande in gcloud_recipe(sid, "p"):
            for nom in ("python3 -c", "python -c", "py -c",
                        "python3 -m", "python -m"):
                assert nom not in commande, (sid, nom, commande[:80])


def test_the_interpreter_probe_tests_EXECUTION_never_existence():
    """Tester l'exécution (-c '') plutôt que command -v seul."""
    sondes = [
        c for sid in SECRET_IDS for _cm, c in gcloud_recipe(sid, "p")
        if "PY=" in c
    ]
    assert sondes, "aucune sonde d'interpréteur dans aucune recette"
    for s in sondes:
        assert "command -v" not in s, (
            "la sonde teste l'EXISTENCE — c'est ce qui a choisi le raccourci "
            "cassé du Microsoft Store"
        )
        assert '-c \'\'' in s or '-c ""' in s, "la sonde ne lance rien"
        assert "REFUSER" in s, "aucune branche ne refuse quand rien ne marche"


def test_every_recipe_that_needs_python_carries_the_probe():
    for sid in SECRET_IDS:
        commandes = [c for _c, c in gcloud_recipe(sid, "p")]
        invoque = [c for c in commandes if '"$PY" -' in c]
        emploie = bool(invoque)
        resout = any(c.startswith('PY=') for c in commandes)
        assert emploie == resout, (
            sid,
            "emploie $PY sans le résoudre" if emploie else
            "résout $PY sans l'employer",
        )
        if resout:
            i_sonde = next(i for i, c in enumerate(commandes) if c.startswith("PY="))
            i_usage = next(i for i, c in enumerate(commandes) if '"$PY" -' in c)
            assert i_sonde < i_usage, (sid, "la sonde vient APRÈS son usage")


def test_an_unknown_secret_id_renders_NOTHING():
    for inconnu in ("", "inexistant", "cf-origin-secret; rm -rf /",
                    "--data=TOUT", "$(whoami)"):
        assert gcloud_recipe(inconnu, "p") == [], inconnu


def test_an_empty_project_renders_a_placeholder_not_an_empty_string():
    commandes = " ".join(c for _c, c in gcloud_recipe("cf-origin-secret"))
    assert "$PROJECT" in commandes
    assert "--project= " not in commandes and not commandes.endswith("--project=")


def test_the_expected_length_is_DERIVED_from_the_shape():
    for secret in SECRETS:
        if secret.shape is None:
            continue
        lo, hi = secret.shape.minimum, secret.shape.maximum
        attendu = expected_length_fr(secret)
        assert str(lo) in attendu and str(hi) in attendu, secret.secret_id
        texte = " ".join(c for c, _cmd in gcloud_recipe(secret.secret_id, "p"))
        assert attendu in texte, secret.secret_id


def test_the_bcrypt_expected_length_is_exact_not_a_range():
    assert expected_length_fr(secret_by_id("dav-password-hash")) == "exactement 60"


def test_section_6_4_restates_each_consequence_VERBATIM():
    doc = _deployment_md()
    for sid in SECRET_IDS:
        ligne = ("If this value is wrong or absent: "
                 + secret_by_id(sid).consequence + ".")
        assert ligne in doc, sid


def test_every_recipe_is_valid_bash():
    import shutil
    import subprocess

    if not shutil.which("bash"):
        pytest.skip("bash absent")
    for sid in SECRET_IDS:
        script = "\n".join(c for _c, c in gcloud_recipe(sid, "p"))
        r = subprocess.run(["bash", "-n"], input=script, text=True,
                           capture_output=True)
        assert r.returncode == 0, (sid, r.stderr)


def test_the_recipe_names_the_windows_trap():
    src = _lire("utils", "deployment_inventory.py")
    assert "PowerShell" in src and "Cloud Shell" in src
    assert "Git Bash" in src
    assert "[Console]::InputEncoding" in src


def _fichiers_de_configuration() -> list:
    """Surfaces de configuration balayées (hors docs, tests et métadonnées de greffon)."""
    trouves = []
    for base, dirs, files in os.walk(_ROOT):
        dirs[:] = [
            d
            for d in dirs
            if d not in (".git", ".venv", "node_modules", "__pycache__", "tests")
        ]
        for nom in files:
            chemin = os.path.join(base, nom)
            rel = os.path.relpath(chemin, _ROOT).replace("\\", "/")
            if (nom.endswith(".yaml") or nom in ("config.py", "main.py")
                    or (rel.startswith("monitoring/") and nom.endswith(".json"))):
                trouves.append(rel)
    return trouves


def test_every_config_file_carrying_an_owner_literal_is_scanned():
    """Tout fichier de configuration portant un littéral propriétaire doit figurer dans SCAN_FILES."""
    manquants = {}
    for rel in _fichiers_de_configuration():
        if rel in SCAN_FILES:
            continue
        try:
            texte = io.open(os.path.join(_ROOT, rel), encoding="utf-8").read()
        except OSError:
            continue
        porte = sorted(k for k, v in OWNER_LITERALS.items() if v in texte)
        if porte:
            manquants[rel] = porte
    assert not manquants, (
        "des fichiers de configuration portent des littéraux du propriétaire "
        f"sans figurer dans SCAN_FILES : {manquants}"
    )


def test_every_scanned_file_exists():
    absents = [
        rel for rel in SCAN_FILES if not os.path.exists(os.path.join(_ROOT, rel))
    ]
    assert not absents, absents


def test_scan_files_paths_are_relative():
    for rel in SCAN_FILES:
        assert not os.path.isabs(rel), rel


def test_required_env_matches_what_config_reads_with_brackets():
    """Dériver REQUIRED_ENV des lectures os.environ[...] dans config.py."""
    tree = ast.parse(
        io.open(os.path.join(_ATHENA, "config.py"), encoding="utf-8").read()
    )
    brackets = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Subscript)
            and isinstance(node.value, ast.Attribute)
            and node.value.attr == "environ"
            and isinstance(node.slice, ast.Constant)
            and isinstance(node.slice.value, str)
        ):
            brackets.add(node.slice.value)
    assert set(REQUIRED_ENV) == brackets, (
        f"REQUIRED_ENV={sorted(REQUIRED_ENV)} vs config.py={sorted(brackets)}"
    )


def test_the_fail_open_controls_are_the_three_that_disable_themselves():
    assert set(FAIL_OPEN_ENV) == {
        "RECAPTCHA_ENTERPRISE_SITE_KEY",
        "CF_ORIGIN_SECRET",
        "DAV_PASSWORD_HASH",
    }


def test_secret_backed_env_maps_onto_real_secret_ids():
    for env_var, secret_id in SECRET_BACKED_ENV.items():
        assert env_var in FAIL_OPEN_ENV, env_var
        assert secret_id in SECRET_IDS, secret_id


def test_the_owner_fingerprint_is_a_usable_pattern():
    assert re.compile(OWNER_FINGERPRINT_RE)



def _lire(*parties) -> str:
    return io.open(os.path.join(_ATHENA, *parties), encoding="utf-8").read()


def test_the_checks_import_the_shared_tables():
    src = _lire("utils", "config_checks.py")
    assert "from utils.deployment_inventory import" in src
    assert "from utils.deployment_report import" in src
    for redefini in (
        "OWNER_LITERALS: dict[str, str] = {",
        "REQUIRED_ENV = (",
        "FAIL_OPEN_ENV = {",
        "SECRET_BACKED_ENV = {",
        "class Report",
    ):
        assert redefini not in src, redefini


def test_the_checks_iterate_the_six_secrets():
    src = _lire("utils", "config_checks.py")
    assert "for secret in SECRETS:" in src
    assert '("flask-secret-key", True,' not in src


def test_the_checks_distinguish_a_denial_from_an_absence():
    """portail-secret-key appartient à un autre SA : un refus d'accès n'est pas une absence."""
    src = _lire("utils", "config_checks.py")
    assert "PermissionDenied" in src
    assert 'outcome="unreadable"' in src


def test_check_config_is_a_thin_cli_over_run_all():
    src = _lire("scripts", "check_config.py")
    assert "from utils.config_checks import run_all" in src
    for parti in ("def check_runtime_env", "def check_prod_secrets",
                  "def check_owner_literals", "for secret in SECRETS:"):
        assert parti not in src, parti


def test_the_secret_verdicts_are_evaluated_in_the_ONE_order_that_works():
    """Ordre des verdicts : vide avant blanc parasite, puis forme."""
    tree = ast.parse(_lire("utils", "config_checks.py"))
    fn = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "check_prod_secrets"
    )

    ligne_vide = ligne_blanc = ligne_forme = None
    for node in ast.walk(fn):
        if (
            isinstance(node, ast.If)
            and isinstance(node.test, ast.UnaryOp)
            and isinstance(node.test.op, ast.Not)
            and isinstance(node.test.operand, ast.Name)
            and node.test.operand.id == "payload"
            and ligne_vide is None
        ):
            ligne_vide = node.lineno
        if isinstance(node, ast.Call):
            if (
                isinstance(node.func, ast.Name)
                and node.func.id == "stray_whitespace"
                and ligne_blanc is None
            ):
                ligne_blanc = node.lineno
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "shape"
                and ligne_forme is None
            ):
                ligne_forme = node.lineno

    assert ligne_vide and ligne_blanc and ligne_forme, (
        ligne_vide, ligne_blanc, ligne_forme
    )
    assert ligne_vide < ligne_blanc < ligne_forme, (
        "ordre attendu : vacuité < blancs parasites < forme ; obtenu "
        f"{ligne_vide} / {ligne_blanc} / {ligne_forme}"
    )


def test_an_unusual_shape_is_a_WARN_at_the_call_site_too():
    src = _lire("utils", "config_checks.py")
    assert "verdict.severity == SHAPE_FAIL" in src
    assert "shape_error" not in src, "l'ancienne forme à un seul cran est revenue"


def test_no_emit_call_passes_the_payload():
    """Vérifier par l'AST qu'aucun appel emit() ne reçoit la charge secrète."""
    tree = ast.parse(_lire("utils", "config_checks.py"))
    fautifs = []
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "emit"
        ):
            continue
        passes = list(node.args) + [kw.value for kw in node.keywords]
        for arg in passes:
            if isinstance(arg, ast.Name) and arg.id == "payload":
                fautifs.append(node.lineno)
    assert not fautifs, f"emit() reçoit la valeur du secret aux lignes {fautifs}"
    assert "len(payload)" in _lire("utils", "config_checks.py")


def test_run_all_produces_rows_without_printing(capsys):
    from utils.config_checks import run_all

    rpt = run_all(is_prod=False)
    assert capsys.readouterr().out == ""
    assert rpt.rows
    assert {r.section for r in rpt.rows}


def test_a_report_accumulates_without_printing(capsys):
    rpt = Report()
    rpt.section("1. Runtime")
    rpt.emit(OK, "tout va bien")
    assert capsys.readouterr().out == ""
    assert len(rpt.rows) == 1


def test_a_report_with_a_printer_reproduces_the_cli_shape(capsys):
    rpt = Report(printer=print)
    rpt.section("1. Runtime")
    rpt.emit(OK, "FIREBASE_PROJECT_ID is set")
    sortie = capsys.readouterr().out
    assert "1. Runtime\n----------\n" in sortie
    assert "  [  ok ] FIREBASE_PROJECT_ID is set" in sortie


def test_render_text_matches_the_live_printer(capsys):
    direct = Report(printer=print)
    accumule = Report()
    for rpt in (direct, accumule):
        rpt.section("Section A")
        rpt.emit(OK, "un")
        rpt.emit(WARN, "deux")
    assert capsys.readouterr().out.strip() == render_text(accumule).strip()


def test_counts_and_worst():
    rpt = Report()
    rpt.emit(OK, "a")
    assert rpt.worst() == OK
    rpt.emit(WARN, "b")
    assert rpt.worst() == WARN
    rpt.emit(FAIL, "c")
    assert rpt.worst() == FAIL
    assert rpt.counts() == {OK: 1, WARN: 1, FAIL: 1}


def test_an_unknown_level_is_refused():
    with pytest.raises(ValueError):
        Report().emit("CATASTROPHE", "x")


def test_sections_keep_first_seen_order():
    rpt = Report()
    rpt.section("B")
    rpt.emit(OK, "1")
    rpt.section("A")
    rpt.emit(OK, "2")
    rpt.section("B")
    rpt.emit(OK, "3")
    assert [name for name, _ in rpt.sections()] == ["B", "A"]


def test_render_json_carries_the_detail_dict():
    rpt = Report()
    rpt.section("S")
    rpt.emit(OK, "m", secret_id="cf-origin-secret", char_length=43)
    charge = render_json(rpt)
    assert charge["worst"] == OK
    ligne = charge["sections"][0]["rows"][0]
    assert ligne["detail"] == {"secret_id": "cf-origin-secret", "char_length": 43}



def _deployment_md() -> str:
    return io.open(os.path.join(_ROOT, "DEPLOYMENT.md"), encoding="utf-8").read()


def test_section_6_4_matches_gcloud_recipe_command_for_command():
    doc = _deployment_md()
    manquantes = []
    for sid in SECRET_IDS:
        for commentaire, commande in gcloud_recipe(sid):
            if commande not in doc:
                manquantes.append((sid, "COMMANDE", commande.splitlines()[0]))
            if commentaire not in doc:
                manquantes.append((sid, "COMMENTAIRE", commentaire[:60]))
    assert not manquantes, (
        "DEPLOYMENT.md §6.4 a dérivé de gcloud_recipe() — régénérez-la : "
        f"{manquantes}"
    )


def test_the_deployment_doc_lists_every_secret_and_says_six():
    doc = _deployment_md()
    for sid in SECRET_IDS:
        assert f"`{sid}`" in doc, sid
    assert "The nine Secret Manager secrets" in doc
    assert "The seven Secret Manager secrets" not in doc
    assert "The six Secret Manager secrets" not in doc
    assert "The four Secret Manager secrets" not in doc
    assert "(7 secrets)" not in doc, "le schéma de §1 comptait encore sept"
    assert "(6 secrets)" not in doc, "le schéma de §1 comptait encore six"
    assert "(4 secrets)" not in doc, "le schéma de §1 comptait encore quatre"


_ORIGINE_FR = {
    ORIGIN_GENERATED: "you mint it",
    ORIGIN_EXTERNAL: "a console hands it to you",
    ORIGIN_PASSWORD: "computed from a password you choose",
}


def _ligne_4_2(secret) -> str:
    """Générer la ligne attendue de §4.2 depuis la table."""
    if secret.required_for:
        pour = " + ".join("`" + s + "`" for s in sorted(secret.required_for))
    else:
        pour = "optional"
    return "| `{}` | {} | {} | {} chars | {} |".format(
        secret.secret_id,
        pour,
        _ORIGINE_FR[secret.origin],
        expected_length_fr(secret),
        secret.consequence,
    )


def test_section_4_2_is_GENERATED_row_for_row_INCLUDING_the_length_column():
    doc = _deployment_md()
    attendues = [_ligne_4_2(s) for s in SECRETS]
    manquantes = [ligne for ligne in attendues if ligne not in doc]
    assert not manquantes, (
        "DEPLOYMENT.md §4.2 a dérivé de la table — régénérez ces rangées : "
        + repr(manquantes)
    )
    positions = [doc.index(ligne) for ligne in attendues]
    assert positions == sorted(positions), (
        "les rangées de §4.2 ne suivent plus l'ordre de SECRETS"
    )


def test_every_required_api_carries_a_reason_AND_a_consumer():
    vus = set()
    for api in REQUIRED_APIS:
        assert api.service.endswith(".googleapis.com"), api.service
        assert api.service not in vus, ("doublon", api.service)
        vus.add(api.service)
        assert api.reason.strip(), api.service
        assert api.consumer.strip(), api.service
        assert len(api.reason) > 25, (api.service, api.reason)


def test_section_6_1_enable_block_IS_services_enable_block():
    doc = _deployment_md()
    bloc = services_enable_block()
    assert bloc in doc, (
        "DEPLOYMENT.md §6.1 a dérivé de services_enable_block() — "
        "régénérez-la. Attendu :" + chr(10) + bloc
    )
    assert doc.count("gcloud services enable") == 1


def test_section_6_1_table_is_GENERATED_row_for_row():
    doc = _deployment_md()
    attendues = [
        "| `{}` | {} | {} |".format(a.service, a.reason, a.consumer)
        for a in REQUIRED_APIS
    ]
    manquantes = [r for r in attendues if r not in doc]
    assert not manquantes, (
        "DEPLOYMENT.md §6.1 a dérivé de REQUIRED_APIS — régénérez ces "
        "rangées : " + repr([r[:48] for r in manquantes])
    )
    positions = [doc.index(r) for r in attendues]
    assert positions == sorted(positions), (
        "les rangées de §6.1 ne suivent plus l'ordre de REQUIRED_APIS"
    )


def test_the_six_apis_that_were_MISSING_are_named():
    for service in (
        "cloudtasks.googleapis.com",
        "cloudscheduler.googleapis.com",
        "firebasestorage.googleapis.com",
        "storage.googleapis.com",
        "iamcredentials.googleapis.com",
        "firebaserules.googleapis.com",
    ):
        assert service in API_SERVICES, service


_CONFIG_MODULES = (
    "athena/config.py",
    "athena/client/config.py",
    # Portal reads env directly without importing config.py (avoids Firestore client).
    "athena/client/app.py",
)


def _env_names_read_by(chemin: str) -> set:
    arbre = ast.parse(io.open(chemin, encoding="utf-8").read())
    trouves = set()
    for n in ast.walk(arbre):
        if isinstance(n, ast.Subscript):
            v = n.value
            if isinstance(v, ast.Attribute) and v.attr == "environ":
                sl = n.slice
                if isinstance(sl, ast.Constant) and isinstance(sl.value, str):
                    trouves.add(sl.value)
        if isinstance(n, ast.Call) and n.args:
            f, cible = n.func, None
            if isinstance(f, ast.Attribute) and f.attr == "get":
                v = f.value
                if isinstance(v, ast.Attribute) and v.attr == "environ":
                    cible = n.args[0]
            elif isinstance(f, ast.Attribute) and f.attr == "getenv":
                cible = n.args[0]
            elif (isinstance(f, ast.Name) and f.id == "_secret"
                    and len(n.args) > 1):
                cible = n.args[1]
            if isinstance(cible, ast.Constant) and isinstance(cible.value, str):
                trouves.add(cible.value)
    return trouves


def test_the_env_scan_actually_finds_the_two_access_shapes():
    lus = _env_names_read_by(os.path.join(_ROOT, "athena/config.py"))
    assert "FIREBASE_PROJECT_ID" in lus, "la forme os.environ[...] est ratée"
    assert "SECRET_KEY" in lus, "la forme _secret(..., env_var) est ratée"
    assert len(lus) > 30, len(lus)


def test_section_4_1_names_EVERY_env_var_the_configuration_reads():
    doc = _deployment_md()
    section = doc[doc.index("### 4.1"):doc.index("### 4.2 ")]
    lus = set()
    for chemin in _CONFIG_MODULES:
        lus |= _env_names_read_by(os.path.join(_ROOT, chemin))
    absents = sorted(n for n in lus if "`" + n + "`" not in section)
    assert not absents, (
        "DEPLOYMENT.md §4.1 ne nomme pas ces variables, que la configuration "
        "lit pourtant : " + repr(absents)
    )


def test_section_4_3_is_GENERATED_from_the_literals_and_the_scan():
    doc = _deployment_md()
    attendues = []
    for cle, valeur in OWNER_LITERALS.items():
        porteurs = [
            f for f in SCAN_FILES
            if os.path.exists(os.path.join(_ROOT, f))
            and valeur in io.open(
                os.path.join(_ROOT, f), encoding="utf-8").read()
        ]
        assert porteurs, (
            cle + " : aucun fichier balayé ne porte ce littéral — la valeur "
            "a bougé, ou SCAN_FILES a un trou"
        )
        attendues.append("| {} | {} |".format(
            cle, ", ".join("`" + f + "`" for f in porteurs)))

    manquantes = [r for r in attendues if r not in doc]
    assert not manquantes, (
        "DEPLOYMENT.md §4.3 a dérivé — régénérez ces rangées : "
        + repr(manquantes)
    )
    positions = [doc.index(r) for r in attendues]
    assert positions == sorted(positions), (
        "les rangées de §4.3 ne suivent plus l'ordre d'OWNER_LITERALS"
    )


def test_the_app_engine_region_is_a_literal_an_adopter_must_replace():
    """TASKS_LOCATION en dur côté portail doit rester signalé pour les déploiements hors Montréal."""
    assert OWNER_LITERALS["App Engine region"] == "northamerica-northeast1"
    # Read before assert (CodeQL py/side-effect-in-assert).
    source = pathlib.Path(_ROOT, "athena", "client", "config.py").read_text(
        encoding="utf-8")
    assert "northamerica-northeast1" in source


_DOCS_A_COMMANDES = ("DEPLOYMENT.md", "CLAUDE.md")


def _lignes_shell(nom: str) -> list:
    texte = io.open(os.path.join(_ROOT, nom), encoding="utf-8").read()
    blocs = texte.split("```")
    lignes = []
    for i in range(1, len(blocs), 2):
        tete, _, corps = blocs[i].partition(chr(10))
        if tete.strip() not in ("bash", "sh", ""):
            continue
        for ligne in corps.splitlines():
            nue = ligne.strip()
            if nue and not nue.startswith("#"):
                lignes.append(nue)
    return lignes


def test_the_shell_blocks_never_invoke_a_rootless_flask_run():
    for nom in _DOCS_A_COMMANDES:
        lignes = _lignes_shell(nom)
        assert lignes, nom
        for ligne in lignes:
            if not ligne.startswith("flask "):
                continue
            assert "--app " in ligne, (
                nom + " : « " + ligne + " » — Flask ne peut pas trouver "
                "l'application sans --app (ni app.py, ni wsgi.py, ni FLASK_APP "
                "dans ce dépôt)"
            )


def test_both_documents_teach_the_form_that_WORKS():
    for nom in _DOCS_A_COMMANDES:
        assert any(l.startswith("flask --app main run")
                   for l in _lignes_shell(nom)), nom


def test_gunicorn_is_documented_as_POSIX_only():
    """Documenter gunicorn comme POSIX-only (fcntl absent sous Windows)."""
    for nom in _DOCS_A_COMMANDES:
        texte = io.open(os.path.join(_ROOT, nom), encoding="utf-8").read()
        if "gunicorn -b :8080" not in texte:
            continue
        i = texte.index("gunicorn -b :8080")
        voisinage = texte[max(0, i - 600):i + 600]
        assert "fcntl" in voisinage, (
            nom + " : la ligne gunicorn ne dit pas qu'elle est POSIX seulement"
        )



def _secrets_resolved_by(chemin: str) -> list:
    arbre = ast.parse(io.open(chemin, encoding="utf-8").read())
    out = []
    for n in ast.walk(arbre):
        if (isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                and n.func.id == "_secret" and len(n.args) > 1
                and isinstance(n.args[0], ast.Constant)
                and isinstance(n.args[1], ast.Constant)):
            out.append((n.args[0].value, n.args[1].value))
    return out


_YAML_ET_SA_CONFIG = (
    ("athena/app.yaml", "athena/config.py"),
    ("athena/portail.yaml", "athena/client/config.py"),
)


def test_the_secret_scan_finds_something_in_each_config_module():
    for _yaml, module in _YAML_ET_SA_CONFIG:
        resolus = _secrets_resolved_by(os.path.join(_ROOT, module))
        assert resolus, module
        for sid, _env in resolus:
            assert sid in SECRET_IDS, (module, sid, "secret hors de la table")


_MARQUEUR = "SECRET-MANAGER-BACKED:"


def _inventaire_declare(nom_yaml: str) -> set:
    """Extraire les variables déclarées sous le marqueur yaml sans inclure la prose voisine."""
    lignes = io.open(
        os.path.join(_ROOT, nom_yaml), encoding="utf-8").read().splitlines()
    i = next((k for k, l in enumerate(lignes) if _MARQUEUR in l), None)
    if i is None:
        return set()
    brut = lignes[i].split(_MARQUEUR, 1)[1]
    for suivante in lignes[i + 1:]:
        nue = suivante.strip()
        if not nue.startswith("#"):
            break
        corps = nue[1:]
        if not corps.startswith("  "):
            break
        brut += " " + corps
    return {n.strip() for n in brut.replace(",", " ").split() if n.strip()}


def test_a_yaml_that_ENUMERATES_its_secrets_enumerates_them_ALL():
    for nom_yaml, module in _YAML_ET_SA_CONFIG:
        declare = _inventaire_declare(nom_yaml)
        assert declare, (
            nom_yaml + " ne porte plus le marqueur " + _MARQUEUR +
            " — l'inventaire des secrets doit rester machine-lisible"
        )
        attendus = {env for _sid, env in _secrets_resolved_by(
            os.path.join(_ROOT, module))}
        assert declare == attendus, (
            nom_yaml + " déclare " + repr(sorted(declare)) + " alors que " +
            module + " résout " + repr(sorted(attendus)) +
            " — c'est la forme exacte du défaut « les quatre secrets »."
        )



def _cloudbuild() -> str:
    return io.open(os.path.join(_ROOT, "cloudbuild.yaml"), encoding="utf-8").read()


def _deployed_yamls() -> list:
    out = []
    for ligne in _cloudbuild().splitlines():
        nue = ligne.strip()
        if nue.startswith("#") or "'app', 'deploy'" not in nue:
            continue
        for morceau in nue.split("'"):
            if morceau.endswith(".yaml"):
                out.append(morceau)
                break
    return out


def test_the_deploy_step_scan_finds_the_real_pipeline():
    deployes = _deployed_yamls()
    assert len(deployes) >= 4, deployes
    assert "app.yaml" in deployes and "portail.yaml" in deployes, deployes


def test_section_8_names_EVERY_yaml_the_pipeline_deploys():
    doc = _deployment_md()
    section = doc[doc.index("## 8."):doc.index("## 9.")]
    absents = [y for y in _deployed_yamls() if "`" + y + "`" not in section]
    assert not absents, (
        "DEPLOYMENT.md §8 ne nomme pas " + repr(absents) + ", que "
        "cloudbuild.yaml déploie pourtant — c'est ainsi qu'un adoptant "
        "découvre le service `portail` au moment où sa construction échoue."
    )


def test_section_1_names_BOTH_app_engine_services():
    doc = _deployment_md()
    section = doc[doc.index("## 1."):doc.index("## 2.")]
    for service in ("default", "portail"):
        assert service in section, (
            "§1 ne nomme pas le service « " + service + " »"
        )


def test_section_7_does_not_tell_you_to_lock_out_your_own_cron():
    """§7 doit inclure 0.1.0.2/32 pour les tâches cron et Cloud Tasks."""
    doc = _deployment_md()
    section = doc[doc.index("## 7."):doc.index("## 8.")]
    assert "0.1.0.2/32" in section, (
        "§7 ne dit pas d'autoriser 0.1.0.2/32 — le suivre couperait cron et "
        "Cloud Tasks"
    )


_VERBES_DE_LECTURE = frozenset({"describe", "list", "get-iam-policy"})


def test_no_detect_command_can_MUTATE_anything():
    """Vérifier par liste blanche de verbes qu'aucune commande de détection ne mute rien."""
    for r in RESOURCES:
        if r.manual:
            assert not r.detect, (r.key, "une étape manuelle n'a pas de commande")
            continue
        assert r.detect, r.key
        assert r.detect[0] == "gcloud", (r.key, r.detect[0])
        verbes = [a for a in r.detect if not a.startswith("-")
                  and not a.startswith("gs://") and a != "gcloud"]
        assert verbes, r.key
        assert verbes[-1] in _VERBES_DE_LECTURE or any(
            v in _VERBES_DE_LECTURE for v in verbes), (
            r.key, verbes, "aucun verbe de lecture reconnu"
        )
        for mot in verbes:
            assert mot not in (
                "create", "delete", "update", "add-iam-policy-binding",
                "remove-iam-policy-binding", "set-iam-policy", "set", "enable",
                "disable", "deploy", "add", "destroy", "purge", "pause",
                "resume", "import", "export", "rewrite", "cp", "rm",
            ), (r.key, mot, "verbe MUTANT dans une commande de détection")


def test_no_detect_command_can_leak_a_secret_into_ps():
    # Exact payload flag matching avoids false positives on flags like --database=(default).
    _PORTEURS_DE_CHARGE = ("--data=", "--data-file=", "--secret-data=")
    for r in RESOURCES:
        for a in r.detect:
            for drapeau in _PORTEURS_DE_CHARGE:
                assert not a.startswith(drapeau), (r.key, a)


def test_every_resource_carries_a_symptom_and_a_known_phase():
    vus = set()
    for r in RESOURCES:
        assert r.key not in vus, ("doublon", r.key)
        vus.add(r.key)
        assert r.phase in PHASE_ORDER, (r.key, r.phase)
        assert r.expect.strip(), r.key
        assert len(r.symptom) > 30, (r.key, r.symptom)


def test_every_automatic_detect_is_pinned_to_the_project_it_was_given():
    for r in RESOURCES:
        if r.manual:
            continue
        assert any("{project}" in a for a in r.detect), r.key
        rempli = r.argv("mon-projet", "ma-region")
        assert all("{" not in a for a in rempli), (r.key, rempli)
        assert any("mon-projet" in a for a in rempli), r.key


def test_the_portail_names_are_pinned_to_client_config():
    src = io.open(os.path.join(_ROOT, "athena/client/config.py"),
                  encoding="utf-8").read()
    assert PORTAIL_BUCKET_SUFFIX in src, PORTAIL_BUCKET_SUFFIX
    assert 'PORTAIL_QUEUE = "' + PORTAIL_QUEUE_NAME + '"' in src
    assert 'PORTAIL_DB = "' + PORTAIL_DB_NAME + '"' in src


def test_the_quarantine_lifecycle_is_DATA_not_a_pointer_to_a_missing_spec():
    assert QUARANTINE_LIFECYCLE
    prefixes = {r["prefix"] for r in QUARANTINE_LIFECYCLE}
    assert prefixes == {"submissions/", "archive/"}, prefixes
    for regle in QUARANTINE_LIFECYCLE:
        assert isinstance(regle["age_days"], int) and regle["age_days"] > 0
    par_prefixe = {r["prefix"]: r["age_days"] for r in QUARANTINE_LIFECYCLE}
    assert par_prefixe["archive/"] > par_prefixe["submissions/"]


def test_the_canonical_bucket_name_and_staging_rule_are_data():
    from utils.deployment_inventory import (
        CANONICAL_BUCKET_SUFFIX,
        CANONICAL_STAGING_LIFECYCLE,
        PHASE_DONNEES,
        resource_by_key,
    )

    assert (OWNER_LITERALS["GCP project id"] + CANONICAL_BUCKET_SUFFIX
            == OWNER_LITERALS["Storage bucket"])
    exemple = io.open(os.path.join(_ROOT, ".env.example"),
                      encoding="utf-8").read()
    assert "your-project-id" + CANONICAL_BUCKET_SUFFIX in exemple
    assert CANONICAL_STAGING_LIFECYCLE == (
        {"prefix": "staging/", "age_days": 7},
    )
    r = resource_by_key("cycle-de-vie-staging")
    assert r is not None and not r.manual and r.phase == PHASE_DONNEES
    cles = [x.key for x in provisioning_plan()]
    assert cles.index("seau-firebase-storage") < cles.index("cycle-de-vie-staging")
    doc = _deployment_md()
    section = doc[doc.index("### 6.6"):doc.index("### 6.7")]
    assert ('gcloud storage buckets describe "gs://${FIREBASE_STORAGE_BUCKET:?}"'
            in section)
    assert '--format="json(lifecycle_config)"' in section
    assert "cycle-de-vie-staging" in section and '"matchesPrefix": ["staging/"]' in section


def test_the_plan_is_ordered_by_phase_and_the_order_is_the_deliverable():
    plan = provisioning_plan()
    assert len(plan) == len(RESOURCES)
    rang = {p: i for i, p in enumerate(PHASE_ORDER)}
    rangs = [rang[r.phase] for r in plan]
    assert rangs == sorted(rangs), [r.key for r in plan]
    cles = [r.key for r in plan]
    assert cles.index("file-portail") < cles.index("pare-feu-interne")


def test_the_firewall_row_names_the_internal_address():
    r = next(x for x in RESOURCES if x.key == "pare-feu-interne")
    assert APPENGINE_INTERNAL_CIDR in r.label + r.expect
    assert "0.1.0.2/32" == APPENGINE_INTERNAL_CIDR


def test_section_17_is_GENERATED_from_the_manual_resources():
    doc = _deployment_md()
    section = doc[doc.index("## 17."):]
    manuelles = [r for r in RESOURCES if r.manual]
    assert manuelles, "aucune étape manuelle — la table a changé de forme"
    attendues = [
        "| `{}` | {} | {} |".format(r.key, r.label, r.expect)
        for r in manuelles
    ]
    manquantes = [x for x in attendues if x not in section]
    assert not manquantes, (
        "DEPLOYMENT.md §17 a dérivé — régénérez ces rangées : "
        + repr([x[:44] for x in manquantes])
    )
    automatiques = [r.key for r in RESOURCES if not r.manual]
    intrus = [k for k in automatiques if "`" + k + "`" in section]
    assert not intrus, (intrus, "ressource constatable dans la liste manuelle")


def test_the_provisioning_script_is_DOCUMENTED_where_someone_will_find_it():
    doc = _deployment_md()
    assert "scripts.provision" in doc, "DEPLOYMENT.md ne mentionne pas le script"
    claude = io.open(os.path.join(_ROOT, "CLAUDE.md"), encoding="utf-8").read()
    assert "provision.py" in claude, "CLAUDE.md ne mentionne pas le script"


def test_gemini_md_is_identical_to_claude_md_and_accounting_md_is_linked():
    """AGENTS.md, CLAUDE.md, and GEMINI.md must stay byte-identical, within the byte cap, and link ACCOUNTING.md."""
    agents_path = os.path.join(_ROOT, "AGENTS.md")
    claude_path = os.path.join(_ROOT, "CLAUDE.md")
    gemini_path = os.path.join(_ROOT, "GEMINI.md")
    accounting_path = os.path.join(_ROOT, "ACCOUNTING.md")
    assert os.path.isfile(agents_path), "AGENTS.md absent"
    assert os.path.isfile(claude_path), "CLAUDE.md absent"
    assert os.path.isfile(gemini_path), "GEMINI.md absent"
    assert os.path.isfile(accounting_path), "ACCOUNTING.md absent"
    agents_bytes = io.open(agents_path, "rb").read()
    claude_bytes = io.open(claude_path, "rb").read()
    gemini_bytes = io.open(gemini_path, "rb").read()
    assert claude_bytes == gemini_bytes == agents_bytes, (
        "AGENTS.md, CLAUDE.md et GEMINI.md ont divergé — ils doivent rester identiques"
    )
    assert len(claude_bytes) <= 18000, (
        f"AGENTS/CLAUDE/GEMINI.md pèse {len(claude_bytes)} octets (> 18 000)"
    )
    claude_text = claude_bytes.decode("utf-8")
    assert "AGENTS.md" in claude_text, "CLAUDE.md ne mentionne pas AGENTS.md"
    assert "GEMINI.md" in claude_text, "CLAUDE.md ne mentionne pas GEMINI.md"
    assert "ACCOUNTING.md" in claude_text, "CLAUDE.md ne mentionne pas ACCOUNTING.md"
    accounting_text = pathlib.Path(accounting_path).read_text(encoding="utf-8")
    assert accounting_text.strip(), "ACCOUNTING.md est vide"


def _chemins_athena_cites(texte: str) -> set:
    return set(re.findall(r"`((?:models|services|utils)/[a-z0-9_]+\.py)`", texte))


def test_litigation_md_is_linked_and_names_real_modules():
    lit_path = os.path.join(_ROOT, "LITIGATION.md")
    assert os.path.isfile(lit_path), "LITIGATION.md absent"
    lit_text = io.open(lit_path, encoding="utf-8").read()
    assert lit_text.strip(), "LITIGATION.md est vide"

    claude_text = io.open(os.path.join(_ROOT, "CLAUDE.md"), encoding="utf-8").read()
    readme_text = io.open(os.path.join(_ROOT, "README.md"), encoding="utf-8").read()
    assert "LITIGATION.md" in claude_text, "CLAUDE.md ne mentionne pas LITIGATION.md"
    assert "LITIGATION.md" in readme_text, "README.md ne mentionne pas LITIGATION.md"

    cites = _chemins_athena_cites(lit_text)
    assert len(cites) >= 10, f"trop peu de modules reconnus dans LITIGATION.md : {sorted(cites)}"
    absents = sorted(rel for rel in cites if not os.path.isfile(os.path.join(_ATHENA, rel)))
    assert not absents, f"LITIGATION.md cite des modules introuvables : {absents}"
    faux = _chemins_athena_cites("Voir `utils/module_inexistant_xyz.py`.")
    assert faux == {"utils/module_inexistant_xyz.py"}
    assert not os.path.isfile(os.path.join(_ATHENA, next(iter(faux))))


def test_security_md_names_all_six_secrets_both_services_and_no_unsafe_recipes():
    sec_path = os.path.join(_ROOT, "SECURITY.md")
    assert os.path.isfile(sec_path), "SECURITY.md absent"
    sec = io.open(sec_path, encoding="utf-8").read()
    for sid in SECRET_IDS:
        assert f"`{sid}`" in sec, (
            f"SECURITY.md omet le secret {sid!r} — l'inventaire des secrets "
            "y a dérivé de utils/deployment_inventory.py"
        )
    for attendu in (
        "athena.poirierlavoie.ca",
        "portail.poirierlavoie.ca",
        "athena-pallas@appspot.gserviceaccount.com",
        "portail-svc@athena-pallas.iam.gserviceaccount.com",
        "## Data handling",
        "revoke_mcp_tokens",
    ):
        assert attendu in sec, f"SECURITY.md ne mentionne pas {attendu!r}"
    blocs = [b for i, b in enumerate(sec.split("```")) if i % 2 == 1]
    shell = "\n".join(
        ligne for bloc in blocs for ligne in bloc.splitlines()
        if not ligne.lstrip().startswith("#")
    )
    for interdit in (
        "NEW_PASSWORD",
        "YOUR_DAV_PASSWORD",
        "hashpw(b'",
        'hashpw(b"',
        "secrets.token_hex",
        "secrets create --data-file",
    ):
        assert interdit not in shell, (
            f"SECURITY.md enseigne l'anti-patron {interdit!r} dans un bloc shell"
        )



def _fichier_css_hache() -> str:
    vendor = os.path.join(_ROOT, "athena", "static", "vendor")
    haches = [n for n in os.listdir(vendor)
              if n.startswith("app.") and n.endswith(".css")]
    assert len(haches) == 1, (
        "il devrait y avoir EXACTEMENT un app.<hash>.css — " + repr(haches) +
        ". Deux signifie que l'ancien n'a pas été supprimé ; zéro, que "
        "l'artefact compilé manque."
    )
    return haches[0]


def _porteurs_du_hachage(nom_css: str) -> list:
    out = []
    for base, dossiers, fichiers in os.walk(_ROOT):
        dossiers[:] = [d for d in dossiers if d not in (
            ".git", "node_modules", "__pycache__", ".venv", "venv", "tests")]
        for nom in fichiers:
            if not nom.endswith((".html", ".js", ".py")):
                continue
            chemin = os.path.join(base, nom)
            try:
                texte = io.open(chemin, encoding="utf-8").read()
            except (OSError, UnicodeDecodeError):
                continue
            if nom_css in texte:
                out.append(os.path.relpath(chemin, _ROOT).replace(chr(92), "/"))
    return sorted(out)


def _bulle_frontend() -> str:
    """Extraire uniquement la liste d'éventail CSS sans la prose explicative."""
    doc = _deployment_md()
    i = doc.index("- **Frontend assets:**")
    j = doc.index(chr(10) + "- **", i + 5)
    bulle = doc[i:j]
    coupe = bulle.find(chr(0x26A0))
    return bulle if coupe < 0 else bulle[:coupe]


def _relatif_a_athena(chemin: str) -> str:
    prefixe = "athena/"
    return chemin[len(prefixe):] if chemin.startswith(prefixe) else chemin


def _nomme_le_chemin(texte: str, chemin: str) -> bool:
    """Vérifier une correspondance de chemin bornée (sans confondre base.html et client/templates/base.html)."""
    depuis = 0
    while True:
        i = texte.find(chemin, depuis)
        if i < 0:
            return False
        avant = texte[i - 1] if i else ""
        if avant != "/" and not (avant.isalnum() or avant == "_"):
            return True
        depuis = i + 1


def test_the_css_fanout_list_names_EVERY_file_that_carries_the_hash():
    nom_css = _fichier_css_hache()
    porteurs = _porteurs_du_hachage(nom_css)
    assert len(porteurs) >= 4, porteurs
    bulle = _bulle_frontend()

    manquants = [c for c in porteurs
                 if not _nomme_le_chemin(bulle, _relatif_a_athena(c))]

    assert not manquants, (
        "DEPLOYMENT.md §15 ne nomme pas " + repr(manquants) + " alors que ces "
        "fichiers portent " + nom_css + " — un éventail incomplet sert un "
        "artefact supprimé, en cache immutable, sans erreur."
    )


def test_section_5_arms_the_origin_secret_AFTER_the_edge_rule():
    doc = _deployment_md()
    section = doc[doc.index("## 5."):doc.index("## 6.")]
    liste = section[section.index(chr(10) + "0. "):]

    assert liste.count("cf-origin-secret") == 1, (
        "la liste doit nommer `cf-origin-secret` UNE fois, à l'étape qui "
        "l'arme — le nommer deux fois rend l'ordre illisible"
    )
    i_regle = liste.index("Transform Rule")
    i_secret = liste.index("cf-origin-secret")
    assert i_regle < i_secret, (
        "DEPLOYMENT.md §5 arme le secret d'origine AVANT la Transform Rule — "
        "c'est le piège que son propre préambule décrit"
    )


def test_the_deployment_doc_no_longer_teaches_the_three_defects():
    doc = _deployment_md()
    blocs = [b for i, b in enumerate(doc.split("```")) if i % 2 == 1]
    shell = "\n".join(
        ligne for bloc in blocs for ligne in bloc.splitlines()
        if not ligne.lstrip().startswith("#")
    )
    assert "YOUR_DAV_PASSWORD" not in shell
    assert "tr -d '\\n'" not in shell
    assert "tr -d" in shell, (
        "le contrôle de longueur a disparu — il emploie tr -d ' ' sur wc -c"
    )
    assert "secrets create --data-file" not in shell
    assert "gcloud secrets create $s" in shell, (
        "la création des conteneurs vides doit rester — `versions add` sur un "
        "secret inexistant échoue"
    )


def test_the_accessor_loop_covers_graph_client_secret():
    doc = _deployment_md()
    i = doc.index("roles/secretmanager.secretAccessor")
    boucle = doc[doc.rindex("for s in", 0, i):i]
    for sid in SECRET_IDS:
        if sid == "portail-secret-key":
            assert sid not in boucle
            continue
        assert sid in boucle, sid



def _section_6_10() -> str:
    doc = _deployment_md()
    return doc[doc.index("### 6.10 "):doc.index("## 7. Cloudflare edge")]


def _blocs_de_code(texte: str) -> list:
    blocs, courant = [], None
    for ligne in texte.splitlines():
        if courant is None:
            if ligne.strip() == "```bash":
                courant = []
        elif ligne.strip() == "```":
            blocs.append("\n".join(courant))
            courant = None
        else:
            courant.append(ligne)
    return blocs


def _phrases_de_fenetre() -> list:
    from utils.deployment_inventory import ALERT_AUTO_CLOSE, ALERT_WINDOW

    secondes = int(ALERT_WINDOW[:-1])
    assert ALERT_WINDOW.endswith("s") and secondes % 60 == 0
    fermeture = {"86400s": "one day"}[ALERT_AUTO_CLOSE]
    return ["count > 0 over %d minutes" % (secondes // 60),
            "%d-second windows" % secondes,
            "%d-minute window" % (secondes // 60),
            "after " + fermeture]


def test_every_bash_block_of_section_6_10_parses():
    import shutil
    import subprocess

    if not shutil.which("bash"):
        pytest.skip("bash absent")
    blocs = _blocs_de_code(_section_6_10())
    assert blocs
    for bloc in blocs:
        r = subprocess.run(["bash", "-n"], input=bloc, text=True,
                           capture_output=True)
        assert r.returncode == 0, (bloc, r.stderr)


def test_a_policy_command_never_runs_with_an_empty_CHANNEL():
    """Refuser un $CHANNEL vide avant d'appeler gcloud."""
    import shutil
    import subprocess

    from utils.deployment_inventory import (
        SECURITY_METRICS,
        policy_create_command,
        policy_update_command,
    )

    if not shutil.which("bash"):
        pytest.skip("bash absent")
    paille = 'gcloud() { printf "GCLOUD-RAN"; printf " [%s]" "$@"; echo; }\n'
    canal = "projects/p/notificationChannels/1"
    for m in [x for x in SECURITY_METRICS if x.policy]:
        for commande in (policy_create_command(m.metric, "p"),
                         policy_update_command(m.metric, "p")):
            sans = subprocess.run(
                ["bash", "-c", paille + "unset CHANNEL; POLICY=x\n" + commande],
                text=True, capture_output=True)
            assert sans.returncode != 0, commande
            assert "GCLOUD-RAN" not in sans.stdout, commande
            vide = subprocess.run(
                ["bash", "-c", paille + "CHANNEL=; POLICY=x\n" + commande],
                text=True, capture_output=True)
            assert vide.returncode != 0 and "GCLOUD-RAN" not in vide.stdout
            avec = subprocess.run(
                ["bash", "-c", paille + "CHANNEL=" + canal + "; POLICY=x\n"
                 + commande], text=True, capture_output=True)
            assert avec.returncode == 0, (commande, avec.stderr)
            assert "GCLOUD-RAN" in avec.stdout
            assert "channels=" + canal + "]" in avec.stdout, avec.stdout
        aucune = subprocess.run(
            ["bash", "-c", paille + "CHANNEL=" + canal + "; POLICY=\n"
             + policy_update_command(m.metric, "p")],
            text=True, capture_output=True)
        assert aucune.returncode != 0 and "GCLOUD-RAN" not in aucune.stdout


def _noms_des_fichiers(sous_dossier: str) -> list:
    dossier = os.path.join(_ROOT, "monitoring", sous_dossier)
    return sorted(n[:-len(".json")] for n in os.listdir(dossier)
                  if n.endswith(".json"))


def _rangee_6_10(m) -> str:
    evenements = " OR ".join("`" + e + "`" for e in m.events)
    if m.policy:
        alerte = "« " + m.policy + " »"
        ids = "`" + m.metric_key + "`, `" + m.policy_key + "`"
    else:
        alerte = "none yet — " + m.no_alert_reason
        ids = "`" + m.metric_key + "`"
    return "| `%s` | %s | %s | %s |" % (m.metric, evenements, alerte, ids)


def test_section_6_10_is_GENERATED_from_SECURITY_METRICS():
    from utils.deployment_inventory import (
        SECURITY_METRICS,
        detect_command,
        metric_create_command,
        metric_update_command,
        policy_create_command,
        policy_name_command,
        policy_update_command,
        resource_by_key,
        resource_type_check_command,
    )

    section = _section_6_10()
    assert SECURITY_METRICS
    rangees = [_rangee_6_10(m) for m in SECURITY_METRICS]
    manquantes = [r for r in rangees if r not in section]
    assert not manquantes, (
        "DEPLOYMENT.md §6.10 a dérivé de SECURITY_METRICS — régénérez ces "
        "rangées : " + repr(manquantes))
    positions = [section.index(r) for r in rangees]
    assert positions == sorted(positions)

    compteurs = [metric_create_command(m.metric) for m in SECURITY_METRICS]
    politiques = [policy_create_command(m.metric) for m in SECURITY_METRICS
                  if m.policy]
    for commande in compteurs + politiques:
        assert commande in section, commande
    assert (max(section.index(c) for c in compteurs)
            < min(section.index(c) for c in politiques))

    for commande in (metric_update_command("$M"), policy_name_command("$M"),
                     policy_update_command("$M")):
        assert commande in section, commande
    assert ('--set-notification-channels="${CHANNEL:?'
            in policy_update_command("$M"))
    assert '"${POLICY:?' in policy_update_command("$M")
    for m in SECURITY_METRICS:
        if m.policy:
            assert ('--notification-channels="${CHANNEL:?'
                    in policy_create_command(m.metric)), m.metric
    assert '="$CHANNEL"' not in section
    assert 'update "$POLICY"' not in section
    # Bash parameter expansion (${CHANNEL:?...}); PowerShell ignores this guard.
    avertissement = "Run these blocks in bash"
    assert avertissement in section
    assert section.index(avertissement) < section.index("```bash")

    for phrase in _phrases_de_fenetre():
        assert phrase in section, phrase

    for m in SECURITY_METRICS:
        cles = [m.metric_key] + ([m.policy_key] if m.policy else [])
        for cle in cles:
            assert "`" + cle + "`" in section, cle
            assert detect_command(resource_by_key(cle)) in section, cle
    assert resource_type_check_command() in section
    assert "--freshness=30d" in resource_type_check_command()

    assert "<<'JSON'" not in section
    assert "monitoring.googleapis.com/v3" not in section


def test_the_probe_finds_exactly_the_policy_of_its_FILE():
    import json

    from utils.deployment_inventory import SECURITY_METRICS, resource_by_key

    avec = [m for m in SECURITY_METRICS if m.policy]
    filtres = {}
    for m in avec:
        doc = json.loads(io.open(os.path.join(_ROOT, m.policy_file),
                                 encoding="utf-8").read())
        filtres[m.metric] = [c["conditionThreshold"]["filter"]
                             for c in doc["conditions"]]
    for m in avec:
        r = resource_by_key(m.policy_key)
        (filtre,) = [a for a in r.detect if a.startswith("--filter=")]
        cle, motif = filtre[len("--filter="):].split("~", 1)
        assert cle == "conditions.conditionThreshold.filter"
        assert motif == m.metric
        # ASCII-only to survive Windows gcloud.CMD argv encoding.
        assert all(ord(c) < 128 for c in filtre), filtre
        for autre, conditions in filtres.items():
            trouve = any(re.search(motif, f) for f in conditions)
            assert trouve == (autre == m.metric), (m.metric, autre)


def test_one_inventory_row_per_monitoring_file_named_IN_FULL():
    from utils.deployment_inventory import RESOURCES, SECURITY_METRICS

    decrire = ("gcloud", "logging", "metrics", "describe")
    prefixe = "--filter=conditions.conditionThreshold.filter~"
    compteurs = _noms_des_fichiers("metrics")
    politiques = _noms_des_fichiers("policies")
    assert compteurs and politiques

    decrits = [r.detect[4] for r in RESOURCES if r.detect[:4] == decrire]
    assert sorted(decrits) == compteurs
    surveilles = [a[len(prefixe):] for r in RESOURCES for a in r.detect
                  if a.startswith(prefixe)]
    assert sorted(surveilles) == politiques
    assert len(decrits) == len(set(decrits))
    assert len(surveilles) == len(set(surveilles))
    for m in SECURITY_METRICS:
        (ligne,) = [r for r in RESOURCES if r.key == m.metric_key]
        assert ligne.detect[:5] == decrire + (m.metric,)
        if m.policy:
            (ligne,) = [r for r in RESOURCES if r.key == m.policy_key]
            assert prefixe + m.metric in ligne.detect


def test_the_inventory_log_name_is_the_handlers():
    from utils import logging_setup
    from utils.deployment_inventory import APP_LOG_NAME

    assert APP_LOG_NAME == logging_setup.APP_LOG_NAME


def test_the_config_walk_reaches_the_monitoring_definitions():
    from utils.deployment_inventory import SECURITY_METRICS

    trouves = _fichiers_de_configuration()
    for m in SECURITY_METRICS:
        assert m.metric_file in trouves, m.metric_file
        if m.policy:
            assert m.policy_file in trouves, m.policy_file
    assert not any(f.startswith("plugin/") for f in trouves)


def test_section_5_creates_the_alerts_once_the_edge_is_armed():
    doc = _deployment_md()
    section = doc[doc.index("## 5."):doc.index("## 6.")]
    liste = section[section.index(chr(10) + "0. "):]
    assert "§6.10" in liste
    assert liste.index("§6.10") > liste.index("cf-origin-secret")


def test_the_observability_table_restates_SECURITY_METRICS_row_for_row():
    from utils.deployment_inventory import SECURITY_METRICS

    obs = io.open(os.path.join(_ROOT, "OBSERVABILITY.md"),
                  encoding="utf-8").read()
    for m in SECURITY_METRICS:
        alerte = ("« " + m.policy + " »") if m.policy else "none yet"
        rangee = "> | `%s` | %s | %s" % (
            m.metric, ", ".join("`" + e + "`" for e in m.events), alerte)
        assert rangee in obs, rangee
    assert _phrases_de_fenetre()[0] in obs


def test_exported_modules_declare_complete_literal_all():
    """Modules whose public API is read across packages must declare a literal __all__ (CodeQL py/unused-global-variable)."""
    targets = (
        ("utils.occupations", pathlib.Path(_ATHENA, "utils", "occupations.py")),
        ("utils.contact_roles", pathlib.Path(_ATHENA, "utils", "contact_roles.py")),
        ("services.comptabilite", pathlib.Path(_ATHENA, "services", "comptabilite.py")),
        ("utils.receipts", pathlib.Path(_ATHENA, "utils", "receipts.py")),
        ("utils.dav_classification", pathlib.Path(_ATHENA, "utils", "dav_classification.py")),
        ("utils.ical_tz", pathlib.Path(_ATHENA, "utils", "ical_tz.py")),
        ("utils.noms_fichiers", pathlib.Path(_ATHENA, "utils", "noms_fichiers.py")),
    )
    for mod_name, path in targets:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        public_defs: list[str] = []
        all_literals: list[str] | None = None
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if not node.name.startswith("_"):
                    public_defs.append(node.name)
            elif isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name):
                        if tgt.id == "__all__":
                            assert isinstance(node.value, ast.List), mod_name
                            all_literals = []
                            for elt in node.value.elts:
                                assert isinstance(elt, ast.Constant) and isinstance(elt.value, str), mod_name
                                all_literals.append(elt.value)
                        elif not tgt.id.startswith("_"):
                            public_defs.append(tgt.id)
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                if not node.target.id.startswith("_"):
                    public_defs.append(node.target.id)
        assert all_literals is not None, f"{mod_name} missing literal __all__"
        assert set(all_literals) == set(public_defs), (
            f"{mod_name} __all__ mismatch: "
            f"missing={set(public_defs) - set(all_literals)}, "
            f"extra={set(all_literals) - set(public_defs)}"
        )
