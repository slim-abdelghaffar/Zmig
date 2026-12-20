"""Emplacements de stockage (sur le site cible) et journaux par compte."""
import datetime as dt
import os
import re
import shutil

from . import settings


def storage_dir(*parts: str) -> str:
    p = os.path.join(settings.tuning()["storage_dir"], *parts)
    os.makedirs(p, exist_ok=True)
    return p


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9@._+-]", "_", name)


def account_log_path(email: str) -> str:
    dom = email.split("@")[-1]
    return os.path.join(storage_dir("logs", "accounts", _safe(dom)), _safe(email) + ".log")


def account_log(email: str, msg: str):
    line = f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {msg}\n"
    with open(account_log_path(email), "a", encoding="utf-8") as f:
        f.write(line)


def imapsync_log_dir(email: str) -> str:
    dom = email.split("@")[-1]
    return storage_dir("logs", "imapsync", _safe(dom), _safe(email))


def imapsync_cache_dir(email: str) -> str:
    return storage_dir("imapsync_cache", _safe(email))


def tgz_path(email: str, mode: str) -> str:
    dom = email.split("@")[-1]
    d = storage_dir("tgz", _safe(dom))
    return os.path.join(d, f"{_safe(email)}_{mode}_{dt.datetime.now():%Y%m%d%H%M%S}.tgz")


def tail(path: str, max_bytes: int = 200_000) -> str:
    if not os.path.exists(path):
        return ""
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - max_bytes))
        return f.read().decode("utf-8", "replace")


def disk_status() -> dict:
    t = settings.tuning()
    path = storage_dir()
    du = shutil.disk_usage(path)
    tgz_bytes = 0
    for root, _dirs, files in os.walk(os.path.join(path, "tgz")):
        for fn in files:
            try:
                tgz_bytes += os.path.getsize(os.path.join(root, fn))
            except OSError:
                pass
    free_pct = 100.0 * du.free / du.total if du.total else 0
    return {
        "path": path, "total": du.total, "used": du.used, "free": du.free,
        "free_pct": round(free_pct, 2), "tgz_pending_bytes": tgz_bytes,
        "reserved_bytes": t["reserved_bytes"], "alert_pct": t["disk_alert_pct"],
        "alert": free_pct < t["disk_alert_pct"],
    }
