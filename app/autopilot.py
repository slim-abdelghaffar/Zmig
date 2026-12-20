"""Migration automatique domaine par domaine.

Une fois démarrée, elle ne demande plus rien : pour chaque domaine de la file elle crée les comptes
(même mot de passe), lance leur synchro initiale, attend la fin, vérifie la complétude, puis passe au
domaine suivant. Le domaine suivant démarre dès que tous les jobs du précédent ont été pris par un
worker (pas de worker inoccupé pendant qu'une grosse boîte termine seule).

Garde-fous :
  * un domaine qui ne tient pas dans l'espace libre est ignoré (noté dans le rapport) ;
  * sous autopilot_min_free_gb : plus aucun lancement, workers en pause, notification critique ;
  * sous la moitié de ce seuil : arrêt d'urgence des imapsync (Zimbra cible ne doit jamais saturer).
"""
import datetime as dt
import logging
import os
import shutil

from sqlalchemy import or_, select

from . import imapsync, settings, verify
from .db import Account, DList, Job, now, session
from .jobs import ACTIVE, enqueue_many
from .logs import storage_dir
from .notify import notify
from .phases.common import get_phase, set_phase

log = logging.getLogger("zmig.autopilot")
KEY = "autopilot"
TARGET_STORE = os.environ.get("ZMIG_TARGET_STORE", "/opt/zimbra/store")
SYNC_KINDS = ("create_account", "initial_sync", "create_dl")
GB = 2 ** 30


def free_bytes() -> int:
    path = TARGET_STORE if os.path.isdir(TARGET_STORE) else storage_dir()
    return shutil.disk_usage(path).free


def _kinds(opts: dict) -> list[str]:
    k = ["user"]
    if opts.get("include_system", True):
        k += ["system", "galsync"]
    if opts.get("include_resources", True):
        k.append("resource")
    return k


def _accounts(s, domain: str, opts: dict):
    return s.scalars(select(Account).where(Account.domain == domain, Account.removed.is_(False),
                                           Account.excluded.is_(False), Account.kind.in_(_kinds(opts)))).all()


def remaining_bytes(s, domain: str, opts: dict) -> int:
    return sum(a.size_bytes or 0 for a in _accounts(s, domain, opts) if not a.initial_done)


def state() -> dict:
    p = get_phase(KEY)
    return {"status": p["status"], "message": p["message"], **(p["data"] or {})}


def start(domains: list[str] | None, order: str = "small_first", opts: dict | None = None) -> dict:
    opts = {"include_system": True, "include_resources": True, "include_groups": True, "enable_delta": True,
            "verify": True, **(opts or {})}
    with session() as s:
        all_doms = sorted({d for (d,) in s.execute(select(Account.domain).where(Account.removed.is_(False)))})
        wanted = [d for d in all_doms if not domains or d in domains]
        sizes = {d: remaining_bytes(s, d, opts) for d in wanted}
        todo = [d for d in wanted if any(not a.initial_done for a in _accounts(s, d, opts))]
        done_at_start = sum(a.size_bytes or 0 for a in s.scalars(select(Account).where(
            Account.removed.is_(False), Account.excluded.is_(False), Account.initial_done.is_(True))))
    if order == "small_first":
        todo.sort(key=lambda d: sizes[d])
    elif order == "big_first":
        todo.sort(key=lambda d: -sizes[d])
    settings.save({"tuning": {"paused": False}})
    data = {"queue": todo, "launched": {}, "finished": {}, "skipped": {}, "options": opts, "order": order,
            "started_at": now().isoformat(sep=" "), "finished_at": None, "total_bytes": sum(sizes[d] for d in todo),
            "done_bytes_at_start": done_at_start, "stop_reason": None}
    set_phase(KEY, "running", f"{len(todo)} domaine(s) en file", data, merge=False)
    notify("info", "autopilot", f"Migration automatique démarrée : {len(todo)} domaine(s)",
           f"{sum(sizes[d] for d in todo) / GB:.1f} Go à copier, ordre : {order}")
    return state()


def stop(reason: str = "arrêtée par l'utilisateur") -> dict:
    """Plus aucun nouveau domaine ; les jobs déjà lancés continuent."""
    st = state()
    if st["status"] == "running":
        set_phase(KEY, "stopped", reason, {"stop_reason": reason, "finished_at": now().isoformat(sep=" ")})
        notify("warning", "autopilot", "Migration automatique arrêtée", reason)
    return state()


def _active_for(s, domain: str) -> int:
    ids = [a.id for a in s.scalars(select(Account).where(Account.domain == domain))]
    dls = [d.id for d in s.scalars(select(DList).where(DList.email.like(f"%@{domain}")))]
    q = select(Job.id).where(Job.kind.in_(SYNC_KINDS), Job.status.in_(ACTIVE), or_(
        (Job.ref_type == "account") & Job.ref_id.in_(ids or [-1]),
        (Job.ref_type == "dl") & Job.ref_id.in_(dls or [-1])))
    return len(s.scalars(q).all())


def _launch(s, domain: str, opts: dict) -> int:
    items = []
    for a in sorted(_accounts(s, domain, opts), key=lambda a: -(a.size_bytes or 0)):  # grosses boîtes d'abord
        if a.create_status != "done":
            items.append(dict(kind="create_account", ref_type="account", ref_id=a.id, label=f"Création {a.email}",
                              priority=20, payload={"chain_sync": True}))
        elif not a.initial_done:
            items.append(dict(kind="initial_sync", ref_type="account", ref_id=a.id,
                              label=f"Synchro initiale {a.email}", priority=50))
    if opts.get("include_groups", True):
        for d in s.scalars(select(DList).where(DList.removed.is_(False), DList.email.like(f"%@{domain}"))):
            if d.create_status != "done":
                items.append(dict(kind="create_dl", ref_type="dl", ref_id=d.id, label=f"Liste {d.email}", priority=30))
    return enqueue_many(items) if items else 0


def _room_for_next(s) -> bool:
    """Le domaine suivant démarre quand plus aucun job de migration n'attend dans la file."""
    waiting = s.scalars(select(Job.id).where(Job.kind.in_(SYNC_KINDS), Job.status.in_(("queued", "retry")))).first()
    return waiting is None


def _domain_stats(s, domain: str, opts: dict) -> dict:
    accs = _accounts(s, domain, opts)
    return {"accounts": len(accs), "migrated": sum(a.initial_done for a in accs),
            "errors": sum((a.create_status == "error") or (not a.initial_done and "error" in (a.mail_status, a.tgz_status))
                          for a in accs),
            "bytes": sum(a.size_bytes or 0 for a in accs if a.initial_done)}


def tick():
    st = state()
    if st["status"] != "running":
        return
    t = settings.tuning()
    opts = st["options"]
    min_free = float(t["autopilot_min_free_gb"]) * GB
    free = free_bytes()

    # 1. Garde-fou disque : la cible ne doit jamais saturer.
    if free < min_free:
        settings.save({"tuning": {"paused": True}})
        killed = imapsync.kill_all("disque critique") if free < min_free / 2 else 0
        msg = (f"Espace disque cible bas : {free / GB:.1f} Go libres (seuil {min_free / GB:.0f} Go). "
               f"Workers en pause{f', {killed} imapsync arrêté(s)' if killed else ''}. "
               "Libérer de l'espace puis relancer la migration automatique.")
        stop(msg)
        notify("critical", "disk", "Migration automatique suspendue : disque cible presque plein", msg, push=True)
        return

    queue, launched, finished, skipped = list(st["queue"]), dict(st["launched"]), dict(st["finished"]), dict(st["skipped"])
    with session() as s:
        # 2. Domaines lancés dont tous les jobs sont terminés : vérification, bilan.
        done_now = [d for d in launched if d not in finished and _active_for(s, d) == 0]
    for d in done_now:
        if opts.get("verify", True):
            with session() as s:
                ids = verify.migrated_ids(s, [d])
            v = verify.run(ids)
        else:
            v = None
        with session() as s:
            stats = _domain_stats(s, d, opts)
        finished[d] = {**stats, "verify": v, "started_at": launched[d]["at"], "finished_at": now().isoformat(sep=" ")}
        lvl = "success" if not stats["errors"] and not (v and (v["gaps"] or v["errors"])) else "warning"
        notify(lvl, "autopilot", f"Domaine migré : {d}",
               f"{stats['migrated']}/{stats['accounts']} comptes, {stats['errors']} en erreur"
               + (f", vérification : {v['ok']} complets, {v['gaps']} avec écart" if v else ""))
        if opts.get("enable_delta", True) and not t["delta_enabled"]:
            settings.save({"tuning": {"delta_enabled": True}})
            notify("info", "delta", "Synchronisation delta activée par la migration automatique")

    # 3. Lancement du domaine suivant (en sautant ceux qui ne tiennent pas sur le disque).
    with session() as s:
        while queue and _room_for_next(s):
            d = queue.pop(0)
            need = remaining_bytes(s, d, opts) * float(t["autopilot_disk_factor"])
            if free - need < min_free:
                skipped[d] = (f"espace disque insuffisant : {need / GB:.1f} Go prévus, "
                              f"{free / GB:.1f} Go libres (seuil {min_free / GB:.0f} Go)")
                notify("warning", "autopilot", f"Domaine ignoré : {d}", skipped[d])
                continue
            n = _launch(s, d, opts)
            launched[d] = {"at": now().isoformat(sep=" "), "jobs": n}
            free -= need
            log.info("migration automatique : domaine %s lancé (%s jobs)", d, n)
            break  # un domaine par tick : laisse les workers prendre ses jobs

    data = {"queue": queue, "launched": launched, "finished": finished, "skipped": skipped}
    if not queue and all(d in finished for d in launched):
        data["finished_at"] = now().isoformat(sep=" ")
        nb_err = sum(f["errors"] for f in finished.values())
        nb_gap = sum((f["verify"] or {}).get("gaps", 0) for f in finished.values())
        set_phase(KEY, "done", f"{len(finished)} domaine(s) migré(s), {len(skipped)} ignoré(s)", data)
        notify("success" if not (nb_err or nb_gap or skipped) else "warning", "autopilot",
               "Migration automatique terminée",
               f"{len(finished)} domaine(s) migré(s), {len(skipped)} ignoré(s), {nb_err} compte(s) en erreur, "
               f"{nb_gap} compte(s) avec écart à la vérification.", push=True)
    else:
        cur = [d for d in launched if d not in finished]
        set_phase(KEY, "running", f"en cours : {', '.join(cur) or '—'} — {len(queue)} en file, "
                                  f"{len(finished)} terminé(s), {len(skipped)} ignoré(s)", data)


def progress() -> dict:
    """Avancement global et par domaine, pour la barre de progression et le rapport."""
    st = state()
    with session() as s:
        accs = s.scalars(select(Account).where(Account.removed.is_(False), Account.excluded.is_(False))).all()
        from .db import AccountCheck
        checks = {c.account_id: c for c in s.scalars(select(AccountCheck)).all()}
        busy = {rid for (rid,) in s.execute(select(Job.ref_id).where(
            Job.ref_type == "account", Job.kind.in_(SYNC_KINDS), Job.status.in_(ACTIVE)))}
    doms: dict = {}
    for a in accs:
        d = doms.setdefault(a.domain, {"domain": a.domain, "accounts": 0, "migrated": 0, "errors": 0, "running": 0,
                                       "size": 0, "done_size": 0, "verified": 0, "complete": 0, "gaps": 0})
        d["accounts"] += 1
        d["size"] += a.size_bytes or 0
        if a.initial_done:
            d["migrated"] += 1
            d["done_size"] += a.size_bytes or 0
        elif a.create_status == "error" or "error" in (a.mail_status, a.tgz_status):
            d["errors"] += 1
        if a.id in busy:
            d["running"] += 1
        c = checks.get(a.id)
        if c and a.initial_done:
            d["verified"] += 1
            d["complete"] += c.ok is True
            d["gaps"] += c.ok is False
    for name, d in doms.items():
        if name in st.get("finished", {}):
            d["state"] = "terminé"
        elif name in st.get("launched", {}) or d["running"]:
            d["state"] = "en cours"
        elif name in st.get("skipped", {}):
            d["state"] = "ignoré"
            d["reason"] = st["skipped"][name]
        elif name in st.get("queue", []):
            d["state"] = "en file"
        else:
            d["state"] = "terminé" if d["migrated"] == d["accounts"] else "non lancé"
    total = sum(d["size"] for d in doms.values())
    done = sum(d["done_size"] for d in doms.values())
    # Débit et fin estimée, mesurés depuis le démarrage de la migration automatique.
    rate = eta = None
    if st["status"] == "running" and st.get("started_at"):
        elapsed = (now() - dt.datetime.fromisoformat(st["started_at"])).total_seconds()
        remaining_planned = sum(d["size"] - d["done_size"] for n, d in doms.items()
                                if n in st.get("queue", []) or n in st.get("launched", {}))
        moved = sum(d["done_size"] for d in doms.values()) - (st.get("done_bytes_at_start") or 0)
        if elapsed > 300 and moved > 0:
            rate = moved / elapsed
            eta = (now() + dt.timedelta(seconds=remaining_planned / rate)).isoformat(sep=" ")
    order = {"en cours": 0, "en file": 1, "ignoré": 2, "non lancé": 3, "terminé": 4}
    return {"autopilot": st, "total_bytes": total, "done_bytes": done,
            "accounts": len(accs), "migrated": sum(a.initial_done for a in accs),
            "pct": round(100 * done / total, 1) if total else 0, "rate_bps": rate, "eta": eta,
            "free_bytes": free_bytes(), "min_free_gb": settings.tuning()["autopilot_min_free_gb"],
            "domains": sorted(doms.values(), key=lambda d: (order.get(d["state"], 9), d["domain"]))}
