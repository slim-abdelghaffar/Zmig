"""Orchestrateur : file de jobs en base, pool de workers configurable, retry automatique."""
import datetime as dt
import logging
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import select, update

from . import settings
from .db import Account, Job, now, session
from .logs import account_log
from .safety import PermanentError

log = logging.getLogger("zmig.jobs")
HANDLERS: dict = {}
FAIL_HOOKS: dict = {}
ACTIVE = ("queued", "retry", "running")
_enqueue_lock = threading.Lock()


def handler(kind: str, on_fail=None):
    def deco(fn):
        HANDLERS[kind] = fn
        if on_fail:
            FAIL_HOOKS[kind] = on_fail
        return fn
    return deco


class JobContext:
    def __init__(self, job: Job):
        self.job_id = job.id
        self.kind = job.kind
        self.ref_type = job.ref_type
        self.ref_id = job.ref_id
        self.payload = job.payload or {}
        self.attempt = job.attempts
        self.label = job.label
        self._email = None
        if job.ref_type == "account" and job.ref_id:
            with session() as s:
                a = s.get(Account, job.ref_id)
                self._email = a.email if a else None

    def log(self, msg: str):
        log.info("[job %s %s] %s", self.job_id, self.kind, msg)
        if self._email:
            account_log(self._email, f"[{self.kind}#{self.job_id}] {msg}")


def enqueue_many(items: list[dict], dedupe: bool = True) -> int:
    """items: dicts {kind, ref_type, ref_id, label, payload, priority, max_attempts}."""
    n = 0
    default_max = settings.tuning()["max_attempts"]
    with _enqueue_lock, session() as s:
        active = set()
        if dedupe:
            for k, rt, rid in s.execute(select(Job.kind, Job.ref_type, Job.ref_id)
                                        .where(Job.status.in_(ACTIVE))):
                active.add((k, rt, rid))
        for it in items:
            key = (it["kind"], it.get("ref_type"), it.get("ref_id"))
            if dedupe and it.get("ref_id") is not None and key in active:
                continue
            s.add(Job(kind=it["kind"], ref_type=it.get("ref_type"), ref_id=it.get("ref_id"),
                      label=it.get("label", "")[:400], status="queued",
                      priority=it.get("priority", 100), attempts=0,
                      max_attempts=it.get("max_attempts") or default_max,
                      next_run_at=now(), payload=it.get("payload") or {}, created_at=now()))
            active.add(key)
            n += 1
    return n


def enqueue(kind, ref_type=None, ref_id=None, label="", payload=None, priority=100,
            max_attempts=None, dedupe=True) -> int:
    return enqueue_many([dict(kind=kind, ref_type=ref_type, ref_id=ref_id, label=label,
                              payload=payload, priority=priority, max_attempts=max_attempts)], dedupe)


def active_count(kind: str, exclude_id: int | None = None) -> int:
    with session() as s:
        q = select(Job.id).where(Job.kind == kind, Job.status.in_(ACTIVE))
        if exclude_id:
            q = q.where(Job.id != exclude_id)
        return len(s.scalars(q).all())


class Orchestrator:
    def __init__(self):
        self.pool = ThreadPoolExecutor(max_workers=256, thread_name_prefix="zmig-worker")
        self.running: dict[int, object] = {}
        self._stop = threading.Event()
        self._lk = threading.Lock()

    def start(self):
        with session() as s:  # reprise après redémarrage : les jobs "running" sont rejoués
            s.execute(update(Job).where(Job.status == "running")
                      .values(status="retry", next_run_at=now(), last_error="Interrompu (redémarrage)"))
        threading.Thread(target=self._loop, name="zmig-orchestrator", daemon=True).start()
        return self

    def stop(self):
        self._stop.set()

    def _loop(self):
        while not self._stop.is_set():
            try:
                t = settings.tuning()
                if not t["paused"]:
                    while len(self.running) < max(1, int(t["workers"])):
                        jid = self._claim()
                        if jid is None:
                            break
                        with self._lk:
                            self.running[jid] = self.pool.submit(self._run, jid)
            except Exception:  # noqa: BLE001
                log.exception("boucle orchestrateur")
            self._stop.wait(0.5)

    def _claim(self) -> int | None:
        with session() as s:
            j = s.scalars(select(Job).where(Job.status.in_(("queued", "retry")),
                                            Job.next_run_at <= now())
                          .order_by(Job.priority, Job.id).limit(1)).first()
            if not j:
                return None
            j.status = "running"
            j.started_at = now()
            j.attempts += 1
            return j.id

    def _run(self, jid: int):
        ctx = None
        try:
            with session() as s:
                job = s.get(Job, jid)
                ctx = JobContext(job)
            fn = HANDLERS.get(ctx.kind)
            if not fn:
                raise PermanentError(f"type de job inconnu : {ctx.kind}")
            result = fn(ctx) or {}
            with session() as s:
                j = s.get(Job, jid)
                j.status, j.finished_at, j.result, j.last_error = "done", now(), result, None
        except Exception as e:  # noqa: BLE001
            perm = isinstance(e, PermanentError)
            msg = f"{type(e).__name__}: {e}"
            log.warning("job %s en échec : %s", jid, msg)
            log.debug(traceback.format_exc())
            final = False
            with session() as s:
                j = s.get(Job, jid)
                j.last_error = msg[:4000]
                if not perm and j.attempts < j.max_attempts:
                    delay = min(900, 30 * 2 ** (j.attempts - 1))
                    j.status = "retry"
                    j.next_run_at = now() + dt.timedelta(seconds=delay)
                    if ctx:
                        ctx.log(f"ÉCHEC tentative {j.attempts}/{j.max_attempts} : {msg} — nouvel essai dans {delay}s")
                else:
                    j.status, j.finished_at = "error", now()
                    final = True
                    if ctx:
                        ctx.log(f"ÉCHEC définitif : {msg}")
            if final and ctx and ctx.kind in FAIL_HOOKS:
                try:
                    FAIL_HOOKS[ctx.kind](ctx, e)
                except Exception:  # noqa: BLE001
                    log.exception("hook d'échec")
        finally:
            with self._lk:
                self.running.pop(jid, None)


ORCH: Orchestrator | None = None
