"""MQTT 연결 — 브로커를 구독해 수신 파이프라인으로 넘기고, 명령을 발행한다.

- paho-mqtt 2.x: Client 를 만들 때 CallbackAPIVersion.VERSION2 를 반드시 지정한다.
- 구독은 on_connect 안에서 한다 → 브로커가 재시작돼 다시 접속해도 자동으로 다시 구독된다.
- loop_start() 로 별도 네트워크 스레드에서 돈다. 콜백은 그 스레드에서 실행되므로
  asyncio 쪽(SSE)으로 넘길 때는 loop.call_soon_threadsafe 를 쓴다 (sse.py).
"""
import logging
import secrets
import time

import paho.mqtt.client as mqtt

log = logging.getLogger("bridge")


class Bridge:
    def __init__(self, host: str, port: int, username: str, password: str, prefix: str, on_message):
        self.host, self.port, self.prefix = host, port, prefix.strip("/")
        self.sub_topic = f"{self.prefix}/#"
        self.on_message_cb = on_message
        self.connected = False
        # client_id 가 겹치면 브로커가 먼저 붙은 쪽을 끊는다 → 실행마다 고유하게
        c = mqtt.Client(callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
                        client_id=f"app-bridge-{secrets.token_hex(4)}", protocol=mqtt.MQTTv311,
                        clean_session=True)
        if username:
            c.username_pw_set(username, password)
        c.reconnect_delay_set(min_delay=1, max_delay=10)
        c.on_connect = self._on_connect
        c.on_disconnect = self._on_disconnect
        c.on_subscribe = self._on_subscribe
        c.on_message = self._on_message
        self.client = c

    def start(self):
        # connect_async + loop_start: 브로커가 아직 안 떴어도 백그라운드에서 계속 재시도한다
        self.client.connect_async(self.host, self.port, keepalive=30)
        self.client.loop_start()

    def stop(self):
        self.client.disconnect()
        self.client.loop_stop()

    def publish(self, topic: str, payload: str, qos: int = 1):
        return self.client.publish(topic, payload, qos=qos)

    # ---------- 콜백 (paho 네트워크 스레드) ----------
    def _on_connect(self, client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            log.error("브로커 접속 거부: %s (계정 · 비밀번호 확인)", reason_code)
            return
        self.connected = True
        log.info("브로커 접속 %s:%s → 구독 %s", self.host, self.port, self.sub_topic)
        client.subscribe(self.sub_topic, qos=1)

    def _on_subscribe(self, client, userdata, mid, reason_codes, properties):
        # ACL 에 막히면 오류 없이 조용히 실패한다 → SUBACK 반환 코드를 직접 확인한다
        for rc in reason_codes:
            if rc.is_failure:
                log.error("구독 거부: %s (%s) — ACL 확인", self.sub_topic, rc)

    def _on_disconnect(self, client, userdata, flags, reason_code, properties):
        self.connected = False
        log.warning("브로커 연결 끊김 (%s) — 자동 재접속", reason_code)

    def _on_message(self, client, userdata, msg):
        recv_ms = int(time.time() * 1000)        # 판정 기준 = 서버가 받은 시각
        try:
            self.on_message_cb(msg.topic, msg.payload, recv_ms)
        except Exception:  # noqa: BLE001 — 한 건의 오류로 수신 스레드가 죽으면 안 된다
            log.exception("메시지 처리 실패: %s", msg.topic)
