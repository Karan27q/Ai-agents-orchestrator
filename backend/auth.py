import datetime
import os
import secrets
from collections import OrderedDict
from dataclasses import dataclass
from typing import Optional, List
from fastapi import Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
import jwt
import bcrypt
from sqlalchemy.orm import Session
import threading
import time

from database import get_db
import models

# Secret key for JWT signing
_DEFAULT_DEV_SECRET = "supersecretkeyforlocaldevelopmentonly"
SECRET_KEY = os.getenv("JWT_SECRET", _DEFAULT_DEV_SECRET)
if os.getenv("ENV", "development").lower() != "development" and (
    not SECRET_KEY or SECRET_KEY == _DEFAULT_DEV_SECRET or len(SECRET_KEY) < 32
):
    raise RuntimeError(
        "JWT_SECRET must be set to a strong secret (>=32 chars) outside development."
    )
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", "15"))
REFRESH_TOKEN_EXPIRE_DAYS = 14
PASSWORD_RESET_EXPIRE_HOURS = 2
EMAIL_VERIFICATION_EXPIRE_HOURS = 24

# Canonical role names. Everything in the app (auth, IAM, routes) must use these.
ROLE_SUPER_ADMIN = "Super Admin"
ROLE_ORG_ADMIN = "Org Admin"
ROLE_RESEARCH_MANAGER = "Research Manager"
ROLE_WORKFLOW_DEVELOPER = "Workflow Developer"
ROLE_VIEWER = "Viewer"

ROLE_HIERARCHY = {
    ROLE_SUPER_ADMIN: 4,
    ROLE_ORG_ADMIN: 3,
    ROLE_RESEARCH_MANAGER: 2,
    ROLE_WORKFLOW_DEVELOPER: 1,
    ROLE_VIEWER: 0,
}
ALL_ROLES = tuple(ROLE_HIERARCHY.keys())
ADMIN_ROLES = {ROLE_SUPER_ADMIN, ROLE_ORG_ADMIN}


def is_admin(user: Optional[models.User]) -> bool:
    """True for platform/org administrators."""
    return bool(user and user.role in ADMIN_ROLES)


def has_role_at_least(user: Optional[models.User], role: str) -> bool:
    """Compare roles using the hierarchy rather than exact matches."""
    if not user:
        return False
    return ROLE_HIERARCHY.get(user.role, -1) >= ROLE_HIERARCHY.get(role, 0)

# User cache for fast lookups (thread-safe bounded LRU cache)
_user_cache: "OrderedDict[str, tuple]" = OrderedDict()
_cache_lock = threading.RLock()
USER_CACHE_TTL = 300  # 5 minutes
USER_CACHE_MAX_ENTRIES = int(os.getenv("USER_CACHE_MAX_ENTRIES", "2000"))

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="api/v1/auth/login")

@dataclass(frozen=True)
class CachedUser:
    """Thread-safe, session-independent snapshot of an authenticated user."""
    id: int
    email: str
    role: str
    organization_id: int
    email_verified: bool = False
    mfa_enabled: bool = False
    token_version: int = 0

    @classmethod
    def from_orm_user(cls, user: models.User) -> "CachedUser":
        return cls(
            id=user.id,
            email=user.email,
            role=user.role,
            organization_id=user.organization_id,
            email_verified=bool(user.email_verified),
            mfa_enabled=bool(user.mfa_enabled),
            token_version=int(getattr(user, "token_version", 0) or 0),
        )


class UserCache:
    @staticmethod
    def get_user(email: str, db: Session = None) -> Optional[CachedUser]:
        """Get immutable user snapshot from cache, fallback to database."""
        with _cache_lock:
            if email in _user_cache:
                user, timestamp = _user_cache[email]
                if time.time() - timestamp < USER_CACHE_TTL:
                    _user_cache.move_to_end(email)
                    return user
                else:
                    del _user_cache[email]
        
        # Cache miss - fetch from DB
        if db:
            user = db.query(models.User).filter(models.User.email == email).first()
            if user:
                snapshot = CachedUser.from_orm_user(user)
                with _cache_lock:
                    _user_cache[email] = (snapshot, time.time())
                    _user_cache.move_to_end(email)
                    while len(_user_cache) > USER_CACHE_MAX_ENTRIES:
                        _user_cache.popitem(last=False)
                return snapshot
        return None
    
    @staticmethod
    def invalidate(email: str):
        """Invalidate user cache entry."""
        with _cache_lock:
            if email in _user_cache:
                del _user_cache[email]

    @staticmethod
    def clear():
        """Clear the entire user cache (useful in tests)."""
        with _cache_lock:
            _user_cache.clear()

def verify_password(plain_password: str, hashed_password: str) -> bool:
    try:
        return bcrypt.checkpw(plain_password.encode('utf-8'), hashed_password.encode('utf-8'))
    except Exception:
        return False

BCRYPT_ROUNDS = int(os.getenv("BCRYPT_ROUNDS", "10"))


def get_password_hash(password: str) -> str:
    salt = bcrypt.gensalt(rounds=BCRYPT_ROUNDS)
    hashed = bcrypt.hashpw(password.encode('utf-8'), salt)
    return hashed.decode('utf-8')

def create_access_token(
    data: dict,
    expires_delta: Optional[datetime.timedelta] = None,
    token_version: Optional[int] = None,
):
    to_encode = data.copy()
    if expires_delta:
        expire = datetime.datetime.utcnow() + expires_delta
    else:
        expire = datetime.datetime.utcnow() + datetime.timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    to_encode.update({"exp": expire, "type": "access"})
    to_encode.update({"sub": data.get("sub")})
    if token_version is not None:
        to_encode["tv"] = int(token_version)
    encoded_jwt = jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)
    return encoded_jwt

def _create_token_string() -> str:
    return secrets.token_urlsafe(40)

def _create_user_token(
    db: Session,
    user_id: int,
    token_type: str,
    expires_delta: datetime.timedelta,
    commit: bool = True,
) -> models.UserToken:
    token_value = _create_token_string()
    expires_at = datetime.datetime.utcnow() + expires_delta
    token = models.UserToken(
        user_id=user_id,
        token=token_value,
        token_type=token_type,
        expires_at=expires_at,
        revoked=False
    )
    db.add(token)
    if commit:
        db.commit()
        db.refresh(token)
    return token

def create_refresh_token(db: Session, user_id: int) -> models.UserToken:
    return _create_user_token(db, user_id, "refresh", datetime.timedelta(days=REFRESH_TOKEN_EXPIRE_DAYS))

def create_email_verification_token(db: Session, user_id: int, commit: bool = True) -> models.UserToken:
    return _create_user_token(
        db,
        user_id,
        "email_verification",
        datetime.timedelta(hours=EMAIL_VERIFICATION_EXPIRE_HOURS),
        commit=commit,
    )

def create_password_reset_token(db: Session, user_id: int) -> models.UserToken:
    return _create_user_token(db, user_id, "password_reset", datetime.timedelta(hours=PASSWORD_RESET_EXPIRE_HOURS))

def verify_user_token(db: Session, token_str: str, token_type: str) -> Optional[models.UserToken]:
    token = db.query(models.UserToken).filter(
        models.UserToken.token == token_str,
        models.UserToken.token_type == token_type,
        models.UserToken.revoked == False,
        models.UserToken.expires_at > datetime.datetime.utcnow()
    ).first()
    return token

def revoke_user_token(db: Session, token: models.UserToken):
    token.revoked = True
    db.commit()
    db.refresh(token)
    return token

def revoke_refresh_tokens_for_user(db: Session, user_id: int):
    tokens = db.query(models.UserToken).filter(
        models.UserToken.user_id == user_id,
        models.UserToken.token_type == "refresh",
        models.UserToken.revoked == False
    ).all()
    for token in tokens:
        token.revoked = True
    db.commit()


def bump_user_token_version(db: Session, user_id: int) -> None:
    """Increment token_version so all previously issued access tokens are rejected immediately."""
    user = db.query(models.User).filter(models.User.id == user_id).first()
    if not user:
        return
    user.token_version = int(getattr(user, "token_version", 0) or 0) + 1
    db.commit()
    UserCache.invalidate(user.email)


def get_current_user(token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)) -> models.User:
    """Get current user with caching for faster authentication."""
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        if payload.get("type") not in (None, "access"):
            raise credentials_exception
        email: str = payload.get("sub")
        if email is None:
            raise credentials_exception
    except jwt.PyJWTError:
        raise credentials_exception
    
    # Try cache first, then database
    user = UserCache.get_user(email, db)
    if user is None:
        raise credentials_exception
    token_ver = payload.get("tv")
    if token_ver is not None and int(token_ver) != int(getattr(user, "token_version", 0) or 0):
        raise credentials_exception
    return user

class RoleChecker:
    def __init__(self, allowed_roles: List[str]):
        self.allowed_roles = allowed_roles

    def __call__(self, current_user: models.User = Depends(get_current_user)) -> models.User:
        # Super Admin can do anything, regardless of the allowed list.
        if current_user.role == ROLE_SUPER_ADMIN:
            return current_user

        if current_user.role not in self.allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Operation not permitted. Required roles: {self.allowed_roles}. Current role: {current_user.role}"
            )
        return current_user

# Helper dependency injections
def require_admin(current_user: models.User = Depends(RoleChecker([ROLE_SUPER_ADMIN, ROLE_ORG_ADMIN]))):
    return current_user

def require_developer(current_user: models.User = Depends(RoleChecker([ROLE_SUPER_ADMIN, ROLE_ORG_ADMIN, ROLE_WORKFLOW_DEVELOPER]))):
    return current_user

def require_manager(current_user: models.User = Depends(RoleChecker([ROLE_SUPER_ADMIN, ROLE_ORG_ADMIN, ROLE_RESEARCH_MANAGER]))):
    return current_user
