"""Accélération des vagues : découpage des grosses boîtes, ordre, garde-fou disque."""
import datetime as dt

from app import imapmeta, imapsync
from app.safety import validate_imapsync_cmd


def test_age_boundaries_balance_volume():
    # 10 messages récents de 1 Mo et 10 anciens de 1 Mo : la coupure à 2 tranches tombe entre les deux
    items = [(d, 1_000_000) for d in range(1, 11)] + [(d, 1_000_000) for d in range(1000, 1010)]
    b = imapmeta.age_boundaries(items, 2)
    assert len(b) == 1 and 10 <= b[0] <= 1000
    b4 = imapmeta.age_boundaries(items, 4)
    assert b4 == sorted(set(b4)) and len(b4) == 3


def test_age_boundaries_degenerate():
    assert imapmeta.age_boundaries([], 4) == []
    assert imapmeta.age_boundaries([(5, 10)], 4) == []
    assert imapmeta.age_boundaries([(0.2, 10)] * 50, 4) == [1]  # tout le même jour : pas de doublons de bornes


def test_parse_internaldate_locale_free():
    d = imapmeta._parse_date("17-Jul-1996 02:44:25 -0700")
    assert d.astimezone(dt.timezone.utc) == dt.datetime(1996, 7, 17, 9, 44, 25, tzinfo=dt.timezone.utc)


def test_slice_cmd_stays_readonly():
    cmd = imapsync.build_cmd("u@d.tn", "initial", "/x/pf1", "/x/pf2", 4321,
                             ["--minage", "30", "--maxage", "365", "--pidfile", "/x/p.pid"])
    validate_imapsync_cmd(cmd, 4321)
    assert cmd[cmd.index("--host1") + 1] == "127.0.0.1" and "--nofoldersizes" in cmd
    assert "--maxage" in cmd and "--minage" in cmd


def test_slice_cmd_rejects_host1_option():
    import pytest
    from app.safety import ReadOnlyViolation
    with pytest.raises(ReadOnlyViolation):
        imapsync.build_cmd("u@d.tn", "initial", "/x/pf1", "/x/pf2", 4321, ["--delete1"])


def test_split_only_big_initial(monkeypatch):
    from app.phases import sync
    calls = []
    monkeypatch.setattr(imapmeta, "message_ages", lambda e: calls.append(e) or [(d, 10**6) for d in range(1, 400)])
    assert sync.split_bounds("a@b", 10 * 2**30, "delta", print) == []          # jamais en delta
    assert sync.split_bounds("a@b", 1 * 2**30, "initial", print) == []         # petite boîte
    b = sync.split_bounds("a@b", 10 * 2**30, "initial", print)
    assert len(b) == 3 and calls == ["a@b"]


def test_meter_rate():
    from app.throttle import Meter
    m = Meter(window=5)
    m.add(1000)
    assert m.total == 1000 and m.rate() >= 0


def test_biggest_first():
    from app.main import _biggest_first

    class A:
        def __init__(self, n):
            self.size_bytes = n
    assert [a.size_bytes for a in _biggest_first([A(1), A(None), A(50), A(7)])] == [50, 7, 1, None]
