"""Status page and data endpoints, served inside Home Assistant through ingress (HA handles login).

  /                      the status page
  /api/status            everything the page shows (sites, open problems, last 7 days of incidents)
  /api/incidents?days=N  incident history (for the monthly reports)
  /api/uptime?days=N     uptime per site over the last N days (for the monthly reports)

Only Home Assistant's ingress proxy (172.30.32.2) may connect; 127.0.0.1 is allowed for local testing.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

log = logging.getLogger("web")
ALLOWED = {"172.30.32.2", "127.0.0.1", "::1"}


def _label(names: list[str]) -> str:
    """Site name from its consoles' names: the shared start, e.g. 'Acme - Springfield - UDR' and
    'Acme - Springfield - UNVR' -> 'Acme - Springfield'."""
    import re
    parts = [[p for p in re.split(r"\s*-\s*", n.strip()) if p] for n in names]
    common = []
    for col in zip(*parts):
        if len(set(c.casefold() for c in col)) != 1:
            break
        common.append(col[0])
    if (len(names) == 1 or not common or len(common) == len(parts[0])) and len(parts[0]) > 1:
        common = parts[0][:-1]   # the router's name without its model
    return " - ".join(common) or names[0]


def _union(intervals: list[tuple[float, float]]) -> float:
    total, end = 0.0, None
    for a, b in sorted(intervals):
        if end is None or a > end:
            total += b - a
            end = b
        elif b > end:
            total += b - end
            end = b
    return total


class Status:
    def __init__(self, monitor):
        self.m = monitor

    def _db(self) -> sqlite3.Connection:
        db = sqlite3.connect(f"file:{self.m.db_path}?mode=ro", uri=True, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    def groups(self) -> list[dict]:
        by: dict = {}
        for c in list(self.m.summary):
            by.setdefault(c["group"], []).append(c)
        out = []
        for consoles in by.values():
            consoles.sort(key=lambda c: (c.get("wan") is None, c["name"]))
            out.append({"site": _label([c["name"] for c in consoles]), "consoles": consoles})
        return sorted(out, key=lambda g: g["site"].casefold())

    def uptime(self, db, groups: list[dict], days: float, now: float) -> dict:
        first = db.execute("SELECT MIN(ts) FROM polls").fetchone()[0] or now
        start = max(now - days * 86400, first)
        span = max(1.0, now - start)
        res = {}
        for g in groups:
            names = [c["name"] for c in g["consoles"]]
            gw = names[0]   # the console with internet info sorts first: the router
            ph = ",".join("?" * len(names))
            rows = db.execute(f"SELECT title, console, started, ended FROM incidents WHERE check_name='console_offline' "
                              f"AND console IN ({ph}) AND ended >= ?", (*names, start)).fetchall()
            open_ = db.execute(f"SELECT title, console, first_seen FROM conditions WHERE check_name='console_offline' "
                               f"AND console IN ({ph}) AND alerted > 0", names).fetchall()
            iv = [(max(r["started"], start), min(r["ended"], now)) for r in rows
                  if r["console"] == gw or "SITE DOWN" in (r["title"] or "")]
            iv += [(max(r["first_seen"], start), now) for r in open_
                   if r["console"] == gw or "SITE DOWN" in (r["title"] or "")]
            down = _union([x for x in iv if x[1] > x[0]])
            res[g["site"]] = {"uptime_pct": round(100 * (1 - down / span), 3), "down_s": round(down),
                              "measured_from": start}
        return res

    def status(self) -> dict:
        now = time.time()
        groups = self.groups()
        with self._db() as db:
            conds = [dict(r) for r in db.execute("SELECT * FROM conditions WHERE alerted > 0 ORDER BY first_seen")]
            inc = [dict(r) for r in db.execute("SELECT * FROM incidents WHERE ended >= ? ORDER BY started DESC",
                                               (now - 7 * 86400,))]
            up = self.uptime(db, groups, 7, now)
        site_of = {c["name"]: g["site"] for g in groups for c in g["consoles"]}
        for g in groups:
            mine = [c for c in conds if site_of.get(c["console"]) == g["site"]]
            g["problems"] = mine
            down = any(not c["connected"] for c in g["consoles"])
            crit = any(c["severity"] == "critical" and c["alerted"] == 1 for c in mine)
            warn = any(c["alerted"] == 1 for c in mine)
            g["state"] = "down" if down or crit else "warn" if warn else "known" if mine else "ok"
            g["devices"] = sum(c["devices"] for c in g["consoles"])
            g["devices_online"] = sum(c["devices_online"] for c in g["consoles"])
            g["uptime7"] = up.get(g["site"])
            g["incidents7"] = sum(1 for i in inc if site_of.get(i["console"]) == g["site"])
        for i in inc:
            i["site"] = site_of.get(i["console"], i["console"])
        for c in conds:
            c["site"] = site_of.get(c["console"], c["console"])
        return {"now": now, "last_check": self.m.last_check, "started": self.m.started,
                "consoles": len(self.m.summary), "consoles_up": sum(1 for c in self.m.summary if c["connected"]),
                "devices": sum(c["devices"] for c in self.m.summary),
                "devices_online": sum(c["devices_online"] for c in self.m.summary),
                "problems": [c for c in conds if c["alerted"] == 1],
                "known": [c for c in conds if c["alerted"] == 2],
                "sites": groups, "incidents": inc}

    def incidents(self, days: float) -> list[dict]:
        groups = self.groups()
        site_of = {c["name"]: g["site"] for g in groups for c in g["consoles"]}
        with self._db() as db:
            rows = [dict(r) for r in db.execute("SELECT * FROM incidents WHERE ended >= ? ORDER BY started",
                                                (time.time() - days * 86400,))]
        for r in rows:
            r["site"] = site_of.get(r["console"], r["console"])
        return rows

    def uptime_api(self, days: float) -> dict:
        with self._db() as db:
            return self.uptime(db, self.groups(), days, time.time())


def serve(monitor, port: int = 8099, host: str = "0.0.0.0") -> ThreadingHTTPServer:
    status = Status(monitor)
    page = (Path(__file__).resolve().parent / "page.html").read_bytes()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):  # keep the add-on log quiet
            pass

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.client_address[0] not in ALLOWED:
                return self._send(403, b"forbidden", "text/plain")
            u = urllib.parse.urlparse(self.path)
            q = urllib.parse.parse_qs(u.query)
            days = float((q.get("days") or ["30"])[0])
            path = u.path.rstrip("/") or "/"
            try:
                if path in ("/", "/index.html"):
                    return self._send(200, page, "text/html; charset=utf-8")
                if path.endswith("/api/status"):
                    data = status.status()
                elif path.endswith("/api/incidents"):
                    data = status.incidents(days)
                elif path.endswith("/api/uptime"):
                    data = status.uptime_api(days)
                else:
                    return self._send(404, b"not found", "text/plain")
                return self._send(200, json.dumps(data, default=str).encode(), "application/json")
            except Exception as e:  # noqa: BLE001
                log.exception("web request failed")
                return self._send(500, json.dumps({"error": str(e)[:200]}).encode(), "application/json")

    srv = ThreadingHTTPServer((host, port), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True, name="web").start()
    log.info("Status page ready (open UniFi Fleet from the Home Assistant sidebar)")
    return srv
