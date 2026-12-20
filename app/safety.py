"""Garde-fous LECTURE SEULE vers le site source.

Toute interaction avec la source passe par un point de contrôle de ce module :
  * SOAP   : liste blanche stricte de requêtes de lecture (check_source_soap)
  * REST   : GET uniquement, sur /home/<compte>/ (check_source_rest)
  * LDAP   : connexion ldap3 read_only=True, seule la recherche est exposée (ldapops.SourceLdap)
  * IMAP   : imapsync ne parle JAMAIS directement à la source ; il passe par le proxy
             local imapproxy.py (SELECT->EXAMINE, commandes d'écriture refusées),
             et ses arguments sont validés (validate_imapsync_cmd)
Toute tentative hors liste blanche lève ReadOnlyViolation (non rejouable) et est journalisée.
"""
import logging
import os
from logging.handlers import RotatingFileHandler
import re

from .db import ZMIG_HOME


class PermanentError(Exception):
    """Erreur qui ne doit pas être rejouée automatiquement."""


class ReadOnlyViolation(PermanentError):
    """Tentative d'action non strictement en lecture sur le site source : bloquée."""


_audit = logging.getLogger("zmig.source_audit")
_audit.setLevel(logging.INFO)
_audit.propagate = False
os.makedirs(os.path.join(ZMIG_HOME, "logs"), exist_ok=True)
# La détection lit chaque boîte toutes les minutes : rotation pour borner la taille (20 x 50 Mo).
_h = RotatingFileHandler(os.path.join(ZMIG_HOME, "logs", "source_audit.log"),
                         maxBytes=50 * 1024 * 1024, backupCount=20)
_h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
_audit.addHandler(_h)


def audit(channel: str, detail: str, blocked: bool = False):
    if blocked:
        _audit.warning("BLOCKED %s %s", channel, detail)
    else:
        _audit.info("%s %s", channel, detail)


# --- Hôtes interdits -----------------------------------------------------------
# Aucune connexion, sur aucun canal (SOAP, REST, LDAP, IMAP, ping, ports), vers ces hôtes.
# 10.10.10.10 = production réelle : interdite. Liste non modifiable depuis le dashboard ;
# on peut seulement en AJOUTER via la variable d'environnement ZMIG_FORBIDDEN_HOSTS (a,b,c).
FORBIDDEN_HOSTS = {"10.10.10.10"} | {
    h.strip() for h in os.environ.get("ZMIG_FORBIDDEN_HOSTS", "").split(",") if h.strip()}


def check_host(host: str, channel: str = "NET"):
    """Refuse un hôte interdit, y compris un nom qui se résout vers une IP interdite."""
    import socket
    from urllib.parse import urlparse
    if not host:
        return
    if "://" in host:
        host = urlparse(host).hostname or ""
    candidates = {host.strip("[]")}
    try:
        for info in socket.getaddrinfo(host, None):
            candidates.add(info[4][0])
    except OSError:
        pass
    hit = candidates & FORBIDDEN_HOSTS
    if hit:
        audit(channel, f"connexion vers hôte interdit {host} ({', '.join(sorted(hit))})", blocked=True)
        raise ReadOnlyViolation(f"Hôte interdit : {host} ({', '.join(sorted(hit))}) — aucune connexion autorisée")


# --- SOAP -------------------------------------------------------------------
SOURCE_SOAP_ALLOWED = {
    # (nom de requête, namespace)
    ("AuthRequest", "urn:zimbraAdmin"),  # authentification admin uniquement
    ("GetAllDomainsRequest", "urn:zimbraAdmin"),
    ("GetDomainRequest", "urn:zimbraAdmin"),
    ("GetAllCosRequest", "urn:zimbraAdmin"),
    ("GetCosRequest", "urn:zimbraAdmin"),
    ("GetAllAccountsRequest", "urn:zimbraAdmin"),
    ("GetAccountRequest", "urn:zimbraAdmin"),
    ("SearchDirectoryRequest", "urn:zimbraAdmin"),
    ("CountAccountRequest", "urn:zimbraAdmin"),
    ("GetAllCalendarResourcesRequest", "urn:zimbraAdmin"),
    ("GetCalendarResourceRequest", "urn:zimbraAdmin"),
    ("GetAllDistributionListsRequest", "urn:zimbraAdmin"),
    ("GetDistributionListRequest", "urn:zimbraAdmin"),
    ("GetQuotaUsageRequest", "urn:zimbraAdmin"),
    ("GetMailboxRequest", "urn:zimbraAdmin"),
    ("GetAllServersRequest", "urn:zimbraAdmin"),
    ("GetServerRequest", "urn:zimbraAdmin"),
    ("GetAllConfigRequest", "urn:zimbraAdmin"),
    ("GetServiceStatusRequest", "urn:zimbraAdmin"),
    ("GetVersionInfoRequest", "urn:zimbraAdmin"),
    ("GetFolderRequest", "urn:zimbraMail"),  # compteurs de dossiers (lecture)
}
_READ_NAME = re.compile(r"^(Get|Search|Count)[A-Za-z]+Request$|^AuthRequest$")


def check_source_soap(name: str, ns: str):
    """Double contrôle : liste blanche explicite + forme du nom (Get*/Search*/Count*)."""
    if (name, ns) not in SOURCE_SOAP_ALLOWED or not _READ_NAME.match(name):
        audit("SOAP", f"{ns} {name}", blocked=True)
        raise ReadOnlyViolation(f"Requête SOAP '{name}' interdite vers le site source (lecture seule)")
    if name != "AuthRequest":
        audit("SOAP", f"{ns} {name}")


# --- REST -------------------------------------------------------------------
_REST_PATH = re.compile(r"^/home/[^/]+/$")
_REST_FMT = {"tgz", "json", "ics", "vcf", "csv"}
_REST_PARAMS = {"fmt", "types", "query", "meta"}


def check_source_rest(method: str, path: str, params: dict):
    ok = (method == "GET" and _REST_PATH.match(path) and params.get("fmt") in _REST_FMT
          and set(params) <= _REST_PARAMS)
    if not ok:
        audit("REST", f"{method} {path} {params}", blocked=True)
        raise ReadOnlyViolation(f"Appel REST {method} {path} interdit vers le site source")
    audit("REST", f"{method} {path} {params}")


# --- imapsync ----------------------------------------------------------------
# Options agissant sur host1 (= source) : seules celles-ci sont admises.
IMAPSYNC_HOST1_ALLOWED = {"--host1", "--port1", "--user1", "--authuser1", "--passfile1",
                          "--nossl1", "--notls1", "--timeout1", "--sep1", "--prefix1"}
# Jamais, même via les arguments supplémentaires saisis dans le dashboard.
IMAPSYNC_FORBIDDEN = {"--delete1", "--expunge1", "--delete1emptyfolders", "--uidexpunge1",
                      "--proxyauth1", "--ssl1", "--tls1", "--password1", "--nodry1",
                      "--move", "--justlogin", "--debugimap1"}
# Options host1 que l'utilisateur ne peut pas fournir lui-même (gérées par l'outil).
_USER_HOST1_FORBIDDEN = {"--host1", "--port1", "--user1", "--authuser1", "--passfile1", "--nossl1", "--notls1"}


def _opt_names(args):
    for a in args:
        if a.startswith("--"):
            yield a.split("=", 1)[0]


def validate_extra_args(args: list[str]):
    for name in _opt_names(args):
        if name in IMAPSYNC_FORBIDDEN or name in _USER_HOST1_FORBIDDEN:
            raise ReadOnlyViolation(f"Option imapsync '{name}' interdite (agit sur le site source)")
        if re.match(r"^--[\w-]*1$", name) and name not in IMAPSYNC_HOST1_ALLOWED:
            raise ReadOnlyViolation(f"Option imapsync '{name}' interdite (option host1 non autorisée)")


def validate_imapsync_cmd(cmd: list[str], proxy_port: int):
    """Contrôle final de la ligne de commande imapsync avant exécution."""
    for name in _opt_names(cmd[1:]):
        if name in IMAPSYNC_FORBIDDEN:
            raise ReadOnlyViolation(f"Option imapsync '{name}' interdite")
        if re.match(r"^--[\w-]*1$", name) and name not in IMAPSYNC_HOST1_ALLOWED:
            raise ReadOnlyViolation(f"Option imapsync host1 '{name}' non autorisée")

    def val(opt):
        idx = [i for i, a in enumerate(cmd) if a == opt]
        if len(idx) != 1 or idx[0] + 1 >= len(cmd):
            raise ReadOnlyViolation(f"imapsync : {opt} doit apparaître exactement une fois")
        return cmd[idx[0] + 1]

    if val("--host1") != "127.0.0.1" or val("--port1") != str(proxy_port):
        raise ReadOnlyViolation("imapsync doit se connecter à la source via le proxy IMAP lecture seule local")
    if "--nossl1" not in cmd or "--notls1" not in cmd:
        raise ReadOnlyViolation("imapsync : --nossl1 --notls1 requis (le proxy local gère le TLS)")
