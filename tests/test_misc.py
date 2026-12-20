import datetime as dt

from fastapi.testclient import TestClient

from app import settings
from app.throttle import DynamicLimiter, in_window
from app.zimbra.attrs import ACCOUNT_STRIP, attrs_of, diff_attrs, strip, to_a, without_volatile


def test_cutover_window_wraps_weekend():
    s, e = "FRI 18:00", "MON 08:00"
    fri = dt.datetime(2026, 12, 18)  # vendredi
    assert not in_window(fri.replace(hour=17, minute=59), s, e)
    assert in_window(fri.replace(hour=18), s, e)
    assert in_window(fri + dt.timedelta(days=1, hours=12), s, e)       # samedi
    assert in_window(fri + dt.timedelta(days=3, hours=7, minutes=59), s, e)  # lundi 07:59
    assert not in_window(fri + dt.timedelta(days=3, hours=8), s, e)    # lundi 08:00
    assert not in_window(fri - dt.timedelta(days=2), s, e)             # mercredi
    assert in_window(fri.replace(hour=18), "VEN 18:00", "LUN 08:00")


def test_dynamic_limiter():
    lim = {"n": 2}
    d = DynamicLimiter("t", lambda: lim["n"])
    with d.slot(), d.slot():
        assert d.active == 2
    assert d.active == 0


def test_attrs_roundtrip_and_strip():
    obj = {"a": [{"n": "displayName", "_content": "A"}, {"n": "zimbraMailAlias", "_content": "x@y"},
                 {"n": "zimbraMailAlias", "_content": "z@y"}, {"n": "zimbraId", "_content": "id"},
                 {"n": "zimbraPrefSkin", "_content": "harmony"}]}
    a = attrs_of(obj)
    assert a["zimbraMailAlias"] == ["x@y", "z@y"]
    s = strip(a, ACCOUNT_STRIP)
    assert "zimbraId" not in s and "zimbraMailAlias" not in s and s["displayName"] == ["A"]
    assert {"n": "displayName", "_content": "A"} in to_a(s)
    assert "zimbraPrefSkin" not in without_volatile(a, ["zimbraPref*"])
    assert diff_attrs({"x": ["1"]}, {"x": ["2"], "y": ["3"]}).keys() == {"x", "y"}


def test_secrets_encrypted_and_masked():
    settings.save({"source": {"admin_password": "S3cret!"}})
    assert settings.site("source")["admin_password"] == "S3cret!"
    assert settings.public()["source"]["admin_password"] == settings.MASK
    from app.db import Setting, session
    with session() as s:
        raw = s.get(Setting, "config").value["source"]["admin_password"]
    assert "S3cret" not in raw
    settings.save({"source": {"admin_password": settings.MASK}})  # masque renvoyé = inchangé
    assert settings.site("source")["admin_password"] == "S3cret!"


def test_api_smoke():
    from app.main import app
    from app.phases.common import set_phase
    set_phase("discovery", "none", "")
    with TestClient(app) as c:
        assert c.get("/api/overview").status_code == 401
        auth = ("admin", "test-pw")
        o = c.get("/api/overview", auth=auth).json()
        assert len(o["phases"]) == 9 and o["proxy"]["port"]
        assert c.get("/", auth=auth).status_code == 200
        assert c.get("/static/app.js", auth=auth).status_code == 200
        assert c.get("/static/../main.py", auth=auth).status_code == 404
        # lancement de masse refusé tant que la découverte n'est pas faite
        assert c.post("/api/actions/create", json={"scope": "all"}, auth=auth).status_code == 400
        for path in ("/api/discovery", "/api/domains", "/api/accounts", "/api/delta", "/api/cutover",
                     "/api/jobs", "/api/notifications", "/api/changes", "/api/test", "/api/settings"):
            assert c.get(path, auth=auth).status_code == 200, path


def test_mass_gate_requires_test_validation():
    from app.main import app
    from app.phases.common import set_phase
    set_phase("discovery", "done", "ok")
    with TestClient(app) as c:
        auth = ("admin", "test-pw")
        r = c.post("/api/actions/create", json={"scope": "all"}, auth=auth)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "test_not_validated"
        r = c.post("/api/actions/create", json={"scope": "all", "confirm_untested": True}, auth=auth)
        assert r.status_code == 200


def test_sync_plan_by_source_status():
    from app.db import Account
    from app.phases.sync import sync_plan
    active = Account(email="a@x", domain="x", kind="user", status="active")
    locked = Account(email="b@x", domain="x", kind="user", status="locked")
    closed_sys = Account(email="spam@x", domain="x", kind="system", status="closed")
    gal = Account(email="galsync@x", domain="x", kind="galsync", status="active")
    assert sync_plan(active) == (True, "contact,appointment,task,document")  # porte-documents inclus
    assert sync_plan(locked) == (False, "contact,appointment,task,document,message")  # IMAP refusé -> mail par TGZ
    assert sync_plan(closed_sys) == (False, "message")
    assert sync_plan(gal) == (False, "")


def test_target_account_kept_active_during_migration(monkeypatch):
    from app.db import Account
    from app.phases import accounts
    monkeypatch.setattr(accounts, "cos_id_map", lambda: {})
    acc = Account(email="b@x", domain="x", kind="user", status="locked",
                  attrs={"zimbraAccountStatus": ["locked"], "displayName": ["B"]})
    assert accounts._account_attrs(acc)["zimbraAccountStatus"] == ["active"]


def test_search_all_ignores_false_more_on_full_page():
    """Zimbra renvoie more=false sur une page pleine (559 comptes, 500 vus le 20/12/2026)."""
    from app.phases import discovery
    names = [f"u{i:04d}@x.tld" for i in range(1059)]

    class Src:
        calls = 0

        def call(self, name, body):
            Src.calls += 1
            off, lim = body["offset"], body["limit"]
            page = names[off:off + lim]
            return {"account": [{"id": n, "name": n} for n in page], "more": False, "searchTotal": 500}

    got = discovery._search_all(Src(), "accounts")
    assert [a["name"] for a in got] == names and Src.calls == 3
