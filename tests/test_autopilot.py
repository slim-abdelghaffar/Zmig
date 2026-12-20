"""Migration automatique domaine par domaine : enchaînement, saut des domaines trop gros, arrêt disque."""
import pytest
from sqlalchemy import select, update

from app import autopilot, imapsync, settings, verify
from app.db import Account, Job, now, session
from app.phases.common import set_phase

GB = 2 ** 30


@pytest.fixture
def env(monkeypatch):
    with session() as s:  # base partagée : on neutralise les jobs laissés en file par d'autres tests
        s.execute(update(Job).where(Job.status.in_(("queued", "retry", "running"))).values(status="cancelled"))
    set_phase("discovery", "done")
    disk = {"free": 500 * GB}
    calls = {"verify": [], "killed": 0}
    monkeypatch.setattr(autopilot, "free_bytes", lambda: disk["free"])
    monkeypatch.setattr(verify, "run", lambda ids, parallel=4: calls["verify"].append(sorted(ids))
                        or {"checked": len(ids), "ok": len(ids), "gaps": 0, "errors": 0})
    monkeypatch.setattr(imapsync, "kill_all", lambda reason: calls.__setitem__("killed", calls["killed"] + 1) or 3)
    ids = {}
    with session() as s:
        for dom, sizes in {"ap-small.tld": [1 * GB, 0], "ap-big.tld": [40 * GB], "ap-mid.tld": [5 * GB]}.items():
            for i, size in enumerate(sizes):
                a = Account(email=f"u{i}@{dom}", domain=dom, kind="user", zimbra_id=f"z-{dom}-{i}", attrs={},
                            size_bytes=size, create_status="pending")
                s.add(a)
                s.flush()
                ids.setdefault(dom, []).append(a.id)
    settings.save({"tuning": {"autopilot_min_free_gb": 15, "autopilot_disk_factor": 1.3, "delta_enabled": False}})
    yield disk, calls, ids
    set_phase(autopilot.KEY, "none", "", {}, merge=False)
    settings.save({"tuning": {"paused": True, "delta_enabled": False}})
    with session() as s:
        for dom_ids in ids.values():
            for aid in dom_ids:
                s.delete(s.get(Account, aid))
        s.execute(update(Job).where(Job.status.in_(("queued", "retry", "running"))).values(status="cancelled"))


def _finish_jobs(ids):
    """Simule les workers : tous les jobs des comptes donnés se terminent, les comptes sont migrés."""
    with session() as s:
        s.execute(update(Job).where(Job.ref_id.in_(ids), Job.status.in_(("queued", "retry", "running")))
                  .values(status="done", finished_at=now()))
        for aid in ids:
            a = s.get(Account, aid)
            a.create_status, a.initial_done = "done", True


def _jobs(ids):
    with session() as s:
        return s.scalars(select(Job).where(Job.ref_id.in_(ids), Job.status == "queued")).all()


def test_domain_by_domain_small_first(env):
    disk, calls, ids = env
    st = autopilot.start(["ap-small.tld", "ap-big.tld", "ap-mid.tld"], "small_first")
    assert st["queue"] == ["ap-small.tld", "ap-mid.tld", "ap-big.tld"]

    autopilot.tick()  # lance le premier domaine : création + synchro enchaînée
    jobs = _jobs(ids["ap-small.tld"])
    assert {j.kind for j in jobs} == {"create_account"} and all(j.payload["chain_sync"] for j in jobs)
    assert not _jobs(ids["ap-mid.tld"])          # le suivant attend que la file se vide

    _finish_jobs(ids["ap-small.tld"])
    autopilot.tick()                             # domaine 1 vérifié + domaine 2 lancé
    st = autopilot.state()
    assert "ap-small.tld" in st["finished"] and calls["verify"] == [sorted(ids["ap-small.tld"])]
    assert settings.tuning()["delta_enabled"] is True
    assert _jobs(ids["ap-mid.tld"])

    _finish_jobs(ids["ap-mid.tld"])
    autopilot.tick()
    _finish_jobs(ids["ap-big.tld"])
    autopilot.tick()
    autopilot.tick()
    st = autopilot.state()
    assert st["status"] == "done" and set(st["finished"]) == {"ap-small.tld", "ap-mid.tld", "ap-big.tld"}
    p = autopilot.progress()
    assert all(d["state"] == "terminé" for d in p["domains"] if d["domain"].startswith("ap-"))


def test_domain_too_big_for_disk_is_skipped(env):
    disk, calls, ids = env
    disk["free"] = 40 * GB                       # 40 Go x 1,3 ne tient pas avec 15 Go de marge
    autopilot.start(["ap-big.tld", "ap-mid.tld"], "big_first")
    autopilot.tick()
    st = autopilot.state()
    assert "ap-big.tld" in st["skipped"] and "espace disque" in st["skipped"]["ap-big.tld"]
    assert "ap-mid.tld" in st["launched"] and not _jobs(ids["ap-big.tld"])


def test_low_disk_stops_everything(env):
    disk, calls, ids = env
    autopilot.start(["ap-mid.tld"])
    autopilot.tick()
    disk["free"] = 12 * GB                       # sous le seuil : pause, mais pas d'arrêt d'urgence
    autopilot.tick()
    assert autopilot.state()["status"] == "stopped" and settings.tuning()["paused"] is True
    assert calls["killed"] == 0

    settings.save({"tuning": {"paused": False}})
    autopilot.start(["ap-big.tld"])
    disk["free"] = 5 * GB                        # sous la moitié du seuil : imapsync arrêtés
    autopilot.tick()
    assert calls["killed"] == 1 and autopilot.state()["status"] == "stopped"


def test_verify_compare_reports_missing_items():
    src = {"/Inbox": ("message", 10), "/Briefcase": ("document", 1), "/Contacts": ("contact", 5)}
    tgt = {"/Inbox": ("message", 10), "/Contacts": ("contact", 6)}       # plus sur la cible : pas un écart
    r = verify.compare(src, tgt)
    assert r["ok"] is False and r["gaps"] == [{"path": "/Briefcase", "view": "document", "src": 1, "tgt": 0}]
    assert verify.compare(src, {**tgt, "/Briefcase": ("document", 1)})["ok"] is True
