import os
import sqlite3
from datetime import datetime

DB_PATH = "/data/db/lanrip.db"


def get_conn():
    conn = sqlite3.connect(DB_PATH, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=10000;")
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def init_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    with get_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS streams (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                url TEXT NOT NULL UNIQUE,
                notes TEXT DEFAULT '',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS schedules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                stream_id INTEGER NOT NULL,
                schedule_type TEXT NOT NULL CHECK(schedule_type IN ('weekly', 'once')),
                day_of_week TEXT DEFAULT 'fri',
                run_date TEXT DEFAULT '',
                run_time TEXT NOT NULL,
                duration_minutes INTEGER NOT NULL DEFAULT 64,
                filename_pattern TEXT NOT NULL DEFAULT 'CtD',
                subfolder TEXT DEFAULT '',
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                FOREIGN KEY(stream_id) REFERENCES streams(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                stream_name TEXT NOT NULL,
                output_file TEXT NOT NULL,
                started_at TEXT NOT NULL,
                finished_at TEXT DEFAULT '',
                status TEXT NOT NULL,
                file_size_bytes INTEGER DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS ui_telemetry (
                button_id TEXT PRIMARY KEY,
                clicks INTEGER NOT NULL DEFAULT 0,
                last_used TEXT NOT NULL
            );
            """
        )

        count = conn.execute("SELECT COUNT(*) FROM streams").fetchone()[0]
        env_url = os.environ.get("STREAM_URL", "").strip()
        if count == 0 and env_url:
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            prefix = os.environ.get("SHOW_PREFIX", "CtD").strip() or "CtD"
            mins = int(os.environ.get("DURATION_MINUTES", "64") or 64)
            cur = conn.execute(
                "INSERT INTO streams (name, url, notes, created_at) VALUES (?, ?, ?, ?)",
                (f"{prefix} Default Stream", env_url, "Seeded from initial .env", now),
            )
            stream_id = cur.lastrowid

            cron_parts = os.environ.get("CRON_SCHEDULE", "59 16 * * 5").split()
            run_time = "16:59"
            dow = "fri"
            dow_map = {"0": "sun", "1": "mon", "2": "tue", "3": "wed", "4": "thu", "5": "fri", "6": "sat", "7": "sun"}
            if len(cron_parts) == 5:
                try:
                    run_time = f"{int(cron_parts[1]):02d}:{int(cron_parts[0]):02d}"
                    dow = dow_map.get(cron_parts[4], "fri")
                except ValueError:
                    pass

            conn.execute(
                """
                INSERT INTO schedules
                (stream_id, schedule_type, day_of_week, run_date, run_time, duration_minutes, filename_pattern, subfolder, enabled, created_at)
                VALUES (?, 'weekly', ?, '', ?, ?, ?, '', 1, ?)
                """,
                (stream_id, dow, run_time, mins, prefix, now),
            )