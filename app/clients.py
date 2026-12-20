"""Fabrique de clients SOAP (recréés quand la configuration change)."""
import threading

from . import settings
from .zimbra.soap import SourceSoap, TargetSoap

_lock = threading.Lock()
_cache: dict = {}


def _get(side: str):
    v = settings.version()
    with _lock:
        cur = _cache.get(side)
        if cur and cur[0] == v:
            return cur[1]
        s = settings.site(side)
        cls = SourceSoap if side == "source" else TargetSoap
        cli = cls(s["host"], s["soap_port"], s["admin_user"], s["admin_password"], s["verify_tls"],
                  mail_port=s["mail_port"])
        _cache[side] = (v, cli)
        return cli


def source_soap() -> SourceSoap:
    return _get("source")


def target_soap() -> TargetSoap:
    return _get("target")
