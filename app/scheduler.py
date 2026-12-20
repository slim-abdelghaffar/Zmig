"""Scheduler interne (APScheduler) : delta, surveillance source, services, disque, résumés."""
import datetime as dt
import logging
import os
import threading
import time

from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import select

from . import autopilot, detect, settings
from .db import Account, DeltaStat, now, session
from .db import Job
from .jobs import ACTIVE, enqueue_many
from .logs import disk_status, storage_dir
from .notify import notify
from .phases import discovery, services
from .phases.sync import delta_overview

log = logging.getLogger("zmig.scheduler")
_last: dict[str, float] = {}
_locks: dict[str, threading.Lock] = {}


def _due(name: str, interval_s: float) -> bool:
    t = time.time()
    if t - _last.get(name, 0) >= interval_s:
        _last[name] = t
        return True
    return False


def _guarded(name: str, fn):
    lk = _locks.setdefault(name, threading.Lock())
    if not lk.acquire(blocking=False):
        return
    try:
        fn()
    except Exception as e:  # noqa: BLE001
        log.warning("tâche planifiée %s en échec : %s", name, e)
    finally:
        lk.release()


def delta_due(accs, sts: dict, busy: set, t: dict, n: dt.datetime) -> tuple[list, list]:
    """(comptes avec changement détecté, autres comptes dus), chacun du plus urgent au moins urgent.

    Détection active et relevé fiable : changement détecté -> tout de suite (au plus toutes les 15 s),
    sinon delta de sécurité toutes les delta_sweep_min minutes. Sans relevé fiable (détection désactivée,
    compte illisible, erreur delta) : rotation classique toutes les delta_interval_s secondes."""
    cutoff = n - dt.timedelta(seconds=t["delta_interval_s"])
    soon = n - dt.timedelta(seconds=15)
    sweep = n - dt.timedelta(minutes=max(1, t["delta_sweep_min"]))
    pending, other = [], []
    for a in accs:
        if a.id in busy:
            continue
        st = sts.get(a.id)
        last = a.delta_last_try
        if t["detect_enabled"] and a.delta_status != "error" and detect.known(st, n, t):
            if detect.is_pending(st):
                if last is None or last <= soon:
                    pending.append(a)
            elif last is None or last <= sweep:
                other.append(a)
        elif last is None or last <= cutoff:
            other.append(a)
    pending.sort(key=lambda a: sts[a.id].pending_since or n)
    other.sort(key=lambda a: a.delta_last_ok or dt.datetime.min)  # les plus en retard d'abord
    return pending, other


def delta_tick():
    t = settings.tuning()
    if not t["delta_enabled"]:
        return
    with session() as s:
        busy = {rid for (rid,) in s.execute(select(Job.ref_id).where(
            Job.kind.in_(("delta_sync", "initial_sync", "test_pipeline")), Job.status.in_(ACTIVE)))}
        accs = s.scalars(select(Account).where(
            Account.initial_done.is_(True), Account.removed.is_(False), Account.excluded.is_(False))).all()
        pending, other = delta_due(accs, detect.states(s), busy, t, now())
        items = [dict(kind="delta_sync", ref_type="account", ref_id=a.id, label=f"Delta {a.email}",
                      priority=prio, max_attempts=1)
                 for prio, group in ((60, pending), (80, other)) for a in group]
    if items:
        enqueue_many(items)


def detect_tick():
    """Relevé de l'état des boîtes source, puis delta immédiat des comptes qui ont changé."""
    if not settings.tuning()["detect_enabled"]:
        return
    r = detect.run_detection()
    if r["pending"]:
        delta_tick()


def delta_summary():
    t = settings.tuning()
    if not t["delta_enabled"]:
        return
    with session() as s:
        stats = s.scalars(select(DeltaStat).where(DeltaStat.notified.is_(False))).all()
        for x in stats:
            x.notified = True
        msgs = sum(x.msgs for x in stats)
        items = sum(x.tgz_items for x in stats)
        accs = len({x.account_id for x in stats})
        nbytes = sum(x.bytes for x in stats)
    d = delta_overview()
    if msgs or items or d["error"]:
        notify("info" if not d["error"] else "warning", "delta",
               f"Cycle delta : {msgs} nouveau(x) mail(s), {items} contact(s)/événement(s) sur {accs} compte(s)",
               f"{nbytes / 1048576:.1f} Mo transférés. À jour : {d['up_to_date']}/{d['eligible']}, "
               f"en retard : {d['late']}, en erreur : {d['error']}.")


def disk_check():
    d = disk_status()
    if d["alert"]:
        notify("critical", "disk", f"Espace disque bas sur le site cible : {d['free_pct']} % libre",
               f"{d['path']} — seuil {d['alert_pct']} %", push=True, dedup_key="disk", cooldown=3600)


def tgz_cleanup():
    """Purge des TGZ orphelins (échecs) de plus de 48 h ; les réussis sont purgés immédiatement."""
    root = storage_dir("tgz")
    limit = time.time() - 48 * 3600
    for dirpath, _d, files in os.walk(root):
        for fn in files:
            p = os.path.join(dirpath, fn)
            try:
                if os.path.getmtime(p) < limit:
                    os.remove(p)
            except OSError:
                pass


def tick():
    t = settings.tuning()
    if t["detect_enabled"] and _due("detect", max(20, t["detect_interval_s"])):
        threading.Thread(target=_guarded, args=("detect", detect_tick), daemon=True).start()
    if _due("delta", max(15, t["delta_interval_s"] / 2)):
        threading.Thread(target=_guarded, args=("delta", delta_tick), daemon=True).start()
    if _due("surveillance", max(30, t["surveillance_interval_s"])):
        threading.Thread(target=_guarded, args=("surveillance", discovery.run_surveillance), daemon=True).start()
    if _due("services", max(30, t["services_interval_s"])):
        threading.Thread(target=_guarded, args=("services", services.run_services_check), daemon=True).start()
    if _due("summary", max(1, t["delta_summary_interval_min"]) * 60):
        threading.Thread(target=_guarded, args=("summary", delta_summary), daemon=True).start()
    if _due("disk", 60):
        threading.Thread(target=_guarded, args=("disk", disk_check), daemon=True).start()
    if _due("autopilot", 15):
        threading.Thread(target=_guarded, args=("autopilot", autopilot.tick), daemon=True).start()
    if _due("cleanup", 3600):
        threading.Thread(target=_guarded, args=("cleanup", tgz_cleanup), daemon=True).start()


def start() -> BackgroundScheduler:
    sched = BackgroundScheduler()
    sched.add_job(tick, "interval", seconds=10, id="tick", max_instances=1, coalesce=True)
    sched.start()
    return sched
