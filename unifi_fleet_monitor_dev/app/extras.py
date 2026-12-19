"""Hourly, read-only extras for the status page (consoles Butcher IT owns), collected in a background thread so the
2-minute checks never wait for them:

  wifi       connection success and AP satisfaction, last 7 days (Network aggregated dashboard)
  security   threat protection on/off and threats blocked/flagged, last 7 days
  speedtests the router's daily speed tests (last 14 days) for the main line
  changes    admin sign-ins and configuration changes, last 7 days (Network audit log; addresses left out)
  cameras    camera/accessory disconnects and poor-connection (recording gap) events, last 7 days (Protect)
  heartbeats status of external Healthchecks.io checks listed in heartbeat_checks (badge JSON URLs)

Every endpoint here is internal/undocumented: a failure is recorded as "unavailable", never guessed.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from collections import Counter

log = logging.getLogger("extras")
DAY = 86400
GAP_TYPES = ("disconnect", "deviceDisconnected", "poorConnection", "streamRecovery")


def _ms(t: float) -> int:
    return int(t * 1000)


def _fill(raw: str, params: dict) -> str:
    """'{ADMIN} removed {OBJECT} {SECTION}. Source IP: {IP}' -> readable text, without addresses."""
    text = re.sub(r"\.?\s*Source IP: \{IP\}", "", raw or "")
    return re.sub(r"\{(\w+)\}", lambda m: str((params.get(m.group(1)) or {}).get("name") or ""), text).strip()


def network(api, hid: str, line: str | None, now: float) -> dict:
    out: dict = {}
    dash, err = api.connector_get(hid, "network/v2/api/site/default/aggregated-dashboard?historySeconds=604800")
    if isinstance(dash, dict) and not err:
        rc = (dash.get("wifi_connectivity") or {}).get("radio_connectivity") or []
        allr = next((r for r in rc if r.get("radio_filter") == "all"), rc[0] if rc else {})
        at = allr.get("attempts") or {}
        aps = [{"name": (x.get("ap_details") or {}).get("name"), "satisfaction": x.get("satisfaction")}
               for x in (dash.get("most_active_apps_aps_clients") or {}).get("usage_by") or [] if x.get("type") == "ap"]
        if at.get("total_attempts") or aps:
            sr, att, bad = at.get("success_ratio"), at.get("total_attempts") or 0, at.get("failed_client_connections") or 0
            if not att or (sr == 0 and bad < att / 2):   # some consoles report 0% with almost no failures: unknown
                sr = None
            out["wifi"] = {"success": sr, "failed": at.get("failed_client_connections"),
                           "attempts": at.get("total_attempts"), "aps": aps}
        cs = dash.get("cybersecure") or {}
        out["security"] = {"ips_enabled": cs.get("ips_enabled"), "threats": cs.get("threats")}
    else:
        out["errors"] = ["dashboard unavailable"]
    body = {"timestampFrom": _ms(now - 7 * DAY), "timestampTo": _ms(now), "pageSize": 100, "pageNumber": 0}
    blocked = flagged = 0
    for page in range(5):
        r, err = api.connector_post(hid, "network/v2/api/site/default/system-log/all",
                                    {**body, "pageNumber": page, "categories": ["SECURITY"]})
        if err or not isinstance(r, dict):
            break
        for e in r.get("data") or []:
            blocked += e.get("event") == "THREAT_BLOCKED"
            flagged += e.get("event") == "THREAT_DETECTED"
        if page + 1 >= (r.get("total_page_count") or 0):
            break
    out.setdefault("security", {}).update({"blocked": blocked, "flagged": flagged})
    signins: dict = {}
    changes = []
    for page in range(3):
        r, err = api.connector_post(hid, "network/v2/api/site/default/system-log/all",
                                    {**body, "pageNumber": page, "categories": ["AUDIT"]})
        if err or not isinstance(r, dict):
            out.setdefault("errors", []).append("audit log unavailable")
            break
        for e in r.get("data") or []:
            p = e.get("parameters") or {}
            who = (p.get("ADMIN") or {}).get("name") or "?"
            t = (e.get("timestamp") or 0) / 1000
            if e.get("event") == "ADMIN_ACCESS":
                s = signins.setdefault(who, {"who": who, "count": 0, "last": 0, "how": set()})
                s["count"] += 1
                s["last"] = max(s["last"], t)
                s["how"].add((p.get("PLATFORM") or {}).get("name") or "?")
            else:
                changes.append({"t": t, "who": who, "what": _fill(e.get("message_raw"), p) or e.get("event")})
        if page + 1 >= (r.get("total_page_count") or 0):
            break
    out["changes"] = {"signins": sorted(({**s, "how": sorted(s["how"])} for s in signins.values()),
                                        key=lambda s: -s["last"]),
                      "changes": sorted(changes, key=lambda c: -c["t"])[:20], "change_count": len(changes)}
    st, err = api.connector_get(hid, "network/v2/api/site/default/speedtest")
    if isinstance(st, dict) and not err:
        group = (line or "WAN").upper()
        tests = [{"t": (x.get("time") or 0) / 1000, "down": x.get("download_mbps"), "up": x.get("upload_mbps"),
                  "ms": x.get("latency_ms")} for x in st.get("data") or []
                 if x.get("download_mbps") and (x.get("wan_networkgroup") or "WAN").upper() == group
                 and (x.get("time") or 0) / 1000 >= now - 14 * DAY]
        out["speedtests"] = sorted(tests, key=lambda x: x["t"])
    return out


def cameras(api, hid: str, now: float) -> dict:
    q = "&".join(f"types={t}" for t in GAP_TYPES)
    ev, err = api.connector_get(hid, f"protect/api/events?limit=3000&start={_ms(now - 7 * DAY)}&end={_ms(now)}&{q}")
    if err or not isinstance(ev, list):
        return {"error": "camera log unavailable"}
    cams, _ = api.connector_get(hid, "protect/api/cameras")
    names = {c.get("id"): c.get("name") for c in cams or [] if isinstance(c, dict)} if isinstance(cams, list) else {}
    per: dict = {}
    for e in ev:
        md = e.get("metadata") or {}
        name = names.get(e.get("camera")) or ((md.get("name") or {}).get("text")) or "device"
        d = per.setdefault(name, {"name": name, "disconnects": 0, "offline_s": 0, "poor": 0, "poor_s": 0, "last": 0})
        span = max(0, ((e.get("end") or 0) - (e.get("start") or 0)) / 1000) if e.get("end") else 0
        if e.get("type") == "poorConnection":
            d["poor"] += 1
            d["poor_s"] += span
        elif e.get("type") in ("disconnect", "deviceDisconnected"):
            d["disconnects"] += 1
            d["offline_s"] += span
        d["last"] = max(d["last"], (e.get("start") or 0) / 1000)
    rows = sorted(per.values(), key=lambda d: -(d["disconnects"] * 10 + d["poor"]))
    return {"devices": rows[:15], "truncated": len(ev) >= 3000}


def heartbeat(url: str) -> dict:
    """A Healthchecks.io badge JSON URL (Project → Badges → JSON) -> {"status": up|down|grace|late|new|paused}."""
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"Accept": "application/json",
                                    "User-Agent": "UniFi-Fleet-Monitor"}), timeout=10) as r:
            d = json.loads(r.read().decode() or "{}")
        return {"status": str(d.get("status") or "unknown"), "checked": time.time()}
    except Exception as e:  # noqa: BLE001
        return {"status": "unknown", "error": type(e).__name__, "checked": time.time()}


def parse_heartbeats(opts: dict) -> list[dict]:
    """heartbeat_checks entries: 'site or console name part | label | badge JSON URL'."""
    out = []
    for raw in opts.get("heartbeat_checks") or []:
        parts = [p.strip() for p in str(raw).split("|")]
        if len(parts) == 3 and parts[2].startswith("https://"):
            out.append({"match": parts[0], "label": parts[1], "url": parts[2]})
    return out


class Collector:
    """Runs collect() at most once an hour in a background thread; results in .data (host id -> dict) and
    .heartbeats (label list per site match)."""

    def __init__(self, monitor):
        self.m = monitor
        self.data: dict = {}
        self.heartbeats: list[dict] = []
        self.last = 0.0
        self.last_hb = 0.0
        self._busy = threading.Lock()

    def maybe_run(self, now: float) -> None:
        if now - self.last_hb >= 300 and parse_heartbeats(self.m.o):
            self.last_hb = now
            threading.Thread(target=self._heartbeats, daemon=True, name="heartbeats").start()
        if now - self.last < 3600 or not self.m.summary or self._busy.locked():
            return
        self.last = now
        threading.Thread(target=self._run, daemon=True, name="extras").start()

    def _heartbeats(self) -> None:
        self.heartbeats = [{**{k: v for k, v in h.items() if k != "url"}, **heartbeat(h["url"])}
                           for h in parse_heartbeats(self.m.o)]

    def _one(self, c: dict, now: float) -> tuple[str, dict]:
        out: dict = {"at": now}
        try:
            if "network" in (c.get("apps") or {}):
                out.update(network(self.m.api, c["id"], (c.get("wan") or {}).get("line"), now))
            if "protect" in (c.get("apps") or {}):
                out["cameras"] = cameras(self.m.api, c["id"], now)
                for d in out["cameras"].get("devices") or []:   # dev gear etc. from the suppress rules
                    d["expected"] = bool(self.m.rules.suppressed("device_offline", c["name"], d["name"]))
        except Exception as e:  # noqa: BLE001
            log.warning("extras failed for %s: %s", c.get("name"), type(e).__name__)
            out.setdefault("errors", []).append("collection failed")
        return c["id"], out

    def _run(self) -> None:
        with self._busy:
            now = time.time()
            cons = [c for c in list(self.m.summary) if c.get("owner") and c.get("connected")]
            with ThreadPoolExecutor(max_workers=6) as ex:
                res = dict(ex.map(lambda c: self._one(c, now), cons))
            self.data = res
            log.info("Hourly extras collected for %d consoles in %.0f s", len(res), time.time() - now)
