"""Status page and data endpoints, served inside Home Assistant through ingress (HA handles login).

  /                      the status page
  /api/status            everything the page shows (sites, open problems, last 7 days of incidents)
  /api/incidents?days=N  incident history (for the monthly reports)
  /api/uptime?days=N     uptime per site over the last N days (for the monthly reports)
  POST /api/client_view  (data port, token) grades and open items per client, pushed by the monthly report run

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

from actions import STAGES, TICKET_DAYS, TICKET_SQL, is_client, staged_key, tickets as ticket_list
import notices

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


def _isp_view(rows: list[dict], now: float, incidents: list[dict]) -> dict:
    """Main line's hourly figures: last 7 days for the chart, 7/30-day totals, plus the monitor's own
    internet incidents (the provider's hourly data catches short drops the monitor's 2-minute checks miss)."""
    def tot(days):
        rr = [r for r in rows if r["ts"] >= now - days * 86400]
        lat = [r["latency"] for r in rr if r["latency"] is not None]
        loss = [r["loss"] for r in rr if r["loss"] is not None]
        return {"hours": len(rr), "outage_hours": sum(1 for r in rr if (r["down_s"] or 0) > 0),
                "down_s": round(sum(r["down_s"] or 0 for r in rr)),
                "avg_latency": round(sum(lat) / len(lat), 1) if lat else None,
                "avg_loss": round(sum(loss) / len(loss), 3) if loss else None}
    net = [i for i in incidents if i.get("check_name") in ("primary_wan_down", "console_offline")]
    return {"series": [[round(r["ts"]), r["latency"], r["loss"], r["down_s"]] for r in rows if r["ts"] >= now - 7 * 86400],
            "d7": tot(7), "d30": tot(30), "monitor_drops7": len(net)}


def _alert_view(rows: list[dict], now: float) -> dict:
    """Alert history: the last 50, a 7-day count, and per channel the last result (to spot a channel that broke)."""
    for r in rows:
        try:
            r["results"] = json.loads(r["results"] or "{}")
        except ValueError:
            r["results"] = {}
    chan: dict = {}
    for r in rows:   # newest first
        for ch, res in r["results"].items():
            c = chan.setdefault(ch, {"last": None, "last_ok": None, "failing": False})
            if c["last"] is None:
                c["last"] = {"t": r["ts"], "result": res}
                c["failing"] = res.startswith("failed")
            if res == "sent" and c["last_ok"] is None:
                c["last_ok"] = r["ts"]
    return {"recent": rows[:50], "count7": sum(1 for r in rows if r["ts"] >= now - 7 * 86400), "channels": chan}


def _client_view(cview: dict, g: dict) -> dict | None:
    """The monthly report's grade and open items for this site, matched on console/site names."""
    names = [g["site"]] + [c["name"] for c in g["consoles"]]
    for e in (cview or {}).get("sites") or []:
        pats = [str(p).casefold() for p in e.get("match") or [] if str(p).strip()]
        if any(p in n.casefold() for p in pats for n in names):
            return {k: e.get(k) for k in ("client", "grade", "trend", "open_items", "on_hold", "month", "report")}
    return None


def _needs_attention(g: dict, now: float) -> bool:
    return bool(g["state"] in ("down", "warn") or g.get("updates") or g.get("maintenance")
                or any(not d.get("expected") for c in g["consoles"] if not c["stage"] for d in c.get("offline") or []))


class Status:
    def __init__(self, monitor):
        self.m = monitor

    def _db(self) -> sqlite3.Connection:
        db = sqlite3.connect(f"file:{self.m.db_path}?mode=ro", uri=True, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    def stages(self) -> dict:
        with self._db() as db:
            r = db.execute("SELECT v FROM meta WHERE k='stages'").fetchone()
        return {h: v for h, v in (json.loads(r[0]) if r else {}).items() if (v or {}).get("stage") in STAGES}

    def groups(self) -> list[dict]:
        by: dict = {}
        staged = self.stages()
        for c in list(self.m.summary):
            c["stage"] = (staged.get(c["id"]) or {}).get("stage")   # None = production
            c["stage_since"] = (staged.get(c["id"]) or {}).get("since")
            by.setdefault(c["group"], []).append(c)
        out = []
        for consoles in by.values():
            consoles.sort(key=lambda c: (bool(c["stage"]), c.get("wan") is None, c["name"]))
            label = _label([c["name"] for c in consoles])
            pats = [str(p).strip().casefold() for p in self.m.o.get("client_sites") or [] if str(p).strip()]
            client = any(p in n.casefold() for p in pats for n in [label] + [c["name"] for c in consoles])
            # the whole site has a status only when none of its consoles is in production
            out.append({"site": label, "consoles": consoles, "client": client,
                        "stage": consoles[0]["stage"] if all(c["stage"] for c in consoles) else None})
        # site names are used as keys (uptime, maintenance, notes), so two sites can't share one: the biggest keeps it
        seen: set = set()
        for g in sorted(out, key=lambda g: (-len(g["consoles"]), g["consoles"][0]["name"])):
            if g["site"] in seen:
                g["site"] = g["consoles"][0]["name"]
            seen.add(g["site"])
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
            try:
                trows = [dict(r) for r in db.execute(TICKET_SQL, (now - TICKET_DAYS * 86400,))]
            except sqlite3.OperationalError:
                trows = []
            up = self.uptime(db, groups, now - 7 * 86400, now)
            up30 = self.uptime(db, groups, now - 30 * 86400, now)
            up90 = self.uptime(db, groups, now - 90 * 86400, now)
            since = {r[0]: r[1] for r in db.execute("SELECT key, first_seen FROM conditions")}
            try:
                tickets = {r[0]: r[1] for r in db.execute("SELECT condition_key, ticket_id FROM atera_tickets")}
            except sqlite3.OperationalError:
                tickets = {}
            try:
                isp_rows = [dict(r) for r in db.execute("SELECT * FROM isp_hourly WHERE ts >= ? ORDER BY ts",
                                                        (now - 30 * 86400,))]
            except sqlite3.OperationalError:
                isp_rows = []
            meta = {r[0]: json.loads(r[1]) for r in db.execute(
                "SELECT k, v FROM meta WHERE k IN ('maintenance', 'site_notes', 'client_view', 'atera_state', 'notice_acks', 'notice_history')")}
            ipchg = {r[0].split(":", 1)[1]: json.loads(r[1]) for r in db.execute(
                "SELECT k, v FROM meta WHERE k LIKE 'public_ip_changed:%'")}
            try:
                alerts = [dict(r) for r in db.execute("SELECT * FROM alerts WHERE ts >= ? ORDER BY ts DESC",
                                                      (now - 30 * 86400,))]
            except sqlite3.OperationalError:
                alerts = []
            sched = []
            try:
                for r in db.execute("SELECT id, host_id, console, title, target FROM actions WHERE kind='upgrade' "
                                    "AND status='approved'"):
                    t = json.loads(r["target"] or "{}")
                    if t.get("run_at"):
                        sched.append({"id": r["id"], "host_id": r["host_id"], "console": r["console"],
                                      "title": r["title"], "mac": t.get("mac"), "device": t.get("device"),
                                      "run_at": t["run_at"]})
            except sqlite3.OperationalError:
                pass
        maint = {s: v for s, v in (meta.get("maintenance") or {}).items() if (v.get("until") or 0) > now}
        notes = meta.get("site_notes") or {}
        cview = meta.get("client_view") or {}
        nacks = meta.get("notice_acks") or {}
        isp_by_host: dict = {}
        for r in isp_rows:
            isp_by_host.setdefault(r["host_id"], []).append(r)
        site_of = {c["name"]: g["site"] for g in groups for c in g["consoles"]}
        staged = {c["id"] for g in groups for c in g["consoles"] if c["stage"]}
        tix = [t for t in ticket_list(trows, meta.get("atera_state") or {})
               if t["open"] or now - (t["closed_seen"] or now) < 30 * 86400]
        for t in tix:
            t["site"] = site_of.get(t["console"], t["console"])
        conds = [c for c in conds if not staged_key(staged, c["key"])]   # not in production: not a problem
        for g in groups:
            live = [c for c in g["consoles"] if not c["stage"]]
            mine = [c for c in conds if site_of.get(c["console"]) == g["site"]]
            g["problems"] = mine
            new = [c for c in mine if not c.get("acked_at")]
            down = any(not c["connected"] for c in live)
            crit = any(c["severity"] == "critical" for c in new)
            g["state"] = "down" if down or crit else "warn" if new else "known" if mine else "ok"
            g["devices"] = sum(c["devices"] for c in live or g["consoles"])
            g["devices_online"] = sum(c["devices_online"] for c in live or g["consoles"])
            if g["stage"]:   # uptime means nothing for equipment that isn't in service
                for u in (up, up30, up90):
                    (u.get(g["site"]) or {})["uptime_pct"] = None
            g["uptime7"] = up.get(g["site"])
            g["incidents7"] = sum(1 for i in inc if site_of.get(i["console"]) == g["site"])
            g["updates"] = sum(len(c.get("updates") or []) for c in live)
            g["uptime30"], g["uptime90"] = up30.get(g["site"]), up90.get(g["site"])
            g["maintenance"] = maint.get(g["site"])
            g["note"] = notes.get(g["site"]) or ""
            g["tickets"] = sum(1 for t in tix if t["open"] and t["site"] == g["site"])
            g["notices"] = []
            for n in notices.items(g, self.m.health, now):
                if n["staged"]:
                    continue
                a = nacks.get(n["key"])
                n["ack"], n["due"] = a, bool(a and notices.due(a, now))
                n["open"] = not a or n["due"] or n["lvl"] == "bad"
                g["notices"].append(n)
            g["ticket_console"] = next((c["name"] for c in g["consoles"] if is_client(self.m.o, c["name"])), None)
            g["client_view"] = _client_view(cview, g)
            g["scheduled"] = [s for s in sched if s["console"] in {c["name"] for c in g["consoles"]}]
            g["isp"] = _isp_view(isp_by_host.get(g["consoles"][0]["id"]) or [], now,
                                 [i for i in inc if site_of.get(i["console"]) == g["site"]])
            hb_all = getattr(getattr(self.m, "extras", None), "heartbeats", []) or []
            g["heartbeats"] = [h for h in hb_all if h["match"].casefold() in
                               " ".join([g["site"]] + [c["name"] for c in g["consoles"]]).casefold()]
            for c in g["consoles"]:
                c["health"] = self.m.health.get(c["id"]) or {}
                c["extras"] = (getattr(getattr(self.m, "extras", None), "data", {}) or {}).get(c["id"]) or {}
                ch = ipchg.get(c["id"])
                c["ip_changed"] = ch if ch and ch.get("at", 0) >= now - 30 * 86400 else None
                for d in c.get("offline") or []:
                    d["since"] = since.get(d.get("key"))
                for d in c.get("devices_list") or []:
                    if d.get("key"):
                        d["since"] = since.get(d["key"])
                sm = {s["mac"]: s for s in sched if s["host_id"] == c["id"]}
                for u in c.get("updates") or []:
                    s = sm.get(str(u.get("mac") or "").replace(":", "").lower())
                    u["scheduled"] = {"id": s["id"], "run_at": s["run_at"]} if s else None
        for i in inc:
            i["site"] = site_of.get(i["console"], i["console"])
        for c in conds:
            c["site"] = site_of.get(c["console"], c["console"])
            c["proposals"] = [a for a in acts if a["condition_key"] == c["key"] and a["status"] == "proposed"
                              and (a["expires"] or 0) > now]
            c["atera_ticket"] = tickets.get(c["key"])
        prod = [c for g in groups for c in g["consoles"] if not c["stage"]]
        return {"now": now, "last_check": self.m.last_check, "started": self.m.started,
                "consoles": len(prod), "consoles_up": sum(1 for c in prod if c["connected"]),
                "devices": sum(c["devices"] for c in prod),
                "devices_online": sum(c["devices_online"] for c in prod),
                "updates": sum(len(c.get("updates") or []) for c in prod),
                "stages": STAGES, "staged": len(staged),
                "problems": [c for c in conds if not c.get("acked_at")],
                "known": [c for c in conds if c.get("acked_at")],   # acknowledged, still open
                "sites": groups, "incidents": inc, "clients_set": bool(self.m.o.get("client_sites")),
                "atera": bool((self.m.o.get("atera_api_key") or "").strip()),
                "tickets": tix,
                "decisions": sorted(({**a, "site": site_of.get(a["console"], a["site"]), "due": notices.due(a, now)}
                                     for a in nacks.values()), key=lambda a: -a["changed"]),
                "decisions_past": (meta.get("notice_history") or [])[::-1],
                "ticket_requests": [a for a in acts if a["kind"] == "atera_new" and a["status"] == "proposed"
                                    and (a["expires"] or 0) > now],
                "actions": [a for a in acts if a["status"] not in ("proposed", "expired")][:30],
                "dry_run": bool(self.m.o.get("dry_run")), "dev": bool(self.m.o.get("_dev")),
                "install_hour": int(self.m.o.get("install_hour", 2) or 0),
                "maintenance": len(maint), "scheduled": len(sched),
                "client_view_month": (cview or {}).get("month"),
                "attention": sum(1 for g in groups if _needs_attention(g, now)),
                "alerts": _alert_view(alerts, now),
                "site_sensors": self.m.o.get("site_sensors") is not False,
                "extras_at": max([x.get("at") or 0 for x in (getattr(getattr(self.m, "extras", None), "data", {})
                                                              or {}).values()] or [0]) or None}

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
            path = urllib.parse.urlparse(self.path).path.rstrip("/")
            if token:   # data port: the report run may push the client view and REQUEST tickets (never approve)
                sent = (self.headers.get("Authorization") or "").removeprefix("Bearer ").strip()
                if not path.endswith(("/api/client_view", "/api/ticket_request")) or not hmac.compare_digest(sent.encode(), token.encode()):
                    return self._send(403, b"forbidden", "text/plain")
            elif self.client_address[0] not in ALLOWED:
                return self._send(403, b"forbidden", "text/plain")
            n = int(self.headers.get("Content-Length") or 0)
            if n > 200000:
                return self._send(413, b"too large", "text/plain")
            body = json.loads(self.rfile.read(n) or b"{}") or {}
            if path.endswith("/api/client_view"):
                if not token:
                    return self._send(403, b"forbidden", "text/plain")
                from store import Store
                st = Store(monitor.db_path)
                st.set_meta("client_view", {"month": body.get("month"), "received": time.time(),
                                            "sites": [e for e in body.get("sites") or [] if isinstance(e, dict)][:200]})
                st.db.close()
                log.info("Client view updated: %d sites for %s", len(body.get("sites") or []), body.get("month"))
                return self._send(200, b'{"ok": true}', "application/json")
            groups = {g["site"]: g for g in status.groups()}
            if path.endswith("/api/ticket_request") or path.endswith("/api/action/ticket"):
                import actions
                def key(v):   # "Acme - Main St" and "Acme-Main St" are the same name
                    return "".join(ch for ch in str(v or "").casefold() if ch.isalnum())

                want = key(body.get("site"))
                # by console name, never by site group: a console from elsewhere can share a client's internet
                # address for a while, and its name must not file a ticket under that client
                hits = [(g, c) for g in groups.values() for c in g["consoles"]
                        if want and want in key(c["name"]) and actions.is_client(monitor.o, c["name"])]
                hits = [h for h in hits if want == key(h[1]["name"])] or hits
                if len({g["site"] for g, _ in hits}) != 1:
                    return self._send(404, json.dumps({"ok": False, "why": "no single client site matches"}).encode(),
                                      "application/json")
                if not (monitor.o.get("atera_api_key") or "").strip():
                    return self._send(409, b'{"ok": false, "why": "Atera is not set up"}', "application/json")
                con = hits[0][1]
                from store import Store
                st = Store(monitor.db_path)
                a, why = actions.propose_ticket(st, con["id"], con["name"], body.get("title"), body.get("detail"),
                                                body.get("priority") or "Medium", notify=bool(token))
                st.db.close()
                ok = a is not None
                if ok and not token:   # typed and confirmed on the status page: that click is the approval
                    ok, why = actions.decide(monitor.db_path, a["id"], True, "status page")
                return self._send(200 if ok else 409, json.dumps({"ok": ok, "why": why, "id": (a or {}).get("id"),
                                                                  "console": con["name"]}).encode(), "application/json")
            if path.endswith("/api/maintenance"):
                site = body.get("site")
                if site not in groups:
                    return self._send(404, b'{"ok": false, "why": "unknown site"}', "application/json")
                from store import Store
                st = Store(monitor.db_path)
                m = st.get_meta("maintenance", {}) or {}
                hours = float(body.get("hours") or 0)
                if hours > 0:
                    m[site] = {"since": time.time(), "until": time.time() + min(hours, 24) * 3600,
                               "note": str(body.get("note") or "")[:200]}
                    log.info("Maintenance mode on for %s for %.1f h", site, hours)
                else:
                    m.pop(site, None)
                    log.info("Maintenance mode off for %s", site)
                st.set_meta("maintenance", {k: v for k, v in m.items() if v.get("until", 0) > time.time()})
                st.db.close()
                return self._send(200, b'{"ok": true}', "application/json")
            if path.endswith("/api/stage"):
                con = next((c for g in groups.values() for c in g["consoles"] if c["id"] == body.get("host_id")), None)
                stage = str(body.get("stage") or "")
                if not con or (stage != "production" and stage not in STAGES):
                    return self._send(404, b'{"ok": false, "why": "unknown console or status"}', "application/json")
                from store import Store
                st = Store(monitor.db_path)
                m = st.get_meta("stages", {}) or {}
                if stage == "production":
                    m.pop(con["id"], None)
                elif (m.get(con["id"]) or {}).get("stage") != stage:
                    m[con["id"]] = {"stage": stage, "since": time.time()}
                st.set_meta("stages", m)
                st.db.close()
                log.info("Status of %s: %s", con["name"], stage)
                return self._send(200, b'{"ok": true}', "application/json")
            if path.endswith(("/api/notice", "/api/notice_undo")):
                from store import Store
                now, key = time.time(), str(body.get("key") or "")
                st = Store(monitor.db_path)
                try:
                    if path.endswith("/api/notice_undo"):
                        ok = notices.undo(st, key, now)
                        return self._send(200 if ok else 404, json.dumps({"ok": ok, "why": None if ok else "not acknowledged"}).encode(),
                                          "application/json")
                    n = next((n for g in groups.values() for n in notices.items(g, monitor.health, now) if n["key"] == key), None)
                    why = None
                    if not n:
                        why = "that notice is gone; reload the page"
                    elif n["lvl"] != "warn":
                        why = "that's a failure, not a warning, so it can't be acknowledged here"
                    elif not str(body.get("note") or "").strip():
                        why = "add a note so you know later what was decided"
                    elif body.get("months") not in (*notices.REVIEW_MONTHS, notices.KEEP):
                        why = "unknown reminder"
                    if why:
                        return self._send(409, json.dumps({"ok": False, "why": why}).encode(), "application/json")
                    notices.acknowledge(st, n, body["note"], body["months"], now)
                    log.info("Notice acknowledged at %s: %s", n["site"], notices.label(n))
                    return self._send(200, b'{"ok": true}', "application/json")
                finally:
                    st.db.close()
            if path.endswith("/api/site_note"):
                site = body.get("site")
                if site not in groups:
                    return self._send(404, b'{"ok": false, "why": "unknown site"}', "application/json")
                from store import Store
                st = Store(monitor.db_path)
                notes = st.get_meta("site_notes", {}) or {}
                text = str(body.get("text") or "").strip()[:4000]
                if text:
                    notes[site] = text
                else:
                    notes.pop(site, None)
                st.set_meta("site_notes", notes)
                st.db.close()
                return self._send(200, b'{"ok": true}', "application/json")
            if path.endswith("/api/action/cancel"):
                import actions
                ok, why = actions.cancel_scheduled(monitor.db_path, int(body.get("id") or 0))
                return self._send(200 if ok else 409, json.dumps({"ok": ok, "why": why}).encode(), "application/json")
            if path.endswith("/api/action/isp_ticket"):
                import actions
                hid = body.get("host_id")
                con = next((c for c in monitor.summary if c.get("id") == hid), None)
                if not con or not con.get("owner") or not con.get("wan"):
                    return self._send(403, json.dumps({"ok": False, "why": "not an owned router"}).encode(),
                                      "application/json")
                from store import Store
                st = Store(monitor.db_path)
                a = actions.propose_isp_ticket(st, hid, con["name"])
                st.db.close()
                ok, why = actions.decide(monitor.db_path, a["id"], True, "status page")
                return self._send(200 if ok else 409, json.dumps({"ok": ok, "why": why}).encode(), "application/json")
            if path.endswith("/api/action/upgrade_all"):
                import actions
                g = groups.get(body.get("site"))
                if not g:
                    return self._send(404, b'{"ok": false, "why": "unknown site"}', "application/json")
                from store import Store
                st = Store(monitor.db_path)
                taken = {(s["host_id"], s["mac"]) for s in actions.scheduled_upgrades(st)}
                start = actions.next_install_time(int(monitor.o.get("install_hour", 2) or 0)) \
                    if body.get("when") == "tonight" else time.time()
                n = 0
                for con in g["consoles"]:
                    if not con.get("owner"):
                        continue
                    for u in con.get("updates") or []:
                        if not u.get("install") or (con["id"], actions.norm(u.get("mac"))) in taken:
                            continue
                        # one device every 10 minutes, so a site never loses all its Wi-Fi at once
                        a = actions.propose_upgrade(st, con["id"], con["name"], u, run_at=start + n * 600)
                        actions.decide(monitor.db_path, a["id"], True, "status page")
                        n += 1
                st.db.close()
                return self._send(200 if n else 409, json.dumps({"ok": bool(n), "why": f"{n} scheduled" if n
                                                                 else "nothing to install"}).encode(), "application/json")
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
                if any(s["host_id"] == hid and s["mac"] == mac for s in actions.scheduled_upgrades(st)):
                    st.db.close()
                    return self._send(409, b'{"ok": false, "why": "already scheduled"}', "application/json")
                run_at = actions.next_install_time(int(monitor.o.get("install_hour", 2) or 0)) \
                    if body.get("when") == "tonight" else None
                a = actions.propose_upgrade(st, hid, con["name"], upd, run_at=run_at)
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
