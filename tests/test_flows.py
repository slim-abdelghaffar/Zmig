"""Enchaînement découverte -> réplication config -> création compte -> surveillance,
contre des réponses SOAP/LDAP simulées. Vérifie aussi que la source n'a reçu que des lectures."""
import copy

import pytest
from sqlalchemy import select

from app import settings
from app.db import Account, Change, Cos, DList, Domain, Notification, session
from app.zimbra import soap
from app.zimbra.soap import ZimbraFault

A = lambda **kw: [{"n": k, "_content": v} for k, v in kw.items()]  # noqa: E731

SOURCE = {
    "GetAllDomainsRequest": {"domain": [{"name": "a.tld", "id": "d1", "a": A(zimbraDomainType="local", zimbraDomainDefaultCOSId="c1")}]},
    "GetAllCosRequest": {"cos": [{"name": "default", "id": "c0", "a": []},
                                 {"name": "premium", "id": "c1", "a": A(zimbraMailQuota="100")}]},
    "GetAllConfigRequest": {"a": A(zimbraMtaMaxMessageSize="20000000", zimbraSpamIsSpamAccount="spam.x@a.tld")},
    "GetQuotaUsageRequest": {"account": [{"name": "user1@a.tld", "id": "u1", "used": 1000, "limit": 0}]},
    "GetAllServersRequest": {"server": [{"name": "mx", "id": "s1", "a": A(zimbraFileUploadMaxSize="9")}]},
    "search": {
        "accounts": [{"name": "user1@a.tld", "id": "u1", "a": A(displayName="User 1", zimbraCOSId="c1", zimbraAccountStatus="active")},
                     {"name": "spam.x@a.tld", "id": "u2", "a": A(zimbraIsSystemAccount="TRUE")}],
        "resources": [{"name": "room1@a.tld", "id": "r1", "a": A(zimbraCalResType="Location", displayName="Salle 1")}],
        "distributionlists,dynamicgroups": [{"name": "team@a.tld", "id": "g1", "a": A(zimbraMailForwardingAddress="user1@a.tld")}],
        "aliases": [{"name": "u.one@a.tld", "id": "al1", "targetName": "user1@a.tld", "type": "account", "a": []}],
    },
}


@pytest.fixture
def zimbra(monkeypatch):
    calls = {"source": [], "target": []}
    src = copy.deepcopy(SOURCE)
    target_accounts = {}

    def fake_raw(self, path, body, req):
        name = next(iter(body["Body"]))
        payload = body["Body"][name]
        calls[self.side].append(name)
        resp = name[:-7] + "Response"
        if name == "AuthRequest":
            return {resp: {"authToken": [{"_content": "tok"}]}}
        if self.side == "source":
            if name == "SearchDirectoryRequest":
                key = {"account": "accounts", "calresource": "resources", "dl": "distributionlists,dynamicgroups",
                       "alias": "aliases"}
                items = src["search"][payload["types"]]
                k = next(k for k, v in key.items() if v == payload["types"])
                return {resp: {k: items, "more": False}}
            return {resp: src[name]}
        # cible
        if name == "GetAllCosRequest":
            return {resp: {"cos": [{"name": "default", "id": "tc0"}]}}
        if name == "GetAllDomainsRequest":
            return {resp: {"domain": []}}
        if name == "CreateCosRequest":
            return {resp: {"cos": [{"id": "tc1", "name": payload["name"]["_content"]}]}}
        if name == "CreateDomainRequest":
            return {resp: {"domain": [{"id": "td1", "name": payload["name"]}]}}
        if name == "GetAllConfigRequest":
            return {resp: {"a": A(zimbraMtaMaxMessageSize="10240000")}}
        if name == "GetAllServersRequest":
            return {resp: {"server": [{"name": "newmx", "id": "ts1", "a": A(zimbraFileUploadMaxSize="1")}]}}
        if name == "GetAccountRequest":
            n = payload["account"]["_content"]
            if n not in target_accounts:
                raise ZimbraFault("account.NO_SUCH_ACCOUNT", n)
            return {resp: {"account": [target_accounts[n]]}}
        if name in ("CreateAccountRequest", "CreateCalendarResourceRequest"):
            zid = next((x["_content"] for x in payload["a"] if x["n"] == "zimbraId"), "new")
            target_accounts[payload["name"]] = {"id": zid, "name": payload["name"]}
            key = "calresource" if "Calendar" in name else "account"
            return {resp: {key: [target_accounts[payload["name"]]]}}
        return {resp: {}}

    monkeypatch.setattr(soap.SoapClient, "_raw", fake_raw)

    hashes = {"u1": b"{SSHA}source-hash-u1", "r1": b"{SSHA}room"}
    tgt_hashes = {}

    class FakeSrcLdap:
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def password_hash(self, zid): return hashes.get(zid)
        def dn_of(self, zid): return f"uid={zid},ou=people,dc=a,dc=tld"
        def child_entries(self, dn): return []
        def all_password_fingerprints(self):
            from app.ldapops import fingerprint
            return {k: fingerprint(v) for k, v in hashes.items()}

    class FakeTgtLdap(FakeSrcLdap):
        def password_hash(self, zid): return tgt_hashes.get(zid)
        def set_password_hash(self, dn, h): tgt_hashes[dn.split(",")[0][4:]] = h
        def add_child(self, *a): return False

    from app import ldapops
    monkeypatch.setattr(ldapops, "SourceLdap", FakeSrcLdap)
    monkeypatch.setattr(ldapops, "TargetLdap", FakeTgtLdap)
    settings.save({"source": {"host": "10.0.0.1", "admin_user": "admin@a.tld", "admin_password": "p", "ldap_password": "x"},
                   "target": {"host": "10.0.0.2", "admin_user": "admin@a.tld", "admin_password": "p", "ldap_password": "x"},
                   "tuning": {"storage_dir": settings.tuning()["storage_dir"]}})
    return {"calls": calls, "src": src, "hashes": hashes, "tgt_hashes": tgt_hashes}


class Ctx:
    def __init__(self, ref_id=None, payload=None):
        self.ref_id, self.payload, self.job_id, self.label = ref_id, payload or {}, 0, "test"
        self.lines = []

    def log(self, m):
        self.lines.append(m)


def test_full_flow(zimbra):
    from app.phases import accounts, config_replication, discovery
    from app.safety import SOURCE_SOAP_ALLOWED

    sm = discovery.discovery_job(Ctx())
    assert sm["domains"] == 1 and sm["users"] == 1 and sm["system"] == 1 and sm["resources"] == 1
    assert sm["groups"] == 1 and sm["aliases"] == 1 and sm["size_bytes"] == 1000
    with session() as s:
        u1 = s.scalars(select(Account).where(Account.email == "user1@a.tld")).one()
        assert u1.kind == "user" and u1.cos_name == "premium" and u1.pwd_fp
        assert s.scalars(select(DList)).one().members == ["user1@a.tld"]
        uid = u1.id

    r = config_replication.config_replicate_job(Ctx())
    assert r["errors"] == 0 and r["created"] == 2  # COS premium + domaine
    assert "ModifyConfigRequest" in zimbra["calls"]["target"]  # zimbraMtaMaxMessageSize (liste blanche)
    with session() as s:
        assert all(d.cfg_status == "done" for d in s.scalars(select(Domain)).all())
        assert all(c.cfg_status == "done" for c in s.scalars(select(Cos)).all())

    res = accounts.create_account_impl(Ctx(), uid)
    assert res["outcome"] == "créé" and res["aliases"] == 1 and not res["alias_errors"]
    assert zimbra["tgt_hashes"]["u1"] == zimbra["hashes"]["u1"]  # même hash => même mot de passe
    assert "FlushCacheRequest" in zimbra["calls"]["target"]
    with session() as s:
        u1 = s.get(Account, uid)
        assert u1.create_status == "done" and u1.target_id == "u1" and u1.pwd_injected_fp == u1.pwd_fp

    # Surveillance : nouveau compte + domaine modifié + mot de passe changé sur la source
    zimbra["src"]["search"]["accounts"].append({"name": "new@a.tld", "id": "u9", "a": A(displayName="Nouveau")})
    zimbra["src"]["GetAllDomainsRequest"]["domain"][0]["a"].append({"n": "zimbraMailDomainQuota", "_content": "5"})
    zimbra["hashes"]["u1"] = b"{SSHA}changed"
    discovery.run_surveillance()
    with session() as s:
        ch = {(c.kind, c.obj_name) for c in s.scalars(select(Change)).all()}
        assert ("created", "new@a.tld") in ch and ("modified", "a.tld") in ch and ("password", "user1@a.tld") in ch
        assert s.scalars(select(Account).where(Account.email == "new@a.tld")).one().is_new
        assert s.scalars(select(Notification).where(Notification.category == "source_change")).first()

    # La source n'a reçu QUE des requêtes de la liste blanche de lecture
    assert zimbra["calls"]["source"]
    for name in zimbra["calls"]["source"]:
        assert (name, "urn:zimbraAdmin") in SOURCE_SOAP_ALLOWED, name
