# Changelog (Dev)

## 0.12.2-dev.1 (2026-12-21)
- Texts match the wording submitted for toll-free verification ("<Business> alert: ... Reply STOP to opt out."; new
  option sms_business_name) and are sent only for network outages (console or site offline, main internet down) and
  their recovery. Everything else goes to the other channels.
- One test text when texting is first set up or its numbers change, instead of one at every restart.
- Fixed: problem and "resolved" alerts were sent but missing from the alert history (database locked), and each one
  held up the check for 10 seconds.

## 0.12.0-dev.2 (2026-12-19)
- No more false "main internet down" alerts when only Site Manager's uptime figure is low (it can read 0%
  for a while after the router restarts its internet service, e.g. when threat protection is turned on) while the
  port is up, no downtime is reported and the console is online with no backup line.

## 0.12.0-dev.1 (2026-12-19)
- Equipment lifecycle, alert history, Wi-Fi per site, camera disconnects, security, speed-test chart,
  sign-ins & changes, external heartbeat checks, per-site Home Assistant sensors, public IP change alerts.

## 0.11.0-dev.1 (2026-12-16)
- First Dev build: everything from 0.10.3, plus the features being tested (see DOCS).
