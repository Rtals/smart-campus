"""기기 레지스트리 — 기기 목록 · 마지막 수신 시각 · 중복 판정 · 상태(online/stale/offline).

MQTT 수신 스레드가 쓰고 HTTP 요청 스레드가 읽으므로 모든 접근을 하나의 Lock 으로 보호한다.
시각은 전부 서버가 메시지를 받은 시각(epoch ms) 기준이다. 기기가 보낸 ts 는 어긋날 수 있다(skew).
"""
import threading
from collections import deque

# 계약 3절: 마지막 데이터 수신 후 이 시간(초)이 넘으면 stale. None = stale 판정 안 함
STALE_AFTER_S = {"vent": 90.0, "door": None}
STALE_DEFAULT_S = 30.0
# 기기별로 최근 seq 를 이만큼 기억해 중복을 판정한다. 이보다 오래된 seq 는 중복으로 본다.
DEDUP_WINDOW = 4096


class Device:
    __slots__ = ("device_id", "type", "room", "status_msg", "online_at", "first_seen",
                 "last_seen", "max_seq", "recent", "recent_set")

    def __init__(self, device_id: str, kind: str, room: str, now_ms: int):
        self.device_id, self.type, self.room = device_id, kind, room
        self.status_msg: str | None = None     # 마지막 …/status 내용 (online/offline)
        self.online_at: int | None = None      # 마지막으로 status=online 을 받은 시각
        self.first_seen = now_ms               # 이 기기를 처음 알게 된 시각
        self.last_seen: int | None = None      # 마지막 (정상) 데이터 수신 시각
        self.max_seq: int | None = None
        self.recent: deque = deque()
        self.recent_set: set = set()

    def status(self, now_ms: int) -> str:
        if self.status_msg == "offline":
            return "offline"
        limit = STALE_AFTER_S.get(self.type, STALE_DEFAULT_S)
        if limit is None:
            return "online"
        # 기준 시각: 마지막 데이터. 다만 방금 다시 접속(online)했거나 아직 데이터를 못 받았다면
        # 그 시각부터 센다 → 재접속 직후 "오래전 last_seen" 때문에 stale 로 깜빡이지 않는다.
        ref = max(self.last_seen or 0, self.online_at or self.first_seen)
        return "stale" if now_ms - ref > limit * 1000 else "online"

    def to_dict(self, now_ms: int) -> dict:
        return {"device_id": self.device_id, "type": self.type, "room": self.room,
                "status": self.status(now_ms), "last_seen": self.last_seen}


class Registry:
    def __init__(self, restored_max_seq: dict[str, int] | None = None):
        self.lock = threading.Lock()
        self.devices: dict[str, Device] = {}
        # DB 에 이미 있는 seq 이하는 "본 적 있음" 으로 친다 (앱만 재시작된 경우)
        self.restored = dict(restored_max_seq or {})

    def _get(self, device_id: str, kind: str, room: str, now_ms: int) -> Device:
        d = self.devices.get(device_id)
        if d is None:
            d = self.devices[device_id] = Device(device_id, kind, room, now_ms)
            d.max_seq = self.restored.get(device_id)
        elif room:
            d.room = room
        return d

    def touch(self, device_id: str, kind: str, room: str, now_ms: int):
        """데이터가 깨졌더라도 기기가 존재한다는 사실은 기록한다 (기기 목록용)."""
        with self.lock:
            self._get(device_id, kind, room, now_ms)

    def on_status(self, device_id: str, kind: str, room: str, text: str, now_ms: int):
        with self.lock:
            d = self._get(device_id, kind, room, now_ms)
            if text in ("online", "offline"):
                d.status_msg = text
                if text == "online":
                    d.online_at = now_ms

    def accept_reading(self, device_id: str, kind: str, room: str, seq, now_ms: int) -> bool:
        """정상 메시지 1건. 처음 보는 seq 면 True, 중복이면 False. 어느 쪽이든 수신 시각은 갱신한다."""
        with self.lock:
            d = self._get(device_id, kind, room, now_ms)
            d.last_seen = now_ms
            if seq in d.recent_set:
                return False
            if d.max_seq is not None and seq <= d.max_seq - DEDUP_WINDOW:
                return False
            restored = self.restored.get(device_id)
            if restored is not None and seq <= restored:
                return False
            d.recent.append(seq)
            d.recent_set.add(seq)
            if len(d.recent) > DEDUP_WINDOW:
                d.recent_set.discard(d.recent.popleft())
            if d.max_seq is None or seq > d.max_seq:
                d.max_seq = seq
            return True

    def get(self, device_id: str, now_ms: int) -> dict | None:
        with self.lock:
            d = self.devices.get(device_id)
            return d.to_dict(now_ms) if d else None

    def snapshot(self, now_ms: int) -> list[dict]:
        with self.lock:
            return [self.devices[k].to_dict(now_ms) for k in sorted(self.devices)]
