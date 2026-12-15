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
            label = _label([c["name"] for c in consoles])
            pats = [str(p).strip().casefold() for p in self.m.o.get("client_sites") or [] if str(p).strip()]
            client = any(p in n.casefold() for p in pats for n in [label] + [c["name"] for c in consoles])
            out.append({"site": label, "consoles": consoles, "client": client})
        return sorted(out, key=lambda g: g["site"].casefold())

    def coverage(self, db, start: float, end: float) -> tuple[float, float | None]:
        """Seconds of [start, end] the monitor was actually checking (gaps longer than 3 polls don't count)."""
        poll = int(self.m.o.get("poll_minutes") or 2) * 60
        ts = [r[0] for r in db.execute("SELECT ts FROM polls WHERE ts BETWEEN ? AND ? ORDER BY ts", (start, end))]
        if not ts:
            return 0.0, None
        cov = sum(min(b - a, 3 * poll) for a, b in zip(ts, ts[1:])) + min(poll, end - ts[-1])
        return cov, ts[0]

    def uptime(self, db, groups: list[dict], start: float, end: float) -> dict:
        """Per site: downtime = the router console offline, or every console at the site offline."""
        covered, first = self.coverage(db, start, end)
        res = {}
        for g in groups:
            names = [c["name"] for c in g["consoles"]]
            gw = names[0]   # the console with internet info sorts first: the router
            ph = ",".join("?" * len(names))
            rows = db.execute(f"SELECT title, console, started, ended FROM incidents WHERE check_name='console_offline' "
                              f"AND console IN ({ph}) AND ended >= ? AND started <= ?", (*names, start, end)).fetchall()
            open_ = db.execute(f"SELECT title, console, first_seen FROM conditions WHERE check_name='console_offline' "
                               f"AND console IN ({ph}) AND alerted > 0", names).fetchall()
            iv = [(max(r["started"], start), min(r["ended"], end)) for r in rows
                  if r["console"] == gw or "SITE DOWN" in (r["title"] or "")]
            iv += [(max(r["first_seen"], start), end) for r in open_
                   if r["console"] == gw or "SITE DOWN" in (r["title"] or "")]
            down = _union([x for x in iv if x[1] > x[0]])
            base = max(covered, 1.0)
            # too little monitoring time to say (e.g. an outage longer than the time the monitor has been watching)
            known = covered >= 600 and down <= covered
            res[g["site"]] = {"uptime_pct": round(100 * (1 - down / base), 3) if known else None,
                              "down_s": round(down), "covered_s": round(covered), "span_s": round(end - start),
                              "measured_from": first, "consoles": names}
        return res

    def status(self) -> dict:
        now = time.time()
        groups = self.groups()
        with self._db() as db:
            conds = [dict(r) for r in db.execute("SELECT * FROM conditions WHERE alerted > 0 ORDER BY first_seen")]
            inc = [dict(r) for r in db.execute("SELECT * FROM incidents WHERE ended >= ? ORDER BY started DESC",
                                               (now - 7 * 86400,))]
            try:
                acts = [dict(r) for r in db.execute("SELECT id, created, condition_key, kind, console, title, detail, status,"
                                                    " approved_at, approved_via, finished, result, expires FROM actions"
                                                    " WHERE created >= ? ORDER BY id DESC", (now - 7 * 86400,))]
            except sqlite3.OperationalError:
                acts = []
            up = self.uptime(db, groups, now - 7 * 86400, now)
        site_of = {c["name"]: g["site"] for g in groups for c in g["consoles"]}
        for g in groups:
            mine = [c for c in conds if site_of.get(c["console"]) == g["site"]]
            g["problems"] = mine
            new = [c for c in mine if not c.get("acked_at")]
            down = any(not c["connected"] for c in g["consoles"])
            crit = any(c["severity"] == "critical" for c in new)
            g["state"] = "down" if down or crit else "warn" if new else "known" if mine else "ok"
            g["devices"] = sum(c["devices"] for c in g["consoles"])
            g["devices_online"] = sum(c["devices_online"] for c in g["consoles"])
            g["uptime7"] = up.get(g["site"])
            g["incidents7"] = sum(1 for i in inc if site_of.get(i["console"]) == g["site"])
            g["updates"] = sum(len(c.get("updates") or []) for c in g["consoles"])
        for i in inc:
            i["site"] = site_of.get(i["console"], i["console"])
        for c in conds:
            c["site"] = site_of.get(c["console"], c["console"])
            c["proposals"] = [a for a in acts if a["condition_key"] == c["key"] and a["status"] == "proposed"
                              and (a["expires"] or 0) > now]
        return {"now": now, "last_check": self.m.last_check, "started": self.m.started,
                "consoles": len(self.m.summary), "consoles_up": sum(1 for c in self.m.summary if c["connected"]),
                "devices": sum(c["devices"] for c in self.m.summary),
                "devices_online": sum(c["devices_online"] for c in self.m.summary),
                "updates": sum(len(c.get("updates") or []) for c in self.m.summary),
                "problems": [c for c in conds if not c.get("acked_at")],
                "known": [c for c in conds if c.get("acked_at")],   # acknowledged, still open
                "sites": groups, "incidents": inc, "clients_set": bool(self.m.o.get("client_sites")),
                "atera": bool((self.m.o.get("atera_api_key") or "").strip()),
                "actions": [a for a in acts if a["status"] not in ("proposed", "expired")][:30],
                "dry_run": bool(self.m.o.get("dry_run"))}

    def incidents(self, start: float, end: float) -> list[dict]:
        groups = self.groups()
        site_of = {c["name"]: g["site"] for g in groups for c in g["consoles"]}
        with self._db() as db:
            rows = [dict(r) for r in db.execute("SELECT * FROM incidents WHERE ended >= ? AND started <= ? ORDER BY started",
                                                (start, end))]
        for r in rows:
            r["site"] = site_of.get(r["console"], r["console"])
        return rows

    def uptime_api(self, start: float, end: float) -> dict:
        with self._db() as db:
            return self.uptime(db, self.groups(), start, end)


def serve(monitor, port: int = 8099, host: str = "0.0.0.0", token: str | None = None) -> ThreadingHTTPServer:
    """token=None: the ingress status page (only Home Assistant's proxy may connect).
    token set: data endpoints only, for the reports, and every request must send that token."""
    import hmac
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
            if token:
                sent = (self.headers.get("Authorization") or "").removeprefix("Bearer ").strip()
                if not hmac.compare_digest(sent.encode(), token.encode()):
                    return self._send(401, b"unauthorized", "text/plain")
            elif self.client_address[0] not in ALLOWED:
                return self._send(403, b"forbidden", "text/plain")
            u = urllib.parse.urlparse(self.path)
            q = urllib.parse.parse_qs(u.query)
            now = time.time()
            try:
                end = float((q.get("end") or [now])[0])
                start = float((q.get("start") or [end - float((q.get("days") or ["30"])[0]) * 86400])[0])
            except ValueError:
                return self._send(400, b"bad start/end/days", "text/plain")
            path = u.path.rstrip("/") or "/"
            try:
                if path in ("/", "/index.html") and not token:
                    return self._send(200, page, "text/html; charset=utf-8")
                if path.endswith("/api/status"):
                    data = status.status()
                elif path.endswith("/api/incidents"):
                    data = status.incidents(start, end)
                elif path.endswith("/api/uptime"):
                    data = status.uptime_api(start, end)
                else:
                    return self._send(404, b"not found", "text/plain")
                return self._send(200, json.dumps(data, default=str).encode(), "application/json")
            except Exception as e:  # noqa: BLE001
                log.exception("web request failed")
                return self._send(500, json.dumps({"error": str(e)[:200]}).encode(), "application/json")

        def do_POST(self):
            if token or self.client_address[0] not in ALLOWED:
                return self._send(403, b"forbidden", "text/plain")
            path = urllib.parse.urlparse(self.path).path.rstrip("/")
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(min(n, 10000)) or b"{}") or {}
            if path.endswith("/api/action/approve") or path.endswith("/api/action/dismiss"):
                import actions
                ok, why = actions.decide(monitor.db_path, int(body.get("id") or 0),
                                         path.endswith("/approve"), "status page")
                return self._send(200 if ok else 409, json.dumps({"ok": ok, "why": why}).encode(), "application/json")
            if path.endswith("/api/action/speedtest"):
                import actions
                hid = body.get("host_id")
                host = next((h for h in monitor.hosts if h.get("id") == hid), None)
                if not host or not host.get("owner"):
                    return self._send(403, b"not an owned console", "text/plain")
                from store import Store
                st = Store(monitor.db_path)
                a = actions.propose_speedtest(st, hid, body.get("console") or "")
                st.db.close()
                ok, why = actions.decide(monitor.db_path, a["id"], True, "status page")
                return self._send(200, json.dumps({"ok": ok, "why": why}).encode(), "application/json")
            if path.endswith("/api/action/upgrade"):
                import actions
                hid, mac = body.get("host_id"), actions.norm(body.get("mac"))
                con = next((c for c in monitor.summary if c.get("id") == hid), None)
                upd = next((u for u in (con or {}).get("updates") or [] if u.get("install") and actions.norm(u.get("mac")) == mac), None)
                if not con or not con.get("owner") or not upd:
                    return self._send(403, json.dumps({"ok": False, "why": "no installable update for that device"}).encode(),
                                      "application/json")
                from store import Store
                st = Store(monitor.db_path)
                a = actions.propose_upgrade(st, hid, con["name"], upd)
                st.db.close()
                ok, why = actions.decide(monitor.db_path, a["id"], True, "status page")
                return self._send(200 if ok else 409, json.dumps({"ok": ok, "why": why}).encode(), "application/json")
            if path.endswith("/api/action/atera_test"):
                import actions
                from store import Store
                st = Store(monitor.db_path)
                a = actions.propose_atera_test(st, body.get("host_id") or "", body.get("console") or "")
                st.db.close()
                ok, why = actions.decide(monitor.db_path, a["id"], True, "status page")
                return self._send(200, json.dumps({"ok": ok, "why": why}).encode(), "application/json")
            if not (path.endswith("/api/ack") or path.endswith("/api/unack")):
                return self._send(404, b"not found", "text/plain")
            try:
                key = body.get("key")
                if not key:
                    return self._send(400, b"key missing", "text/plain")
                db = sqlite3.connect(str(monitor.db_path), timeout=10)
                with db:
                    cur = db.execute("UPDATE conditions SET acked_at=? WHERE key=?",
                                     (time.time() if path.endswith("/api/ack") else None, key))
                db.close()
                log.info("%s: %s", "Acknowledged" if path.endswith("/api/ack") else "Un-acknowledged", key)
                return self._send(200 if cur.rowcount else 404, json.dumps({"ok": bool(cur.rowcount)}).encode(),
                                  "application/json")
            except Exception as e:  # noqa: BLE001
                log.exception("acknowledge failed")
                return self._send(500, json.dumps({"error": str(e)[:200]}).encode(), "application/json")

    srv = ThreadingHTTPServer((host, port), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True, name=f"web-{port}").start()
    if token:
        log.info("Report data port %d ready", port)
    else:
        log.info("Status page ready (UniFi Fleet Status in the sidebar)")
    return srv
