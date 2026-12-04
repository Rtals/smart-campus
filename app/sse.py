"""실시간 전송(SSE) — 브라우저 EventSource 로 reading · alert · status 이벤트를 밀어 준다.

스레드 경계: MQTT 콜백은 paho 네트워크 스레드에서 돈다. asyncio.Queue 는 스레드 안전하지 않으므로
그 스레드에서 직접 넣지 않고 loop.call_soon_threadsafe 로 이벤트 루프에 "넣는 일" 을 예약한다.
"""
import asyncio
import json
import logging
import threading
import time

log = logging.getLogger("sse")

QUEUE_MAX = 2000          # 연결 하나가 쌓아 둘 수 있는 이벤트 수 (넘으면 오래된 것부터 버림)
HEARTBEAT_S = 15.0        # 이벤트가 없을 때 연결 유지용 주석을 보내는 간격
IMU_MIN_GAP_MS = 1000     # imu 는 초당 5건이라 SSE 로는 기기당 1초에 1건만 보낸다


def frame(event: str, data: dict) -> str:
    """SSE 프레임 한 개: event 줄 + data 줄(JSON 한 줄) + 빈 줄. 빈 줄이 있어야 이벤트가 끝난다."""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, separators=(',', ':'))}\n\n"


class Broadcaster:
    def __init__(self):
        self.loop: asyncio.AbstractEventLoop | None = None
        self.clients: set[asyncio.Queue] = set()
        self.dropped = 0

    def bind(self, loop: asyncio.AbstractEventLoop):
        self.loop = loop

    def publish(self, event: str, data: dict):
        """어느 스레드에서든 호출 가능."""
        if self.loop is None or self.loop.is_closed():
            return
        self.loop.call_soon_threadsafe(self._fanout, frame(event, data))

    def _fanout(self, text: str):
        """이벤트 루프 스레드에서만 실행된다."""
        for q in self.clients:
            if q.full():
                q.get_nowait()                   # 느린 클라이언트: 가장 오래된 이벤트를 버린다
                self.dropped += 1
            q.put_nowait(text)

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=QUEUE_MAX)
        self.clients.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue):
        self.clients.discard(q)

    async def stream(self, q: asyncio.Queue, initial: list[str]):
        """StreamingResponse 에 넘기는 비동기 생성기. 블로킹 호출(time.sleep 등)을 쓰지 않는다."""
        try:
            yield "retry: 3000\n\n"              # 끊기면 브라우저가 3초 뒤 자동 재접속
            for text in initial:
                yield text
            while True:
                try:
                    text = await asyncio.wait_for(q.get(), timeout=HEARTBEAT_S)
                except asyncio.TimeoutError:
                    yield ": ping\n\n"           # 주석 줄 — 프록시 · 브라우저의 유휴 끊김 방지
                    continue
                yield text
        finally:
            self.unsubscribe(q)


class ReadingRelay:
    """ingest 의 reading hook → SSE reading 이벤트. imu 는 기기당 1초에 1건으로 줄인다."""

    def __init__(self, bc: Broadcaster):
        self.bc = bc
        self.last_imu: dict[str, int] = {}

    def __call__(self, r: dict):
        if r["type"] == "imu":
            last = self.last_imu.get(r["device_id"], 0)
            if r["received_at"] - last < IMU_MIN_GAP_MS:
                return
            self.last_imu[r["device_id"]] = r["received_at"]
        self.bc.publish("reading", {"device_id": r["device_id"], "type": r["type"], "room": r["room"],
                                    "seq": r["seq"], "ts": r["ts"], "received_at": r["received_at"],
                                    "data": r["data"]})


class StatusWatcher:
    """기기 상태가 바뀌면 status 이벤트를 보낸다.

    - status 메시지 · 데이터를 받은 즉시 해당 기기를 다시 계산 (offline · 복귀를 바로 알림)
    - stale 은 "아무 일도 안 일어남" 이라 이벤트가 없으므로 1초마다 전체를 다시 계산한다
    """

    def __init__(self, registry, bc: Broadcaster):
        self.registry, self.bc = registry, bc
        self.lock = threading.Lock()
        self.last: dict[str, str] = {}

    def check(self, device_id: str | None = None):
        now = int(time.time() * 1000)
        if device_id is None:
            devs = self.registry.snapshot(now)
        else:
            d = self.registry.get(device_id, now)
            devs = [d] if d else []
        changed = []
        with self.lock:
            for d in devs:
                if self.last.get(d["device_id"]) != d["status"]:
                    self.last[d["device_id"]] = d["status"]
                    changed.append(d)
        for d in changed:
            self.bc.publish("status", {"device_id": d["device_id"], "status": d["status"],
                                       "type": d["type"], "room": d["room"], "last_seen": d["last_seen"]})

    def on_reading(self, r: dict):
        self.check(r["device_id"])

    async def run(self, interval: float = 1.0):
        while True:
            try:
                self.check()
            except Exception:  # noqa: BLE001
                log.exception("상태 계산 실패")
            await asyncio.sleep(interval)
