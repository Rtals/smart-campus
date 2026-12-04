"""기기 레지스트리 — 기기 목록 · 마지막 수신 시각 · 중복 판정 · 상태(online/stale/offline).

MQTT 수신 스레드가 쓰고 HTTP 요청 스레드가 읽으므로 모든 접근을 하나의 Lock 으로 보호한다.
시각은 전부 서버가 메시지를 받은 시각(epoch ms) 기준이다. 기기가 보낸 ts 는 어긋날 수 있다(skew).
"""
import threading
from collections import deque

# 계약 3절: 마지막 데이터 수신 후 이 시간(초)이 넘으면 stale. None = stale 판정 안 함
STALE_AFTER_S = {"vent": 90.0, "door": None}
STALE_DEFAULT_S = 30.0
# 기기별로 최근 seq 를 이만큼 기억해 중복을 판정한다.
DEDUP_WINDOW = 4096
# seq 가 지금까지 본 최대값보다 이만큼 넘게 뒤로 가면 "기기(시뮬레이터)가 재시작해 seq 를 1부터 다시 센다" 로 본다.
# 한 MQTT 연결 안에서는 순서가 뒤바뀌지 않고, dup 고장은 같은 seq 를 반복할 뿐이라 오판하지 않는다.
SEQ_RESET_GAP = 20

NEW, DUP, RESET = "new", "dup", "reset"


class Device:
    __slots__ = ("device_id", "type", "room", "status_msg", "online_at", "first_seen",
                 "last_seen", "max_seq", "floor", "recent", "recent_set")

    def __init__(self, device_id: str, kind: str, room: str, now_ms: int):
        self.device_id, self.type, self.room = device_id, kind, room
        self.status_msg: str | None = None     # 마지막 …/status 내용 (online/offline)
        self.online_at: int | None = None      # 마지막으로 status=online 을 받은 시각
        self.first_seen = now_ms               # 이 기기를 처음 알게 된 시각
        self.last_seen: int | None = None      # 마지막 (정상) 데이터 수신 시각
        self.max_seq: int | None = None
        self.floor: int | None = None          # 앱 재시작 시 DB 에서 복원한 seq 상한 (이하는 이미 저장됨)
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
        # 앱만 재시작된 경우: DB 에 이미 있는 seq 이하는 "본 적 있음" 으로 친다.
        # (기기도 재시작했다면 seq 가 크게 뒤로 가므로 accept_reading 이 RESET 으로 판단한다)
        self.restored = dict(restored_max_seq or {})

    def _get(self, device_id: str, kind: str, room: str, now_ms: int) -> Device:
        d = self.devices.get(device_id)
        if d is None:
            d = self.devices[device_id] = Device(device_id, kind, room, now_ms)
            d.max_seq = d.floor = self.restored.get(device_id)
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

    def accept_reading(self, device_id: str, kind: str, room: str, seq, now_ms: int) -> str:
        """정상 메시지 1건 → NEW(처음 보는 seq) · DUP(중복) · RESET(기기 재시작 감지, 이 메시지는 새 것).
        어느 쪽이든 마지막 수신 시각은 갱신한다."""
        with self.lock:
            d = self._get(device_id, kind, room, now_ms)
            d.last_seen = now_ms
            result = NEW
            if d.max_seq is not None and (seq < d.max_seq - SEQ_RESET_GAP or (seq == 1 and d.max_seq > 1)):
                # seq 가 1로 돌아왔거나 크게 뒤로 감 → 기기가 다시 시작했다. 판정 기준을 처음부터 다시 쌓는다.
                d.recent.clear()
                d.recent_set.clear()
                d.max_seq = d.floor = None
                result = RESET
            elif seq in d.recent_set or (d.floor is not None and seq <= d.floor):
                return DUP
            d.recent.append(seq)
            d.recent_set.add(seq)
            if len(d.recent) > DEDUP_WINDOW:
                d.recent_set.discard(d.recent.popleft())
            if d.max_seq is None or seq > d.max_seq:
                d.max_seq = seq
            return result

    def get(self, device_id: str, now_ms: int) -> dict | None:
        with self.lock:
            d = self.devices.get(device_id)
            return d.to_dict(now_ms) if d else None

    def snapshot(self, now_ms: int) -> list[dict]:
        with self.lock:
            return [self.devices[k].to_dict(now_ms) for k in sorted(self.devices)]
