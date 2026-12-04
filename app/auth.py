"""로그인 · JWT 발급/검증 · 역할 검사.

- 토큰: HS256 JWT, payload = {sub, role, iat, exp}
- REST 는 Authorization: Bearer <token>, SSE 는 ?token=<token> (EventSource 는 헤더를 못 붙인다)
- 토큰 없음·형식 오류·서명 불일치·만료 → 401, 역할 부족 → 403
"""
import hmac
import time

import jwt
from fastapi import Depends, HTTPException, Request
from pydantic import BaseModel

import config

ALGO = "HS256"


class LoginBody(BaseModel):
    username: str
    password: str


def authenticate(username: str, password: str) -> str | None:
    """맞으면 역할(viewer|manager), 틀리면 None."""
    user = config.USERS.get(username)
    if not user or not user["password"]:
        return None
    # 비교 시간이 일치 길이에 따라 달라지지 않도록 상수 시간 비교
    if not hmac.compare_digest(password.encode(), user["password"].encode()):
        return None
    return user["role"]


def issue_token(username: str, role: str) -> str:
    now = int(time.time())
    payload = {"sub": username, "role": role, "iat": now, "exp": now + config.JWT_TTL_S}
    return jwt.encode(payload, config.JWT_SECRET, algorithm=ALGO)


def decode_token(token: str | None) -> dict:
    if not token:
        raise HTTPException(401, "token required", headers={"WWW-Authenticate": "Bearer"})
    try:
        claims = jwt.decode(token, config.JWT_SECRET, algorithms=[ALGO], options={"require": ["exp", "sub"]})
    except jwt.PyJWTError:
        raise HTTPException(401, "invalid token", headers={"WWW-Authenticate": "Bearer"}) from None
    if claims.get("role") not in ("viewer", "manager"):
        raise HTTPException(401, "invalid token")
    return claims


def current_user(request: Request) -> dict:
    """REST 용: Authorization: Bearer 헤더에서 토큰을 읽는다."""
    h = request.headers.get("authorization", "")
    scheme, _, token = h.partition(" ")
    return decode_token(token.strip() if scheme.lower() == "bearer" else None)


def sse_user(token: str | None = None) -> dict:
    """SSE 용: ?token= 쿼리에서만 토큰을 읽는다."""
    return decode_token(token)


def require_manager(user: dict = Depends(current_user)) -> dict:
    if user["role"] != "manager":
        raise HTTPException(403, "manager role required")
    return user
