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
"""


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
        self.q.put((device_id, seq, ts, received_at, json.dumps(data, separators=(",", ":"))))

    def _writer(self):
        conn = self._connect()
        while not self.stop_evt.is_set() or not self.q.empty():
            rows = []
            try:
                rows.append(self.q.get(timeout=FLUSH_S))
                while len(rows) < BATCH_MAX:
                    rows.append(self.q.get_nowait())
            except queue.Empty:
                pass
            if not rows:
                continue
            try:
                with conn:
                    conn.executemany(
                        "INSERT OR IGNORE INTO readings(device_id, seq, ts, received_at, data) VALUES (?,?,?,?,?)",
                        rows)
                self.written += len(rows)
            except sqlite3.Error:
                log.exception("readings 저장 실패 (%d건)", len(rows))
        conn.close()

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
