"""SQLite state: open problems (for confirming, alerting once and "back up" messages) and the
permanent incident history the reports will use later."""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS conditions (
  key TEXT PRIMARY KEY, check_name TEXT, family TEXT, console TEXT, device TEXT,
  severity TEXT, title TEXT, detail TEXT,
  first_seen REAL, last_seen REAL, polls INTEGER, clear_polls INTEGER DEFAULT 0,
  alerted INTEGER DEFAULT 0, alert_time REAL
);
CREATE TABLE IF NOT EXISTS incidents (
  id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT, check_name TEXT, console TEXT, device TEXT,
  severity TEXT, title TEXT, detail TEXT, started REAL, ended REAL, alerted INTEGER
);
CREATE INDEX IF NOT EXISTS incidents_started ON incidents(started);
CREATE TABLE IF NOT EXISTS polls (ts REAL PRIMARY KEY, consoles INTEGER, consoles_up INTEGER,
  devices INTEGER, devices_online INTEGER);
CREATE TABLE IF NOT EXISTS uplinks (mac TEXT PRIMARY KEY, host_id TEXT, name TEXT, kind TEXT,
  switch_mac TEXT, switch_name TEXT, port INTEGER, poe INTEGER, feeds_switch INTEGER, updated REAL);
CREATE TABLE IF NOT EXISTS actions (
  id INTEGER PRIMARY KEY AUTOINCREMENT, created REAL, condition_key TEXT, kind TEXT, host_id TEXT, console TEXT,
  title TEXT, detail TEXT, target TEXT, status TEXT, approved_at REAL, approved_via TEXT, finished REAL,
  result TEXT, expires REAL
);
CREATE INDEX IF NOT EXISTS actions_status ON actions(status);
CREATE TABLE IF NOT EXISTS atera_tickets (condition_key TEXT PRIMARY KEY, ticket_id INTEGER, created REAL);
CREATE TABLE IF NOT EXISTS isp_hourly (host_id TEXT, ts REAL, latency REAL, max_latency REAL, loss REAL,
  down_s REAL, PRIMARY KEY (host_id, ts));
CREATE TABLE IF NOT EXISTS alerts (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, severity TEXT, title TEXT,
  results TEXT);
CREATE INDEX IF NOT EXISTS alerts_ts ON alerts(ts);
CREATE TABLE IF NOT EXISTS pings (ip TEXT PRIMARY KEY, ever_answered INTEGER, last_ok REAL, last_try REAL, fails INTEGER);
"""


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path))
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(conditions)")}
        if "acked_at" not in cols:   # added in 0.4.0
            self.db.execute("ALTER TABLE conditions ADD COLUMN acked_at REAL")
        self.db.commit()

    # meta
    def get_meta(self, k: str, default=None):
        r = self.db.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
        return json.loads(r["v"]) if r else default

    def set_meta(self, k: str, v) -> None:
        self.db.execute("INSERT OR REPLACE INTO meta (k, v) VALUES (?, ?)", (k, json.dumps(v)))
        self.db.commit()

    # conditions
    def conditions(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM conditions").fetchall()

    def condition(self, key: str):
        return self.db.execute("SELECT * FROM conditions WHERE key=?", (key,)).fetchone()

    def upsert(self, c, now: float) -> sqlite3.Row:
        row = self.condition(c.key)
        if row is None:
            self.db.execute(
                "INSERT INTO conditions (key, check_name, family, console, device, severity, title, detail,"
                " first_seen, last_seen, polls) VALUES (?,?,?,?,?,?,?,?,?,?,1)",
                (c.key, c.check, c.family, c.console, c.device, c.severity, c.title, c.detail, now, now))
        else:
            self.db.execute(
                "UPDATE conditions SET polls=polls+1, clear_polls=0, last_seen=?, severity=?, title=?, detail=?"
                " WHERE key=?", (now, c.severity, c.title, c.detail, c.key))
        return self.condition(c.key)

    def mark_clear(self, key: str) -> int:
        self.db.execute("UPDATE conditions SET clear_polls=clear_polls+1 WHERE key=?", (key,))
        return self.condition(key)["clear_polls"]

    def mark_alerted(self, key: str, now: float, value: int = 1) -> None:
        self.db.execute("UPDATE conditions SET alerted=?, alert_time=? WHERE key=?", (value, now, key))

    def resolve(self, row, now: float, record: bool) -> None:
        if record:
            self.add_incident(row["key"], row["check_name"], row["console"], row["device"], row["severity"],
                              row["title"], row["detail"], row["first_seen"], now, row["alerted"])
        self.db.execute("DELETE FROM conditions WHERE key=?", (row["key"],))

    def add_incident(self, key, check, console, device, severity, title, detail, started, ended, alerted) -> None:
        self.db.execute(
            "INSERT INTO incidents (key, check_name, console, device, severity, title, detail, started, ended, alerted)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (key, check, console, device, severity, title, detail, started, ended, alerted))

    def incidents_since(self, t: float) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM incidents WHERE ended >= ? ORDER BY started", (t,)).fetchall()

    # outside ping state
    def ping_state(self, ip: str):
        return self.db.execute("SELECT * FROM pings WHERE ip=?", (ip,)).fetchone()

    def save_ping(self, ip: str, ok: bool, now: float) -> None:
        r = self.ping_state(ip)
        if r is None:
            self.db.execute("INSERT INTO pings (ip, ever_answered, last_ok, last_try, fails) VALUES (?,?,?,?,?)",
                            (ip, int(ok), now if ok else None, now, 0 if ok else 1))
        else:
            self.db.execute("UPDATE pings SET ever_answered=MAX(ever_answered, ?), last_ok=COALESCE(?, last_ok),"
                            " last_try=?, fails=? WHERE ip=?",
                            (int(ok), now if ok else None, now, 0 if ok else (r["fails"] or 0) + 1, ip))

    def add_poll(self, ts: float, consoles: int, up: int, devices: int, online: int) -> None:
        self.db.execute("INSERT OR REPLACE INTO polls VALUES (?,?,?,?,?)", (ts, consoles, up, devices, online))
        self.db.execute("DELETE FROM polls WHERE ts < ?", (ts - 400 * 86400,))

    def save_isp_hour(self, hid: str, ts: float, latency, max_latency, loss, down_s) -> None:
        self.db.execute("INSERT OR REPLACE INTO isp_hourly VALUES (?,?,?,?,?,?)",
                        (hid, ts, latency, max_latency, loss, down_s))

    def last_isp_hour(self) -> float:
        """Time of the newest hourly internet figure, 0 when there are none."""
        return self.db.execute("SELECT MAX(ts) FROM isp_hourly").fetchone()[0] or 0

    def prune_isp(self, now: float) -> None:
        self.db.execute("DELETE FROM isp_hourly WHERE ts < ?", (now - 100 * 86400,))

    def commit(self) -> None:
        self.db.commit()


def now() -> float:
    return time.time()
