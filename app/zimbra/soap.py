"""Client SOAP (JSON) / REST pour l'API d'administration Zimbra.

SourceSoap : chaque requête est contrôlée par safety.check_source_soap (liste blanche lecture).
             Seul REST autorisé : GET /home/<compte>/?fmt=tgz (export, téléchargé sur la cible).
TargetSoap : écriture autorisée (création de domaines, COS, comptes, import TGZ...).
"""
import os
import threading
import time
from urllib.parse import quote

import httpx

from ..safety import PermanentError, check_host, check_source_rest, check_source_soap
from ..throttle import source_meter

TOKEN_TTL = 6 * 3600


class ZimbraFault(Exception):
    def __init__(self, code: str, reason: str, req: str = ""):
        super().__init__(f"{req + ': ' if req else ''}{code} {reason}".strip())
        self.code = code
        self.reason = reason


def one(x):
    if isinstance(x, list):
        return x[0] if x else None
    return x


def many(x) -> list:
    if x is None:
        return []
    return x if isinstance(x, list) else [x]


class SoapClient:
    side = "target"

    def __init__(self, host, port, user, password, verify=False, timeout=180, mail_port=443):
        if not host:
            raise PermanentError(f"Site {self.side} non configuré (hôte vide)")
        if not user or not password:
            raise PermanentError(f"Site {self.side} : identifiants admin manquants")
        check_host(host, "SOAP")
        self.host = host
        self.base = f"https://{host}:{int(port)}"
        self.mail_base = f"https://{host}:{int(mail_port)}"  # Zimbra refuse les requêtes urn:zimbraMail sur 7071
        self.user = user
        self._password = password
        self.http = httpx.Client(verify=verify, timeout=httpx.Timeout(timeout, connect=15.0))
        self._token = None
        self._token_ts = 0.0
        self._lock = threading.Lock()

    # -- garde-fou (surchargé côté source)
    def _guard(self, name: str, ns: str):
        return None

    def _raw(self, path: str, body: dict, req: str) -> dict:
        r = self.http.post(path if path.startswith("https://") else self.base + path, json=body)
        try:
            data = r.json()
        except ValueError:
            raise RuntimeError(f"{req}: réponse non JSON (HTTP {r.status_code}) : {r.text[:300]}") from None
        b = data.get("Body", {})
        if "Fault" in b:
            f = b["Fault"]
            code = ((f.get("Detail") or {}).get("Error") or {}).get("Code") or "unknown"
            reason = (f.get("Reason") or {}).get("Text", "")
            raise ZimbraFault(code, reason, req)
        return b

    def token(self, force: bool = False) -> str:
        with self._lock:
            if force or not self._token or time.time() - self._token_ts > TOKEN_TTL:
                self._guard("AuthRequest", "urn:zimbraAdmin")
                b = self._raw("/service/admin/soap", {
                    "Header": {"context": {"_jsns": "urn:zimbra"}},
                    "Body": {"AuthRequest": {"_jsns": "urn:zimbraAdmin", "name": self.user,
                                             "password": self._password}}}, "AuthRequest")
                tok = one(b["AuthResponse"]["authToken"])
                self._token = tok["_content"] if isinstance(tok, dict) else tok
                self._token_ts = time.time()
            return self._token

    def call(self, name: str, payload: dict | None = None, ns: str = "urn:zimbraAdmin",
             account: str | None = None) -> dict:
        self._guard(name, ns)
        path = "/service/admin/soap" if ns == "urn:zimbraAdmin" else self.mail_base + "/service/soap"
        for attempt in (1, 2):
            ctx = {"_jsns": "urn:zimbra", "authToken": {"_content": self.token(force=attempt == 2)}}
            if account:
                ctx["account"] = {"by": "name", "_content": account}
            body = {"Header": {"context": ctx}, "Body": {name: {"_jsns": ns, **(payload or {})}}}
            try:
                b = self._raw(path, body, name)
            except ZimbraFault as e:
                if attempt == 1 and e.code in ("service.AUTH_EXPIRED", "service.AUTH_REQUIRED"):
                    continue
                raise
            return b.get(name[:-len("Request")] + "Response", {})
        return {}

    def _cookie(self) -> dict:
        return {"Cookie": f"ZM_ADMIN_AUTH_TOKEN={self.token()}"}

    def close(self):
        try:
            self.http.close()
        except Exception:  # noqa: BLE001
            pass


class SourceSoap(SoapClient):
    side = "source"

    def _guard(self, name, ns):
        check_source_soap(name, ns)

    def call(self, name, payload=None, ns="urn:zimbraAdmin", account=None):
        self._guard(name, ns)  # contrôle AVANT toute connexion
        return super().call(name, payload, ns, account)

    def rest_export(self, email: str, params: dict, dest_path: str) -> int:
        """GET (lecture) de l'export du compte, écrit UNIQUEMENT sur le disque de la cible."""
        path = f"/home/{quote(email)}/"
        check_source_rest("GET", path, params)
        tmp = dest_path + ".part"
        size = 0
        with self.http.stream("GET", self.base + path, params=params, headers=self._cookie(),
                              timeout=httpx.Timeout(900, connect=15)) as r:
            if r.status_code == 204:
                return 0
            if r.status_code >= 400:
                raise RuntimeError(f"Export REST source HTTP {r.status_code} : {r.read()[:300]!r}")
            with open(tmp, "wb") as f:
                for chunk in r.iter_bytes(1 << 20):
                    f.write(chunk)
                    source_meter.add(len(chunk))
                    size += len(chunk)
        os.replace(tmp, dest_path)
        return size


class TargetSoap(SoapClient):
    side = "target"

    def rest_import(self, email: str, file_path: str, resolve: str):
        size = os.path.getsize(file_path)

        def gen():
            with open(file_path, "rb") as f:
                while chunk := f.read(1 << 20):
                    yield chunk

        headers = {**self._cookie(), "Content-Type": "application/octet-stream",
                   "Content-Length": str(size)}
        r = self.http.post(self.base + f"/home/{quote(email)}/",
                           params={"fmt": "tgz", "resolve": resolve},
                           content=gen(), headers=headers, timeout=httpx.Timeout(7200, connect=15))
        if r.status_code >= 400:
            raise RuntimeError(f"Import REST cible HTTP {r.status_code} : {r.text[:300]}")

    def user_login(self, email: str, password: str, mail_port: int) -> bool:
        """Test de connexion utilisateur (webmail) sur la CIBLE uniquement."""
        url = f"https://{self.host}:{int(mail_port)}/service/soap"
        body = {"Header": {"context": {"_jsns": "urn:zimbra"}},
                "Body": {"AuthRequest": {"_jsns": "urn:zimbraAccount",
                                         "account": {"by": "name", "_content": email},
                                         "password": password}}}
        r = self.http.post(url, json=body)
        data = r.json()
        return "AuthResponse" in data.get("Body", {})
