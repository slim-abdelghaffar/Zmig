"""Phase 7 : état des services des deux sites (côté source : ping, ports TCP, GetServiceStatusRequest)."""
import socket
import subprocess
from concurrent.futures import ThreadPoolExecutor

from .. import settings
from ..clients import source_soap, target_soap
from ..db import now
from ..notify import notify
from ..safety import check_host
from ..zimbra.soap import many
from .common import get_phase, set_phase

PORTS = {25: "SMTP", 143: "IMAP", 993: "IMAPS", 443: "HTTPS", 7071: "Admin", 389: "LDAP"}


def _ping(host: str) -> bool:
    try:
        return subprocess.run(["ping", "-c", "1", "-W", "2", host], capture_output=True, timeout=5).returncode == 0
    except Exception:  # noqa: BLE001
        return False


def _port(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=3):
            return True
    except OSError:
        return False


def check_side(side: str) -> dict:
    s = settings.site(side)
    res = {"host": s["host"], "ping": False, "ports": {}, "services": [], "error": None,
           "at": now().isoformat(sep=" ")}
    if not s["host"]:
        res["error"] = "non configuré"
        return res
    try:
        check_host(s["host"], "PING")
    except Exception as e:  # noqa: BLE001
        res["error"] = str(e)
        return res
    res["ping"] = _ping(s["host"])
    with ThreadPoolExecutor(6) as ex:
        for p, ok in zip(PORTS, ex.map(lambda p: _port(s["host"], p), PORTS)):
            res["ports"][f"{p} {PORTS[p]}"] = ok
    try:
        cli = source_soap() if side == "source" else target_soap()
        r = cli.call("GetServiceStatusRequest")
        latest = {}
        for st in many(r.get("status")):
            key = (st.get("server"), st.get("service"))
            if key not in latest or int(st.get("t", 0)) >= int(latest[key].get("t", 0)):
                latest[key] = st
        res["services"] = sorted(({"server": k[0], "service": k[1], "up": str(v.get("_content")) == "1"}
                                  for k, v in latest.items()), key=lambda x: (x["server"] or "", x["service"] or ""))
    except Exception as e:  # noqa: BLE001
        res["error"] = f"GetServiceStatus : {e}"
    return res


def run_services_check() -> dict:
    out = {"source": check_side("source"), "target": check_side("target")}
    down = [f"{side}:{x['service']}" for side in out for x in out[side]["services"] if not x["up"]]
    prev = set(get_phase("services")["data"].get("down", []))
    newly = sorted(set(down) - prev)
    if newly:
        notify("warning", "services", "Service(s) arrêté(s) détecté(s)", ", ".join(newly), push=True)
    status = "error" if down or not out["source"]["ping"] or not out["target"]["ping"] else "done"
    set_phase("services", status, f"{len(down)} service(s) arrêté(s)" if down else "Tous les services sont démarrés",
              {**out, "down": down})
    return out
