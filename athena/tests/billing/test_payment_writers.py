"""AST sweep pinning models.invoice.payment_updates staging to models/invoice, models/admin_ledger, and maintenance scripts."""

import ast
import pathlib

import pytest

_ROOT = pathlib.Path(__file__).resolve().parent.parent.parent

_NOT_CODE = {"tests", "static", "templates", "__pycache__", "node_modules"}

# Minimum first-party scope; actual sweep covers all first-party modules.
_REQUIRED_ROOTS = {"routes", "models", "mcp", "services", "scripts"}

_PAYMENT_WRITER = "record_payment"
# Pure payment_updates computation staged inside ledger commits (also swept).
_PAYMENT_COMPUTATION = "payment_updates"
# Deleted legacy after-commit projection names must never reappear.
_ORCHESTRATION = ("projeter_paiement", "reduire_paiement")
_WATCHED = (_PAYMENT_WRITER, _PAYMENT_COMPUTATION) + _ORCHESTRATION
_ORCHESTRATION_MODULE = "services.encaissements"


def _roots() -> list[pathlib.Path]:
    return sorted(
        p for p in _ROOT.iterdir()
        if p.is_dir() and p.name not in _NOT_CODE and not p.name.startswith(".")
        and any(p.rglob("*.py"))
    )


def _source_files() -> list[pathlib.Path]:
    files = sorted(_ROOT.glob("*.py"))
    for root in _roots():
        files += sorted(f for f in root.rglob("*.py") if "__pycache__" not in f.parts)
    return files


def _rel(path: pathlib.Path) -> str:
    return path.relative_to(_ROOT).as_posix()


def _scan(tree: ast.AST) -> tuple[dict[str, int], dict[str, int], bool]:
    """Return ``(references, definitions, imports_orchestration)`` via AST only (ignoring strings and comments)."""
    refs = dict.fromkeys(_WATCHED, 0)
    defs = dict.fromkeys(_WATCHED, 0)
    imports_module = False
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in defs:
            defs[node.name] += 1
        elif isinstance(node, ast.Name) and node.id in refs:
            if isinstance(node.ctx, ast.Store):
                defs[node.id] += 1
            else:
                refs[node.id] += 1
        elif isinstance(node, ast.Attribute) and node.attr in refs:
            refs[node.attr] += 1
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            for alias in node.names:
                if alias.name in refs:
                    refs[alias.name] += 1
                if f"{module}.{alias.name}" == _ORCHESTRATION_MODULE:
                    imports_module = True
            if module == _ORCHESTRATION_MODULE:
                imports_module = True
        elif isinstance(node, ast.Import):
            if any(a.name == _ORCHESTRATION_MODULE for a in node.names):
                imports_module = True
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name) and node.func.id in ("getattr", "hasattr")
            and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant) and node.args[1].value in refs
        ):
            refs[node.args[1].value] += 1
    return refs, defs, imports_module


@pytest.fixture(scope="module")
def sweep() -> dict[str, tuple[dict[str, int], dict[str, int], bool]]:
    out = {}
    for path in _source_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        out[_rel(path)] = _scan(tree)
    return out


def _referencing(sweep, names) -> set[str]:
    return {rel for rel, (refs, _d, _m) in sweep.items() if any(refs[n] for n in names)}


def test_the_sweep_covers_at_least_the_named_roots():
    scanned = {p.name for p in _roots()}
    assert _REQUIRED_ROOTS <= scanned, _REQUIRED_ROOTS - scanned


def test_the_sweep_ignores_strings_and_sees_every_reference_form():
    """The detector itself, on a synthetic module: prose never counts, and
    none of the evasive forms escapes."""
    prose = ast.parse('"""record_payment(x) — see projeter_paiement."""\n# reduire_paiement(\n')
    assert _scan(prose) == (dict.fromkeys(_WATCHED, 0), dict.fromkeys(_WATCHED, 0), False)

    evasive = ast.parse(
        "from models.invoice import record_payment as rp\n"
        "import services.encaissements as enc\n"
        "from services import encaissements\n"
        "enc.projeter_paiement(e)\n"
        "cb = invoice_model.reduire_paiement\n"
        "getattr(invoice_model, 'record_payment')(i, 0)\n"
        "invoice_model.payment_updates(inv, 0, None, now=n)\n"
    )
    refs, defs, imports_module = _scan(evasive)
    assert refs == {"record_payment": 2, "payment_updates": 1,
                    "projeter_paiement": 1, "reduire_paiement": 1}
    assert defs == dict.fromkeys(_WATCHED, 0)
    assert imports_module


def test_each_payment_function_is_defined_exactly_where_expected(sweep):
    """No duplicate wrappers or retired projection helpers may define payment-writing functions."""
    where = {n: {rel for rel, (_r, defs, _m) in sweep.items() if defs[n]} for n in _WATCHED}
    assert where == {
        "record_payment": {"models/invoice.py"},
        "payment_updates": {"models/invoice.py"},
        "projeter_paiement": set(),
        "reduire_paiement": set(),
    }, where


def test_the_retired_projection_is_gone_for_good(sweep):
    assert not (_ROOT / "services" / "encaissements.py").exists()
    assert _referencing(sweep, _ORCHESTRATION) == set()
    importers = {rel for rel, (_r, _d, imports_module) in sweep.items() if imports_module}
    assert importers == set(), importers


def test_record_payment_callers_are_none_outside_models(sweep):
    assert _referencing(sweep, [_PAYMENT_WRITER]) == set()


def test_payment_updates_is_staged_only_by_the_two_models(sweep):
    assert _referencing(sweep, [_PAYMENT_COMPUTATION]) == {
        "models/invoice.py",
        "models/admin_ledger.py",
    }


def test_no_request_served_module_outside_the_models_reaches_a_payment(sweep):
    """The web routes and the services write a payment ONLY through a model
    mutator (``admin_ledger.create_transaction`` / ``reverse_transaction``),
    never through the payment functions themselves — which is what makes
    the payment and its ledger entry one commit."""
    offenders = {
        rel for rel in _referencing(sweep, _WATCHED)
        if rel.startswith(("routes/", "services/", "mcp/", "dav/", "client/"))
    }
    assert offenders == set(), offenders


def test_no_connector_module_can_reach_a_payment(sweep):
    offenders = {
        rel: refs for rel, (refs, _d, imports_module) in sweep.items()
        if rel.startswith("mcp/") and (any(refs.values()) or imports_module)
    }
    assert offenders == {}, offenders
