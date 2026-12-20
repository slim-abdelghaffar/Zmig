"""Phase 4 : création des comptes / resources / listes sur la CIBLE, mot de passe identique.

Le hash userPassword est LU sur la source (LDAP read_only) puis ÉCRIT sur la cible (LDAP),
suivi d'un FlushCache côté cible. Le hash n'est jamais stocké en base (seule une empreinte).
"""
from sqlalchemy import select

from .. import ldapops, settings
from ..clients import target_soap
from ..db import Account, Alias, DList, now, session
from ..jobs import handler
from ..notify import notify
from ..safety import PermanentError
from ..zimbra.attrs import ACCOUNT_STRIP, DL_STRIP, first, strip, to_a
from ..zimbra.soap import ZimbraFault, many, one
from .config_replication import cos_id_map


def target_account(tgt, email: str) -> dict | None:
    try:
        r = tgt.call("GetAccountRequest", {"account": {"by": "name", "_content": email}, "applyCos": "0"})
        return one(r.get("account"))
    except ZimbraFault as e:
        if e.code == "account.NO_SUCH_ACCOUNT":
            return None
        raise


def _account_attrs(acc: Account) -> dict:
    a = strip(dict(acc.attrs or {}), ACCOUNT_STRIP)
    src_cos = first(acc.attrs or {}, "zimbraCOSId")
    if src_cos:
        cmap = cos_id_map()
        if src_cos in cmap:
            a["zimbraCOSId"] = [cmap[src_cos]]
    # Pendant la migration le compte cible doit être ACTIF (Zimbra refuse sinon tout import/IMAP).
    # Le statut source (locked, closed…) est réappliqué à la bascule (job apply_status).
    if first(a, "zimbraAccountStatus", "active") != "active":
        a["zimbraAccountStatus"] = ["active"]
    return a


def inject_password(acc_zid: str, target_id: str, email: str, log) -> str | None:
    with ldapops.SourceLdap() as sl:
        h = sl.password_hash(acc_zid)
        src_dn = sl.dn_of(acc_zid) if settings.tuning()["copy_identities_signatures"] else None
        children = sl.child_entries(src_dn) if src_dn else []
    if not h:
        log("aucun userPassword sur la source (compte système / sans mot de passe) : rien à injecter")
    with ldapops.TargetLdap() as tl:
        dn = tl.dn_of(target_id)
        if not dn:
            raise RuntimeError(f"DN LDAP cible introuvable pour {email}")
        if h:
            tl.set_password_hash(dn, h)
            if tl.password_hash(target_id) != h:
                raise RuntimeError("vérification du hash injecté en échec")
            log(f"hash mot de passe injecté ({h[:7].decode(errors='replace')}…)")
        copied = 0
        for cdn, raw in children:
            if tl.add_child(dn, cdn, raw):
                copied += 1
        if copied:
            log(f"{copied} identité(s)/signature(s) copiée(s)")
    target_soap().call("FlushCacheRequest", {"cache": {"type": "account", "allServers": "1",
                                                        "entry": [{"by": "id", "_content": target_id}]}})
    return ldapops.fingerprint(h)


def create_account_impl(ctx, account_id: int, resync_attrs: bool = False) -> dict:
    tgt = target_soap()
    with session() as s:
        acc = s.get(Account, account_id)
        if acc is None or acc.removed:
            raise PermanentError("compte absent de l'inventaire source")
        acc.create_status, acc.create_error = "running", None
        email, zid, kind, acc_status = acc.email, acc.zimbra_id, acc.kind, acc.status
        attrs = _account_attrs(acc)
        aliases = [a.email for a in s.scalars(select(Alias).where(Alias.target_name == email,
                                                                  Alias.removed.is_(False))).all()]
    try:
        existing = target_account(tgt, email)
        if existing:
            target_id = existing["id"]
            outcome = "existait déjà"
            if (acc_status or "active") != "active":
                tgt.call("ModifyAccountRequest", {"id": target_id, "a": [{"n": "zimbraAccountStatus", "_content": "active"}]})
                ctx.log(f"statut source '{acc_status}' : compte cible maintenu ACTIF pendant la migration")
            if resync_attrs:
                tgt.call("ModifyAccountRequest", {"id": target_id, "a": to_a(attrs)})
                outcome = "attributs re-synchronisés"
        else:
            req = "CreateCalendarResourceRequest" if kind == "resource" else "CreateAccountRequest"
            resp = None
            if settings.tuning()["preserve_zimbra_ids"]:
                try:
                    resp = tgt.call(req, {"name": email, "a": to_a({**attrs, "zimbraId": [zid]})})
                except ZimbraFault as e:
                    if e.code == "account.ACCOUNT_EXISTS":
                        raise
                    ctx.log(f"zimbraId non préservé ({e.code}), création avec un nouvel id")
            if resp is None:
                resp = tgt.call(req, {"name": email, "a": to_a(attrs)})
            obj = one(resp.get("calresource") if kind == "resource" else resp.get("account"))
            target_id = obj["id"]
            outcome = "créé"
        ctx.log(f"compte {outcome} sur la cible (id {target_id})")
        fp = inject_password(zid, target_id, email, ctx.log)
        alias_err = []
        for al in aliases:
            try:
                tgt.call("AddAccountAliasRequest", {"id": target_id, "alias": al})
                _alias_status(al, "done", None)
            except ZimbraFault as e:
                if e.code == "account.ACCOUNT_EXISTS":
                    _alias_status(al, "done", None)
                else:
                    alias_err.append(f"{al}: {e.code}")
                    _alias_status(al, "error", str(e))
        with session() as s:
            acc = s.get(Account, account_id)
            acc.create_status, acc.target_id, acc.created_at = "done", target_id, now()
            acc.pwd_injected_fp = fp
            acc.create_error = ("alias : " + ", ".join(alias_err)) if alias_err else None
        return {"email": email, "outcome": outcome, "aliases": len(aliases), "alias_errors": alias_err}
    except Exception as e:
        with session() as s:
            acc = s.get(Account, account_id)
            acc.create_status, acc.create_error = "error", str(e)[:2000]
        raise


def _alias_status(email, status, err):
    with session() as s:
        a = s.scalars(select(Alias).where(Alias.email == email)).first()
        if a:
            a.create_status, a.create_error = status, err


def _on_create_fail(ctx, e):
    notify("critical", "account_create", f"Échec de création : {ctx.label}", str(e), push=True)


@handler("create_account", on_fail=_on_create_fail)
def create_account_job(ctx):
    r = create_account_impl(ctx, ctx.ref_id, resync_attrs=ctx.payload.get("resync_attrs", False))
    notify("success", "account_create", f"Compte {r['outcome']} : {r['email']}",
           f"{r['aliases']} alias" + (f", erreurs alias : {r['alias_errors']}" if r["alias_errors"] else ""))
    if ctx.payload.get("chain_sync"):
        from ..jobs import enqueue
        enqueue("initial_sync", "account", ctx.ref_id, f"Synchro initiale {r['email']}", priority=50)
    return r


@handler("reinject_password")
def reinject_password_job(ctx):
    with session() as s:
        acc = s.get(Account, ctx.ref_id)
        zid, tid, email = acc.zimbra_id, acc.target_id, acc.email
    if not tid:
        raise PermanentError("compte non créé sur la cible")
    fp = inject_password(zid, tid, email, ctx.log)
    with session() as s:
        s.get(Account, ctx.ref_id).pwd_injected_fp = fp
    notify("info", "password", f"Mot de passe re-synchronisé : {email}")
    return {"email": email}


def _on_dl_fail(ctx, e):
    notify("critical", "account_create", f"Échec de création de liste : {ctx.label}", str(e), push=True)


@handler("create_dl", on_fail=_on_dl_fail)
def create_dl_job(ctx):
    tgt = target_soap()
    with session() as s:
        dl = s.get(DList, ctx.ref_id)
        dl.create_status = "running"
        email, zid, dynamic, members = dl.email, dl.zimbra_id, dl.dynamic, list(dl.members or [])
        attrs = strip(dict(dl.attrs or {}), DL_STRIP)
        aliases = [a.email for a in s.scalars(select(Alias).where(Alias.target_name == email,
                                                                  Alias.removed.is_(False))).all()]
    try:
        try:
            r = tgt.call("GetDistributionListRequest", {"dl": {"by": "name", "_content": email}, "limit": 0})
            tdl = one(r.get("dl"))
            outcome = "existait déjà"
        except ZimbraFault as e:
            if e.code not in ("account.NO_SUCH_DISTRIBUTION_LIST", "account.NO_SUCH_GROUP"):
                raise
            payload = {"name": email, "dynamic": "1" if dynamic else "0"}
            resp = None
            if settings.tuning()["preserve_zimbra_ids"]:
                try:
                    resp = tgt.call("CreateDistributionListRequest", {**payload, "a": to_a({**attrs, "zimbraId": [zid]})})
                except ZimbraFault as e2:
                    if e2.code.endswith("_EXISTS"):
                        raise
            if resp is None:
                resp = tgt.call("CreateDistributionListRequest", {**payload, "a": to_a(attrs)})
            tdl = one(resp.get("dl"))
            outcome = "créée"
        tid = tdl["id"]
        current = {(m.get("_content") if isinstance(m, dict) else m).lower() for m in many(tdl.get("dlm"))}
        missing = [m for m in members if m.lower() not in current]
        if dynamic and attrs.get("memberURL"):
            missing = []  # appartenance calculée par la requête memberURL
        for i in range(0, len(missing), 100):
            tgt.call("AddDistributionListMemberRequest",
                     {"id": tid, "dlm": [{"_content": m} for m in missing[i:i + 100]]})
        for al in aliases:
            try:
                tgt.call("AddDistributionListAliasRequest", {"id": tid, "alias": al})
                _alias_status(al, "done", None)
            except ZimbraFault as e:
                _alias_status(al, "done" if e.code == "account.ACCOUNT_EXISTS" else "error", str(e))
        with session() as s:
            d = s.get(DList, ctx.ref_id)
            d.create_status, d.target_id, d.create_error = "done", tid, None
        ctx.log(f"liste {email} {outcome}, {len(missing)} membre(s) ajouté(s)")
        notify("success", "account_create", f"Liste {outcome} : {email}", f"{len(missing)} membre(s) ajouté(s)")
        return {"email": email, "outcome": outcome, "members_added": len(missing)}
    except Exception as e:
        with session() as s:
            d = s.get(DList, ctx.ref_id)
            d.create_status, d.create_error = "error", str(e)[:2000]
        raise


@handler("apply_status")
def apply_status_job(ctx):
    """Bascule : réapplique sur la CIBLE le statut du compte source (locked, closed…)."""
    with session() as s:
        acc = s.get(Account, ctx.ref_id)
        email, tid, status = acc.email, acc.target_id, acc.status or "active"
    if not tid:
        raise PermanentError("compte non créé sur la cible")
    target_soap().call("ModifyAccountRequest", {"id": tid, "a": [{"n": "zimbraAccountStatus", "_content": status}]})
    ctx.log(f"statut source réappliqué sur la cible : {status}")
    return {"email": email, "status": status}
