import base64
import hashlib
import secrets
from datetime import timedelta, timezone

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import VerificationError
from cryptography.fernet import Fernet
from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select, update

from selfhost.config import settings
from selfhost.db import McpApiKey, McpOauthToken, Session, User, now, transaction

passwords = PasswordHasher()
bearer = HTTPBearer(auto_error=False)


def cipher():
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(settings().secret_key.get_secret_value().encode()).digest()))


def seal(value):
    return cipher().encrypt(value.encode()).decode() if value else ""


def unseal(value):
    return cipher().decrypt(value.encode()).decode() if value else ""


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def aware(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def user_wire(user):
    return {
        "id": user.id,
        "uid": user.id,
        "email": user.email,
        "display_name": user.name,
        "admin": user.admin,
    }


APP_AUDIENCE = "ollomi-app"
CAPTURE_AUDIENCE = "ollomi-capture"
# A phone can lose the answer to a refresh and only retry when it is next
# opened. Refusing the token it still holds signed the user out.
REFRESH_RETRY_WINDOW = timedelta(hours=24)


def tokens(db, user, session=None):
    refresh = secrets.token_urlsafe(48)
    if session is None:
        session = Session(user_id=user.id)
        db.add(session)
    session.refresh_hash = digest(refresh)
    session.expires_at = now() + timedelta(days=settings().refresh_days)
    db.flush()
    expires = now() + timedelta(minutes=settings().access_minutes)

    def sign(audience, expires_at):
        return jwt.encode(
            {
                "sub": user.id,
                "sid": session.id,
                "exp": expires_at,
                "iat": now(),
                "iss": "ollomi",
                "aud": audience,
            },
            settings().secret_key.get_secret_value(),
            algorithm="HS256",
        )

    return {
        "access_token": sign(APP_AUDIENCE, expires),
        # The phone keeps streaming a pendant while the app is closed, when
        # nothing can refresh the access token. This one lives as long as the
        # session, opens the capture socket only, and dies with the session.
        "capture_token": sign(CAPTURE_AUDIENCE, aware(session.expires_at)),
        "refresh_token": refresh,
        "token_type": "bearer",
        "expires_at": expires.isoformat(),
        "user": user_wire(user),
    }


def authenticate(token, *, capture=False):
    """Resolve a bearer token; only the capture socket passes `capture=True`."""
    try:
        claims = jwt.decode(
            token,
            settings().secret_key.get_secret_value(),
            algorithms=["HS256"],
            audience=[APP_AUDIENCE, CAPTURE_AUDIENCE] if capture else APP_AUDIENCE,
            issuer="ollomi",
        )
        with transaction() as db:
            session = db.get(Session, claims["sid"])
            user = db.get(User, claims["sub"])
            if (
                not session
                or session.revoked
                or session.user_id != claims["sub"]
                or aware(session.expires_at) <= now()
                or not user
                or not user.enabled
            ):
                raise ValueError("Invalid session")
            return user
    except (jwt.PyJWTError, ValueError, KeyError):
        raise HTTPException(401, "Session expired", headers={"WWW-Authenticate": "Bearer"}) from None


def current_user(credentials: HTTPAuthorizationCredentials | None = Depends(bearer)):
    if credentials is None:
        raise HTTPException(401, "Authentication required", headers={"WWW-Authenticate": "Bearer"})
    return authenticate(credentials.credentials)


def administrator(user: User = Depends(current_user)):
    if not user.admin:
        raise HTTPException(403, "Administrator required")
    return user


def verify_password(value, encoded):
    try:
        return passwords.verify(encoded, value)
    except VerificationError:
        return False


def revoke_credentials(db, user_id, *, keep_session_id=None):
    """Revoke all sessions and MCP credentials for a user.

    When keep_session_id is given, that single Session row is left untouched.
    """
    session_query = update(Session).where(Session.user_id == user_id).values(revoked=True)
    if keep_session_id is not None:
        session_query = session_query.where(Session.id != keep_session_id)
    db.execute(session_query)
    db.execute(update(McpOauthToken).where(McpOauthToken.user_id == user_id).values(revoked=True))
    db.execute(update(McpApiKey).where(McpApiKey.user_id == user_id).values(revoked=True))


def rotate(refresh):
    with transaction() as db:
        presented = digest(refresh)
        session = db.scalar(select(Session).where(Session.refresh_hash == presented).with_for_update())
        if session:
            session.previous_refresh_hash = presented
            session.previous_refresh_until = now() + REFRESH_RETRY_WINDOW
        else:
            # A retry does not extend the window, whatever the number of losses.
            session = db.scalar(
                select(Session)
                .where(Session.previous_refresh_hash == presented, Session.previous_refresh_until > now())
                .with_for_update()
            )
        if not session or session.revoked or aware(session.expires_at) <= now():
            raise HTTPException(401, "Session expired")
        user = db.get(User, session.user_id)
        if not user or not user.enabled:
            raise HTTPException(401, "Session expired")
        return tokens(db, user, session)
