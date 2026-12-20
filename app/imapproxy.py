"""Proxy IMAP LECTURE SEULE vers le site source (tourne en local sur le site cible).

imapsync se connecte à 127.0.0.1:<port> (en clair, local) ; le proxy ouvre la connexion
TLS vers l'IMAP source et filtre chaque commande du client :
  * SELECT            -> réécrit en EXAMINE (boîte ouverte en lecture seule côté serveur :
                         aucun drapeau \\Seen ne peut être posé, CLOSE n'expunge rien)
  * FETCH / UID FETCH -> BODY[ réécrit en BODY.PEEK[ (défense en profondeur)
  * liste blanche de commandes de lecture ; tout le reste (STORE, EXPUNGE, APPEND, COPY,
    MOVE, CREATE, DELETE, RENAME, SUBSCRIBE, SETACL, IDLE, STARTTLS...) reçoit
    "NO [ZMIG-READONLY]" et n'est JAMAIS transmis à la source.
"""
import asyncio
import logging
import re
import ssl
import threading
import time

from . import settings
from .safety import audit, check_host
from .throttle import source_meter

log = logging.getLogger("zmig.imapproxy")
LIMIT = 64 * 1024 * 1024
LIT_RE = re.compile(rb"\{(\d+)(\+?)\}\r?\n$")

ALLOWED = {b"CAPABILITY", b"NOOP", b"LOGOUT", b"LOGIN", b"AUTHENTICATE", b"ID", b"ENABLE",
           b"EXAMINE", b"SELECT", b"LIST", b"LSUB", b"XLIST", b"STATUS", b"NAMESPACE",
           b"FETCH", b"SEARCH", b"SORT", b"THREAD", b"UID", b"CLOSE", b"UNSELECT",
           b"GETQUOTA", b"GETQUOTAROOT", b"MYRIGHTS", b"GETACL", b"LISTRIGHTS"}
UID_ALLOWED = {b"FETCH", b"SEARCH", b"SORT", b"THREAD"}
_BODY_RE = re.compile(rb"(?i)\bBODY\[")


class Deny(Exception):
    pass


def classify(line: bytes) -> tuple[bytes, bytes, bytes]:
    """Retourne (tag, commande, ligne à transmettre) ; lève Deny si la commande est interdite."""
    parts = line.rstrip(b"\r\n").split(b" ", 3)
    if len(parts) < 2 or not parts[0]:
        raise Deny(b"*", b"?")
    tag, cmd = parts[0], parts[1].upper()
    rest = line[len(parts[0]) + 1 + len(parts[1]):]
    if cmd not in ALLOWED:
        raise Deny(tag, cmd)
    if cmd == b"SELECT":
        return tag, cmd, tag + b" EXAMINE" + rest
    if cmd == b"UID":
        sub = parts[2].upper() if len(parts) > 2 else b""
        if sub not in UID_ALLOWED:
            raise Deny(tag, b"UID " + sub)
        if sub == b"FETCH":
            return tag, cmd, _BODY_RE.sub(b"BODY.PEEK[", line)
        return tag, cmd, line
    if cmd == b"FETCH":
        return tag, cmd, _BODY_RE.sub(b"BODY.PEEK[", line)
    return tag, cmd, line


class ReadOnlyImapProxy:
    def __init__(self, upstream=None):
        self.port: int | None = None
        self._upstream_cfg = upstream  # pour les tests : (host, port, security, verify)
        self.loop: asyncio.AbstractEventLoop | None = None
        self.stats = {"connections_total": 0, "active": 0, "blocked": 0, "last_blocked": None,
                      "upstream_errors": 0}
        self.on_block = None
        self._ready = threading.Event()

    # -- cycle de vie
    def start(self):
        threading.Thread(target=self._thread, name="imap-ro-proxy", daemon=True).start()
        self._ready.wait(10)
        return self

    def _thread(self):
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        server = self.loop.run_until_complete(
            asyncio.start_server(self._client, "127.0.0.1", 0, limit=LIMIT))
        self.port = server.sockets[0].getsockname()[1]
        log.info("proxy IMAP lecture seule à l'écoute sur 127.0.0.1:%s", self.port)
        self._ready.set()
        self.loop.run_forever()

    # -- connexion amont (source)
    def _cfg(self):
        if self._upstream_cfg:
            return self._upstream_cfg
        s = settings.site("source")
        return s["host"], int(s["imap_port"]), s["imap_security"], s["verify_tls"]

    async def _upstream(self):
        host, port, sec, verify = self._cfg()
        check_host(host, "IMAP")
        ctx = ssl.create_default_context()
        if not verify:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        if sec == "ssl":
            r, w = await asyncio.wait_for(asyncio.open_connection(host, port, ssl=ctx, limit=LIMIT), 20)
            await asyncio.wait_for(r.readline(), 20)  # greeting
        else:
            r, w = await asyncio.wait_for(asyncio.open_connection(host, port, limit=LIMIT), 20)
            await asyncio.wait_for(r.readline(), 20)
            if sec == "starttls":
                w.write(b"zmig0 STARTTLS\r\n")
                await w.drain()
                while True:
                    line = await asyncio.wait_for(r.readline(), 20)
                    if not line:
                        raise ConnectionError("fermeture pendant STARTTLS")
                    if line.startswith(b"zmig0 "):
                        if b" OK" not in line[:12].upper():
                            raise ConnectionError(f"STARTTLS refusé : {line!r}")
                        break
                await w.start_tls(ctx, server_hostname=host)
        return r, w

    # -- session client
    async def _client(self, cr, cw):
        self.stats["connections_total"] += 1
        self.stats["active"] += 1
        peer = cw.get_extra_info("peername")
        try:
            try:
                ur, uw = await self._upstream()
            except Exception as e:  # noqa: BLE001
                self.stats["upstream_errors"] += 1
                log.warning("connexion IMAP source impossible : %s", e)
                cw.write(b"* BYE zmig: source IMAP injoignable\r\n")
                await cw.drain()
                return
            audit("IMAP", f"session ouverte (client local {peer})")
            cw.write(b"* OK zmig read-only IMAP proxy ready\r\n")
            await cw.drain()
            lock = asyncio.Lock()
            state = {"auth_tag": None}
            t1 = asyncio.create_task(self._pump_server(ur, cw, lock, state))
            t2 = asyncio.create_task(self._pump_client(cr, uw, cw, lock, state))
            _done, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
            for w in (uw,):
                try:
                    w.close()
                except Exception:  # noqa: BLE001
                    pass
        except Exception as e:  # noqa: BLE001
            log.warning("session proxy terminée sur erreur : %s", e)
        finally:
            self.stats["active"] -= 1
            try:
                cw.close()
            except Exception:  # noqa: BLE001
                pass

    async def _pump_server(self, ur, cw, lock, state):
        while True:
            line = await ur.readline()
            if not line:
                break
            async with lock:
                cw.write(line)
                n = len(line)
                m = LIT_RE.search(line)
                while m:
                    lit = await ur.readexactly(int(m.group(1)))
                    cw.write(lit)
                    n += len(lit)
                    line = await ur.readline()
                    if not line:
                        break
                    cw.write(line)
                    n += len(line)
                    m = LIT_RE.search(line)
                await cw.drain()
                source_meter.add(n)
            tag = state["auth_tag"]
            if tag and line.startswith(tag + b" "):
                state["auth_tag"] = None

    async def _pump_client(self, cr, uw, cw, lock, state):
        while True:
            line = await cr.readline()
            if not line:
                break
            if state["auth_tag"] is not None:  # échange SASL en cours (AUTHENTICATE)
                uw.write(line)
                await uw.drain()
                continue
            try:
                tag, cmd, out = classify(line)
            except Deny as d:
                tag, cmd = d.args
                await self._discard_literals(line, cr)
                self._blocked(cmd)
                async with lock:
                    cw.write(tag + b" NO [ZMIG-READONLY] commande interdite vers le site source\r\n")
                    await cw.drain()
                continue
            if cmd == b"AUTHENTICATE":
                state["auth_tag"] = tag
            uw.write(out)
            await uw.drain()
            m = LIT_RE.search(out)
            while m:
                uw.write(await cr.readexactly(int(m.group(1))))
                line = await cr.readline()
                if not line:
                    break
                uw.write(line)
                await uw.drain()
                m = LIT_RE.search(line)

    async def _discard_literals(self, line, cr):
        m = LIT_RE.search(line)
        while m and m.group(2) == b"+":  # LITERAL+ : le client envoie sans attendre
            await cr.readexactly(int(m.group(1)))
            line = await cr.readline()
            m = LIT_RE.search(line)

    def _blocked(self, cmd: bytes):
        name = cmd.decode(errors="replace")
        self.stats["blocked"] += 1
        self.stats["last_blocked"] = {"cmd": name, "at": time.strftime("%Y-%m-%d %H:%M:%S")}
        audit("IMAP", f"commande {name}", blocked=True)
        if self.on_block:
            try:
                self.loop.run_in_executor(None, self.on_block, name)
            except Exception:  # noqa: BLE001
                pass


PROXY: ReadOnlyImapProxy | None = None


def get_proxy() -> ReadOnlyImapProxy:
    global PROXY
    if PROXY is None:
        PROXY = ReadOnlyImapProxy().start()
    return PROXY
