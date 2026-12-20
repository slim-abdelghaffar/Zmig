"""Phase 9 : checklist de bascule finale (guidée, rien d'automatique sur la source ni sur l'IP)."""
import random

from sqlalchemy import func, select

from ..db import Account, Change, DList, now, session
from ..jobs import handler
from ..logs import disk_status
from ..notify import notify
from .common import get_phase, set_phase
from .sync import compare_counts, delta_overview
from .testphase import is_validated

MANUAL_ITEMS = [
    ("ttl", "TTL DNS des enregistrements MX / A abaissés (ex. 300 s) au moins 24-48 h avant la bascule"),
    ("freeze", "Gel des changements sur la prod annoncé (création de comptes, mots de passe, listes)"),
    ("stop_inbound", "Vendredi 18h : réception arrêtée/redirigée côté prod (action manuelle hors outil)"),
    ("final_delta", "Dernier delta exécuté APRÈS l'arrêt de la réception : tous les comptes à jour"),
    ("cos_domains", "Config Zimbra cible vérifiée : COS, domaines, quotas, signatures, filtres"),
    ("certs", "Certificats SSL installés et valides sur la cible (zmcertmgr viewdeployedcrt)"),
    ("galsync", "Comptes GAL sync recréés / synchronisés sur la cible (zmgsautil)"),
    ("dns_mx", "DNS : MX, SPF, DKIM (zmdkimkeyutil), DMARC, autodiscover prêts pour la cible"),
    ("apply_status", "Statuts source (locked / closed…) réappliqués sur la cible — bouton ci-dessous, APRÈS le dernier delta"),
    ("services_ok", "État des services des deux sites vérifié (onglet Services)"),
    ("ip_switch", "Bascule IP : attribuer l'IP de prod au site cible (action manuelle guidée, voir procédure)"),
    ("post_tests", "Tests post-bascule : webmail, IMAP/SMTP client, envoi/réception externes, mobiles"),
]

IP_PROCEDURE = """1. Vérifier que tous les contrôles automatiques ci-dessus sont verts et le dernier delta terminé.
2. Désactiver la synchronisation delta dans l'outil (onglet Delta) pour figer l'état.
3. Sur le SERVEUR SOURCE (action manuelle, hors outil) : retirer l'IP de prod de l'interface
   (ou arrêter le serveur) — l'outil n'effectue aucune action sur la source.
4. Sur le site cible : ajouter l'IP de prod (ex. netplan / ip addr add), vider les caches ARP
   des équipements réseau si nécessaire (arping -U).
5. Mettre à jour /etc/hosts et zimbraMtaMyNetworks sur la cible si l'IP y figure, puis zmcontrol restart.
6. Vérifier le nom d'hôte / certificat / reverse DNS (PTR) de l'IP de prod.
7. Exécuter les tests post-bascule et cocher le dernier point."""


def auto_checks() -> list[dict]:
    d = delta_overview()
    with session() as s:
        acc_q = select(Account).where(Account.removed.is_(False), Account.excluded.is_(False))
        accs = s.scalars(acc_q).all()
        not_created = sum(1 for a in accs if a.create_status != "done")
        not_synced = sum(1 for a in accs if not a.initial_done)
        dl_missing = s.scalar(select(func.count()).select_from(DList).where(
            DList.removed.is_(False), DList.create_status != "done"))
        unacked = s.scalar(select(func.count()).select_from(Change).where(Change.ack.is_(False)))
    sample = get_phase("cutover")["data"].get("sample") or {}
    svc = get_phase("services")
    disk = disk_status()
    return [
        {"key": "test", "label": "Phase de test validée", "ok": is_validated()},
        {"key": "created", "label": f"Tous les comptes créés sur la cible ({not_created} restant)", "ok": not_created == 0},
        {"key": "groups", "label": f"Toutes les listes/groupes créés ({dl_missing} restant)", "ok": dl_missing == 0},
        {"key": "initial", "label": f"Synchro initiale terminée partout ({not_synced} restant)", "ok": not_synced == 0},
        {"key": "delta", "label": f"Delta = 0 : {d['up_to_date']}/{d['eligible']} à jour, {d['late']} en retard, "
                                  f"{d['error']} en erreur", "ok": d["eligible"] > 0 and d["late"] == 0 and d["error"] == 0},
        {"key": "sample", "label": f"Comparaison du nombre de messages sur échantillon "
                                   f"({sample.get('ok_count', 0)}/{sample.get('total', 0)} OK, {sample.get('at', 'jamais')})",
         "ok": bool(sample) and sample.get("ok_count") == sample.get("total")},
        {"key": "changes", "label": f"Modifications source non traitées : {unacked}", "ok": unacked == 0},
        {"key": "services", "label": f"Services des deux sites : {svc['message'] or 'non vérifié'}", "ok": svc["status"] == "done"},
        {"key": "disk", "label": f"Espace disque cible : {disk['free_pct']} % libre", "ok": not disk["alert"]},
    ]


def state() -> dict:
    p = get_phase("cutover")
    manual = p["data"].get("manual", {})
    return {"auto": auto_checks(),
            "manual": [{"key": k, "label": lbl, "done": bool(manual.get(k))} for k, lbl in MANUAL_ITEMS],
            "sample": p["data"].get("sample"), "ip_procedure": IP_PROCEDURE}


def set_manual(key: str, done: bool):
    p = get_phase("cutover")
    manual = dict(p["data"].get("manual", {}))
    manual[key] = done
    n_done = sum(1 for k, _ in MANUAL_ITEMS if manual.get(k))
    status = "done" if n_done == len(MANUAL_ITEMS) else ("running" if n_done else "none")
    set_phase("cutover", status, f"{n_done}/{len(MANUAL_ITEMS)} étapes manuelles cochées", {"manual": manual})


@handler("sample_check")
def sample_check_job(ctx):
    from .. import settings
    n = settings.tuning()["sample_size"]
    with session() as s:
        emails = [a.email for a in s.scalars(select(Account).where(
            Account.initial_done.is_(True), Account.removed.is_(False), Account.kind == "user")).all()]
    picked = random.sample(emails, min(n, len(emails)))
    rows = []
    for e in picked:
        try:
            r = compare_counts(e)
            r["all_ok"] = all(r["ok"].values())
        except Exception as ex:  # noqa: BLE001
            r = {"email": e, "error": str(ex), "all_ok": False}
        rows.append(r)
    ok = sum(1 for r in rows if r["all_ok"])
    set_phase("cutover", data={"sample": {"rows": rows, "ok_count": ok, "total": len(rows),
                                          "at": now().isoformat(sep=" ")}})
    notify("info" if ok == len(rows) else "warning", "cutover",
           f"Échantillon de comparaison : {ok}/{len(rows)} comptes identiques")
    return {"ok": ok, "total": len(rows)}
