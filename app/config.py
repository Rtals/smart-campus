"""환경 변수에서 읽는 설정. 값은 compose.yaml 의 environment 로 주입된다."""
import os
import secrets

STUDENT_ID = os.environ.get("STUDENT_ID", "")
# 토픽 prefix (<앞칸>/<뒷칸>). 학번으로 정해지고 채점 때도 바뀌지 않는다.
TOPIC_PREFIX = os.environ.get("TOPIC_PREFIX", "").strip("/")

MQTT_HOST = os.environ.get("MQTT_HOST", "mosquitto")
MQTT_PORT = int(os.environ.get("MQTT_PORT", "1883"))
MQTT_USER = os.environ.get("MQTT_USER", "")
MQTT_PW = os.environ.get("MQTT_PW", "")

DB_PATH = os.environ.get("DB_PATH", "/data/app.db")

# JWT 서명 키: 기본값을 코드에 두지 않는다. 비어 있으면 기동할 때마다 무작위로 만든다
# (그 경우 앱이 재시작되면 이전 토큰은 무효가 된다 → 다시 로그인).
JWT_SECRET = os.environ.get("JWT_SECRET") or secrets.token_urlsafe(48)
JWT_TTL_S = int(os.environ.get("JWT_TTL_S", "86400"))

USERS = {
    "viewer": {"password": os.environ.get("VIEWER_PW", ""), "role": "viewer"},
    "manager": {"password": os.environ.get("MANAGER_PW", ""), "role": "manager"},
}
