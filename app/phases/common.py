from ..db import PhaseState, now, session


def set_phase(key: str, status: str | None = None, message: str | None = None, data: dict | None = None,
              merge: bool = True):
    with session() as s:
        p = s.get(PhaseState, key)
        if not p:
            p = PhaseState(key=key, status="none", message="", data={})
            s.add(p)
        if status is not None:
            p.status = status
        if message is not None:
            p.message = message
        if data is not None:
            p.data = {**(p.data or {}), **data} if merge else data
        p.updated_at = now()


def get_phase(key: str) -> dict:
    with session() as s:
        p = s.get(PhaseState, key)
        if not p:
            return {"key": key, "status": "none", "message": "", "data": {}, "updated_at": None}
        return {"key": key, "status": p.status, "message": p.message, "data": p.data or {},
                "updated_at": p.updated_at.isoformat(sep=" ") if p.updated_at else None}


def human_bytes(n: float) -> str:
    for unit in ("o", "Ko", "Mo", "Go", "To"):
        if abs(n) < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} Po"
