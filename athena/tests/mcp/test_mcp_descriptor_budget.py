"""Connector descriptor and server-instructions byte/character budget."""

import json
import os
import sys
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("FIREBASE_PROJECT_ID", "test-project")
os.environ.setdefault("FIREBASE_STORAGE_BUCKET", "test-bucket")
os.environ.setdefault("AUTHORIZED_USER_EMAIL", "test@example.com")

with mock.patch("google.cloud.firestore.Client"):
    import mcp.tools as tools

TOTAL_CAP = 225_000
PER_TOOL_CAP = 7_200


def _model_visible_bytes() -> dict[str, int]:
    sizes = {}
    for descriptor in tools.list_tool_descriptors(None):
        assert "outputSchema" not in descriptor
        sizes[descriptor["name"]] = len(
            json.dumps(descriptor, ensure_ascii=False).encode("utf-8")
        )
    return sizes


def test_the_measure_covers_every_tool_and_excludes_only_the_output_schema():
    """Model-visible bytes exclude server-side OUTPUT_SCHEMAS and duplicate titles."""
    sizes = _model_visible_bytes()
    assert set(sizes) == set(tools.TOOLS)
    assert tools.ACCOUNTING_WRITE_TOOLS | {"get_admin_ledger"} <= set(sizes)
    descriptors = tools.list_tool_descriptors(None)
    assert {d["name"] for d in descriptors} == set(tools.TOOLS)
    for d in descriptors:
        assert list(d.keys()) == [
            "name", "title", "description", "inputSchema", "annotations"
        ]


def test_no_single_tool_exceeds_the_per_tool_budget():
    over = {n: s for n, s in _model_visible_bytes().items() if s > PER_TOOL_CAP}
    assert not over, (
        "model-visible descriptor over the per-tool budget of "
        f"{PER_TOOL_CAP} bytes: "
        + ", ".join(f"{n} = {s} bytes" for n, s in sorted(over.items(), key=lambda x: -x[1]))
    )


# Claude Code truncates descriptions and instructions at 2,048 chars (CLAUDE_CODE_MAX_MCP_DESCRIPTION_LENGTH).
DESCRIPTION_CUT = 900


def test_no_tool_description_passes_the_client_s_cut():
    over = {
        d["name"]: len(d["description"])
        for d in tools.list_tool_descriptors(None)
        if len(d["description"]) > DESCRIPTION_CUT
    }
    assert not over, (
        f"tool descriptions past the {DESCRIPTION_CUT}-character cut a real "
        "client applies — tighten the wording, or move reference detail "
        "into the input-property description it concerns: "
        + ", ".join(f"{n} = {c}" for n, c in sorted(over.items())))


def test_the_whole_surface_stays_within_the_total_budget():
    sizes = _model_visible_bytes()
    total = sum(sizes.values())
    largest = sorted(sizes.items(), key=lambda x: -x[1])[:5]
    assert total <= TOTAL_CAP, (
        f"all {len(sizes)} descriptors weigh {total} model-visible bytes, over "
        f"the {TOTAL_CAP}-byte budget; the largest: "
        + ", ".join(f"{n} = {s}" for n, s in largest)
    )


def test_bytes_are_counted_as_utf8_not_as_escapes():
    """« é » is two bytes on the wire; ASCII escaping would overcount French descriptions."""
    assert len(json.dumps("é", ensure_ascii=False).encode("utf-8")) == 4
    assert len(json.dumps("é").encode("utf-8")) == 8

INSTRUCTIONS_CAP = 8_000
_CORE_MARKERS = (
    "NOYAU DE SÉCURITÉ",
    "JAMAIS, quel que soit l'outil :",
    "rien SUPPRIMER",
    "inscrire un paiement hors des registres comptables",
    "ENVOYER une facture",
    "CONFIRMER une vérification d'identité ou de conflits",
    "`decide_rendez_vous`",
    "annule la réunion Outlook du client",
    "UN SEUL effet joint un tiers hors du cabinet",
    "confirmer avec l'utilisateur sauf instruction permanente",
    "idempotency_key",
    "MÊME clé",
    "INTERROMPU",
    "NOUVELLE clé si rien écrit",
    "« ENREGISTRÉE — NE PAS RÉESSAYER »",
    "`expected_etag`",
    "stale_etag",
    "relire et refaire sur l'état actuel",
    "Lire la description de l'outil d'abord",
)
_CONVENTION_MARKERS = (
    "CONVENTIONS :",
    "français",
    "Markdown", "HTML brut refusé",
    "`*_cents`", "`*_display`", "(CAD)",
    "ISO 8601 America/Montreal",
    "dates seules `AAAA-MM-JJ`",
    "UUIDv4", "verbatim",
    "n'ajoutez aucune mention, conservez celles d'un texte renvoyé",
    "`created_via` à la création", "`updated_via`", "`mcp_updated_at`",
    "si déclaré",
    "« … par Claude le … »",
    "« par Claude (connecteur) »", "`genere_depuis`",
    "`*_source` \"mcp\"", "« [AAAA-MM-JJ — inscrit par Claude] »",
)


def _instructions() -> str:
    with mock.patch("google.cloud.firestore.Client"):
        from mcp import endpoint
    return endpoint.INSTRUCTIONS


def _core():
    from mcp import disclosure

    return disclosure.safety_core_en()


def _head_limit() -> int:
    from mcp import disclosure

    return disclosure.HEAD_LIMIT


def test_the_head_limit_is_the_client_s_cut():
    """Claude Code cuts server instructions and tool descriptions at 2,048 characters
    (CLAUDE_CODE_MAX_MCP_DESCRIPTION_LENGTH)."""
    assert _head_limit() == 2_048


def test_the_instructions_stay_within_their_budget():
    from mcp import disclosure

    text = _instructions()
    assert text == disclosure.build_instructions(tools.TOOLS)
    size = len(text.encode("utf-8"))
    assert size <= INSTRUCTIONS_CAP, (
        f"INSTRUCTIONS weighs {size} bytes, over its {INSTRUCTIONS_CAP}-byte "
        "budget: it rides every initialize — put the rule in the tool's "
        "description, and keep the family's index line to its tools")


def test_the_safety_core_is_the_first_characters_and_complete():
    from mcp import disclosure

    text = _instructions()
    core = _core()
    assert text.startswith(core + " "), "the SAFETY CORE must open the text"
    missing = [m for m in _CORE_MARKERS if m not in core]
    assert missing == [], f"not in the SAFETY CORE: {missing}"
    rest = text[len(core):]
    assert rest.lstrip().startswith("CONVENTIONS :")
    head = disclosure.instructions_head_en()
    assert text.startswith(head + " OUTILS : ")
    assert "`idempotency_key` sur CHAQUE écriture" not in rest


def test_the_conventions_and_every_core_promise_survive_the_client_s_cut():
    """Safety core and conventions fit within the first 2,048 characters of served instructions."""
    from mcp import disclosure

    text = _instructions()
    cut = text[:_head_limit()]
    head = disclosure.instructions_head_en()
    assert len(head) <= _head_limit(), (
        f"the head (core + conventions) is {len(head)} characters, over "
        f"{_head_limit()}: a client cutting there loses its end")
    assert len(head.encode("utf-8")) <= _head_limit(), (
        f"the head is {len(head.encode('utf-8'))} UTF-8 bytes, over {_head_limit()}")
    assert head in cut
    for never in disclosure.core_nevers():
        assert never.en in cut, never.key
    missing = [m for m in _CORE_MARKERS + _CONVENTION_MARKERS if m not in cut]
    assert missing == [], f"past the client's cut: {missing}"
    assert text.count("`*_cents`") == 1
    assert text.count("inscrit par Claude") == 1
    # Literal "never type it" would strip stamp lines from re-sent task/note bodies.
    assert "never type it" not in text


def test_the_core_states_only_promises_true_for_every_token():
    """In-core promises appear in the safety core; all others appear once past the head."""
    from mcp import disclosure

    text = _instructions()
    core = _core()
    head_end = len(disclosure.instructions_head_en())
    assert disclosure.core_nevers()
    for never in disclosure.NEVERS:
        if never.in_core:
            assert never.en in core, never.key
            continue
        assert never.en not in core, never.key
        assert text.count(never.en) == 1, never.key
        assert text.index(never.en) > head_end, never.key


def test_each_family_is_one_short_index_line():
    from mcp import disclosure

    for family in disclosure.FAMILIES:
        size = len(family.instructions_en.encode("utf-8"))
        assert size <= 450, (family.key, size)
