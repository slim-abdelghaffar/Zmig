"""Configuration (sites source/cible, réglages) stockée en base, secrets chiffrés (Fernet)."""
import copy
import os
import threading

from cryptography.fernet import Fernet, InvalidToken

from .db import ZMIG_HOME, Setting, session

KEY_FILE = os.path.join(ZMIG_HOME, ".secret.key")
SECRET_KEYS = {"admin_password", "imap_admin_password", "ldap_password", "smtp_password"}
MASK = "********"

SITE_DEFAULTS = {
    "host": "",
    "soap_port": 7071,
    "admin_user": "",
    "admin_password": "",
    "verify_tls": False,
    "imap_port": 993,
    "imap_security": "ssl",          # ssl | starttls | none
    "imap_admin_user": "",            # vide = admin_user
    "imap_admin_password": "",        # vide = admin_password
    "ldap_url": "",                   # vide = ldap://<host>:389
    "ldap_starttls": True,
    "ldap_bind_dn": "uid=zimbra,cn=admins,cn=zimbra",
    "ldap_password": "",
    "ldap_base": "",
    "mail_port": 443,                 # port HTTPS utilisateur (test de login webmail, cible uniquement)
}

TUNING_DEFAULTS = {
    "storage_dir": os.path.join(ZMIG_HOME, "storage"),   # à pointer vers les 4,5 To réservés
    "reserved_bytes": 4_500_000_000_000,
    "disk_alert_pct": 10,
    "workers": 8,
    "paused": False,
    "max_attempts": 5,
    # Throttling des connexions vers la source
    "imap_max_normal": 12,
    "imap_max_cutover": 40,
    "rest_max_normal": 3,
    "rest_max_cutover": 10,
    "cutover_mode": "auto",           # auto | on | off
    "cutover_start": "FRI 18:00",
    "cutover_end": "MON 08:00",
    # Synchronisation
    "delta_enabled": False,
    "delta_interval_s": 60,
    # Détection des comptes à synchroniser (GetFolderRequest en lecture sur la source)
    "detect_enabled": True,
    "detect_interval_s": 60,
    "detect_parallel": 6,
    "delta_sweep_min": 60,            # delta de sécurité même sans changement détecté
    # Migration automatique domaine par domaine
    "autopilot_min_free_gb": 15,      # sous ce seuil : plus de nouveau domaine, workers en pause
    "autopilot_disk_factor": 1.3,     # place prévue = taille source x facteur (index, journaux)
    "tgz_delta_interval_s": 60,
    "tgz_overlap_hours": 3,
    "tgz_full_every_h": 24,
    "tgz_types": "contact,appointment,task,document",   # document = porte-documents (Briefcase)
    "tgz_resolve_initial": "skip",
    "tgz_resolve_delta": "modify",
    "lag_threshold_min": 10,
    "imapsync_exclude": r"^(Contacts|Emailed Contacts|Calendar|Tasks|Briefcase)(/|$)",
    "imapsync_extra_args": "",
    "imapsync_split_min_gb": 3,       # boîte >= N Gio : synchro initiale découpée (0 = jamais)
    "imapsync_split_parts": 4,        # nombre d'imapsync en parallèle pour une grosse boîte (2-8)
    "imapsync_timeout_initial_h": 24,
    "imapsync_timeout_delta_min": 60,
    "sync_system_accounts": True,
    # Création des comptes
    "preserve_zimbra_ids": True,
    "copy_identities_signatures": True,
    "auto_reinject_password": True,
    "align_existing_cos": False,
    "config_attr_whitelist": "zimbraMtaMaxMessageSize\nzimbraFileUploadMaxSize\nzimbraMailContentMaxSize\n"
                             "zimbraMtaBlockedExtension\nzimbraMtaBlockedExtensionWarnRecipient\n"
                             "zimbraSmtpSendAddOriginatingIP\nzimbraSpamKillPercent\nzimbraSpamTagPercent\n"
                             "zimbraSpamSubjectTag\nzimbraMailPurgeSystemPolicy",
    "server_attr_whitelist": "zimbraMtaMaxMessageSize\nzimbraFileUploadMaxSize\nzimbraMailContentMaxSize",
    # Surveillance / services / notifications
    "surveillance_interval_s": 60,
    "services_interval_s": 60,
    "delta_summary_interval_min": 5,
    "volatile_attrs": "zimbraLastLogonTimestamp\nzimbraAuthTokens\nzimbraAuthTokenValidityValue\n"
                      "zimbraCsrfTokenData\nzimbraPasswordLockoutFailureTime\nzimbraPasswordLockoutLockedTime\n"
                      "zimbraLastPurgeTime\nzimbraGalLastSuccessfulSyncTimestamp\nzimbraGalLastFailedSyncTimestamp\n"
                      "zimbraDataSourceLastSync\nzimbraDomainAggregateQuotaLastUsage\nzimbraMailboxLocator\n"
                      "zimbraPasswordModifiedTime\nzimbraPref*\nzimbraZimletUserProperties\nzimbraMobile*\n"
                      "zimbraNetworkRealtimeActivation\nzimbraFeatureActualUsageCount",
    "sample_size": 10,
    "sample_tolerance": 0,
}

NOTIFY_DEFAULTS = {
    "webhook_url": "",
    "smtp_host": "",
    "smtp_port": 25,
    "smtp_starttls": False,
    "smtp_user": "",
    "smtp_password": "",
    "smtp_from": "",
    "smtp_to": "",
}

DEFAULTS = {
    "source": dict(SITE_DEFAULTS),
    "target": dict(SITE_DEFAULTS),
    "tuning": dict(TUNING_DEFAULTS),
    "notify": dict(NOTIFY_DEFAULTS),
}

_lock = threading.RLock()
_cache: dict | None = None
_version = 0


def _fernet() -> Fernet:
    if not os.path.exists(KEY_FILE):
        fd = os.open(KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(Fernet.generate_key())
    with open(KEY_FILE, "rb") as f:
        return Fernet(f.read().strip())


def _decrypt(v: str) -> str:
    if not v:
        return ""
    try:
        return _fernet().decrypt(v.encode()).decode()
    except InvalidToken:
        return ""


def _coerce(default, value):
    if isinstance(default, bool):
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "on", "yes", "oui")
        return bool(value)
    if isinstance(default, int):
        return int(float(value))
    if isinstance(default, float):
        return float(value)
    return "" if value is None else str(value)


def _load() -> dict:
    with session() as s:
        row = s.get(Setting, "config")
        stored = copy.deepcopy(row.value) if row else {}
    cfg = copy.deepcopy(DEFAULTS)
    for section, defaults in DEFAULTS.items():
        for k in defaults:
            if k in (stored.get(section) or {}):
                v = stored[section][k]
                cfg[section][k] = _decrypt(v) if k in SECRET_KEYS else v
    return cfg


def get() -> dict:
    """Configuration déchiffrée (ne pas modifier le dict retourné)."""
    global _cache
    with _lock:
        if _cache is None:
            _cache = _load()
        return _cache


def version() -> int:
    return _version


def site(side: str) -> dict:
    s = dict(get()[side])
    s["imap_admin_user"] = s["imap_admin_user"] or s["admin_user"]
    s["imap_admin_password"] = s["imap_admin_password"] or s["admin_password"]
    if not s["ldap_url"] and s["host"]:
        s["ldap_url"] = f"ldap://{s['host']}:389"
    return s


def tuning() -> dict:
    return get()["tuning"]


def notify_cfg() -> dict:
    return get()["notify"]


def public() -> dict:
    """Copie pour l'interface : secrets masqués."""
    cfg = copy.deepcopy(get())
    for section in cfg.values():
        for k in list(section):
            if k in SECRET_KEYS:
                section[k] = MASK if section[k] else ""
    return cfg


def save(patch: dict) -> dict:
    global _cache, _version
    with _lock:
        with session() as s:
            row = s.get(Setting, "config")
            stored = copy.deepcopy(row.value) if row else {}
            for section, values in (patch or {}).items():
                if section not in DEFAULTS or not isinstance(values, dict):
                    continue
                sec = stored.setdefault(section, {})
                for k, v in values.items():
                    if k not in DEFAULTS[section]:
                        continue
                    if k in SECRET_KEYS:
                        if v in (None, "", MASK):
                            continue  # inchangé
                        sec[k] = _fernet().encrypt(str(v).encode()).decode()
                    else:
                        sec[k] = _coerce(DEFAULTS[section][k], v)
            if row:
                row.value = stored
            else:
                s.add(Setting(key="config", value=stored))
        _cache = None
        _version += 1
    return public()


def lines(value: str) -> list[str]:
    return [x.strip() for x in (value or "").splitlines() if x.strip()]
