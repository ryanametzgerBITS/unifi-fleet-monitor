"""Approved actions (step 2). Nothing here runs on its own: the monitor PROPOSES actions when it alerts,
and an action runs only after Ryan approves it (phone notification button or the status page).

Allow-list:
  poe_cycle   power-cycle the PoE switch port feeding an offline device (refused if the port feeds a switch)
  restart     restart a UniFi device (only useful if it still answers) or a router with memory trouble
  speedtest   run a speed test on a site's router and report the result
  upgrade     install a waiting firmware update on one Network-managed device (switch, AP, bridge...)
  isp_ticket  email Ryan a ready-to-send provider ticket with exact times and numbers (no change in UniFi)
  atera_ticket  open an Atera ticket for a critical problem at a client site (closed automatically when it clears)
  atera_new     open a general Atera ticket for a client site (planned work); stays open until Ryan closes it
  atera_test    one test ticket (create, comment, close) to verify the Atera connection

Safety: owned consoles only; the proposal must still be valid (its problem still open, the switch still up);
the same action on the same target at most once every 30 minutes; every step is recorded in the actions table.
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
import time

from checks import local

log = logging.getLogger("actions")
DEVMGR = "network/api/s/default/cmd/devmgr"
RATE_LIMIT_S = 30 * 60
UPGRADE_TIMEOUT_S = 30 * 60
UPDATE_QUIET_S = 10 * 60   # keep offline alerts quiet this long after an approved update finishes
PROPOSAL_TTL_S = 6 * 3600
TICKET_TTL_S = 7 * 86400          # a requested general ticket waits this long for approval
TICKET_REPEAT_S = 30 * 86400      # the same title for the same console isn't requested twice within this time
TICKET_PRIORITIES = ("Low", "Medium", "High")


# ------------------------------------------------------------------ remembering which port powers what

def norm(mac) -> str:
    """'E438838146BD' (Site Manager) and 'e4:38:83:81:46:bd' (console) -> 'e438838146bd'."""
    return (mac or "").replace(":", "").replace("-", "").lower()


def colon(mac) -> str:
    n = norm(mac)
    return ":".join(n[i:i + 2] for i in range(0, 12, 2)) if len(n) == 12 else (mac or "")


def refresh_uplinks(store, hid: str, devices: list, clients: list) -> None:
    """Called every deep poll for owned consoles: remember each device's switch and port while it's online."""
    now = time.time()
    by_mac = {d.get("mac"): d for d in devices}
    switches = {d.get("mac") for d in devices if d.get("type") == "usw"}
    feeding: dict = {}   # (switch_mac, port) -> list of macs behind it
    rows = []
    for d in devices:
        u = d.get("uplink") or {}
        if u.get("type") == "wire" and u.get("uplink_mac") and u.get("uplink_remote_port"):
            rows.append((d.get("mac"), d.get("name") or d.get("model"), d.get("type"), u["uplink_mac"],
                         u.get("uplink_remote_port")))
    for c in clients:
        if c.get("is_wired") and c.get("sw_mac") and c.get("sw_port"):
            rows.append((c.get("mac"), c.get("name") or c.get("hostname") or c.get("oui") or c.get("mac"),
                         "client", c["sw_mac"], c["sw_port"]))
    for mac, _, kind, sw, port in rows:
        feeding.setdefault((sw, port), []).append((mac, kind))

    def poe(sw_mac, port) -> bool:
        sw = by_mac.get(sw_mac) or {}
        p = next((p for p in sw.get("port_table") or [] if p.get("port_idx") == port), {})
        return bool(p.get("port_poe") or (p.get("poe_caps") or 0) > 0) and p.get("poe_mode") not in (None, "off") \
            and not p.get("is_uplink")

    for mac, name, kind, sw, port in rows:
        if not mac:
            continue
        feeds_switch = any(k == "usw" or m in switches for m, k in feeding.get((sw, port), []))
        store.db.execute("INSERT OR REPLACE INTO uplinks VALUES (?,?,?,?,?,?,?,?,?,?)",
                         (norm(mac), hid, name, kind, sw, (by_mac.get(sw) or {}).get("name") or sw, port,
                          int(poe(sw, port)), int(feeds_switch), now))
    store.commit()


def _uplink(store, mac: str):
    return store.db.execute("SELECT * FROM uplinks WHERE mac=?", (norm(mac),)).fetchone()


def _shares_port(store, up) -> list[str]:
    rows = store.db.execute("SELECT name FROM uplinks WHERE switch_mac=? AND port=? AND mac<>?",
                            (up["switch_mac"], up["port"], up["mac"])).fetchall()
    return [r["name"] for r in rows]


# ------------------------------------------------------------------ quiet while updating

def updating_hosts(store, now: float) -> dict[str, str]:
    """host_id -> device name for consoles with an approved firmware update waiting, running, or finished in the
    last 10 minutes. While it's there, new "device offline" alerts on that console are held back: the updated
    device restarts, and a bridge's partner or anything behind it drops for a few minutes too."""
    out: dict[str, str] = {}
    for r in store.db.execute(
            "SELECT host_id, target, status FROM actions WHERE kind='upgrade' AND (status IN ('approved','running') "
            "OR (status='done' AND finished > ?))", (now - UPDATE_QUIET_S,)).fetchall():
        t = json.loads(r["target"] or "{}")
        if r["status"] == "approved" and (t.get("run_at") or 0) > now:
            continue   # scheduled for later: not quiet yet
        out[r["host_id"]] = t.get("device") or "a device"
    return out


def maintenance(store, now: float) -> dict[str, dict]:
    """Sites in maintenance mode right now: site name -> {"until", "since", "note"}."""
    return {s: v for s, v in (store.get_meta("maintenance", {}) or {}).items() if (v.get("until") or 0) > now}


STAGES = {"staging": "Staging", "development": "Development", "nonproduction": "Non-production"}   # default: production


def stages(store) -> dict[str, dict]:
    """Consoles that aren't in production: host id -> {"stage", "since"}. They're watched but never alert or count."""
    return {h: v for h, v in (store.get_meta("stages", {}) or {}).items() if (v or {}).get("stage") in STAGES}


def staged_key(staged, key: str) -> bool:
    """Is this problem or event key ("check:<host id>[:device]") about one of the consoles that aren't in production?"""
    rest = (key or "").partition(":")[2]
    return any(rest == h or rest.startswith(h + ":") for h in staged)


def hold(store, conds: list, now: float, maint_consoles: set[str] | None = None) -> list:
    """Drop NEW problems that are expected right now:
    - device_offline on a console where an approved firmware update is running (or finished < 10 min ago);
    - anything on a console whose site is in maintenance mode;
    - anything on a console that isn't in production (staging, development, non-production).
    Problems already open stay as they are (so nothing is falsely reported resolved); whatever is still wrong
    once the update window or maintenance ends alerts as usual."""
    quiet = updating_hosts(store, now)
    maint_consoles = maint_consoles or set()
    staged = stages(store)
    if not quiet and not maint_consoles and not staged:
        return conds
    rows = store.conditions()
    known = {row["key"] for row in rows}
    alerted = {row["key"] for row in rows if row["alerted"]}
    keep = []
    for c in conds:
        if c.key not in alerted and staged_key(staged, c.key):
            continue
        if c.key not in known:
            if c.console in maint_consoles:
                log.info("Held back (maintenance mode): %s", c.title)
                continue
            hid = next((h for h in quiet if c.key.startswith(f"device_offline:{h}:")), None)
            if c.check == "device_offline" and hid:
                log.info("Held back during the %s update: %s", quiet[hid], c.title)
                continue
        keep.append(c)
    return keep


def hold_for_updates(store, conds: list, now: float) -> list:
    return hold(store, conds, now)


# ------------------------------------------------------------------ proposals

def _add(store, cond, kind: str, hid: str, title: str, detail: str, target: dict) -> dict:
    now = time.time()
    cur = store.db.execute(
        "INSERT INTO actions (created, condition_key, kind, host_id, console, title, detail, target, status, expires)"
        " VALUES (?,?,?,?,?,?,?,?, 'proposed', ?)",
        (now, cond.key if cond else None, kind, hid, cond.console if cond else target.get("console"), title, detail,
         json.dumps(target), now + PROPOSAL_TTL_S))
    store.commit()
    return {"id": cur.lastrowid, "kind": kind, "title": title}


def is_client(opts: dict, console: str) -> bool:
    pats = [str(p).strip().casefold() for p in (opts or {}).get("client_sites") or [] if str(p).strip()]
    return any(p in (console or "").casefold() for p in pats)


def propose(store, cond, hosts_by_name: dict, opts: dict | None = None) -> list[dict]:
    """Suggested actions for a problem that's about to alert."""
    host = hosts_by_name.get(cond.console)
    if not host:
        return []
    hid = host["id"]
    out = []
    if (opts or {}).get("atera_api_key") and cond.severity == "critical" and is_client(opts, cond.console):
        out.append(_add(store, cond, "atera_ticket", hid, "Create an Atera ticket",
                        "Opens a ticket for this client in Atera with the details; it's commented on and closed "
                        "automatically when the problem clears.", {"console": cond.console}))
    if not host.get("owner"):
        return out
    if cond.check == "device_offline":
        mac = cond.key.rsplit(":", 1)[1]
        up = _uplink(store, mac)
        if up and up["poe"] and not up["feeds_switch"]:
            also = _shares_port(store, up)
            out.append(_add(store, cond, "poe_cycle", hid, f"Power-cycle port {up['port']} on {up['switch_name']}",
                            f"Turns the power to {cond.device or 'the device'} off and on (about 1 minute)."
                            + (f" Also on that port: {', '.join(also)}." if also else ""),
                            {"switch_mac": up["switch_mac"], "port": up["port"], "device": cond.device,
                             "switch_name": up["switch_name"], "mac": mac}))
        elif up and up["kind"] in ("uap", "usw", "uacc", "ubb"):
            out.append(_add(store, cond, "restart", hid, f"Restart {cond.device}",
                            "Sends a restart. Only works if the device still answers the controller.",
                            {"mac": colon(mac), "device": cond.device}))
    elif cond.check == "primary_wan_down":
        out.append(_add(store, cond, "speedtest", hid, "Run a speed test",
                        "Runs a speed test on the router and sends you the result.", {}))
        out.append(_add(store, cond, "isp_ticket", hid, "Email me an ISP ticket draft",
                        "Emails you a ready-to-send ticket for the provider with the exact times and numbers.", {}))
    elif cond.check == "gateway_memory":
        out.append(_add(store, cond, "restart", hid, f"Restart the router ({cond.device})",
                        "Clears its memory. The whole site is offline for about 3-5 minutes while it restarts.",
                        {"mac": None, "device": cond.device, "gateway": True}))
    return out


def next_install_time(hour: int, now: float | None = None) -> float:
    """The next time the clock (local time) reaches hour:00."""
    now = now or time.time()
    lt = time.localtime(now)
    t = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, hour, 0, 0, 0, 0, -1))
    return t if t > now + 60 else time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday + 1, hour, 0, 0, 0, 0, -1))


def propose_upgrade(store, hid: str, console: str, upd: dict, run_at: float | None = None) -> dict:
    to = upd.get("to") or "the latest version"
    t = {"console": console, "mac": norm(upd["mac"]), "device": upd["name"], "from": upd.get("from"), "to": upd.get("to")}
    if run_at:
        t["run_at"] = run_at
    a = _add(store, None, "upgrade", hid, f"Update {upd['name']} to {to}",
             f"Installs firmware {to} on {upd['name']} ({upd.get('model') or 'device'}), now on {upd.get('from')}. "
             "The device restarts and is offline for a few minutes."
             + (f" Scheduled for {local(run_at)}." if run_at else ""), t)
    if run_at:   # a scheduled install must stay approvable until it runs
        store.db.execute("UPDATE actions SET expires=? WHERE id=?", (run_at + 3600, a["id"]))
        store.commit()
    return a


def scheduled_upgrades(store) -> list[dict]:
    """Approved updates waiting for their time (target.run_at in the future)."""
    out = []
    for r in store.db.execute("SELECT id, host_id, console, title, target FROM actions WHERE kind='upgrade' "
                              "AND status='approved'").fetchall():
        t = json.loads(r["target"] or "{}")
        if t.get("run_at"):
            out.append({"id": r["id"], "host_id": r["host_id"], "console": r["console"], "title": r["title"],
                        "mac": t.get("mac"), "device": t.get("device"), "run_at": t["run_at"]})
    return out


def cancel_scheduled(db_path, action_id: int) -> tuple[bool, str]:
    db = sqlite3.connect(str(db_path), timeout=10)
    db.row_factory = sqlite3.Row
    try:
        r = db.execute("SELECT * FROM actions WHERE id=?", (action_id,)).fetchone()
        if not r or r["kind"] != "upgrade" or r["status"] != "approved" \
                or not json.loads(r["target"] or "{}").get("run_at"):
            return False, "not a scheduled update that's still waiting"
        db.execute("UPDATE actions SET status='dismissed', finished=?, result='Cancelled before it ran.' WHERE id=?",
                   (time.time(), action_id))
        db.commit()
        log.info("Scheduled action %s cancelled: %s", action_id, r["title"])
        return True, "cancelled"
    finally:
        db.close()


def propose_isp_ticket(store, hid: str, console: str) -> dict:
    """On demand from the status page."""
    return _add(store, None, "isp_ticket", hid, "Email me an ISP ticket draft",
                "Emails you a ready-to-send ticket for the provider with the exact times and numbers.",
                {"console": console})


def propose_speedtest(store, hid: str, console: str) -> dict:
    """On demand from the status page (still needs approval like any other action)."""
    return _add(store, None, "speedtest", hid, "Run a speed test", "Runs a speed test on the router.",
                {"console": console})


def expire_for(store, cond_key: str) -> None:
    store.db.execute("UPDATE actions SET status='expired', finished=? WHERE condition_key=? AND status='proposed'",
                     (time.time(), cond_key))


# ------------------------------------------------------------------ approval (web thread / Home Assistant listener)

def decide(db_path, action_id: int, approve: bool, via: str) -> tuple[bool, str]:
    db = sqlite3.connect(str(db_path), timeout=10)
    db.row_factory = sqlite3.Row
    try:
        r = db.execute("SELECT * FROM actions WHERE id=?", (action_id,)).fetchone()
        if not r:
            return False, "no such action"
        if r["status"] != "proposed":
            return False, f"already {r['status']}"
        if time.time() > (r["expires"] or 0):
            db.execute("UPDATE actions SET status='expired' WHERE id=?", (action_id,))
            db.commit()
            return False, "expired"
        db.execute("UPDATE actions SET status=?, approved_at=?, approved_via=? WHERE id=?",
                   ("approved" if approve else "dismissed", time.time(), via, action_id))
        db.commit()
        log.info("Action %s %s via %s: %s", action_id, "approved" if approve else "dismissed", via, r["title"])
        return True, "approved" if approve else "dismissed"
    finally:
        db.close()


# ------------------------------------------------------------------ execution (main loop only)

def run_pending(m) -> None:
    store, now = m.store, time.time()
    try:
        notify_tickets(m)
    except Exception:  # noqa: BLE001
        log.exception("sending ticket requests failed")
    for r in store.db.execute("SELECT * FROM actions WHERE status IN ('approved','running') ORDER BY id").fetchall():
        try:
            if r["status"] == "approved":
                if (json.loads(r["target"] or "{}").get("run_at") or 0) > now:
                    continue   # scheduled for later (e.g. a night-time update)
                _start(m, r, now)
            else:
                _poll(m, r, now)
        except Exception as e:  # noqa: BLE001 - an action must never stop monitoring
            log.exception("action %s failed", r["id"])
            _finish(m, r, False, f"Error: {type(e).__name__}: {str(e)[:150]}")
    store.commit()


def _finish(m, r, ok: bool, result: str, running: bool = False) -> None:
    m.store.db.execute("UPDATE actions SET status=?, result=?, finished=? WHERE id=?",
                       ("running" if running else "done" if ok else "failed", result, None if running else time.time(),
                        r["id"]))
    m.store.commit()
    if running:
        return
    m.alerter.send("resolved" if ok else "warning", f"{'Done' if ok else 'Action failed'}: {r['title']} ({r['console']})",
                   result + f"\nApproved {local(r['approved_at'])} via {r['approved_via']}.",
                   channels=[c for c in ("push", "email") if c in (m.o.get("warning_channels") or ["push", "email"])])


def _host(m, hid):
    return next((h for h in m.hosts if h.get("id") == hid), None)


def _start(m, r, now: float) -> None:
    t = json.loads(r["target"] or "{}")
    if r["kind"] in ("atera_ticket", "atera_new", "atera_test"):
        return _atera(m, r, t)
    host = _host(m, r["host_id"])
    if not host or not host.get("owner"):
        return _finish(m, r, False, "Refused: not a console Butcher IT owns.")
    if (host.get("reportedState") or {}).get("state") != "connected":
        return _finish(m, r, False, "Refused: the console isn't connected right now.")
    if r["condition_key"] and r["kind"] in ("poe_cycle", "restart") and not m.store.condition(r["condition_key"]):
        return _finish(m, r, True, "Not needed any more: the problem cleared before the action ran.")
    recent = m.store.db.execute(
        "SELECT 1 FROM actions WHERE kind=? AND host_id=? AND target=? AND status IN ('done','running') AND id<>? "
        "AND finished > ?", (r["kind"], r["host_id"], r["target"], r["id"], now - RATE_LIMIT_S)).fetchone()
    if recent:
        return _finish(m, r, False, "Refused: the same action ran less than 30 minutes ago.")
    hid = r["host_id"]
    if m.o.get("dry_run"):
        return _finish(m, r, True, f"[dry run] Would have run {r['kind']} with {t}.")

    if r["kind"] == "poe_cycle":
        devs, err = m.api.connector_get(hid, "network/api/s/default/stat/device")
        sw = next((d for d in (devs or {}).get("data") or [] if d.get("mac") == t["switch_mac"]), None)
        if err or not sw or sw.get("state") != 1:
            return _finish(m, r, False, f"Refused: the switch {t.get('switch_name')} isn't online ({err or 'offline'}).")
        port = next((p for p in sw.get("port_table") or [] if p.get("port_idx") == t["port"]), None)
        if not port or port.get("is_uplink") or not (port.get("port_poe") or (port.get("poe_caps") or 0) > 0):
            return _finish(m, r, False, f"Refused: port {t['port']} isn't a PoE device port any more.")
        res, err = m.api.connector_post(hid, DEVMGR, {"cmd": "power-cycle", "mac": t["switch_mac"], "port_idx": t["port"]})
        return _done_or_fail(m, r, res, err, f"Port {t['port']} on {t['switch_name']} was power-cycled for "
                                             f"{t.get('device')}. You'll get a Resolved message when it's back.")
    if r["kind"] == "restart":
        mac = t.get("mac")
        if t.get("gateway"):
            devs, err = m.api.connector_get(hid, "network/api/s/default/stat/device")
            mac = next((d.get("mac") for d in (devs or {}).get("data") or [] if d.get("type") in ("udm", "ugw", "uxg")), None)
        if not mac:
            return _finish(m, r, False, "Refused: couldn't find the device.")
        res, err = m.api.connector_post(hid, DEVMGR, {"cmd": "restart", "mac": mac, "reboot_type": "soft"})
        return _done_or_fail(m, r, res, err, f"Restart sent to {t.get('device')}.")
    if r["kind"] == "upgrade":
        devs, err = m.api.connector_get(hid, "network/api/s/default/stat/device")
        dev = next((d for d in (devs or {}).get("data") or [] if norm(d.get("mac")) == t["mac"]), None)
        if err or not dev:
            return _finish(m, r, False, f"Refused: couldn't find {t.get('device')} on the console ({err or 'not listed'}).")
        if dev.get("state") != 1:
            return _finish(m, r, False, f"Refused: {t.get('device')} isn't online.")
        if not dev.get("upgradable"):
            return _finish(m, r, True, f"Not needed: the console shows no update waiting for {t.get('device')} "
                                       f"(it's on {dev.get('version')}).")
        res, err = m.api.connector_post(hid, DEVMGR, {"cmd": "upgrade", "mac": colon(t["mac"])})
        if err or not _rc_ok(res):
            return _finish(m, r, False, f"The console didn't start the update ({err or _rc_msg(res)}).")
        return _finish(m, r, True, json.dumps({"started": now, "was": dev.get("version"),
                                               "to": dev.get("upgrade_to_firmware")}), running=True)
    if r["kind"] == "speedtest":
        res, err = m.api.connector_post(hid, DEVMGR, {"cmd": "speedtest"})
        if err or not _rc_ok(res):
            return _finish(m, r, False, f"The router didn't start the speed test ({err or _rc_msg(res)}).")
        return _finish(m, r, True, json.dumps({"started": now}), running=True)
    if r["kind"] == "isp_ticket":
        body = isp_ticket(m, hid, r["console"])
        m.alerter.send("info", f"ISP ticket draft: {r['console']}", body, channels=["email"])
        return _finish(m, r, True, "Ticket draft emailed to you. Nothing was sent to the provider.")
    return _finish(m, r, False, f"Unknown action {r['kind']}.")


def _poll_upgrade(m, r, now: float) -> None:
    t, st = json.loads(r["target"] or "{}"), json.loads(r["result"] or "{}")
    devs, err = m.api.connector_get(r["host_id"], "network/api/s/default/stat/device")
    dev = next((d for d in (devs or {}).get("data") or [] if norm(d.get("mac")) == t.get("mac")), None)
    if dev and dev.get("state") == 1 and dev.get("version") and dev.get("version") != st.get("was"):
        return _finish(m, r, True, f"{t.get('device')} updated: {st.get('was')} -> {dev.get('version')}, and it's back online.")
    if now - (st.get("started") or now) > UPGRADE_TIMEOUT_S:
        return _finish(m, r, False, f"{t.get('device')} didn't finish updating within 30 minutes "
                                    f"(still {dev.get('version') if dev else 'not reporting'}). Check it on the console.")


def _poll(m, r, now: float) -> None:
    if r["kind"] == "upgrade":
        return _poll_upgrade(m, r, now)
    if r["kind"] != "speedtest":
        return
    started = json.loads(r["result"] or "{}").get("started") or now
    res, err = m.api.connector_post(r["host_id"], DEVMGR, {"cmd": "speedtest-status"})
    d = ((res or {}).get("data") or [{}])[0] if isinstance(res, dict) else {}
    ran = (d.get("rundate") or 0)
    if d.get("xput_download") and ran >= started - 5:
        return _finish(m, r, True, f"Speed test: {d.get('xput_download', 0):.0f} Mbps down, "
                                   f"{d.get('xput_upload', 0):.0f} Mbps up, {d.get('latency', '?')} ms.")
    if now - started > 300:
        return _finish(m, r, False, "The speed test didn't report a result within 5 minutes; check UniFi.")


def _rc_ok(res) -> bool:
    return isinstance(res, dict) and (res.get("meta") or {}).get("rc") == "ok"


def _rc_msg(res) -> str:
    if not isinstance(res, dict):
        return "no answer"
    return (res.get("meta") or {}).get("msg") or "no answer"


def _done_or_fail(m, r, res, err, ok_text: str) -> None:
    if err or not _rc_ok(res):
        return _finish(m, r, False, f"UniFi refused the command ({err or _rc_msg(res)}).")
    return _finish(m, r, True, ok_text)


# ------------------------------------------------------------------ Atera

def _atera(m, r, t: dict) -> None:
    from atera import Atera, AteraError
    key = (m.o.get("atera_api_key") or "").strip()
    if not key:
        return _finish(m, r, False, "Atera isn't set up (no atera_api_key).")
    at = Atera(key, m.o)
    if m.o.get("dry_run"):
        return _finish(m, r, True, f"[dry run] Would have created an Atera ticket for {t.get('console')}.")
    try:
        if r["kind"] == "atera_test":
            site = t.get("console") or ""
            cust = at.customer_for(site) or at.own_customer()
            if not cust:
                return _finish(m, r, False, f"No Atera customer matches {site}; add it to atera_customers.")
            steps = []
            tid = at.create_ticket(cust, "TEST from UniFi Fleet Monitor (safe to ignore)",
                                   "Test ticket created to check the monitor's Atera connection. It will be "
                                   "commented on and closed automatically.", site_down=False, site=site)
            steps.append(f"created ticket #{tid} under {at.filed_under}")
            f = at.set_fields(tid)
            if f:
                steps.append(f.replace("couldn't set", "FAILED to set"))
            try:
                at.comment(tid, "Test comment from the UniFi Fleet Monitor.")
                steps.append("added a comment")
            except AteraError as e:
                steps.append(f"comment FAILED ({e})")
            try:
                at.close(tid)
                steps.append("closed it")
            except AteraError as e:
                steps.append(f"closing FAILED ({e})")
            ok = all("FAILED" not in x for x in steps)
            return _finish(m, r, ok, "Atera test: " + ", ".join(steps) + ".")
        if r["kind"] == "atera_new":
            site = t.get("console") or ""
            if not is_client(m.o, site):
                return _finish(m, r, False, "Refused: not a client site.")
            cust = at.customer_for(site) or at.own_customer()
            if not cust:
                return _finish(m, r, False, f"No Atera customer matches {site}; add it to atera_customers.")
            tid = at.create_ticket(cust, t["title"], f"{t['detail']}\n\nRequested {local(r['created'])}. Created by the "
                                   f"UniFi Fleet Monitor (approved via {r['approved_via']}).", site_down=False, site=site,
                                   general=t.get("priority") or "Medium")
            fields = at.set_fields(tid)
            return _finish(m, r, True, f"Atera ticket #{tid} created under {at.filed_under}"
                                       + (f" ({fields})" if fields else "") + ". It stays open until you close it.")
        cond = m.store.condition(r["condition_key"]) if r["condition_key"] else None
        if not cond:
            return _finish(m, r, True, "Not needed any more: the problem cleared before the ticket was created.")
        cust = at.customer_for(cond["console"]) or at.own_customer()
        if not cust:
            return _finish(m, r, False, f"No Atera customer matches {cond['console']}; add it to atera_customers.")
        site_down = "SITE DOWN" in (cond["title"] or "") or cond["check_name"] in ("primary_wan_down",)
        tid = at.create_ticket(cust, cond["title"], f"{cond['detail']}\n\nFirst seen {local(cond['first_seen'])}. "
                               f"Created by the UniFi Fleet Monitor (approved via {r['approved_via']}).", site_down,
                               site=cond["console"])
        fields = at.set_fields(tid)
        m.store.db.execute("INSERT OR REPLACE INTO atera_tickets VALUES (?,?,?)", (r["condition_key"], tid, time.time()))
        m.store.commit()
        return _finish(m, r, True, f"Atera ticket #{tid} created under {at.filed_under}" + (f" ({fields})" if fields else "") + ". "
                                   "It will be commented on and closed when the problem clears.")
    except AteraError as e:
        return _finish(m, r, False, f"Atera refused: {e}")


def on_resolved(m, row, now: float) -> None:
    """A problem cleared: comment on and close its Atera ticket, if one was created."""
    t = m.store.db.execute("SELECT ticket_id FROM atera_tickets WHERE condition_key=?", (row["key"],)).fetchone()
    key = (m.o.get("atera_api_key") or "").strip()
    if not t or not key:
        return
    from atera import Atera, AteraError
    at = Atera(key, m.o)
    mins = max(1, round((now - row["first_seen"]) / 60))
    msg = f"Resolved: back to normal at {local(now)} after about {mins} min. Closed by the UniFi Fleet Monitor."
    done = []
    for step, fn in (("comment", lambda: at.comment(t["ticket_id"], msg)), ("close", lambda: at.close(t["ticket_id"]))):
        try:
            fn()
            done.append(step)
        except AteraError as e:
            log.warning("Atera %s on ticket %s failed: %s", step, t["ticket_id"], e)
    m.store.db.execute("DELETE FROM atera_tickets WHERE condition_key=?", (row["key"],))
    log.info("Atera ticket %s: %s", t["ticket_id"], ", ".join(done) or "nothing done (errors above)")


TICKET_DAYS = 180           # how far back tickets are listed
TICKET_CLOSED = ("closed", "resolved", "deleted")


def tickets(rows, state: dict) -> list[dict]:
    """The tickets the monitor created (not the test ones), newest first, with the state last read from Atera.
    rows: finished atera_new / atera_ticket actions; state: the "atera_state" meta, by ticket number."""
    out = []
    for r in rows:
        m = re.search(r"Atera ticket #(\d+) created", r["result"] or "")
        if not m:
            continue
        s = (state or {}).get(m[1]) or {}
        # Atera's own title without the "[site] " the monitor puts in front
        title = re.sub(r"^\[[^\]]*\]\s*", "", s.get("title") or "") or r["title"].removeprefix("Create ticket: ")
        out.append({"id": int(m[1]), "console": r["console"], "kind": "work" if r["kind"] == "atera_new" else "outage",
                    "title": title, "created": r["finished"] or r["created"], "status": s.get("status"),
                    "priority": s.get("priority"), "technician": s.get("technician"), "checked": s.get("checked"),
                    "closed_seen": s.get("closed_seen"),
                    "open": str(s.get("status") or "").casefold() not in TICKET_CLOSED})
    return sorted(out, key=lambda t: -t["id"])


TICKET_SQL = ("SELECT id, kind, console, title, detail, created, finished, result, condition_key FROM actions WHERE "
              "kind IN ('atera_new', 'atera_ticket') AND status='done' AND created >= ?")


def refresh_tickets(m, now: float) -> None:
    """Read the state of the monitor's tickets from Atera: open ones every time, closed ones every 6 hours (in case
    one is reopened). Read-only. Stops at the first connection problem and keeps what it knew."""
    key = (m.o.get("atera_api_key") or "").strip()
    if not key:
        return
    from atera import Atera, AteraError
    state = m.store.get_meta("atera_state", {}) or {}
    todo = [t for t in tickets(m.store.db.execute(TICKET_SQL, (now - TICKET_DAYS * 86400,)).fetchall(), state)
            if t["open"] or now - (t["checked"] or 0) > 6 * 3600]
    if not todo:
        return
    at, changed = Atera(key, m.o), False
    for t in todo[:50]:
        try:
            s = at.ticket(t["id"]) or {"status": "Deleted"}
        except AteraError as e:
            log.warning("Couldn't read ticket %s from Atera: %s", t["id"], str(e)[:200])
            break
        s["checked"] = now
        s["title"] = s.get("title") or (state.get(str(t["id"])) or {}).get("title")
        if s["status"].casefold() in TICKET_CLOSED:
            s["closed_seen"] = t["closed_seen"] or now
        state[str(t["id"])] = s
        changed = True
    if changed:
        m.store.set_meta("atera_state", state)


def propose_ticket(store, hid: str, console: str, title: str, detail: str, priority: str = "Medium",
                   notify: bool = False) -> tuple[dict | None, str]:
    """Request a general ticket. It's only a proposal: nothing reaches Atera until Ryan approves it.
    notify: also send it to the phone with an Approve button (requests that didn't start on the status page)."""
    title, detail = " ".join(str(title or "").split())[:150], str(detail or "").strip()[:8000]
    if not title or not detail:
        return None, "a title and a description are needed"
    if priority not in TICKET_PRIORITIES:
        return None, "priority must be Low, Medium or High"
    now = time.time()
    for r in store.db.execute("SELECT id, status, target, result, created, expires FROM actions WHERE kind='atera_new' "
                              "AND console=? AND status IN ('proposed','approved','running','done')", (console,)).fetchall():
        if json.loads(r["target"] or "{}").get("title", "").casefold() != title.casefold():
            continue
        if r["status"] == "proposed" and (r["expires"] or 0) > now:
            return None, "already waiting for approval"
        if r["status"] in ("approved", "running"):
            return None, "already being created"
        if r["status"] == "done" and r["created"] > now - TICKET_REPEAT_S:
            return None, f"already done: {r['result']}"
    a = _add(store, None, "atera_new", hid, f"Create ticket: {title}", detail,
             {"console": console, "title": title, "detail": detail, "priority": priority, "notify": bool(notify)})
    store.db.execute("UPDATE actions SET expires=? WHERE id=?", (now + TICKET_TTL_S, a["id"]))
    store.commit()
    return a, "waiting for approval"


def notify_tickets(m) -> None:
    """Send newly requested tickets to the phone once, with an Approve button (main loop only)."""
    for r in m.store.db.execute("SELECT * FROM actions WHERE kind='atera_new' AND status='proposed'").fetchall():
        t = json.loads(r["target"] or "{}")
        if not t.get("notify") or (r["expires"] or 0) < time.time():
            continue
        t["notify"] = False   # first, so a failing phone can't cause a message every cycle
        m.store.db.execute("UPDATE actions SET target=? WHERE id=?", (json.dumps(t), r["id"]))
        m.store.commit()
        m.alerter.send("info", f"Ticket request: {r['console']}", f"{t.get('title')}\n{t.get('detail')}"[:600],
                       channels=["push"], actions=[{"id": r["id"], "title": "Create the Atera ticket"}])


def propose_atera_test(store, hid: str, console: str) -> dict:
    return _add(store, None, "atera_test", hid, "Create an Atera test ticket",
                "Creates, comments on and closes one test ticket to check the Atera connection.", {"console": console})


# ------------------------------------------------------------------ ISP ticket draft

def isp_ticket(m, hid: str, console: str) -> str:
    now = time.time()
    lines = []
    try:
        sites = m.api.get_all("/v1/sites")
    except Exception:  # noqa: BLE001
        sites = []
    site = next((s for s in sites if s.get("hostId") == hid), {})
    wans = (site.get("statistics") or {}).get("wans") or {}
    prim = next((n for n, w in wans.items() if w.get("failoverPriority") == 1), next(iter(wans), None))
    w = wans.get(prim) or {}
    isp = (w.get("ispInfo") or {}).get("name") or "the provider"
    iss = w.get("wanIssues") or []
    down = [i["index"] * 300 for i in iss if i.get("wanDowntime")]
    slow = [i for i in iss if i.get("highLatency")]
    peak = max([i.get("latencyMaxMs") or 0 for i in iss] or [0])
    log_events = []
    res, err = m.api.connector_post(hid, "network/v2/api/site/default/system-log/all",
                                    {"timestampFrom": int((now - 30 * 86400) * 1000), "timestampTo": int(now * 1000),
                                     "pageSize": 100, "pageNumber": 0, "categories": ["INTERNET_AND_WAN"]})
    if isinstance(res, dict):
        log_events = res.get("data") or []
    fails = sorted(e["timestamp"] / 1000 for e in log_events if "FAILED" in (e.get("key") or ""))
    lat_days = sorted({local(e["timestamp"] / 1000).split(",")[0] for e in log_events if "LATENCY" in (e.get("key") or "")})
    st, _ = m.api.connector_get(hid, "network/v2/api/site/default/speedtest")
    tests = sorted([t for t in ((st or {}).get("data") or []) if t.get("download_mbps")], key=lambda t: t["time"])[-7:] \
        if isinstance(st, dict) else []
    lines.append(f"Subject: Intermittent internet drops - [account number]\n")
    lines.append(f"Hello,\n\nI manage the network for [customer] at [service address], account [account number]. "
                 f"The {isp} service is dropping intermittently and I'd like the line and modem checked.\n")
    lines.append("What we're seeing:")
    if down:
        lines.append(f"- Last 24 hours: internet marked down in {len(down)} five-minute periods "
                     f"({', '.join(local(t) for t in down[-6:])}).")
    if slow:
        lines.append(f"- Response times were high in {len(slow)} five-minute periods in the last 24 hours (peak {peak} ms).")
    if fails:
        lines.append(f"- Connection failures logged by the router in the last 30 days: "
                     f"{', '.join(local(t) for t in fails[-10:])}.")
    if lat_days:
        lines.append(f"- High-latency alerts on {len(lat_days)} days in the last 30 days.")
    if tests:
        dl = [t["download_mbps"] for t in tests]
        ul = [t["upload_mbps"] for t in tests]
        lines.append(f"- Daily speed tests are normal when it's working: {min(dl):.0f}-{max(dl):.0f} Mbps down, "
                     f"{min(ul):.0f}-{max(ul):.0f} Mbps up, so the problem is stability, not speed.")
    lines.append(f"\nWhat we've ruled out: the router stayed up during the drops; the problem is on the provider side "
                 f"of the connection. Public IP: {w.get('externalIp') or '[ip]'}.\n")
    lines.append("Please check:\n1. Signal levels and noise on the line, and the modem's event log at the times above.\n"
                 "2. Area congestion at those times.\n3. The modem, cable and connectors; replace the modem if it logs errors.\n")
    lines.append("Please send the ticket number and whether a technician visit is needed.\n\n[your name]\nButcher IT Solutions LLC")
    return "\n".join(lines) + "\n\n(Draft from the UniFi Fleet Monitor. Fill in the brackets and check it before sending.)"
