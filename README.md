# Butcher IT add-ons

Home Assistant add-on repository.

- **UniFi Fleet Monitor** (`unifi_fleet_monitor/`): always-on, read-only monitor for Butcher IT's UniFi
  client sites with push, Teams, email and text alerts. See `unifi_fleet_monitor/DOCS.md`.
- **UniFi Fleet Monitor (Dev)** (`unifi_fleet_monitor_dev/`): a test copy for new features. Always a dry run,
  no alerts, its own status page ("UniFi Fleet Status Dev"). `tools/promote_dev.py` copies an approved build
  into the real add-on. See `unifi_fleet_monitor_dev/DOCS.md`.

## Install in Home Assistant

Settings → Add-ons (Apps) → store → ⋮ → add this repository:
`https://github.com/ryanametzgerBITS/unifi-fleet-monitor`, then install "UniFi Fleet Monitor".
Site-specific rules and all keys are entered in the add-on's Configuration tab and stay on the
Home Assistant box; nothing client-specific is in this repository.

## Test on a Mac

`python3 tools/run_local.py --simulate` runs the checks against the live API in dry-run mode (key from the
macOS Keychain, service `unifi-site-manager`) and prints what would be sent. Needs PyYAML
(`python3 -m venv .local/venv && .local/venv/bin/pip install PyYAML`).
