"""Détection des comptes qui ont besoin d'un delta (empreinte GetFolderRequest de la source)."""
import datetime as dt

import pytest

from app import detect, scheduler, settings
from app.db import Account, DeltaStat, MailboxState, now, session
from app.phases import sync
from app.safety import check_source_soap


def folders(inbox_n, inbox_next, contacts_n=0, i4ms=10):
    return {"folder": [{"name": "USER_ROOT", "folder": [
        {"name": "Inbox", "absFolderPath": "/Inbox", "view": "message", "n": inbox_n, "s": inbox_n * 1000,
         "i4ms": i4ms, "i4next": inbox_next},
        {"name": "Trash", "absFolderPath": "/Trash", "n": 0, "s": 0, "i4ms": 1, "i4next": 4},
        {"name": "Contacts", "absFolderPath": "/Contacts", "view": "contact", "n": contacts_n, "s": 0,
         "i4ms": 1, "i4next": 8},
        {"name": "partage", "absFolderPath": "/partage", "link": [{"name": "x", "n": 999}]},
    ]}]}


def test_snapshot_counts_and_fingerprint():
    a = detect.snapshot(folders(5, 100, contacts_n=3))
    assert (a["mail"], a["other"]) == (5, 3)
    assert detect.snapshot(folders(5, 100, contacts_n=3))["fp"] == a["fp"]  # stable
    assert detect.snapshot(folders(6, 101, contacts_n=3))["fp"] != a["fp"]   # nouveau mail
    assert detect.snapshot(folders(5, 100, contacts_n=3, i4ms=11))["fp"] != a["fp"]  # drapeau / déplacement
    assert detect.snapshot(folders(5, 100, contacts_n=4))["fp"] != a["fp"]   # contact ajouté


def test_getfolder_is_read_only_whitelisted():
    check_source_soap("GetFolderRequest", "urn:zimbraMail")  # ne lève pas


@pytest.fixture
def box(monkeypatch):
    """Une boîte source simulée et un compte déjà migré."""
    state = {"n": 10, "next": 100}
    monkeypatch.setattr(detect, "read_source", lambda email: detect.snapshot(folders(state["n"], state["next"])))
    with session() as s:
        a = Account(email=f"det{dt.datetime.now().timestamp()}@det.tld", domain="det.tld", kind="user",
                    zimbra_id="z", attrs={}, initial_done=True, create_status="done", status="active")
        s.add(a)
        s.flush()
        aid = a.id
    yield state, aid
    with session() as s:  # base partagée entre les tests : ne rien laisser derrière
        for obj in (s.get(MailboxState, aid), s.get(Account, aid)):
            if obj is not None:
                s.delete(obj)
        s.query(DeltaStat).filter(DeltaStat.account_id == aid).delete()


def _state(aid):
    with session() as s:
        return s.get(MailboxState, aid)


def test_new_mail_is_detected_then_cleared_by_delta(box, monkeypatch):
    state, aid = box
    with session() as s:
        email = s.get(Account, aid).email
    detect.mark_synced(aid, detect.start_snapshot(aid, email))   # fin de la synchro initiale
    detect.run_detection([aid])
    assert not detect.is_pending(_state(aid))

    state["n"], state["next"] = 11, 101                            # un mail arrive sur la source
    detect.run_detection([aid])
    st = _state(aid)
    assert detect.is_pending(st) and st.src_mail - st.synced_mail == 1 and st.pending_since

    with session() as s:
        assert aid in {a.id for a in sync.delta_classes(s)["pending"]}

    # le delta copie le mail : l'état relevé au début du delta devient l'état synchronisé
    monkeypatch.setattr(sync, "mail_sync", lambda *a, **k: {"transferred": 1, "bytes": 1000})
    monkeypatch.setattr(sync, "tgz_sync", lambda *a, **k: {"items": 0})

    class Ctx:
        ref_id = aid
        def log(self, m): pass
    sync.delta_sync_job(Ctx())
    detect.run_detection([aid])
    st = _state(aid)
    assert not detect.is_pending(st) and st.synced_mail == 11 and st.pending_since is None


def test_mail_arriving_during_delta_stays_pending(box, monkeypatch):
    state, aid = box
    with session() as s:
        email = s.get(Account, aid).email
    detect.mark_synced(aid, detect.start_snapshot(aid, email))
    state["n"], state["next"] = 12, 102
    detect.run_detection([aid])

    def slow_mail_sync(*a, **k):
        state["n"], state["next"] = 13, 103                        # arrive pendant la copie
        return {"transferred": 2, "bytes": 2000}
    monkeypatch.setattr(sync, "mail_sync", slow_mail_sync)
    monkeypatch.setattr(sync, "tgz_sync", lambda *a, **k: {"items": 0})

    class Ctx:
        ref_id = aid
        def log(self, m): pass
    sync.delta_sync_job(Ctx())
    assert _state(aid).synced_mail == 12                           # couvert jusqu'au début du delta
    detect.run_detection([aid])
    assert detect.is_pending(_state(aid))                          # le 13e mail reste signalé


def test_failed_delta_keeps_account_pending(box, monkeypatch):
    state, aid = box
    with session() as s:
        email = s.get(Account, aid).email
    detect.mark_synced(aid, detect.start_snapshot(aid, email))
    state["n"], state["next"] = 20, 110
    detect.run_detection([aid])

    def boom(*a, **k):
        raise RuntimeError("imapsync KO")
    monkeypatch.setattr(sync, "mail_sync", boom)
    monkeypatch.setattr(sync, "tgz_sync", lambda *a, **k: {"items": 0})

    class Ctx:
        ref_id = aid
        def log(self, m): pass
    with pytest.raises(RuntimeError):
        sync.delta_sync_job(Ctx())
    assert detect.is_pending(_state(aid))


def test_scheduler_picks_changed_accounts_first_and_sweeps_the_rest():
    t = {**settings.tuning(), "detect_enabled": True, "detect_interval_s": 60, "delta_interval_s": 60,
         "delta_sweep_min": 60}
    n = now()
    recent = n - dt.timedelta(minutes=5)

    def acc(i, last_try, status="ok"):
        return Account(id=i, email=f"s{i}@det.tld", delta_last_try=last_try, delta_last_ok=last_try,
                       delta_status=status)

    def st(i, src, synced, checked=n):
        return MailboxState(account_id=i, src_fp=src, synced_fp=synced, checked_at=checked,
                            pending_since=n if src != synced else None)

    accs = [acc(1, recent), acc(2, recent), acc(3, n - dt.timedelta(minutes=90)), acc(4, recent),
            acc(5, recent), acc(6, None)]
    sts = {1: st(1, "b", "a"),                       # changé -> tout de suite
           2: st(2, "a", "a"),                       # inchangé, delta récent -> rien
           3: st(3, "a", "a"),                       # inchangé mais 90 min -> balayage de sécurité
           4: st(4, "b", "a", checked=n - dt.timedelta(hours=1)),  # relevé trop vieux -> rotation (5 min > 60 s)
           5: st(5, "b", "a")}                       # changé mais déjà en cours -> rien
    pending, other = scheduler.delta_due(accs, sts, {5}, t, n)
    assert [a.id for a in pending] == [1]
    assert sorted(a.id for a in other) == [3, 4, 6]

    t["detect_enabled"] = False                      # sans détection : rotation classique
    pending, other = scheduler.delta_due(accs, sts, set(), t, n)
    assert pending == [] and len(other) == 6
