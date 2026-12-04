"""스마트 캠퍼스 IoT 서비스 — FastAPI 진입점.

화면(static) · REST(/api/v1) · SSE 를 모두 이 앱 하나가 같은 포트(8000)로 내보낸다.
API 라우트를 먼저 등록하고, 정적 파일은 맨 마지막에 "/" 로 mount 한다.

구성요소 (기동 순서)
  store    : SQLite 저장 (쓰기 전용 스레드)
  registry : 기기 목록 · 상태 · 중복 판정
  ingest   : MQTT 메시지 분류 · 검증 · 저장
  bridge   : paho MQTT 클라이언트 (구독 · 명령 발행)
"""
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import APIRouter, Depends, FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles

import auth
import config
from bridge import Bridge
from devices import Registry
from ingest import Ingest
from store import Store

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("app")

store = Store(config.DB_PATH)
registry = Registry(store.max_seqs())
ingest = Ingest(config.TOPIC_PREFIX, registry, store)
bridge = Bridge(config.MQTT_HOST, config.MQTT_PORT, config.MQTT_USER, config.MQTT_PW,
                config.TOPIC_PREFIX, ingest.handle)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    if not config.TOPIC_PREFIX:
        log.error("TOPIC_PREFIX 가 비어 있다 — compose.yaml 의 app 환경 변수를 확인")
    store.start()
    bridge.start()
    yield
    bridge.stop()
    store.stop()


app = FastAPI(title="Smart Campus IoT", version="0.2.0", lifespan=lifespan)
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


@api.get("/stats")
def stats(_user: dict = Depends(auth.current_user)):
    """(계약 외 추가) 수신 · 저장 · 중복 · 버린 메시지 개수. 장애 진단과 대시보드용."""
    return {"mqtt_connected": bridge.connected, "db_written": store.written, **ingest.stats()}


app.include_router(api)
app.mount("/", StaticFiles(directory=Path(__file__).parent / "static", html=True), name="static")
