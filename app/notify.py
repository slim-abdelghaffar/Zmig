"""Notifications centralisées : flux horodaté dans le dashboard + webhook / e-mail pour le critique."""
import logging
import smtplib
import threading
import time
from email.message import EmailMessage

import httpx

from . import settings
from .db import Notification, now, session
from .safety import check_host

log = logging.getLogger("zmig.notify")
_dedup: dict[str, float] = {}
_lk = threading.Lock()


def notify(level: str, category: str, title: str, message: str = "",
           push: bool | None = None, dedup_key: str | None = None, cooldown: int = 0):
    """level: info|success|warning|critical. push=None => push seulement si critical."""
    if dedup_key:
        with _lk:
            last = _dedup.get(dedup_key)
            if last and time.time() - last < cooldown:
                return
            _dedup[dedup_key] = time.time()
    with session() as s:
        s.add(Notification(ts=now(), level=level, category=category, title=title[:400], message=message))
    log.info("[%s] %s %s", level, title, message[:200])
    if push is None:
        push = level == "critical"
    if push:
        threading.Thread(target=_push, args=(level, title, message), daemon=True).start()


def _push(level: str, title: str, message: str):
    n = settings.notify_cfg()
    text = f"[ZMIG][{level.upper()}] {title}\n{message}".strip()
    if n["webhook_url"]:
        try:
            check_host(n["webhook_url"], "WEBHOOK")
            # {"text": ...} est accepté par Slack et par les webhooks entrants Teams.
            httpx.post(n["webhook_url"], json={"text": text}, timeout=15)
        except Exception as e:  # noqa: BLE001
            log.warning("webhook en échec : %s", e)
    if n["smtp_host"] and n["smtp_to"]:
        try:
            check_host(n["smtp_host"], "SMTP")
            msg = EmailMessage()
            msg["Subject"] = f"[ZMIG][{level.upper()}] {title}"
            msg["From"] = n["smtp_from"] or "zmig@localhost"
            msg["To"] = n["smtp_to"]
            msg.set_content(text)
            with smtplib.SMTP(n["smtp_host"], int(n["smtp_port"]), timeout=20) as smtp:
                if n["smtp_starttls"]:
                    smtp.starttls()
                if n["smtp_user"]:
                    smtp.login(n["smtp_user"], n["smtp_password"])
                smtp.send_message(msg)
        except Exception as e:  # noqa: BLE001
            log.warning("e-mail de notification en échec : %s", e)


def test_push():
    _push("info", "Test de notification", "Si vous lisez ceci, le canal fonctionne.")
