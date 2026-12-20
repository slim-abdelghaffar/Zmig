"""Proxy IMAP lecture seule contre un faux serveur IMAP qui enregistre tout ce qu'il reçoit."""
import asyncio
import imaplib
import threading

import pytest

from app.imapproxy import Deny, ReadOnlyImapProxy, classify


class FakeImap:
    def __init__(self):
        self.received: list[bytes] = []
        self.port = None
        ready = threading.Event()

        def th():
            loop = asyncio.new_event_loop()
            srv = loop.run_until_complete(asyncio.start_server(self.handle, "127.0.0.1", 0))
            self.port = srv.sockets[0].getsockname()[1]
            ready.set()
            loop.run_forever()
        threading.Thread(target=th, daemon=True).start()
        ready.wait(5)

    async def handle(self, r, w):
        w.write(b"* OK fake ready\r\n")
        await w.drain()
        while True:
            line = await r.readline()
            if not line:
                break
            self.received.append(line)
            parts = line.split(b" ")
            tag, cmd = parts[0], parts[1].strip().upper() if len(parts) > 1 else b""
            if cmd == b"AUTHENTICATE":
                w.write(b"+ \r\n")
                await w.drain()
                self.received.append(await r.readline())
                w.write(tag + b" OK authenticated\r\n")
            elif cmd == b"LOGIN" and line.rstrip().endswith(b"}"):
                n = int(line.rstrip()[line.rstrip().rindex(b"{") + 1:-1])
                w.write(b"+ go\r\n")
                await w.drain()
                self.received.append(await r.readexactly(n) + await r.readline())
                w.write(tag + b" OK logged in\r\n")
            elif cmd == b"CAPABILITY":
                w.write(b"* CAPABILITY IMAP4rev1 AUTH=PLAIN UNSELECT\r\n" + tag + b" OK done\r\n")
            elif cmd in (b"EXAMINE", b"SELECT"):
                w.write(b"* 2 EXISTS\r\n" + tag + b" OK [READ-ONLY] done\r\n")
            elif cmd == b"UID" or cmd == b"FETCH":
                w.write(b"* 1 FETCH (UID 7 BODY[] {5}\r\nhello)\r\n" + tag + b" OK done\r\n")
            elif cmd == b"LOGOUT":
                w.write(b"* BYE\r\n" + tag + b" OK bye\r\n")
                await w.drain()
                break
            else:
                w.write(tag + b" OK done\r\n")
            await w.drain()
        w.close()


@pytest.fixture(scope="module")
def env():
    fake = FakeImap()
    proxy = ReadOnlyImapProxy(upstream=("127.0.0.1", fake.port, "none", False)).start()
    return fake, proxy


def sent_cmds(fake):
    return [l.split(b" ")[1].strip().upper() for l in fake.received if b" " in l]


def test_classify():
    assert classify(b"a1 SELECT INBOX\r\n")[2] == b"a1 EXAMINE INBOX\r\n"
    assert classify(b"a2 UID FETCH 1:* (BODY[])\r\n")[2] == b"a2 UID FETCH 1:* (BODY.PEEK[])\r\n"
    assert classify(b"a2 FETCH 1 (BODY.PEEK[HEADER])\r\n")[2] == b"a2 FETCH 1 (BODY.PEEK[HEADER])\r\n"
    for bad in (b"a STORE 1 +FLAGS (\\Seen)\r\n", b"a UID STORE 1 +FLAGS (\\Deleted)\r\n", b"a EXPUNGE\r\n",
                b"a UID EXPUNGE 1\r\n", b"a APPEND INBOX {10}\r\n", b"a COPY 1 Trash\r\n", b"a UID MOVE 1 Trash\r\n",
                b"a DELETE Foo\r\n", b"a CREATE Foo\r\n", b"a RENAME A B\r\n", b"a SUBSCRIBE A\r\n",
                b"a SETACL A b r\r\n", b"a IDLE\r\n", b"a STARTTLS\r\n", b"a CHECK\r\n", b"a SETMETADATA x\r\n"):
        with pytest.raises(Deny):
            classify(bad)


def test_session_through_proxy(env):
    fake, proxy = env
    fake.received.clear()
    c = imaplib.IMAP4("127.0.0.1", proxy.port, timeout=10)
    c.authenticate("PLAIN", lambda _: b"\0admin\0secret")
    # SELECT brut, comme Mail::IMAPClient (imapsync), qui ignore [READ-ONLY]
    typ, _ = c._simple_command("SELECT", "INBOX")
    assert typ == "OK"
    c.state = "SELECTED"
    c.untagged_responses.pop("READ-ONLY", None)
    typ, data = c.uid("FETCH", "1", "(BODY[])")
    assert typ == "OK" and b"hello" in data[0][1]
    # écritures : refusées par le proxy, jamais transmises
    # (on neutralise le contrôle côté client d'imaplib pour vérifier le blocage du proxy lui-même)
    c.is_readonly = False
    typ, _ = c.store("1", "+FLAGS", "(\\Deleted)")
    assert typ == "NO"
    assert c.expunge()[0] == "NO"
    assert c.append("INBOX", None, None, b"Subject: x\r\n\r\nbody")[0] == "NO"
    assert c.create("NewFolder")[0] == "NO"
    assert c.delete("INBOX")[0] == "NO"
    assert c.copy("1", "Trash")[0] == "NO"
    typ, _ = c.noop()  # la session reste utilisable après un refus
    assert typ == "OK"
    c.logout()
    cmds = sent_cmds(fake)
    assert b"SELECT" not in cmds and b"EXAMINE" in cmds
    for forbidden in (b"STORE", b"EXPUNGE", b"APPEND", b"CREATE", b"DELETE", b"COPY"):
        assert forbidden not in cmds, forbidden
    assert any(b"BODY.PEEK[]" in l for l in fake.received)
    assert proxy.stats["blocked"] >= 6


def test_login_with_literal(env):
    fake, proxy = env
    fake.received.clear()
    c = imaplib.IMAP4("127.0.0.1", proxy.port, timeout=10)
    c.literal = b"p\"w{x}"
    typ, _ = c._simple_command("LOGIN", "admin")
    assert typ == "OK"
    c.logout()
    assert any(b'p"w{x}' in l for l in fake.received)
