"""UniFi Fleet Monitor: main loop.

Every poll_minutes: fast checks (all consoles). Every deep_poll_minutes: deep checks (owned consoles).
A problem must be seen `confirm_polls` times in a row (and last `min_minutes` for that site) before it
alerts, alerts once, and sends a "resolved" message after two clean polls. Every confirmed problem is
kept in the incident history. Read-only towards UniFi.
"""
from __future__ import annotations

import calendar
import hashlib
import json
import logging
import os
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from alerts import Alerter  # noqa: E402
from api import ApiError, AuthError, SiteManager  # noqa: E402
from checks import (Condition, console_firmware, deep_checks, fast_checks, host_name, local,  # noqa: E402
                    refine_updates)
from rules import Rules  # noqa: E402
from store import Store  # noqa: E402
from web import serve  # noqa: E402
import actions  # noqa: E402
import notices  # noqa: E402

log = logging.getLogger("monitor")
TEXT_CHECKS = ("console_offline", "primary_wan_down")   # the only problems that go out as text messages


def fmt_dur(s: float) -> str:
    s = int(s)
    if s < 120:
        return f"{s // 60 or 1} min" if s >= 60 else "under a minute"
    if s < 7200:
        return f"{s // 60} min"
    if s < 172800:
        return f"{s // 3600} h {s % 3600 // 60} min"
    return f"{s // 86400} days {s % 86400 // 3600} h"


class Monitor:
    def __init__(self, opts: dict, data_dir: Path, config_dir: Path, default_rules: Path, key: str):
        self.o = opts
        self.api = SiteManager(key)
        self.store = Store(data_dir / "monitor.db")
        self.rules = Rules.load(config_dir, default_rules, opts)
        self.alerter = Alerter(opts)
        self.hosts: list = []
        self.devices = 0
        self.summary: list = []
        self.console_fw: dict = {}     # host id -> console_firmware() from the last deep check
        self.health: dict = {}         # host id -> {"ups": [...], "drives": [...]} from the last deep check
        self.sites_raw: list = []      # /v1/sites from the last fast check
        from extras import Collector
        self.extras = Collector(self)
        self._sensor_sent: dict = {}   # site sensor entity -> (state, time sent)
        self.alerter.record = self._record_alert
        self.last_check: float | None = None
        self.started = time.time()
        self.db_path = data_dir / "monitor.db"
        self._thread = threading.get_ident()   # the thread that owns self.store
        self.api_fail = 0
        self.baseline = not self.store.get_meta("initialized", False)

    # ----------------------------------------------------------------- engine
    def _record_alert(self, severity: str, title: str, results: dict) -> None:
        """Alert history (any thread: alerts are also sent from the phone-approval listener)."""
        import sqlite3
        # Alerts from the main loop go out in the middle of its own transaction, so they must use its connection:
        # a second one would wait for the lock and fail.
        own = threading.get_ident() == self._thread
        db = self.store.db if own else sqlite3.connect(str(self.db_path), timeout=10)
        try:
            with db:
                db.execute("INSERT INTO alerts (ts, severity, title, results) VALUES (?,?,?,?)",
                           (time.time(), severity, title[:300], json.dumps(results)))
                db.execute("DELETE FROM alerts WHERE ts < ?", (time.time() - 90 * 86400,))
        finally:
            if not own:
                db.close()

    def site_sensors(self, now: float) -> None:
        """One Home Assistant sensor per site: ok / problem / down / maintenance, for HA dashboards and
        automations. Sent when the state changes and every 15 minutes (HA forgets API-set states on restart)."""
        if not self.alerter.ha_token or self.o.get("site_sensors") is False:
            return
        import re
        from web import Status
        prefix = "sensor.unifi_dev_site_" if self.o.get("_dev") else "sensor.unifi_site_"
        open_rows = [r for r in self.store.conditions() if r["alerted"]]
        maint = actions.maintenance(self.store, now)
        staged = actions.stages(self.store)
        open_rows = [r for r in open_rows if not actions.staged_key(staged, r["key"])]
        for g in Status(self).groups():
            names = {c["name"] for c in g["consoles"]}
            mine = [r for r in open_rows if r["console"] in names]
            down = any(not c["connected"] and not c["stage"] for c in g["consoles"]) or any(
                r["severity"] == "critical" and not r["acked_at"] for r in mine)
            state = "maintenance" if g["site"] in maint else "down" if down else "problem" if any(
                not r["acked_at"] for r in mine) else "ok"
            ent = prefix + re.sub(r"[^a-z0-9]+", "_", g["site"].lower()).strip("_")
            last = self._sensor_sent.get(ent)
            if last and last[0] == state and now - last[1] < 900:
                continue
            self.alerter.ha_state(ent, state, {
                "friendly_name": f"UniFi {g['site']}" + (" (Dev)" if self.o.get("_dev") else ""),
                "icon": {"ok": "mdi:check-network", "problem": "mdi:alert", "down": "mdi:lan-disconnect",
                         "maintenance": "mdi:wrench"}[state],
                "client": g["client"], "stage": g["stage"] or "production", "problems": [r["title"] for r in mine],
                "devices": sum(c["devices"] for c in g["consoles"]),
                "devices_online": sum(c["devices_online"] for c in g["consoles"])})
            self._sensor_sent[ent] = (state, now)

    def maint_consoles(self, now: float) -> set[str]:
        """Console names at sites that are in maintenance mode right now."""
        active = actions.maintenance(self.store, now)
        if not active:
            return set()
        from web import Status
        return {c["name"] for g in Status(self).groups() if g["site"] in active for c in g["consoles"]}

    def stage_reminder(self, now: float) -> None:
        """A console marked staging that has been online for a day may be in service by now, with its alerts off:
        say so once, so a real outage isn't missed because nobody switched it back to production."""
        staged = actions.stages(self.store)
        seen = self.store.get_meta("stage_online", {}) or {}
        new = {}
        for c in self.summary:
            st = staged.get(c["id"])
            if not st or not c["connected"]:
                continue
            s = dict(seen.get(c["id"]) or {})   # a copy, so the comparison below sees the change
            if s.get("set") != st.get("since"):
                s = {"set": st.get("since"), "from": now, "told": False}
            if not s["told"] and now - s["from"] >= 86400:
                self.alerter.send("info", f"{c['name']}: still marked {actions.STAGES[st['stage']]}, online for a day",
                                  "It doesn't alert while it has that status. If it's in service now, set it to Production "
                                  "in its site panel on the UniFi Fleet Status page.")
                s["told"] = True
            new[c["id"]] = s
        for hid, s in seen.items():   # offline again: the day starts over, but it's still said only once
            if hid in staged and hid not in new and s.get("told") and s.get("set") == staged[hid].get("since"):
                new[hid] = s
        if new != seen:
            self.store.set_meta("stage_online", new)

    def process(self, conds: list[Condition], families_ok: set[str], now: float) -> None:
        conds = actions.hold(self.store, conds, now, self.maint_consoles(now))
        seen = set()
        for c in conds:
            seen.add(c.key)
            row = self.store.upsert(c, now)
            if row["alerted"]:
                continue
            confirmed = row["polls"] >= self.rules.confirm(c.check)
            long_enough = now - row["first_seen"] >= self.rules.min_minutes(c.check, c.console) * 60
            if confirmed and long_enough:
                if self.baseline:
                    self.store.mark_alerted(c.key, now, 2)   # existed before the monitor started: no page
                else:
                    self.store.mark_alerted(c.key, now, 1)
                    props = []
                    try:
                        props = actions.propose(self.store, c, {host_name(h): h for h in self.hosts}, self.o)
                    except Exception:  # noqa: BLE001
                        log.exception("proposing actions failed")
                    self.alerter.send(c.severity, c.title, f"{c.detail}\nFirst seen {local(row['first_seen'])}.",
                                      actions=props,
                                      sms=f"{c.title}. First seen {local(row['first_seen'])}."
                                      if c.check in TEXT_CHECKS else None)
        staged = actions.stages(self.store)
        for row in self.store.conditions():
            if row["key"] in seen or row["family"] not in families_ok:
                continue
            if self.store.mark_clear(row["key"]) < 2:
                continue
            confirmed = row["polls"] >= self.rules.confirm(row["check_name"])
            if row["alerted"] == 1 and not actions.staged_key(staged, row["key"]):
                self.alerter.send("resolved", f"Resolved: {row['title']}",
                                  f"Back to normal at {local(now)}; lasted about {fmt_dur(now - row['first_seen'])} "
                                  f"(from {local(row['first_seen'])}).",
                                  channels=self.alerter.channels_for(row["severity"]),
                                  sms=f"Resolved: {row['title']}. Back to normal at {local(now)}."
                                  if row["check_name"] in TEXT_CHECKS else None)
            actions.expire_for(self.store, row["key"])
            try:
                actions.on_resolved(self, row, now)
            except Exception:  # noqa: BLE001
                log.exception("closing the Atera ticket failed")
            self.store.resolve(row, now, record=confirmed)
        self.store.commit()

    def events(self, events, now: float) -> None:
        quiet = self.maint_consoles(now) if events else set()
        staged = actions.stages(self.store) if events else {}
        for e in events:
            if self.baseline:
                continue
            if actions.staged_key(staged, e.key):   # not in production: nothing to report
                continue
            if e.console in quiet:   # maintenance mode: keep it in the history, but don't alert
                log.info("Not alerted (maintenance mode): %s", e.title)
                self.store.add_incident(e.key, e.check, e.console, None, e.severity, e.title, e.detail, e.time, e.time, 0)
                continue
            self.alerter.send(e.severity, e.title, e.detail)
            self.store.add_incident(e.key, e.check, e.console, None, e.severity, e.title, e.detail, e.time, e.time, 1)
        self.store.commit()

    # ----------------------------------------------------------------- cycles
    def fast(self) -> None:
        now = time.time()
        try:
            res = fast_checks(self.api, self.rules, self.store)
        except AuthError as e:
            self.api_fail += 1
            self.process([Condition("monitor:auth", "monitor", "monitor", "Monitor", "critical",
                                    "Fleet monitor: Site Manager API key rejected",
                                    f"The API refused the key ({e}). Nothing is being monitored until the key in "
                                    "the add-on settings is fixed.")], {"monitor"}, now)
            self.alerter.heartbeat(False, "API key rejected")
            return
        except (ApiError, OSError) as e:
            self.api_fail += 1
            log.warning("Site Manager unreachable (%s), attempt %d", e, self.api_fail)
            conds = []
            if self.api_fail >= 3:
                conds.append(Condition("monitor:api", "monitor", "monitor", "Monitor", "warning",
                                       "Fleet monitor can't reach the UniFi Site Manager",
                                       f"The last {self.api_fail} checks failed ({e}). Site status is unknown."))
            self.process(conds, {"monitor"}, now)
            self.alerter.heartbeat(False, str(e)[:200])
            return
        self.api_fail = 0
        self.hosts, self.devices, self.summary, self.last_check = res.hosts, res.device_count, res.summary, now
        refine_updates(self.summary, self.console_fw)
        self.store.add_poll(now, len(res.summary), sum(1 for c in res.summary if c["connected"]),
                            sum(c["devices"] for c in res.summary), sum(c["devices_online"] for c in res.summary))
        self.sites_raw = res.sites
        self.process(res.conditions, {"fast", "monitor"}, now)
        self.events(res.events, now)
        self.alerter.heartbeat(True)
        try:
            self.stage_reminder(now)
        except Exception:  # noqa: BLE001
            log.exception("stage reminder failed")
        try:
            self.site_sensors(now)
        except Exception:  # noqa: BLE001
            log.exception("site sensors failed")
        self.update_sensor(now)
        log.info("Checked %d consoles, %d devices: %d problems open", len(self.hosts), self.devices,
                 sum(1 for r in self.store.conditions() if r["alerted"]))

    def deep(self) -> None:
        if not self.hosts:
            return
        now = time.time()
        def remember(hid, devices):
            self.console_fw[hid] = console_firmware(devices)
            sta, err = self.api.connector_get(hid, "network/api/s/default/stat/sta")
            actions.refresh_uplinks(self.store, hid, devices, (sta or {}).get("data") or [] if not err else [])
        conds, events, ok = deep_checks(self.api, self.rules, self.store, self.hosts,
                                        int(self.o.get("deep_poll_minutes") or 5) * 60, on_devices=remember,
                                        health=self.health)
        self.process(conds, ok, now)
        self.events(events, now)
        refine_updates(self.summary, self.console_fw)
        try:
            from web import Status
            for what in notices.sweep(self.store, Status(self).groups(), self.health, now):
                log.info("Acknowledged notice is gone, moved to the history: %s", what)
        except Exception:  # noqa: BLE001
            log.exception("checking acknowledged notices failed")

    def isp_hourly(self) -> None:
        """Hourly internet figures (response time, packet loss, downtime) for each site's main line, kept 100 days
        for the status page's internet view. Site Manager reports every WAN as wan, wan2, ...; the main line is
        the one the console summary picked (failover priority 1 or the site's primary_wan setting)."""
        # The hourly figures can only be asked for 7 or 30 days at a time: 30 to start or to fill a gap, otherwise 7.
        duration = "7d" if self.store.last_isp_hour() > time.time() - 6 * 86400 else "30d"
        try:
            rows = self.api.get_all("/ea/isp-metrics/1h", {"duration": duration})
        except Exception as e:  # noqa: BLE001
            log.warning("Hourly internet figures unavailable: %s", e)
            return
        line = {c["id"]: ((c.get("wan") or {}).get("line") or "WAN").lower() for c in self.summary}
        n = 0
        for m in rows:
            hid = m.get("hostId")
            key = line.get(hid, "wan")
            for p in m.get("periods") or []:
                w = (p.get("data") or {}).get(key) or ((p.get("data") or {}).get("wan") if key in ("wan", "wan1") else None)
                if not w:
                    continue
                try:
                    ts = calendar.timegm(time.strptime(p["metricTime"], "%Y-%m-%dT%H:%M:%SZ"))
                except (KeyError, ValueError):
                    continue
                self.store.save_isp_hour(hid, ts, w.get("avgLatency"), w.get("maxLatency"), w.get("packetLoss"),
                                         w.get("downtime"))
                n += 1
        self.store.prune_isp(time.time())
        self.store.commit()
        log.info("Hourly internet figures: %d hours saved for %d sites", n, len(rows))

    def finish_baseline(self) -> None:
        if not self.baseline:
            return
        rows = [r for r in self.store.conditions() if r["alerted"]]
        lines = [f"- {r['title']} (since {local(r['first_seen'])})" for r in rows]
        for r in rows:
            self.store.mark_alerted(r["key"], r["alert_time"] or time.time(), 1)
        self.store.commit()
        sev = "critical" if any(r["severity"] == "critical" for r in rows) else "warning" if rows else "info"
        self.alerter.send(sev, "UniFi Fleet Monitor is running" + (f": {len(rows)} open problems" if rows else ""),
                          f"Watching {len(self.hosts)} consoles and {self.devices} devices. "
                          + ("Already broken when monitoring started (acknowledge them on the status page once "
                             "you've seen them):\n" + "\n".join(lines) if rows else "No open problems."))
        self.store.set_meta("initialized", True)
        self.baseline = False

    def promote_legacy(self) -> None:
        """Older versions kept problems found at first start as silent "known" items; make them real alerts."""
        rows = [r for r in self.store.conditions() if r["alerted"] == 2]
        if not rows:
            return
        for r in rows:
            self.store.mark_alerted(r["key"], time.time(), 1)
        self.store.commit()
        sev = "critical" if any(r["severity"] == "critical" for r in rows) else "warning"
        self.alerter.send(sev, f"{len(rows)} open problem{'s' if len(rows) > 1 else ''} (found when monitoring started)",
                          "\n".join(f"- {r['title']} (since {local(r['first_seen'])})" for r in rows)
                          + "\nAcknowledge them on the UniFi Fleet Status page once you've seen them.")

    def test_text(self) -> None:
        """One test text when texting is first set up (or its numbers change), not at every restart."""
        a = self.alerter
        if self.baseline or self.o.get("dry_run") or not a.sms_ready() or \
                "sms" not in a.channels_for("critical") + a.channels_for("warning"):
            return
        sig = hashlib.sha256(json.dumps([self.o["twilio_from"], self.o["sms_to"]]).encode()).hexdigest()[:16]
        if self.store.get_meta("sms_tested") == sig:
            return
        if a.send("info", "Test text", "Texting is set up.", channels=["sms"],
                  sms="Test message, network outage alerts by text are set up.").get("sms") == "sent":
            self.store.set_meta("sms_tested", sig)
            self.store.commit()

    def update_sensor(self, now: float) -> None:
        staged = actions.stages(self.store)
        rows = [r for r in self.store.conditions() if r["alerted"] and not actions.staged_key(staged, r["key"])]
        self.alerter.ha_sensor(sum(1 for r in rows if not r["acked_at"]), {
            "friendly_name": "UniFi Fleet Monitor (Dev)" if self.o.get("_dev") else "UniFi Fleet Monitor", "icon": "mdi:lan-check",
            "consoles": len(self.hosts), "devices": self.devices, "last_check": local(now),
            "problems": [{"site": r["console"], "problem": r["title"], "severity": r["severity"],
                          "since": local(r["first_seen"]), "acknowledged": bool(r["acked_at"]),
                          "pre_existing": False} for r in rows]})

    def digest(self) -> None:
        now = time.time()
        open_rows = sorted(self.store.conditions(), key=lambda r: r["first_seen"])
        inc = self.store.incidents_since(now - 86400)
        staged = actions.stages(self.store)
        open_rows = [r for r in open_rows if r["alerted"] and not actions.staged_key(staged, r["key"])]
        lines = ["Open problems:"] + ([f"- {r['title']} (since {local(r['first_seen'])})"
                                       + (" [acknowledged]" if r["acked_at"] else "") for r in open_rows] or ["- none"])
        lines += ["", "Last 24 hours:"] + ([f"- {local(i['started'])}: {i['title']} "
                                            f"({fmt_dur(i['ended'] - i['started']) if i['ended'] > i['started'] else 'event'})"
                                            for i in inc] or ["- nothing"])
        self.alerter.send("info", f"UniFi daily summary: {len(open_rows)} open, {len(inc)} in the last 24 h",
                          "\n".join(lines), channels=[c for c in ("email", "teams") if c in
                                                      (self.o.get("warning_channels") or ["email"])] or ["email"])

    # ----------------------------------------------------------------- loop
    def run(self, once: bool = False) -> None:
        fast_s = int(self.o.get("poll_minutes") or 2) * 60
        deep_s = int(self.o.get("deep_poll_minutes") or 5) * 60
        next_fast = next_deep = 0.0
        next_isp = time.time() + 30
        next_tickets = 0.0
        cycles = 0
        if not self.baseline:
            self.promote_legacy()
        if not self.baseline and not self.o.get("dry_run") and self.o.get("notify_on_start", True):
            # tells you which channels work whenever alerts are switched on or the add-on restarts
            self.alerter.send("info", "UniFi Fleet Monitor started",
                              "Alerts are on. This message confirms this channel works.",
                              channels=sorted(set(self.alerter.channels_for("critical"))
                                              | set(self.alerter.channels_for("warning"))))
        self.test_text()
        while True:
            now = time.time()
            if now >= next_fast:
                self.fast()
                next_fast = now + fast_s
                cycles += 1
                if cycles == 1 and (self.o.get("atera_api_key") or "").strip():
                    try:
                        from atera import Atera
                        from web import Status
                        log.info(Atera(self.o["atera_api_key"].strip(), self.o).check(Status(self).groups()))
                    except Exception as e:  # noqa: BLE001
                        log.warning("Atera connection check failed: %s", e)
            if now >= next_deep and self.hosts:
                try:
                    self.deep()
                except Exception:  # noqa: BLE001
                    log.exception("deep checks failed")
                next_deep = now + deep_s
            self.extras.maybe_run(now)
            if now >= next_tickets:
                try:
                    actions.refresh_tickets(self, now)
                except Exception:  # noqa: BLE001
                    log.exception("reading ticket states failed")
                next_tickets = now + 600
            if now >= next_isp and self.summary:
                try:
                    self.isp_hourly()
                except Exception:  # noqa: BLE001
                    log.exception("hourly internet figures failed")
                next_isp = now + 3600
            # baseline: after enough polls to confirm existing problems, report them once
            if self.baseline and cycles >= max(self.rules.confirm(c) for c in
                                               ("console_offline", "device_offline", "app_down")):
                self.finish_baseline()
            hour = time.localtime().tm_hour
            today = time.strftime("%Y-%m-%d")
            if hour == int(self.o.get("daily_digest_hour", 7)) and self.store.get_meta("digest_day") != today:
                self.store.set_meta("digest_day", today)
                if not self.baseline:
                    self.digest()
            try:
                actions.run_pending(self)
            except Exception:  # noqa: BLE001
                log.exception("running actions failed")
            if once:
                return
            time.sleep(max(5, min(next_fast, next_deep, time.time() + 15) - time.time()))


SECRET_HINTS = {   # field: (description of a good value, test)
    "atera_api_key": ("32 letters/digits or a long token in three dot-separated parts",
                      lambda v: (len(v) == 32 and v.isalnum()) or (v.count(".") == 2 and len(v) > 100 and " " not in v)),
    "smtp_password": ("a Brevo SMTP key starting xsmtpsib-", lambda v: v.startswith("xsmtpsib-")),
    "site_manager_api_key": ("about 32+ characters", lambda v: len(v) >= 30),
    "report_api_token": ("set", lambda v: len(v) >= 16),
    "twilio_auth_token": ("32 letters/digits", lambda v: len(v) == 32 and v.isalnum()),
}


def describe_secrets(opts: dict) -> None:
    """Log the SHAPE of each secret (length, spaces, expected format), never the value, to spot a field that a
    browser's password autofill or a bad paste changed."""
    for k, (want, ok) in SECRET_HINTS.items():
        raw = opts.get(k)
        if not raw:
            continue
        v = str(raw)
        notes = [f"{len(v.strip())} characters"]
        if v != v.strip():
            notes.append("has spaces/new lines around it (trimmed)")
        if any(c.isspace() for c in v.strip()):
            notes.append("HAS SPACES INSIDE")
        notes.append("looks right" if ok(v.strip()) else f"DOESN'T LOOK RIGHT (expected {want})")
        log.info("Setting %s: %s", k, ", ".join(notes))


DEV = bool(os.environ.get("UFM_DEV"))


def apply_dev(opts: dict) -> None:
    """The Dev add-on is a safe test copy: always a dry run, no alerts on any channel, no phone approval
    listener (its action numbers would clash with the real monitor's), no Atera, no Healthchecks check-in,
    and its own Home Assistant sensor."""
    opts.update({"dry_run": True, "critical_channels": [], "warning_channels": [], "ha_notify_services": [],
                 "healthchecks_url": "", "teams_webhook_url": "", "smtp_host": "", "email_to": [], "sms_to": [],
                 "notify_on_start": False, "atera_api_key": "", "_dev": True,
                 "_sensor": "sensor.unifi_fleet_monitor_dev"})
    log.warning("DEV COPY: dry run, no alerts, no Atera, no phone approvals. Nothing is changed in UniFi.")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S")
    opts = json.loads(Path("/data/options.json").read_text())
    describe_secrets(opts)
    if DEV:
        apply_dev(opts)
    key = (opts.pop("site_manager_api_key", "") or "").strip()
    if not key:
        log.error("Set site_manager_api_key in the add-on configuration.")
        while True:
            time.sleep(3600)
    here = Path(__file__).resolve().parent
    m = Monitor(opts, Path("/data"), Path("/config"), here / "rules.default.yaml", key)
    try:
        serve(m, 8099)
    except OSError as e:
        log.error("Status page couldn't start: %s", e)
    try:
        from ha_events import listen
        if not DEV:
            listen(m)
    except Exception as e:  # noqa: BLE001
        log.error("Phone approval buttons unavailable: %s", e)
    token = (opts.get("report_api_token") or "").strip()
    if token:
        try:
            serve(m, 8098, token=token)
        except OSError as e:
            log.error("Report data port couldn't start: %s", e)
    m.run()


if __name__ == "__main__":
    main()
