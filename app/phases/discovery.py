"""Phase 1 (découverte) et phase 8 (surveillance) : lecture seule sur la source.

fetch_inventory() n'utilise que des requêtes de lecture (liste blanche safety.py) ;
apply_inventory() met à jour l'inventaire local et calcule les différences.
"""
import logging
import threading

from sqlalchemy import select

from .. import ldapops, settings
from ..clients import source_soap
from ..db import Account, Alias, Change, Cos, DList, Domain, now, session
from ..jobs import enqueue, handler
from ..notify import notify
from ..zimbra.attrs import attrs_of, diff_attrs, first, without_volatile
from ..zimbra.soap import ZimbraFault, many
from .common import get_phase, human_bytes, set_phase

log = logging.getLogger("zmig.discovery")
_scan_lock = threading.Lock()


PAGE = 500


def _search_all(src, types: str) -> list[dict]:
    # Ne PAS se fier à « more » : Zimbra renvoie more=false et searchTotal=500 sur une page pleine alors
    # qu'il reste des comptes (constaté le 20/12/2026 : 559 comptes, 500 vus). On continue tant que la
    # page est pleine ; on s'arrête sur une page incomplète ou vide.
    out, off = [], 0
    keys = ("account", "calresource", "dl", "alias", "domain", "cos")
    while True:
        r = src.call("SearchDirectoryRequest", {"query": "", "types": types, "limit": PAGE, "offset": off,
                                                 "applyCos": "0", "applyConfig": "0", "sortBy": "name"})
        batch = []
        for k in keys:
            batch += many(r.get(k))
        out += batch
        if not batch or (len(batch) < PAGE and not r.get("more")):
            return out
        off += len(batch)


def fetch_inventory(light: bool = False) -> dict:
    src = source_soap()
    inv: dict = {}
    inv["domains"] = [{"id": d["id"], "name": d["name"], "a": attrs_of(d)}
                      for d in many(src.call("GetAllDomainsRequest").get("domain"))]
    inv["cos"] = [{"id": c["id"], "name": c["name"], "a": attrs_of(c)}
                  for c in many(src.call("GetAllCosRequest").get("cos"))]
    inv["config"] = attrs_of(src.call("GetAllConfigRequest"))
    inv["accounts"] = [{"id": a["id"], "name": a["name"], "a": attrs_of(a)} for a in _search_all(src, "accounts")]
    inv["resources"] = [{"id": a["id"], "name": a["name"], "a": attrs_of(a)} for a in _search_all(src, "resources")]
    try:
        dls = _search_all(src, "distributionlists,dynamicgroups")
    except ZimbraFault:
        dls = _search_all(src, "distributionlists")  # versions sans groupes dynamiques
    inv["dls"] = []
    for d in dls:
        a = attrs_of(d)
        dynamic = str(d.get("dynamic", "")).lower() in ("1", "true")
        members = a.get("zimbraMailForwardingAddress", [])
        if dynamic and light:
            members = None  # non relu en scan léger : on conserve les membres connus
        elif dynamic:
            r = src.call("GetDistributionListRequest", {"dl": {"by": "id", "_content": d["id"]}, "limit": 0})
            dl = (many(r.get("dl")) or [{}])[0]
            members = [m.get("_content", m) if isinstance(m, dict) else m for m in many(dl.get("dlm"))]
        inv["dls"].append({"id": d["id"], "name": d["name"], "a": a, "dynamic": dynamic, "members": members})
    inv["aliases"] = []
    for al in _search_all(src, "aliases"):
        a = attrs_of(al)
        inv["aliases"].append({"id": al["id"], "name": al["name"], "a": a,
                               "targetName": al.get("targetName"), "type": al.get("type"),
                               "targetId": first(a, "zimbraAliasTargetId")})
    inv["quota"] = {}
    if not light:
        r = src.call("GetQuotaUsageRequest", {"allServers": "1", "limit": 0, "offset": 0,
                                              "sortBy": "totalUsed", "sortAscending": "0"})
        for q in many(r.get("account")):
            inv["quota"][q["id"]] = (int(q.get("used", 0)), int(q.get("limit", 0)))
        inv["servers"] = [{"id": s["id"], "name": s["name"], "a": attrs_of(s)}
                          for s in many(src.call("GetAllServersRequest", {"service": "mailbox"}).get("server"))]
    return inv


def _system_names(config: dict) -> set[str]:
    names = set()
    for k in ("zimbraSpamIsSpamAccount", "zimbraSpamIsNotSpamAccount", "zimbraAmavisQuarantineAccount",
              "zimbraNotebookAccount"):
        names.update(x.lower() for x in config.get(k, []))
    return names


def _kind(email: str, a: dict, resource: bool, sysnames: set[str], galsync_ids: set[str], zid: str) -> str:
    if resource:
        return "resource"
    if zid in galsync_ids or email.lower().startswith("galsync"):
        return "galsync"
    if (first(a, "zimbraIsSystemAccount") == "TRUE" or first(a, "zimbraIsSystemResource") == "TRUE"
            or email.lower() in sysnames):
        return "system"
    return "user"


def apply_inventory(inv: dict, record: bool) -> list[dict]:
    """Met à jour l'inventaire local ; retourne les changements (si record)."""
    vol = settings.lines(settings.tuning()["volatile_attrs"])
    changes: list[dict] = []
    ts = now()

    def track(kind, obj_type, name, details=None):
        if record:
            changes.append({"kind": kind, "obj_type": obj_type, "obj_name": name, "details": details or {}})

    def sync(s, model, items, obj_type, name_field, extra):
        rows = {r.zimbra_id: r for r in s.scalars(select(model)).all()}
        by_name = {getattr(r, name_field): r for r in rows.values()}
        seen = set()
        for it in items:
            seen.add(it["id"])
            fields = extra(it)
            row = rows.get(it["id"])
            if row is None and it["name"] in by_name:  # même nom, nouvel id (recréé sur la source)
                row = by_name[it["name"]]
                track("modified", obj_type, it["name"], {"zimbraId": {"old": row.zimbra_id, "new": it["id"]}})
                row.zimbra_id = it["id"]
            if row is None:
                row = model(zimbra_id=it["id"], first_seen=ts, **{name_field: it["name"]})
                s.add(row)
                track("created", obj_type, it["name"])
                if obj_type == "account" and record:
                    fields["is_new"] = True
            else:
                if row.removed:
                    track("restored", obj_type, it["name"])
                elif getattr(row, name_field) != it["name"]:
                    track("modified", obj_type, it["name"], {"name": {"old": getattr(row, name_field), "new": it["name"]}})
                d = diff_attrs(without_volatile(row.attrs or {}, vol), without_volatile(it["a"], vol))
                if d:
                    track("modified", obj_type, it["name"], d)
            setattr(row, name_field, it["name"])
            row.attrs = it["a"]
            row.removed = False
            row.last_seen = ts
            for k, v in fields.items():
                setattr(row, k, v)
        for zid, row in rows.items():
            if zid not in seen and not row.removed:
                row.removed = True
                track("deleted", obj_type, getattr(row, name_field))
        s.flush()

    with session() as s:
        cos_names = {c["id"]: c["name"] for c in inv["cos"]}
        galsync_ids = {x for d in inv["domains"] for x in d["a"].get("zimbraGalAccountId", [])}
        sysnames = _system_names(inv.get("config", {}))
        quota = inv.get("quota") or {}

        sync(s, Domain, inv["domains"], "domain", "name", lambda it: {})
        sync(s, Cos, inv["cos"], "cos", "name", lambda it: {})

        def acc_fields(it, resource=False):
            a = it["a"]
            f = {"domain": it["name"].split("@")[-1].lower(),
                 "kind": _kind(it["name"], a, resource, sysnames, galsync_ids, it["id"]),
                 "cos_name": cos_names.get(first(a, "zimbraCOSId", "")) or None,
                 "status": first(a, "zimbraAccountStatus")}
            if it["id"] in quota:
                f["size_bytes"], f["quota_bytes"] = quota[it["id"]]
            return f

        res_ids = {r["id"] for r in inv["resources"]}
        accounts = [a for a in inv["accounts"] if a["id"] not in res_ids]
        both = [dict(a, _res=False) for a in accounts] + [dict(r, _res=True) for r in inv["resources"]]
        sync(s, Account, both, "account", "email", lambda it: acc_fields(it, it["_res"]))
        sync(s, DList, inv["dls"], "dl", "email",
             lambda it: {"dynamic": it["dynamic"]} | ({} if it["members"] is None
                                                     else {"members": sorted(it["members"])}))
        id2name = {a["id"]: a["name"] for a in both} | {d["id"]: d["name"] for d in inv["dls"]}
        for al in inv["aliases"]:
            al["targetName"] = al.get("targetName") or id2name.get(al.get("targetId"))
        sync(s, Alias, inv["aliases"], "alias", "email",
             lambda it: {"target_name": it.get("targetName"), "target_type": it.get("type")})
    return changes


def scan_passwords(record: bool) -> list[dict]:
    """Empreintes des hash userPassword (lecture LDAP source) ; détecte les changements de mot de passe."""
    changes = []
    with ldapops.SourceLdap() as sl:
        fps = sl.all_password_fingerprints()
    auto = settings.tuning()["auto_reinject_password"]
    with session() as s:
        for acc in s.scalars(select(Account).where(Account.removed.is_(False))).all():
            fp = fps.get(acc.zimbra_id)
            if fp and acc.pwd_fp and fp != acc.pwd_fp and record:
                changes.append({"kind": "password", "obj_type": "account", "obj_name": acc.email,
                                "details": {"info": "mot de passe modifié sur la source"}})
                if auto and acc.create_status == "done":
                    enqueue("reinject_password", "account", acc.id, f"Ré-injection mdp {acc.email}", priority=15)
            if fp:
                acc.pwd_fp = fp
    return changes


def summary() -> dict:
    with session() as s:
        accs = s.scalars(select(Account).where(Account.removed.is_(False))).all()
        doms = s.scalars(select(Domain).where(Domain.removed.is_(False))).all()
        return {
            "domains": len(doms),
            "cos": len(s.scalars(select(Cos).where(Cos.removed.is_(False))).all()),
            "accounts": len([a for a in accs if a.kind != "resource"]),
            "users": len([a for a in accs if a.kind == "user"]),
            "system": len([a for a in accs if a.kind in ("system", "galsync")]),
            "resources": len([a for a in accs if a.kind == "resource"]),
            "groups": len(s.scalars(select(DList).where(DList.removed.is_(False))).all()),
            "aliases": len(s.scalars(select(Alias).where(Alias.removed.is_(False))).all()),
            "size_bytes": sum(a.size_bytes or 0 for a in accs),
        }


def _record_changes(changes: list[dict], source: str):
    if not changes:
        return
    with session() as s:
        for c in changes:
            s.add(Change(ts=now(), **c))
    lines = []
    for c in changes[:25]:
        extra = ""
        if c["kind"] == "modified" and c["details"]:
            extra = " (" + ", ".join(list(c["details"])[:5]) + ")"
        lines.append(f"- {c['kind']} {c['obj_type']} {c['obj_name']}{extra}")
    if len(changes) > 25:
        lines.append(f"... et {len(changes) - 25} autre(s)")
    new_acc = [c["obj_name"] for c in changes if c["kind"] == "created" and c["obj_type"] == "account"]
    msg = "\n".join(lines)
    if new_acc:
        msg += "\n\nNouveaux comptes à inclure avant la bascule : " + ", ".join(new_acc[:20])
    notify("critical", "source_change",
           f"{len(changes)} modification(s) détectée(s) sur le site source ({source})", msg, push=True)


@handler("discovery")
def discovery_job(ctx):
    set_phase("discovery", "running", "Découverte en cours (lecture seule)…")
    try:
        with _scan_lock:
            with session() as s:
                had = s.scalars(select(Domain.id).limit(1)).first() is not None
            inv = fetch_inventory(light=False)
            changes = apply_inventory(inv, record=had)
            pwd_msg = ""
            try:
                changes += scan_passwords(record=had)
            except Exception as e:  # noqa: BLE001
                pwd_msg = f" — LDAP source : {e}"
            set_phase("source_snapshot", "done", "", {"config": inv.get("config", {}),
                                                         "servers": inv.get("servers", [])}, merge=False)
        _record_changes(changes, "re-découverte")
        sm = summary()
        msg = (f"{sm['domains']} domaines, {sm['accounts']} comptes (dont {sm['system']} système), "
               f"{sm['resources']} resources, {sm['groups']} groupes, {sm['aliases']} alias, "
               f"{human_bytes(sm['size_bytes'])}{pwd_msg}")
        set_phase("discovery", "done", msg, {"summary": sm, "at": now().isoformat(sep=" ")})
        notify("success", "discovery", "Découverte terminée", msg)
        return sm
    except Exception as e:
        set_phase("discovery", "error", f"Erreur : {e}")
        raise


def run_surveillance():
    """Scan périodique de la source : compare à l'inventaire de référence, puis le met à jour."""
    if get_phase("discovery")["status"] != "done":
        return
    if not _scan_lock.acquire(blocking=False):
        return
    try:
        inv = fetch_inventory(light=True)
        changes = apply_inventory(inv, record=True)
        snap = get_phase("source_snapshot")["data"]
        old_cfg = snap.get("config") or {}
        vol = settings.lines(settings.tuning()["volatile_attrs"])
        d = diff_attrs(without_volatile(old_cfg, vol), without_volatile(inv["config"], vol)) if old_cfg else {}
        if d:
            changes.append({"kind": "modified", "obj_type": "config", "obj_name": "globalconfig", "details": d})
        set_phase("source_snapshot", data={"config": inv["config"]})
        warn = ""
        try:
            changes += scan_passwords(record=True)
        except Exception as e:  # noqa: BLE001
            warn = f" (LDAP non lu : {e})"
        _record_changes(changes, "surveillance")
        set_phase("surveillance", "running",
                  f"Dernier scan {now():%H:%M:%S} : {len(changes)} modification(s){warn}",
                  {"last_scan": now().isoformat(sep=" "), "last_changes": len(changes)})
    except Exception as e:
        set_phase("surveillance", "error", f"Scan en échec : {e}")
        raise
    finally:
        _scan_lock.release()
