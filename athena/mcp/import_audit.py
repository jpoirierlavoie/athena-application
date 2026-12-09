"""Pure historical-import audit checks for ``get_import_audit`` (no model/Firestore imports).

Predicates take plain dicts so checks stay unit-testable without mocks. Source-comparison
checks suppress on truncated reads (``checks_skipped``) rather than inventing false breaches.
"""

from typing import Optional

MANQUEMENT = "manquement"
SIGNALEMENT = "signalement"

CLOSED_STATUSES = ("fermé", "archivé")

# Source-comparison checks suppressed when source fetch is truncated.
NEEDS_COMPLETE_SOURCES = ("IMP-03", "IMP-06")


def _rows(ctx: dict) -> list[dict]:
    """Combined time entries and disbursements for unbilled/orphan checks."""
    return list(ctx.get("time_entries") or []) + list(ctx.get("expenses") or [])


def _source_ids(ctx: dict) -> set:
    return {r.get("id") for r in _rows(ctx) if r.get("id")}


def _invoice_ids(ctx: dict) -> set:
    return {
        entry.get("invoice", {}).get("id")
        for entry in (ctx.get("invoices") or [])
        if entry.get("invoice", {}).get("id")
    }


def is_imported(invoice: dict) -> bool:
    """True for invoices imported from the prior system (``imported`` bool when set, else ``legacy_ref`` or legacy ``created_via == 'mcp'``)."""
    invoice = invoice or {}
    marker = invoice.get("imported")
    if isinstance(marker, bool):
        return marker
    if str(invoice.get("legacy_ref") or "").strip():
        return True
    return str(invoice.get("created_via") or "") == "mcp"


# ── IMP-01 ────────────────────────────────────────────────────────────────


def _travail_non_facture_sur_dossier_ferme(ctx: dict) -> Optional[str]:
    """Unbilled work on closed files silently inflates ``get_unbilled_totals``."""
    if (ctx.get("dossier") or {}).get("status") not in CLOSED_STATUSES:
        return None
    stranded = [r for r in _rows(ctx) if not r.get("invoiced")]
    if not stranded:
        return None
    return (
        f"{len(stranded)} entrée(s) ou déboursé(s) non facturé(s) sur un "
        "dossier fermé — la signature d'une reprise interrompue avant sa "
        "facture. Ils gonflent aussi le total des heures non facturées du "
        "cabinet, qui ne filtre pas sur le statut du dossier. Reprenez la "
        "facture d'origine qui les portait (import_invoice), ou "
        "supprimez-les dans l'application — create_invoice leur donnerait "
        "un NOUVEAU numéro de l'année, consommé définitivement."
    )


# ── IMP-02 ────────────────────────────────────────────────────────────────


def _total_ne_correspond_pas_aux_postes(ctx: dict) -> Optional[str]:
    offenders: list[str] = []
    for entry in ctx.get("invoices") or []:
        invoice = entry.get("invoice") or {}
        items = entry.get("line_items") or []
        if not items:
            # Empty line items on a non-zero invoice indicates a failed read, not missing lines.
            continue
        somme = sum(int(i.get("amount") or 0) for i in items)
        if somme != int(invoice.get("subtotal") or 0):
            offenders.append(
                f"{invoice.get('invoice_number', '?')} "
                f"(postes {somme} ¢, sous-total {invoice.get('subtotal', 0)} ¢)"
            )
    if not offenders:
        return None
    return (
        "Le sous-total stocké et la somme des postes divergent sur : "
        + ", ".join(offenders)
        + ". Ne recalculez pas en silence — la facture a été émise sous le "
        "montant stocké. Si elle est fausse : annulez-la (update_invoice, "
        "status « annulée », ou dans l'application — refusé tant qu'un "
        "paiement y est inscrit), puis refaites-la ; une facture REPRISE ne "
        "se reprend sous le même numéro qu'une fois la facture annulée "
        "supprimée dans l'application."
    )


# ── IMP-03 ────────────────────────────────────────────────────────────────


def _facture_cite_une_source_introuvable(ctx: dict) -> Optional[str]:
    known = _source_ids(ctx)
    orphans: list[str] = []
    for entry in ctx.get("invoices") or []:
        invoice = entry.get("invoice") or {}
        for item in entry.get("line_items") or []:
            source_id = item.get("source_id") or ""
            # Adjustment lines intentionally have no source_id.
            if not source_id:
                continue
            if source_id not in known:
                orphans.append(f"{invoice.get('invoice_number', '?')} → {source_id}")
    if not orphans:
        return None
    return (
        "Des postes citent une source qui n'existe plus : "
        + ", ".join(orphans)
        + ". La facture reste lisible, mais son détail ne se reconstitue plus."
    )


# ── IMP-04 ────────────────────────────────────────────────────────────────


def _entrees_possiblement_en_double(ctx: dict) -> Optional[str]:
    groups: dict[tuple, list[str]] = {}
    for row in _rows(ctx):
        key = (
            str(row.get("date")),
            (row.get("description") or "").strip(),
            int(row.get("amount") or 0),
        )
        if not key[1]:
            continue
        groups.setdefault(key, []).append(row.get("id", ""))
    dupes = {k: v for k, v in groups.items() if len(v) > 1}
    if not dupes:
        return None
    total = sum(len(v) for v in dupes.values())
    return (
        f"{len(dupes)} groupe(s) totalisant {total} lignes partagent la même "
        "date, la même description et le même montant. Une reprise relancée "
        "après l'expiration de la clé d'idempotence (24 h) produit exactement "
        "cela. Un doublon NON FACTURÉ se supprime dans l'application ; une "
        "fois facturé, il faut d'abord annuler la facture (update_invoice, "
        "status « annulée », ou dans l'application)."
    )


# ── IMP-05 ────────────────────────────────────────────────────────────────


def _dossier_ferme_sans_date_de_fermeture(ctx: dict) -> Optional[str]:
    dossier = ctx.get("dossier") or {}
    if dossier.get("status") not in CLOSED_STATUSES:
        return None
    if dossier.get("closed_date"):
        return None
    return (
        "Le dossier est fermé sans date de fermeture. La rétention (fermeture "
        "+ 7 ans) ne peut pas se calculer, et les gabarits citent un champ "
        "vide. Renseignez-la par set_dossier_status (le même statut, avec "
        "`closed_date`) ou dans l'application."
    )


# ── IMP-06 ────────────────────────────────────────────────────────────────


def _entree_facturee_sans_facture(ctx: dict) -> Optional[str]:
    known = _invoice_ids(ctx)
    ghosts = [
        r.get("id", "")
        for r in _rows(ctx)
        if r.get("invoiced") and (r.get("invoice_id") or "") not in known
    ]
    if not ghosts:
        return None
    return (
        f"{len(ghosts)} entrée(s) portent « facturée » avec une facture "
        "introuvable dans ce dossier. Elles restent figées tant que la "
        "référence n'est pas levée : ni le connecteur ni l'application ne "
        "corrigent une entrée facturée — seule sa phase du litige reste "
        "reclassable."
    )


# ── IMP-07 ────────────────────────────────────────────────────────────────


def _facture_importee_encore_au_brouillon(ctx: dict) -> Optional[str]:
    # Imported brouillons only (live draft invoices are not unfinalized imports).
    drafts = [
        (e.get("invoice") or {}).get("invoice_number", "?")
        for e in (ctx.get("invoices") or [])
        if (e.get("invoice") or {}).get("status") == "brouillon"
        and is_imported(e.get("invoice") or {})
    ]
    if not drafts:
        return None
    return (
        f"{len(drafts)} facture(s) reprise(s) encore au brouillon : "
        + ", ".join(drafts)
        + ". Tant que le juriste n'a pas attesté leur envoi (update_invoice, "
        "brouillon → envoyée, sur sa parole, ou dans l'application), puis "
        "l'encaissement inscrit au "
        "registre d'administration à sa date historique — le seul endroit "
        "d'où un paiement s'inscrit, dans l'application ou par les outils "
        "comptables du connecteur (record_admin_entry, record_trust_entry) "
        "—, le "
        "« Journal des honoraires » les imprime avec 0 $ reçu et le total en "
        "solde, et le sommaire du dossier lit « payé 0 »."
    )


CHECKS: tuple = (
    ("IMP-01", SIGNALEMENT, "Travail non facturé sur dossier fermé",
     _travail_non_facture_sur_dossier_ferme),
    ("IMP-02", MANQUEMENT, "Total incohérent avec les postes",
     _total_ne_correspond_pas_aux_postes),
    ("IMP-03", MANQUEMENT, "Poste citant une source introuvable",
     _facture_cite_une_source_introuvable),
    ("IMP-04", SIGNALEMENT, "Entrées possiblement en double",
     _entrees_possiblement_en_double),
    ("IMP-05", SIGNALEMENT, "Dossier fermé sans date de fermeture",
     _dossier_ferme_sans_date_de_fermeture),
    ("IMP-06", MANQUEMENT, "Entrée facturée sans facture",
     _entree_facturee_sans_facture),
    ("IMP-07", SIGNALEMENT, "Facture importée encore au brouillon",
     _facture_importee_encore_au_brouillon),
)

ALL_CODES: tuple = tuple(c[0] for c in CHECKS)

SEVERITY_BY_CODE: dict = {code: severity for code, severity, _l, _f in CHECKS}
LABEL_BY_CODE: dict = {code: label for code, _s, label, _f in CHECKS}


def run_checks(ctx: dict, *, skip: frozenset = frozenset()) -> list[dict]:
    """Run applicable checks over one dossier's import; callers list suppressed ``skip`` codes in ``checks_skipped``."""
    findings: list[dict] = []
    for code, severity, label, predicate in CHECKS:
        if code in skip:
            continue
        detail = predicate(ctx)
        if detail:
            findings.append({
                "code": code,
                "severity": severity,
                "label": label,
                "detail": detail,
            })
    return findings
