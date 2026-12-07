/* 기기 종류별로 "어떤 값을 어떤 타일 · 그래프로 보여 줄지" 정의한다.
   기준선(limit)은 계약 5절의 경보 조건과 같은 값이다. 화면에 선으로 보여 줄 뿐, 경보 판정은 서버가 한다.
   방 이름 · 기기 배치는 여기에 적지 않는다 (받은 기기 목록으로 화면을 만든다). */

/** 방 안에서 타일을 놓는 순서 */
export const TYPE_ORDER = ["env", "co2", "occupancy", "power", "vent", "door", "imu"];

export const TYPE_NAME = {
  env: "온습도", co2: "CO₂", occupancy: "재실", power: "전력", vent: "환기장치", door: "출입문", imu: "IMU",
};

/** 경보 type (계약 5절) → 화면 이름 */
export const ALERT_NAME = {
  overheat: "과열", co2_high: "CO₂ 높음", overload: "과부하",
  over_capacity: "정원 초과", door_open_long: "문 열림 방치", fall: "낙상",
};

const fix = (v, n) => (typeof v === "number" ? v.toFixed(n) : "—");

/** imu 한 메시지의 샘플 중 가장 큰 가속도 크기 √(ax²+ay²+az²) — 낙상 판정과 같은 식 */
function imuPeak(data) {
  let peak = 0;
  for (const s of data.samples || []) peak = Math.max(peak, Math.hypot(s[0], s[1], s[2]));
  return peak;
}

/*
  kind   : "line"(숫자 선 그래프) | "state"(on/off · open/closed 띠 그래프)
  value  : data → 그래프에 찍을 숫자 (state 는 0/1)
  text   : data → 타일의 큰 글자
  sub    : data → 타일의 작은 설명 (선택)
  limit  : data → 기준선 값 (선택), over: (값, data) → 기준을 넘었는가
  alert  : 이 값에서 나는 경보 type (선택). 경보가 있고 지금 값이 조건을 만족하는 동안 이 타일에 빨간 테두리
  gapMs  : 이 간격보다 오래 데이터가 없으면 선을 끊는다 (끊김 · 멈춤이 그래프에 드러나게)
*/
export const TILES = {
  env: [
    {
      key: "temperature", alert: "overheat", label: "온도", unit: "°C", color: "#ce9178", gapMs: 15000,
      value: (d) => d.temperature, text: (d) => fix(d.temperature, 1),
      limit: () => 30, limitText: "30°C", over: (v) => v >= 30,
    },
    {
      key: "humidity", label: "습도", unit: "%", color: "#4fc1ff", gapMs: 15000,
      value: (d) => d.humidity, text: (d) => fix(d.humidity, 1),
    },
  ],
  co2: [
    {
      key: "co2", alert: "co2_high", label: "CO₂", unit: "ppm", color: "#b5cea8", gapMs: 30000,
      value: (d) => d.co2, text: (d) => fix(d.co2, 0),
      limit: () => 2500, limitText: "2500ppm", over: (v) => v >= 2500,
    },
  ],
  occupancy: [
    {
      key: "count", alert: "over_capacity", label: "재실 인원", unit: "명", color: "#c586c0", gapMs: 30000,
      value: (d) => d.count, text: (d) => `${fix(d.count, 0)} / ${fix(d.capacity, 0)}`,
      sub: (d) => `정원 ${d.capacity}명`,
      limit: (d) => d.capacity, limitText: "정원", over: (v, d) => v > d.capacity,
    },
  ],
  power: [
    {
      key: "power", alert: "overload", label: "전력", unit: "W", color: "#dcdcaa", gapMs: 8000,
      value: (d) => d.power, text: (d) => fix(d.power, 1),
      sub: (d) => `누적 ${fix(d.energy, 1)} Wh`,
      limit: () => 600, limitText: "600W", over: (v) => v >= 600,
    },
  ],
  vent: [
    {
      key: "state", label: "환기장치", kind: "state", color: "#3794ff", states: ["off", "on"],
      value: (d) => (d.state === "on" ? 1 : 0), text: (d) => (d.state === "on" ? "ON" : "OFF"),
      sub: (d) => `전력 ${fix(d.power, 1)} W`,
    },
  ],
  door: [
    {
      key: "state", alert: "door_open_long", label: "출입문", kind: "state", color: "#cca700", states: ["closed", "open"],
      value: (d) => (d.state === "open" ? 1 : 0), text: (d) => (d.state === "open" ? "열림" : "닫힘"),
    },
  ],
  imu: [
    {
      key: "peak", alert: "fall", label: "가속도 (낙상)", unit: "g", color: "#4ec9b0", gapMs: 3000,
      value: imuPeak, text: (d) => fix(imuPeak(d), 2),
      sub: (d) => `${d.hz}Hz · ${(d.samples || []).length}샘플 중 최대`,
      limit: () => 2.5, limitText: "2.5g", over: (v) => v >= 2.5,
    },
  ],
};
