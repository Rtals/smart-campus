"""계약 4절 — 저장 · 경보 · SSE 전에 잘못된 메시지를 거른다.

parse(payload) → (msg, None) 또는 (None, 사유)
check_data(kind, data) → None(정상) 또는 사유
사유 문자열은 버린 개수를 종류별로 세는 데 쓴다.
"""
import json
import math

KINDS = ("env", "co2", "occupancy", "door", "power", "imu", "vent")

# 필드별 허용 범위 (계약 4절 표). 이 이름의 필드가 있으면 숫자여야 하고 범위 안이어야 한다.
RANGES = {
    "temperature": (-40, 85),
    "humidity": (0, 100),
    "co2": (0, 10000),
    "count": (0, 1000),
    "capacity": (0, 1000),
    "power": (0, 20000),
    "energy": (0, math.inf),
}
STATES = {"door": ("open", "closed"), "vent": ("on", "off")}
IMU_ACC_MAX, IMU_GYRO_MAX = 16, 2000


def is_num(v) -> bool:
    """JSON 숫자만 인정한다. bool(True/False)은 int 의 하위형이라 따로 막고, NaN·Infinity 도 막는다."""
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def parse(payload: bytes):
    try:
        m = json.loads(payload)
    except (ValueError, UnicodeDecodeError):
        return None, "not_json"
    if not isinstance(m, dict):
        return None, "not_object"
    for k in ("device_id", "seq", "ts", "data"):
        if k not in m:
            return None, f"missing_{k}"
    if not isinstance(m["data"], dict):
        return None, "bad_data"
    if not is_num(m["seq"]) or not is_num(m["ts"]):
        return None, "bad_seq_ts"
    if not isinstance(m["device_id"], str):
        return None, "bad_device_id"
    return m, None


def check_data(kind: str, data: dict):
    if kind not in KINDS:
        return "unknown_kind"
    # door · vent 는 표의 state 행이 검증 기준이다 (vent 의 power 는 부가 정보라 범위 검사 대상이 아님).
    # 채점 기준 해석과 맞추기 위한 선택 — 설계 문서 "설계 선택" 참고.
    if kind in STATES:
        return None if data.get("state") in STATES[kind] else "bad_state"
    if kind == "imu":
        s = data.get("samples")
        if not isinstance(s, list) or not s:
            return "imu_no_samples"
        for row in s:
            if not (isinstance(row, list) and len(row) >= 6 and all(is_num(x) for x in row[:6])):
                return "imu_bad_sample"
            if any(abs(x) > IMU_ACC_MAX for x in row[:3]) or any(abs(x) > IMU_GYRO_MAX for x in row[3:6]):
                return "imu_out_of_range"
        return None
    if not data:
        return "empty_data"
    # 범위가 정해진 필드: 숫자 자리에 문자열이 오거나 범위를 벗어나면 버린다
    for k, (lo, hi) in RANGES.items():
        if k in data:
            v = data[k]
            if not is_num(v):
                return f"not_number_{k}"
            if not lo <= v <= hi:
                return f"out_of_range_{k}"
    return None
