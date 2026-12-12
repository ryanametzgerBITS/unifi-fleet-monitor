#!/usr/bin/env python3
"""Run the monitor on this Mac against the real Site Manager API in dry-run mode (nothing is sent).

  python3 tools/run_local.py            # 3 fast polls + 1 deep poll, then print what would alert
  python3 tools/run_local.py --simulate # also simulate a console going down and coming back

The API key comes from the macOS Keychain (service "unifi-site-manager"), never from a file.
"""
import argparse
import logging
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ADDON = Path(__file__).resolve().parents[1] / "unifi_fleet_monitor"
sys.path.insert(0, str(ADDON / "app"))

from checks import Condition  # noqa: E402
from main import Monitor  # noqa: E402


def key() -> str:
    return subprocess.run(["security", "find-generic-password", "-s", "unifi-site-manager", "-w"],
                          capture_output=True, text=True, check=True).stdout.strip()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--simulate", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    tmp = Path(tempfile.mkdtemp(prefix="ufm-"))
    opts = {"poll_minutes": 2, "deep_poll_minutes": 5, "dry_run": True, "daily_digest_hour": 7,
            "critical_channels": ["push", "teams", "email", "sms"],
            "warning_channels": ["push", "teams", "email", "sms"]}
    # site rules (client names) stay out of the repo: put them in options.local.json (gitignored)
    local = Path(__file__).resolve().parents[1] / "options.local.json"
    if local.exists():
        import json
        opts.update({k: v for k, v in json.loads(local.read_text()).items() if k != "site_manager_api_key"})
    m = Monitor(opts, tmp / "data", tmp / "config", ADDON / "rules.default.yaml", key())
    t0 = time.time()
    for i in range(5):
        m.fast()
    m.deep()
    m.finish_baseline()
    print(f"\n{len(m.hosts)} consoles, {m.devices} devices, {time.time() - t0:.0f}s")
    print("\nOpen conditions:")
    for r in m.store.conditions():
        print(f"  [{r['severity']}] polls={r['polls']} alerted={r['alerted']} {r['title']}")
    pings = m.store.db.execute("SELECT * FROM pings").fetchall()
    print(f"\nOutside ping: {sum(1 for p in pings if p['ever_answered'])} of {len(pings)} site addresses answer")
    if args.simulate:
        print("\n--- simulating a console going offline then recovering ---")
        fake = Condition("console_offline:TEST", "console_offline", "fast", "Example site - UDR", "critical",
                         "Example site - UDR: SITE DOWN", "Simulated outage.")
        now = time.time()
        others = [Condition(r["key"], r["check_name"], r["family"], r["console"], r["severity"], r["title"],
                            r["detail"], r["device"]) for r in m.store.conditions() if r["family"] == "fast"]
        for k in range(3):
            m.process(others + [fake], {"fast"}, now + k * 120)
        for k in range(3, 6):
            m.process(others, {"fast"}, now + k * 120)
    print("\nWhat would have been sent:")
    for sev, head, body, ch in m.alerter.sent:
        print(f"  {head}  -> {','.join(ch)}\n     {body[:300]}")


if __name__ == "__main__":
    main()
