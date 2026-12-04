"""경보 — 계약 5절. "구간(episode) 하나에 경보 하나".

조건형 (env · co2 · power · occupancy · imu): 기기마다 구간 상태 하나
  - 조건을 만족하는 메시지 → 구간이 없으면 시작(경보 1건).
    닫힌 구간이 있고 닫힌 지 MERGE_GAP 이내면 같은 구간을 다시 연다(경보 없음). 넘었으면 새 구간(경보 1건).
  - 만족하지 않는 메시지 → 열린 구간을 닫는다 (닫힌 시각 = 그 메시지를 받은 시각).
door: 처음 open 을 받은 시각부터 closed 없이 DOOR_OPEN_LONG 이 지나면 경보 1건.
  메시지가 오지 않아도 시간이 흐르면 성립하므로 tick() 으로 1초마다 검사한다. 구간 시작 = open + 120초.

시각은 모두 서버가 메시지를 받은 시각(epoch ms). 기기 ts 는 어긋날 수 있다.
검증 · 중복 제거를 통과한 메시지만 들어온다 (ingest 의 reading hook).
"""
import logging
import math
import secrets
import threading
import time

log = logging.getLogger("alerts")

MERGE_GAP_MS = 60_000          # 구간이 끝나고 이 시간 안에 다시 만족하면 같은 구간
DOOR_OPEN_LONG_MS = 120_000    # 문이 열린 채 이 시간이 지나면 door_open_long

ALERT_OF_KIND = {"env": "overheat", "co2": "co2_high", "power": "overload",
                 "occupancy": "over_capacity", "imu": "fall", "door": "door_open_long"}


def imu_peak(data: dict) -> float:
    """샘플들 중 가속도 크기 √(ax²+ay²+az²) 의 최댓값 (g)."""
    return max(math.sqrt(r[0] ** 2 + r[1] ** 2 + r[2] ** 2) for r in data["samples"])


def condition(kind: str, data: dict) -> tuple[bool, str]:
    """(조건 만족 여부, 경보 메시지). 계약 5절 표의 숫자를 그대로 쓴다."""
    if kind == "env":
        t = data["temperature"]
        return t >= 30.0, f"온도 {t}°C"
    if kind == "co2":
        v = data["co2"]
        return v >= 2500, f"CO2 {v}ppm"
    if kind == "power":
        v = data["power"]
        return v >= 600, f"전력 {v}W"
    if kind == "occupancy":
        c, cap = data["count"], data["capacity"]
        return c > cap, f"인원 {c}명 / 정원 {cap}명"
    if kind == "imu":
        g = imu_peak(data)
        return g >= 2.5, f"낙상 감지 {g:.2f}g"
    return False, ""


class Episode:
    __slots__ = ("open", "ended_at", "alert_id")

    def __init__(self, alert_id: str):
        self.open = True
        self.ended_at: int | None = None
        self.alert_id = alert_id


class AlertEngine:
    def __init__(self, store, on_alert=None):
        self.store = store
        self.on_alert = on_alert                     # 새 경보마다 호출 (SSE)
        self.lock = threading.Lock()                 # MQTT 스레드(on_reading)와 이벤트 루프(tick)가 같이 쓴다
        self.episodes: dict[str, Episode] = {}       # device_id → 조건형 구간 상태
        self.door_open: dict[str, dict] = {}         # device_id → {"since": ms, "room": str, "alerted": bool}
        self.created = 0

    # ---------- 입력 ----------
    def on_reading(self, r: dict):
        kind, did, t = r["type"], r["device_id"], r["received_at"]
        if kind == "door":
            self._door(did, r["room"], r["data"]["state"], t)
            return
        if kind not in ALERT_OF_KIND:
            return
        hit, msg = condition(kind, r["data"])
        new_alert = None
        with self.lock:
            ep = self.episodes.get(did)
            if hit:
                if ep is None or (not ep.open and t - ep.ended_at > MERGE_GAP_MS):
                    new_alert = self._make(ALERT_OF_KIND[kind], did, r["room"], t, msg)
                    self.episodes[did] = Episode(new_alert["alert_id"])
                elif not ep.open:
                    ep.open, ep.ended_at = True, None     # 60초 안에 재발 → 같은 구간으로 이어 본다
            elif ep is not None and ep.open:
                ep.open, ep.ended_at = False, t
        if new_alert:
            self._emit(new_alert)

    def _door(self, did: str, room: str, state: str, t: int):
        with self.lock:
            if state == "open":
                # 이미 열려 있으면 처음 열린 시각을 유지한다 (open 이 반복돼도 갱신하지 않음)
                self.door_open.setdefault(did, {"since": t, "room": room, "alerted": False})
            else:
                self.door_open.pop(did, None)

    def tick(self, now_ms: int | None = None):
        """1초마다 호출: door 가 열린 채 120초를 넘었는지 본다."""
        now_ms = now_ms or int(time.time() * 1000)
        due = []
        with self.lock:
            for did, st in self.door_open.items():
                if not st["alerted"] and now_ms - st["since"] >= DOOR_OPEN_LONG_MS:
                    st["alerted"] = True
                    secs = (now_ms - st["since"]) // 1000
                    due.append(self._make("door_open_long", did, st["room"], st["since"] + DOOR_OPEN_LONG_MS,
                                          f"문 열림 {secs}초 지속"))
        for a in due:
            self._emit(a)

    # ---------- 출력 ----------
    def _make(self, typ: str, did: str, room: str, started_at: int, message: str) -> dict:
        return {"alert_id": f"a-{secrets.token_hex(5)}", "type": typ, "device_id": did, "room": room,
                "started_at": started_at, "created_at": int(time.time() * 1000), "message": message}

    def _emit(self, alert: dict):
        self.created += 1
        log.info("경보 %s %s %s (%s)", alert["alert_id"], alert["type"], alert["device_id"], alert["message"])
        self.store.add_alert(alert)
        if self.on_alert:
            self.on_alert(alert)
