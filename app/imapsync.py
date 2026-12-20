"""Exécution d'imapsync : source via le proxy IMAP lecture seule local, cible en direct."""
import datetime as dt
import os
import re
import shlex
import subprocess
import tempfile
import threading

from . import settings
from .imapproxy import get_proxy
from .logs import imapsync_cache_dir, imapsync_log_dir, storage_dir
from .safety import check_host, validate_extra_args, validate_imapsync_cmd

_STATS = {
    "transferred": re.compile(r"^Messages transferred\s*:\s*(\d+)"),
    "skipped": re.compile(r"^Messages skipped\s*:\s*(\d+)"),
    "bytes": re.compile(r"^Total bytes transferred\s*:\s*(\d+)"),
    "host1_msgs": re.compile(r"^Host1 Nb messages\s*:\s*(\d+)"),
    "host2_msgs": re.compile(r"^Host2 Nb messages\s*:\s*(\d+)"),
    "errors": re.compile(r"^Detected (\d+) errors"),
}


class ImapsyncError(RuntimeError):
    pass


_procs: set = set()          # imapsync en cours, pour l'arrêt d'urgence (disque critique)
_procs_lock = threading.Lock()


def kill_all(reason: str) -> int:
    """Tue les imapsync lancés par ZMIG. Les jobs échouent et seront rejoués (le cache évite de recopier)."""
    with _procs_lock:
        procs = list(_procs)
    for p in procs:
        try:
            p.kill()
        except OSError:
            pass
    return len(procs)


def _passfile(secret: str) -> str:
    fd, path = tempfile.mkstemp(prefix="pf_", dir=storage_dir("run"))
    with os.fdopen(fd, "w") as f:
        f.write(secret)
    os.chmod(path, 0o600)
    return path


def build_cmd(email: str, mode: str, pf1: str, pf2: str, proxy_port: int,
              internal: list[str] | None = None) -> list[str]:
    """internal : options ajoutées par ZMIG lui-même (tranche d'âge, --justfolders, --pidfile)."""
    src, tgt, t = settings.site("source"), settings.site("target"), settings.tuning()
    check_host(tgt["host"], "IMAP")
    cmd = ["imapsync",
           "--host1", "127.0.0.1", "--port1", str(proxy_port), "--nossl1", "--notls1",
           "--user1", email, "--authuser1", src["imap_admin_user"], "--passfile1", pf1,
           "--host2", tgt["host"], "--port2", str(tgt["imap_port"]),
           "--user2", email, "--authuser2", tgt["imap_admin_user"], "--passfile2", pf2,
           "--usecache", "--tmpdir", imapsync_cache_dir(email),
           "--nolog", "--noreleasecheck", "--syncinternaldates",
           # --addheader : copie aussi les messages sans Message-ID (sinon ignorés, vu en test) ;
           # --syncduplicates : copie les doublons d'un même dossier (sinon un seul exemplaire) ;
           # --timeout2 600 : un gros message (> 10 Mo) vers une cible chargée dépassait 120 s.
           "--addheader", "--syncduplicates",
           "--timeout1", "120", "--timeout2", "600", "--errorsmax", "50"]
    if tgt["imap_security"] == "ssl":
        cmd.append("--ssl2")
    elif tgt["imap_security"] == "starttls":
        cmd.append("--tls2")
    else:
        cmd.append("--nossl2")
    if (tgt["imap_security"] != "none") and not tgt["verify_tls"]:
        cmd += ["--sslargs2", "SSL_verify_mode=0"]
    if t["imapsync_exclude"]:
        cmd += ["--exclude", t["imapsync_exclude"]]
    if mode == "delta" or internal:
        cmd += ["--nofoldersizes", "--nofoldersizesatend"]
    if internal:
        validate_extra_args(internal)
        cmd += internal
    extra = shlex.split(t["imapsync_extra_args"] or "")
    validate_extra_args(extra)
    cmd += extra
    validate_imapsync_cmd(cmd, proxy_port)
    return cmd


def run(email: str, mode: str, log, internal: list[str] | None = None, tag: str = "") -> dict:
    src, tgt, t = settings.site("source"), settings.site("target"), settings.tuning()
    proxy = get_proxy()
    pf1 = _passfile(src["imap_admin_password"])
    pf2 = _passfile(tgt["imap_admin_password"])
    logfile = os.path.join(imapsync_log_dir(email), f"{dt.datetime.now():%Y%m%d_%H%M%S}_{mode}{tag}.log")
    timeout = t["imapsync_timeout_initial_h"] * 3600 if mode == "initial" else t["imapsync_timeout_delta_min"] * 60
    stats = {k: 0 for k in _STATS}
    tail: list[str] = []
    try:
        cmd = build_cmd(email, mode, pf1, pf2, proxy.port, internal)
        log(f"imapsync {mode}{tag} démarré (log : {logfile})")
        with open(logfile, "w", encoding="utf-8") as lf:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                    errors="replace", cwd=storage_dir("run"))
            with _procs_lock:
                _procs.add(proc)
            watchdog = threading.Timer(timeout, proc.kill)  # tue imapsync même s'il ne produit plus rien
            watchdog.start()
            try:
                for line in proc.stdout:
                    lf.write(line)
                    s = line.strip()
                    for k, rx in _STATS.items():
                        m = rx.match(s)
                        if m:
                            stats[k] = int(m.group(1))
                    tail.append(s)
                    tail[:] = tail[-15:]
                rc = proc.wait()
                if not watchdog.is_alive() and rc != 0:
                    raise ImapsyncError(f"imapsync interrompu : délai dépassé ({timeout}s)")
            finally:
                watchdog.cancel()
                if proc.poll() is None:
                    proc.kill()
                with _procs_lock:
                    _procs.discard(proc)
        stats["rc"] = rc
        stats["logfile"] = logfile
        if rc != 0:
            raise ImapsyncError(f"imapsync{tag} code {rc} : " + " | ".join(tail[-5:]))
        log(f"imapsync {mode}{tag} OK : {stats['transferred']} messages transférés, {stats['bytes']} octets")
        return stats
    finally:
        for p in (pf1, pf2):
            try:
                os.remove(p)
            except OSError:
                pass
