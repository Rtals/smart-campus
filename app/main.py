"""스마트 캠퍼스 IoT 서비스 — FastAPI 진입점.

화면(static) · REST(/api/v1) · SSE 를 모두 이 앱 하나가 같은 포트(8000)로 내보낸다.
API 라우트를 먼저 등록하고, 정적 파일은 맨 마지막에 "/" 로 mount 한다.
"""
from pathlib import Path

from fastapi import APIRouter, FastAPI
from fastapi.staticfiles import StaticFiles

app = FastAPI(title="Smart Campus IoT", version="0.1.0")
api = APIRouter(prefix="/api/v1")


@api.get("/health")
def health():
    return {"status": "ok"}


app.include_router(api)
app.mount("/", StaticFiles(directory=Path(__file__).parent / "static", html=True), name="static")
