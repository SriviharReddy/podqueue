import secrets
import time
import threading
from fastapi import APIRouter, Request, HTTPException, status
from pydantic import BaseModel
from podqueue.config import settings

router = APIRouter(prefix="/api")

_LOGIN_MAX_ATTEMPTS = 5
_LOGIN_WINDOW_SECONDS = 300
_LOGIN_MAX_TRACKED_IPS = 256
_login_failures: dict[str, list[float]] = {}
_login_lock = threading.Lock()


def _client_ip(request: Request) -> str:
    if request.client and request.client.host:
        return str(request.client.host)
    return "unknown"


def _prune_failures(now: float, ip: str) -> list[float]:
    cutoff = now - _LOGIN_WINDOW_SECONDS
    recent = [ts for ts in _login_failures.get(ip, ()) if ts > cutoff]
    if recent:
        _login_failures[ip] = recent
    else:
        _login_failures.pop(ip, None)
    return recent


def _check_rate_limit(ip: str) -> None:
    now = time.monotonic()
    with _login_lock:
        recent = _prune_failures(now, ip)
        if len(recent) >= _LOGIN_MAX_ATTEMPTS:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many failed login attempts. Please wait a few minutes.",
            )


def _record_login_failure(ip: str) -> None:
    now = time.monotonic()
    with _login_lock:
        if len(_login_failures) >= _LOGIN_MAX_TRACKED_IPS and ip not in _login_failures:
            # Evict stale entries first; if still full, drop oldest key.
            cutoff = now - _LOGIN_WINDOW_SECONDS
            stale = [k for k, v in _login_failures.items() if not v or v[-1] <= cutoff]
            for k in stale:
                _login_failures.pop(k, None)
            if len(_login_failures) >= _LOGIN_MAX_TRACKED_IPS:
                _login_failures.pop(next(iter(_login_failures)), None)
        recent = _prune_failures(now, ip)
        recent.append(now)
        _login_failures[ip] = recent


def _clear_login_failures(ip: str) -> None:
    with _login_lock:
        _login_failures.pop(ip, None)


class LoginRequest(BaseModel):
    password: str

def require_auth(request: Request):
    if not request.session.get("authenticated"):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required"
        )

@router.post("/login")
async def login(request: Request, data: LoginRequest):
    ip = _client_ip(request)
    _check_rate_limit(ip)
    if secrets.compare_digest(data.password, settings.ADMIN_PASSWORD):
        _clear_login_failures(ip)
        request.session["authenticated"] = True
        return {"status": "ok", "message": "Login successful"}
    _record_login_failure(ip)
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Incorrect password"
    )

@router.post("/logout")
async def logout(request: Request):
    request.session.clear()
    return {"status": "ok", "message": "Logged out"}

@router.get("/me")
async def check_me(request: Request):
    if request.session.get("authenticated"):
        return {"authenticated": True}
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Not authenticated"
    )
