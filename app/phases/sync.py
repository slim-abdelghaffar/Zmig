"""Phases 5 et 6 : synchronisation initiale et delta.

Mail       : imapsync (source via proxy lecture seule, limité par imap_limiter).
Contacts / : export REST TGZ (GET source, fichier écrit sur la cible, limité par rest_limiter),
agenda /     import REST sur la cible, puis purge du fichier.
tâches
"""
import datetime as dt
import math
import os
import tarfile
import threading

from sqlalchemy import func, select

from .. import detect, imapmeta, imapsync, settings
from ..clients import source_soap, target_soap
from ..db import Account, DeltaStat, Job, now, session
from ..jobs import ACTIVE, handler
from ..logs import disk_status, imapsync_cache_dir, tgz_path
from ..notify import notify
from ..safety import PermanentError
from ..throttle import imap_limiter, rest_limiter
from ..zimbra.soap import many


def wants_mail(acc: Account) -> bool:
    if acc.kind == "galsync":
        return False
    if acc.kind == "system" and not settings.tuning()["sync_system_accounts"]:
        return False
    return True


def wants_tgz(acc: Account) -> bool:
    return acc.kind in ("user", "resource")


def mail_via_tgz(acc: Account) -> bool:
    """Compte non actif sur la source (locked, closed, lockout, maintenance…) : l'IMAP source le refuse
    et on ne modifie jamais la source -> le mail passe par l'export REST admin (lecture), qui fonctionne."""
    return (acc.status or "active") != "active"


def sync_plan(acc: Account) -> tuple[bool, str]:
    """(utiliser imapsync ?, types à exporter en TGZ — "" si aucun)."""
    types = [x for x in settings.tuning()["tgz_types"].split(",") if x] if wants_tgz(acc) else []
    use_imap = wants_mail(acc) and not mail_via_tgz(acc)
    if wants_mail(acc) and mail_via_tgz(acc):
        types.append("message")
    return use_imap, ",".join(types)


def _count_tar(path: str) -> int:
    try:
        with tarfile.open(path, "r:gz") as tf:
            return sum(1 for m in tf if m.isfile() and m.name.endswith(".meta"))  # 1 .meta par élément
    except (tarfile.TarError, OSError, EOFError):
        return -1


def split_bounds(email: str, size_bytes: int, mode: str, log) -> list[int]:
    """Bornes d'âge pour copier une grosse boîte avec plusieurs imapsync en parallèle ([] = un seul flux)."""
    t = settings.tuning()
    min_gb = float(t.get("imapsync_split_min_gb") or 0)
    parts = max(1, min(8, int(t.get("imapsync_split_parts") or 1)))
    if mode != "initial" or min_gb <= 0 or parts < 2 or (size_bytes or 0) < min_gb * 2**30:
        return []
    try:
        return imapmeta.age_boundaries(imapmeta.message_ages(email), parts)
    except Exception as e:  # noqa: BLE001
        log(f"découpage impossible ({e}) : imapsync en un seul flux")
        return []


def _split_run(email: str, bounds: list[int], log) -> dict:
    """Pré-création des dossiers, N tranches d'âge disjointes en parallèle, puis passe de finition."""
    n = len(bounds) + 1
    edges = [None, *bounds, None]
    log(f"grosse boîte : {n} imapsync en parallèle, tranches d'âge (jours) : {bounds}")
    with imap_limiter.slot():
        imapsync.run(email, "initial", log, ["--justfolders"], tag="_dossiers")
    results: list[dict | None] = [None] * n
    errors: list[str] = []

    def part(i: int):
        args = []
        if edges[i] is not None:
            args += ["--minage", str(edges[i])]
        if edges[i + 1] is not None:
            args += ["--maxage", str(edges[i + 1])]
        args += ["--pidfile", os.path.join(imapsync_cache_dir(email), f"imapsync_part{i + 1}.pid")]
        try:
            with imap_limiter.slot():
                results[i] = imapsync.run(email, "initial", log, args, tag=f"_tranche{i + 1}sur{n}")
        except Exception as e:  # noqa: BLE001
            errors.append(f"tranche {i + 1} : {e}")

    threads = [threading.Thread(target=part, args=(i,), name=f"imapsync-part{i + 1}") for i in range(n)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    if errors:
        log("tranches en erreur, la passe de finition reprend les messages manquants : " + " | ".join(errors)[:1500])
    # Passe de finition sans filtre : même cache, ne copie que ce qui manque (0 attendu si tout est passé).
    with imap_limiter.slot():
        fin = imapsync.run(email, "initial", log, tag="_finition")
    done = [r for r in results if r]
    fin["transferred"] += sum(r["transferred"] for r in done)
    fin["bytes"] += sum(r["bytes"] for r in done)
    fin["parts"] = n
    return fin


def mail_sync(account_id: int, mode: str, ctx) -> dict:
    with session() as s:
        acc = s.get(Account, account_id)
        acc.mail_status, email, size = "running", acc.email, acc.size_bytes
    try:
        bounds = split_bounds(email, size, mode, ctx.log)
        if bounds:
            st = _split_run(email, bounds, ctx.log)
        else:
            with imap_limiter.slot():
                st = imapsync.run(email, mode, ctx.log)
        with session() as s:
            acc = s.get(Account, account_id)
            acc.mail_status, acc.mail_error, acc.mail_last_sync = "done", None, now()
            acc.mail_msgs_total = (acc.mail_msgs_total or 0) + st["transferred"]
            acc.mail_bytes_total = (acc.mail_bytes_total or 0) + st["bytes"]
        return st
    except Exception as e:
        with session() as s:
            acc = s.get(Account, account_id)
            acc.mail_status, acc.mail_error = "error", str(e)[:2000]
        raise


def tgz_sync(account_id: int, mode: str, ctx, types: str) -> dict:
    t = settings.tuning()
    with session() as s:
        acc = s.get(Account, account_id)
        acc.tgz_status, email = "running", acc.email
        last, last_full = acc.tgz_last_sync, acc.tgz_last_full
    start = now()
    full = mode == "initial" or not last or not last_full or \
        (start - last_full) > dt.timedelta(hours=t["tgz_full_every_h"])
    params = {"fmt": "tgz", "types": types}
    if not full:
        since = last - dt.timedelta(hours=t["tgz_overlap_hours"])
        days = max(1, math.ceil((start - since).total_seconds() / 86400)) + 1
        params["query"] = f"after:-{days}day"  # date relative : indépendante de la locale
    resolve = t["tgz_resolve_initial"] if full else t["tgz_resolve_delta"]
    try:
        d = disk_status()
        if d["alert"]:
            notify("critical", "disk", "Espace disque insuffisant : exports TGZ suspendus",
                   f"{d['free_pct']} % libre sur {d['path']}", push=True, dedup_key="disk-tgz", cooldown=3600)
            raise RuntimeError(f"espace disque sous le seuil ({d['free_pct']} % libre)")
        dest = tgz_path(email, "full" if full else "delta")
        with rest_limiter.slot():
            size = source_soap().rest_export(email, params, dest)
        items = 0
        if size:
            items = _count_tar(dest)
            if items != 0:
                target_soap().rest_import(email, dest, resolve)
            os.remove(dest)  # purge : import confirmé (ou export vide)
        ctx.log(f"TGZ {'complet' if full else 'delta'} [{types}] : {size} octets, {items} élément(s), resolve={resolve}")
        with session() as s:
            acc = s.get(Account, account_id)
            acc.tgz_status, acc.tgz_error, acc.tgz_last_sync = "done", None, start
            if "message" in types.split(","):  # mail transféré par TGZ (compte non actif sur la source)
                acc.mail_status, acc.mail_error, acc.mail_last_sync = "done", None, start
            acc.tgz_bytes_total = (acc.tgz_bytes_total or 0) + size
            if full:
                acc.tgz_last_full = start
        return {"bytes": size, "items": max(items, 0), "full": full}
    except Exception as e:
        with session() as s:
            acc = s.get(Account, account_id)
            acc.tgz_status, acc.tgz_error = "error", str(e)[:2000]
        raise


def initial_sync_impl(ctx, account_id: int) -> dict:
    with session() as s:
        acc = s.get(Account, account_id)
        if acc.create_status != "done":
            raise PermanentError("compte non créé sur la cible : lancer d'abord la création")
        use_imap, types = sync_plan(acc)
        if not use_imap and "message" in types:
            ctx.log(f"compte '{acc.status}' sur la source : IMAP refusé, mail transféré par export REST TGZ")
        email = acc.email
    snap = detect.start_snapshot(account_id, email, ctx.log)
    res, errors = {}, []
    if use_imap:
        try:
            res["mail"] = mail_sync(account_id, "initial", ctx)
        except Exception as e:  # noqa: BLE001
            errors.append(f"mail : {e}")
    if types:
        try:
            res["tgz"] = tgz_sync(account_id, "initial", ctx, types)
        except Exception as e:  # noqa: BLE001
            errors.append(f"TGZ ({types}) : {e}")
    if errors:
        raise RuntimeError(" ; ".join(errors))
    with session() as s:
        acc = s.get(Account, account_id)
        acc.initial_done, acc.initial_done_at = True, now()
        acc.delta_last_ok, acc.delta_status = now(), "ok"
    detect.mark_synced(account_id, snap)
    return res


@handler("initial_sync")
def initial_sync_job(ctx):
    return initial_sync_impl(ctx, ctx.ref_id)


@handler("delta_sync")
def delta_sync_job(ctx):
    t = settings.tuning()
    with session() as s:
        acc = s.get(Account, ctx.ref_id)
        acc.delta_status, acc.delta_last_try = "running", now()
        (use_imap, types), email = sync_plan(acc), acc.email
        tgz_due = not acc.tgz_last_sync or (now() - acc.tgz_last_sync).total_seconds() >= t["tgz_delta_interval_s"]
    snap = detect.start_snapshot(ctx.ref_id, email, ctx.log)
    msgs = nbytes = items = 0
    errors = []
    if use_imap:
        try:
            st = mail_sync(ctx.ref_id, "delta", ctx)
            msgs, nbytes = st["transferred"], st["bytes"]
        except Exception as e:  # noqa: BLE001
            errors.append(f"mail : {e}")
    if types and tgz_due:
        try:
            items = tgz_sync(ctx.ref_id, "delta", ctx, types)["items"]
        except Exception as e:  # noqa: BLE001
            errors.append(f"TGZ ({types}) : {e}")
    with session() as s:
        acc = s.get(Account, ctx.ref_id)
        if errors:
            acc.delta_failures = (acc.delta_failures or 0) + 1
            acc.delta_status, acc.delta_error = "error", " ; ".join(errors)[:2000]
            fails = acc.delta_failures
        else:
            acc.delta_failures, acc.delta_status, acc.delta_error = 0, "ok", None
            acc.delta_last_ok, acc.delta_last_msgs = now(), msgs
            fails = 0
        if msgs or items:
            s.add(DeltaStat(ts=now(), account_id=ctx.ref_id, msgs=msgs, bytes=nbytes, tgz_items=items))
    if not errors:
        detect.mark_synced(ctx.ref_id, snap)
    if errors:
        if fails in (3, 10, 30, 100):
            notify("critical", "delta", f"Échecs delta répétés ({fails}) : {email}", " ; ".join(errors), push=True)
        raise RuntimeError(" ; ".join(errors))
    return {"msgs": msgs, "bytes": nbytes, "tgz_items": items}


def eligible_for_delta(s):
    return s.scalars(select(Account).where(Account.initial_done.is_(True), Account.removed.is_(False),
                                           Account.excluded.is_(False))).all()


def delta_classes(s) -> dict:
    """Classement des comptes en delta. Avec la détection : « à jour » = aucun changement depuis la
    dernière synchro ; « delta nécessaire » = changement détecté ; « en retard » = changement détecté
    depuis plus du seuil, ou compte non vérifiable dont le dernier delta est trop ancien."""
    t = settings.tuning()
    n = now()
    lag = dt.timedelta(minutes=t["lag_threshold_min"])
    accs = eligible_for_delta(s)
    sts = detect.states(s)
    out = {"accounts": accs, "states": sts, "up": [], "pending": [], "late": [], "error": [], "unknown": []}
    for a in accs:
        st = sts.get(a.id)
        stale = not a.delta_last_ok or n - a.delta_last_ok > lag
        if a.delta_status == "error":
            out["error"].append(a)
            if detect.is_pending(st):
                out["pending"].append(a)
            continue
        if t["detect_enabled"] and detect.known(st, n, t):
            if detect.is_pending(st):
                out["pending"].append(a)
                if st.pending_since and n - st.pending_since > lag:
                    out["late"].append(a)
            else:
                out["up"].append(a)
            continue
        if t["detect_enabled"]:
            out["unknown"].append(a)
            if detect.is_pending(st):
                out["pending"].append(a)
        (out["late"] if stale else out["up"]).append(a)
    return out


def delta_overview() -> dict:
    t = settings.tuning()
    with session() as s:
        c = delta_classes(s)
        sts = c["states"]
        n = now()
        tot_mail = s.scalar(select(func.coalesce(func.sum(Account.mail_bytes_total), 0)))
        tot_tgz = s.scalar(select(func.coalesce(func.sum(Account.tgz_bytes_total), 0)))
        last_hour = s.scalars(select(DeltaStat).where(DeltaStat.ts >= n - dt.timedelta(hours=1))).all()
        busy = {rid for (rid,) in s.execute(select(Job.ref_id).where(
            Job.kind.in_(("delta_sync", "initial_sync", "test_pipeline")), Job.status.in_(ACTIVE)))}

        def prow(a):
            st = sts.get(a.id)
            diff = None if st.synced_mail is None else st.src_mail - st.synced_mail
            diff_other = None if st.synced_other is None else st.src_other - st.synced_other
            return {"id": a.id, "email": a.email, "src_mail": st.src_mail, "synced_mail": st.synced_mail,
                    "diff_mail": diff, "diff_other": diff_other,
                    "pending_since": st.pending_since.isoformat(sep=" ") if st.pending_since else None,
                    "checked_at": st.checked_at.isoformat(sep=" ") if st.checked_at else None,
                    "delta_status": a.delta_status, "in_progress": a.id in busy}

        pending = sorted(c["pending"], key=lambda a: sts[a.id].pending_since or n)
        return {
            "enabled": t["delta_enabled"], "interval_s": t["delta_interval_s"],
            "detect_enabled": t["detect_enabled"], "detect_interval_s": t["detect_interval_s"],
            "sweep_min": t["delta_sweep_min"], "detect": dict(detect.STATUS),
            "eligible": len(c["accounts"]), "up_to_date": len(c["up"]), "late": len(c["late"]),
            "error": len(c["error"]), "pending": len(pending), "unknown": len(c["unknown"]),
            "bytes_transferred_total": int(tot_mail) + int(tot_tgz),
            "last_hour_msgs": sum(x.msgs for x in last_hour),
            "last_hour_items": sum(x.tgz_items for x in last_hour),
            "pending_accounts": [prow(a) for a in pending[:500]],
            "late_accounts": [{"id": a.id, "email": a.email,
                               "last_ok": a.delta_last_ok.isoformat(sep=" ") if a.delta_last_ok else None}
                              for a in c["late"][:200]],
            "error_accounts": [{"id": a.id, "email": a.email, "error": a.delta_error,
                                "failures": a.delta_failures} for a in c["error"][:200]],
            "unknown_accounts": [{"id": a.id, "email": a.email,
                                  "error": (sts[a.id].check_error if a.id in sts else "jamais vérifié")}
                                 for a in c["unknown"][:200]],
        }


# --- Comptage des éléments par type (lecture seule : GetFolderRequest) ------------------
_VIEW = {"message": "mail", "conversation": "mail", "contact": "contacts",
         "appointment": "calendar", "task": "tasks"}


def count_items(cli, email: str) -> dict:
    r = cli.call("GetFolderRequest", {}, ns="urn:zimbraMail", account=email)
    out = {"mail": 0, "contacts": 0, "calendar": 0, "tasks": 0}

    def walk(folders):
        for f in many(folders):
            view = _VIEW.get(f.get("view") or "message")
            if view and f.get("name") != "USER_ROOT":
                out[view] += int(f.get("n", 0) or 0)
            walk(f.get("folder"))  # les "link" (partages montés) ne sont pas parcourus

    walk(r.get("folder"))
    return out


def compare_counts(email: str) -> dict:
    src = count_items(source_soap(), email)
    tgt = count_items(target_soap(), email)
    tol = settings.tuning()["sample_tolerance"]
    return {"email": email, "source": src, "target": tgt,
            "ok": {k: tgt[k] >= src[k] - tol for k in src}}
