import hashlib
import secrets
from functools import lru_cache

import requests
from cachecontrol import CacheControl
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from google.auth.transport.requests import Request as GoogleRequest
from google.oauth2 import id_token
from redis import RedisError
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from .db import commit, get_db
from .models import AuthChallenge, AuthSession, Device, User, now
from .schemas import GoogleLogin

router = APIRouter(prefix="/auth", tags=["auth"])
bearer = HTTPBearer(auto_error=False)


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def user_json(user: User) -> dict:
    return {key: getattr(user, key) for key in (
        "id", "email", "name", "role", "status", "reminder_time", "timezone",
        "weekdays", "settings_revision", "settings_updated_by",
    )}


def identity(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    db: Session = Depends(get_db),
) -> User:
    if credentials is None:
        raise HTTPException(401, "Sign in with Google.")
    session = db.get(AuthSession, digest(credentials.credentials))
    if session is None or session.expires_at <= now():
        raise HTTPException(401, "Please sign in again.")
    user = db.get(User, session.user_id)
    if user is None or user.status == "disabled":
        raise HTTPException(403, "Your access has been disabled.")
    return user


def active_user(user: User = Depends(identity)) -> User:
    if user.status != "active":
        raise HTTPException(403, "Your access is awaiting administrator approval.")
    return user


def admin_user(user: User = Depends(active_user)) -> User:
    if user.role != "admin":
        raise HTTPException(403, "Administrator access required.")
    return user


def issue_session(db: Session, user: User, days: int) -> dict:
    token = secrets.token_urlsafe(48)
    db.add(AuthSession(token_hash=digest(token), user_id=user.id, expires_at=now() + days * 86400))
    commit(db)
    return {"access_token": token, "token_type": "bearer", "user": user_json(user)}


@lru_cache(maxsize=1)
def google_transport():
    # Google publishes cache headers for rotating signing certificates.
    return GoogleRequest(session=CacheControl(requests.Session()))


def verify_google(token: str, audience: str) -> dict:
    transport = google_transport()

    def request_with_timeout(*args, **kwargs):
        kwargs["timeout"] = 10
        return transport(*args, **kwargs)

    return id_token.verify_oauth2_token(token, request_with_timeout, audience)


@router.post("/challenge")
def challenge(request: Request, db: Session = Depends(get_db)):
    nonce = secrets.token_urlsafe(32)
    cache = request.app.state.cache
    if cache.client:
        try:
            cache.new_challenge(digest(nonce))
        except RedisError as exc:
            raise HTTPException(503, "Please try signing in again later.") from exc
        return {"nonce": nonce}
    db.execute(delete(AuthChallenge).where(AuthChallenge.expires_at < now()))
    db.add(AuthChallenge(nonce_hash=digest(nonce), expires_at=now() + 300))
    commit(db)
    return {"nonce": nonce}


@router.post("/google")
def google_login(body: GoogleLogin, request: Request, db: Session = Depends(get_db)):
    settings = request.app.state.settings
    if settings.demo_mode:
        raise HTTPException(409, "Use the standard build to sign in with Google.")
    if not settings.google_client_id:
        raise HTTPException(503, "Google sign-in is not configured yet.")
    try:
        claims = verify_google(body.id_token, settings.google_client_id)
    except (ValueError, TypeError) as exc:
        raise HTTPException(401, "Unable to verify your Google account.") from exc
    except Exception as exc:
        raise HTTPException(503, "Google is temporarily unavailable. Please sign in again.") from exc
    if claims.get("email_verified") is not True or claims.get("nonce") != body.nonce:
        raise HTTPException(401, "Unable to verify your Google account.")
    if not claims.get("sub") or not claims.get("email"):
        raise HTTPException(401, "Invalid Google account.")
    cache = request.app.state.cache
    if cache.client:
        try:
            valid = cache.consume_challenge(digest(body.nonce))
        except RedisError as exc:
            raise HTTPException(503, "Please try signing in again later.") from exc
        if not valid:
            raise HTTPException(401, "Please sign in again.")
    else:
        nonce = db.scalar(select(AuthChallenge).where(
            AuthChallenge.nonce_hash == digest(body.nonce)
        ).with_for_update())
        if nonce is None or nonce.expires_at <= now():
            raise HTTPException(401, "Please sign in again.")
        db.delete(nonce)
    email = claims["email"].strip().lower()
    user = db.scalar(select(User).where(User.google_sub == claims["sub"]).with_for_update())
    if user is None:
        user = db.scalar(select(User).where(User.email == email).with_for_update())
        if user is not None and user.google_sub not in (None, claims["sub"]):
            raise HTTPException(409, "This account is already linked to a different Google ID.")
        if user is None:
            user = User(email=email, name=str(claims.get("name", email))[:120])
            db.add(user)
            db.flush()
        user.google_sub = claims["sub"]
        if email == settings.admin_email:
            user.role, user.status = "admin", "active"
    if user.status == "disabled":
        raise HTTPException(403, "Your access has been disabled.")
    user.name = str(claims.get("name", user.name))[:120]
    return issue_session(db, user, settings.session_days)


@router.post("/logout", status_code=204)
def logout(
    credentials: HTTPAuthorizationCredentials = Depends(bearer),
    user: User = Depends(identity),
    db: Session = Depends(get_db),
):
    db.execute(delete(AuthSession).where(AuthSession.token_hash == digest(credentials.credentials)))
    # Remove bindings so a signed-out installation cannot receive private notifications.
    db.execute(delete(Device).where(Device.user_id == user.id))
    commit(db)
