"""Disclosure registry invariants: family partition of WRITE_TOOLS, derived instructions, and AST enforcement of NEVERS."""

import ast
import os
import pathlib
import re
import sys
from unittest import mock


sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")

with mock.patch("google.cloud.firestore.Client"):
    import mcp
    import mcp.disclosure as disclosure
    import mcp.endpoint as endpoint
    import mcp.output_schemas as output_schemas
    import mcp.tools as tools
    from models import folder as folder_model

_ATHENA = pathlib.Path(__file__).resolve().parent.parent.parent
_TEMPLATES = _ATHENA / "templates"

# Retired false claims that must never reappear on any connector surface.
KNOWN_FALSE_CLAIMS: tuple[str, ...] = (
    "se libère",
    "frees the number",
    "chaque écriture est horodatée",
    "can never edit or delete the entry",
    "re-opens the linked step",
    "« ajouté par claude » provenance line",
    "clore une tâche rattachée à une étape de protocole complète",
    "cannot edit or delete it afterwards",
    "is edited only in the app",
    "readable but read-only",
    "the only status change this connector can make",
    "can close it with complete_task but can never edit",
    "reopening a task is done in the application",
    "rouvrir une tâche se fait dans l'application",
    "jamais rouvrir une tâche close",
    "ajout à la fin — jamais de modification",
    "en lecture seule via le connecteur",
    "unpaired angle brackets are refused",
    "cannot create a protocol",
    "cannot file a signification",
    "this connector can never edit or delete it",
    "the connector sends nothing outside",
    "n'envoie jamais rien",
    "cannot be undone through this connector",
    "the lawyer's act, in the app",
    "jamais écrasés par le connecteur",
    "rouvrez-le dans l'application si ce n'était pas voulu",
    "nothing outbound at all",
    "le seul effet extérieur possible",
    "the connector's only outbound effect",
    "rendez-vous can be edited",
    "la modification reste dans athéna",
    "pour l'annuler, update_hearing",
    "en changer autre chose, faites-le dans outlook",
    "tell the user to make it in outlook",
    "make the change in outlook",
    "le client a déplacé ou annulé ce rendez-vous",
    "its name and its folder are read-only",
    "the one thing you can write is its analysis",
    "seule son analyse s'y inscrit",
    "son nom ou son dossier de classement",
    "never adds a new file to a dossier",
    "en verser un nouveau au dossier",
    "you cannot choose or invent one. the",
    "derived from the one you pick, never chosen",
    "change jamais sans vous",
    "filename, description, tags",
    "names, description and tags",
    "refused while it or the template's name",
    "lui ou le nom du gabarit nomme",
    "category and protection level, presumed",
    "niveau de protection de l'original, à confirmer",
    "lien de dépôt valable une heure",
    "le lien expire sans effet",
    "never changes an invoice's status",
    "ne change jamais le statut d'une facture",
    "cannot void an invoice",
    "ne peut pas annuler une facture",
    "cannot move one out of brouillon",
    "it never allocates an invoice number",
    "never sets an invoice status",
    "l'annulation dans l'application est la seule voie",
    "rien ne s'annule depuis le connecteur",
    "plus rien ici ne pourra les modifier",
    "is the only status change here",
    "never promoted here",
    "atterrit en brouillon et y reste",
    "lands in brouillon and stays there",
    "only tools that reach a row already carried",
    "only writes that reach a row already carried",
    "both dossiers' budget actuals change",
    "never reissued, even once voided",
    "il ne sera jamais réattribué, même si",
    "faute d'historique, une catégorie que vous aviez",
    "a document older than the marker — reads",
    "ou document antérieur à ce suivi",
    "is set at creation and can never be changed here",
    "a davx5 drain only the application performs",
    "ce que seule l'application fait",
    "it can never be changed afterwards through this connector",
    "is deliberately not accepted: closing a dossier",
    "fixez le statut à la création",
    "ne se change pas par le connecteur",
    "never touches trust accounting, identity verification",
    "à la vérification d'identité ou à la vérification des conflits",
    "not writable here and never will be",
    "mandataires are not writable",
    "never verifies an identity or a conflict",
    "au fidéicommis ou sur votre téléphone",
    "ne peut plus jamais être changé ici",
    "status` jamais modifiable ensuite",
    "il ne ferme pas un dossier",
    "connecteur ne ferme pas un dossier",
    "nothing can ever be deleted here.",
    "deleted here: a cancelled task or event is kept, with its status.",
    "the same idempotency_key is fine",
    "idempotency_key convient",
    "le fidéicommis est en lecture seule intégrale",
    "`reverse_register_entry` is the only correction:",
    "the only correction of a register entry",
    "c'est la seule correction, et l'original",
    "paiements d'honoraires — chacun inscrit",
    "chaque correction étant conservée",
    "every change is kept in the entry's revision trail",
    "ne fixe la date de fermeture qu'à la création",
    "par un « paiement d'honoraires » inscrit dans l'application.",
    "there is no de-duplication and a retry creates a second note",
    "and replaces the document's stored category",
    "an analysis replaces it)",
    "la catégorie est remplacée, le niveau",
    "posée dans l'application, est remplacée",
    "the stored category is derived from it",
    "`record_document_analysis`'s) — never over",
    "il produit aussi la <strong>note d'honoraires</strong> word d'une "
    "facture, sur le gabarit que vous avez désigné actif, toujours dans "
    "«&nbsp;projets&nbsp;» — une note identique déjà classée est rendue au "
    "lieu d'être refaite.",
    "en déplacer — jamais «&nbsp;projets&nbsp;» ni «&nbsp;reçus du "
    "portail&nbsp;», les dossiers de l'application.",
    "on the note-d'honoraires template the lawyer designated active, always "
    "into « projets »",
    "la note d'honoraires déjà générée reste dans « projets » : elle ne "
    "correspond plus à une facture en vigueur.",
    "the system folders « projets » and « reçus du portail » are the "
    "application's: never renamed, moved or recreated here (filing "
    "documents into them is allowed), and their names are reserved at the "
    "root.",
    "the two system folders",
    "« projets » | « portail »",
    "jamais les sept dossiers où l'application classe elle-même",
    "seven folders the application files into",
    "« projets » (every generated document)",
    "without the separate `athena:comptabilite` grant",
    "under the separate `athena:comptabilite` grant",
    "under their separate grant",
    "sous leur autorisation distincte",
    "autorisation distincte</strong> de celle des écritures",
    "autoriser la comptabilité",
    "accounting (athena:comptabilite)",
    "`kind` moves only between dépense and recette_autre",
    "four kinds stand outside the firm's results",
    "these four and paiement_carte",
    "the four outside the results",
    "a revenue, expense or tps/tvq total counts only",
    "(revenue) and dépense (expenses",
    "mean something only on a dépense or its correction",
    "mean something only on a dépense: no other kind",
    "a court stamp stays taxes_permis",
)
KNOWN_FALSE_PATTERNS: tuple[str, ...] = (
    r"(?<!at most )\bone of each is active",
    r"\bsignée\b",                         # Prevents matching 'consignée' via word boundary.
    r"ne peut plus les modifier(?!, sauf)",       # Phase remains reclassifiable.
    r"nothing here can modify them afterwards(?! except)",
    r"ne modifie(?:nt)? (?:jamais )?une entrée facturée",
    r"définitivement immodifiables",
    r"nothing here can touch it",
    r"neither this connector nor the application can modify it",
    r"\bcannot\b[^.]{0,80}\bverify an identity",
    r"\bne peut\b[^.]{0,80}\bvérifier une identité",
    r"\b(?:conflits|mandataires)\s+ne sont inscriptibles par aucun outil",
    r"\b(?:identity|conflict|mandataires?)\b[^.]{0,80}\bnot writable by any "
    r"tool",
    r"\bconnector\s+cannot close a dossier",
    r"closing a dossier is done (?:only )?in the application(?: only)?\s*"
    r"(?:[.;)]|$)",
    r"(?<!grant )\b(?:this|the) connector never records a payment",
    r"(?<!grant it )\bnever touches trust accounting",
    r"\bconnecteur\b[^.]{0,80}\bn'enregistre aucun paiement",
    r"\bpaiements?\s+ne sont inscriptibles par aucun outil",
    r"\btrust (?:accounting |register )?is (?:entirely |fully )?read-only",
)


def _connector_files() -> dict[str, pathlib.Path]:
    """Every connector module including subpackages."""
    root = _ATHENA / "mcp"
    return {
        "mcp/" + p.relative_to(root).as_posix(): p
        for p in sorted(root.rglob("*.py"))
        if "__pycache__" not in p.parts
    }


def _swept_files() -> dict[str, pathlib.Path]:
    return {
        rel: p for rel, p in _connector_files().items()
        if rel not in disclosure.SWEEP_EXCLUDED
    }


def test_the_families_partition_the_write_tools():
    seen: dict[str, str] = {}
    for family in disclosure.FAMILIES:
        assert family.tools, f"{family.key}: a family that grants nothing"
        for name in family.tools:
            assert name not in seen, f"{name} in {seen.get(name)} and {family.key}"
            seen[name] = family.key
    assert set(seen) == tools.WRITE_TOOLS
    assert disclosure.write_tools() == tools.WRITE_TOOLS
    keys = [f.key for f in disclosure.FAMILIES]
    labels = [f.label for f in disclosure.FAMILIES]
    assert len(keys) == len(set(keys)) and len(labels) == len(set(labels))


def test_each_family_scope_is_its_members_declared_scope():
    for family in disclosure.FAMILIES:
        assert family.scope == mcp.SCOPE_WRITE, family.key
        for name in family.tools:
            assert tools.TOOLS[name]["scope"] == family.scope, (family.key, name)



def test_instructions_name_every_write_tool_and_derive_their_counts():
    """Instructions count and name every tool visible to a write token (including ACCOUNTING and get_admin_ledger) from the registry."""
    text = endpoint.INSTRUCTIONS
    assert text == disclosure.build_instructions(tools.TOOLS)
    for name in tools.WRITE_TOOLS | {"get_admin_ledger"}:
        assert f"`{name}`" in text, name
    families = [f for f in disclosure.FAMILIES if f.tools]
    reads = len(set(tools.TOOLS) - tools.WRITE_TOOLS)
    header = (f"OUTILS : {reads} en lecture ; {len(tools.WRITE_TOOLS)} en "
              f"écriture, en {len(families)} familles :")
    assert header in text
    positions = [text.index(f"{family.label}: ") for family in families]
    assert positions == sorted(positions)
    assert positions[0] > text.index(header)
    assert "ACCOUNTING: " in text


def _screen_words(markup: str) -> int:
    """Visible text in a consent card (HTML tags and entities stripped)."""
    text = re.sub(r"<[^>]+>", " ", markup)
    text = re.sub(r"&[a-z]+;", " ", text)
    return len([w for w in text.split() if any(c.isalnum() for c in w)])


def test_each_family_names_every_member_and_has_its_short_line():
    """Every write family names all members in INSTRUCTIONS and renders a single concise line on consent."""
    for family in disclosure.FAMILIES:
        for name in family.tools:
            assert f"`{name}`" in family.instructions_en, (family.key, name)
        assert family.title_fr == family.title_fr.strip() != "", family.key
        assert len(family.title_fr.split()) <= 2, family.key
        line = family.consent_fr
        assert line == line.strip() and line[-1] not in ".;:", family.key
        assert _screen_words(line) <= 26, (family.key, _screen_words(line))
    assert len({f.title_fr for f in disclosure.FAMILIES}) == len(disclosure.FAMILIES)
    assert not (_TEMPLATES / "mcp" / "families").exists()
    assert _screen_words("mot " * 27) > 26


def test_every_promise_is_one_short_clause():
    """Promises stay short on consent; full statements live in INSTRUCTIONS and tool descriptions."""
    for never in disclosure.NEVERS:
        assert _screen_words(never.fr) <= 12, (never.key, never.fr)
        assert never.fr == never.fr.strip(), never.key


def test_no_count_is_typed_by_hand():
    """No connector string or docstring may hardcode tool or family counts."""
    number = r"(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten)"
    number_fr = r"(?:\d+|un|une|deux|trois|quatre|cinq|six|sept|huit|neuf|dix)"
    pattern = re.compile(
        rf"(?:\b{number} (?:tools read|read tools|write tools)\b"
        rf"|\bin {number} (?:write )?families\b"
        rf"|\b{number_fr} (?:outils? (?:en )?lecture|outils? (?:en )?écriture"
        rf"|en lecture|en écriture)\b"
        rf"|\ben {number_fr} (?:write )?familles\b)",
        re.IGNORECASE,
    )
    assert pattern.search("27 tools read; 22 write, in five families")
    assert pattern.search("34 en lecture ; 52 en écriture, en 13 familles")
    assert not pattern.search("kind='domaines' (20 families)")
    assert not pattern.search("kind='domaines' (20 familles)")
    for rel, path in _connector_files().items():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                assert not pattern.search(node.value), (rel, node.value[:80])


def test_the_instructions_follow_the_registry(monkeypatch):
    registry = dict(tools.TOOLS)
    base = disclosure.build_instructions(registry, 50)
    assert ("Les outils d'écriture n'apparaissent que si l'avocat a accordé "
            "la portée `athena:write`.") in base
    assert "athena:comptabilite" not in base
    assert "`expected_etag` = `etag` lu" in base
    for name in tools.TOOLS:
        if tools.TOOLS[name].get("concurrency") in ("optional", "required"):
            props = tools.TOOLS[name]["input_schema"]["properties"]
            assert "expected_etag" in props or "expected_etags" in props, name
    registry["zz_extra_read"] = {"input_schema": {}}
    grown = disclosure.build_instructions(registry, 50)
    assert f"{len(registry) - len(tools.WRITE_TOOLS)} en lecture" in grown
    assert "jusqu'à 7 lignes par appel" in disclosure.build_instructions(
        dict(tools.TOOLS), 7)


def test_the_instructions_carry_the_lot_0a_rules():
    text = endpoint.INSTRUCTIONS
    core = disclosure.safety_core_en()
    assert "`expected_etag`" in core and "n'a rien écrit" in core
    assert "ENREGISTRÉE — NE PAS RÉESSAYER" in core and "NE PAS réessayer" in core
    assert "réessayer avec la MÊME clé" in core
    assert "`updated_via`" in text and "`mcp_updated_at`" in text
    assert "la facture annulée garde son n°" in (
        tools.TOOLS["import_invoice"]["description"])


def test_the_consent_context_is_the_registry_said_once():
    """Consent context orders every family line and promise clause from the registry once."""
    context = disclosure.consent_context()
    assert set(context) == {"write_families", "nevers"}
    lines = context["write_families"]
    assert [line.key for line in lines] == [f.key for f in disclosure.FAMILIES]
    for line, family in zip(lines, disclosure.FAMILIES):
        assert line.title_fr == family.title_fr
        assert str(line.consent_fr) == family.consent_fr
    assert [str(n) for n in context["nevers"]] == [n.fr for n in disclosure.NEVERS]
    assert not hasattr(disclosure, "write_summary_fr")
    assert all(not hasattr(n, "summary_fr") for n in disclosure.NEVERS)


def _references(tree: ast.AST) -> set[str]:
    """Every identifier reference reachable in source (excluding definitions and string literals)."""
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Store):
            found.add(node.id)
        elif isinstance(node, ast.Attribute):
            found.add(node.attr)
        elif isinstance(node, ast.ImportFrom):
            found.update(alias.name for alias in node.names)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in ("getattr", "hasattr")
            and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant)
            and isinstance(node.args[1].value, str)
        ):
            found.add(node.args[1].value)
    return found


def _imported_modules(tree: ast.AST) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
            found.update(f"{node.module}.{alias.name}" for alias in node.names)
    return found


def _call_name(node: ast.Call) -> str:
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    if isinstance(node.func, ast.Name):
        return node.func.id
    return ""


def _calls_missing(tree: ast.AST, call: str, keyword: str) -> list[int]:
    return [
        node.lineno for node in ast.walk(tree)
        if isinstance(node, ast.Call) and _call_name(node) == call
        and not any(k.arg == keyword for k in node.keywords)
    ]


def _calls_to(tree: ast.AST, call: str) -> int:
    return sum(
        1 for node in ast.walk(tree)
        if isinstance(node, ast.Call) and _call_name(node) == call
    )


def violations(
    files: dict[str, str], *, tool_code: "frozenset[str] | set[str]" = (
        disclosure.TOOL_CODE_MODULES),
) -> list[str]:
    """Every NEVER breach in *files* (tool-code rules also apply to TOOL_CODE_MODULES and reached services)."""
    out: list[str] = []
    for rel, source in sorted(files.items()):
        if rel in disclosure.SWEEP_EXCLUDED:
            continue
        tree = ast.parse(source)
        refs = _references(tree)
        modules = _imported_modules(tree)
        for never in disclosure.NEVERS:
            patterns = list(never.forbidden)
            if rel in tool_code:
                patterns += list(never.forbidden_in_tool_code)
            for pattern in patterns:
                for ident in sorted(refs):
                    if re.fullmatch(pattern, ident):
                        out.append(f"{rel}: {never.key} forbids {ident}")
            for module in never.forbidden_modules:
                if module in modules:
                    out.append(f"{rel}: {never.key} forbids importing {module}")
            for call, keyword in never.required_keywords:
                for line in _calls_missing(tree, call, keyword):
                    out.append(
                        f"{rel}:{line}: {never.key} — {call}() without {keyword}="
                    )
    return out


def _sources() -> dict[str, str]:
    return {rel: p.read_text(encoding="utf-8") for rel, p in _connector_files().items()}


def _service_names(source: str) -> set[str]:
    """All `services` module names imported by *source*."""
    names: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and node.module:
            if node.module == "services":
                names.update(alias.name for alias in node.names)
            elif node.module.startswith("services."):
                names.add(node.module.split(".", 2)[1])
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("services."):
                    names.add(alias.name.split(".", 2)[1])
    return names


def services_reached(
    files: dict[str, str], read: "dict[str, str] | None" = None,
) -> dict[str, str]:
    """Transitive `{services/X.py: source}` reachable from connector modules."""
    out: dict[str, str] = {}
    pending = sorted({n for src in files.values() for n in _service_names(src)})
    while pending:
        name = pending.pop()
        rel = f"services/{name}.py"
        if rel in out:
            continue
        if read is not None:
            source = read.get(name)
        else:
            path = _ATHENA / "services" / f"{name}.py"
            source = path.read_text(encoding="utf-8") if path.exists() else None
        if source is None:
            continue
        out[rel] = source
        pending.extend(sorted(_service_names(source) - {
            r.split("/", 1)[1][:-3] for r in out}))
    return out


def test_no_connector_module_breaks_a_never():
    sources = _sources()
    reached = services_reached(sources)
    assert violations(
        {**sources, **reached},
        tool_code=disclosure.TOOL_CODE_MODULES | set(reached),
    ) == []


def test_the_sweep_follows_the_services_the_tools_reach():
    assert "services/protocoles.py" in services_reached(_sources())
    planted = {"relay": "from services import deep as d\n",
               "deep": "note_model.delete_note(n)\nref.delete()\n"}
    for form in ("from services import relay as r\n",
                 "from services.relay import something\n",
                 "import services.relay\n"):
        files = {"mcp/probe.py": form}
        reached = services_reached(files, read=planted)
        assert set(reached) == {"services/relay.py", "services/deep.py"}
        found = violations({**files, **reached},
                           tool_code=set(reached))
        assert any(v.startswith("services/deep.py: delete forbids "
                                "delete_note") for v in found), found
        assert any(v == "services/deep.py: delete forbids delete"
                   for v in found), found


def test_the_sweep_reads_every_connector_module_but_the_registry():
    swept = set(_swept_files())
    assert {"mcp/handlers.py", "mcp/tools.py", "mcp/endpoint.py",
            "mcp/write_support.py"} <= swept
    assert "mcp/disclosure.py" not in swept
    assert disclosure.SWEEP_EXCLUDED == {"mcp/disclosure.py"}
    assert disclosure.TOOL_CODE_MODULES <= swept


def test_the_sweep_ignores_strings_and_sees_every_reference_form():
    prose = {"mcp/probe.py": (
        '"""record_payment(x) — void_invoice, delete_task."""\n'
        '# update_kyc_status(\n'
        'MESSAGE = "toggle_task_complete create_transaction"\n'
    )}
    assert violations(prose) == []
    evasive = {
        "mcp/probe_a.py": "from models.invoice import record_payment as rp\n",
        "mcp/probe_b.py": "import services.encaissements as enc\n",
        "mcp/probe_c.py": "from services import encaissements\n",
        "mcp/probe_d.py": "cb = task_model.toggle_task_complete\n",
        "mcp/probe_e.py": "getattr(invoice_model, 'record_payment')(i)\n",
        "mcp/probe_f.py": "note_model.delete_note(n)\n",
        "mcp/probe_g.py": "invoice_model.create_invoice(d, [], [], {})\n",
        "mcp/probe_h.py": "import utils.courriel\n",
    }
    found = violations(evasive)
    for rel in evasive:
        assert any(v.startswith(rel) for v in found), (rel, found)


def test_each_forbidden_pattern_is_caught_on_a_planted_call():
    for never in disclosure.NEVERS:
        for pattern in never.forbidden:
            ident = pattern.replace(r"\w+", "x")
            assert re.fullmatch(pattern, ident), pattern
            found = violations({"mcp/probe.py": f"model.{ident}(1)\n"})
            assert any(f"{never.key} forbids {ident}" in v for v in found), (pattern, found)
        for pattern in never.forbidden_in_tool_code:
            ident = pattern.replace(r"\w+", "x")
            planted = f"ref.{ident}()\n"
            assert any(never.key in v for v in violations({"mcp/handlers.py": planted}))
            assert violations({"mcp/store.py": planted}) == []


def test_the_required_keyword_sweep_has_something_to_check():
    tree = ast.parse(_sources()["mcp/handlers.py"])
    for never in disclosure.NEVERS:
        for call, keyword in never.required_keywords:
            assert _calls_to(tree, call) >= 1, call
            assert _calls_missing(tree, call, keyword) == []


def test_the_forbidden_inputs_are_declared_by_no_write_tool():
    for never in disclosure.NEVERS:
        for tool, prop in never.forbidden_inputs:
            targets = tools.WRITE_TOOLS if tool == "*" else {tool}
            assert targets <= set(tools.TOOLS), (never.key, tool)
            for name in targets:
                props = tools.TOOLS[name]["input_schema"].get("properties", {})
                assert prop not in props, (never.key, name, prop)


def test_every_behavioural_test_exists():
    for never in disclosure.NEVERS:
        if not never.behavioural_test:
            continue
        path, _, name = never.behavioural_test.partition("::")
        tree = ast.parse((_ATHENA / path).read_text(encoding="utf-8"))
        defs = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
        assert name in defs, never.behavioural_test


def test_every_never_is_backed_by_a_mechanism_and_speaks_both_languages():
    keys = [n.key for n in disclosure.NEVERS]
    assert len(keys) == len(set(keys))
    for never in disclosure.NEVERS:
        assert never.fr.strip() and never.en.strip(), never.key
        assert (
            never.forbidden or never.forbidden_modules
            or never.forbidden_in_tool_code or never.required_keywords
            or never.forbidden_inputs or never.behavioural_test
        ), f"{never.key}: a promise nothing enforces"
        assert not never.fr.rstrip().endswith((";", ".", "&nbsp;;")), never.key
        assert never.en in endpoint.INSTRUCTIONS, never.key


def test_the_registry_is_pure():
    """disclosure.py must never import models or services (tools.py imports it at load time)."""
    tree = ast.parse((_ATHENA / "mcp" / "disclosure.py").read_text(encoding="utf-8"))
    # Check lazy function-body imports too (a lazy model import initializes Firestore).
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    assert imported <= {"__future__", "dataclasses", "typing", "markupsafe", "mcp"}, imported


def test_the_registry_names_forbidden_calls_only_as_strings():
    """No connector module may contain payment-writer call syntax even in raw text sweeps."""
    needle = "record_payment" + "("
    for rel, source in _sources().items():
        assert needle not in source, rel


def _docstring_nodes(tree: ast.AST) -> set[int]:
    """AST ids of docstring constants (maintainer prose never emitted to clients)."""
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef,
                             ast.AsyncFunctionDef)):
            body = node.body
            if (body and isinstance(body[0], ast.Expr)
                    and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)):
                out.add(id(body[0].value))
    return out


def _connector_strings() -> list[tuple[str, str]]:
    """Every non-docstring string literal emitted by connector modules."""
    out = []
    for rel, source in _sources().items():
        tree = ast.parse(source)
        docstrings = _docstring_nodes(tree)
        for node in ast.walk(tree):
            if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                    and id(node) not in docstrings):
                out.append((rel, node.value))
    return out


def _false_claims_in(text: str) -> list[str]:
    lowered = text.lower()
    hits = [c for c in KNOWN_FALSE_CLAIMS if c in lowered]
    hits += [p for p in KNOWN_FALSE_PATTERNS if re.search(p, text, re.IGNORECASE)]
    return hits


def test_no_known_false_claim_in_the_connector_texts():
    offenders = [
        (rel, hits, value[:100]) for rel, value in _connector_strings()
        if (hits := _false_claims_in(value))
    ]
    assert offenders == [], offenders
    assert _false_claims_in(endpoint.INSTRUCTIONS) == []
    for name, spec in tools.TOOLS.items():
        assert _false_claims_in(spec["description"]) == [], name


def test_the_false_claim_detector_is_not_vacuous():
    for claim in KNOWN_FALSE_CLAIMS:
        assert _false_claims_in(f"xx {claim.upper()} yy")
    assert _false_claims_in("horodatée et signée «&nbsp;Claude&nbsp;»")
    assert not _false_claims_in("aucune signification consignée")
    assert _false_claims_in("le connecteur ne peut plus les modifier. Pour")
    assert not _false_claims_in("le connecteur ne peut plus les modifier, sauf leur phase")
    assert _false_claims_in("nothing here can modify them afterwards, and")
    assert not _false_claims_in("nothing here can modify them afterwards except")
    assert _false_claims_in("Le connecteur ne modifie jamais une entrée facturée")
    assert _false_claims_in("ni l'application ne modifient une entrée facturée")
    assert not _false_claims_in("Le connecteur ne corrige jamais une entrée facturée")
    assert _false_claims_in("once invoiced nothing here can touch it.")
    assert _false_claims_in(
        "neither this connector nor the application can modify it, and")


def test_the_lot_2a_texts_say_what_files_and_templates_do():
    """FILES and TEMPLATES tool descriptions state upload, Projets, and presumed-category invariants."""
    text = endpoint.INSTRUCTIONS
    assert "FILES: " in text and "TEMPLATES: " in text
    assert text.index("FILES: ") < text.index("TEMPLATES: ")
    desc = {name: spec["description"] for name, spec in tools.TOOLS.items()}
    assert re.search(r"storage\.googleapis\.com", desc["begin_upload"])
    assert "dans son répertoire « Projets »" in desc["fill_gabarit"]
    assert "Une `category` écrite ici est PRÉSUMÉE" in desc["update_document"]
    assert "catégorie ici = PRÉSUMÉE" in text
    keys = {n.key: n for n in disclosure.NEVERS}
    link = keys["link"]
    assert "`begin_upload`" in link.en and "`upload_url`" in link.en
    assert "écriture seule" in link.en
    assert {"get_signed_url", "sign_blob_url", "generate_signed_url",
            "build_folder_zip_url"} <= set(link.forbidden)
    assert "rétablissable" in keys["template_version"].en
    assert {"document", "confirm", "active_template"} <= set(keys)
    analyse = next(f for f in disclosure.FAMILIES if f.key == "analyse")
    assert "jamais sur celle de l'avocat" in analyse.instructions_en
    assert "sur tout document déjà analysé" in (
        tools.TOOLS["update_document"]["description"])
    desc = tools.TOOLS["record_document_analysis"]["description"]
    assert "conservée avec alerte `analyse.divergence_categorie`" in desc
    assert "with his confirmation" not in desc
    assert "une confirmation antérieure ne couvre jamais un nouveau passage" in desc
    assert "Fournir une `sous_nature` de la table fermée" in desc
    assert "remplace toute catégorie présumée/défaut" in desc
    assert "JAMAIS celle choisie par l'avocat" in desc
    assert "pas les modèles" in tools.TOOLS["get_document_text"]["description"]
    assert "un gabarit n'est pas un document" in text
    assert "Ne jamais remettre de lien pour lire ou télécharger un fichier stocké" in text
    lines = {f.key: f for f in disclosure.FAMILIES}
    assert lines["files"].title_fr != lines["templates"].title_fr
    assert "<strong>transformé en gabarit</strong>" in lines["templates"].consent_fr


def test_complete_task_describes_the_refusal_it_now_makes():
    desc = tools.TOOLS["complete_task"]["description"]
    assert "Ne rouvre pas une tâche fermée" in desc
    assert "REFUSÉ" in desc
    assert "complete_task" in tools.EDIT_TOOLS


def test_the_lot_3b_texts_say_what_billing_does():
    """BILLING tool descriptions and instructions state invoice numbering, freeze, budget, and import rules."""
    OUTPUT_SCHEMAS = output_schemas.OUTPUT_SCHEMAS

    billing = next(f for f in disclosure.FAMILIES if f.key == "billing")
    assert billing.tools == ("create_invoice", "update_invoice",
                             "create_budget_version")
    assert "preview_invoice" in billing.instructions_en
    assert "get_budget" in billing.instructions_en
    for fragment in ("CONSOMME à jamais le prochain numéro",
                     "corrige un brouillon", "sans rien envoyer"):
        assert fragment in billing.instructions_en, fragment
    keys = {n.key for n in disclosure.NEVERS}
    assert {"payment", "invoice_paid", "invoice_send", "invoice_sources"} <= keys

    desc = {name: spec["description"] for name, spec in tools.TOOLS.items()}
    assert "Consomme définitivement" in desc["create_invoice"]
    assert "BROUILLON :" in desc["update_invoice"]
    assert "refusée si paiement actif" in desc["update_invoice"]
    assert "Jamais `payée` ici" in desc["update_invoice"]
    assert "marquée envoyée" in desc["list_invoices"]
    assert "référence du PDF client « Estimation »" in desc["create_budget_version"]
    assert "`update_invoice` marque `envoyée` sur mot de l'avocat" in desc["import_invoice"]
    assert "promote it" not in desc["import_invoice"]
    assert "promouvoir" not in desc["import_invoice"]
    assert "sur mot de l'avocat" in desc["update_invoice"]
    assert "requis pour paiement fidéicommis, art." in desc["update_invoice"]
    assert "une facture émise ne se corrige qu'en l'annulant puis créant une nouvelle" in (
        desc["update_invoice"])
    assert "Sources gelées (sauf phase via `set_*_phase_bulk`) jusqu'à annulation" in (
        desc["create_invoice"])
    import_status = OUTPUT_SCHEMAS["import_invoice"]["properties"]["entity"][
        "properties"]["status"]["description"]
    assert "update_invoice does" in import_status

    reclassify = next(f for f in disclosure.FAMILIES if f.key == "reclassify")
    assert "même sur une entrée portée à une facture" in reclassify.instructions_en
    assert "(seule l'annulation de facture la libère)" in reclassify.instructions_en
    assert "seule l'annulation de facture la libère" in endpoint.INSTRUCTIONS

    assert "non facturable = 0 $" in desc["update_time_entry"]
    assert "avec son impact budgétaire" in desc["update_expense"]

    importing = next(f for f in disclosure.FAMILIES if f.key == "import")
    assert "n'alloue JAMAIS de numéro" in importing.instructions_en
    assert "jamais réémis" in desc["create_invoice"]
    assert "un n° importé n'est réimportable qu'après suppression à l'app" in desc["update_invoice"]
    assert "réimportable seulement après suppression à l'app" in desc["import_invoice"]
    with mock.patch("google.cloud.firestore.Client"):
        import mcp.handlers as _handlers
    assert _handlers._NUMBER_IS_PERMANENT.startswith(
        "Le numéro {number} est consommé DÉFINITIVEMENT : la numérotation de "
        "l'année")
    assert "issue incertaine" in desc["create_invoice"].lower()
    assert "avec la MÊME clé" in desc["create_invoice"]

    assert "catégorie antérieure au suivi autre qu'« autre »" in (
        desc["update_document"])



def test_the_lot_4b_texts_say_what_the_dossier_tools_do():
    """DOSSIERS texts disclose DAV drain/restore, status repair, and party-link detach semantics."""
    dossiers = next(f for f in disclosure.FAMILIES if f.key == "dossiers")
    assert dossiers.tools == ("set_dossier_status", "update_dossier_party")
    for fragment in ("VIDE sa collection DavX5", "le contact reste"):
        assert fragment in dossiers.instructions_en, fragment
    status_desc = tools.TOOLS["set_dossier_status"]["description"]
    party_desc = tools.TOOLS["update_dossier_party"]["description"]
    for fragment in ("alertes coupées", "Même statut"):
        assert fragment in status_desc, fragment
    for fragment in ("avec fidéicommis sur ce dossier", "partie signifiée",
                     "pour ajouter : `update_dossier`"):
        assert fragment in party_desc, fragment
    keys = {n.key: n for n in disclosure.NEVERS}
    assert "dossier_status" not in keys
    assert ("détacher une partie ou un mandataire retire un LIEN, le contact "
            "reste") in keys["delete"].en
    assert "le contact reste" in dossiers.consent_fr
    text = endpoint.INSTRUCTIONS
    assert "DOSSIERS: " in text
    assert "can never be changed here" not in text
    desc = {name: spec["description"] for name, spec in tools.TOOLS.items()}
    assert "set_dossier_status" in desc["update_dossier"]
    assert "update_dossier_party" in desc["update_dossier"]
    assert "set_dossier_status" in (
        tools.TOOLS["create_dossier"]["input_schema"]["properties"]["status"]
        ["description"])



def test_the_lot_4b_texts_say_what_the_contact_tools_do():
    """CONTACTS texts disclose presumed KYC status, link-only mandataire detach, and no-confirm rule."""
    contacts = next(f for f in disclosure.FAMILIES if f.key == "contacts")
    assert contacts.tools == ("update_partie_mandataire", "record_kyc_status")
    for fragment in ("PRÉSUMÉE", "compte comme NON faite"):
        assert fragment in contacts.instructions_en, fragment
    kyc_desc = tools.TOOLS["record_kyc_status"]["description"]
    for fragment in ("reste OUVERT dans `get_coverage_report`",
                     "jamais confirmé ici",
                     "REFUSÉ sur statut décidé",
                     "`notes` AJOUTÉES sous"):
        assert fragment in kyc_desc, fragment
    assert "contact subsiste" in (
        tools.TOOLS["update_partie_mandataire"]["description"])
    keys = {n.key: n for n in disclosure.NEVERS}
    assert "trust_identity" not in keys
    assert "trust" not in keys
    kyc_never = keys["kyc"]
    assert "confirm_kyc_status" in kyc_never.forbidden
    assert ("update_kyc_status", "source") in kyc_never.required_keywords
    assert ("*", "identity_verified_source") in kyc_never.forbidden_inputs
    assert kyc_never.in_core
    assert ("CONFIRMER une vérification d'identité ou de conflits, ni écraser "
            "celle décidée ou confirmée par l'avocat") == kyc_never.en
    assert "<strong>confirmer</strong>" in kyc_never.fr
    assert "ni changer la vôtre" in kyc_never.fr
    assert ("<strong>présumées</strong> jusqu'à votre confirmation"
            in contacts.consent_fr)
    text = endpoint.INSTRUCTIONS
    assert "CONTACTS: " in text
    assert kyc_never.en in disclosure.safety_core_en()
    desc = {name: spec["description"] for name, spec in tools.TOOLS.items()}
    assert "record_kyc_status" in desc["create_partie"]
    assert "update_partie_mandataire" in desc["update_partie"]
    assert "`*_presumed`" in desc["get_partie"]


def test_the_lot_4b_text_step_says_what_the_phone_and_the_record_keep():
    """DOSSIERS and CONTACTS tool descriptions state drain repair, presumed KYC, CAS, and link rows."""
    OUTPUT_SCHEMAS = output_schemas.OUTPUT_SCHEMAS

    status_desc = tools.TOOLS["set_dossier_status"]["description"]
    assert ("Entre `actif` et `en_attente`, rien ne change au téléphone"
            in status_desc)
    assert "`warnings` indiquent statut déplacé" in status_desc
    contacts = next(f for f in disclosure.FAMILIES if f.key == "contacts")
    assert "compte comme NON faite" in contacts.instructions_en

    text = endpoint.INSTRUCTIONS
    assert ("`stale_etag`, même sans `expected_etag`, n'a rien écrit"
            ) in disclosure.safety_core_en()
    assert "réessayer selon `warnings` si un dossier refuse" in (
        tools.TOOLS["update_dossier_party"]["description"])
    assert "`*_source` \"mcp\"" in text
    assert "« [AAAA-MM-JJ — inscrit par Claude] »" in text

    dossiers = next(f for f in disclosure.FAMILIES if f.key == "dossiers")
    assert "(votre téléphone suit)" in dossiers.consent_fr

    deletions = tools.TOOLS["list_deletions"]["description"]
    assert "LIENS détachés" in deletions
    assert "le contact subsiste" in deletions
    row = OUTPUT_SCHEMAS["list_deletions"]["properties"]["items"]["items"][
        "properties"]
    assert "a LINK detached" in row["entity_type"]["description"]
    assert "REPRESENTED" in row["title"]["description"]
    assert "the side it left" in row["status"]["description"]

    assert _false_claims_in(
        "this connector cannot create a protocol, verify an identity or file")
    assert _false_claims_in("le connecteur ne peut pas vérifier une identité")
    assert not _false_claims_in(
        "It never CONFIRMS an identity or conflict-of-interest check")


def test_review_of_the_lot_4b_text_step():
    """set_dossier_status description qualifies drain repair when another writer changed status mid-call."""
    desc = tools.TOOLS["set_dossier_status"]["description"]
    assert "`warnings` indiquent statut déplacé" in desc
    assert "relire `get_dossier` puis NOUVELLE clé" in desc
    assert desc.count("unless") <= 1 and desc.count("sauf") <= 1, desc
    assert "en cours" in desc and "MÊME clé" in desc
    assert "interrompu" in desc and "NOUVELLE clé" in desc
    core = disclosure.safety_core_en()
    assert "encore en cours" in core and "NOUVELLE clé si rien écrit" in core

    for true in (
        "A cancelled task or event is kept, with its status.",
        "Terminer la dernière tâche ne ferme pas un dossier.",
        "complete_task never closes anything else: it cannot close a "
        "dossier.",
        "Closing a dossier is done in the application or by "
        "set_dossier_status.",
        "Trust account numbers are not writable by any tool.",
    ):
        assert not _false_claims_in(true), true
    for false in (
        "NOTHING in Athéna can EVER be DELETED here: a cancelled task or "
        "event is kept, with its status.",
        "La vérification d'identité et la vérification de conflits ne sont "
        "inscriptibles par aucun outil",
        "Vérification d'identité, vérification de conflits et mandataires "
        "ne sont inscriptibles par aucun outil",
        "Il ne ferme pas un dossier",
        "This connector cannot close a dossier.",
        "Closing a dossier is done in the application only.",
        "Identity and conflict checks are not writable by any tool.",
        "Les paiements ne sont inscriptibles par aucun outil.",
    ):
        assert _false_claims_in(false), false


def test_the_lot_5_texts_state_the_final_never_set():
    """ACCOUNTING NEVERS and register promises are stated uniformly across all tokens."""
    keys = {n.key: n for n in disclosure.NEVERS}
    assert "trust" not in keys

    payment = keys["payment"]
    assert "hors des registres comptables" in payment.fr
    assert payment.in_core
    assert payment.en == "inscrire un paiement hors des registres comptables"
    for name in ("record_trust_entry", "record_admin_entry"):
        assert "INSCRIT UN PAIEMENT" in tools.TOOLS[name]["description"], name

    register = ["register_delete", "register_setup", "register_transfer",
                "trust_withdrawal", "fee_invoice", "fee_payee", "account_number"]
    order = [n.key for n in disclosure.NEVERS]
    assert [k for k in order if k in register] == register
    listed_fr = " ".join(keys[k].fr for k in register)
    listed_en = " ".join(keys[k].en for k in register)
    for fr, en in (
        ("<strong>supprimer</strong> une écriture",
         "Ne jamais supprimer une écriture comptable"),
        ("<strong>concilier</strong>", "conciliation"),
        ("modifier un compte", "créer ou modifier un compte"),
        ("<strong>virer des fonds</strong> du fidéicommis entre dossiers",
         "Ne jamais virer des fonds du fidéicommis entre dossiers"),
        ("<strong>en espèces</strong>", "en espèces (art. 57"),
        (None, "facture papier"),
        ("facture <strong>non envoyée</strong>", "non envoyée"),
        (None, "imputant une provision"),
        ("d'un autre client",
         "un autre client que celui dont les fonds sortent du fidéicommis"),
        (None, "ou sans client nommé dans un dossier à plusieurs clients"),
        ("à un autre que <strong>vous ou votre cabinet</strong>",
         "à un autre bénéficiaire que l'avocat ou son cabinet"),
        ("<strong>numéro de compte</strong>",
         "de numéro de transit ou de compte bancaire"),
    ):
        assert fr is None or fr in listed_fr, fr
        assert en in listed_en, en

    delete = keys["register_delete"]
    assert ("une écriture au fidéicommis ne se corrige que par "
            "contre-passation") in delete.en
    assert "`update_admin_entry` tant qu'elle est modifiable" in delete.en
    assert delete.en.startswith("Ne jamais supprimer une écriture comptable :")
    assert set(delete.forbidden) == {"delete_transaction", "delete_card_payment"}
    assert keys["register_transfer"].forbidden == ("create_inter_dossier_transfer",)
    assert "create_inter_dossier_transfer" not in keys["register_setup"].forbidden
    assert keys["register_transfer"].behavioural_test.endswith(
        "test_a_transfer_between_dossiers_is_never_reversed_here")
    assert keys["trust_withdrawal"].forbidden_inputs == (("*", "cash_receipt_id"),)
    assert keys["fee_invoice"].forbidden_inputs == (("*", "invoice_external_ref"),)
    source = (_ATHENA / "tests" / "mcp" / "test_mcp_accounting.py").read_text(encoding="utf-8")
    body = source[source.index(
        "def " + keys["fee_invoice"].behavioural_test.partition("::")[2]):]
    body = body[:body.index("\ndef ")]
    assert 'invoice_external_ref' in body and '"provision" in str(provision)' in body
    assert '"envoyée" in str(draft)' in body
    assert 'facture_autre_client' in body and 'facture_sans_client' in body
    assert keys["fee_payee"].behavioural_test.endswith(
        "test_d23_the_payee_is_the_lawyer_or_his_firm")

    accounting = next(f for f in disclosure.FAMILIES if f.key == "accounting")
    assert ("compenser et contre-passer des écritures au fidéicommis et au "
            "registre d'administration") in accounting.consent_fr
    assert "`reverse_register_entry`" in accounting.instructions_en
    assert tools.TOOLS["reverse_register_entry"]["description"].startswith(
        "COMPTABILITÉ — ÉCRITURE. Seule correction d'une écriture en "
        "fidéicommis ou d'une écriture admin verrouillée")
    assert "garde 25 révisions" in tools.TOOLS["update_admin_entry"]["description"]

    for k in register:
        assert keys[k].en in endpoint.INSTRUCTIONS, k
    assert payment.en in endpoint.INSTRUCTIONS
    assert payment.en in disclosure.safety_core_en()


def test_the_lot_5_false_claim_entries_bite_and_spare_the_true_sentences():
    for false in (
        "Le fidéicommis est en lecture seule intégrale. Aucun outil n'y écrit.",
        "Le connecteur ne change aucun statut de facture et n'enregistre "
        "aucun paiement.",
        "This connector never records a payment.",
        "It never touches trust accounting.",
        "Trust accounting is read-only here.",
        "`reverse_register_entry` is the only correction: a fee payment…",
        "Without the separate `athena:comptabilite` grant this connector "
        "never records a payment; under it, a payment exists only as a "
        "register entry.",
        "Without the separate `athena:comptabilite` grant it never touches "
        "trust accounting.",
    ):
        assert _false_claims_in(false), false
    for true in (
        endpoint.INSTRUCTIONS,
        "Without the `athena:write` grant this connector never records a "
        "payment; under it, a payment exists only as a register entry.",
        "get_trust_balance is read-only.",
        "cet outil n'inscrit aucun paiement",
    ):
        assert not _false_claims_in(true), true


def test_the_2026_10_05_false_claim_entries_bite_on_the_texts_that_stood():
    """Retired accounting-scope claims fail KNOWN_FALSE_CLAIMS while true replacements pass."""
    for false in (
        "Une <strong>autorisation distincte</strong> de celle des écritures, "
        "qui porte sur les <strong>registres comptables</strong>",
        "Si vous cochez «&nbsp;Autoriser la comptabilité&nbsp;», ce "
        "connecteur pourra inscrire",
        "Autoriser la comptabilité (fidéicommis et administration)",
        "inscrire un <strong>paiement</strong> autrement que par une "
        "écriture aux registres comptables, avec la case «&nbsp;Autoriser "
        "la comptabilité&nbsp;»",
        "Without the separate `athena:comptabilite` grant it never writes "
        "to trust accounting — neither the trust register nor the "
        "administration ledger.",
        "Accounting tools appear only under the SEPARATE "
        "`athena:comptabilite` grant; `athena:write` never stands in for it.",
        "The accounting tools appear under the SEPARATE `athena:comptabilite` "
        "grant, which this authorization holds;",
        "ACCOUNTING (athena:comptabilite) — READ. The administration ledger",
        "a payment is recorded only as an entry of the accounting registers "
        "(in the application, or with the accounting tools under their "
        "separate grant), never by this tool.",
        "contre-passez d'abord l'écriture qui l'a soldée (dans "
        "l'application, ou par les outils comptables sous leur autorisation "
        "distincte).",
    ):
        assert _false_claims_in(false), false
    line = next(f for f in disclosure.FAMILIES if f.key == "accounting").consent_fr
    assert "fidéicommis" in line
    for true in (
        endpoint.INSTRUCTIONS,
        line,
        tools.TOOLS["get_admin_ledger"]["description"],
        tools.TOOLS["create_invoice"]["description"],
        tools.TOOLS["update_invoice"]["description"],
        "Les outils d'écriture n'apparaissent que si l'avocat a accordé la "
        "portée `athena:write`.",
        "Cet accès inclut les soldes des fonds détenus en fidéicommis "
        "(comptabilité en fidéicommis)",
        "L'écriture est une autorisation distincte de la lecture.",
    ):
        assert not _false_claims_in(true), true[:80]


def test_the_texts_name_the_natures_outside_the_results():
    """Admin ledger descriptions derive non-result kinds, allowed moves, and tax-total exclusions from model."""
    with mock.patch("google.cloud.firestore.Client"):
        from models import admin_ledger as al

    accounting = next(f for f in disclosure.FAMILIES if f.key == "accounting")
    line = accounting.consent_fr
    assert "registre d'administration" in line

    record = tools.TOOLS["record_admin_entry"]["description"]
    update = tools.TOOLS["update_admin_entry"]["description"]
    ledger = tools.TOOLS["get_admin_ledger"]["description"]
    for kind in tools._ADMIN_ENTRY_KINDS:
        assert kind in record, kind
    for kind in tools._ADMIN_EDIT_KINDS:
        assert kind in update, kind
    for fragment in (
        "retrait avocat",
        "Hors résultats : `prélèvement` (retrait avocat), `apport`",
        "compte externe en `counterparty`",
        "`remise_tps_tvq`/`remboursement_tps_tvq` (sans dossier ; intérêts/pénalités à part)",
        "Honoraires fidéicommis = `record_trust_entry`",
    ):
        assert fragment in record, fragment
    assert "jamais le mode préautorisé" in (
        tools.TOOLS["record_admin_entry"]["input_schema"]["properties"]["kind"]
        ["description"])
    end = update.index(" sans dossier")
    no_dossier = update[update.rindex(". ", 0, end) + 2:end]
    for kind in al.NO_DOSSIER_KINDS:
        assert kind in no_dossier, kind
    for name in ("record_admin_entry", "update_admin_entry"):
        prop = tools.TOOLS[name]["input_schema"]["properties"]["dossier_id"]
        never_text = prop["description"]
        never_text = never_text[never_text.index("jamais"):]
        for kind in al.NO_DOSSIER_KINDS:
            assert kind in never_text, (name, kind)
    for fragment in (
        "`kind` conserve le sens bancaire",
        "seul `dépense` <-> `recette_autre`",
        "contrepasser/réinscrire",
        "`ventilation`/`category` requis si `dépense`/`remboursement_depense`",
        "`dossier_id=\"\"`",
    ):
        assert fragment in update, fragment
    by_sign: dict[str, list] = {}
    for kind in tools._ADMIN_EDIT_KINDS:
        by_sign.setdefault(al._KIND_DIRECTION[kind], []).append(kind)
    for sign, plural in (("déboursé", "déboursés"), ("recette", "recettes")):
        kinds = by_sign[sign]
        assert (", ".join(f"`{k}`" for k in kinds[:-1])
                + f" et `{kinds[-1]}` ({plural})") in update
        for a in kinds:
            for b in kinds:
                assert al.kind_move_allowed(a, b), (a, b)
    across = {(a, b) for a in tools._ADMIN_EDIT_KINDS
              for b in tools._ADMIN_EDIT_KINDS
              if al._KIND_DIRECTION[a] != al._KIND_DIRECTION[b]
              and al.kind_move_allowed(a, b)}
    assert across == {("dépense", "recette_autre"), ("recette_autre", "dépense")}
    outside = (set(al.VALID_KINDS) - set(al.REVENUE_KINDS)
               - set(al.EXPENSE_KINDS) - set(al.REFUND_KINDS) - {al.REVERSAL_KIND})
    assert set(al.NON_RESULT_KINDS) | {"paiement_carte"} == outside
    never = ledger[ledger.index("Hors résultats ni total"):]
    for kind in sorted(outside):
        assert kind in never, kind
    for kind in al.REVENUE_KINDS + al.EXPENSE_KINDS + al.REFUND_KINDS:
        assert kind not in never, kind
    assert "dépenses = `dépense` moins `remboursement_depense`" in ledger
    assert "seuls avec net/TPS/TVQ significatifs" in ledger
    assert "Revenus = `encaissement_facture` et `recette_autre`" in ledger
    assert "(solde TPS/TVQ)" in ledger

    retired = ("`kind` moves only between dépense and recette_autre (its "
               "sign follows).")
    assert _false_claims_in(retired)
    for retired in (
        "interne). Four kinds stand OUTSIDE the firm's results — no",
        "These four and paiement_carte enter no revenue, expense or tax total.",
        "`category` or `ventilation` (the four outside the results get the "
        "ledger's own split, no TPS/TVQ, whatever their amount).",
        "kind, status or category filter. A revenue, expense or TPS/TVQ total "
        "counts only encaissement_facture and recette_autre",
    ):
        assert _false_claims_in(retired), retired
    for true in (line, record, update, ledger):
        assert not _false_claims_in(true), true[:80]


def _role_descriptions(schema, out: list) -> list:
    """Every `(key, description)` of `system_role` / `folder_system_role` across *schema*."""
    if isinstance(schema, dict):
        for key, sub in (schema.get("properties") or {}).items():
            if key in ("system_role", "folder_system_role"):
                out.append((key, str(sub.get("description") or "")))
        for sub in schema.values():
            _role_descriptions(sub, out)
    elif isinstance(schema, list):
        for sub in schema:
            _role_descriptions(sub, out)
    return out


def test_every_role_description_names_the_seven_system_roles():
    """Role descriptions name all seven system roles from the folder model."""
    roles = folder_model.VALID_SYSTEM_ROLES
    assert len(roles) == 7
    found = []
    for tool, schema in output_schemas.OUTPUT_SCHEMAS.items():
        for key, text in _role_descriptions(schema, []):
            found.append(tool)
            missing = [r for r in roles if f"« {r} »" not in text]
            assert not missing, (tool, key, missing)
    assert {"fill_gabarit", "create_document", "manage_folder",
            "move_documents", "list_documents"} <= set(found)


def test_the_folder_texts_name_every_system_folder():
    """manage_folder description names every system folder from the tree."""
    desc = tools.TOOLS["manage_folder"]["description"]
    names = folder_model.SYSTEM_FOLDER_NAMES.values()
    assert len(set(names)) == 7
    for name in names:
        assert f"« {name} »" in desc, name
    assert "Répertoires système (`system_role`, non renommables ni déplaçables ici)" in desc


def _filing_leaves_by_parent() -> dict[str, list[str]]:
    """System leaf folders grouped by system parent in tree order."""
    names = folder_model.SYSTEM_FOLDER_NAMES
    parents = folder_model.SYSTEM_FOLDER_PARENTS
    parent_roles = {p for p in parents.values() if p}
    grouped: dict[str, list[str]] = {}
    for role in folder_model.VALID_SYSTEM_ROLES:
        if role not in parent_roles:
            grouped.setdefault(names[parents[role]], []).append(names[role])
    return grouped


def test_the_folder_texts_say_the_application_files_into_four_and_locks_three_parents():
    """Folder descriptions accurately distinguish the four filing leaves from their three locked parents."""
    grouped = _filing_leaves_by_parent()
    assert sum(len(v) for v in grouped.values()) == 4
    assert len(grouped) == 3
    names = folder_model.SYSTEM_FOLDER_NAMES
    parents = folder_model.SYSTEM_FOLDER_PARENTS
    by_name = {n: r for r, n in names.items()}
    for parent_name in grouped:
        assert parents[by_name[parent_name]] == "", parent_name
    desc = tools.TOOLS["manage_folder"]["description"]
    for parent, leaves in grouped.items():
        fr = (" et ".join(f"« {n} »" for n in leaves) + f" sous « {parent} »")
        assert fr in desc, fr
    assert "et ces trois parents" in desc
    retired = (
        "en déplacer — jamais les sept dossiers où l'application classe "
        "elle-même&nbsp;: «&nbsp;Mandat&nbsp;» et ses sous-dossiers "
        "«&nbsp;Factures&nbsp;» et «&nbsp;Déboursés&nbsp;», "
        "«&nbsp;Interne&nbsp;» et «&nbsp;Projets&nbsp;», «&nbsp;Autres&nbsp;» "
        "et «&nbsp;Reçus du portail&nbsp;»."
    )
    assert _false_claims_in(retired), retired
    assert _false_claims_in(
        "Seven folders are the application's: the seven folders the "
        "application files into itself.")
    assert not _false_claims_in(desc)


def test_the_default_tree_texts_are_true_and_trip_no_false_claim():
    desc = {n: s["description"] for n, s in tools.TOOLS.items()}
    for true in (
        desc["manage_folder"], desc["create_document"], desc["fill_gabarit"],
        desc["create_dossier"],
        "La note d'honoraires déjà générée reste classée au dossier : elle "
        "ne correspond plus à une facture en vigueur.",
        "<strong>toujours</strong> dans «&nbsp;Projets&nbsp;»",
        "« Projets » and « Reçus du portail » stay reserved names at the ROOT.",
        "« mandat » | « factures » | « debourses » | « correspondance » | "
        "« portail » | « interne » | « projets »",
    ):
        assert not _false_claims_in(true), true[:80]
    assert "dans son répertoire « Projets » (sous « Travaux »)" in desc["fill_gabarit"]
    assert ("dans « Factures » (sous « Mandat »"
            in desc["create_document"])
    assert "Atterrissent dans « Projets » sauf `folder_id`" in desc["create_document"]
    assert "Crée l'arborescence par défaut" in desc["create_dossier"]
    for false in (
        "The system folders « Projets » and « Reçus du portail » are the "
        "application's: never renamed, moved or recreated here (filing "
        "documents INTO them is allowed), and their names are reserved at "
        "the root.",
        "« projets » | « portail » for a system folder",
        "— the two SYSTEM folders, which cannot be renamed",
        "La note d'honoraires déjà générée reste dans « Projets » : elle ne "
        "correspond plus à une facture en vigueur.",
    ):
        assert _false_claims_in(false), false


def test_only_the_receipt_handlers_reach_the_receipt_filing_service():
    """Only receipt upload/read handlers reach services/pieces_justificatives.py."""
    sources = _sources()
    reached = services_reached(sources)
    assert "services/protocoles.py" in reached
    assert "services/pieces_justificatives.py" in reached
    importers = sorted(rel for rel, src in sources.items()
                       if "pieces_justificatives" in _service_names(src))
    assert importers == ["mcp/handlers.py"]
    tree = ast.parse(sources["mcp/handlers.py"])
    aliases = {a.asname or a.name for node in tree.body
               if isinstance(node, ast.ImportFrom) and node.module == "services"
               for a in node.names if a.name == "pieces_justificatives"}
    assert len(aliases) == 1
    callers: dict[str, set] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            used = {sub.attr for sub in ast.walk(node)
                    if isinstance(sub, ast.Attribute)
                    and isinstance(sub.value, ast.Name)
                    and sub.value.id in aliases}
            if used:
                callers[node.name] = used
    assert callers == {
        "_bound_receipt": {"admissible"},
        "_receipt_dossier_copy": {"admissible", "verser_recu_au_dossier",
                                  "REFUSEE", "INCERTAINE"},
        "_receipt_copy_document_id": {"etat_des_copies"},
    }, callers
