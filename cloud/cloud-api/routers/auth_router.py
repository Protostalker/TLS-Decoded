"""T2 — login, logout, current user, and a user's own session list."""
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.orm import Session

from auth import (
    client_ip, create_session, get_current_user, hash_token, redeem_magic_link, request_is_https,
    verify_secret, _extract_token,
)
from database import get_db
from models import Customer, User, UserSession
from schemas import LoginRequest, LoginResponse, MagicLoginRequest, MeOut, SessionOut

router = APIRouter()

COOKIE_NAME = "session_token"


def _me_out(db: Session, user: User) -> MeOut:
    customer_name = None
    if user.customer_id:
        c = db.query(Customer).filter(Customer.id == user.customer_id).first()
        customer_name = c.name if c else None
    return MeOut(
        id=user.id, email=user.email, role=user.role,
        customer_id=user.customer_id, customer_name=customer_name,
    )


@router.post("/auth/login", response_model=LoginResponse)
def login(body: LoginRequest, request: Request, response: Response, db: Session = Depends(get_db)):
    user = db.query(User).filter(User.email == body.email.lower()).first()
    if not user or not user.active or not verify_secret(body.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Invalid email or password")

    token = create_session(
        db, user, duration=body.duration,
        user_agent=request.headers.get("user-agent"),
        ip_address=client_ip(request),
    )

    # Cookie for browser use; the token is also returned in the body for
    # non-cookie (e.g. mobile) clients that want to send it as a Bearer token.
    max_age = None if body.duration == "never" else (90 * 86400 if body.duration == "90d" else None)
    response.set_cookie(
        COOKIE_NAME, token, httponly=True, samesite="lax", secure=request_is_https(request), max_age=max_age, path="/",
    )
    return LoginResponse(token=token, user=_me_out(db, user))


@router.post("/auth/magic-login", response_model=LoginResponse)
def magic_login(body: MagicLoginRequest, request: Request, response: Response, db: Session = Depends(get_db)):
    """Redeem a magic link (see routers/admin.py's generate_magic_link) —
    single-use, then behaves exactly like a normal login from here on:
    creates a real session, sets the same cookie. duration="90d" rather
    than the short default, since the whole point is not re-authenticating
    constantly on a driver's phone."""
    user = redeem_magic_link(db, body.token)
    token = create_session(
        db, user, duration="90d",
        user_agent=request.headers.get("user-agent"),
        ip_address=client_ip(request),
    )
    response.set_cookie(COOKIE_NAME, token, httponly=True, samesite="lax", secure=request_is_https(request), max_age=90 * 86400, path="/")
    return LoginResponse(token=token, user=_me_out(db, user))


@router.post("/auth/logout")
def logout(request: Request, response: Response, db: Session = Depends(get_db)):
    token = _extract_token(request, request.headers.get("authorization"))
    if token:
        sess = db.query(UserSession).filter(UserSession.token_hash == hash_token(token)).first()
        if sess:
            sess.revoked_at = datetime.now(tz=timezone.utc)
            db.commit()
    response.delete_cookie(COOKIE_NAME, path="/")
    return {"ok": True}


@router.get("/auth/me", response_model=MeOut)
def me(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return _me_out(db, user)


@router.get("/auth/sessions", response_model=list[SessionOut])
def my_sessions(request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    current_token = _extract_token(request, request.headers.get("authorization"))
    current_hash = hash_token(current_token) if current_token else None

    rows = (
        db.query(UserSession)
        .filter(UserSession.user_id == user.id)
        .order_by(UserSession.created_at.desc())
        .all()
    )
    return [
        SessionOut(
            id=s.id, created_at=s.created_at, expires_at=s.expires_at, revoked_at=s.revoked_at,
            last_used_at=s.last_used_at, user_agent=s.user_agent, ip_address=s.ip_address,
            is_current=(s.token_hash == current_hash),
        )
        for s in rows
    ]


@router.delete("/auth/sessions/{session_id}")
def revoke_my_session(session_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    sess = db.query(UserSession).filter(UserSession.id == session_id, UserSession.user_id == user.id).first()
    if not sess:
        raise HTTPException(status_code=404, detail="Session not found")
    sess.revoked_at = datetime.now(tz=timezone.utc)
    db.commit()
    return {"ok": True}
