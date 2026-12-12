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
from .models import AuthChallenge, AuthSession, User, now
from .schemas import GoogleLogin
from .services import Group

router = APIRouter(prefix="/auth", tags=["auth"])
bearer = HTTPBearer(auto_error=False)


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def user_json(db: Session, user: User, settings) -> dict:
    return Group(db, user.group_id, settings).full(user)


def session_user(db: Session, token: str, lifetime: int) -> User | None:
    """The signed-in person, or None. Shared by HTTP requests and the event socket."""
    session = db.get(AuthSession, digest(token))
    if session is None or session.expires_at <= now():
        return None
    # A phone that is used every day stays signed in: the session renews itself halfway.
    if session.expires_at - now() < lifetime // 2:
        session.expires_at = now() + lifetime
        db.commit()
    return db.get(User, session.user_id)


def identity(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    db: Session = Depends(get_db),
) -> User:
    if credentials is None:
        raise HTTPException(401, "Войди через Google.")
    lifetime = request.app.state.settings.session_days * 86400
    user = session_user(db, credentials.credentials, lifetime)
    if user is None:
        raise HTTPException(401, "Войди ещё раз.")
    if user.status == "disabled":
        raise HTTPException(403, "Доступ закрыт.")
    return user


def active_user(user: User = Depends(identity)) -> User:
    if user.status != "active":
        raise HTTPException(403, "Влад ещё не открыл доступ.")
    return user


def admin_user(user: User = Depends(active_user)) -> User:
    if user.role != "admin":
        raise HTTPException(403, "Это может делать только Влад.")
    return user


def issue_session(db: Session, user: User, settings, days: int | None = None) -> dict:
    token = secrets.token_urlsafe(48)
    lifetime = (days or settings.session_days) * 86400
    db.add(AuthSession(token_hash=digest(token), user_id=user.id, expires_at=now() + lifetime))
    commit(db)
    return {"access_token": token, "token_type": "bearer",
            "user": user_json(db, user, settings)}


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
            raise HTTPException(503, "Не получилось. Попробуй войти позже.") from exc
        return {"nonce": nonce}
    db.execute(delete(AuthChallenge).where(AuthChallenge.expires_at < now()))
    db.add(AuthChallenge(nonce_hash=digest(nonce), expires_at=now() + 300))
    commit(db)
    return {"nonce": nonce}


@router.post("/google")
def google_login(body: GoogleLogin, request: Request, db: Session = Depends(get_db)):
    settings = request.app.state.settings
    if settings.demo_mode:
        raise HTTPException(409, "В демо-режиме вход через Google выключен.")
    if not settings.google_client_id:
        raise HTTPException(503, "Вход через Google ещё не настроен.")
    try:
        claims = verify_google(body.id_token, settings.google_client_id)
    except (ValueError, TypeError) as exc:
        raise HTTPException(401, "Не получилось проверить аккаунт Google.") from exc
    except Exception as exc:
        raise HTTPException(503, "Google сейчас не отвечает. Попробуй ещё раз.") from exc
    if claims.get("email_verified") is not True or claims.get("nonce") != body.nonce:
        raise HTTPException(401, "Не получилось проверить аккаунт Google.")
    if not claims.get("sub") or not claims.get("email"):
        raise HTTPException(401, "С этим аккаунтом Google войти нельзя.")
    cache = request.app.state.cache
    if cache.client:
        try:
            valid = cache.consume_challenge(digest(body.nonce))
        except RedisError as exc:
            raise HTTPException(503, "Не получилось. Попробуй войти позже.") from exc
        if not valid:
            raise HTTPException(401, "Войди ещё раз.")
    else:
        nonce = db.scalar(select(AuthChallenge).where(
            AuthChallenge.nonce_hash == digest(body.nonce)
        ).with_for_update())
        if nonce is None or nonce.expires_at <= now():
            raise HTTPException(401, "Войди ещё раз.")
        db.delete(nonce)
    email = claims["email"].strip().lower()
    newcomer = False
    user = db.scalar(select(User).where(User.google_sub == claims["sub"]).with_for_update())
    if user is None:
        user = db.scalar(select(User).where(User.email == email).with_for_update())
        if user is not None and user.google_sub not in (None, claims["sub"]):
            raise HTTPException(409, "Эта почта уже привязана к другому аккаунту Google.")
        if user is None:
            user = User(email=email, name=str(claims.get("name", email))[:120])
            db.add(user)
            db.flush()
            newcomer = True
        user.google_sub = claims["sub"]
        if email == settings.admin_email:
            user.role, user.status = "admin", "active"
    if user.status == "disabled":
        raise HTTPException(403, "Доступ закрыт.")
    user.name = str(claims.get("name", user.name))[:120]
    result = issue_session(db, user, settings)
    if newcomer and user.status == "pending":
        admins = list(db.scalars(select(User.id).where(
            User.group_id == user.group_id, User.role == "admin", User.status == "active")))
        request.app.state.hub.publish(admins, {"type": "member_pending", "name": user.name})
    return result


@router.post("/logout", status_code=204)
def logout(
    credentials: HTTPAuthorizationCredentials = Depends(bearer),
    user: User = Depends(identity),
    db: Session = Depends(get_db),
):
    db.execute(delete(AuthSession).where(AuthSession.token_hash == digest(credentials.credentials)))
    commit(db)
