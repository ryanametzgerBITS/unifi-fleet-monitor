"""Alert rules: suppressions and per-site adjustments taken from the site notes (rules.yaml)."""
from __future__ import annotations

import logging

from pathlib import Path

import yaml

log = logging.getLogger("rules")

DEFAULT_CONFIRM = {"console_offline": 2, "device_offline": 3, "app_down": 5, "primary_wan_down": 2,
                   "gateway_memory": 3, "ups_on_battery": 1, "ups_battery_low": 2,
                   "recording_disabled": 2, "drive_unhealthy": 1}


class Rules:
    def __init__(self, data: dict | None):
        data = data or {}
        self.defaults = data.get("defaults") or {}
        self.suppress = data.get("suppress") or []
        self.sites = data.get("sites") or []

    @staticmethod
    def load(config_dir: Path, default_file: Path, opts: dict | None = None) -> "Rules":
        """Built-in defaults, then an optional rules.yaml in the add-on config folder, then the
        site rules from the add-on options (which keep client names on the Home Assistant box)."""
        data: dict = {}
        try:
            data = yaml.safe_load(default_file.read_text()) or {} if default_file.exists() else {}
        except Exception as e:  # noqa: BLE001
            log.error("Can't read built-in rules (%s)", e)
        path = config_dir / "rules.yaml"
        if path.exists():
            try:
                extra = yaml.safe_load(path.read_text()) or {}
                data.setdefault("defaults", {}).update(extra.get("defaults") or {})
                data["suppress"] = (data.get("suppress") or []) + (extra.get("suppress") or [])
                data["sites"] = (data.get("sites") or []) + (extra.get("sites") or [])
            except Exception as e:  # a broken rules file must not stop monitoring
                log.error("Can't read %s (%s); ignoring it", path, e)
        r = Rules(data)
        r.add_options(opts or {})
        return r

    def add_options(self, o: dict) -> None:
        def parts(line):
            return [p.strip() for p in str(line).split("|")]
        for line in o.get("suppress") or []:
            p = parts(line)
            if len(p) >= 2 and p[0] and p[1]:
                self.suppress.append({"console": p[0], "device": p[1],
                                      "checks": [c.strip() for c in p[2].split(",")] if len(p) > 2 and p[2] else None,
                                      "note": "suppressed in the add-on settings"})
            else:
                log.warning("Ignoring suppress entry %r (use 'Console name | Device name')", line)
        for key, field, conv in (("min_outage_minutes", "min_minutes", float), ("primary_wan", "primary_wan", str),
                                 ("gateway_memory_limits", "gateway_memory_pct", float)):
            for line in o.get(key) or []:
                p = parts(line)
                try:
                    val = conv(p[1])
                except (IndexError, ValueError):
                    log.warning("Ignoring %s entry %r (use 'Console name | value')", key, line)
                    continue
                if field == "min_minutes":
                    val = {"console_offline": val, "primary_wan_down": val}
                self.sites.append({"console": p[0], field: val})

    @staticmethod
    def _match(pattern, console: str) -> bool:
        return bool(pattern) and str(pattern).casefold() in (console or "").casefold()

    def suppressed(self, check: str, console: str, device: str | None = None) -> str | None:
        for r in self.suppress:
            if not self._match(r.get("console"), console):
                continue
            if r.get("device") and str(r["device"]).casefold() != (device or "").casefold():
                continue
            if r.get("checks") and check not in r["checks"]:
                continue
            return r.get("note") or "suppressed by rules.yaml"
        return None

    def site(self, console: str) -> dict:
        out: dict = {}
        for r in self.sites:
            if self._match(r.get("console"), console):
                out.update(r)
        return out

    def confirm(self, check: str) -> int:
        return int((self.defaults.get("confirm_polls") or {}).get(check, DEFAULT_CONFIRM.get(check, 2)))

    def min_minutes(self, check: str, console: str) -> float:
        return float((self.site(console).get("min_minutes") or {}).get(check, 0))

    def gateway_memory_pct(self, console: str) -> float:
        return float(self.site(console).get("gateway_memory_pct", self.defaults.get("gateway_memory_pct", 95)))

    def primary_wan(self, console: str) -> str | None:
        return self.site(console).get("primary_wan")

    def cloud_outage_share(self) -> float:
        return float(self.defaults.get("cloud_outage_share", 0.5))
