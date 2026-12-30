"""User and browser-session authentication boundary for Domain Content Manager."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import time
from typing import Dict, Literal, Optional
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlmodel import Session, select

from app.config import settings
from app.db import database as db_database
from app.db.models import AuthSession

COOKIE_NAME = "dcm_session"
MIN_TOKEN_LEN = 32
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "testserver", "::1"}

PUBLIC_EXACT_PATHS = {
    "/",
    "/cook-pilot",
    "/api/health",
    "/health",
    "/ready",
    "/manifest.json",
    "/favicon.ico",
    "/icon-192.png",
    "/icon-512.png",
    "/icon-maskable-512.png",
    "/apple-touch-icon.png",
    "/api/v1/auth/status",
    "/api/v1/auth/login",
    "/api/v1/auth/logout",
    "/api/v1/vision/embed.js",
}


class Principal(BaseModel):
    user_id: str
    session_id: str
    auth_method: Literal["cookie", "bearer"]


class LoginRequest(BaseModel):
    access_key: str = Field(min_length=1, max_length=512)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _is_strong_token(token: str) -> bool:
    return isinstance(token, str) and len(token) >= MIN_TOKEN_LEN and token.isascii() and token.strip() == token


def configured_access_tokens() -> Dict[str, str]:
    """
    Returns {token: user_id} from DCM_AUTH_TOKENS (JSON) and/or DCM_ACCESS_TOKEN.
    Weak or malformed tokens (< 32 ASCII chars) are ignored so auth fails closed.
    """
    tokens: Dict[str, str] = {}
    raw_map = os.getenv("DCM_AUTH_TOKENS", "").strip()
    if raw_map:
        try:
            parsed = json.loads(raw_map)
            if isinstance(parsed, dict):
                for tok, uid in parsed.items():
                    if _is_strong_token(tok) and isinstance(uid, str) and uid.strip():
                        tokens[tok] = uid.strip()
        except ValueError:
            pass

    single = os.getenv("DCM_ACCESS_TOKEN", "").strip()
    if single and _is_strong_token(single):
        default_uid = os.getenv("DCM_DEFAULT_USER_ID", settings.DEFAULT_OWNER).strip() or settings.DEFAULT_OWNER
        tokens[single] = default_uid

    return tokens


def is_auth_disabled() -> bool:
    """Explicit owner opt-out via DCM_AUTH_DISABLED=true (env or .env)."""
    env_val = os.getenv("DCM_AUTH_DISABLED")
    if env_val is not None:
        return env_val.strip().lower() in {"1", "true", "yes", "on"}
    if os.getenv("TESTING", "").strip().lower() == "true":
        return False
    env_file = settings.BASE_DIR / ".env"
    if env_file.is_file():
        for line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            s = line.strip()
            if s.startswith("DCM_AUTH_DISABLED="):
                val = s.split("=", 1)[1].strip().strip('"').strip("'").lower()
                return val in {"1", "true", "yes", "on"}
    return False


def default_local_principal() -> Principal:
    uid = os.getenv("DCM_DEFAULT_USER_ID", settings.DEFAULT_OWNER).strip() or settings.DEFAULT_OWNER
    return Principal(user_id=uid, session_id="local_owner", auth_method="cookie")


def is_auth_configured() -> bool:
    if is_auth_disabled():
        return False
    return bool(configured_access_tokens())


def is_external_request(request: Request) -> bool:
    if request.headers.get("cf-connecting-ip") or request.headers.get("x-forwarded-for") or request.headers.get("x-forwarded-host"):
        return True
    if (request.headers.get("x-forwarded-proto") or "").lower() == "https":
        return True
    host_header = (request.headers.get("host") or "").strip()
    if host_header:
        parsed_host = urlsplit(f"http://{host_header}").hostname or ""
        if parsed_host.lower() not in LOOPBACK_HOSTS:
            return True
    return False


def is_auth_enforced_for_request(request: Request) -> bool:
    if is_auth_disabled():
        return False
    if is_auth_configured():
        return True
    if os.getenv("DCM_AUTH_REQUIRED", "").strip().lower() in {"1", "true", "yes"}:
        return True
    return is_external_request(request)


def _request_origin(request: Request) -> str:
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "http").split(",")[0].strip().lower()
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc).split(",")[0].strip()
    if host:
        return f"{proto}://{host}".rstrip("/")
    return str(request.base_url).rstrip("/")


def _origin_of_url(value: str) -> str:
    parsed = urlsplit(value)
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme.lower()}://{parsed.netloc}".rstrip("/")
    return ""


def same_origin_check(request: Request) -> None:
    allowed = {_request_origin(request), str(request.base_url).rstrip("/"), *settings.ALLOWED_ORIGINS}
    origin = (request.headers.get("origin") or "").strip().rstrip("/")
    if origin:
        if origin not in allowed:
            raise HTTPException(status_code=403, detail="Cross-site request is not allowed")
        return
    referer = (request.headers.get("referer") or "").strip()
    if referer:
        ref_origin = _origin_of_url(referer)
        if ref_origin and ref_origin not in allowed:
            raise HTTPException(status_code=403, detail="Cross-site request is not allowed")


def _match_access_token(candidate: str, tokens: Dict[str, str]) -> Optional[str]:
    if not candidate or len(candidate) > 512:
        return None
    matched_user: Optional[str] = None
    for tok, uid in tokens.items():
        if secrets.compare_digest(candidate, tok):
            matched_user = uid
    return matched_user


def _extract_bearer(request: Request) -> str:
    auth_header = (request.headers.get("authorization") or "").strip()
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip()
    return ""


def _resolve_engine(db_engine=None):
    return db_engine if db_engine is not None else db_database.engine


def authenticate_request(request: Request, db_engine=None) -> Optional[Principal]:
    tokens = configured_access_tokens()
    if not tokens:
        return None

    bearer = _extract_bearer(request)
    if bearer:
        user_id = _match_access_token(bearer, tokens)
        if user_id:
            return Principal(
                user_id=user_id,
                session_id=f"bearer_{_digest(bearer)[:16]}",
                auth_method="bearer",
            )
        return None

    cookie_val = (request.cookies.get(COOKIE_NAME) or "").strip()
    if not cookie_val or len(cookie_val) > 200:
        return None

    valid_users = set(tokens.values())
    token_hash = _digest(cookie_val)
    with Session(_resolve_engine(db_engine)) as session:
        record = session.exec(select(AuthSession).where(AuthSession.token_hash == token_hash)).first()
        if record is None or record.revoked or record.expires_at <= time.time():
            return None
        if record.user_id not in valid_users:
            return None
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            same_origin_check(request)
        return Principal(
            user_id=record.user_id,
            session_id=record.session_id,
            auth_method="cookie",
        )


def require_authenticated_user(request: Request) -> Principal:
    """
    Fail-closed dependency for sensitive boundaries (including all /api/v1/ir/* endpoints),
    unless the owner explicitly disabled login via DCM_AUTH_DISABLED=true.
    """
    if is_auth_disabled():
        return default_local_principal()
    if not is_auth_configured():
        raise HTTPException(
            status_code=503,
            detail="DCM authentication boundary is not configured on the server",
        )
    principal = authenticate_request(request)
    if principal is None:
        raise HTTPException(status_code=401, detail="Authentication required")
    return principal


def create_session_record(user_id: str, db_engine=None) -> tuple[str, str, int]:
    raw_token = secrets.token_urlsafe(48)
    session_id = f"sess_{secrets.token_urlsafe(18)}"
    login_days = max(1, int(os.getenv("DCM_LOGIN_DAYS", str(settings.LOGIN_DAYS))))
    max_age = login_days * 86400
    expires_at = time.time() + max_age

    with Session(_resolve_engine(db_engine)) as session:
        session.add(
            AuthSession(
                token_hash=_digest(raw_token),
                session_id=session_id,
                user_id=user_id,
                expires_at=expires_at,
                revoked=False,
            )
        )
        session.commit()
    return raw_token, session_id, max_age


def attach_session_cookie(response: Response, request: Request, raw_token: str, max_age: int) -> None:
    secure = (
        request.url.scheme == "https"
        or (request.headers.get("x-forwarded-proto") or "").lower() == "https"
    )
    response.set_cookie(
        key=COOKIE_NAME,
        value=raw_token,
        max_age=max_age,
        httponly=True,
        secure=secure,
        samesite="lax",
        path="/",
    )


def issue_session_cookie(response: Response, request: Request, user_id: str, db_engine=None) -> str:
    raw_token, session_id, max_age = create_session_record(user_id, db_engine=db_engine)
    attach_session_cookie(response, request, raw_token, max_age)
    return session_id


def revoke_session_cookie(request: Request, response: Response, db_engine=None) -> bool:
    cookie_val = (request.cookies.get(COOKIE_NAME) or "").strip()
    revoked = False
    if cookie_val and len(cookie_val) <= 200:
        token_hash = _digest(cookie_val)
        with Session(_resolve_engine(db_engine)) as session:
            record = session.exec(select(AuthSession).where(AuthSession.token_hash == token_hash)).first()
            if record is not None:
                record.revoked = True
                session.add(record)
                session.commit()
                revoked = True
    response.delete_cookie(COOKIE_NAME, path="/")
    return revoked


auth_router = APIRouter(prefix="/api/v1/auth", tags=["auth"])


@auth_router.get("/status")
def auth_status(request: Request):
    if is_auth_disabled():
        local = default_local_principal()
        return {
            "auth_configured": False,
            "auth_required": False,
            "authenticated": True,
            "user_id": local.user_id,
            "session_id": local.session_id,
        }
    configured = is_auth_configured()
    enforced = is_auth_enforced_for_request(request)
    principal = authenticate_request(request) if configured else None
    return {
        "auth_configured": configured,
        "auth_required": enforced,
        "authenticated": principal is not None,
        "user_id": principal.user_id if principal else None,
        "session_id": principal.session_id if principal else None,
    }


@auth_router.post("/login")
def auth_login(request: Request, body: LoginRequest):
    same_origin_check(request)
    tokens = configured_access_tokens()
    if not tokens:
        raise HTTPException(status_code=503, detail="DCM authentication is not configured on the server")
    user_id = _match_access_token(body.access_key.strip(), tokens)
    if not user_id:
        raise HTTPException(status_code=401, detail="מפתח הגישה שגוי")
    raw_token, session_id, max_age = create_session_record(user_id)
    response = JSONResponse({"authenticated": True, "user_id": user_id, "session_id": session_id})
    attach_session_cookie(response, request, raw_token, max_age)
    return response


@auth_router.post("/logout")
def auth_logout(request: Request):
    same_origin_check(request)
    response = JSONResponse({"logged_out": True})
    revoke_session_cookie(request, response)
    return response
