"""Session event journal. HTTP and HTTPS workers share one SQLite WAL database."""
import argparse
import json
import logging
import os
import queue
import sqlite3
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

DB = Path(__file__).resolve().parent / ".runtime" / "logs" / "events.sqlite3"
RETENTION_DAYS = 14


class Journal:
    def __init__(self):
        self.pending = queue.SimpleQueue()

    def start(self):
        DB.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with sqlite3.connect(DB, timeout=10) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL,
                session TEXT NOT NULL, turn INTEGER, event TEXT NOT NULL,
                level TEXT NOT NULL, details TEXT NOT NULL)""")
            db.execute("CREATE INDEX IF NOT EXISTS events_session ON events(session, turn, id)")
            db.execute("CREATE INDEX IF NOT EXISTS events_ts ON events(ts)")
        os.chmod(DB, 0o600)
        self.writer = threading.Thread(target=self._write, name="session-journal", daemon=True)
        self.writer.start()

    def record(self, session, turn, event, details, level="INFO"):
        self.pending.put((time.time(), session, turn, event, level, json.dumps(
            details, ensure_ascii=False, separators=(",", ":"))))

    def stop(self):
        self.pending.put(None)
        self.writer.join()

    def _write(self):
        with sqlite3.connect(DB, timeout=10) as db:
            cleanup = 0
            while True:
                row = self.pending.get()
                if row is None:
                    return
                try:
                    with db:
                        db.execute("INSERT INTO events(ts,session,turn,event,level,details) VALUES(?,?,?,?,?,?)", row)
                        if time.monotonic() >= cleanup:
                            db.execute("DELETE FROM events WHERE ts < ?", (time.time()-RETENTION_DAYS*86400,))
                            cleanup = time.monotonic() + 3600
                except sqlite3.Error:
                    logging.exception("对话日志写入失败")


def main():
    parser = argparse.ArgumentParser(description="查看对话事件和逐帧 LLM 首 token 延时，按发生顺序输出 JSON 行")
    for name in ("session", "event", "level"):
        parser.add_argument("--" + name)
    parser.add_argument("--turn", type=int)
    parser.add_argument("--limit", type=int, default=40)
    parser.add_argument("--follow", "-f", action="store_true")
    args = parser.parse_args()
    if not DB.is_file():
        parser.exit(1, "尚未建立日志库，请先启动 Demo。\n")
    filters = {k: getattr(args, k) for k in ("session", "turn", "event", "level")
               if getattr(args, k) is not None}
    where = "".join(f" AND {k}=?" for k in filters)
    values = list(filters.values())
    with sqlite3.connect(DB.as_uri()+"?mode=ro", uri=True) as db:
        db.row_factory = sqlite3.Row
        query = "SELECT * FROM events WHERE 1" + where
        rows = list(reversed(db.execute(query + " ORDER BY id DESC LIMIT ?",
                             [*values, max(1, args.limit)]).fetchall()))
        cursor = rows[-1]["id"] if rows else 0
        while True:
            for row in rows:
                d = dict(row)
                d["ts"] = datetime.fromtimestamp(d["ts"], timezone.utc).astimezone().isoformat(timespec="milliseconds")
                d["details"] = json.loads(d["details"])
                print(json.dumps(d, ensure_ascii=False), flush=True)
                cursor = row["id"]
            if not args.follow:
                return
            time.sleep(.4)
            rows = db.execute(query + " AND id>? ORDER BY id LIMIT 500", [*values, cursor]).fetchall()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
