"""Phase 2 : recréation de la configuration (COS, domaines, paramètres) sur le SITE CIBLE uniquement.

Source : uniquement l'inventaire local (phase 1) + snapshot de config ; aucun appel source ici.
"""
import time

from sqlalchemy import select

from .. import settings
from ..clients import target_soap
from ..db import Cos, Domain, now, session
from ..jobs import handler
from ..notify import notify
from ..zimbra.attrs import COS_STRIP, DOMAIN_STRIP, attrs_of, diff_attrs, first, strip, to_a
from ..zimbra.soap import ZimbraFault, many
from .common import get_phase, set_phase

_cos_cache: dict = {"ts": 0, "map": {}}


def target_cos_by_name(force=False) -> dict[str, str]:
    if force or time.time() - _cos_cache["ts"] > 60:
        r = target_soap().call("GetAllCosRequest")
        _cos_cache["map"] = {c["name"]: c["id"] for c in many(r.get("cos"))}
        _cos_cache["ts"] = time.time()
    return _cos_cache["map"]


def cos_id_map(force=False) -> dict[str, str]:
    """id COS source -> id COS cible (par nom)."""
    tmap = target_cos_by_name(force)
    with session() as s:
        return {c.zimbra_id: tmap[c.name] for c in s.scalars(select(Cos)).all() if c.name in tmap}


def _create_with_id_fallback(tgt, req: str, payload: dict, attrs: dict, src_id: str):
    """Tente de préserver le zimbraId source ; repli sans zimbraId si la cible le refuse."""
    if settings.tuning()["preserve_zimbra_ids"] and src_id:
        try:
            return tgt.call(req, {**payload, "a": to_a({**attrs, "zimbraId": [src_id]})}), True
        except ZimbraFault as e:
            if e.code.endswith("_EXISTS"):
                raise
    return tgt.call(req, {**payload, "a": to_a(attrs)}), False


@handler("config_replicate")
def config_replicate_job(ctx):
    set_phase("config", "running", "Réplication de la configuration vers la cible…")
    t = settings.tuning()
    tgt = target_soap()
    report = {"cos": [], "domains": [], "config": [], "servers": [], "at": now().isoformat(sep=" ")}
    errors = 0
    try:
        # --- COS
        existing = target_cos_by_name(force=True)
        with session() as s:
            coses = [(c.id, c.name, c.zimbra_id, dict(c.attrs or {})) for c in
                     s.scalars(select(Cos).where(Cos.removed.is_(False))).all()]
        for cid, name, zid, attrs in coses:
            a = strip(attrs, COS_STRIP)
            try:
                if name in existing:
                    if t["align_existing_cos"]:
                        tgt.call("ModifyCosRequest", {"id": {"_content": existing[name]}, "a": to_a(a)})
                        st = "aligné (existait déjà)"
                    else:
                        st = "existait déjà"
                else:
                    _create_with_id_fallback(tgt, "CreateCosRequest", {"name": {"_content": name}}, a, zid)
                    st = "créé"
                report["cos"].append({"name": name, "status": st})
                _mark(Cos, cid, "done", None)
            except Exception as e:  # noqa: BLE001
                errors += 1
                report["cos"].append({"name": name, "status": "erreur", "error": str(e)})
                _mark(Cos, cid, "error", str(e))
        cmap = cos_id_map(force=True)

        # --- Domaines (locaux d'abord, puis domaines alias)
        r = tgt.call("GetAllDomainsRequest")
        tdomains = {d["name"]: d["id"] for d in many(r.get("domain"))}
        with session() as s:
            doms = [(d.id, d.name, d.zimbra_id, dict(d.attrs or {})) for d in
                    s.scalars(select(Domain).where(Domain.removed.is_(False))).all()]
        src_dom_name = {zid: name for _i, name, zid, _a in doms}
        doms.sort(key=lambda d: first(d[3], "zimbraDomainType", "local") == "alias")
        for did, name, zid, attrs in doms:
            a = strip(attrs, DOMAIN_STRIP)
            notes = []
            dcos = first(attrs, "zimbraDomainDefaultCOSId")
            if dcos:
                if dcos in cmap:
                    a["zimbraDomainDefaultCOSId"] = [cmap[dcos]]
                else:
                    notes.append("COS par défaut introuvable sur la cible")
            if first(attrs, "zimbraDomainType") == "alias":
                tname = src_dom_name.get(first(attrs, "zimbraDomainAliasTargetId", ""))
                if tname and tname in tdomains:
                    a["zimbraDomainAliasTargetId"] = [tdomains[tname]]
            if attrs.get("zimbraGalAccountId"):
                notes.append("compte GAL sync à recréer (zmgsautil createAccount)")
            try:
                if name in tdomains:
                    st = "existait déjà"
                else:
                    resp, _kept = _create_with_id_fallback(tgt, "CreateDomainRequest", {"name": name}, a, zid)
                    dom = (many(resp.get("domain")) or [{}])[0]
                    tdomains[name] = dom.get("id")
                    st = "créé"
                report["domains"].append({"name": name, "status": st, "notes": "; ".join(notes)})
                _mark(Domain, did, "done", None)
            except Exception as e:  # noqa: BLE001
                errors += 1
                report["domains"].append({"name": name, "status": "erreur", "error": str(e)})
                _mark(Domain, did, "error", str(e))

        # --- Configuration globale : diff complet, application de la liste blanche uniquement
        snap = get_phase("source_snapshot")["data"]
        src_cfg = snap.get("config") or {}
        tgt_cfg = attrs_of(tgt.call("GetAllConfigRequest"))
        wl = set(settings.lines(t["config_attr_whitelist"]))
        diff = diff_attrs(tgt_cfg, src_cfg)
        apply = {k: src_cfg.get(k, []) for k in diff if k in wl and src_cfg.get(k)}
        for k, v in diff.items():
            report["config"].append({"attr": k, "source": v["new"], "target": v["old"],
                                     "status": "appliqué" if k in apply else "différent (non appliqué)"})
        if apply:
            try:
                tgt.call("ModifyConfigRequest", {"a": to_a(apply)})
            except Exception as e:  # noqa: BLE001
                errors += 1
                report["config"].append({"attr": "*", "status": "erreur", "error": str(e)})

        # --- Serveurs : appliqué seulement si 1 serveur mailbox de chaque côté
        src_servers = snap.get("servers") or []
        tsrv = many(tgt.call("GetAllServersRequest", {"service": "mailbox"}).get("server"))
        swl = set(settings.lines(t["server_attr_whitelist"]))
        if len(src_servers) == 1 and len(tsrv) == 1:
            sa, ta = src_servers[0]["a"], attrs_of(tsrv[0])
            sd = diff_attrs(ta, sa)
            sapply = {k: sa[k] for k in sd if k in swl and sa.get(k)}
            for k, v in sd.items():
                report["servers"].append({"attr": k, "source": v["new"], "target": v["old"],
                                          "status": "appliqué" if k in sapply else "différent (non appliqué)"})
            if sapply:
                tgt.call("ModifyServerRequest", {"id": tsrv[0]["id"], "a": to_a(sapply)})
        else:
            report["servers"].append({"attr": "*", "status": f"{len(src_servers)} serveur(s) source / {len(tsrv)} "
                                                             "cible : application manuelle (diff non calculé)"})

        status = "error" if errors else "done"
        created = sum(1 for x in report["cos"] + report["domains"] if x["status"] == "créé")
        exist = sum(1 for x in report["cos"] + report["domains"] if "existait" in x["status"])
        msg = f"{created} créé(s), {exist} existant(s), {errors} erreur(s)"
        set_phase("config", status, msg, {"report": report}, merge=False)
        notify("success" if not errors else "warning", "config", "Réplication de la configuration terminée", msg)
        return {"created": created, "existing": exist, "errors": errors}
    except Exception as e:
        set_phase("config", "error", f"Erreur : {e}", {"report": report}, merge=False)
        raise


def _mark(model, oid, status, err):
    with session() as s:
        o = s.get(model, oid)
        o.cfg_status, o.cfg_error = status, err
