"""AST boundary checks ensuring MCP cannot import models/piece_identite, name its subcollection, or reach routes."""

import ast
import importlib
import inspect
import os
import pathlib
import re
import sys
from unittest import mock

import pytest

ATHENA = pathlib.Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ATHENA))

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")

with mock.patch("google.cloud.firestore.Client"):
    importlib.import_module("mcp.handlers")  # the handlers get_handler resolves
    from mcp import disclosure, tools
    from models import piece_identite as pi

# Boundary: mcp/, services/, dav/, utils/, and root modules (routes/ checked separately).
CONNECTOR_PACKAGES = ("mcp", "services", "dav")
HELPER_PACKAGES = ("utils",)
MODULE = pi.__name__
PACKAGE, _, LEAF = MODULE.rpartition(".")
SUBCOLLECTION = pi.SUBCOLLECTION
OWNER = MODULE.replace(".", "/") + ".py"
ASK = pi.has_proofs_strict.__name__


def test_the_names_the_sweeps_look_for_are_the_model_s():
    assert (MODULE, PACKAGE, LEAF) == (
        "models.piece_identite", "models", "piece_identite")
    assert SUBCOLLECTION == "pieces_identite"
    assert (OWNER, ASK) == ("models/piece_identite.py", "has_proofs_strict")


def _read(root: pathlib.Path, paths) -> dict[str, str]:
    """``{"mcp/x.py": source}`` of *paths*, named relative to *root*."""
    return {path.relative_to(root).as_posix(): path.read_text(encoding="utf-8")
            for path in sorted(paths)}


def _package_paths(root: pathlib.Path) -> list[pathlib.Path]:
    """Every module of the connector packages and of the helpers under
    *root*, at any depth (section 4 reads these alone)."""
    return [path for package in CONNECTOR_PACKAGES + HELPER_PACKAGES
            for path in (root / package).rglob("*.py")]


def _swept_sources(root: pathlib.Path) -> dict[str, str]:
    """What sections 1 and 2 read under *root*: every module of the
    connector packages and of the helpers, at any depth, and the root's
    own modules (``main.py``, ``config.py``… — discovered, never listed)."""
    return _read(root, [*root.glob("*.py"), *_package_paths(root)])

# ── 1. No connector-side module imports the proofs model ───────────────


def _call_name(node: ast.Call) -> str:
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    if isinstance(node.func, ast.Name):
        return node.func.id
    return ""


def _strings_in(nodes) -> list[str]:
    return [sub.value for node in nodes for sub in ast.walk(node)
            if isinstance(sub, ast.Constant) and isinstance(sub.value, str)]


def _sys_modules_keys(node: ast.AST) -> list[str]:
    """Return string constants looked up in sys.modules."""
    if isinstance(node, ast.Subscript):
        owner, keys = node.value, [node.slice]
    elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
          and node.func.attr == "get"):
        owner, keys = node.func.value, node.args[:1]
    else:
        return []
    if getattr(owner, "attr", getattr(owner, "id", None)) != "modules":
        return []
    return _strings_in(keys)


def _sys_modules_reach(node: ast.AST) -> bool:
    """Return AST nodes looking up the proofs model in sys.modules."""
    return any(LEAF in key for key in _sys_modules_keys(node))


def proof_model_imports(source: str) -> list[int]:
    """Lines of *source* importing or dynamically looking up models.piece_identite."""
    return [node.lineno for node in _proof_model_reaches(ast.parse(source))]


def _proof_model_reaches(tree: ast.AST) -> list[ast.AST]:
    """AST nodes reaching models.piece_identite."""
    found: list[ast.AST] = []
    for node in ast.walk(tree):
        if _sys_modules_reach(node):
            found.append(node)
            continue
        if isinstance(node, ast.Import):
            if any(alias.name == MODULE or alias.name.startswith(MODULE + ".")
                   for alias in node.names):
                found.append(node)
        elif isinstance(node, ast.ImportFrom):
            names = {alias.name for alias in node.names}
            parts = (node.module or "").split(".") if node.module else []
            if node.level == 0:
                full = node.module or ""
                if (full == MODULE or full.startswith(MODULE + ".")
                        or (full == PACKAGE and LEAF in names)):
                    found.append(node)
            elif LEAF in parts or LEAF in names:
                found.append(node)
        elif isinstance(node, ast.Call):
            name = _call_name(node)
            arguments = [*node.args, *(k.value for k in node.keywords)]
            if name in ("import_module", "__import__") and any(
                    LEAF in text for text in _strings_in(arguments)):
                found.append(node)
            elif name in ("getattr", "hasattr") and LEAF in _strings_in(
                    node.args[1:2]):
                found.append(node)
        elif isinstance(node, ast.Attribute) and node.attr == LEAF:
            found.append(node)
    return found


def test_no_connector_side_module_imports_the_proofs_model():
    sources = _swept_sources(ATHENA)
    assert {"mcp/handlers.py", "mcp/tools.py", "dav/carddav.py",
            "services/comptabilite.py", "utils/kyc.py", "utils/cabinet.py",
            "main.py", "config.py", "security.py"} <= set(sources)
    offenders = {rel: lines for rel, source in sources.items()
                 if (lines := proof_model_imports(source))}
    assert offenders == {}

def test_the_sweeps_walk_the_helpers_and_the_root_modules(tmp_path):
    plant = 'from models import piece_identite\nNAME = "pieces_identite"\n'
    walked = {"mcp/handlers.py", "services/comptabilite.py", "dav/carddav.py",
              "utils/kyc.py", "utils/sous/module.py", "main.py", "config.py"}
    left_out = {"models/dossier.py", "routes/parties.py", "tests/test_x.py",
                "scripts/x.py", "client/main.py", "static/x.py",
                "templates/x.py", "utils/notes.txt"}
    for rel in walked | left_out:
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(plant, encoding="utf-8")
    sources = _swept_sources(tmp_path)
    assert set(sources) == walked
    assert all(proof_model_imports(source) and subcollection_mentions(source)
               for source in sources.values())

def test_the_import_sweep_sees_the_real_importer():
    source = (ATHENA / "models" / "partie.py").read_text(encoding="utf-8")
    assert proof_model_imports(source)

@pytest.mark.parametrize("snippet", [
    "from models import piece_identite\n",
    "import models.piece_identite\n",
    "from models.piece_identite import list_proofs\n",
    'importlib.import_module("models.piece_identite")\n',
    "from models import piece_identite as pi\n",
    "from models import (partie, piece_identite)\n",
    "import models.piece_identite as pi\n",
    "from models.piece_identite import SUBCOLLECTION as S\n",
    "def f():\n    from models import piece_identite\n    return piece_identite\n",
    "from importlib import import_module\nm = import_module('models.piece_identite')\n",
    'importlib.import_module(".piece_identite", package="models")\n',
    '__import__("models.piece_identite")\n',
    '__import__("models", fromlist=["piece_identite"])\n',
    "import models\nrows = models.piece_identite.list_proofs(pid)\n",
    'import models\nmodule = getattr(models, "piece_identite")\n',
    "from .models import piece_identite\n",
    "import sys\nrows = sys.modules['models.piece_identite'].list_proofs_strict(p)\n",
    "import sys\nm = sys.modules.get('models.piece_identite')\n",
    "from sys import modules\nm = modules['models.piece_identite']\n",
])
def test_the_import_sweep_catches_every_form(snippet):
    assert proof_model_imports(snippet), snippet


@pytest.mark.parametrize("snippet", [
    "from models import partie\n",
    "import models.partie\n",
    "from models import piece_justificative\n",
    '"""Proofs live in models.piece_identite — never read here."""\n',
    "# from models import piece_identite\n",
    'NOTE = "importlib.import_module(\'models.piece_identite\')"\n',
    'x = CACHE["models.piece_identite"]\n',
    "import sys\nm = sys.modules['models.partie']\n",
])
def test_the_import_sweep_ignores_look_alikes_and_prose(snippet):
    assert proof_model_imports(snippet) == [], snippet

# ── 2. No registered tool handler names the subcollection ──────────────


def subcollection_mentions(source: str) -> list[int]:
    """Lines naming the subcollection in text or concatenated string literals."""
    lines = [number for number, line in enumerate(source.splitlines(), 1)
             if SUBCOLLECTION in line]
    lines += [node.lineno for node in ast.walk(ast.parse(source))
              if isinstance(node, ast.Constant) and isinstance(node.value, str)
              and SUBCOLLECTION in node.value]
    return sorted(set(lines))

def test_every_registered_handler_lives_in_a_swept_package():
    roots = [(ATHENA / package).resolve() for package in CONNECTOR_PACKAGES]
    assert tools.TOOLS, "the registry is empty"
    for name in tools.TOOLS:
        handler = inspect.unwrap(tools.get_handler(name))
        path = pathlib.Path(inspect.getsourcefile(handler)).resolve()
        assert any(root in path.parents for root in roots), (name, path)


def test_no_connector_side_module_names_the_subcollection():
    sources = _swept_sources(ATHENA)
    assert {"mcp/handlers.py", "utils/storage_identity.py",
            "main.py"} <= set(sources)
    offenders = {rel: lines for rel, source in sources.items()
                 if (lines := subcollection_mentions(source))}
    assert offenders == {}

def test_the_subcollection_scan_sees_the_owner():
    source = (ATHENA / "models" / "piece_identite.py").read_text(
        encoding="utf-8")
    assert subcollection_mentions(source)

@pytest.mark.parametrize("snippet", [
    'ref = db.collection("parties").document(p).collection("pieces_identite")\n',
    'rows = db.collection_group("pieces_identite").stream()\n',
    'path = f"parties/{pid}/pieces_identite/{proof_id}"\n',
    'NAME = ("pieces_"\n        "identite")\n',
    "# the pieces_identite subcollection\n",
])
def test_the_subcollection_scan_catches_every_spelling(snippet):
    assert subcollection_mentions(snippet), snippet


@pytest.mark.parametrize("snippet", [
    'ref.collection("analyses")\n',
    'kyc = partie.get("kyc_document_ids", [])\n',
    'label = "Preuves d\'identité"\n',
])
def test_the_subcollection_scan_ignores_other_names(snippet):
    assert subcollection_mentions(snippet) == [], snippet

# ── 3. models/partie only asks has_proofs_strict in delete_partie ───────


def proof_model_uses(source: str) -> dict[str, set[str]]:
    """Map top-level function names to attributes accessed on models.piece_identite."""
    tree = ast.parse(source)
    aliases: set[str] = set()
    direct: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level == 0:
            if node.module == PACKAGE:
                aliases.update(a.asname or a.name for a in node.names
                               if a.name == LEAF)
            elif node.module == MODULE:
                direct.update(a.asname or a.name for a in node.names)
        elif isinstance(node, ast.Import):
            aliases.update(a.asname for a in node.names
                           if a.name == MODULE and a.asname)

    def reached(scope: ast.AST) -> set[str]:
        names: set[str] = set()
        for node in ast.walk(scope):
            if (isinstance(node, ast.Attribute)
                    and isinstance(node.value, ast.Name)
                    and node.value.id in aliases):
                names.add(node.attr)
            elif isinstance(node, ast.Name) and node.id in direct:
                names.add(node.id)
        return names

    uses: dict[str, set[str]] = {}
    for statement in tree.body:
        scope = (statement.name if isinstance(
            statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            else "<module>")
        if found := reached(statement):
            uses.setdefault(scope, set()).update(found)
    return uses


ASKER = "models/partie.py"
ASKER_FUNCTION = "delete_partie"
REACHED_MODEL = "models/dossier.py"


def _model_sources(root: pathlib.Path) -> dict[str, str]:
    """``{"models/x.py": source}`` of every model under *root*."""
    return _read(root, (root / "models").rglob("*.py"))


def _top_level_function(tree: ast.Module, name: str) -> ast.FunctionDef:
    found = [node for node in tree.body
             if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
             and node.name == name]
    assert len(found) == 1, f"{len(found)} top-level {name}(), one expected"
    return found[0]


def _ask_offences(source: str) -> list[int]:
    """Lines inside delete_partie reaching piece_identite other than has_proofs_strict."""
    function = _top_level_function(ast.parse(source), ASKER_FUNCTION)
    allowed: set[int] = set()
    aliases: set[str] = set()
    for node in ast.walk(function):
        if not isinstance(node, ast.ImportFrom) or node.level:
            continue
        if node.module == PACKAGE and LEAF in {a.name for a in node.names}:
            allowed.add(id(node))
            aliases.update(a.asname or a.name for a in node.names
                           if a.name == LEAF)
        elif node.module == MODULE and all(a.name == ASK for a in node.names):
            allowed.add(id(node))
    asking = {id(node.value) for node in ast.walk(function)
              if isinstance(node, ast.Attribute) and node.attr == ASK}
    lines = [node.lineno for node in _proof_model_reaches(function)
             if id(node) not in allowed]
    lines += [node.lineno for node in ast.walk(function)
              if isinstance(node, ast.Name) and node.id in aliases
              and isinstance(node.ctx, ast.Load) and id(node) not in asking]
    return lines


def proofs_reach_offences(sources: dict[str, str]) -> dict[str, list[int]]:
    """Map models to lines exceeding the allowed has_proofs_strict check in delete_partie."""
    offences: dict[str, list[int]] = {}
    for rel, source in sorted(sources.items()):
        if rel == OWNER:
            continue
        lines = proof_model_imports(source)
        if rel == ASKER:
            function = _top_level_function(ast.parse(source), ASKER_FUNCTION)
            lines = [line for line in lines
                     if not function.lineno <= line <= function.end_lineno]
            lines += _ask_offences(source)
        if lines:
            offences[rel] = sorted(set(lines))
    return offences


def test_partie_reaches_only_the_yes_no_check_and_only_to_delete():
    """models/partie.py may reach piece_identite only via has_proofs_strict inside delete_partie."""
    sources = _model_sources(ATHENA)
    assert {OWNER, ASKER, REACHED_MODEL} <= set(sources)
    assert proofs_reach_offences(sources) == {}
    users = {}
    for rel, source in sources.items():
        if rel == OWNER:
            continue
        if uses := proof_model_uses(source):
            users[rel] = uses
    assert users == {"models/partie.py": {"delete_partie": {"has_proofs_strict"}}}


def _plant(source: str, snippet: str, placement: str) -> tuple[str, int]:
    """Insert *snippet* into *source* relative to delete_partie and return line offset."""
    lines = source.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    indent = ""
    if placement == "end":
        index = len(lines)
    else:
        function = _top_level_function(ast.parse(source), ASKER_FUNCTION)
        if placement == "before":
            index = min([function.lineno] + [decorator.lineno for decorator
                                             in function.decorator_list]) - 1
        else:
            index = function.end_lineno
            if placement == "inside":
                indent = " " * function.body[-1].col_offset
    body = "".join(indent + line for line in snippet.splitlines(keepends=True))
    return "".join(lines[:index]) + body + "".join(lines[index:]), index

UNFOLLOWED_FORMS = {
    "unaliased import": (
        "import models.piece_identite\n"
        "def planted(pid):\n"
        "    return models.piece_identite.list_proofs_strict(pid)\n"),
    "relative module import": (
        "def planted(pid):\n"
        "    from . import piece_identite\n"
        "    return piece_identite.list_proofs_strict(pid)\n"),
    "relative module import, aliased": (
        "def planted(pid):\n"
        "    from . import piece_identite as proofs\n"
        "    return proofs.list_proofs_strict(pid)\n"),
    "relative name import": (
        "def planted(pid):\n"
        "    from .piece_identite import list_proofs_strict\n"
        "    return list_proofs_strict(pid)\n"),
    "importlib": (
        "def planted(pid):\n"
        "    import importlib\n"
        '    module = importlib.import_module("models.piece_identite")\n'
        "    return module.list_proofs_strict(pid)\n"),
}


@pytest.mark.parametrize("host, placement", [
    (REACHED_MODEL, "end"),
    (ASKER, "before"),
    (ASKER, "after"),
])
@pytest.mark.parametrize("form", sorted(UNFOLLOWED_FORMS))
def test_a_reach_outside_delete_partie_is_refused_in_any_form(
        form, host, placement):
    snippet = UNFOLLOWED_FORMS[form]
    source, offset = _plant((ATHENA / host).read_text(encoding="utf-8"),
                            snippet, placement)
    planted = sorted({offset + line for line in proof_model_imports(snippet)})
    assert planted
    assert proofs_reach_offences({host: source}) == {host: planted}

UNFOLLOWED_INSIDE = {
    "importlib": (
        "import importlib\n"
        'rows = importlib.import_module("models.piece_identite")'
        ".list_proofs_strict(partie_id)\n",
        [2]),
    "relative import": (
        "from . import piece_identite as proofs\n"
        "rows = proofs.list_proofs_strict(partie_id)\n",
        [1]),
    "unaliased import": (
        "import models.piece_identite\n"
        "rows = models.piece_identite.list_proofs_strict(partie_id)\n",
        [1, 2]),
    "the module handed on": (
        "module = piece_identite\n"
        "rows = module.list_proofs_strict(partie_id)\n",
        [1]),
    "list_proofs_strict renamed has_proofs_strict": (
        "from models.piece_identite import (\n"
        "    list_proofs_strict as has_proofs_strict)\n"
        "rows = has_proofs_strict(partie_id)\n",
        [1]),
}


@pytest.mark.parametrize("form", sorted(UNFOLLOWED_INSIDE))
def test_inside_delete_partie_only_the_question_is_asked(form):
    snippet, refused = UNFOLLOWED_INSIDE[form]
    source, offset = _plant((ATHENA / ASKER).read_text(encoding="utf-8"),
                            snippet, "inside")
    assert proofs_reach_offences({ASKER: source}) == {
        ASKER: [offset + line for line in refused]}

def test_the_connector_may_not_call_delete_partie():
    patterns = [pattern for never in disclosure.NEVERS
                for pattern in never.forbidden]
    assert any(re.fullmatch(pattern, "delete_partie") for pattern in patterns)

@pytest.mark.parametrize("snippet, expected", [
    ("from models import piece_identite\n"
     "def get_partie(pid):\n    return piece_identite.list_proofs(pid)\n",
     {"get_partie": {"list_proofs"}}),
    ("import models.piece_identite as pi\n"
     "def partie_to_vcard(p):\n    return pi.get_proof_strict(p, 'x')\n",
     {"partie_to_vcard": {"get_proof_strict"}}),
    ("from models.piece_identite import list_proofs_strict as lps\n"
     "ROWS = lps('p1')\n",
     {"<module>": {"lps"}}),
    ("def delete_partie(pid):\n"
     "    from models import piece_identite\n"
     "    def _delete(txn):\n"
     "        return piece_identite.has_proofs_strict(pid, transaction=txn)\n"
     "    return _delete(None)\n",
     {"delete_partie": {"has_proofs_strict"}}),
])
def test_the_use_sweep_catches_what_it_claims(snippet, expected):
    assert proof_model_uses(snippet) == expected

# ── 4. No connector-side package imports the web routes ──────────────────

ROUTES = "routes"


def _names_routes(name: str) -> bool:
    """Return True if *name* targets the routes package."""
    name = name.lstrip(".")
    return name == ROUTES or name.startswith(ROUTES + ".")


def routes_imports(source: str) -> list[int]:
    """Lines of *source* importing or looking up the routes package."""
    found: list[int] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = ([node.module] if node.module
                     else [alias.name for alias in node.names])
        elif (isinstance(node, ast.Call)
              and _call_name(node) in ("import_module", "__import__")):
            names = _strings_in([*node.args,
                                 *(k.value for k in node.keywords)])
        else:
            names = _sys_modules_keys(node)
        if any(_names_routes(name) for name in names):
            found.append(node.lineno)
    return found


def test_no_connector_side_package_imports_the_routes():
    """Connector packages and helpers never import routes/ (which read proofs for the web)."""
    sources = _read(ATHENA, _package_paths(ATHENA))
    assert {"mcp/handlers.py", "mcp/tools.py", "dav/carddav.py",
            "services/comptabilite.py", "utils/kyc.py"} <= set(sources)
    assert [rel for rel in sources if "/" not in rel] == []
    offenders = {rel: lines for rel, source in sources.items()
                 if (lines := routes_imports(source))}
    assert offenders == {}

def test_no_model_nor_root_module_but_main_imports_the_routes():
    sources = _read(ATHENA, [*(ATHENA / "models").rglob("*.py"),
                             *ATHENA.glob("*.py")])
    assert {ASKER, REACHED_MODEL, "main.py", "security.py"} <= set(sources)
    offenders = {rel: lines for rel, source in sources.items()
                 if rel != "main.py" and (lines := routes_imports(source))}
    assert offenders == {}

def test_the_routes_sweep_sees_the_blueprints_main_registers():
    source = (ATHENA / "main.py").read_text(encoding="utf-8")
    assert routes_imports(source)

@pytest.mark.parametrize("snippet", [
    "from routes import parties\n",
    "import routes\n",
    "import routes.parties as rp\n",
    "from routes.parties import parties_bp\n",
    "def f():\n    from routes import parties\n    return parties\n",
    "from ..routes import parties\n",
    "from .. import routes\n",
    'importlib.import_module("routes.parties")\n',
    "from importlib import import_module\nm = import_module('routes')\n",
    'importlib.import_module(".parties", package="routes")\n',
    'importlib.import_module(".routes", package="mcp")\n',
    '__import__("routes.parties")\n',
    "import sys\nm = sys.modules['routes.parties']\n",
    "from sys import modules\nm = modules.get('routes.parties')\n",
])
def test_the_routes_sweep_catches_every_form(snippet):
    assert routes_imports(snippet), snippet


@pytest.mark.parametrize("snippet", [
    "import routes_legacy\n",
    'importlib.import_module("routes_legacy")\n',
    '"""Hoisted out of ``routes/invoices.py`` (routes.invoices)."""\n',
    "# from routes import parties\n",
    'NOTE = "from routes import parties"\n',
    "import sys\nm = sys.modules['models.partie']\n",
])
def test_the_routes_sweep_ignores_look_alikes_and_prose(snippet):
    assert routes_imports(snippet) == [], snippet
