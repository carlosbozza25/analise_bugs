import os
import json
import sqlite3
from typing import Optional, Iterable, Dict, Any

import pandas as pd

SCHEMA = {
    "last_status": (
        "CREATE TABLE IF NOT EXISTS last_status ("
        " id TEXT PRIMARY KEY,"
        " status_raw TEXT,"
        " date_updated INTEGER"
        ")"
    ),
    "transitions": (
        "CREATE TABLE IF NOT EXISTS transitions ("
        " id TEXT NOT NULL,"
        " ts_ms INTEGER NOT NULL,"
        " from_status TEXT,"
        " to_status TEXT,"
        " PRIMARY KEY (id, ts_ms, to_status)"
        ")"
    ),
    "poll_metrics": (
        "CREATE TABLE IF NOT EXISTS poll_metrics ("
        " ts_ms INTEGER PRIMARY KEY,"
        " tasks_count INTEGER,"
        " snapshot_count INTEGER,"
        " elapsed_ms INTEGER,"
        " mode TEXT,"
        " step_minutes INTEGER,"
        " lists TEXT"
        ")"
    ),
}


def ensure_db(db_path: str):
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    with sqlite3.connect(db_path) as con:
        for ddl in SCHEMA.values():
            con.execute(ddl)
        con.commit()


def _table_count(con: sqlite3.Connection, table: str) -> int:
    try:
        cur = con.execute(f"SELECT COUNT(1) FROM {table}")
        row = cur.fetchone()
        return int(row[0]) if row else 0
    except Exception:
        return 0


def migrate_from_csv(app_data_dir: str, db_path: str):
    """One-time migration: import legacy CSVs into SQLite, then rename CSVs to .bak."""
    last_csv = os.path.join(app_data_dir, "last_status.csv")
    trans_csv = os.path.join(app_data_dir, "transitions_log.csv")
    changed = False
    with sqlite3.connect(db_path) as con:
        # last_status
        if os.path.exists(last_csv) and _table_count(con, "last_status") == 0:
            try:
                df = pd.read_csv(last_csv, dtype={"id": "string", "status_raw": "string"})
                if not df.empty:
                    df = df.loc[:, [c for c in ["id", "status_raw", "date_updated"] if c in df.columns]]
                    df["id"] = df["id"].astype(str)
                    con.executemany(
                        "INSERT OR REPLACE INTO last_status(id,status_raw,date_updated) VALUES(?,?,?)",
                        [
                            (r.get("id"), r.get("status_raw"), int(r.get("date_updated")) if pd.notna(r.get("date_updated")) else None)
                            for r in df.to_dict("records")
                        ],
                    )
                    con.commit()
                    changed = True
            except Exception:
                pass
        # transitions
        if os.path.exists(trans_csv) and _table_count(con, "transitions") == 0:
            try:
                df = pd.read_csv(trans_csv, dtype={"id": "string", "from_status": "string", "to_status": "string"})
                if not df.empty:
                    need = ["id", "ts_ms", "from_status", "to_status"]
                    df = df.loc[:, [c for c in need if c in df.columns]]
                    df["id"] = df["id"].astype(str)
                    con.executemany(
                        "INSERT OR IGNORE INTO transitions(id,ts_ms,from_status,to_status) VALUES(?,?,?,?)",
                        [
                            (
                                r.get("id"),
                                int(r.get("ts_ms")) if pd.notna(r.get("ts_ms")) else None,
                                r.get("from_status"),
                                r.get("to_status"),
                            )
                            for r in df.to_dict("records")
                        ],
                    )
                    con.commit()
                    changed = True
            except Exception:
                pass
    # Rename legacy files
    if changed:
        try:
            if os.path.exists(last_csv):
                os.replace(last_csv, last_csv + ".bak")
        except Exception:
            pass
        try:
            if os.path.exists(trans_csv):
                os.replace(trans_csv, trans_csv + ".bak")
        except Exception:
            pass


def load_last_status_df(db_path: str) -> pd.DataFrame:
    with sqlite3.connect(db_path) as con:
        try:
            df = pd.read_sql_query("SELECT id, status_raw, date_updated FROM last_status", con)
        except Exception:
            df = pd.DataFrame(columns=["id", "status_raw", "date_updated"])
    if not df.empty:
        df["id"] = df["id"].astype("string")
    return df


def save_last_status_df(db_path: str, df: pd.DataFrame):
    if df is None or df.empty:
        return
    rows = df.loc[:, ["id", "status_raw", "date_updated"]].copy()
    rows["id"] = rows["id"].astype(str)
    with sqlite3.connect(db_path) as con:
        con.executemany(
            """
            INSERT INTO last_status (id, status_raw, date_updated)
            VALUES (?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
              status_raw=excluded.status_raw,
              date_updated=excluded.date_updated
            """,
            [(r["id"], r.get("status_raw"), int(r["date_updated"]) if pd.notna(r["date_updated"]) else None)
             for r in rows.to_dict("records")]
        )
        con.commit()


def load_transitions_df(db_path: str) -> pd.DataFrame:
    with sqlite3.connect(db_path) as con:
        try:
            df = pd.read_sql_query(
                "SELECT id, ts_ms, from_status, to_status FROM transitions ORDER BY ts_ms ASC", con
            )
        except Exception:
            df = pd.DataFrame(columns=["id", "ts_ms", "from_status", "to_status"])
    if not df.empty:
        df["id"] = df["id"].astype("string")
        df["ts_ms"] = pd.to_numeric(df["ts_ms"], errors="coerce").astype("Int64")
    return df


def append_transitions(db_path: str, rows: pd.DataFrame):
    if rows is None or rows.empty:
        return
    need = ["id", "ts_ms", "from_status", "to_status"]
    rows = rows.loc[:, [c for c in need if c in rows.columns]].copy()
    rows["id"] = rows["id"].astype(str)
    with sqlite3.connect(db_path) as con:
        con.executemany(
            """
            INSERT OR IGNORE INTO transitions (id, ts_ms, from_status, to_status)
            VALUES (?, ?, ?, ?)
            """,
            [
                (
                    r.get("id"),
                    int(r.get("ts_ms")) if pd.notna(r.get("ts_ms")) else None,
                    r.get("from_status"),
                    r.get("to_status"),
                )
                for r in rows.to_dict("records")
            ],
        )
        con.commit()


def save_poll_metrics(db_path: str, metrics: Dict[str, Any]):
    ts_ms = int(metrics.get("ts_ms"))
    tasks_count = int(metrics.get("tasks_count", 0))
    snapshot_count = int(metrics.get("snapshot_count", 0))
    elapsed_ms = int(metrics.get("elapsed_ms", 0))
    mode = str(metrics.get("mode", ""))
    step_minutes = int(metrics.get("step_minutes", 0))
    lists = str(metrics.get("lists", ""))
    with sqlite3.connect(db_path) as con:
        con.execute(
            """
            INSERT OR REPLACE INTO poll_metrics
            (ts_ms, tasks_count, snapshot_count, elapsed_ms, mode, step_minutes, lists)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (ts_ms, tasks_count, snapshot_count, elapsed_ms, mode, step_minutes, lists),
        )
        con.commit()
