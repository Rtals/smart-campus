# 스마트 캠퍼스 IoT 서비스

네트워크 구조 및 설계 기말 프로젝트 · 학번 202201650 · 토픽 prefix `inu/s0bba`

센서 시뮬레이터(sensor-sim)가 MQTT로 보내는 측정값을 FastAPI 앱 하나가 받아 **수집 · 검증 · 저장 · 상태 판정 · 경보 · 환기장치 제어**까지 처리하고, 같은 포트(8000)로 REST API · SSE · 대시보드 화면을 내보낸다.

```
sensor-sim ──MQTT(계정 sim)──▶ mosquitto ◀──MQTT(계정 bridge)── app (FastAPI + SQLite) ◀──HTTP·SSE(JWT)── 브라우저
  (기기 12대)                  (익명 거부 · ACL)                    호스트 포트 8000 하나만 공개
```

## 1. 필요한 것

- Docker Desktop (Docker Compose v2.20 이상)
- 호스트 포트 **8000** 이 비어 있을 것

Python 등 다른 설치는 필요 없다. 모든 구성 요소가 컨테이너 안에서 돈다.

## 2. 실행

```bash
git clone https://github.com/Rtals/smart-campus.git
cd smart-campus
docker compose up -d --build
```

- `.env` 없이 그대로 뜬다. 비밀번호는 compose.yaml 의 `${VAR:-기본값}` 으로 채점용 테스트 값이 들어간다.
- 처음에는 이미지 빌드로 1~2분 걸린다. 확인:

```bash
docker compose ps                                   # mosquitto · sim · app 모두 running, 공개 포트는 app 의 8000 하나
curl http://localhost:8000/api/v1/health            # {"status":"ok"}
docker compose logs sim | head -30                  # 시뮬레이터 시작 화면 — prefix · 방 · 기기 목록
```

### 비밀번호 바꾸기 (선택)

```bash
cp .env.example .env      # 값 수정 후
docker compose up -d --force-recreate
```

`.env` 는 `.gitignore` 에 있어 커밋되지 않는다. `JWT_SECRET` 을 비워 두면 앱이 시작할 때마다 무작위 키를 만든다(재시작하면 다시 로그인).

## 3. 대시보드

브라우저에서 **http://localhost:8000** 을 열고 로그인한다.

| 계정 | 비밀번호 | 할 수 있는 것 |
|---|---|---|
| `viewer` | `viewer-pass` | 방별 실시간 측정값 · 기기 상태 · 경보 보기 |
| `manager` | `manager-pass` | viewer 기능 + **제어** 탭에서 환기장치 켜기/끄기, 명령 기록 |

- 기기 상태: `online` / `stale`(측정값이 끊김) / `offline`(브로커 연결 끊김, LWT)
- 화면은 SSE(`/api/v1/events`)로 새 측정값 · 상태 변화 · 경보를 실시간으로 받는다.
- viewer 화면에는 제어 버튼이 없고, API로 명령을 보내도 403 으로 거부된다.

## 4. 고장을 넣어 보기

시뮬레이터의 `simctl` 로 고장을 만들고 대시보드에서 반응을 확인할 수 있다.

```bash
docker compose exec sim simctl list                         # 기기 · 연결 상태
docker compose exec sim simctl modes                        # 고장 모드 목록
docker compose exec sim simctl fault env-01 spike -d 30     # 이상치 → 경보
docker compose exec sim simctl fault env-02 silent -d 60    # 측정값 멈춤 → stale
docker compose exec sim simctl fault env-03 drop -d 30      # 연결 끊김 → offline → 복귀 시 online
docker compose exec sim simctl fault vent-01 no-ack         # ack 없음 → 상태 확인으로 판정
docker compose exec sim simctl clear                        # 모든 고장 해제
```

## 5. API

모든 경로는 `/api/v1` 아래에 있다. 인증은 `Authorization: Bearer <token>`, SSE 만 `?token=<token>`. 자동 문서는 http://localhost:8000/docs

| 메서드 · 경로 | 권한 | 설명 |
|---|---|---|
| `GET /health` | 없음 | 살아 있는지 확인 |
| `POST /auth/login` | 없음 | `{"username","password"}` → JWT |
| `GET /devices` | 로그인 | 기기 목록 · 상태 |
| `GET /readings?device_id=&from=&to=&limit=` | 로그인 | 저장된 측정값 (페이지 나눔) |
| `GET /alerts?from=&to=&limit=` | 로그인 | 경보 목록 |
| `POST /devices/{id}/commands` | manager | 환기장치 on/off. `Idempotency-Key` 헤더를 주면 같은 요청은 한 번만 실행 |
| `GET /events?token=` | 로그인 | SSE 실시간 스트림 |
| `GET /auth/me` · `/commands` · `/stats` | 로그인 | 계약 외 추가: 내 역할 · 명령 기록 · 수신/저장 통계 |

간단한 호출 예:

```bash
TOKEN=$(curl -s -X POST localhost:8000/api/v1/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"manager","password":"manager-pass"}' | python3 -c 'import sys,json;print(json.load(sys.stdin)["access_token"])')

curl -s localhost:8000/api/v1/devices -H "Authorization: Bearer $TOKEN"
curl -s -X POST localhost:8000/api/v1/devices/vent-01/commands \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: demo-1' -d '{"action":"on"}'
```

## 6. 저장소 구성

```
compose.yaml        mosquitto · sim · app 세 서비스, 호스트 포트는 app:8000 하나
sim.yaml            시뮬레이터 설정 (학번 · 방 3개 · 기기 12대)
grading.json        자동 채점 설정 (앱 계정 · MQTT 채점 계정)
.env.example        비밀번호 예시 (.env 는 커밋하지 않음)
mosquitto/          브로커 설정 — 익명 거부, 계정별 ACL, 시작 때 계정 파일을 만드는 entrypoint.sh
sensor-sim/         키트의 시뮬레이터 (수정 없음)
app/
  main.py           FastAPI 진입점 — 라우트 등록, 정적 파일 mount
  bridge.py         paho-mqtt 클라이언트 — 접속 · 재접속 · 구독 · 명령 발행
  ingest.py         MQTT 메시지 분류 → 검증 → 저장 · 상태 · 경보로 전달
  validate.py       측정값 형식 · 범위 검증
  devices.py        기기 목록 · online/stale/offline 판정 · seq 중복 판정
  store.py          SQLite 저장 (쓰기 전용 스레드)
  alerts.py         경보 규칙 · 구간 관리 · 중복 경보 억제
  commands.py       환기장치 명령 — ack 대기 · 재전송 · 상태 확인 · Idempotency-Key
  auth.py           로그인 · JWT 발급/검증 · 역할 확인
  sse.py            SSE 브로드캐스트
  static/           대시보드 (HTML · CSS · JS)
```

## 7. 정지 · 초기화

```bash
docker compose stop          # 멈춤 (데이터 유지)
docker compose start         # 다시 시작
docker compose down -v       # 컨테이너와 저장된 데이터(appdata 볼륨)까지 삭제
```

## 8. 자가 채점

키트의 공개 채점기로 점검한다. 채점기도 호스트 포트 8000 을 쓰므로 먼저 `docker compose stop` 으로 개발 스택을 멈춘다.

```bash
python3 <키트>/grader/grade.py <이 저장소 경로> --sim-dir <키트>/sensor-sim
```

결과는 `grade-report/report.md` 에 남는다.
