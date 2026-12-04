"""스마트 캠퍼스 IoT 서비스 — FastAPI 진입점.

화면(static) · REST(/api/v1) · SSE 를 모두 이 앱 하나가 같은 포트(8000)로 내보낸다.
API 라우트를 먼저 등록하고, 정적 파일은 맨 마지막에 "/" 로 mount 한다.
"""
from pathlib import Path

from fastapi import APIRouter, Depends, FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles

import auth

app = FastAPI(title="Smart Campus IoT", version="0.1.0")
api = APIRouter(prefix="/api/v1")


@api.get("/health")
def health():
    return {"status": "ok"}


@api.post("/auth/login")
def login(body: auth.LoginBody):
    role = auth.authenticate(body.username, body.password)
    if role is None:
        raise HTTPException(401, "invalid username or password")
    return {"access_token": auth.issue_token(body.username, role), "token_type": "bearer", "role": role}


@api.get("/auth/me")
def me(user: dict = Depends(auth.current_user)):
    """(계약 외 추가) 대시보드가 내 역할을 확인하는 용도."""
    return {"username": user["sub"], "role": user["role"]}


app.include_router(api)
app.mount("/", StaticFiles(directory=Path(__file__).parent / "static", html=True), name="static")
