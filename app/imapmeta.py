"""Métadonnées IMAP d'une boîte source (date interne + taille de chaque message), en LECTURE SEULE.

Passe par le proxy IMAP local (SELECT réécrit en EXAMINE, commandes d'écriture refusées) ; seules
LIST, EXAMINE et FETCH (INTERNALDATE RFC822.SIZE) sont émises. Sert à découper une grosse boîte en
tranches d'âge de volume comparable, copiées par plusieurs imapsync en parallèle.
"""
import datetime as dt
import imaplib
import re

from . import settings
from .imapproxy import get_proxy

_LIST = re.compile(rb'^\((?P<flags>[^)]*)\) (?:NIL|"(?:[^"\\]|\\.)*") (?P<name>.+)$')
_FETCH = re.compile(rb'INTERNALDATE "(?P<d>[^"]+)"|RFC822\.SIZE (?P<s>\d+)')
_MONTHS = {m: i + 1 for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"])}


def _parse_date(s: str) -> dt.datetime:
    # "17-Jul-1996 02:44:25 -0700" (noms de mois anglais, indépendant de la locale)
    day, mon, rest = s.strip().split("-", 2)
    year, hms, tz = rest.split(" ")
    h, mi, se = (int(x) for x in hms.split(":"))
    sign = -1 if tz[0] == "-" else 1
    off = dt.timedelta(hours=int(tz[1:3]), minutes=int(tz[3:5])) * sign
    return dt.datetime(int(year), _MONTHS[mon], int(day), h, mi, se, tzinfo=dt.timezone(off))


def _quote(name: str) -> str:
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def message_ages(email: str) -> list[tuple[float, int]]:
    """[(âge en jours, taille en octets)] pour tous les messages des dossiers synchronisés."""
    src, t = settings.site("source"), settings.tuning()
    excl = re.compile(t["imapsync_exclude"]) if t.get("imapsync_exclude") else None
    now = dt.datetime.now(dt.timezone.utc)
    out: list[tuple[float, int]] = []
    c = imaplib.IMAP4("127.0.0.1", get_proxy().port, timeout=300)
    try:
        secret = f"{email}\0{src['imap_admin_user']}\0{src['imap_admin_password']}".encode()
        c.authenticate("PLAIN", lambda _: secret)
        typ, lst = c.list()
        if typ != "OK":
            raise RuntimeError(f"LIST refusé : {lst}")
        for raw in lst:
            if not isinstance(raw, bytes):
                continue  # nom de dossier en littéral : rare, le dossier sera copié par la passe de finition
            m = _LIST.match(raw)
            if not m or b"\\noselect" in m.group("flags").lower():
                continue
            name = m.group("name").decode("ascii", "replace")
            if name.startswith('"') and name.endswith('"'):
                name = name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
            if excl and excl.search(name):
                continue
            typ, d = c.select(_quote(name), readonly=True)
            if typ != "OK" or not d or not d[0] or int(d[0]) == 0:
                continue
            typ, data = c.fetch("1:*", "(INTERNALDATE RFC822.SIZE)")
            if typ != "OK":
                continue
            for line in data:
                if not isinstance(line, bytes):
                    continue
                date = size = None
                for f in _FETCH.finditer(line):
                    if f.group("d"):
                        date = f.group("d").decode()
                    elif f.group("s"):
                        size = int(f.group("s"))
                if date and size is not None:
                    try:
                        age = (now - _parse_date(date)).total_seconds() / 86400
                    except (ValueError, KeyError, IndexError):
                        continue
                    out.append((max(age, 0.0), size))
    finally:
        try:
            c.logout()
        except Exception:  # noqa: BLE001
            pass
    return out


def age_boundaries(items: list[tuple[float, int]], parts: int) -> list[int]:
    """Bornes d'âge (jours, croissantes) découpant le volume en `parts` tranches comparables."""
    if parts < 2 or len(items) < parts:
        return []
    items = sorted(items)
    total = sum(s for _, s in items)
    if total <= 0:
        return []
    bounds: list[int] = []
    acc, k = 0, 1
    for age, size in items:
        acc += size
        while k < parts and acc >= total * k / parts:
            b = max(1, int(round(age)))
            if not bounds or b > bounds[-1]:
                bounds.append(b)
            k += 1
    return bounds
