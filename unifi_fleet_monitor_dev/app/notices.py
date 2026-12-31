"""Notices: things worth knowing that aren't outages (backups, UPS batteries, drive age, end-of-life equipment, blocked
updates), and the decisions made about them.

Acknowledging a notice takes it off the lists and counts and files it with a note ("client is staying on this until the
2027 budget"). It comes back on its review date, if one was set. A decision whose notice is really gone for a day (new
drive, equipment replaced) moves to the history by itself. Nothing is ever dropped silently: undone and cleared
decisions stay in the history.

Only warnings can be acknowledged. Something failing now (an unhealthy drive, a UPS on battery) has its own key, so
accepting an old drive never hides that same drive failing.
"""
from __future__ import annotations

import calendar
import threading
import time
from datetime import datetime

BACKUP_STALE_S = 14 * 86400
DRIVE_OLD_H = 40000
CLEARED_AFTER_S = 86400      # gone this long before a decision counts as finished
REVIEW_MONTHS = (0, 3, 6, 12)
KEEP = -1                    # editing a note: leave the review date as it is
HISTORY_MAX = 1000
LOCK = threading.Lock()      # the page and the check loop both write


def _ts(v) -> float | None:
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)):
        return v / 1000 if v > 1e12 else float(v)
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def items(g: dict, health: dict, now: float) -> list[dict]:
    """Every notice at a site. group: "health" or "life"; lvl: "warn" (can be acknowledged) or "bad"."""
    out, seen = [], set()

    def add(c, key, group, text, lvl="warn", **kw):
        out.append({"key": key, "group": group, "lvl": lvl, "t": text, "console": c["name"], "host_id": c["id"],
                    "site": g["site"], "staged": bool(c.get("stage")), **kw})

    for c in g["consoles"]:
        hid, h = c["id"], health.get(c["id"]) or {}
        if c.get("owner") and c.get("connected"):
            b = _ts(c.get("backup"))
            if b is None:
                add(c, f"backup:{hid}", "health", "No cloud backup on record")
            elif now - b > BACKUP_STALE_S:
                add(c, f"backup:{hid}", "health", f"Cloud backup {int((now - b) // 86400)} days old")
        for u in h.get("ups") or []:
            pct, mins = u.get("pct"), u.get("minutes")
            if u.get("on_battery"):
                add(c, f"ups_on:{hid}:{u['name']}", "health", f"{u['name']} on battery ({pct if pct is not None else '?'}%)", "bad")
            elif pct is not None and pct < 50 and not u.get("charging"):
                add(c, f"ups:{hid}:{u['name']}", "health", f"{u['name']} battery {pct}%")
            elif mins is not None and mins < 10:
                add(c, f"ups_time:{hid}:{u['name']}", "health", f"{u['name']}: only {mins} min runtime")
        for d in h.get("drives") or []:
            hrs, bad = d.get("hours") or 0, d.get("bad") or 0
            if (d.get("healthy") and d["healthy"] != "good") or bad > 0 or (d.get("state") and d["state"] != "normal"):
                why = d["healthy"] if d.get("healthy") and d["healthy"] != "good" else d.get("state") or "?"
                add(c, f"drive_bad:{hid}:{d.get('slot')}", "health",
                    f"Drive {d.get('slot')}: {why}" + (f", {bad} bad sectors" if bad else ""), "bad")
            # the model is part of the key: a different drive in the same slot is a new decision
            if hrs > DRIVE_OLD_H:
                add(c, f"drive_age:{hid}:{d.get('slot')}:{d.get('model')}", "health",
                    f"Drive {d.get('slot')} is {hrs / 8760:.1f} years old", model=d.get("model"))
    for c in g["consoles"]:
        hid = c["id"]
        eol = [(d, "End of life (Ubiquiti)") for d in (health.get(hid) or {}).get("eol") or []]
        eol += [(d, f"Legacy: no more updates ({d['legacy']})") for d in c.get("devices_list") or [] if d.get("legacy")]
        for d, why in eol:
            if d.get("name") not in seen:
                seen.add(d.get("name"))
                add(c, f"eol:{hid}:{d.get('name')}", "life", why, name=d.get("name"), model=d.get("model"))
        for u in c.get("updates") or []:
            if u.get("blocked"):   # not tied to a version: the next release is blocked for the same reason
                add(c, f"blocked:{hid}:{u.get('name')}", "life",
                    f"Update to {u.get('to') or 'newer version'} blocked by an old device", name=u.get("name"))
    return out


def label(n: dict) -> str:
    return f"{n['name']}: {n['t']}" if n.get("name") else n["t"]


def due(a: dict, now: float) -> bool:
    return bool(a.get("review") and a["review"] <= now)


def _months(now: float, n: int) -> float:
    d = datetime.fromtimestamp(now)
    y, m = divmod(d.month - 1 + n, 12)
    return d.replace(year=d.year + y, month=m + 1, day=min(d.day, calendar.monthrange(d.year + y, m + 1)[1])).timestamp()


def acknowledge(store, n: dict, note: str, months: int, now: float) -> dict:
    """File a decision, or change the note / review date of one that's already filed."""
    with LOCK:
        acks = store.get_meta("notice_acks", {}) or {}
        old = acks.get(n["key"]) or {}
        a = {"key": n["key"], "group": n["group"], "site": n["site"], "console": n["console"], "host_id": n["host_id"],
             "what": label(n), "model": n.get("model"), "note": str(note or "").strip()[:2000],
             "at": old.get("at") or now, "changed": now, "review": old.get("review") if months == KEEP else _months(now, months) if months else None}
        if old and old.get("note") and old["note"] != a["note"]:   # what was decided before stays readable
            a["earlier"] = ((old.get("earlier") or []) + [{"note": old["note"], "at": old.get("changed") or old["at"]}])[-20:]
        elif old.get("earlier"):
            a["earlier"] = old["earlier"]
        acks[n["key"]] = a
        store.set_meta("notice_acks", acks)
        return a


def _end(store, acks: dict, keys: list, why: str, now: float) -> None:
    hist = store.get_meta("notice_history", []) or []
    for k in keys:
        a = acks.pop(k)
        a.pop("gone", None)
        hist.append({**a, "ended": now, "ended_why": why})
    store.set_meta("notice_history", hist[-HISTORY_MAX:])
    store.set_meta("notice_acks", acks)


def undo(store, key: str, now: float) -> bool:
    with LOCK:
        acks = store.get_meta("notice_acks", {}) or {}
        if key not in acks:
            return False
        _end(store, acks, [key], "undone", now)
        return True


def _readable(a: dict, c: dict | None, health: dict) -> bool:
    """Can this notice be judged right now? If its console is offline or hasn't been read, its absence means nothing."""
    if not c or not c.get("connected"):
        return False
    kind, h = a["key"].split(":", 1)[0], health.get(c["id"]) or {}
    if kind == "drive_age":
        return bool(h.get("drives"))
    if kind in ("ups", "ups_time"):
        return "ups" in h
    if kind == "eol":
        return bool(c.get("devices_list")) and (not c.get("owner") or "eol" in h)
    return True


def sweep(store, groups: list[dict], health: dict, now: float) -> list[str]:
    """Move decisions whose notice has been gone for a day to the history. Returns what was moved."""
    with LOCK:
        acks = store.get_meta("notice_acks", {}) or {}
        if not acks:
            return []
        cons = {c["id"]: c for g in groups for c in g["consoles"]}
        here = {n["key"] for g in groups for n in items(g, health, now)}
        changed, done = False, []
        for k, a in acks.items():
            if k in here or not _readable(a, cons.get(a.get("host_id")), health):
                changed |= a.pop("gone", None) is not None
            elif not a.get("gone"):
                a["gone"], changed = now, True
            elif now - a["gone"] >= CLEARED_AFTER_S:
                done.append(k)
        names = [acks[k]["what"] for k in done]
        if done:
            _end(store, acks, done, "cleared", now)
        elif changed:
            store.set_meta("notice_acks", acks)
        return names
