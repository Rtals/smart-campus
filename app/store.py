"""SQLite 저장소.

- 쓰기: 전용 스레드 하나가 큐에서 꺼내 FLUSH_S 마다 한 트랜잭션으로 묶어 INSERT 한다.
  (SQLite 는 동시에 한 명만 쓸 수 있으므로 쓰는 쪽을 하나로 모으면 잠금 경합이 없다)
- 읽기: 요청마다 새 연결. WAL 모드라 쓰는 중에도 읽기가 막히지 않는다.
- 중복: readings 의 PRIMARY KEY(device_id, seq) + INSERT OR IGNORE 가 마지막 방어선이다.
"""
import json
import logging
import queue
import sqlite3
import threading
from pathlib import Path

log = logging.getLogger("store")

FLUSH_S = 0.2
BATCH_MAX = 2000

SCHEMA = """
CREATE TABLE IF NOT EXISTS readings (
    device_id   TEXT    NOT NULL,
    seq         INTEGER NOT NULL,
    ts          INTEGER NOT NULL,
    received_at INTEGER NOT NULL,
    data        TEXT    NOT NULL,
    PRIMARY KEY (device_id, seq)
) WITHOUT ROWID;
-- 기기가 재시작해 seq 를 1부터 다시 세면, 그 기기의 이전 데이터를 여기로 옮긴다
-- (readings 에서는 같은 (device_id, seq) 가 한 번만 나와야 하므로)
CREATE TABLE IF NOT EXISTS readings_archive (
    device_id   TEXT    NOT NULL,
    seq         INTEGER NOT NULL,
    ts          INTEGER NOT NULL,
    received_at INTEGER NOT NULL,
    data        TEXT    NOT NULL,
    archived_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS alerts (
    alert_id    TEXT    PRIMARY KEY,
    type        TEXT    NOT NULL,
    device_id   TEXT    NOT NULL,
    room        TEXT    NOT NULL,
    started_at  INTEGER NOT NULL,
    created_at  INTEGER NOT NULL,
    message     TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS alerts_created ON alerts(created_at);
-- 환기장치 명령 이력 (누가 · 언제 · 결과). late_ack_at = 응답을 끝낸 뒤에 도착한 ack 시각
CREATE TABLE IF NOT EXISTS commands (
    cmd_id          TEXT    PRIMARY KEY,
    device_id       TEXT    NOT NULL,
    action          TEXT    NOT NULL,
    result          TEXT    NOT NULL,
    state           TEXT,
    requested_by    TEXT    NOT NULL,
    idempotency_key TEXT,
    created_at      INTEGER NOT NULL,
    finished_at     INTEGER NOT NULL,
    retried         INTEGER NOT NULL,
    late_ack_at     INTEGER
);
"""
# 쓰기 큐 항목 종류 — 하나의 큐로 보내 순서를 지킨다
READING, ARCHIVE, ALERT, COMMAND, LATE_ACK = "reading", "archive", "alert", "command", "late_ack"
ALERT_FIELDS = ("alert_id", "type", "device_id", "room", "started_at", "created_at", "message")
COMMAND_FIELDS = ("cmd_id", "device_id", "action", "result", "state", "requested_by", "idempotency_key",
                  "created_at", "finished_at", "retried")


class Store:
    def __init__(self, path: str):
        self.path = path
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        c = self._connect()
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript(SCHEMA)
        c.close()
        self.q: queue.Queue = queue.Queue()
        self.stop_evt = threading.Event()
        self.written = 0
        self.thread = threading.Thread(target=self._writer, name="db-writer", daemon=True)

    def _connect(self) -> sqlite3.Connection:
        c = sqlite3.connect(self.path, timeout=10)
        c.execute("PRAGMA synchronous=NORMAL")
        return c

    def start(self):
        self.thread.start()

    def stop(self):
        self.stop_evt.set()
        self.thread.join(timeout=5)

    # ---------- 쓰기 ----------
    def add_reading(self, device_id: str, seq: int, ts: int, received_at: int, data: dict):
        """다른 스레드(MQTT 수신)에서 호출. 큐에 넣기만 하고 바로 돌아온다."""
        self.q.put((READING, (device_id, seq, ts, received_at, json.dumps(data, separators=(",", ":")))))

    def archive_device(self, device_id: str, now_ms: int):
        """기기 재시작 감지 시 호출. 같은 큐로 보내므로 이후에 넣은 새 데이터보다 먼저 처리된다."""
        self.q.put((ARCHIVE, (device_id, now_ms)))

    def add_alert(self, alert: dict):
        self.q.put((ALERT, tuple(alert[k] for k in ALERT_FIELDS)))

    def add_command(self, cmd: dict):
        self.q.put((COMMAND, tuple(cmd[k] for k in COMMAND_FIELDS)))

    def mark_late_ack(self, cmd_id: str, at_ms: int):
        self.q.put((LATE_ACK, (at_ms, cmd_id)))

    def _writer(self):
        conn = self._connect()
        while not self.stop_evt.is_set() or not self.q.empty():
            items = []
            try:
                items.append(self.q.get(timeout=FLUSH_S))
                while len(items) < BATCH_MAX:
                    items.append(self.q.get_nowait())
            except queue.Empty:
                pass
            if not items:
                continue
            try:
                with conn:                       # 묶음 하나 = 트랜잭션 하나
                    rows = []
                    for kind, payload in items:
                        if kind == READING:
                            rows.append(payload)
                            continue
                        self._insert(conn, rows)  # 앞에 쌓인 측정값을 먼저 넣어 순서를 지킨다
                        rows = []
                        if kind == ARCHIVE:
                            self._archive(conn, *payload)
                        elif kind == ALERT:
                            conn.execute(f"INSERT OR IGNORE INTO alerts({','.join(ALERT_FIELDS)}) "
                                         f"VALUES ({','.join('?' * len(ALERT_FIELDS))})", payload)
                        elif kind == COMMAND:
                            conn.execute(f"INSERT OR IGNORE INTO commands({','.join(COMMAND_FIELDS)}) "
                                         f"VALUES ({','.join('?' * len(COMMAND_FIELDS))})", payload)
                        elif kind == LATE_ACK:
                            conn.execute("UPDATE commands SET late_ack_at=? WHERE cmd_id=? AND late_ack_at IS NULL",
                                         payload)
                    self._insert(conn, rows)
            except sqlite3.Error:
                log.exception("저장 실패 (%d건)", len(items))
        conn.close()

    def _insert(self, conn, rows):
        if rows:
            conn.executemany(
                "INSERT OR IGNORE INTO readings(device_id, seq, ts, received_at, data) VALUES (?,?,?,?,?)", rows)
            self.written += len(rows)

    @staticmethod
    def _archive(conn, device_id: str, now_ms: int):
        conn.execute("INSERT INTO readings_archive SELECT device_id, seq, ts, received_at, data, ? "
                     "FROM readings WHERE device_id=?", (now_ms, device_id))
        n = conn.execute("DELETE FROM readings WHERE device_id=?", (device_id,)).rowcount
        log.warning("%s: seq 재시작 감지 → 이전 데이터 %d건을 readings_archive 로 이동", device_id, n)

    # ---------- 읽기 ----------
    def _query(self, sql: str, args=()) -> list:
        c = self._connect()                 # `with conn:` 은 트랜잭션만 닫고 연결은 안 닫으므로 직접 닫는다
        try:
            return c.execute(sql, args).fetchall()
        finally:
            c.close()

    def max_seqs(self) -> dict[str, int]:
        """기동 시 중복 판정 기준을 복원하는 데 쓴다."""
        return dict(self._query("SELECT device_id, MAX(seq) FROM readings GROUP BY device_id"))

    def has_device(self, device_id: str) -> bool:
        return bool(self._query("SELECT 1 FROM readings WHERE device_id=? LIMIT 1", (device_id,)))

    def readings(self, device_id: str, after_seq: int | None, frm: int | None, to: int | None, limit: int):
        """seq 오름차순으로 limit+1 개까지 읽는다 (한 개 더 읽어 다음 페이지가 있는지 안다)."""
        sql = "SELECT seq, ts, received_at, data FROM readings WHERE device_id=?"
        args: list = [device_id]
        if after_seq is not None:
            sql += " AND seq > ?"
            args.append(after_seq)
        if frm is not None:
            sql += " AND received_at >= ?"
            args.append(frm)
        if to is not None:
            sql += " AND received_at <= ?"
            args.append(to)
        sql += " ORDER BY seq LIMIT ?"
        args.append(limit + 1)
        return self._query(sql, args)

    def commands(self, limit: int) -> list[dict]:
        cols = COMMAND_FIELDS + ("late_ack_at",)
        rows = self._query(f"SELECT {','.join(cols)} FROM commands ORDER BY created_at DESC LIMIT ?", (limit,))
        return [dict(zip(cols, r)) for r in rows]

    def alerts(self, frm: int | None, to: int | None, limit: int) -> list[dict]:
        """created_at 기준 범위, 최신순."""
        sql = f"SELECT {','.join(ALERT_FIELDS)} FROM alerts WHERE 1=1"
        args: list = []
        if frm is not None:
            sql += " AND created_at >= ?"
            args.append(frm)
        if to is not None:
            sql += " AND created_at <= ?"
            args.append(to)
        sql += " ORDER BY created_at DESC LIMIT ?"
        args.append(limit)
        return [dict(zip(ALERT_FIELDS, r)) for r in self._query(sql, args)]
