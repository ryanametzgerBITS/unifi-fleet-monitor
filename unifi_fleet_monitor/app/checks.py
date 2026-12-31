"""The checks. Each returns Conditions (problems that are true right now) and one-off Events.

fast (every poll_minutes, all consoles, Site Manager API):
  console_offline   console not connected to the UniFi cloud (enriched by the outside ping)
  device_offline    a switch, access point, bridge, camera... reports offline
  app_down          Network / Protect / Access / Talk installed but not running
  primary_wan_down  the main internet line's port is down (site may be on its backup)
deep (every deep_poll_minutes, consoles Butcher IT owns, through the console connector):
  gateway_memory, ups_on_battery, ups_battery_low, recording_disabled, drive_unhealthy,
  protect_crash (event: Protect restarted after an unclean shutdown)
"""
from __future__ import annotations

import ipaddress
import logging
import platform
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from api import ApiError, SiteManager
from rules import Rules

log = logging.getLogger("checks")

APPS = {"network": "critical", "protect": "critical", "access": "warning", "talk": "warning"}
APP_LABEL = {"network": "Network", "protect": "Protect (cameras)", "access": "Access (doors)", "talk": "Talk (phones)"}


def site_key(ip: str | None, name: str) -> str | None:
    """Consoles are at the same site when they share a public address AND their names start with the same word
    (the client). The address alone isn't enough: a client's router set up at the office reports the office's
    address, and would otherwise be mixed up with the office's own consoles."""
    if not ip:
        return None
    first = next((w for w in "".join(ch if ch.isalnum() else " " for ch in (name or "").casefold()).split()), "")
    return f"{ip}|{first}"


@dataclass
class Condition:
    key: str
    check: str
    family: str          # "fast" or "deep:<host id>": only that family's run can clear it
    console: str
    severity: str        # critical | warning | info
    title: str
    detail: str
    device: str | None = None


@dataclass
class Event:
    key: str
    check: str
    console: str
    severity: str
    title: str
    detail: str
    time: float


@dataclass
class FastResult:
    conditions: list = field(default_factory=list)
    hosts: list = field(default_factory=list)
    device_count: int = 0
    summary: list = field(default_factory=list)   # one entry per console, for the status page
    sites: list = field(default_factory=list)     # raw /v1/sites (for the hourly internet figures)
    events: list = field(default_factory=list)    # one-off events (public IP changes)
    ok: bool = False


def host_name(h: dict) -> str:
    rs = h.get("reportedState") or {}
    return rs.get("name") or rs.get("hostname") or (h.get("userData") or {}).get("name") or h.get("id", "?")


def local(ts) -> str:
    if ts is None:
        return "?"
    if isinstance(ts, str):
        try:
            from datetime import datetime
            ts = datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return ts
    return time.strftime("%b %-d, %-I:%M %p", time.localtime(ts))


# ------------------------------------------------------------------ outside ping

def _public(ip: str | None) -> bool:
    try:
        a = ipaddress.ip_address(ip or "")
    except ValueError:
        return False
    cgnat = ipaddress.ip_network("100.64.0.0/10")
    return a.version == 4 and a.is_global and a not in cgnat and not str(a).startswith("192.0.0.")


def ping(ip: str) -> bool:
    mac = platform.system() == "Darwin"
    cmd = ["ping", "-c", "2", "-t", "4", ip] if mac else ["ping", "-c", "2", "-W", "2", ip]
    try:
        return subprocess.run(cmd, capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def ping_all(ips: set[str]) -> dict[str, bool]:
    ips = {ip for ip in ips if _public(ip)}
    if not ips:
        return {}
    with ThreadPoolExecutor(max_workers=16) as ex:
        return dict(zip(ips, ex.map(ping, ips)))


# ------------------------------------------------------------------ fast checks

def fast_checks(api: SiteManager, rules: Rules, store) -> FastResult:
    res = FastResult()
    hosts = api.get_all("/v1/hosts")
    sites = api.get_all("/v1/sites")
    groups = api.get_all("/v1/devices")
    res.hosts = hosts
    names = {h["id"]: host_name(h) for h in hosts}
    now = time.time()

    # where each console's site is on the internet (for the outside ping)
    site_ip: dict[str, str] = {}
    for s in sites:
        wans = (s.get("statistics") or {}).get("wans") or {}
        prim = _primary(wans, rules.primary_wan(names.get(s.get("hostId"), "")))
        ip = (wans.get(prim) or {}).get("externalIp") if prim else None
        if ip:
            site_ip[s.get("hostId")] = ip
    # public IP of each site's main line: alert when it changes (VPNs and allow-lists depend on it)
    for hid, ip in list(site_ip.items()):
        old = store.get_meta(f"public_ip:{hid}", None)
        if old and old != ip and not rules.suppressed("ip_change", names.get(hid, "")):
            con = names.get(hid, hid)
            res.events.append(Event(f"ip_change:{hid}:{int(now)}", "ip_change", con, "info",
                                    f"{con}: public IP changed",
                                    f"The main internet line's public address changed from {old} to {ip}. "
                                    "Update any VPN, DNS or allow-list that uses the old address.", now))
        if old != ip:
            store.set_meta(f"public_ip:{hid}", ip)
            store.set_meta(f"public_ip_changed:{hid}", {"at": now, "old": old, "new": ip} if old else None)
    for h in hosts:
        site_ip.setdefault(h["id"], h.get("ipAddress"))
    pings = ping_all({ip for ip in site_ip.values() if ip})
    for ip, ok in pings.items():
        store.save_ping(ip, ok, now)

    # 1. consoles
    def is_up(h):
        return not h.get("isBlocked") and (h.get("reportedState") or {}).get("state") == "connected"

    # consoles that share a public address and a client name are at the same site (e.g. a UDR and the UNVR behind it)
    # (a console that isn't in production, e.g. a spare on the shelf, says nothing about its site: leave it out)
    staged = store.get_meta("stages", {}) or {}
    by_site: dict[str, list] = {}
    for h in hosts:
        if h["id"] in staged:
            continue
        sk = site_key(h.get("ipAddress"), names[h["id"]])
        if sk:
            by_site.setdefault(sk, []).append(h)
    offline: dict[str, Condition] = {}
    for h in hosts:
        name = names[h["id"]]
        if is_up(h):
            continue
        ip = site_ip.get(h["id"])
        st = store.ping_state(ip) if ip else None
        since = f"Not connected to the UniFi cloud since {local(h.get('lastConnectionStateChange'))}."
        mates = [m for m in by_site.get(site_key(h.get("ipAddress"), name) or "", []) if m["id"] != h["id"]]
        mates_up = [names[m["id"]] for m in mates if is_up(m)]
        if mates and mates_up:
            title = f"{name}: console offline (rest of the site is online)"
            detail = (since + f" {', '.join(mates_up)} at the same site is still connected, so the site's internet "
                      "is working and this console itself has a problem: it may be frozen, restarting or unplugged.")
        elif mates:
            # one alert for the whole site, filed under its first console
            first = sorted([h] + mates, key=lambda x: names[x["id"]])[0]
            offline[h["id"]] = None  # still counts as offline (its devices are skipped)
            if first["id"] != h["id"]:
                continue
            title = f"{name}: SITE DOWN"
            detail = (since + f" Every console at this site is offline ({', '.join([name] + [names[m['id']] for m in mates])}): "
                      "the router is down or frozen, the internet line is out, or there's no power.")
        elif ip in pings and st and st["ever_answered"]:
            if pings[ip]:
                title = f"{name}: console offline (site internet still answers)"
                detail = (since + " The site's internet connection answers from outside, so the console itself "
                          "(or its link to the cloud) is the problem: it may be frozen or restarting.")
            else:
                title = f"{name}: SITE DOWN"
                detail = (since + " The site's internet doesn't answer from outside either: the router is down "
                          "or frozen, the internet line is out, or there's no power.")
        else:
            title = f"{name}: console offline"
            detail = since + " (No outside check is available for this site.)"
        offline[h["id"]] = Condition(f"console_offline:{h['id']}", "console_offline", "fast", name, "critical",
                                     title, detail)

    # a UniFi cloud problem looks like many consoles dropping at once while their sites still answer
    share = rules.cloud_outage_share()
    if hosts and len(offline) >= max(3, share * len(hosts)) and \
            sum(1 for hid in offline if pings.get(site_ip.get(hid) or "", False)) >= len(offline) / 2:
        res.conditions.append(Condition(
            "cloud_outage", "cloud_outage", "fast", "UniFi cloud", "warning",
            f"UniFi cloud problem: {len(offline)} of {len(hosts)} consoles disconnected",
            "Many consoles dropped at once while their sites still answer from outside, so this is most likely "
            "a Ubiquiti cloud problem, not the sites. Individual console alerts are held back."))
    else:
        res.conditions.extend(c for c in offline.values() if c)

    # 2. devices (skipped for consoles that are offline: their console alert covers them)
    for g in groups:
        hid = g.get("hostId")
        if hid in offline:
            continue
        console = names.get(hid) or g.get("hostName") or "?"
        for d in g.get("devices") or []:
            res.device_count += 1
            if d.get("isConsole") or d.get("status") == "online":
                continue
            dname = d.get("name") or d.get("model") or d.get("mac") or "device"
            if rules.suppressed("device_offline", console, dname):
                continue
            res.conditions.append(Condition(
                f"device_offline:{hid}:{d.get('mac') or d.get('id')}", "device_offline", "fast", console,
                "warning", f"{console}: {dname} offline",
                f"{d.get('model') or 'Device'} \"{dname}\" reports {d.get('status') or 'offline'}.", dname))

    # 3. apps on each connected console
    for h in hosts:
        if h["id"] in offline:
            continue
        name = names[h["id"]]
        for c in (h.get("reportedState") or {}).get("controllers") or []:
            app = c.get("name")
            if app not in APPS or c.get("installState") != "installed" or not c.get("isConfigured"):
                continue
            if c.get("state") == "active" and c.get("status") == "ok":
                continue
            if rules.suppressed("app_down", name, app):
                continue
            res.conditions.append(Condition(
                f"app_down:{h['id']}:{app}", "app_down", "fast", name, APPS[app],
                f"{name}: {APP_LABEL[app]} app not running",
                f"The {APP_LABEL[app]} app reports state \"{c.get('state')}\" / \"{c.get('status')}\"."
                + (" Cameras may not be recording." if app == "protect" else "")))

    # 4. main internet line: the port going down, OR the provider failing upstream while the port stays up
    #    (Site Manager's per-line uptime for the current interval, and its 5-minute downtime buckets)
    for s in sites:
        hid = s.get("hostId")
        if hid in offline:
            continue
        console = names.get(hid, "?")
        wans = (s.get("statistics") or {}).get("wans") or {}
        prim = _primary(wans, rules.primary_wan(console))
        if not prim:
            continue
        pw = wans.get(prim) or {}
        port_down = pw.get("portUp") is False
        recent = [i for i in pw.get("wanIssues") or [] if (i.get("index") or 0) * 300 >= now - 900]
        down_buckets = [i for i in recent if i.get("wanDowntime")]
        no_uptime = pw.get("wanUptime") is not None and pw.get("wanUptime") < 50
        if not (port_down or down_buckets or no_uptime):
            continue
        if rules.suppressed("primary_wan_down", console):
            continue
        isp = ((pw.get("ispInfo") or {}).get("name")) or prim
        backups = [((w.get("ispInfo") or {}).get("name") or n) for n, w in wans.items()
                   if n != prim and w.get("portUp") and w.get("ispInfo") and (w.get("wanUptime") or 0) >= 50]
        if not port_down and not down_buckets and not backups:
            # Only the uptime figure is low (it lags, e.g. reads 0% for a while after the router restarts its
            # internet service). With no backup line, the console reaching the UniFi cloud proves this line works.
            continue
        if port_down:
            why = f"{prim} ({isp}) reports its port down (cable, modem or router port)."
        else:
            lat = max([i.get("latencyMaxMs") or 0 for i in recent] or [0])
            when = ", ".join(local(i["index"] * 300).split(", ")[-1] for i in down_buckets) or "now"
            why = (f"{isp} is dropping: UniFi reports internet downtime on {prim} ({when})"
                   + (f", with response times up to {lat} ms" if lat > 200 else "") + ". The router is up; "
                   "the problem is the provider's line or modem.")
        res.conditions.append(Condition(
            f"primary_wan_down:{s.get('siteId')}", "primary_wan_down", "fast", console, "critical",
            f"{console}: main internet ({isp}) down" + (f", running on backup ({backups[0]})" if backups else ""),
            why + (" The site is still online through its backup line." if backups else
                   " There's no working backup line, so the site is offline while it lasts.")))
    _diagnose(res.conditions, sites, offline, names, rules, now)
    res.summary = _summary(hosts, sites, groups, names, rules)
    res.sites = sites
    res.ok = True
    return res


APP_NAMES = {"network": "Network", "protect": "Protect", "access": "Access", "talk": "Talk", "drive": "Drive",
             "connect": "Connect", "innerspace": "InnerSpace"}


def _ver(v) -> str:
    """'v3.28.5+798' -> '3.28.5'; '3.3.0.359' stays."""
    v = str(v or "").strip().lstrip("vV")
    return v.split("+", 1)[0]


def _updates(h: dict, dl: list) -> list:
    """Waiting updates on one console: UniFi OS, apps and device firmware. `install` marks the ones the monitor
    can install (Network-managed devices on owned, connected consoles); the rest are installed from the console."""
    rs = h.get("reportedState") or {}
    owned, connected = bool(h.get("owner")), rs.get("state") == "connected"
    out = []
    latest = (rs.get("firmwareUpdate") or {}).get("latestAvailableVersion")
    if latest and _ver(latest) != _ver(rs.get("version")):
        out.append({"kind": "os", "name": "UniFi OS", "from": _ver(rs.get("version")), "to": _ver(latest),
                    "install": False, "how": "Install from the console's UniFi OS settings (or auto-update)."})
    for c in rs.get("controllers") or []:
        if c.get("installState") == "installed" and c.get("updateAvailable"):
            nm = APP_NAMES.get(c.get("name"), str(c.get("name")).title())
            why = c.get("updateBlockedReason")
            out.append({"kind": "app", "name": f"{nm} app", "from": _ver(c.get("version")), "to": _ver(c.get("updateAvailable")),
                        "install": False, "blocked": why,
                        "how": (f"Blocked ({str(why).replace('_', ' ')}): an old device must be removed first." if why
                                else "Install from the console's UniFi OS settings (or auto-update).")})
    for d in dl:
        if d.get("isConsole") or (d.get("firmwareStatus") or "upToDate") == "upToDate":
            continue
        line = d.get("productLine") or ""
        can = owned and connected and line == "network" and d.get("status") == "online"
        how = ("" if can else "Not an owned console: install from the console." if not owned
               else "Device is offline." if d.get("status") != "online"
               else f"{line.title() or 'This'} devices are updated from the console (the API key can't reach {line.title() or 'it'}).")
        out.append({"kind": "device", "name": d.get("name") or d.get("model") or "device", "model": d.get("model"),
                    "line": line, "mac": (d.get("mac") or "").lower(), "from": _ver(d.get("version")),
                    "to": _ver(d.get("updateAvailable")) or None, "install": can, "how": how})
    return out


def console_firmware(devices: list) -> dict:
    """From an owned console's own device list: which devices it offers an update for, and to which version.
    A building bridge pair is one device on the console; its far-end half is listed as the pair's peer."""
    out = {}
    for d in devices:
        mac = (d.get("mac") or "").replace(":", "").lower()
        out[mac] = {"upgradable": bool(d.get("upgradable")), "to": d.get("upgrade_to_firmware"), "name": d.get("name"),
                    "version": d.get("version")}
        peer = (d.get("peer_ubb") or {}).get("mac")
        if peer:
            out.setdefault(peer.replace(":", "").lower(), {"peer_of": d.get("name") or d.get("model"),
                                                           "to": d.get("upgrade_to_firmware") if d.get("upgradable") else None})
    return out


def refine_updates(summary: list, fw_by_host: dict) -> None:
    """Use what each owned console itself says: the real target version, and Install only where it offers one."""
    for c in summary:
        fw = fw_by_host.get(c.get("id"))
        if not fw:
            continue
        for u in c.get("updates") or []:
            if u.get("kind") != "device" or not u.get("install"):
                continue
            info = fw.get(u.get("mac"))
            if info and info.get("peer_of"):
                u.update(install=False, how=f"Updated together with its paired bridge {info['peer_of']}.")
                u["to"] = _ver(info.get("to")) or u.get("to")
            elif info and info.get("upgradable"):
                u["to"] = _ver(info.get("to")) or u.get("to")
                u["from"] = _ver(info.get("version")) or u.get("from")
            elif info is not None:
                u.update(install=False, how="The console doesn't offer an update for it right now.")


# Ubiquiti's "Legacy" products (help.ui.com "Vintage and Legacy Products": no more updates), by Site Manager
# shortname. Used for consoles the key doesn't own; on owned consoles the console's own model_in_eol flag is used.
LEGACY_MODELS = {"UGW3": "USG", "UGW4": "USG-Pro", "UGWXG": "USG-XG-8", "UCK": "Cloud Key (1st gen)",
                 "BZ2": "UAP", "BZ2LR": "UAP-LR", "U7O": "UAP-Outdoor", "U7P": "UAP-Pro", "U7E": "UAP-AC",
                 "U7Ev2": "UAP-AC", "U7O5": "UAP-Outdoor-5", "U7IW": "UAP-IW"}


def _summary(hosts, sites, groups, names, rules) -> list:
    """Per-console snapshot for the status page (no addresses or other site details beyond names)."""
    devs = {g.get("hostId"): g.get("devices") or [] for g in groups}
    wan_by_host: dict = {}
    for s in sites:
        hid = s.get("hostId")
        wans = (s.get("statistics") or {}).get("wans") or {}
        prim = _primary(wans, rules.primary_wan(names.get(hid, "")))
        if not prim:
            continue
        pw = wans.get(prim) or {}
        backups = [((w.get("ispInfo") or {}).get("name") or n) for n, w in wans.items()
                   if n != prim and w.get("portUp") and w.get("ispInfo")]
        wan_by_host[hid] = {"isp": (pw.get("ispInfo") or {}).get("name") or prim, "line": prim, "ip": pw.get("externalIp"),
                            "up": pw.get("portUp") is not False, "backup": backups[0] if backups else None}
    out = []
    for h in hosts:
        rs = h.get("reportedState") or {}
        hid, name = h["id"], names[h["id"]]
        dl = devs.get(hid) or []
        model = next((d.get("model") for d in dl if d.get("isConsole")), None) or (rs.get("hardware") or {}).get("shortname")
        # suppressed devices that are offline (removed gear Site Manager still lists, dev kit, ...) are left out of
        # the counts and lists entirely; they reappear if they come back online
        dl = [d for d in dl if d.get("isConsole") or d.get("status") == "online"
              or not rules.suppressed("device_offline", name, d.get("name") or d.get("model") or "")]
        offline = []
        for d in dl:
            if d.get("status") != "online" and not d.get("isConsole"):
                dname = d.get("name") or d.get("model") or "device"
                offline.append({"name": dname, "model": d.get("model"),
                                "key": f"device_offline:{hid}:{d.get('mac') or d.get('id')}",
                                "expected": bool(rules.suppressed("device_offline", name, dname))})
        apps = {c.get("name"): ("ok" if c.get("state") == "active" and c.get("status") == "ok" else c.get("state") or "?")
                for c in rs.get("controllers") or []
                if c.get("name") in APPS and c.get("installState") == "installed" and c.get("isConfigured")}
        out.append({"id": hid, "name": name, "model": model, "owner": bool(h.get("owner")),
                    "connected": not h.get("isBlocked") and rs.get("state") == "connected",
                    "since": h.get("lastConnectionStateChange"), "group": site_key(h.get("ipAddress"), name) or hid,
                    "devices": sum(1 for d in dl if not d.get("isConsole")),
                    "devices_online": sum(1 for d in dl if not d.get("isConsole") and d.get("status") == "online"),
                    "offline": offline, "apps": apps, "wan": wan_by_host.get(hid), "updates": _updates(h, dl),
                    "devices_list": sorted([{"name": d.get("name") or d.get("model") or "device", "model": d.get("model"),
                                             "online": d.get("status") == "online", "line": d.get("productLine"),
                                             "version": d.get("version"),
                                             "legacy": LEGACY_MODELS.get(d.get("shortname") or ""),
                                             "key": None if d.get("status") == "online"
                                             else f"device_offline:{hid}:{d.get('mac') or d.get('id')}",
                                             "expected": d.get("status") != "online" and bool(rules.suppressed(
                                                 "device_offline", name, d.get("name") or d.get("model") or ""))}
                                            for d in dl if not d.get("isConsole")],
                                           key=lambda x: (x["online"], x["name"].casefold())),
                    "version": rs.get("version"),
                    "backup": (h.get("latestBackupTime") or None) if h.get("owner") else None})
    return out


def _diagnose(conds: list, sites: list, offline: dict, names: dict, rules: Rules, now: float) -> None:
    """Add a read-only "Likely cause" paragraph to each problem: when an internet outage really started,
    recent drops and slowdowns, whether other sites on the same provider are down too, and whether devices
    at a site failed together."""
    # each site's main provider, and which sites are currently without internet
    isp_of, line_of = {}, {}
    for st in sites:
        hid = st.get("hostId")
        wans = (st.get("statistics") or {}).get("wans") or {}
        prim = _primary(wans, rules.primary_wan(names.get(hid, "")))
        if prim:
            isp_of[hid] = ((wans[prim].get("ispInfo") or {}).get("name")) or None
            line_of[hid] = wans[prim]
    down_hosts = set(offline) | {hid for hid in isp_of for c in conds
                                 if c.check == "primary_wan_down" and c.console == names.get(hid)}

    def peers(hid) -> str:
        isp = isp_of.get(hid)
        if not isp:
            return ""
        same = [h for h, i in isp_of.items() if i == isp and h != hid]
        if not same:
            return f" This is the only site on {isp}, so there's no comparison."
        others_down = [h for h in same if h in down_hosts]
        if len(others_down) >= max(2, len(same) / 2):
            return (f" {len(others_down)} of the {len(same)} other {isp} sites are down too, so this looks like a "
                    f"{isp} area outage: nothing on site will fix it; check {isp}'s outage status.")
        if others_down:
            return f" {len(others_down)} of the {len(same)} other {isp} sites is also down."
        return f" The other {len(same)} {isp} sites are fine, so the problem is this site's own line, modem or router."

    by_console = {v: k for k, v in names.items()}
    dev_down: dict = {}
    for c in conds:
        if c.check == "device_offline":
            dev_down.setdefault(c.console, []).append(c.device)
    for c in conds:
        hid = by_console.get(c.console)
        if c.check == "primary_wan_down" and hid:
            w = line_of.get(hid) or {}
            iss = w.get("wanIssues") or []
            hour = [i for i in iss if (i.get("index") or 0) * 300 >= now - 3600]
            day_drops = sum(1 for i in iss if i.get("wanDowntime"))
            downs = sorted(i["index"] for i in iss if i.get("wanDowntime") and i["index"] * 300 >= now - 900)
            slow = [i for i in hour if i.get("highLatency")]
            peak = max([i.get("latencyMaxMs") or 0 for i in hour] or [0])
            parts = []
            if downs:
                parts.append(f"First marked down around {local(downs[0] * 300)}.")
            if day_drops > len(downs):
                parts.append(f"The line has been marked down in {day_drops} five-minute periods in the last 24 hours, so it's been dropping repeatedly.")
            if len(slow) >= 3:
                parts.append(f"Response times were high in {len(slow)} of the last 12 five-minute periods (peak {peak} ms), "
                             "a typical sign of a line or modem problem building up.")
            c.detail += "\nLikely cause:" + (" " + " ".join(parts) if parts else "") + peers(hid)
        elif c.check == "console_offline" and "SITE DOWN" in c.title and hid:
            c.detail += "\nLikely cause:" + (peers(hid) or " no provider information for this site.")
        elif c.check == "device_offline":
            others = [d for d in dev_down.get(c.console, []) if d != c.device]
            if others:
                c.detail += (f"\nLikely cause: {len(others)} other device{'s' if len(others) > 1 else ''} at this site "
                             f"went offline at the same time ({', '.join(others[:4])}), which usually means a shared power "
                             "source, switch or wireless bridge, not the device itself.")


def _primary(wans: dict, override: str | None) -> str | None:
    if override and override in wans:
        return override
    for n, w in wans.items():
        if w.get("failoverPriority") == 1:
            return n
    return next(iter(wans)) if len(wans) == 1 else None


# ------------------------------------------------------------------ deep checks (owned consoles)

def deep_checks(api: SiteManager, rules: Rules, store, hosts: list, interval_s: int, on_devices=None,
                health: dict | None = None):
    """Returns (conditions, events, families_ok). Fills health[host id] = {"ups": [...], "drives": [...]}
    for the status page's backups-and-health view."""
    conds, events, ok = [], [], set()
    now = time.time()
    for h in hosts:
        rs = h.get("reportedState") or {}
        if not h.get("owner") or rs.get("state") != "connected":
            continue
        hid, name = h["id"], host_name(h)
        fam = f"deep:{hid}"
        running = {c.get("name") for c in rs.get("controllers") or []
                   if c.get("state") == "active" and c.get("status") == "ok"}
        good = True
        if "network" in running:
            data, err = api.connector_get(hid, "network/api/s/default/stat/device")
            if err or not isinstance(data, dict):
                good = False
                log.debug("%s stat/device: %s", name, err)
            else:
                for d in data.get("data") or []:
                    conds.extend(_gateway_ups(d, hid, name, fam, rules))
                if health is not None:
                    dd = data.get("data") or []
                    hh = health.setdefault(hid, {})
                    hh["ups"] = [_ups_info(d) for d in dd if isinstance(d.get("vbms_table"), dict)]
                    hh["eol"] = [{"name": d.get("name") or d.get("model"), "model": d.get("model"),
                                  "mac": str(d.get("mac") or "").replace(":", "").lower()}
                                 for d in dd if d.get("model_in_eol")]
                    hh["aps"] = [_ap_info(d) for d in dd if d.get("type") == "uap" or d.get("radio_table_stats")]
                if on_devices:
                    try:
                        on_devices(hid, data.get("data") or [])
                    except Exception:  # noqa: BLE001 - port memory must never break checks
                        log.exception("remembering ports failed for %s", name)
        if "protect" in running:
            nvr, err = api.connector_get(hid, "protect/api/nvr")
            if err or not isinstance(nvr, dict):
                good = False
            else:
                conds.extend(_protect(nvr, hid, name, fam, rules))
                if health is not None:
                    hh = health.setdefault(hid, {})
                    hh["drives"] = _drive_info(nvr)
                    st = ((nvr.get("systemInfo") or {}).get("storage") or {})
                    hh["recording"] = {"retention_days": nvr.get("estimatedHqRetentionDays"),
                                       "used_pct": round(100 * st["used"] / st["size"], 1)
                                       if st.get("size") and st.get("used") is not None else None}
            last = store.get_meta(f"protect_events:{hid}", None) or int((now - interval_s - 60) * 1000)
            end = int(now * 1000)
            ev, err = api.connector_get(hid, f"protect/api/events?start={last}&end={end}&types=offline&limit=50")
            if isinstance(ev, list):
                for e in ev:
                    reason = (e.get("metadata") or {}).get("reason") or "unknown reason"
                    if rules.suppressed("protect_crash", name):
                        continue
                    events.append(Event(f"protect_crash:{hid}:{e.get('id')}", "protect_crash", name, "warning",
                                        f"{name}: Protect restarted unexpectedly",
                                        f"Protect went offline at {local((e.get('start') or end) / 1000)} "
                                        f"({reason}) and restarted. Cameras weren't recording while it was down.",
                                        (e.get("start") or end) / 1000))
                store.set_meta(f"protect_events:{hid}", end)
        if good:
            ok.add(fam)
    return conds, events, ok


def _gateway_ups(d: dict, hid: str, name: str, fam: str, rules: Rules) -> list:
    out = []
    dname = d.get("name") or d.get("model") or "device"
    if d.get("type") in ("udm", "ugw", "uxg"):
        try:
            mem = float((d.get("system-stats") or {}).get("mem") or 0)
        except (TypeError, ValueError):
            mem = 0
        limit = rules.gateway_memory_pct(name)
        if mem > limit and not rules.suppressed("gateway_memory", name, dname):
            out.append(Condition(f"gateway_memory:{hid}", "gateway_memory", fam, name, "warning",
                                 f"{name}: gateway memory at {mem:.0f}%",
                                 f"{dname} is using {mem:.0f}% of its memory (alert above {limit:.0f}%). "
                                 f"A router that runs out of memory can slow down or freeze.", dname))
    v = d.get("vbms_table")
    if isinstance(v, dict):
        bp = v.get("battpool") or {}
        pct, mins = bp.get("batteryLevel"), int((bp.get("timeToRemain") or 0) / 60)
        if v.get("is_battery_mode") and not rules.suppressed("ups_on_battery", name, dname):
            out.append(Condition(f"ups_on_battery:{hid}:{d.get('mac')}", "ups_on_battery", fam, name, "critical",
                                 f"{name}: UPS on battery (power out?)",
                                 f"{dname} is running on battery: {pct}% left, about {mins} min.", dname))
        elif isinstance(pct, (int, float)) and pct < 50 and not bp.get("ischarging") and \
                not rules.suppressed("ups_battery_low", name, dname):
            out.append(Condition(f"ups_battery_low:{hid}:{d.get('mac')}", "ups_battery_low", fam, name, "warning",
                                 f"{name}: UPS battery low ({pct}%)",
                                 f"{dname} battery is at {pct}% and not charging.", dname))
    return out


def _ups_info(d: dict) -> dict:
    v = d.get("vbms_table") or {}
    bp = v.get("battpool") or {}
    return {"name": d.get("name") or d.get("model") or "UPS", "pct": bp.get("batteryLevel"),
            "minutes": int((bp.get("timeToRemain") or 0) / 60) or None, "on_battery": bool(v.get("is_battery_mode")),
            "charging": bool(bp.get("ischarging"))}


def _ap_info(d: dict) -> dict:
    radios = []
    for r in d.get("radio_table_stats") or []:
        radios.append({"band": {"ng": "2.4 GHz", "na": "5 GHz", "6e": "6 GHz"}.get(r.get("radio"), r.get("radio")),
                       "channel": r.get("channel"), "use": r.get("cu_total"), "clients": r.get("num_sta")})
    return {"name": d.get("name") or d.get("model") or "AP", "clients": d.get("num_sta") or 0,
            "satisfaction": d.get("satisfaction") if (d.get("satisfaction") or -1) >= 0 else None,
            "online": d.get("state") == 1, "radios": radios}


def _drive_info(nvr: dict) -> list:
    us = (nvr.get("systemInfo") or {}).get("ustorage") or {}
    out = []
    for dk in us.get("disks") or []:
        if dk.get("state") == "nodisk":
            continue
        out.append({"slot": dk.get("slot"), "model": dk.get("model"), "healthy": dk.get("healthy"),
                    "state": dk.get("state"), "hours": dk.get("poweronhrs"), "bad": dk.get("bad_sector") or 0,
                    "temp": dk.get("temperature")})
    return out


def _protect(nvr: dict, hid: str, name: str, fam: str, rules: Rules) -> list:
    out = []
    if nvr.get("isRecordingDisabled") and not rules.suppressed("recording_disabled", name):
        out.append(Condition(f"recording_disabled:{hid}", "recording_disabled", fam, name, "critical",
                             f"{name}: camera recording is disabled",
                             "Protect reports recording disabled on this recorder."))
    us = (nvr.get("systemInfo") or {}).get("ustorage") or {}
    for dk in us.get("disks") or []:
        if dk.get("state") == "nodisk":
            continue
        bad = (dk.get("healthy") not in (None, "good")) or (dk.get("bad_sector") or 0) > 0 \
            or dk.get("state") not in (None, "normal")
        label = f"Drive {dk.get('slot')}"
        if bad and not rules.suppressed("drive_unhealthy", name, label):
            out.append(Condition(f"drive_unhealthy:{hid}:{dk.get('slot')}", "drive_unhealthy", fam, name, "critical",
                                 f"{name}: recording drive {dk.get('slot')} needs attention",
                                 f"{label} ({dk.get('model')}): health {dk.get('healthy')}, state {dk.get('state')}, "
                                 f"{dk.get('bad_sector') or 0} bad sectors.", label))
    return out


def safe(fn, *a):
    try:
        return fn(*a), None
    except ApiError as e:
        return None, e
