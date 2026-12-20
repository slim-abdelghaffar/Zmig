"""ZMIG — plateforme de migration Zimbra -> Zimbra (tourne sur le SITE CIBLE uniquement)."""
import datetime as dt
import imaplib
import logging
import os
import secrets
import shutil
import socket
import ssl
import threading
from contextlib import asynccontextmanager

from fastapi import Body, Depends, FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from sqlalchemy import func, or_, select, update

from . import autopilot, detect, imapproxy, jobs, ldapops, logs, scheduler, settings, throttle, verify
from .clients import source_soap, target_soap
from .db import (ZMIG_HOME, Account, Alias, Change, Cos, DList, Domain, Job, MailboxState, Notification, init_db,
                 now, session)
from .notify import notify, test_push
from .phases import accounts as _accounts  # noqa: F401  (enregistre les handlers)
from .phases import config_replication as _cfg  # noqa: F401
from .phases import cutover, discovery, services, sync, testphase
from .phases.common import get_phase
from .safety import check_host

logging.basicConfig(level=os.environ.get("ZMIG_LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("zmig")
STATIC = os.path.join(os.path.dirname(__file__), "static")
NO_CACHE = {"Cache-Control": "no-cache"}  # le navigateur revalide : jamais d'ancien app.js après une mise à jour

# --- Authentification du dashboard ---------------------------------------------------------
UI_USER = os.environ.get("ZMIG_UI_USER", "admin")
UI_PASSWORD = os.environ.get("ZMIG_UI_PASSWORD")
if not UI_PASSWORD:
    pw_file = os.path.join(ZMIG_HOME, "ui_password.txt")
    if not os.path.exists(pw_file):
        fd = os.open(pw_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_urlsafe(18))
    with open(pw_file) as f:
        UI_PASSWORD = f.read().strip()

_basic = HTTPBasic()


def auth(c: HTTPBasicCredentials = Depends(_basic)):
    if not (secrets.compare_digest(c.username.encode(), UI_USER.encode())
            and secrets.compare_digest(c.password.encode(), UI_PASSWORD.encode())):
        raise HTTPException(401, "Authentification requise", headers={"WWW-Authenticate": "Basic"})


# --- Cycle de vie ------------------------------------------------------------------------------
_state: dict = {}


@asynccontextmanager
async def lifespan(_app):
    init_db()
    logs.storage_dir()
    proxy = imapproxy.get_proxy()
    proxy.on_block = lambda cmd: notify(
        "critical", "readonly", f"Commande IMAP d'écriture BLOQUÉE vers la source : {cmd}",
        "Le proxy lecture seule a refusé la commande ; rien n'a été transmis à la source.",
        push=True, dedup_key=f"block-{cmd}", cooldown=300)
    jobs.ORCH = jobs.Orchestrator().start()
    _state["sched"] = scheduler.start()
    log.info("ZMIG démarré — proxy IMAP lecture seule sur 127.0.0.1:%s", proxy.port)
    yield
    _state["sched"].shutdown(wait=False)
    jobs.ORCH.stop()


app = FastAPI(title="ZMIG", lifespan=lifespan, dependencies=[Depends(auth)], docs_url=None, redoc_url=None)


def _iso(d):
    return d.isoformat(sep=" ") if isinstance(d, dt.datetime) else d


# --- Pages -----------------------------------------------------------------------------------
@app.get("/")
def index():
    return FileResponse(os.path.join(STATIC, "index.html"), headers=NO_CACHE)


@app.get("/static/{name}")
def static(name: str):
    if name not in {"app.js", "style.css"}:
        raise HTTPException(404)
    return FileResponse(os.path.join(STATIC, name), headers=NO_CACHE)


# --- Configuration ----------------------------------------------------------------------------
@app.get("/api/settings")
def get_settings():
    return settings.public()


@app.put("/api/settings")
def put_settings(body: dict = Body(...)):
    return settings.save(body)


@app.post("/api/sites/{side}/test")
def test_site(side: str):
    if side not in ("source", "target"):
        raise HTTPException(404)
    s = settings.site(side)
    out = {}
    try:
        cli = source_soap() if side == "source" else target_soap()
        v = cli.call("GetVersionInfoRequest")
        info = v.get("info")
        info = info[0] if isinstance(info, list) else (info or {})
        out["soap"] = {"ok": True, "detail": f"Zimbra {info.get('version', '?')}"}
    except Exception as e:  # noqa: BLE001
        out["soap"] = {"ok": False, "detail": str(e)}
    try:
        cls = ldapops.SourceLdap if side == "source" else ldapops.TargetLdap
        with cls() as l:
            n = len(l.search("(objectClass=zimbraDomain)", ["zimbraDomainName"]))
        out["ldap"] = {"ok": True, "detail": f"bind OK, {n} domaine(s) visibles"}
    except Exception as e:  # noqa: BLE001
        out["ldap"] = {"ok": False, "detail": str(e)}
    try:
        user, pwd = s["imap_admin_user"], s["imap_admin_password"]
        if side == "source":
            conn = imaplib.IMAP4("127.0.0.1", imapproxy.get_proxy().port, timeout=30)
            where = "via le proxy lecture seule"
        else:
            ctx = ssl.create_default_context()
            if not s["verify_tls"]:
                ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
            if s["imap_security"] == "ssl":
                conn = imaplib.IMAP4_SSL(s["host"], int(s["imap_port"]), ssl_context=ctx, timeout=30)
            else:
                conn = imaplib.IMAP4(s["host"], int(s["imap_port"]), timeout=30)
                if s["imap_security"] == "starttls":
                    conn.starttls(ssl_context=ctx)
            where = "direct"
            check_host(s["host"], "IMAP")
        conn.authenticate("PLAIN", lambda _: f"\0{user}\0{pwd}".encode())
        conn.logout()
        out["imap"] = {"ok": True, "detail": f"login admin OK ({where})"}
    except Exception as e:  # noqa: BLE001
        out["imap"] = {"ok": False, "detail": str(e)}
    return out


# --- Vue d'ensemble -------------------------------------------------------------------------------
def _computed_phase(total, done, errors, active):
    if total == 0 or (done == 0 and errors == 0 and active == 0):
        return "none"
    if errors:
        return "error"
    if done >= total:
        return "done"
    return "running"


@app.get("/api/overview")
def overview():
    with session() as s:
        accs = s.scalars(select(Account).where(Account.removed.is_(False), Account.excluded.is_(False))).all()
        dls = s.scalars(select(DList).where(DList.removed.is_(False))).all()
        job_counts = dict(s.execute(select(Job.status, func.count()).group_by(Job.status)).all())
        active_by_kind = dict(s.execute(select(Job.kind, func.count()).where(Job.status.in_(jobs.ACTIVE))
                                        .group_by(Job.kind)).all())
        unread = s.scalar(select(func.count()).select_from(Notification).where(Notification.read.is_(False)))
        unacked = s.scalar(select(func.count()).select_from(Change).where(Change.ack.is_(False)))
    n_acc = len(accs) + len(dls)
    created = sum(a.create_status == "done" for a in accs) + sum(d.create_status == "done" for d in dls)
    cerr = sum(a.create_status == "error" for a in accs) + sum(d.create_status == "error" for d in dls)
    synced = sum(a.initial_done for a in accs)
    serr = sum((not a.initial_done) and (a.mail_status == "error" or a.tgz_status == "error") for a in accs)
    d = sync.delta_overview()
    for k in ("late_accounts", "error_accounts", "pending_accounts", "unknown_accounts"):
        d.pop(k)
    ph = {k: get_phase(k) for k in ("discovery", "config", "test", "services", "surveillance", "cutover")}
    test_status = "done" if testphase.is_validated() else ph["test"]["status"]
    delta_status = ("error" if d["error"] else "running") if d["enabled"] else ("none" if not d["eligible"] else "none")
    phases = [
        {"num": 1, "key": "discovery", "title": "Découverte (lecture seule)", "status": ph["discovery"]["status"],
         "message": ph["discovery"]["message"]},
        {"num": 2, "key": "config", "title": "Réplication de la config", "status": ph["config"]["status"],
         "message": ph["config"]["message"]},
        {"num": 3, "key": "test", "title": "Phase de test", "status": test_status, "message": ph["test"]["message"]},
        {"num": 4, "key": "accounts", "title": "Création des comptes (mdp identique)",
         "status": _computed_phase(n_acc, created, cerr,
                                   active_by_kind.get("create_account", 0) + active_by_kind.get("create_dl", 0)),
         "message": f"{created}/{n_acc} objets créés, {cerr} en erreur"},
        {"num": 5, "key": "initial", "title": "Synchronisation initiale",
         "status": _computed_phase(len(accs), synced, serr, active_by_kind.get("initial_sync", 0)),
         "message": f"{synced}/{len(accs)} comptes synchronisés, {serr} en erreur"},
        {"num": 6, "key": "delta", "title": "Synchronisation delta continue", "status": delta_status,
         "message": (f"{'actif' if d['enabled'] else 'inactif'} — {d['up_to_date']} à jour, "
                     f"{d['pending']} delta nécessaire, {d['late']} en retard, {d['error']} en erreur")},
        {"num": 7, "key": "services", "title": "État des services", "status": ph["services"]["status"],
         "message": ph["services"]["message"]},
        {"num": 8, "key": "surveillance", "title": "Surveillance du site source", "status": ph["surveillance"]["status"],
         "message": ph["surveillance"]["message"] + (f" — {unacked} non traitée(s)" if unacked else "")},
        {"num": 9, "key": "cutover", "title": "Checklist de bascule finale", "status": ph["cutover"]["status"],
         "message": ph["cutover"]["message"]},
    ]
    proxy = imapproxy.get_proxy()
    return {
        "phases": phases,
        "summary": ph["discovery"]["data"].get("summary", {}),
        "delta": d,
        "throttle": throttle.status(),
        "disk": logs.disk_status(),
        "proxy": {**proxy.stats, "port": proxy.port},
        "jobs": {k: job_counts.get(k, 0) for k in ("queued", "running", "retry", "done", "error", "cancelled")},
        "workers": {"configured": settings.tuning()["workers"], "paused": settings.tuning()["paused"]},
        "unread": unread,
        "test_validated": testphase.is_validated(),
        "now": now().isoformat(sep=" "),
    }


# --- Découverte / config ----------------------------------------------------------------------------
@app.post("/api/discovery/run")
def discovery_run():
    jobs.enqueue("discovery", "global", 0, "Découverte du site source", priority=1, max_attempts=3)
    return {"ok": True}


@app.get("/api/discovery")
def discovery_get():
    with session() as s:
        doms = s.scalars(select(Domain).where(Domain.removed.is_(False)).order_by(Domain.name)).all()
        per_dom = dict(s.execute(select(Account.domain, func.count()).where(Account.removed.is_(False))
                                 .group_by(Account.domain)).all())
        size_dom = dict(s.execute(select(Account.domain, func.sum(Account.size_bytes))
                                  .where(Account.removed.is_(False)).group_by(Account.domain)).all())
        special = s.scalars(select(Account).where(Account.removed.is_(False), Account.kind != "user")
                            .order_by(Account.kind, Account.email)).all()
        dls = s.scalars(select(DList).where(DList.removed.is_(False)).order_by(DList.email)).all()
        coses = s.scalars(select(Cos).where(Cos.removed.is_(False)).order_by(Cos.name)).all()
        return {
            "phase": get_phase("discovery"),
            "summary": discovery.summary(),
            "domains": [{"name": d.name, "type": (d.attrs.get("zimbraDomainType") or ["local"])[0],
                         "accounts": per_dom.get(d.name, 0), "size": int(size_dom.get(d.name) or 0),
                         "cfg_status": d.cfg_status} for d in doms],
            "cos": [{"name": c.name, "cfg_status": c.cfg_status} for c in coses],
            "special": [{"id": a.id, "email": a.email, "kind": a.kind, "size": a.size_bytes,
                         "create_status": a.create_status} for a in special],
            "groups": [{"id": d.id, "email": d.email, "dynamic": d.dynamic, "members": len(d.members or []),
                        "create_status": d.create_status, "error": d.create_error} for d in dls],
        }


@app.post("/api/config/replicate")
def config_replicate():
    if get_phase("discovery")["status"] != "done":
        raise HTTPException(400, "Lancer d'abord la découverte (phase 1)")
    jobs.enqueue("config_replicate", "global", 0, "Réplication de la configuration", priority=2, max_attempts=2)
    return {"ok": True}


@app.get("/api/config/report")
def config_report():
    return get_phase("config")


# --- Sélection de comptes / actions de masse -----------------------------------------------------
def _gate(body: dict):
    if get_phase("discovery")["status"] != "done":
        raise HTTPException(400, "Lancer d'abord la découverte (phase 1)")
    if not testphase.is_validated() and not body.get("confirm_untested"):
        raise HTTPException(409, {"code": "test_not_validated",
                                  "message": "La phase de test n'est PAS validée. Un lancement en masse sans test "
                                             "validé est déconseillé. Confirmer pour continuer quand même."})


TARGET_STORE = os.environ.get("ZMIG_TARGET_STORE", "/opt/zimbra/store")


def _target_is_local() -> bool:
    """Vrai si le Zimbra cible tourne sur cette machine (son disque est alors vérifiable ici)."""
    host = settings.site("target")["host"]
    if not host or not os.path.isdir(TARGET_STORE):
        return False
    try:
        ip = socket.gethostbyname(host)
        with socket.socket() as sk:
            sk.bind((ip, 0))  # ne réussit que si l'adresse appartient à cette machine
        return True
    except OSError:
        return False


def _disk_gate(body: dict, accs: list[Account]):
    """Refuse une vague dont le volume dépasse l'espace libre du store Zimbra cible (si local)."""
    if body.get("confirm_disk") or not _target_is_local():
        return
    need = sum(a.size_bytes or 0 for a in accs if not a.initial_done)
    free = shutil.disk_usage(TARGET_STORE).free
    if need * 1.15 > free:  # + index et marge
        raise HTTPException(409, {"code": "target_disk",
                                  "message": f"Espace disque insuffisant sur la cible : la sélection représente "
                                             f"{need / 2**30:.1f} Gio (+15 % d'index), il reste {free / 2**30:.1f} Gio "
                                             f"libres sur {TARGET_STORE}. Zimbra cible s'arrêtera si le disque est plein. "
                                             f"Réduire la vague ou agrandir le disque."})


def _biggest_first(accs: list[Account]) -> list[Account]:
    """Les plus grosses boîtes partent en premier : elles ne traînent plus seules en fin de vague."""
    return sorted(accs, key=lambda a: -(a.size_bytes or 0))


def _select(s, body: dict) -> list[Account]:
    q = select(Account).where(Account.removed.is_(False), Account.excluded.is_(False))
    scope = body.get("scope", "all")
    if scope == "domains":
        q = q.where(Account.domain.in_(body.get("domains") or []))
    elif scope == "accounts":
        return s.scalars(q.where(Account.id.in_(body.get("ids") or []))).all()
    kinds = ["user"]
    if body.get("include_system", True):
        kinds += ["system", "galsync"]
    if body.get("include_resources", True):
        kinds.append("resource")
    return s.scalars(q.where(Account.kind.in_(kinds))).all()


@app.post("/api/actions/create")
def action_create(body: dict = Body(...)):
    _gate(body)
    with session() as s:
        accs = _biggest_first(_select(s, body))
        if body.get("chain_sync"):
            _disk_gate(body, accs)
        items = [dict(kind="create_account", ref_type="account", ref_id=a.id, label=f"Création {a.email}",
                      priority=20, payload={"chain_sync": bool(body.get("chain_sync"))})
                 for a in accs if a.create_status != "done" or body.get("force")]
        if body.get("include_groups", True) and body.get("scope", "all") != "accounts":
            q = select(DList).where(DList.removed.is_(False))
            if body.get("scope") == "domains":
                doms = body.get("domains") or []
                q = q.where(or_(*[DList.email.like(f"%@{d}") for d in doms])) if doms else q.where(False)
            items += [dict(kind="create_dl", ref_type="dl", ref_id=d.id, label=f"Liste {d.email}", priority=30)
                      for d in s.scalars(q).all() if d.create_status != "done" or body.get("force")]
    n = jobs.enqueue_many(items)
    return {"queued": n}


@app.post("/api/actions/initial_sync")
def action_initial(body: dict = Body(...)):
    _gate(body)
    with session() as s:
        accs = _biggest_first(_select(s, body))
        _disk_gate(body, [a for a in accs if a.create_status == "done" and (not a.initial_done or body.get("force"))])
        items = [dict(kind="initial_sync", ref_type="account", ref_id=a.id, label=f"Synchro initiale {a.email}",
                      priority=50) for a in accs if a.create_status == "done" and (not a.initial_done or body.get("force"))]
        skipped = sum(1 for a in accs if a.create_status != "done")
    return {"queued": jobs.enqueue_many(items), "skipped_not_created": skipped}


@app.post("/api/actions/resync_attrs")
def action_resync_attrs(body: dict = Body(...)):
    ids = body.get("ids") or []
    items = [dict(kind="create_account", ref_type="account", ref_id=i, label=f"Resync attributs #{i}",
                  priority=25, payload={"resync_attrs": True}) for i in ids]
    return {"queued": jobs.enqueue_many(items)}


# --- Domaines / comptes ---------------------------------------------------------------------------
@app.get("/api/domains")
def domains():
    with session() as s:
        rows = {}
        for a in s.scalars(select(Account).where(Account.removed.is_(False))).all():
            r = rows.setdefault(a.domain, {"domain": a.domain, "accounts": 0, "created": 0, "create_error": 0,
                                           "synced": 0, "sync_error": 0, "delta_ok": 0, "delta_error": 0,
                                           "size": 0, "excluded": 0})
            r["accounts"] += 1
            r["size"] += a.size_bytes or 0
            r["excluded"] += a.excluded
            r["created"] += a.create_status == "done"
            r["create_error"] += a.create_status == "error"
            r["synced"] += a.initial_done
            r["sync_error"] += (not a.initial_done) and (a.mail_status == "error" or a.tgz_status == "error")
            r["delta_ok"] += a.delta_status == "ok"
            r["delta_error"] += a.delta_status == "error"
        cfg = {d.name: d.cfg_status for d in s.scalars(select(Domain)).all()}
    out = sorted(rows.values(), key=lambda r: r["domain"])
    for r in out:
        r["cfg_status"] = cfg.get(r["domain"], "?")
    return out


def _acc_row(a: Account) -> dict:
    return {"id": a.id, "email": a.email, "domain": a.domain, "kind": a.kind, "size": a.size_bytes,
            "cos": a.cos_name, "status": a.status, "is_new": a.is_new, "is_test": a.is_test,
            "excluded": a.excluded, "create_status": a.create_status, "create_error": a.create_error,
            "mail_status": a.mail_status, "mail_error": a.mail_error, "mail_last_sync": _iso(a.mail_last_sync),
            "tgz_status": a.tgz_status, "tgz_error": a.tgz_error, "tgz_last_sync": _iso(a.tgz_last_sync),
            "initial_done": a.initial_done, "delta_status": a.delta_status, "delta_last_ok": _iso(a.delta_last_ok),
            "delta_failures": a.delta_failures, "delta_error": a.delta_error,
            "msgs_total": a.mail_msgs_total, "bytes_total": (a.mail_bytes_total or 0) + (a.tgz_bytes_total or 0),
            "pwd_synced": bool(a.pwd_injected_fp and a.pwd_injected_fp == a.pwd_fp)}


@app.get("/api/accounts")
def accounts_list(domain: str = "", q: str = "", status: str = "", kind: str = "",
                  page: int = 1, size: int = Query(100, le=1000)):
    with session() as s:
        qq = select(Account).where(Account.removed.is_(False))
        if domain:
            qq = qq.where(Account.domain == domain)
        if q:
            qq = qq.where(Account.email.contains(q.lower()))
        if kind:
            qq = qq.where(Account.kind == kind)
        cls = sync.delta_classes(s) if status in ("delta_late", "delta_needed") else {"late": [], "pending": []}
        f = {
            "not_created": Account.create_status != "done",
            "create_error": Account.create_status == "error",
            "synced": Account.initial_done.is_(True),
            "not_synced": Account.initial_done.is_(False),
            "sync_error": or_(Account.mail_status == "error", Account.tgz_status == "error"),
            "delta_error": Account.delta_status == "error",
            "delta_late": Account.id.in_([a.id for a in cls["late"]] or [-1]),
            "delta_needed": Account.id.in_([a.id for a in cls["pending"]] or [-1]),
            "new": Account.is_new.is_(True),
            "test": Account.is_test.is_(True),
            "excluded": Account.excluded.is_(True),
        }.get(status)
        if f is not None:
            qq = qq.where(f)
        total = s.scalar(select(func.count()).select_from(qq.subquery()))
        rows = s.scalars(qq.order_by(Account.domain, Account.email).offset((page - 1) * size).limit(size)).all()
        return {"total": total, "page": page, "size": size, "rows": [_acc_row(a) for a in rows]}


@app.get("/api/accounts/{aid}")
def account_detail(aid: int):
    with session() as s:
        a = s.get(Account, aid)
        if not a:
            raise HTTPException(404)
        row = _acc_row(a)
        row["aliases"] = [x.email for x in s.scalars(select(Alias).where(Alias.target_name == a.email)).all()]
        row["jobs"] = [{"id": j.id, "kind": j.kind, "status": j.status, "attempts": j.attempts,
                        "error": j.last_error, "created": _iso(j.created_at), "finished": _iso(j.finished_at)}
                       for j in s.scalars(select(Job).where(Job.ref_type == "account", Job.ref_id == aid)
                                          .order_by(Job.id.desc()).limit(30)).all()]
        st = s.get(MailboxState, aid)
        row["mailbox_state"] = None if not st else {
            "src_mail": st.src_mail, "src_other": st.src_other, "checked_at": _iso(st.checked_at),
            "check_error": st.check_error, "synced_mail": st.synced_mail, "synced_other": st.synced_other,
            "synced_at": _iso(st.synced_at), "pending": detect.is_pending(st), "pending_since": _iso(st.pending_since)}
    row["log"] = logs.tail(logs.account_log_path(row["email"]), 100_000)
    d = logs.imapsync_log_dir(row["email"])
    row["imapsync_logs"] = sorted(os.listdir(d), reverse=True)[:50] if os.path.isdir(d) else []
    return row


@app.get("/api/accounts/{aid}/imapsync_log", response_class=PlainTextResponse)
def imapsync_log(aid: int, file: str):
    with session() as s:
        a = s.get(Account, aid)
        if not a:
            raise HTTPException(404)
        email = a.email
    d = logs.imapsync_log_dir(email)
    if file not in os.listdir(d):
        raise HTTPException(404)
    return logs.tail(os.path.join(d, file), 500_000)


@app.post("/api/accounts/{aid}/exclude")
def account_exclude(aid: int, body: dict = Body(...)):
    with session() as s:
        s.get(Account, aid).excluded = bool(body.get("excluded"))
    return {"ok": True}


@app.post("/api/accounts/{aid}/sync_now")
def account_sync_now(aid: int):
    with session() as s:
        a = s.get(Account, aid)
        kind = "delta_sync" if a.initial_done else "initial_sync"
        label = f"{'Delta' if a.initial_done else 'Synchro initiale'} {a.email}"
    return {"queued": jobs.enqueue(kind, "account", aid, label, priority=40,
                                   max_attempts=1 if kind == "delta_sync" else None)}


# --- Phase de test ----------------------------------------------------------------------------------
@app.get("/api/test")
def test_get():
    with session() as s:
        accs = [_acc_row(a) for a in s.scalars(select(Account).where(Account.is_test.is_(True))).all()]
    return {"phase": get_phase("test"), "accounts": accs, "validated": testphase.is_validated()}


@app.post("/api/test/select")
def test_select(body: dict = Body(...)):
    try:
        testphase.set_test_accounts([int(i) for i in body.get("ids", [])])
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    return {"ok": True}


@app.post("/api/test/run")
def test_run():
    try:
        return {"queued": testphase.run_test()}
    except ValueError as e:
        raise HTTPException(400, str(e)) from None


@app.post("/api/test/check")
def test_check():
    return testphase.checklist()


@app.post("/api/test/login")
def test_login(body: dict = Body(...)):
    try:
        return {"ok": testphase.login_test(int(body["account_id"]), body.get("password", ""))}
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, f"Test de login impossible : {e}") from None


@app.post("/api/test/validate")
def test_validate(body: dict = Body(...)):
    testphase.validate(bool(body.get("ok")), body.get("note", ""))
    return {"ok": True}


# --- Delta ------------------------------------------------------------------------------------------
@app.get("/api/delta")
def delta_get():
    return sync.delta_overview()


@app.post("/api/delta")
def delta_set(body: dict = Body(...)):
    patch = {k: body[k] for k in ("delta_enabled", "delta_interval_s", "detect_enabled", "detect_interval_s")
             if k in body}
    settings.save({"tuning": patch})
    if "delta_enabled" in patch:
        notify("info", "delta", f"Synchronisation delta {'activée' if settings.tuning()['delta_enabled'] else 'désactivée'}")
    return sync.delta_overview()


@app.post("/api/delta/run")
def delta_run():
    threading.Thread(target=scheduler.delta_tick, daemon=True).start()
    return {"ok": True}


@app.post("/api/delta/detect")
def delta_detect(body: dict = Body(default={})):
    """Relevé immédiat de l'état source (tous les comptes, ou ceux de « ids ») — lecture seule."""
    ids = body.get("ids")
    if ids:
        return detect.run_detection([int(i) for i in ids])
    if detect.STATUS["running"]:
        return {"already_running": True}
    threading.Thread(target=scheduler._guarded, args=("detect", scheduler.detect_tick), daemon=True).start()
    return {"started": True}


@app.post("/api/delta/run_pending")
def delta_run_pending():
    """Delta tout de suite pour chaque compte où un changement a été détecté (même si le delta auto est inactif)."""
    with session() as s:
        items = [dict(kind="delta_sync", ref_type="account", ref_id=a.id, label=f"Delta {a.email}",
                      priority=40, max_attempts=1) for a in sync.delta_classes(s)["pending"]]
    return {"queued": jobs.enqueue_many(items) if items else 0}


# --- Migration automatique / rapport / vérification -------------------------------------------------
@app.get("/api/autopilot")
def autopilot_get():
    return autopilot.progress()


@app.post("/api/autopilot/start")
def autopilot_start(body: dict = Body(...)):
    _gate(body)
    if autopilot.state()["status"] == "running":
        raise HTTPException(409, "La migration automatique est déjà en cours")
    opts = {k: bool(body[k]) for k in ("include_system", "include_resources", "include_groups", "enable_delta",
                                       "verify") if k in body}
    autopilot.start(body.get("domains") or None, body.get("order", "small_first"), opts)
    return autopilot.progress()


@app.post("/api/autopilot/stop")
def autopilot_stop():
    autopilot.stop()
    return autopilot.progress()


@app.get("/api/report")
def report():
    p = autopilot.progress()
    with session() as s:
        rows = s.execute(select(Account, verify.AccountCheck).join(
            verify.AccountCheck, verify.AccountCheck.account_id == Account.id)
            .where(Account.removed.is_(False), verify.AccountCheck.ok.is_not(True))).all()
        problems = [{"id": a.id, "email": a.email, "domain": a.domain, "checked_at": _iso(c.checked_at),
                     "ok": c.ok, "src": c.src_total, "tgt": c.tgt_total, "gaps": c.gaps, "error": c.error}
                    for a, c in rows]
        errs = s.scalars(select(Account).where(Account.removed.is_(False), Account.excluded.is_(False),
                                               Account.initial_done.is_(False), or_(
            Account.create_status == "error", Account.mail_status == "error", Account.tgz_status == "error"))).all()
        errors = [{"id": a.id, "email": a.email, "domain": a.domain,
                   "error": a.create_error or a.mail_error or a.tgz_error} for a in errs]
    return {**p, "problems": sorted(problems, key=lambda x: x["email"]), "errors": errors}


@app.post("/api/verify")
def verify_run(body: dict = Body(default={})):
    """Vérification de complétude (lecture seule sur la source) des comptes migrés, en tâche de fond."""
    with session() as s:
        ids = [int(i) for i in body["ids"]] if body.get("ids") else verify.migrated_ids(s, body.get("domains"))
    threading.Thread(target=verify.run, args=(ids,), daemon=True).start()
    return {"started": len(ids)}


# --- Services / surveillance ------------------------------------------------------------------------
@app.get("/api/services")
def services_get():
    return get_phase("services")


@app.post("/api/services/check")
def services_check():
    services.run_services_check()
    return get_phase("services")


@app.post("/api/surveillance/run")
def surveillance_run():
    threading.Thread(target=scheduler._guarded, args=("surveillance", discovery.run_surveillance), daemon=True).start()
    return {"ok": True}


@app.get("/api/changes")
def changes(only_open: bool = False, limit: int = 500):
    with session() as s:
        q = select(Change)
        if only_open:
            q = q.where(Change.ack.is_(False))
        return [{"id": c.id, "ts": _iso(c.ts), "kind": c.kind, "obj_type": c.obj_type, "obj_name": c.obj_name,
                 "details": c.details, "ack": c.ack} for c in s.scalars(q.order_by(Change.id.desc()).limit(limit)).all()]


@app.post("/api/changes/ack")
def changes_ack(body: dict = Body(...)):
    with session() as s:
        q = update(Change)
        if not body.get("all"):
            q = q.where(Change.id.in_(body.get("ids") or []))
        s.execute(q.values(ack=True))
    return {"ok": True}


@app.post("/api/surveillance/include_new")
def include_new(body: dict = Body(default={})):
    with session() as s:
        accs = s.scalars(select(Account).where(Account.is_new.is_(True), Account.removed.is_(False),
                                               Account.create_status != "done")).all()
        items = [dict(kind="create_account", ref_type="account", ref_id=a.id, label=f"Création {a.email}",
                      priority=20, payload={"chain_sync": True}) for a in accs]
        dls = s.scalars(select(DList).where(DList.removed.is_(False), DList.create_status != "done")).all()
        items += [dict(kind="create_dl", ref_type="dl", ref_id=d.id, label=f"Liste {d.email}", priority=30)
                  for d in dls]
    return {"queued": jobs.enqueue_many(items)}


# --- Bascule ------------------------------------------------------------------------------------------
@app.get("/api/cutover")
def cutover_get():
    return cutover.state()


@app.post("/api/cutover/manual")
def cutover_manual(body: dict = Body(...)):
    cutover.set_manual(body["key"], bool(body.get("done")))
    return cutover.state()


@app.post("/api/cutover/apply_status")
def cutover_apply_status():
    """Réapplique sur la cible le statut source des comptes non actifs (à faire APRÈS le dernier delta)."""
    with session() as s:
        accs = s.scalars(select(Account).where(Account.removed.is_(False), Account.create_status == "done",
                                               Account.status.is_not(None), Account.status != "active")).all()
        items = [dict(kind="apply_status", ref_type="account", ref_id=a.id,
                      label=f"Statut {a.status} : {a.email}", priority=5) for a in accs]
    return {"queued": jobs.enqueue_many(items)}


@app.post("/api/cutover/sample")
def cutover_sample():
    jobs.enqueue("sample_check", "global", 0, "Comparaison sur échantillon", priority=5, max_attempts=1)
    return {"ok": True}


# --- Notifications / jobs ------------------------------------------------------------------------------
@app.get("/api/notifications")
def notifications(unread: bool = False, limit: int = 300):
    with session() as s:
        q = select(Notification)
        if unread:
            q = q.where(Notification.read.is_(False))
        return [{"id": n.id, "ts": _iso(n.ts), "level": n.level, "category": n.category, "title": n.title,
                 "message": n.message, "read": n.read}
                for n in s.scalars(q.order_by(Notification.id.desc()).limit(limit)).all()]


@app.post("/api/notifications/read")
def notifications_read(body: dict = Body(...)):
    with session() as s:
        q = update(Notification)
        if not body.get("all"):
            q = q.where(Notification.id.in_(body.get("ids") or []))
        s.execute(q.values(read=True))
    return {"ok": True}


@app.post("/api/notifications/test")
def notifications_test():
    test_push()
    return {"ok": True}


@app.get("/api/jobs")
def jobs_list(status: str = "", kind: str = "", limit: int = 300):
    with session() as s:
        q = select(Job)
        if status:
            q = q.where(Job.status == status)
        if kind:
            q = q.where(Job.kind == kind)
        return [{"id": j.id, "kind": j.kind, "label": j.label, "status": j.status, "priority": j.priority,
                 "attempts": j.attempts, "max_attempts": j.max_attempts, "next_run_at": _iso(j.next_run_at),
                 "error": j.last_error, "created": _iso(j.created_at), "started": _iso(j.started_at),
                 "finished": _iso(j.finished_at)}
                for j in s.scalars(q.order_by(Job.id.desc()).limit(limit)).all()]


@app.post("/api/jobs/retry")
def jobs_retry(body: dict = Body(...)):
    with session() as s:
        q = update(Job).where(Job.status == "error")
        if body.get("ids"):
            q = q.where(Job.id.in_(body["ids"]))
        if body.get("kind"):
            q = q.where(Job.kind == body["kind"])
        r = s.execute(q.values(status="queued", attempts=0, next_run_at=now(), finished_at=None))
    return {"requeued": r.rowcount}


@app.post("/api/jobs/cancel")
def jobs_cancel(body: dict = Body(...)):
    with session() as s:
        q = update(Job).where(Job.status.in_(("queued", "retry")))
        if body.get("kind"):
            q = q.where(Job.kind == body["kind"])
        r = s.execute(q.values(status="cancelled", finished_at=now()))
    return {"cancelled": r.rowcount}


@app.post("/api/jobs/pause")
def jobs_pause(body: dict = Body(...)):
    settings.save({"tuning": {"paused": bool(body.get("paused"))}})
    return {"paused": settings.tuning()["paused"]}
