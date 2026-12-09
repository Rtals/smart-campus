"""스마트 캠퍼스 IoT 서비스 — FastAPI 진입점.

화면(static) · REST(/api/v1) · SSE 를 모두 이 앱 하나가 같은 포트(8000)로 내보낸다.
API 라우트를 먼저 등록하고, 정적 파일은 맨 마지막에 "/" 로 mount 한다.

구성요소 (기동 순서)
  store    : SQLite 저장 (쓰기 전용 스레드)
  registry : 기기 목록 · 상태 · 중복 판정
  ingest   : MQTT 메시지 분류 · 검증 · 저장
  bridge   : paho MQTT 클라이언트 (구독 · 명령 발행)
"""
import asyncio
import base64
import binascii
import json
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles

import auth
import config
import sse
from alerts import AlertEngine
from bridge import Bridge
from commands import CommandManager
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
broadcaster = sse.Broadcaster()
watcher = sse.StatusWatcher(registry, broadcaster)
alert_engine = AlertEngine(store, on_alert=lambda a: broadcaster.publish("alert", a))
cmd_mgr = CommandManager(bridge, registry, store, config.TOPIC_PREFIX)
ingest.reading_hooks += [sse.ReadingRelay(broadcaster), watcher.on_reading, alert_engine.on_reading,
                         cmd_mgr.on_reading_threadsafe]
ingest.status_hooks.append(watcher.check)
ingest.ack_hooks.append(cmd_mgr.on_ack_threadsafe)


async def ticker(interval: float = 1.0):
    """시간이 흐르는 것만으로 바뀌는 판정: stale(메시지가 안 옴) · door_open_long(열린 채 120초)."""
    while True:
        for fn in (watcher.check, alert_engine.tick):
            try:
                fn()
            except Exception:  # noqa: BLE001 — 한 번 실패해도 다음 주기는 돌아야 한다
                log.exception("주기 작업 실패: %s", fn)
        await asyncio.sleep(interval)                # 이벤트 루프를 막지 않는 대기


@asynccontextmanager
async def lifespan(_app: FastAPI):
    if not config.TOPIC_PREFIX:
        log.error("TOPIC_PREFIX 가 비어 있다 — compose.yaml 의 app 환경 변수를 확인")
    loop = asyncio.get_running_loop()
    broadcaster.bind(loop)                           # 다른 스레드가 이 루프로 이벤트를 넘길 수 있게
    cmd_mgr.bind(loop)
    store.start()
    bridge.start()
    tick_task = asyncio.create_task(ticker())
    yield
    tick_task.cancel()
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


def now_ms() -> int:
    return int(time.time() * 1000)


@api.get("/devices")
def list_devices(_user: dict = Depends(auth.current_user)):
    """시뮬레이터의 모든 기기 (status 토픽만 온 기기 포함)."""
    return registry.snapshot(now_ms())


def encode_cursor(seq) -> str:
    return base64.urlsafe_b64encode(f"s:{seq}".encode()).decode().rstrip("=")


def decode_cursor(cursor: str):
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        tag, _, val = raw.partition(":")
        if tag != "s":
            raise ValueError
        return float(val) if "." in val else int(val)
    except (ValueError, UnicodeDecodeError, binascii.Error):
        raise HTTPException(422, "invalid cursor") from None


@api.get("/readings")
def list_readings(device_id: str = Query(min_length=1),
                  frm: int | None = Query(None, alias="from"),
                  to: int | None = Query(None),
                  limit: int = Query(1000, ge=1, le=10000),
                  cursor: str | None = Query(None),
                  _user: dict = Depends(auth.current_user)):
    """seq 오름차순 페이지. from/to 는 서버 수신 시각(received_at, epoch ms) 기준."""
    after = decode_cursor(cursor) if cursor else None
    if registry.get(device_id, now_ms()) is None and not store.has_device(device_id):
        raise HTTPException(404, "unknown device")
    rows = store.readings(device_id, after, frm, to, limit)
    more = len(rows) > limit
    rows = rows[:limit]
    items = [{"device_id": device_id, "seq": seq, "ts": ts, "received_at": rcv, "data": json.loads(data)}
             for seq, ts, rcv, data in rows]
    return {"items": items, "next": encode_cursor(rows[-1][0]) if more else None}


@api.get("/alerts")
def list_alerts(frm: int | None = Query(None, alias="from"),
                to: int | None = Query(None),
                limit: int = Query(1000, ge=1, le=10000),
                _user: dict = Depends(auth.current_user)):
    """from/to 는 created_at(epoch ms) 기준. 최신순. limit 은 계약 외 선택 파라미터."""
    return {"items": store.alerts(frm, to, limit)}


@api.post("/devices/{device_id}/commands")
async def send_command(device_id: str, request: Request, user: dict = Depends(auth.require_manager)):
    """환기장치 on/off (manager 만). 판정 순서: 401 → 403 → 없는 기기 404 → vent 아님 422 → 본문 422.
    본문은 직접 읽는다 — 모델로 받으면 FastAPI 가 인증보다 본문 파싱을 먼저 해 viewer 에게 422 가 갈 수 있다."""
    dev = registry.get(device_id, now_ms())
    if dev is None:
        raise HTTPException(404, "unknown device")
    if dev["type"] != "vent":
        raise HTTPException(422, "only vent devices accept commands")
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(422, "body must be JSON") from None
    action = body.get("action") if isinstance(body, dict) else None
    if action not in ("on", "off"):
        raise HTTPException(422, "action must be 'on' or 'off'")
    key = request.headers.get("idempotency-key") or None
    return await cmd_mgr.execute(device_id, dev["room"], action, user["sub"], key)


@api.get("/commands")
def list_commands(limit: int = Query(50, ge=1, le=1000), _user: dict = Depends(auth.current_user)):
    """(계약 외 추가) 최근 명령 이력. 대시보드 표시용."""
    return {"items": store.commands(limit)}


@api.get("/events")
async def events(_user: dict = Depends(auth.sse_user)):
    """SSE. EventSource 는 헤더를 못 붙이므로 ?token= 쿼리로만 인증한다.
    연결 직후 모든 기기의 현재 상태를 status 이벤트로 한 번 보내고, 이후 변화를 밀어 준다."""
    q = broadcaster.subscribe()
    initial = [sse.frame("status", {"device_id": d["device_id"], "status": d["status"], "type": d["type"],
                                    "room": d["room"], "last_seen": d["last_seen"]})
               for d in registry.snapshot(now_ms())]
    return StreamingResponse(broadcaster.stream(q, initial), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@api.get("/stats")
def stats(_user: dict = Depends(auth.current_user)):
    """(계약 외 추가) 수신 · 저장 · 중복 · 버린 메시지 개수. 장애 진단과 대시보드용."""
    return {"topic_prefix": config.TOPIC_PREFIX, "mqtt_connected": bridge.connected, "db_written": store.written,
            "sse_clients": len(broadcaster.clients), "sse_dropped": broadcaster.dropped,
            "alerts_created": alert_engine.created, "commands_published": cmd_mgr.sent, **ingest.stats()}


class NoCacheStatic(StaticFiles):
    """화면 파일에 Cache-Control: no-cache 를 붙인다. 브라우저는 캐시를 쓰기 전에 매번 ETag 로 바뀌었는지 묻는다
    (안 바뀌면 304). 붙이지 않으면 브라우저가 스스로 유효 기간을 정해, 앱을 고친 뒤에도 예전 JS 를 쓴다."""

    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        resp.headers["Cache-Control"] = "no-cache"
        return resp


app.include_router(api)
app.mount("/", NoCacheStatic(directory=Path(__file__).parent / "static", html=True), name="static")
