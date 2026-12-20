"""Limitation des connexions simultanées vers la source, selon la fenêtre de bascule."""
import datetime as dt
import threading
import time
from contextlib import contextmanager

from . import settings

_DAYS = {"MON": 0, "TUE": 1, "WED": 2, "THU": 3, "FRI": 4, "SAT": 5, "SUN": 6,
         "LUN": 0, "MAR": 1, "MER": 2, "JEU": 3, "VEN": 4, "SAM": 5, "DIM": 6}


def _minute_of_week(spec: str) -> int:
    day, hm = spec.strip().upper().split()
    h, m = hm.split(":")
    return _DAYS[day[:3]] * 1440 + int(h) * 60 + int(m)


def in_window(when: dt.datetime, start: str, end: str) -> bool:
    cur = when.weekday() * 1440 + when.hour * 60 + when.minute
    s, e = _minute_of_week(start), _minute_of_week(end)
    if s <= e:
        return s <= cur < e
    return cur >= s or cur < e  # la fenêtre chevauche la fin de semaine (ven -> lun)


def cutover_active(when: dt.datetime | None = None) -> bool:
    t = settings.tuning()
    mode = t["cutover_mode"]
    if mode == "on":
        return True
    if mode == "off":
        return False
    try:
        return in_window(when or dt.datetime.now(), t["cutover_start"], t["cutover_end"])
    except (ValueError, KeyError):
        return False


class DynamicLimiter:
    """Sémaphore dont la limite est recalculée à chaque acquisition (normal / bascule)."""

    def __init__(self, name: str, limit_fn):
        self.name = name
        self.limit_fn = limit_fn
        self.active = 0
        self.waiting = 0
        self._cond = threading.Condition()

    def limit(self) -> int:
        return max(1, int(self.limit_fn()))

    @contextmanager
    def slot(self):
        with self._cond:
            self.waiting += 1
            try:
                while self.active >= self.limit():
                    self._cond.wait(2)
            finally:
                self.waiting -= 1
            self.active += 1
        try:
            yield
        finally:
            with self._cond:
                self.active -= 1
                self._cond.notify_all()

    def status(self) -> dict:
        return {"active": self.active, "waiting": self.waiting, "limit": self.limit()}


def _imap_limit():
    t = settings.tuning()
    return t["imap_max_cutover"] if cutover_active() else t["imap_max_normal"]


def _rest_limit():
    t = settings.tuning()
    return t["rest_max_cutover"] if cutover_active() else t["rest_max_normal"]


imap_limiter = DynamicLimiter("imap_source", _imap_limit)
rest_limiter = DynamicLimiter("rest_source", _rest_limit)


class Meter:
    """Débit lu depuis la source (IMAP via le proxy + export REST), moyenne glissante."""

    def __init__(self, window: int = 20):
        self.window = window
        self.total = 0
        self._buckets: dict[int, int] = {}
        self._lock = threading.Lock()

    def add(self, n: int):
        sec = int(time.time())
        with self._lock:
            self.total += n
            self._buckets[sec] = self._buckets.get(sec, 0) + n
            if len(self._buckets) > self.window * 3:
                for k in [k for k in self._buckets if k < sec - self.window]:
                    del self._buckets[k]

    def rate(self) -> float:
        now_s = int(time.time())
        with self._lock:
            n = sum(v for k, v in self._buckets.items() if now_s - self.window <= k < now_s)
        return n / self.window


source_meter = Meter()


def status() -> dict:
    return {"cutover_active": cutover_active(), "mode": settings.tuning()["cutover_mode"],
            "imap": imap_limiter.status(), "rest": rest_limiter.status(), "ts": time.time(),
            "source_bps": round(source_meter.rate()), "source_bytes_total": source_meter.total}
