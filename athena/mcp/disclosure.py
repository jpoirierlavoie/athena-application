"""Single source of truth for MCP write families (``FAMILIES``) and non-capabilities (``NEVERS``).

``INSTRUCTIONS`` (``mcp/endpoint.py``) and the consent screen context (``templates/mcp/consent.html``) both derive from this registry.
Pure module (scope constants + :mod:`markupsafe` only; no model, service, or ``mcp.tools`` imports).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import NamedTuple

from markupsafe import Markup

from mcp import SCOPE_WRITE


@dataclass(frozen=True)
class Family:
    """One write family: who may call it, and how it is described."""

    #: Stable lowercase identifier, unique across families.
    key: str
    #: Heading label used in ``INSTRUCTIONS``.
    label: str
    #: Scope required by every member tool (``athena:write``).
    scope: str
    #: Member tool names in display order.
    tools: tuple[str, ...]
    #: Bold French title on the consent screen.
    title_fr: str
    #: Concise French consent line (static markup, no trailing punctuation).
    consent_fr: str
    #: Single-line INSTRUCTIONS index entry; supports :data:`INDEX_FIELDS` placeholders.
    instructions_en: str


@dataclass(frozen=True)
class Never:
    """One promise, with the mechanism that keeps it true."""

    key: str
    #: Short French « jamais » clause for the consent screen (static markup, no trailing punctuation).
    fr: str
    #: INSTRUCTIONS promise text (or clause inside SAFETY CORE when ``in_core`` is True).
    en: str
    #: Identifier patterns (``re.fullmatch``) forbidden across all connector modules.
    forbidden: tuple[str, ...] = ()
    #: Module names forbidden to import in connector modules.
    forbidden_modules: tuple[str, ...] = ()
    #: Identifier patterns forbidden in handler/tool modules (protocol store may call ``delete()`` on bookkeeping docs).
    forbidden_in_tool_code: tuple[str, ...] = ()
    #: ``(call, keyword)`` pairs required on every connector call to *call*.
    required_keywords: tuple[tuple[str, str], ...] = ()
    #: ``(tool, property)`` input properties forbidden on write tools (``*`` = any write tool).
    forbidden_inputs: tuple[tuple[str, str], ...] = ()
    #: ``path::test_name`` pinning behavioural promises that cannot be AST-swept.
    behavioural_test: str = ""
    #: Included in SAFETY CORE within the first :data:`HEAD_LIMIT` characters of INSTRUCTIONS.
    in_core: bool = False



FAMILIES: tuple[Family, ...] = (
    Family(
        key="create",
        label="CREATE",
        scope=SCOPE_WRITE,
        tools=(
            "create_note", "append_to_note", "create_task", "create_hearing",
            "create_time_entries_bulk", "create_expenses_bulk",
            "create_partie", "create_dossier", "complete_dossier",
            "record_signification", "record_prescription_event",
        ),
        title_fr="Créer",
        consent_fr=(
            "notes, tâches, événements, temps et déboursés par lots, "
            "contacts et dossiers&nbsp;; compléter un dossier"
        ),
        instructions_en=(
            "`create_note`, `append_to_note`, `create_task`, `create_hearing`, "
            "`create_time_entries_bulk`, `create_expenses_bulk` (jusqu'à "
            "{entry_bulk_max} lignes, TOUT OU RIEN), `create_partie`, "
            "`create_dossier` ; `complete_dossier` remplit champs vides (refuse "
            "d'écraser) ; `record_signification` et `record_prescription_event` "
            "aux registres."
        ),
    ),
    Family(
        key="correct",
        label="CORRECT",
        scope=SCOPE_WRITE,
        tools=(
            "update_partie", "update_dossier", "update_time_entry",
            "update_expense", "complete_task",
        ),
        title_fr="Corriger",
        consent_fr=(
            "contacts, dossiers, temps et déboursés non facturés&nbsp;; clore "
            "une tâche"
        ),
        instructions_en=(
            "`update_partie`, `update_dossier`, `update_time_entry`, "
            "`update_expense` REMPLACENT champs nommés (facturée = figée) ; "
            "`complete_task` clôt et ne rouvre jamais une tâche close "
            "(utilisez `reopen_task`)."
        ),
    ),
    Family(
        key="agenda",
        label="AGENDA",
        scope=SCOPE_WRITE,
        tools=(
            "update_task", "reopen_task", "update_note", "edit_analyse",
            "create_protocol", "update_protocol", "add_protocol_step",
            "update_protocol_step", "update_hearing", "create_hearing_series",
        ),
        title_fr="Agenda",
        consent_fr=(
            "modifier tâches, notes, événements, protocole et théorie de la "
            "cause"
        ),
        instructions_en=(
            "`update_task`, `reopen_task`, `update_note`, `edit_analyse` "
            "(théorie de la cause), `create_protocol`, `update_protocol`, "
            "`add_protocol_step`, `update_protocol_step`, `update_hearing`, "
            "`create_hearing_series` ; clore ou rouvrir répercute l'état "
            "entre tâche, étape et protocole."
        ),
    ),
    Family(
        key="bookings",
        label="BOOKINGS",
        scope=SCOPE_WRITE,
        tools=("decide_rendez_vous", "decide_meeting_transcript"),
        title_fr="Bookings",
        consent_fr=(
            "confirmer/refuser un rendez-vous (invitation Teams&nbsp;; un "
            "refus annule la réunion Outlook et <strong>en avise le "
            "client</strong>)&nbsp;; verser ou écarter une transcription"
        ),
        instructions_en=(
            "`decide_rendez_vous` confirme/refuse Bookings ou portail en "
            "attente (un rendez-vous CONFIRMÉ ne se reporte ni ne s'annule "
            "ici (Outlook)) ; `decide_meeting_transcript` verse ou écarte "
            "notes/transcription Teams."
        ),
    ),
    Family(
        key="reclassify",
        label="RECLASSIFY",
        scope=SCOPE_WRITE,
        tools=(
            "set_time_entry_phase_bulk", "set_expense_phase_bulk",
        ),
        title_fr="Phase",
        consent_fr="reclasser la phase du litige, même d'une entrée facturée",
        instructions_en=(
            "`set_time_entry_phase_bulk`, `set_expense_phase_bulk` (jusqu'à "
            "{phase_bulk_max} lignes par appel) modifient UNIQUEMENT la phase "
            "du litige, même sur une entrée portée à une facture (seule "
            "l'annulation de facture la libère)."
        ),
    ),
    Family(
        key="import",
        label="IMPORT",
        scope=SCOPE_WRITE,
        tools=("import_invoice",),
        title_fr="Reprise",
        consent_fr="reprendre les factures de votre ancien système",
        instructions_en=(
            "`import_invoice` recrée une facture d'un ancien système sous SON "
            "numéro et SA date : n'alloue JAMAIS de numéro et atterrit au "
            "brouillon."
        ),
    ),
    Family(
        key="billing",
        label="BILL",
        scope=SCOPE_WRITE,
        tools=("create_invoice", "update_invoice", "create_budget_version"),
        title_fr="Facturer",
        consent_fr=(
            "émettre une facture au brouillon (son numéro est "
            "<strong>consommé pour toujours</strong>), corriger un brouillon, "
            "marquer envoyée (rien n'est envoyé) ou annuler une "
            "facture&nbsp;; versions du budget"
        ),
        instructions_en=(
            "`create_invoice` émet un NOUVEAU brouillon (`preview_invoice` "
            "d'abord) et CONSOMME à jamais le prochain numéro annuel ; "
            "`update_invoice` corrige un brouillon, marque envoyée/en_retard "
            "(sans rien envoyer) ou annule ; `create_budget_version` ajoute "
            "une version (`get_budget` d'abord)."
        ),
    ),
    Family(
        key="analyse",
        label="ANALYSE",
        scope=SCOPE_WRITE,
        tools=("record_document_analysis",),
        title_fr="Analyser",
        consent_fr=(
            "qualifier un document, à titre <strong>présumé</strong> jusqu'à "
            "votre confirmation"
        ),
        instructions_en=(
            "`record_document_analysis` enregistre une qualification : le CODE "
            "dérive la catégorie — jamais sur celle de l'avocat — et le "
            "niveau de protection ne fait qu'AUGMENTER."
        ),
    ),
    Family(
        key="files",
        label="FILES",
        scope=SCOPE_WRITE,
        tools=("update_document", "move_documents", "manage_folder",
               "fill_gabarit", "create_document",
               "begin_upload", "finalize_upload"),
        title_fr="Classer",
        consent_fr=(
            "classer les documents, produire des projets Word, verser un "
            "fichier téléversé ou le joindre à une écriture comme pièce "
            "justificative (une pièce remplacée reste conservée)"
        ),
        instructions_en=(
            "`update_document`, `move_documents`, `manage_folder` classent "
            "(catégorie ici = PRÉSUMÉE) ; `fill_gabarit`, `create_document` "
            "créent de NOUVEAUX Word ; `begin_upload` + `finalize_upload` "
            "versent document, gabarit ou `piece_justificative` (remplacée "
            "conservée)."
        ),
    ),
    Family(
        key="templates",
        label="TEMPLATES",
        scope=SCOPE_WRITE,
        tools=("create_template", "update_template"),
        title_fr="Gabarits",
        consent_fr=(
            "enregistrer et corriger des gabarits&nbsp;; relisez tout "
            "document <strong>transformé en gabarit</strong>"
        ),
        # Index lines are formatted with str.format(); literal braces belong only in tool descriptions.
        instructions_en=(
            "`create_template`, `update_template` enregistrent ou corrigent "
            "un gabarit, version précédente conservée (`substitutions` : "
            "`preview_templatize` d'abord) ; seul l'avocat désigne les "
            "gabarits ACTIFS."
        ),
    ),
    Family(
        key="dossiers",
        label="DOSSIERS",
        scope=SCOPE_WRITE,
        tools=("set_dossier_status", "update_dossier_party"),
        title_fr="Dossiers",
        consent_fr=(
            "changer le statut (votre téléphone suit), détacher une partie "
            "(le contact reste)"
        ),
        instructions_en=(
            "`set_dossier_status` (fermé/archivé VIDE sa collection DavX5) et "
            "`update_dossier_party` (rôles ou avocat d'une partie ; détacher "
            "retire un LIEN — le contact reste)."
        ),
    ),
    Family(
        key="contacts",
        label="CONTACTS",
        scope=SCOPE_WRITE,
        tools=("update_partie_mandataire", "record_kyc_status"),
        title_fr="Contacts",
        consent_fr=(
            "mandataires&nbsp;; vérifications d'identité ou de conflits, "
            "<strong>présumées</strong> jusqu'à votre confirmation"
        ),
        instructions_en=(
            "`update_partie_mandataire` et `record_kyc_status`, qui INSCRIT "
            "une vérification PRÉSUMÉE — elle compte comme NON faite tant que "
            "l'avocat ne l'a pas confirmée."
        ),
    ),
    Family(
        key="accounting",
        label="ACCOUNTING",
        scope=SCOPE_WRITE,
        tools=(
            "record_trust_entry", "record_admin_entry", "update_admin_entry",
            "clear_register_entries", "reverse_register_entry",
        ),
        title_fr="Comptabilité",
        consent_fr=(
            "inscrire, corriger, compenser et contre-passer des écritures au "
            "fidéicommis et au registre d'administration"
        ),
        # Covers pending/unclearable entries only (en_circulation), not just bank-statement rows.
        instructions_en=(
            "`record_trust_entry`, `record_admin_entry`, "
            "`update_admin_entry`, `clear_register_entries`, "
            "`reverse_register_entry` (`get_admin_ledger` en lecture) : "
            "mouvements RÉELLEMENT SURVENUS à la banque, à leur date, confirmés ; "
            "`idempotency_key` REQUISE ; incertain : relire puis MÊME clé."
        ),
    ),
    Family(
        key="courrier",
        label="COURRIER",
        scope=SCOPE_WRITE,
        tools=("save_courriels", "move_courriels"),
        title_fr="Courrier",
        consent_fr=(
            "enregistrer courriels et pièces dans Athéna "
            "(catégorie <strong>présumée</strong>, sans écraser) et classer "
            "dans Outlook"
        ),
        instructions_en=(
            "`save_courriels` (`list_courriels` d'abord) verse `.eml`/pièces "
            "dans Athéna (le miroir SharePoint suit en arrière-plan) ; "
            "`move_courriels` classe sous `Archive > Dossiers` ou « à "
            "classer » ; `idempotency_key` REQUISE."
        ),
    ),
)



# Modules excluded from global AST sweeps; forbidden_in_tool_code applies to handlers only.
SWEEP_EXCLUDED: frozenset[str] = frozenset({"mcp/disclosure.py"})
TOOL_CODE_MODULES: frozenset[str] = frozenset({
    "mcp/handlers.py", "mcp/coverage.py", "mcp/import_audit.py",
})

# Register, reconciliation, account, and inter-dossier transfer writers forbidden across connector tools.
_REGISTER_DELETERS: tuple[str, ...] = (
    "delete_transaction", "delete_card_payment",
)
_REGISTER_SETUP_WRITERS: tuple[str, ...] = (
    "create_reconciliation", "complete_reconciliation",
    "delete_reconciliation", "create_account", "update_account",
    # Reconciliation bank statements (art. 32) remain web-only.
    "open_statement_upload", "file_staged_statement", "remove_statement",
    "erase_statement_object",
)
_REGISTER_TRANSFER_WRITERS: tuple[str, ...] = (
    "create_inter_dossier_transfer",
)

NEVERS: tuple[Never, ...] = (
    Never(
        key="delete",
        fr="<strong>supprimer</strong> quoi que ce soit",
        en=(
            "rien SUPPRIMER (un élément annulé est conservé ; détacher une "
            "partie ou un mandataire retire un LIEN, le contact reste)"
        ),
        in_core=True,
        forbidden=(r"delete_\w+", r"record_deletion"),
        # Protocol layer deletes OAuth/idempotency bookkeeping only; handlers cannot call .delete().
        forbidden_in_tool_code=("delete",),
    ),
    Never(
        key="payment",
        fr=(
            "inscrire un <strong>paiement</strong> hors des registres "
            "comptables"
        ),
        en=(
            "inscrire un paiement hors des registres comptables"
        ),
        in_core=True,
        # Sweeps direct payment helpers so payments stay atomic inside register transactions.
        forbidden=("record_payment", "payment_updates", "projeter_paiement",
                   "reduire_paiement"),
        forbidden_modules=("services.encaissements",),
    ),
    Never(
        key="invoice_send",
        fr="<strong>envoyer</strong> une facture",
        en=(
            "ENVOYER une facture (marquer envoyée n'envoie rien)"
        ),
        in_core=True,
        # Forbids email module alongside client_message to back both claims.
        forbidden_modules=("utils.courriel",),
    ),
    Never(
        key="invoice_paid",
        fr=(
            "marquer une facture <strong>payée</strong> sans paiement inscrit"
        ),
        en=(
            "marquer payée une facture par changement de statut"
        ),
        in_core=True,
        # update_invoice excludes « payée »; only atomic register payments set it.
        behavioural_test=(
            "tests/mcp/test_mcp_billing_writes.py::"
            "test_update_invoice_can_never_mark_an_invoice_paid"
        ),
        # Sweeps write-off entrypoints (lawyer-only).
        forbidden=("write_off_remainder", "reverse_write_off"),
    ),
    Never(
        key="invoice_sources",
        fr="écarter <strong>en silence</strong> une entrée d'une facture",
        en=(
            "Ne jamais écarter en silence une entrée nommée sur une "
            "facture : une source inutilisable fait refuser toute la facture."
        ),
        # Requires explicit handling flag because create_invoice otherwise skips unusable sources.
        required_keywords=(("create_invoice", "require_all_sources"),),
        behavioural_test=(
            "tests/mcp/test_mcp_billing_writes.py::"
            "test_every_connector_invoice_creation_requires_all_sources"
        ),
    ),
    # update_dossier/complete_dossier never accept status so set_dossier_status stays the sole DAV-drain door.
    Never(
        key="kyc",
        # Connector KYC writes stay presumed (« mcp ») until confirmed in UI; decided checks reject connector writes.
        fr=(
            "<strong>confirmer</strong> une vérification d'identité ou de "
            "conflits, ni changer la vôtre"
        ),
        en=(
            "CONFIRMER une vérification d'identité ou de conflits, ni écraser "
            "celle décidée ou confirmée par l'avocat"
        ),
        in_core=True,
        forbidden=("confirm_kyc_status", "link_kyc_document"),
        required_keywords=(("update_kyc_status", "source"),),
        forbidden_inputs=tuple(
            ("*", field) for field in (
                "identity_verified", "identity_verified_date",
                "identity_verified_notes", "identity_verified_source",
                "identity_verified_confirmed_at",
                "identity_verified_confirmed_by", "conflict_check",
                "conflict_check_date", "conflict_check_notes",
                "conflict_check_source", "conflict_check_confirmed_at",
                "conflict_check_confirmed_by", "kyc_document_ids",
            )
        ),
        behavioural_test=(
            "tests/mcp/test_mcp_contact_writes.py::"
            "test_record_kyc_status_never_changes_or_confirms_the_lawyer_s_attestation"
        ),
    ),
    Never(
        key="uncancel",
        fr="<strong>défaire une annulation</strong> sans demande expresse",
        en=(
            "Ne jamais défaire silencieusement une annulation : rouvrir une "
            "tâche annulée exige `reopen_cancelled` à true."
        ),
        # Reopen toggle resets annulée/terminée back to à_faire; reopened tasks use reopen_task.
        forbidden=("toggle_task_complete",),
        behavioural_test=(
            "tests/mcp/test_mcp_agenda_writes.py::"
            "test_reopen_task_never_uncancels_without_the_explicit_flag"
        ),
    ),
    Never(
        key="client_message",
        # Confines outbound third-party contact to fixed-text Bookings refusal; Outlook mirror updates lawyer's calendar only.
        fr="<strong>écrire</strong> à un client ou à un tiers",
        en=(
            "rédiger un message vers un tiers hors du cabinet"
        ),
        in_core=True,
        # Sweeps Graph mail/calendar mutators; only fixed-text Bookings cancellation is reachable.
        forbidden=("envoyer", "graph_post", "graph_patch", "graph_delete"),
        forbidden_modules=("utils.courriel",),
        behavioural_test=(
            "tests/mcp/test_mcp_hearing_writes.py::"
            "test_a_refusal_sends_only_the_fixed_cancellation_text"
        ),
    ),
    Never(
        key="document",
        # Connector can create new documents/templates but never overwrite bytes of an existing stored document.
        fr="modifier le <strong>fichier</strong> d'un document",
        en=(
            "Ne jamais modifier le FICHIER d'un document existant : un projet "
            "généré, une copie ou un téléversement crée un NOUVEAU document."
        ),
        forbidden=(
            "upload_from_file", "upload_from_string", "upload_from_filename",
            "rewrite", "compose",
        ),
        behavioural_test=(
            "tests/mcp/test_mcp_generation.py::"
            "test_no_generation_ever_touches_an_existing_document_file"
        ),
    ),
    Never(
        key="template_version",
        # Template updates append write-once versions/{N} records and new v{N} objects; never overwrite in place.
        fr="perdre une version d'un <strong>gabarit</strong>",
        en=(
            "Ne jamais remplacer le fichier d'un gabarit sans conserver le "
            "précédent, rétablissable dans l'application."
        ),
        behavioural_test=(
            "tests/mcp/test_mcp_template_writes.py::"
            "test_a_new_file_is_installed_as_a_new_version_the_old_one_kept"
        ),
    ),
    Never(
        key="link",
        # Only begin_upload's write-only staging upload_url may appear in tool outputs; read signers remain swept.
        fr="obtenir un <strong>lien de lecture</strong> d'un fichier",
        en=(
            "Ne jamais remettre de lien pour lire ou télécharger un fichier "
            "stocké ni de chemin de stockage : le SEUL lien remis est "
            "`upload_url` de `begin_upload` (écriture seule, un fichier dans "
            "l'heure)."
        ),
        forbidden=(
            "get_signed_url", "sign_blob_url", "generate_signed_url",
            "get_version_signed_url", "build_folder_zip_url",
            # Model read-link signers for reconciliation statements and identity proofs stay swept.
            "consult_url",
        ),
        behavioural_test=(
            "tests/mcp/test_mcp_framework_guards.py::"
            "test_no_output_at_all_declares_a_url_or_a_storage_path"
        ),
    ),
    Never(
        key="confirm",
        # Connector categories/analyses stay presumed until confirmed or edited in UI.
        fr="<strong>confirmer</strong> une catégorie ou une analyse présumées",
        en=(
            "confirmer une catégorie ou une analyse présumées"
        ),
        in_core=True,
        forbidden=(
            "confirmer_categorie", "confirmer_analyse", "update_analyse",
        ),
        behavioural_test=(
            "tests/documents/test_document_analyse_precedence.py::"
            "test_no_connector_write_confirms_an_analysis_or_a_presumed_category"
        ),
    ),
    Never(
        key="active_template",
        # Active invoice/note template designation and clear_active_template stay UI-only.
        fr="<strong>désigner un gabarit actif</strong>",
        en=(
            "Ne jamais désigner ni retirer le gabarit ACTIF de note "
            "d'honoraires ou d'impression de note : seul l'avocat le fait."
        ),
        forbidden=("set_active_template", "clear_active_template"),
    ),
    Never(
        key="register_delete",
        fr="<strong>supprimer</strong> une écriture comptable",
        en=(
            "Ne jamais supprimer une écriture comptable : une écriture au "
            "fidéicommis ne se corrige que par contre-passation (les deux "
            "restent pour toujours), une écriture d'administration par "
            "`update_admin_entry` tant qu'elle est modifiable, sinon par "
            "contre-passation."
        ),
        # Swept separately to back the register-entry promise independently of general delete.
        forbidden=_REGISTER_DELETERS,
    ),
    Never(
        key="register_setup",
        # Reconciliation bank statements (art. 32) remain web-only.
        fr=(
            "<strong>concilier</strong> (relevé bancaire compris), créer ou "
            "modifier un compte"
        ),
        en=(
            "Ne jamais ouvrir, clore ou abandonner une conciliation, ni "
            "joindre, remplacer ou retirer son relevé bancaire, ni créer ou "
            "modifier un compte : seul l'avocat le fait dans l'application."
        ),
        forbidden=_REGISTER_SETUP_WRITERS,
    ),
    Never(
        key="register_transfer",
        fr="<strong>virer des fonds</strong> du fidéicommis entre dossiers",
        en=(
            "Ne jamais virer des fonds du fidéicommis entre dossiers, ni "
            "contre-passer une jambe d'un tel virement : seul l'avocat le "
            "fait dans l'application."
        ),
        # Reversing a transfer leg moves funds between clients and is refused by the handler.
        forbidden=_REGISTER_TRANSFER_WRITERS,
        behavioural_test=(
            "tests/mcp/test_mcp_accounting.py::"
            "test_a_transfer_between_dossiers_is_never_reversed_here"
        ),
    ),
    Never(
        key="trust_withdrawal",
        fr="retirer du fidéicommis <strong>en espèces</strong>",
        en=(
            "Ne jamais retirer du fidéicommis en espèces (art. 57 — le "
            "remboursement en espèces art. 72 s'inscrit dans l'application)."
        ),
        # Model requires art. 72 cash-receipt number on cash withdrawals; input stays undeclared.
        forbidden_inputs=(("*", "cash_receipt_id"),),
        behavioural_test=(
            "tests/mcp/test_mcp_accounting.py::"
            "test_record_trust_entry_never_withdraws_cash_nor_pays_a_paper_or_provision_invoice"
        ),
    ),
    Never(
        key="fee_invoice",
        fr=(
            "payer des honoraires sur une facture <strong>non envoyée</strong> "
            "ou d'un autre client"
        ),
        en=(
            "Ne jamais payer des honoraires sur une facture papier, non "
            "envoyée, imputant une provision ou visant un autre client que "
            "celui dont les fonds sortent du fidéicommis (ou sans client "
            "nommé dans un dossier à plusieurs clients)."
        ),
        # Unsent, provision, other-client, unattributed-multi-client, and external paper invoices are refused.
        forbidden_inputs=(("*", "invoice_external_ref"),),
        behavioural_test=(
            "tests/mcp/test_mcp_accounting.py::"
            "test_record_trust_entry_never_withdraws_cash_nor_pays_a_paper_or_provision_invoice"
        ),
    ),
    # Art. 58 restricts fee-payment payee to the lawyer or firm (checked in model and handler).
    Never(
        key="fee_payee",
        fr=(
            "payer des honoraires à un autre que <strong>vous ou votre "
            "cabinet</strong>"
        ),
        en=(
            "Ne jamais payer des honoraires à un autre bénéficiaire que "
            "l'avocat ou son cabinet tels qu'inscrits au profil (art. 58)."
        ),
        behavioural_test=(
            "tests/mcp/test_mcp_accounting.py::"
            "test_d23_the_payee_is_the_lawyer_or_his_firm"
        ),
    ),
    Never(
        key="account_number",
        fr="afficher un <strong>numéro de compte</strong>",
        en="Ne jamais afficher de numéro de transit ou de compte bancaire.",
        behavioural_test=(
            "tests/mcp/test_mcp_accounting.py::"
            "test_no_accounting_payload_ever_carries_a_transit_or_account_number"
        ),
    ),
)


#: Format fields substituted into ``Family.instructions_en``; no other braces allowed.
INDEX_FIELDS: tuple[str, ...] = ("phase_bulk_max", "entry_bulk_max")


def write_tools() -> frozenset[str]:
    """Every write tool — the union of the families (``mcp.tools.WRITE_TOOLS``)."""
    return frozenset(name for family in FAMILIES for name in family.tools)


def families_for(scope: str) -> tuple[Family, ...]:
    """The families under *scope* that have at least one tool, in order."""
    return tuple(f for f in FAMILIES if f.scope == scope and f.tools)


def _never_fr(never: Never) -> Markup:
    return Markup(never.fr)  # nosec B704 — module constant, no user input


class ConsentLine(NamedTuple):
    """A write family's line on the consent screen."""

    key: str
    title_fr: str
    consent_fr: Markup


def _consent_line(family: Family) -> ConsentLine:
    return ConsentLine(family.key, family.title_fr,
                       Markup(family.consent_fr))  # nosec B704 — module constant


def consent_context() -> dict:
    """Build consent-screen context (``write_families`` and ``nevers``) from the registry."""
    return {
        "write_families": [_consent_line(f) for f in families_for(SCOPE_WRITE)],
        "nevers": [_never_fr(n) for n in NEVERS],
    }


# INSTRUCTIONS open with SAFETY CORE + CONVENTIONS inside HEAD_LIMIT chars so truncating clients never lose them.
#: Maximum char/byte budget for SAFETY CORE + CONVENTIONS at the start of INSTRUCTIONS.
HEAD_LIMIT = 2_048

_CORE_LEAD_EN = (
    "Pallas Athena (pratique de litige civil québécois, utilisateur unique). "
    "NOYAU DE SÉCURITÉ — lire avant TOUTE écriture."
)

_CORE_OUTBOUND_EN = (
    "UN SEUL effet joint un tiers hors du cabinet (`decide_rendez_vous`) : "
    "confirmer portail envoie l'invitation Teams ; refuser Bookings annule la "
    "réunion Outlook du client et l'en avise."
)

_CORE_PROTOCOL_EN = (
    "Écritures permanentes (synchro téléphone possible) : lire d'abord ; "
    "confirmer avec l'utilisateur sauf instruction permanente. "
    "Passer une `idempotency_key` sur CHAQUE écriture (rejeu 24 h) : "
    "refusée « encore en cours » → attendre, MÊME clé ; INCERTAIN → relire, "
    "réessayer avec la MÊME clé ; INTERROMPU → relire, NOUVELLE clé si "
    "rien écrit ; « ENREGISTRÉE — NE PAS RÉESSAYER » = validée : NE PAS "
    "réessayer, relire. `expected_etag` = `etag` lu (`stale_etag`, même sans "
    "`expected_etag`, n'a rien écrit : relire et refaire sur l'état actuel). "
    "Lire la description de l'outil d'abord."
)

# Combined conventions kept within HEAD_LIMIT characters and UTF-8 bytes.
_CONVENTIONS_EN = (
    "CONVENTIONS : Données en français ; notes Markdown, HTML brut refusé. "
    "Montants : `*_cents` entier + `*_display` (CAD). Horodatages ISO 8601 "
    "America/Montreal ; dates seules `AAAA-MM-JJ`. IDs UUIDv4 verbatim. "
    "Provenance serveur — n'ajoutez aucune mention, conservez celles d'un "
    "texte renvoyé : `updated_via` \"mcp\" (`created_via` à la création), "
    "`mcp_updated_at` si déclaré ; « … par Claude le … » (notes/tâches/"
    "événements) ; « par Claude (connecteur) » (`genere_depuis`) ; "
    "`*_source` \"mcp\", « [AAAA-MM-JJ — inscrit par Claude] »."
)

_READ_CONTENT_EN = (
    "LECTURE DE CONTENU : `get_document_text` lit la COUCHE TEXTE d'un "
    "document (un gabarit n'est pas un document) ; vide ne veut pas dire "
    "vierge sur papier (aucun OCR). `get_admin_receipt` lit la pièce d'une "
    "écriture d'administration (texte d'un PDF/courriel, image telle quelle "
    "d'un JPG/PNG). Contenu privilégié : ne citez que le nécessaire."
)


def core_nevers() -> tuple[Never, ...]:
    """The promises the SAFETY CORE states (``in_core``)."""
    return tuple(n for n in NEVERS if n.in_core)


def safety_core_en() -> str:
    """The SAFETY CORE — the first thing INSTRUCTIONS say, identical for
    every token."""
    nevers = "; ".join(n.en for n in core_nevers())
    return " ".join((
        _CORE_LEAD_EN,
        f"JAMAIS, quel que soit l'outil : {nevers}.",
        _CORE_OUTBOUND_EN,
        _CORE_PROTOCOL_EN,
    ))


def conventions_en() -> str:
    """The CONVENTIONS — formats and provenance, the same for every token."""
    return _CONVENTIONS_EN


def instructions_head_en() -> str:
    """SAFETY CORE + CONVENTIONS header kept within :data:`HEAD_LIMIT` characters and UTF-8 bytes."""
    return f"{safety_core_en()} {conventions_en()}"


PHASE_BULK_MAX = 50
ENTRY_BULK_MAX = 50


def build_instructions(
    registry: dict,
    phase_bulk_max: int = PHASE_BULK_MAX,
    *,
    entry_bulk_max: int = ENTRY_BULK_MAX,
) -> str:
    """The ``initialize`` instructions, assembled from the registry."""
    writes = write_tools()
    families = [f for f in FAMILIES if f.tools]
    reads = len([n for n in registry if n not in writes])
    parts = [
        instructions_head_en(),
        f"OUTILS : {reads} en lecture ; {len(writes)} en écriture, en "
        f"{len(families)} familles :",
    ]
    for family in families:
        parts.append(
            f"{family.label}: "
            + family.instructions_en.format(
                phase_bulk_max=phase_bulk_max, entry_bulk_max=entry_bulk_max)
        )
    parts.append(_READ_CONTENT_EN)
    parts.append(
        "Les outils d'écriture n'apparaissent que si l'avocat a accordé la "
        "portée `athena:write`."
    )
    parts.extend(n.en for n in NEVERS if not n.in_core)
    return " ".join(parts)
