"""Vérification de complétude : pour chaque compte, nombre d'éléments par dossier sur la source
(GetFolderRequest, lecture seule) et sur la cible. Un dossier où la cible a moins d'éléments que
la source est un écart : quelque chose n'a pas été copié."""
import logging
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import select

from .clients import source_soap, target_soap
from .db import Account, AccountCheck, now, session
from .zimbra.soap import many

log = logging.getLogger("zmig.verify")


def folder_counts(cli, email: str) -> dict:
    """{chemin: (vue, nombre d'éléments)} — les partages montés (« link ») ne sont pas parcourus."""
    out = {}

    def walk(folders):
        for f in many(folders):
            if f.get("name") != "USER_ROOT":
                out[f.get("absFolderPath") or f.get("name") or ""] = (f.get("view") or "message", int(f.get("n") or 0))
            walk(f.get("folder"))

    walk(cli.call("GetFolderRequest", {}, ns="urn:zimbraMail", account=email).get("folder"))
    return out


def compare(src: dict, tgt: dict) -> dict:
    gaps = [{"path": p, "view": v, "src": n, "tgt": tgt.get(p, (v, 0))[1]}
            for p, (v, n) in sorted(src.items()) if tgt.get(p, (v, 0))[1] < n]
    return {"ok": not gaps, "src_total": sum(n for _, n in src.values()),
            "tgt_total": sum(n for _, n in tgt.values()), "gaps": gaps}


def check_account(aid: int) -> dict:
    with session() as s:
        a = s.get(Account, aid)
        email, kind = a.email, a.kind
    try:
        if kind == "galsync":  # carnet GAL régénéré par Zimbra (zmgsautil) : rien à comparer
            r = {"ok": True, "src_total": 0, "tgt_total": 0, "gaps": [], "error": None}
        else:
            r = {**compare(folder_counts(source_soap(), email), folder_counts(target_soap(), email)), "error": None}
    except Exception as e:  # noqa: BLE001
        r = {"ok": None, "src_total": 0, "tgt_total": 0, "gaps": [], "error": str(e)[:500]}
    with session() as s:
        c = s.get(AccountCheck, aid) or AccountCheck(account_id=aid)
        c.checked_at, c.ok, c.src_total, c.tgt_total, c.gaps, c.error = (
            now(), r["ok"], r["src_total"], r["tgt_total"], r["gaps"], r["error"])
        s.merge(c)
    return r


def run(ids: list[int], parallel: int = 4) -> dict:
    with ThreadPoolExecutor(max(1, parallel), thread_name_prefix="verify") as ex:
        res = list(ex.map(check_account, ids))
    out = {"checked": len(res), "ok": sum(r["ok"] is True for r in res),
           "gaps": sum(r["ok"] is False for r in res), "errors": sum(r["ok"] is None for r in res)}
    log.info("vérification : %s", out)
    return out


def migrated_ids(s, domains: list[str] | None = None) -> list[int]:
    q = select(Account.id).where(Account.initial_done.is_(True), Account.removed.is_(False),
                                 Account.excluded.is_(False))
    if domains:
        q = q.where(Account.domain.in_(domains))
    return list(s.scalars(q).all())
