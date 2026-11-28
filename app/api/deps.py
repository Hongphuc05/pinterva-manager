from __future__ import annotations

import re
import uuid

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.adapters.db.models import User
from app.adapters.db.session import SessionLocal
from app.application.auth import read_session_token
from app.domain.access import ROLE_ACCOUNTANT

SESSION_COOKIE_NAME = "session"

# The Accountant only pays Designers. Every route builds on get_current_user and many only
# fence off designers/support, treating any other role like Admin, so the Accountant is
# denied everything except this list (deny by default: a new route stays closed to it).
ACCOUNTANT_ALLOWED = (
    ("GET", re.compile(r"/api/me")),
    ("GET", re.compile(r"/api/platforms/current")),
    ("GET", re.compile(r"/api/finance/payment-history")),
    ("GET", re.compile(r"/api/users/[^/]+/bank-qr(/[^/]+)?")),
    (None, re.compile(r"/api/accountant/.*")),
)


def _accountant_may_call(request: Request) -> bool:
    path = request.scope.get("path", "")
    return any(
        (method is None or request.method == method) and pattern.fullmatch(path)
        for method, pattern in ACCOUNTANT_ALLOWED
    )


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def get_current_user(request: Request, db: Session = Depends(get_db)) -> User:
    token = None
    auth_header = request.headers.get("Authorization")
    if auth_header and auth_header.startswith("Bearer "):
        token = auth_header[7:].strip()
    if not token:
        token = request.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Not authenticated")
    data = read_session_token(token)
    if data is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or expired session")
    user = db.get(User, uuid.UUID(data["user_id"]))
    if user is None or not user.active:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "User not found or inactive")
    if user.role == ROLE_ACCOUNTANT and not _accountant_may_call(request):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Tài khoản Kế toán không có quyền dùng chức năng này.")
    return user


def require_role(role: str):
    def _check(user: User = Depends(get_current_user)) -> User:
        if user.role != role:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Insufficient role")
        return user

    return _check


def require_any_role(*roles: str):
    """Authorize a small fixed set of roles at the HTTP boundary."""

    allowed_roles = set(roles)

    def _check(user: User = Depends(get_current_user)) -> User:
        if user.role not in allowed_roles:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Insufficient role")
        return user

    return _check


DEFAULT_PLATFORM_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")


def get_current_platform_id(
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> uuid.UUID:
    from app.adapters.db.models import Platform

    # The browser controls this header, so only the roles that work across mother accounts may
    # select a workspace with it: Admin, and Support (duplicate checks of every account, 28/11/2026).
    # Designer and Accountant accounts are always scoped by their row.
    header_platform_id = request.headers.get("X-Platform-Id")
    if header_platform_id and user.role in ("admin", "support"):
        try:
            parsed_id = uuid.UUID(header_platform_id)
            target_plat = db.get(Platform, parsed_id)
            if target_plat and target_plat.is_active:
                return parsed_id
        except ValueError:
            pass

    if user.platform_id:
        return user.platform_id

    # Do not silently place an unassigned operational account into the default
    # mother account. That would expose the wrong order workspace.
    if user.role != "admin":
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Tài khoản chưa được gán vào Acc Mẹ Printerval. Hãy liên hệ admin để gán platform.",
        )

    # An administrator may operate across workspaces; retain the deterministic
    # fallback for a first-time admin session with no selected platform.
    default_platform = (
        db.query(Platform)
        .filter(Platform.is_active == True, Platform.id != DEFAULT_PLATFORM_ID)  # noqa: E712
        .order_by(Platform.created_at.desc())
        .first()
    )
    if not default_platform:
        default_platform = (
            db.query(Platform)
            .filter(Platform.is_active == True)  # noqa: E712
            .order_by(Platform.created_at.asc())
            .first()
        )
    if default_platform:
        return default_platform.id

    # Ensure robust fallback for unit tests and fresh DB sessions
    default_platform = Platform(
        id=DEFAULT_PLATFORM_ID,
        name="Nền tảng Mặc định (Acc Mẹ 1)",
        account_username="main_admin@printerval.com",
        is_active=True,
    )
    db.add(default_platform)
    try:
        db.commit()
    except Exception:
        db.rollback()
    return DEFAULT_PLATFORM_ID
