"""수신 파이프라인 — MQTT 메시지 1건을 분류 · 검증 · 중복 제거하고 저장/알림으로 넘긴다.

토픽 = <prefix(2칸)>/<room>/<type>/<device_id>[/<꼬리>]
  꼬리 없음 → 측정값(JSON)   status → online/offline 글자   ack → 환기장치 결과   cmd → 앱이 보낸 명령(무시)

방 이름은 코드에 적지 않는다. 받은 토픽 · 메시지에서 읽는다.
paho 의 네트워크 스레드 하나에서만 호출되므로 이 클래스 자체는 순서대로 실행된다.
"""
import logging
import threading
from collections import Counter

import validate
from devices import DUP, RESET

log = logging.getLogger("ingest")


class Ingest:
    def __init__(self, prefix: str, registry, store):
        self.prefix = prefix.strip("/")
        self.depth = len(self.prefix.split("/"))
        self.registry, self.store = registry, store
        self.lock = threading.Lock()
        self.counts = Counter()          # received · stored · duplicate · status · ack ...
        self.invalid = Counter()         # 버린 사유별 개수
        self.reading_hooks = []          # 새 측정값마다 호출: fn(reading: dict)   (SSE · 경보)
        self.status_hooks = []           # status 메시지마다 호출: fn(device_id)
        self.ack_hooks = []              # ack 메시지마다 호출: fn(payload: bytes, recv_ms)

    def _count(self, key, invalid=False):
        with self.lock:
            (self.invalid if invalid else self.counts)[key] += 1

    def stats(self) -> dict:
        with self.lock:
            return {"counts": dict(self.counts), "invalid": dict(self.invalid),
                    "invalid_total": sum(self.invalid.values())}

    def handle(self, topic: str, payload: bytes, recv_ms: int):
        parts = topic.split("/")
        if parts[:self.depth] != self.prefix.split("/"):
            self._count("foreign_topic")
            return
        rest = parts[self.depth:]
        if len(rest) == 3:
            self._on_data(rest[0], rest[1], rest[2], payload, recv_ms)
        elif len(rest) == 4 and rest[3] == "status":
            self._count("status")
            text = payload.decode("utf-8", "replace").strip()
            self.registry.on_status(rest[2], rest[1], rest[0], text, recv_ms)
            for fn in self.status_hooks:
                self._call(fn, rest[2])
        elif len(rest) == 4 and rest[3] == "ack":
            self._count("ack")
            for fn in self.ack_hooks:
                self._call(fn, payload, recv_ms)
        elif len(rest) == 4 and rest[3] == "cmd":
            self._count("cmd_echo")
        else:
            self._count("unknown_topic")

    def _on_data(self, topic_room: str, kind: str, device_id: str, payload: bytes, recv_ms: int):
        self._count("received")
        msg, err = validate.parse(payload)
        if err is None and msg["device_id"] != device_id:
            err = "device_id_mismatch"
        if err is None:
            err = validate.check_data(kind, msg["data"])
        room = msg.get("room") if msg and isinstance(msg.get("room"), str) and msg["room"] else topic_room
        if err is not None:
            # 깨진 메시지는 저장 · 경보 · SSE 에 쓰지 않는다. 기기가 있다는 것만 기록한다.
            self._count(err, invalid=True)
            self.registry.touch(device_id, kind, room, recv_ms)
            return
        verdict = self.registry.accept_reading(device_id, kind, room, msg["seq"], recv_ms)
        if verdict == DUP:
            self._count("duplicate")
            return
        if verdict == RESET:
            self._count("seq_reset")
            self.store.archive_device(device_id, recv_ms)
        self._count("stored")
        reading = {"device_id": device_id, "type": kind, "room": room, "seq": msg["seq"],
                   "ts": msg["ts"], "received_at": recv_ms, "data": msg["data"]}
        self.store.add_reading(device_id, msg["seq"], msg["ts"], recv_ms, msg["data"])
        for fn in self.reading_hooks:
            self._call(fn, reading)

    @staticmethod
    def _call(fn, *args):
        try:
            fn(*args)
        except Exception:  # noqa: BLE001 — 후속 처리 하나가 죽어도 수신은 계속돼야 한다
            log.exception("hook 실패: %s", getattr(fn, "__name__", fn))
