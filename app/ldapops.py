"""Accès LDAP Zimbra.

SourceLdap : connexion ldap3 en read_only=True (ldap3 refuse alors add/modify/delete),
             et seule la recherche est exposée. Utilisé pour lire userPassword ({SSHA}...).
TargetLdap : écriture (injection du hash, identités/signatures).
"""
import hashlib
import ssl

from ldap3 import LEVEL, MODIFY_REPLACE, SUBTREE, Connection, Server, Tls
from ldap3.utils.conv import escape_filter_chars

from . import settings
from .safety import PermanentError, audit, check_host


def fingerprint(h: bytes | None) -> str | None:
    return hashlib.sha256(h).hexdigest()[:16] if h else None


class _Ldap:
    side = "target"
    read_only = False

    def __init__(self):
        s = settings.site(self.side)
        url = s["ldap_url"]
        if not url or not s["ldap_password"]:
            raise PermanentError(f"LDAP {self.side} non configuré")
        check_host(url, "LDAP")
        tls = Tls(validate=ssl.CERT_REQUIRED if s["verify_tls"] else ssl.CERT_NONE)
        server = Server(url, use_ssl=url.startswith("ldaps://"), tls=tls, connect_timeout=15)
        self._conn = Connection(server, user=s["ldap_bind_dn"], password=s["ldap_password"],
                                read_only=self.read_only, receive_timeout=120,
                                raise_exceptions=True, auto_bind=False)
        self._starttls = s["ldap_starttls"] and not url.startswith("ldaps://")
        self.base = s["ldap_base"] or ""

    def __enter__(self):
        self._conn.open()
        if self._starttls:
            self._conn.start_tls()
        self._conn.bind()
        return self

    def __exit__(self, *exc):
        try:
            self._conn.unbind()
        except Exception:  # noqa: BLE001
            pass

    def search(self, filt: str, attrs: list[str], base: str | None = None, scope=SUBTREE):
        out = []
        for e in self._conn.extend.standard.paged_search(
                self.base if base is None else base, filt, search_scope=scope,
                attributes=attrs, paged_size=500, generator=True):
            if e.get("type") == "searchResEntry":
                out.append((e["dn"], e["raw_attributes"]))
        return out

    def dn_of(self, zimbra_id: str) -> str | None:
        r = self.search(f"(zimbraId={escape_filter_chars(zimbra_id)})", ["zimbraId"])
        return r[0][0] if r else None

    def password_hash(self, zimbra_id: str) -> bytes | None:
        r = self.search(f"(zimbraId={escape_filter_chars(zimbra_id)})", ["userPassword"])
        if not r:
            return None
        vals = r[0][1].get("userPassword") or []
        return vals[0] if vals else None


class SourceLdap(_Ldap):
    side = "source"
    read_only = True

    def search(self, filt, attrs, base=None, scope=SUBTREE):
        audit("LDAP", f"search filter={filt} attrs={attrs}")
        return super().search(filt, attrs, base, scope)

    def all_password_fingerprints(self) -> dict[str, str]:
        out = {}
        for _dn, raw in self.search("(objectClass=zimbraAccount)", ["zimbraId", "userPassword"]):
            zid = (raw.get("zimbraId") or [b""])[0].decode()
            pw = (raw.get("userPassword") or [None])[0]
            if zid:
                out[zid] = fingerprint(pw)
        return out

    def child_entries(self, dn: str):
        return self.search("(|(objectClass=zimbraIdentity)(objectClass=zimbraSignature))",
                           ["*"], base=dn, scope=LEVEL)


class TargetLdap(_Ldap):
    side = "target"
    read_only = False

    def set_password_hash(self, dn: str, h: bytes):
        self._conn.modify(dn, {"userPassword": [(MODIFY_REPLACE, [h])]})

    def add_child(self, parent_dn: str, src_dn: str, raw: dict) -> bool:
        rdn = src_dn.split(",", 1)[0]
        dn = f"{rdn},{parent_dn}"
        attrs = {k: v for k, v in raw.items() if k != "objectClass"}
        try:
            self._conn.add(dn, object_class=[x.decode() for x in raw.get("objectClass", [])], attributes=attrs)
            return True
        except Exception as e:  # noqa: BLE001
            if "entryAlreadyExists" in str(e) or "already exists" in str(e).lower():
                return False
            raise
