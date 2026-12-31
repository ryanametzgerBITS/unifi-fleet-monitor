# UniFi Fleet Monitor

Always-on, **read-only** monitor for Butcher IT's UniFi client sites. It checks every console in the
UniFi Site Manager every few minutes and alerts by phone push, Teams, email and text when something
breaks, then again when it's fixed. It never changes anything in UniFi.

## What it checks

Every `poll_minutes` (all consoles, including ones Butcher IT is only an admin on):

| Check | Alerts when | Level |
|---|---|---|
| Console offline | a console loses its UniFi cloud connection. If every console at the site is down it says **SITE DOWN** (router, internet or power); if another console there is still up, it says the console itself has the problem | critical |
| Device offline | a switch, access point, bridge, camera... reports offline | warning |
| App not running | Network, Protect, Access or Talk stops running | critical (Network/Protect) |
| Main internet down | the main line's port is down, or the provider is dropping (UniFi reports downtime on that line); says whether the site is on its backup | critical |

Every `deep_poll_minutes` (consoles Butcher IT owns):

| Check | Alerts when | Level |
|---|---|---|
| Gateway memory | above `gateway_memory_pct` (default 95%) | warning |
| UPS on battery / battery low | a UniFi UPS switches to battery / drops below 50% | critical / warning |
| Recording disabled / drive unhealthy | Protect recording off, a drive not healthy or with bad sectors | critical |
| Protect crash | Protect restarts after an unclean shutdown | warning |

A problem must be seen several polls in a row before it alerts (see `confirm_polls` in rules.yaml),
alerts **once**, and sends a **Resolved** message with how long it lasted. Every confirmed problem is
kept in a permanent history (`/data/monitor.db`) for the monthly reports.

Problems that already exist when the monitor first starts are alerted together in the "monitor is
running" message. On the status page, **Acknowledge** a problem once you've seen it: it stays listed
under "Acknowledged (still open)" until it's resolved (you still get the Resolved message), but stops
counting as open. If it comes back later, it alerts again.

## Setup

1. **Site Manager API key**: paste it into `site_manager_api_key` (unifi.ui.com → API). Read-only use.
2. **Phone push**: in Home Assistant, Developer tools → Actions, find your phone's
   `notify.mobile_app_...` action and put its name in `ha_notify_services` (e.g. `mobile_app_ryans_iphone`).
   Critical alerts use iOS critical alerts / Android alarm channel, so they sound even on silent.
3. **Teams**: in the Teams channel, ⋯ → Workflows → "Post to a channel when a webhook request is
   received". Copy the URL into `teams_webhook_url`.
4. **Email**: SMTP details for the sending mailbox (`smtp_host`, `smtp_port` 587 or 465,
   `smtp_username`, `smtp_password`, `email_from`) and the recipients in `email_to`
   (e.g. support@butcheritsolutions.com). Microsoft 365 needs SMTP AUTH allowed for that mailbox,
   or use another SMTP service (e.g. Brevo).
5. **Text messages**: a Twilio account: `twilio_account_sid`, `twilio_auth_token`, `twilio_from`
   (your Twilio number, +1...) and `sms_to` (+1...). Texts are sent only for network outages and recoveries, start
   with `sms_business_name` and end with "Reply STOP to opt out." One test text is sent when texting is first set up.
6. **Dead man's switch**: create a check on healthchecks.io (period 5 min, grace 10 min, email to
   support@) and paste its ping URL into `healthchecks_url`. If the Mac mini, the home internet or
   this add-on stops, Healthchecks emails you.
7. Start the add-on and watch the Log tab. Set `dry_run: true` first to see what would be sent.

`critical_channels` / `warning_channels` choose where each level goes. A daily summary goes to email
and Teams at `daily_digest_hour`.

## Site rules (known, intentional conditions)

Set in the Configuration tab, one entry per line ("Console name" matches any console whose name
contains the text):

| Option | Format | Use |
|---|---|---|
| `suppress` | `Console name \| Device name` | a device that's offline on purpose |
| `min_outage_minutes` | `Console name \| 30` | a site with known short outages: alert only past that many minutes |
| `primary_wan` | `Console name \| WAN` | which WAN is the main internet line, when its failover priority says otherwise |
| `client_sites` | `Client name` | sites shown under "Clients" on the status page (the rest are "Other monitored sites") |
| `gateway_memory_limits` | `Console name \| 95` | gateway memory alert limit for that site (%) |

Advanced: a `rules.yaml` in `/addon_configs/<id>_unifi_fleet_monitor/` (same format as
`rules.default.yaml`) is merged on top, e.g. to change `confirm_polls`.

## Approved actions

When an alert can be helped from here, it suggests an action. **Nothing runs until you approve it**, either
with the **Approve** button on the phone notification (iPhone: press and hold the notification) or the
**Approve** button under the problem on the status page.

| Suggested for | Action |
|---|---|
| Device offline on a PoE switch port | Power-cycle that port (refused if the port feeds another switch; lists anything else on the port) |
| Device offline, not on PoE | Restart it (works only if it still answers) |
| Main internet down | Run a speed test · Email me an ISP ticket draft (nothing is sent to the provider) |
| Router memory too high | Restart the router (the site is offline 3-5 minutes) |
| Critical problem at a client site (needs `atera_api_key`) | Create an Atera ticket; it's commented on and closed when the problem clears |

Rules: consoles you own only; the action is checked again just before it runs (problem still open, switch
still up); the same action on the same target at most once every 30 minutes; suggestions expire when the
problem clears or after 6 hours. Every action, who approved it and the result is listed under **Actions** on
the status page and sent to you. With `dry_run: true` actions are logged instead of run.

## Updates

The **updates waiting** tile, the **⬆ updates** chip on each site card and the site and console panels list
every waiting update: UniFi OS, apps (Network, Protect, Drive, ...) and device firmware, with the versions.

**Install** appears only for Network-managed devices (switches, access points, building bridges, ...) on
consoles you own. Clicking it asks you to confirm, then the console installs the firmware; the device restarts
and is offline for a few minutes, and you get a message when it's back on the new version (or after 30 minutes
if it isn't). Just before it runs, the console is asked again whether the update is still waiting and the device
is online. A building bridge pair updates as one: only one half has the button.

UniFi OS, app updates, and Talk / Access devices (phones, door hubs) are listed with "install from the
console": the Site Manager API key can't reach those parts of the console.

While an update you approved is running, and for 10 minutes after it finishes, new "device offline" alerts on that
console are held back: the device restarts, and a bridge's partner or anything connected behind it drops too.
Problems that were already open before the update stay as they are, and a device that's still offline after the
10 minutes alerts as usual. Updates installed from the console itself aren't known to the monitor, so they still alert.

## Dashboard features (0.12)

- **Equipment lifecycle.** Tile, card chip and site section: devices Ubiquiti marks end of life (the console's own
  flag on owned consoles; Ubiquiti's Legacy list by model elsewhere, e.g. USG-Pro) and app updates blocked by an old
  device.
- **Alert history.** Tile and panel: every alert with each channel's result (sent / not set up / failed), and per
  channel the last delivery, so a broken channel stands out. Kept 90 days.
- **Wi-Fi per site.** Connection success and failures (7 days), devices on Wi-Fi now, and per access point:
  satisfaction, channel and how busy each channel is. Flagged under 80% satisfaction or 60% channel use.
- **Cameras & accessories.** Disconnects and poor-connection (recording gap) events per device, last 7 days, with
  the recorder's storage use. Devices in `suppress` show as expected.
- **Security.** Threat protection on/off and threats blocked or only flagged, last 7 days.
- **Speed tests.** Chart of the router's daily speed tests on the main line, last 14 days.
- **Sign-ins & changes.** Who signed in to Network (count, how, last time) and the configuration changes, last 7
  days. Addresses are left out.
- **External checks.** `heartbeat_checks`: `site or console name part | label | badge JSON URL` (Healthchecks.io →
  project → Badges → JSON). Shown as a green/red chip on that site's card, checked every 5 minutes. The URL stays in
  the add-on settings.
- **Home Assistant site sensors.** `sensor.unifi_site_<site>` : ok / problem /
  down / maintenance, with problems and device counts as attributes. Off with `site_sensors: false`.
- **Public IP changes.** An info alert when a site's main-line public address changes; the site's internet section
  shows the address and the last change. Mute per site with a suppress rule for `ip_change`.
- Wi-Fi, cameras, security, speed tests and changes are collected once an hour in the background (owned consoles
  only); everything else updates with the normal checks.

## Dashboard features (0.11)

- **Night-time installs.** Each waiting update has **Install now** and **Tonight (2:00 AM)**; a site with
  several has **Install all tonight / now**, which installs one device every 10 minutes so a site never loses
  all its Wi-Fi at once. Scheduled installs show "Scheduled for ..." with **Cancel**. The hour is the
  `install_hour` setting (default 2). At that time the console is asked again whether the update is still
  waiting and the device online, as with Install now.
- **Maintenance mode.** In a site's panel: mute the site for 1, 2, 4 or 8 hours (end early or extend any time).
  New problems at that site don't alert and aren't recorded as incidents; problems already open stay as they are,
  and whatever is still wrong when it ends alerts as usual. For on-site work, console-side installs or a planned
  restart. Shown as a 🔧 chip on the card and a tile at the top.
- **Status.** In a site's panel, each console is Production (the default), Staging, Development or Non-production.
  Only Production alerts and counts (site color, totals, updates, Home Assistant sensors, daily summary). The others
  are still checked and shown with a 🧪 chip, so replacement or test equipment doesn't make a site look down. Back on
  Production, anything still wrong shows again, and new problems alert. A console that has been online for a day with
  another status gets one reminder.
- **Internet reliability.** The provider's hourly figures for each site's main line (Site Manager, kept 100 days):
  a 7-day response-time chart with outage hours marked, hours with drops and total downtime (7 and 30 days),
  average response and packet loss. They catch drops of a minute or two that are too short for the 2-minute
  checks. A card chip shows "N h with drops (7 d)". **Email me an ISP ticket draft** fills in exact times.
- **Backups & health.** A tile and a site section, for consoles Butcher IT owns: cloud backup age (flagged after
  14 days or none on record), UPS battery and runtime, recording drives (health, bad sectors, age; flagged past
  about 40,000 hours).
- **Acknowledging warnings.** Under "backups & health" and "end-of-life & blocked", **Acknowledge** takes a warning off
  the lists and counts and files it with your note and, if you like, a date for it to come back. The
  **acknowledged warnings** tile lists every decision, with a history of finished ones (undone, or gone for a day
  because the equipment was replaced). Failures can't be acknowledged there: an unhealthy drive or a UPS on battery
  always shows. Stored with the monitor's data, so it's part of Home Assistant's backups of the add-on.
- **Atera links.** A problem that opened an Atera ticket links to it.
- **Atera tickets.** Lists the tickets the monitor created (outages and planned work, not the test ones) with the
  status read from Atera every 10 minutes. Tickets made elsewhere in Atera aren't shown.
- **Client view.** Each client site's grade from the monthly report (with the trend) and open recommendations,
  on the card and in the panel. Sent from the Mac after the monthly reports with
  `python3 push_dashboard.py` (to the data port; only grades, counts and site names).
- **Longer uptime.** 7, 30 and 90 days in the site panel (counted from when the monitor started).
- **Polish.** Offline devices show how long they've been offline; filters for All / Needs attention / Updates /
  Maintenance (remembered); a **Notes** box per site (kept in the add-on's own data, never in this repository).

## Atera

Create an API key in Atera (Admin → API) and paste it into `atera_api_key`, and put your own email in
`atera_contact_email`. **Customers are never contacted:** every ticket uses you as its contact (no ticket is
created without `atera_contact_email`), the client's name goes in the title, and all comments, including the
"Resolved" note, are internal notes. Put your company's Atera customer name in `atera_own_customer`: tickets
go there when a client has no contact of yours, and for client sites with no matching Atera customer. Atera allows an email address under one customer only, so to file a client's tickets under
that client, add yourself as a contact there with a plus-tag of your address, e.g. `you+acme@yourdomain.com`
(no alias or mailbox needed: Microsoft 365 and Gmail deliver plus-addresses to your normal inbox). The monitor
treats any `+tag` of `atera_contact_email` as you.

**General tickets** (planned work, not an outage): open a client site's panel and fill in **New Atera ticket**, or
approve one under **Ticket requests** (requests can come from the reports Mac through the data port, and are also sent
to your phone with an Approve button). They follow the same contact rule, are filed as a Request with the priority you
pick, and stay open until you close them in Atera. A request waits 7 days for approval.

New tickets get a Product Family (`atera_product_family`) and Product (`atera_product`); Atera's web page needs
both before a ticket can be closed there. Atera wants each option's ID, so enter `Name|ID`, e.g.
`Service Requests|<option id>`. Leave a setting empty to skip it.

At start-up the log shows "Atera connected: N customers", whether your contact was found, and which client site
matched which Atera customer and whether its tickets are filed under it or under your own customer. For any site shown as NO MATCH, add `Console name | Atera customer name` to
`atera_customers`. Use the **Atera test ticket** button at the bottom of a client site's panel (click the site name) once to check that creating,
commenting and closing all work.

## Status page

Turn on **Show in sidebar** on the add-on's Info tab, then open **UniFi Fleet Status** from the sidebar
(or click **Open web UI**). It shows every site (grouped from consoles that share an internet address)
with its status, devices online, main internet line, 7-day uptime and incidents, plus open problems,
known problems and the last 7 days of incidents. It refreshes every minute and is only reachable through
Home Assistant's own login.

Uptime counts only the time the monitor has been running, and a site counts as down while its router
console is offline or every console at the site is down.

## Report data port

For reports that run on another computer: set `report_api_token` to a long random password and the
add-on serves its history on port 8098 (Network section of the add-on to change or close it):

- `GET /api/incidents?start=<unix>&end=<unix>` (or `?days=N`): incidents with start, end, site, title
- `GET /api/uptime?start=<unix>&end=<unix>`: per site uptime %, downtime and seconds monitored
- `GET /api/status`: what the status page shows

Every request needs the header `Authorization: Bearer <report_api_token>`. Leave the token empty to
keep the port closed. It's meant for your home network or VPN; don't forward it on your router.

## Home Assistant sensor

`sensor.unifi_fleet_monitor` = number of open alerted problems, with the list in its attributes.
Add it to a dashboard (e.g. an Entities or Markdown card).
