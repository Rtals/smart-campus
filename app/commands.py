"""환기장치 제어 — Pub/Sub 위의 요청/응답 (상관 ID · 타임아웃 · 멱등성).

흐름
  1) cmd_id 를 새로 만들고 <prefix>/<room>/vent/<id>/cmd 로 {"cmd_id", "action"} 을 QoS 1 발행
  2) 기다리는 동안 두 가지 증거를 본다
     - ack     : …/ack 의 cmd_id 가 같음 → acked (result 가 ok 가 아니면 failed)
     - 상태확인 : vent 측정값의 last_cmd == cmd_id 이고 state == action
                 → ack 를 STATE_GRACE_S 만큼 더 기다렸다가 오지 않으면 state_confirmed
  3) RETRY_AFTER_S 까지 ack 도 상태 확인도 없으면 "같은 cmd_id" 로 한 번 재전송
     (vent 는 같은 cmd_id 를 중복으로 알아보고 상태를 다시 바꾸지 않는다)
  4) DEADLINE_S 가 지나면 failed. 계약의 15초 안에 반드시 응답한다.

멱등성: Idempotency-Key 가 IDEM_TTL_S 안에 다시 오면 저장해 둔 응답을 그대로 돌려주고 MQTT 를 보내지 않는다.
같은 키의 요청이 동시에 오면 먼저 온 요청의 결과를 함께 기다린다.

스레드: ack · 측정값은 paho 스레드에서 들어오므로 call_soon_threadsafe 로 이벤트 루프에 넘겨 처리한다.
대기 중인 명령 표(pending)는 이벤트 루프 안에서만 만지므로 별도 Lock 이 필요 없다.
"""
import asyncio
import json
import logging
import secrets
import time

log = logging.getLogger("commands")

DEADLINE_S = 12.0        # 이 시간 안에 결론을 낸다 (계약: 15초 안에 응답)
RETRY_AFTER_S = 5.0      # ack 도 상태 확인도 없으면 이때 같은 cmd_id 로 1회 재전송
STATE_GRACE_S = 2.0      # 측정값으로 상태를 확인한 뒤 ack 를 더 기다리는 시간
IDEM_TTL_S = 600.0       # Idempotency-Key 유지 시간 (10분)


def now_ms() -> int:
    return int(time.time() * 1000)


class Pending:
    __slots__ = ("cmd_id", "device_id", "action", "event", "ack", "state_ok_at")

    def __init__(self, cmd_id: str, device_id: str, action: str):
        self.cmd_id, self.device_id, self.action = cmd_id, device_id, action
        self.event = asyncio.Event()          # ack 또는 상태 확인이 들어오면 깨운다
        self.ack: dict | None = None
        self.state_ok_at: float | None = None


class CommandManager:
    def __init__(self, bridge, registry, store, prefix: str):
        self.bridge, self.registry, self.store = bridge, registry, store
        self.prefix = prefix.strip("/")
        self.loop: asyncio.AbstractEventLoop | None = None
        self.pending: dict[str, Pending] = {}                  # cmd_id → 대기 중인 명령
        self.idem: dict[str, tuple[float, asyncio.Future]] = {}  # key → (만든 시각, 결과 Future)
        self.vent_state: dict[str, str] = {}                   # device_id → 마지막으로 본 state
        self.sent = 0

    def bind(self, loop: asyncio.AbstractEventLoop):
        self.loop = loop

    # ---------- paho 스레드에서 호출 → 이벤트 루프로 넘김 ----------
    def on_ack_threadsafe(self, payload: bytes, recv_ms: int):
        try:
            ack = json.loads(payload)
        except (ValueError, UnicodeDecodeError):
            return
        if isinstance(ack, dict) and self.loop:
            self.loop.call_soon_threadsafe(self._on_ack, ack, recv_ms)

    def on_reading_threadsafe(self, r: dict):
        if r["type"] == "vent" and self.loop:
            self.loop.call_soon_threadsafe(self._on_vent, r)

    # ---------- 이벤트 루프 안 ----------
    def _on_ack(self, ack: dict, recv_ms: int):
        cmd_id = str(ack.get("cmd_id"))
        if ack.get("state") in ("on", "off") and ack.get("device_id"):
            self.vent_state[ack["device_id"]] = ack["state"]
        p = self.pending.get(cmd_id)
        if p is None:
            # 이미 응답을 끝낸 명령의 늦은 ack — 기록만 남긴다
            self.store.mark_late_ack(cmd_id, recv_ms)
            log.info("늦은 ack %s (%s)", cmd_id, ack.get("result"))
            return
        if p.ack is None:
            p.ack = ack
            p.event.set()

    def _on_vent(self, r: dict):
        data = r["data"]
        self.vent_state[r["device_id"]] = data["state"]
        p = self.pending.get(str(data.get("last_cmd")))
        if p and data["state"] == p.action and p.state_ok_at is None:
            p.state_ok_at = time.monotonic()
            p.event.set()

    # ---------- 요청 처리 ----------
    async def execute(self, device_id: str, room: str, action: str, user: str, idem_key: str | None) -> dict:
        if idem_key:
            self._expire_idem()
            hit = self.idem.get(idem_key)
            if hit:
                # 같은 키: 진행 중이면 끝날 때까지 기다리고, 끝났으면 저장된 응답 그대로 (MQTT 재발행 없음)
                return await asyncio.shield(hit[1])
            fut = self.loop.create_future()
            self.idem[idem_key] = (time.monotonic(), fut)
            try:
                resp = await self._run(device_id, room, action, user, idem_key)
            except BaseException:
                self.idem.pop(idem_key, None)       # 예외로 끝난 키는 남기지 않아 다시 시도할 수 있게
                if not fut.done():
                    fut.cancel()                    # 같은 키로 기다리던 요청도 함께 끝낸다
                raise
            fut.set_result(resp)
            return resp
        return await self._run(device_id, room, action, user, None)

    def _expire_idem(self):
        cut = time.monotonic() - IDEM_TTL_S
        for k in [k for k, (t, f) in self.idem.items() if t < cut and f.done()]:
            del self.idem[k]

    async def _run(self, device_id: str, room: str, action: str, user: str, idem_key: str | None) -> dict:
        cmd_id = f"c-{secrets.token_hex(6)}"
        topic = f"{self.prefix}/{room}/vent/{device_id}/cmd"
        payload = json.dumps({"cmd_id": cmd_id, "action": action})
        p = Pending(cmd_id, device_id, action)
        self.pending[cmd_id] = p
        t0 = time.monotonic()
        created = now_ms()
        retried = False
        try:
            self._publish(topic, payload)
            while True:
                elapsed = time.monotonic() - t0
                if p.ack is not None:
                    ok = p.ack.get("result") == "ok"
                    result, state = ("acked" if ok else "failed"), p.ack.get("state")
                    break
                if p.state_ok_at is not None and time.monotonic() - p.state_ok_at >= STATE_GRACE_S:
                    result, state = "state_confirmed", action
                    break
                if elapsed >= DEADLINE_S:
                    if p.state_ok_at is not None:
                        result, state = "state_confirmed", action
                    else:
                        result, state = "failed", self.vent_state.get(device_id)
                    break
                if not retried and p.state_ok_at is None and elapsed >= RETRY_AFTER_S:
                    retried = True
                    log.warning("%s: %.0f초 동안 ack · 상태 확인 없음 → 같은 cmd_id 로 재전송", cmd_id, elapsed)
                    self._publish(topic, payload)
                # 다음 판단 시점까지 (또는 ack · 상태 확인이 들어올 때까지) 기다린다 — 블로킹 없음
                wake = [DEADLINE_S - elapsed]
                if not retried and p.state_ok_at is None:
                    wake.append(RETRY_AFTER_S - elapsed)
                if p.state_ok_at is not None:
                    wake.append(STATE_GRACE_S - (time.monotonic() - p.state_ok_at))
                p.event.clear()
                try:
                    await asyncio.wait_for(p.event.wait(), timeout=max(0.01, min(wake)))
                except asyncio.TimeoutError:
                    pass
        finally:
            self.pending.pop(cmd_id, None)
        took = time.monotonic() - t0
        log.info("명령 %s %s %s → %s (state=%s, %.1f초, 재전송=%s)", cmd_id, device_id, action, result, state,
                 took, retried)
        self.store.add_command({"cmd_id": cmd_id, "device_id": device_id, "action": action, "result": result,
                                "state": state, "requested_by": user, "idempotency_key": idem_key,
                                "created_at": created, "finished_at": now_ms(), "retried": int(retried)})
        return {"cmd_id": cmd_id, "result": result, "state": state}

    def _publish(self, topic: str, payload: str):
        self.bridge.publish(topic, payload, qos=1)
        self.sent += 1
