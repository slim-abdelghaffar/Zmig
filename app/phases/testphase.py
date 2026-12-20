"""Phase 3 : test obligatoire sur 2-3 comptes avant tout lancement en masse."""
from sqlalchemy import select, update

from .. import ldapops, settings
from ..clients import target_soap
from ..db import Account, now, session
from ..jobs import active_count, enqueue_many, handler
from ..notify import notify
from .accounts import create_account_impl
from .common import get_phase, set_phase
from .sync import compare_counts, initial_sync_impl

MAX_TEST = 5


def set_test_accounts(ids: list[int]):
    if not 1 <= len(ids) <= MAX_TEST:
        raise ValueError(f"Sélectionner entre 1 et {MAX_TEST} comptes de test (2-3 recommandés)")
    with session() as s:
        s.execute(update(Account).values(is_test=False))
        s.execute(update(Account).where(Account.id.in_(ids)).values(is_test=True))
    set_phase("test", "none", f"{len(ids)} compte(s) de test sélectionné(s)", {"validated": False, "logins": {}})


def run_test():
    with session() as s:
        accs = s.scalars(select(Account).where(Account.is_test.is_(True))).all()
        items = [dict(kind="test_pipeline", ref_type="account", ref_id=a.id, label=f"Test {a.email}",
                      priority=10, max_attempts=2) for a in accs]
    if not items:
        raise ValueError("Aucun compte de test sélectionné")
    set_phase("test", "running", "Test en cours : création + mot de passe + synchro initiale", {"validated": False})
    return enqueue_many(items)


def _on_test_fail(ctx, e):
    notify("critical", "test", f"Phase de test : échec pour {ctx.label}", str(e), push=True)
    set_phase("test", "error", f"Échec : {ctx.label} — {e}")


@handler("test_pipeline", on_fail=_on_test_fail)
def test_pipeline_job(ctx):
    r1 = create_account_impl(ctx, ctx.ref_id)
    r2 = initial_sync_impl(ctx, ctx.ref_id)
    if active_count("test_pipeline", exclude_id=ctx.job_id) == 0:
        if get_phase("test")["status"] != "error":
            set_phase("test", "running", "Synchronisation de test terminée : vérifier la checklist puis valider")
        notify("info", "test", "Comptes de test synchronisés", "Vérifiez la checklist de validation puis validez.")
    return {"create": r1, "sync": r2}


def checklist() -> list[dict]:
    """Vérifications pour chaque compte de test (lecture seule côté source)."""
    out = []
    logins = get_phase("test")["data"].get("logins", {})
    with session() as s:
        accs = [(a.id, a.email, a.zimbra_id, a.target_id, a.create_status, a.initial_done, a.mail_error,
                 a.tgz_error) for a in s.scalars(select(Account).where(Account.is_test.is_(True))).all()]
    for aid, email, zid, tid, cst, done, merr, terr in accs:
        row = {"id": aid, "email": email, "created": cst == "done", "initial_done": done,
               "errors": [x for x in (merr, terr) if x], "login_target": logins.get(email)}
        try:
            if tid:
                with ldapops.SourceLdap() as sl:
                    h1 = sl.password_hash(zid)
                with ldapops.TargetLdap() as tl:
                    h2 = tl.password_hash(tid)
                row["password_identical"] = bool(h1) and h1 == h2
        except Exception as e:  # noqa: BLE001
            row["password_identical"] = None
            row["errors"].append(f"LDAP : {e}")
        try:
            if cst == "done":
                row["counts"] = compare_counts(email)
        except Exception as e:  # noqa: BLE001
            row["errors"].append(f"comptage : {e}")
        out.append(row)
    set_phase("test", data={"last_check": now().isoformat(sep=" ")})
    return out


def login_test(account_id: int, password: str) -> bool:
    """Connexion utilisateur sur la CIBLE uniquement (jamais sur la source : un login source
    modifierait des compteurs/horodatages)."""
    with session() as s:
        email = s.get(Account, account_id).email
    ok = target_soap().user_login(email, password, settings.site("target")["mail_port"])
    logins = dict(get_phase("test")["data"].get("logins", {}))
    logins[email] = ok
    set_phase("test", data={"logins": logins})
    return ok


def validate(ok: bool, note: str = ""):
    if ok:
        set_phase("test", "done", f"Phase de test VALIDÉE manuellement le {now():%d/%m %H:%M}. {note}".strip(),
                  {"validated": True, "validated_at": now().isoformat(sep=" ")})
        notify("success", "test", "Phase de test validée", note, push=True)
    else:
        set_phase("test", "error", f"Phase de test marquée KO : {note}", {"validated": False})
        notify("critical", "test", "Phase de test KO", note, push=True)


def is_validated() -> bool:
    return bool(get_phase("test")["data"].get("validated"))
