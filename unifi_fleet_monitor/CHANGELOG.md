# Changelog

## 0.16.1 (2027-01-01)
- Fixed: the Internet figures on the page (response time, packet loss, downtime) stopped updating after the first load,
  because the hourly refresh asked for a period UniFi doesn't accept. The missing days are filled in after the update.

## 0.16.0 (2026-12-31)
- Acknowledge warnings under "backups & health" and "end-of-life & blocked", with a note about what was decided and an
  optional date for it to come back (3, 6 or 12 months). They leave the lists, counts and "Needs attention".
- "Acknowledged warnings" tile: every decision with its note and date, across all sites, plus a history of the ones
  undone or no longer needed because the equipment was replaced.
- Failures can't be acknowledged this way: an old drive you accepted still shows and alerts if it starts failing.

## 0.15.0 (2026-12-31)
- Atera tickets on the page: the ones the monitor created, with their current status, priority and technician, each
  linked to Atera. Shown as a section and a tile at the top, a chip on the site's card and a list in its panel.
- Statuses are read from Atera about every 10 minutes (read-only). Closed tickets stay listed for 30 days.

## 0.14.0 (2026-12-31)
- Status for each console: Production (the default), Staging, Development or Non-production. Set it in the site panel.
  Only Production alerts, turns a site red or counts in the totals; the others stay visible with their status.
- Equipment that isn't in production is left out when deciding whether a whole site is down, so a spare on the shelf
  can't hide or cause a SITE DOWN alert.
- One reminder if a console has been online for a day while it's still marked as not in production.

## 0.13.1 (2026-12-31)
- Fixed: consoles of two different clients were shown as one site when they shared an internet address (e.g. a client's
  router set up at the office). A site is now the same address and the same client name. This also corrects uptime,
  maintenance mode and "SITE DOWN" alerts for those sites.
- Two sites with the same name no longer share uptime, notes or maintenance; the smaller one shows its console's name.

## 0.13.0 (2026-12-31)
- General Atera tickets for planned work at client sites, with the same rules as outage tickets: you approve each one,
  you're always the contact, the customer is never emailed. Write one under New Atera ticket in a client site's panel,
  or approve one requested from the reports Mac (Ticket requests on the page, or the phone notification).
- They're filed as a Request and stay open until you close them. The same title isn't requested twice within 30 days.
- The data port can now request a ticket; it still can't approve or run anything.

## 0.12.2 (2026-12-21)
- Texts match the wording submitted for toll-free verification ("<Business> alert: ... Reply STOP to opt out."; new
  option sms_business_name) and are sent only for network outages (console or site offline, main internet down) and
  their recovery. Everything else goes to the other channels.
- One test text when texting is first set up or its numbers change, instead of one at every restart.
- Fixed: problem and "resolved" alerts were sent but missing from the alert history (database locked), and each one
  held up the check for 10 seconds.

## 0.12.1 (2026-12-19)
- No more false "main internet down" alerts when only Site Manager's uptime figure is low (it can read 0%
  for a while after the router restarts its internet service, e.g. when threat protection is turned on) while the
  port is up, no downtime is reported and the console is online with no backup line.

## 0.12.0 (2026-12-19)
From the Dev copy (0.12.0-dev.1).
- Equipment lifecycle: end-of-life / Legacy devices and app updates blocked by an old device (tile, chip, section).
- Alert history with each channel's result and last delivery (90 days).
- Wi-Fi per site (connection success, per-AP satisfaction, channel use), cameras & accessories disconnects and
  recording gaps, security (threat protection, threats blocked), 14-day speed-test chart, sign-ins & changes.
  Collected hourly in the background for owned consoles.
- heartbeat_checks: Healthchecks.io badge status on a site's card. site_sensors: one HA sensor per site
  (sensor.unifi_site_<site>). Public IP change alerts (suppress with check ip_change).

## 0.11.0 (2026-12-17)
Tested first in the Dev copy (UniFi Fleet Monitor (Dev) 0.11.0-dev.1).
- Night-time installs: Install now / Tonight (install_hour, default 2 AM) for each update, Install all for a
  site (one device every 10 minutes), Cancel for scheduled ones. The console is re-checked when each one runs.
- Maintenance mode per site (1-8 hours, end early or extend): new problems there don't alert or count as incidents.
- Internet reliability from the provider's hourly figures (kept 100 days): 7-day response-time chart with outage
  hours, drops and downtime over 7/30 days, ISP ticket draft button.
- Backups & health tile and site section (owned consoles): cloud backup age, UPS battery/runtime, recording drives.
- Atera ticket links on problems; client grades and open recommendations (sent by push_dashboard.py on the Mac,
  data port POST /api/client_view with the report token); 30/90-day uptime; "offline for ..." times;
  site filters; per-site notes.

## 0.10.3 (2026-12-16)
- No "device offline" alerts or incidents on a console while a firmware update you approved runs there, or for
  10 minutes after it finishes (the bridge partner and devices behind it drop too). Open problems are unaffected.

## 0.10.2 (2026-12-16)
- The "Atera test ticket" button moved from the site cards to the bottom of each site's panel.

## 0.10.1 (2026-12-15)
- The "updates waiting" tile and the ⬆ updates chip on site cards are now yellow.

## 0.10.0 (2026-12-15)
- Updates: waiting UniFi OS, app and device firmware updates per site (tile, card chip, site and console
  panels), with versions. For building bridge pairs the console's own view is used (real target version,
  one entry per pair can install).
- Install a waiting firmware update on a Network-managed device after you confirm it (owned consoles only;
  re-checked just before it runs; you're told when the device is back on the new version). UniFi OS, apps and
  Talk / Access devices are listed as "install from the console" (the API key can't reach them).

## 0.9.11 (2026-12-14)
- Suppressed devices that are offline are left out of device counts, offline lists and the device inventory
  (e.g. removed gear that Site Manager still lists). They show up again if they come back online.

## 0.9.10 (2026-12-14)
- Atera: set the Product first; it fills in its Product Family by itself (setting the family on its own gave
  "ParentId is missing"). Verified on ticket #1334: Service Requests / Other.

## 0.9.9 (2026-12-13)
- Atera Product Family / Product: Atera wants the option's ID, not its name ("Could not parse value"). The
  settings now take "Name|ID" (the name is shown in results). Also tries a second request format.

## 0.9.8 (2026-12-13)
- Atera: new tickets get Product Family "Service Requests" and Product "Other" (settings atera_product_family and
  atera_product; leave empty to skip). Atera's web page needs both to close a ticket. If Atera refuses, the
  ticket is still created and the result says so.

## 0.9.7 (2026-12-13)
- Atera: accept the new ticket number when Atera returns it as text ({"ActionID": "1331"}). Before, the ticket
  was created but reported as failed, and was never commented on or closed.

## 0.9.6 (2026-12-13)
- Atera: newer API keys are long tokens (about 460 characters) sent as "Authorization: Bearer". The add-on now
  sends the key both ways, so old short keys and new long ones both work. The start-up check recognizes both.

## 0.9.5 (2026-12-13)
- Start-up log describes each secret setting (length, stray spaces, whether it looks like the right kind of key),
  never the value, to catch a field changed by browser autofill or a bad paste.
- Email: the SMTP username and password are trimmed before logging in.

## 0.9.4 (2026-12-13)
- Atera: fixed "HTTP 403 Error 1010". Atera's Cloudflare blocks Python's default user agent; requests now send
  their own.

## 0.9.3 (2026-12-13)
- Atera: new `atera_own_customer` (your company's Atera customer). Tickets fall back to it when a client has no
  contact of yours, and client sites with no matching customer are filed there instead of failing. Ticket titles
  start with the site name. The result says which customer the ticket was filed under.

## 0.9.2 (2026-12-13)
- Atera: a contact with a plus-tag of your address (you+acme@domain) under a client's customer counts as you,
  so tickets can be filed under that client (Atera allows one email per customer). Without one, the ticket is
  filed under your own customer. The start-up check shows which applies per client site.

## 0.9.1 (2026-12-13)
- Atera: customers are never contacted. The ticket contact is always you (new `atera_contact_email`; no ticket
  without it), the client's name is in the title, and all comments are internal notes.

## 0.9.0 (2026-12-13)
- Atera tickets: critical problems at client sites suggest "Create an Atera ticket" (approve on the phone or the
  status page). The ticket goes to the matching Atera customer; when the problem clears it's commented on and
  closed. Settings: atera_api_key, atera_customers ("Console name | Atera customer name") for sites that don't
  match automatically, atera_technician_email, atera_fallback_contact_email.
- Read-only Atera connection check at start-up (logs which client site maps to which customer), and an
  "Atera test ticket" button on client site cards (creates, comments on and closes one test ticket).

## 0.8.0 (2026-12-13)
- Sites grouped into "Clients" and "Other monitored sites" on the status page (and in the sites panel), from the
  new client_sites setting: one entry per client, matching any console name that contains it.

## 0.7.1 (2026-12-13)
- Incidents show in red: the incidents tile, each site's incident chip and the incident table rows.

## 0.7.0 (2026-12-13)
- Status page is interactive: every tile, chip and name opens a detail panel. Devices online lists the offline
  devices (and all online ones by site); consoles connected lists every console with firmware, apps and
  internet; sites and incidents open full lists; on each site card the devices, internet, uptime and incident
  chips, the site name and each console open their own details.
- Uptime shows "not measured yet" when the monitor hasn't watched long enough to give a fair figure.

## 0.6.0 (2026-12-12)
- Approved actions (nothing runs without your approval): alerts suggest actions with Approve buttons on the
  phone notification and the status page. Allow-list: power-cycle the PoE switch port feeding an offline device
  (never a port that feeds a switch), restart a device or router, run a speed test, email you an ISP ticket draft.
  Owned consoles only; checked again before running; same action at most once per 30 minutes; every action and
  result is listed under "Actions" and reported back to you.
- Remembers which switch port powers each device while it's online, so it still knows once the device drops.
- "Speed test" button for each owned router on the status page.

## 0.5.0 (2026-12-12)
- "Likely cause" in alerts (read-only diagnosis): for internet outages, when the line was first marked down,
  repeated drops in 24 hours, rising response times, and whether other sites on the same provider are down too
  (area outage) or fine (this site's line/modem). For a site down, the same provider comparison. For devices,
  whether others at the site failed at the same time (shared power, switch or bridge).

## 0.4.1 (2026-12-12)
- "Main internet down" now also catches the provider failing upstream while the router's port stays up
  (Site Manager's per-line uptime and 5-minute downtime buckets), not only a port going down.

## 0.4.0 (2026-12-12)
- No more silent "known problems": problems already broken when monitoring starts are real alerts, announced
  in the startup message. Problems kept silent by older versions are announced once after updating.
- Acknowledge / Undo on the status page: acknowledged problems stay listed until resolved (and still send
  "Resolved"), but no longer count as open in the banner, site status or Home Assistant sensor.
- Fixed a logging error at startup.

## 0.3.0 (2026-12-12)
- Report data port (8098) for monthly/weekly reports: api/incidents and api/uptime by start/end time,
  protected by report_api_token (off when empty). Uptime counts only time the monitor was checking.

## 0.2.0 (2026-12-12)
- Status page in the Home Assistant sidebar ("UniFi Fleet Status"): every site with status, devices online,
  main internet line, 7-day uptime and incidents; open and known problems; last 7 days of incidents. Refreshes
  every minute, works on phones, follows light/dark mode.
- Data endpoints for the reports: api/status, api/incidents?days=N, api/uptime?days=N.
- A poll history is kept (400 days) so uptime counts only the time the monitor was running.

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
