"""Recalcule de façon idempotente `ledger_balance` et les ventilations sans taxes (`--apply`)."""

import argparse
import sys
import uuid
from datetime import datetime, timezone

from models import admin_ledger as al
from models import db
from utils.format_fr import format_cents_fr as f


def _collect() -> tuple[list[dict], list[dict], list[str]]:
    """Return ``(soldes à corriger, ventilations à corriger, refus)``."""
    refus: list[str] = []
    comptes: list[dict] = []
    ventilations: list[dict] = []

    par_compte: dict[str, list[dict]] = {}
    for snap in db.collection(al.TRANSACTIONS_COLLECTION).stream():
        t = snap.to_dict() or {}
        par_compte.setdefault(t.get("account_id"), []).append(t)

    for snap in db.collection(al.ACCOUNTS_COLLECTION).stream():
        compte = snap.to_dict() or {}
        rows = par_compte.get(snap.id, [])
        # admin_delta is status-blind, matching how ledger_balance accumulates.
        recalcule = sum(
            al.admin_delta(t.get("direction", ""), int(t.get("amount", 0) or 0))
            for t in rows
        )
        stocke = int(compte.get("ledger_balance", 0) or 0)
        if stocke != recalcule:
            comptes.append({
                "id": snap.id, "nom": compte.get("name", snap.id),
                "stocke": stocke, "recalcule": recalcule, "n": len(rows),
            })

    for rows in par_compte.values():
        for t in rows:
            if t.get("direction") != "déboursé":
                continue
            net, tps, tvq = (int(t.get(k, 0) or 0)
                             for k in ("net_amount", "gst_amount", "qst_amount"))
            montant = int(t.get("amount", 0) or 0)
            if not (net or tps or tvq) or net + tps + tvq == montant:
                continue
            if tps or tvq:
                refus.append(
                    "écriture seq {} ({}) : ventilation {}+{}+{} incohérente, "
                    "mais une taxe est non nulle — le net y est un choix "
                    "comptable. NON corrigée.".format(
                        t.get("sequence"), f(montant), f(net), f(tps), f(tvq))
                )
                continue
            ventilations.append({
                "id": t.get("id"), "seq": t.get("sequence"),
                "date": t.get("date"), "montant": montant, "net": net,
            })

    comptes.sort(key=lambda c: c["nom"])
    ventilations.sort(key=lambda v: v["seq"] or 0)
    return comptes, ventilations, refus


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description="Recalcule un solde de grand livre qui a dérivé.")
    parser.add_argument("--apply", action="store_true",
                        help="Écrit la réparation (défaut : simulation).")
    args = parser.parse_args(argv)

    comptes, ventilations, refus = _collect()
    for r in refus:
        print("⚠️  " + r)

    if not comptes and not ventilations:
        print("Rien à réparer : chaque solde égale la somme de ses écritures.")
        return 1 if refus else 0

    if comptes:
        print("\n{} solde(s) à recalculer :\n".format(len(comptes)))
        print("{:<28} {:>5} {:>14} {:>14} {:>14}".format(
            "Compte", "Écr.", "Stocké", "Recalculé", "Écart"))
        for c in comptes:
            print("{:<28} {:>5} {:>14} {:>14} {:>14}".format(
                c["nom"], c["n"], f(c["stocke"]), f(c["recalcule"]),
                f(c["stocke"] - c["recalcule"])))

    if ventilations:
        print("\n{} ventilation(s) à rétablir :\n".format(len(ventilations)))
        for v in ventilations:
            d = (v["date"].strftime("%Y-%m-%d")
                 if hasattr(v["date"], "strftime") else "—")
            print("  seq {:>4}  {}  montant {:>12}  net {} → {}".format(
                v["seq"], d, f(v["montant"]), f(v["net"]), f(v["montant"])))

    if not args.apply:
        print("\n(simulation — relancez avec --apply pour écrire)")
        return 0

    print()
    now = datetime.now(timezone.utc)
    echecs = 0
    for v in ventilations:
        try:
            db.collection(al.TRANSACTIONS_COLLECTION).document(v["id"]).update({
                "net_amount": v["montant"], "updated_at": now,
                "etag": str(uuid.uuid4()),
            })
            print("✔  seq {} : net {} → {}".format(
                v["seq"], f(v["net"]), f(v["montant"])))
        except Exception as exc:
            echecs += 1
            print("❌ seq {} : {}".format(v["seq"], exc))

    for c in comptes:
        try:
            db.collection(al.ACCOUNTS_COLLECTION).document(c["id"]).update({
                "ledger_balance": c["recalcule"], "updated_at": now,
                "etag": str(uuid.uuid4()),
            })
            print("✔  {} : {} → {}".format(
                c["nom"], f(c["stocke"]), f(c["recalcule"])))
        except Exception as exc:
            echecs += 1
            print("❌ {} : {}".format(c["nom"], exc))

    print()
    restants, rest_vent, _ = _collect()
    if restants or rest_vent:
        print("❌ {} solde(s) et {} ventilation(s) divergent encore après "
              "écriture.".format(len(restants), len(rest_vent)))
        return 1
    if echecs:
        print("\n❌ {} échec(s).".format(echecs))
        return 1
    print("✅ Réparation vérifiée : chaque solde égale la somme de ses écritures.")
    print("\nLancez python -m scripts.verify_admin_integrity — le contrôle nº 1 "
          "doit se taire.")
    return 1 if refus else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
