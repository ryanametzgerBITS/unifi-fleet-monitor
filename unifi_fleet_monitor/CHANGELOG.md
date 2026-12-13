# Changelog

## 0.1.4 (2026-12-12)
- Checks the phone name against Home Assistant on start, logs the phones that exist, and uses the only phone if the name is wrong.
- Failed alerts log the reason the receiving service gave.

## 0.1.3 (2026-12-12)
- "Monitor started" message on every channel when alerts are on (turn off with notify_on_start: false).

## 0.1.2 (2026-12-12)
- The Healthchecks.io check-in and the Home Assistant sensor now also run in dry-run mode.

## 0.1.0 (2026-12-12)
- First version: console, device, app and main-internet checks for all consoles; gateway memory, UPS,
  recording and drive checks plus Protect crash events for owned consoles.
- Alerts by Home Assistant push, Teams, email and Twilio text; Resolved messages; daily summary.
- Healthchecks.io check-in, Home Assistant status sensor, rules from site notes, incident history.
