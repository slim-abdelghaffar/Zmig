"""Détection des comptes qui ont besoin d'un delta.

Lecture seule : un GetFolderRequest par compte sur la source (déjà dans la liste blanche), qui donne
pour chaque dossier le nombre d'éléments (n), la taille (s), le compteur de modifications IMAP (i4ms)
et le prochain UID (i4next). Un nouveau mail, un mail déplacé ou supprimé, un drapeau changé, un contact
ou un rendez-vous modifié change l'empreinte.

Un compte a besoin d'un delta quand l'empreinte source actuelle diffère de celle relevée au DÉBUT de
sa dernière synchro réussie : ce qui est arrivé pendant la synchro reste donc signalé.
"""
import datetime as dt
import hashlib
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import select

from . import settings
from .clients import source_soap
from .db import Account, MailboxState, now, session
from .zimbra.soap import many

log = logging.getLogger("zmig.detect")
MAIL_VIEWS = {"", "message", "conversation"}
STATUS: dict = {"running": False, "last_run": None, "duration_s": None, "checked": 0, "errors": 0,
                "pending": 0}


def snapshot(resp: dict) -> dict:
    """Empreinte d'une réponse GetFolderRequest (les partages montés, « link », ne sont pas parcourus)."""
    rows = []

    def walk(folders):
        for f in many(folders):
            if f.get("name") != "USER_ROOT":
                rows.append((f.get("absFolderPath") or f.get("name") or "", f.get("view") or "",
                             int(f.get("n") or 0), int(f.get("s") or 0),
                             int(f.get("i4ms") or 0), int(f.get("i4next") or 0)))
            walk(f.get("folder"))

    walk(resp.get("folder"))
    rows.sort()
    return {"fp": hashlib.sha1(json.dumps(rows).encode()).hexdigest()[:40],
            "mail": sum(r[2] for r in rows if r[1] in MAIL_VIEWS),
            "other": sum(r[2] for r in rows if r[1] not in MAIL_VIEWS)}


def read_source(email: str) -> dict:
    return snapshot(source_soap().call("GetFolderRequest", {}, ns="urn:zimbraMail", account=email))


def _state(s, aid: int) -> MailboxState:
    st = s.get(MailboxState, aid)
    if not st:
        st = MailboxState(account_id=aid, src_mail=0, src_other=0)
        s.add(st)
    return st


def _record(s, aid: int, snap: dict | None, err: str | None):
    st = _state(s, aid)
    st.checked_at = now()
    if snap is None:
        st.check_error = (err or "erreur inconnue")[:1000]
        return
    st.src_fp, st.src_mail, st.src_other, st.check_error = snap["fp"], snap["mail"], snap["other"], None
    if st.src_fp != st.synced_fp:
        st.pending_since = st.pending_since or now()
    else:
        st.pending_since = None


def is_pending(st: MailboxState | None) -> bool:
    return bool(st and st.src_fp and st.src_fp != st.synced_fp)


def eligible_ids(s) -> list[tuple[int, str]]:
    return [(a.id, a.email) for a in s.scalars(select(Account).where(
        Account.initial_done.is_(True), Account.removed.is_(False), Account.excluded.is_(False))).all()]


def run_detection(ids: list[int] | None = None) -> dict:
    """Relève l'empreinte source de tous les comptes en delta (ou de ceux donnés)."""
    t = settings.tuning()
    with session() as s:
        accs = eligible_ids(s)
    if ids is not None:
        wanted = set(ids)
        accs = [x for x in accs if x[0] in wanted]
    t0 = time.time()
    STATUS["running"] = True

    def one(item):
        aid, email = item
        try:
            return aid, read_source(email), None
        except Exception as e:  # noqa: BLE001
            return aid, None, str(e)

    try:
        with ThreadPoolExecutor(max(1, min(16, int(t["detect_parallel"]))), thread_name_prefix="detect") as ex:
            results = list(ex.map(one, accs))
        with session() as s:
            for aid, snap, err in results:
                _record(s, aid, snap, err)
            pending = sum(is_pending(st) for st in s.scalars(select(MailboxState)).all()
                          if st.account_id in {a for a, _ in accs})
    finally:
        STATUS["running"] = False
    errors = sum(1 for _, snap, _ in results if snap is None)
    if ids is None:
        STATUS.update(last_run=now().isoformat(sep=" "), duration_s=round(time.time() - t0, 1),
                      checked=len(accs), errors=errors, pending=pending)
    if errors:
        log.warning("détection : %s compte(s) illisible(s) sur %s", errors, len(accs))
    return {"checked": len(accs), "errors": errors, "pending": pending}


def start_snapshot(aid: int, email: str, ctxlog=None) -> dict | None:
    """Relevé pris au début d'une synchro. Repli : dernier relevé connu (tout ce qu'il couvre est
    forcément antérieur au début de la synchro, donc copié par elle)."""
    try:
        snap = read_source(email)
        with session() as s:
            _record(s, aid, snap, None)
        if ctxlog:
            ctxlog(f"état source au début de la synchro : {snap['mail']} mail(s), {snap['other']} autre(s) élément(s)")
        return snap
    except Exception as e:  # noqa: BLE001
        with session() as s:
            st = s.get(MailboxState, aid)
            if st and st.src_fp:
                return {"fp": st.src_fp, "mail": st.src_mail, "other": st.src_other}
        if ctxlog:
            ctxlog(f"relevé de l'état source impossible ({e}) : le compte restera « à vérifier »")
        return None


def mark_synced(aid: int, snap: dict | None):
    if not snap:
        return
    with session() as s:
        st = _state(s, aid)
        st.synced_fp, st.synced_mail, st.synced_other, st.synced_at = snap["fp"], snap["mail"], snap["other"], now()
        # changement arrivé pendant la synchro : de nouveau « delta nécessaire », à compter de maintenant
        st.pending_since = now() if st.src_fp and st.src_fp != st.synced_fp else None


def states(s) -> dict[int, MailboxState]:
    return {st.account_id: st for st in s.scalars(select(MailboxState)).all()}


def known(st: MailboxState | None, n: dt.datetime, t: dict) -> bool:
    """Relevé récent et sans erreur : on peut se fier à la détection pour ce compte."""
    if not st or not st.src_fp or st.check_error or not st.checked_at:
        return False
    return n - st.checked_at <= dt.timedelta(seconds=max(180, 3 * t["detect_interval_s"]))
