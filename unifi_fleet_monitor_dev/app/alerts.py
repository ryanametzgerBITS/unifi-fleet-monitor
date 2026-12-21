"""Alert channels: Home Assistant phone push, Teams (Power Automate workflow webhook), email (SMTP),
text messages (Twilio), the Healthchecks.io check-in, and a Home Assistant status sensor.
A failing channel is logged and skipped; it never stops monitoring. Secrets are never logged."""
from __future__ import annotations

import base64
import json
import logging
import os
import smtplib
import ssl
import urllib.error
import urllib.parse
import urllib.request
from email.message import EmailMessage

from api import SSL_CTX

log = logging.getLogger("alerts")
ICON = {"critical": "🔴", "warning": "🟠", "info": "ℹ️", "resolved": "✅"}


def _post(url: str, data: bytes, headers: dict, timeout: int = 20) -> int:
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX if url.startswith("https") else None) as r:
        return r.status


def _get_json(url: str, headers: dict, timeout: int = 20):
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout) as r:
        return json.loads(r.read().decode() or "null")


class Alerter:
    def __init__(self, opts: dict):
        self.o = opts
        self.dry = bool(opts.get("dry_run"))
        self.ha_token = os.environ.get("SUPERVISOR_TOKEN")
        self.sent: list[tuple] = []   # for local dry runs
        self.record = None             # callable(severity, title, {channel: result}); set by the monitor
        self.push_services = self._check_push()

    def _check_push(self) -> list[str]:
        """Match the configured phone names against Home Assistant's real notify actions, log what exists,
        and fall back to the only phone if the configured name is wrong."""
        wanted = [s.split(".", 1)[1] if s.startswith("notify.") else s for s in self.o.get("ha_notify_services") or []]
        if not wanted or not self.ha_token:
            return wanted
        try:
            domains = _get_json("http://supervisor/core/api/services", {"Authorization": f"Bearer {self.ha_token}"})
        except Exception as e:  # noqa: BLE001
            log.warning("Couldn't list Home Assistant notify actions (%s); using %s as set", type(e).__name__, wanted)
            return wanted
        notify = next((d.get("services") or {} for d in domains or [] if d.get("domain") == "notify"), {})
        phones = sorted(n for n in notify if n.startswith("mobile_app_"))
        good = [w for w in wanted if w in notify]
        bad = [w for w in wanted if w not in notify]
        if bad:
            log.warning("Phone push: %s not found in Home Assistant. Phones available: %s",
                        ", ".join(bad), ", ".join(phones) or "none (is the Home Assistant app set up on your phone?)")
            if not good and len(phones) == 1:
                log.warning("Using the only phone, %s. Put that name in ha_notify_services to silence this.", phones[0])
                good = phones
        if good:
            log.info("Phone push goes to: %s", ", ".join(good))
        return good

    # --------------------------------------------------------------- routing
    def channels_for(self, severity: str) -> list[str]:
        if severity == "critical":
            return list(self.o.get("critical_channels") or [])
        if severity == "warning":
            return list(self.o.get("warning_channels") or [])
        return [c for c in ("push", "teams", "email") if c in (self.o.get("warning_channels") or [])]

    def send(self, severity: str, title: str, body: str, channels: list[str] | None = None,
             actions: list | None = None, sms: str | None = None) -> dict:
        """sms: the short text-message version. Texts are only for network outages and recoveries (what the
        recipients consented to and the toll-free number is verified for), so without it no text is sent."""
        channels = self.channels_for(severity) if channels is None else channels
        if sms is None:
            channels = [c for c in channels if c != "sms"]
        self._sms_body = sms
        head = f"{ICON.get(severity, '')} {title}".strip()
        self._actions = actions or []
        if self._actions:
            body += "\nSuggested (needs your approval: tap on the alert or use the status page): " + \
                "; ".join(a["title"] for a in self._actions) + "."
        self.sent.append((severity, head, body, channels))
        results: dict[str, str] = {}
        if self.dry:
            log.info("[dry run] %s -> %s: %s | %s", severity, ",".join(channels) or "-", head, body)
            results = {ch: "dry run" for ch in channels}
            self._record(severity, title, results)
            return results
        for ch in channels:
            try:
                r = getattr(self, f"_{ch}")(severity, head, body)
                results[ch] = "not set up" if r is False else "sent"
            except urllib.error.HTTPError as e:
                try:
                    why = e.read().decode(errors="replace")[:300]
                except Exception:  # noqa: BLE001
                    why = ""
                log.warning("%s alert failed: HTTP %s %s", ch, e.code, why)
                results[ch] = f"failed: HTTP {e.code}"
            except Exception as e:  # noqa: BLE001 - one bad channel must not block the others
                log.warning("%s alert failed: %s", ch, type(e).__name__ + ": " + str(e)[:200])
                results[ch] = f"failed: {type(e).__name__}"
        self._record(severity, title, results)
        return results

    def _record(self, severity: str, title: str, results: dict) -> None:
        if self.record:
            try:
                self.record(severity, title, results)
            except Exception as e:  # noqa: BLE001 - history must never block alerts
                log.warning("Couldn't save alert history: %s", type(e).__name__)

    # --------------------------------------------------------------- channels
    def _push(self, severity: str, head: str, body: str) -> None:
        services = self.push_services
        if not services or not self.ha_token:
            return False
        data: dict = {"title": head, "message": body}
        if severity == "critical":
            data["data"] = {"push": {"sound": {"name": "default", "critical": 1, "volume": 1.0}},
                            "ttl": 0, "priority": "high", "channel": "alarm_stream"}
        elif severity in ("warning", "resolved"):
            data["data"] = {"push": {"interruption-level": "time-sensitive"}, "ttl": 0, "priority": "high"}
        acts = getattr(self, "_actions", None) or []
        if acts:
            data.setdefault("data", {})["actions"] = [
                {"action": f"UFM_ACT_{a['id']}", "title": f"Approve: {a['title']}"[:40],
                 "authenticationRequired": True} for a in acts[:3]]
        for svc in services:
            _post(f"http://supervisor/core/api/services/notify/{svc}", json.dumps(data).encode(),
                  {"Authorization": f"Bearer {self.ha_token}", "Content-Type": "application/json"})

    def _teams(self, severity: str, head: str, body: str) -> None:
        url = self.o.get("teams_webhook_url")
        if not url:
            return False
        color = {"critical": "Attention", "warning": "Warning", "resolved": "Good"}.get(severity, "Default")
        card = {"type": "message", "attachments": [{
            "contentType": "application/vnd.microsoft.card.adaptive",
            "content": {"$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "type": "AdaptiveCard",
                        "version": "1.4", "body": [
                            {"type": "TextBlock", "text": head, "weight": "Bolder", "size": "Medium",
                             "color": color, "wrap": True},
                            {"type": "TextBlock", "text": body, "wrap": True}]}}]}
        _post(url, json.dumps(card).encode(), {"Content-Type": "application/json"})

    def _email(self, severity: str, head: str, body: str) -> None:
        to = self.o.get("email_to") or []
        host = self.o.get("smtp_host")
        if not to or not host:
            return False
        msg = EmailMessage()
        msg["Subject"] = head
        msg["From"] = self.o.get("email_from") or self.o.get("smtp_username")
        msg["To"] = ", ".join(to)
        msg.set_content(body + "\n\n-- UniFi Fleet Monitor")
        port = int(self.o.get("smtp_port") or 587)
        ctx = ssl.create_default_context()
        if port == 465:
            s = smtplib.SMTP_SSL(host, port, context=ctx, timeout=30)
        else:
            s = smtplib.SMTP(host, port, timeout=30)
            s.starttls(context=ctx)
        with s:
            if self.o.get("smtp_username"):
                s.login((self.o["smtp_username"] or "").strip(), (self.o.get("smtp_password") or "").strip())
            s.send_message(msg)

    def sms_text(self, msg: str) -> str:
        """"<Business> alert: <message> Reply STOP to opt out.", the wording submitted for verification."""
        who = (self.o.get("sms_business_name") or "").strip()
        msg = " ".join(msg.split())
        if len(msg) > 400:
            msg = msg[:397] + "..."
        return f"{who + ' alert' if who else 'Network alert'}: {msg} Reply STOP to opt out."

    def sms_ready(self) -> bool:
        return all(self.o.get(k) for k in ("twilio_account_sid", "twilio_auth_token", "twilio_from", "sms_to"))

    def _sms(self, severity: str, head: str, body: str) -> None:
        sid, token, frm = self.o.get("twilio_account_sid"), self.o.get("twilio_auth_token"), self.o.get("twilio_from")
        to = self.o.get("sms_to") or []
        if not (sid and token and frm and to):
            return False
        auth = base64.b64encode(f"{sid}:{token}".encode()).decode()
        text = self.sms_text(self._sms_body or "")
        for n in to:
            _post(f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json",
                  urllib.parse.urlencode({"From": frm, "To": n, "Body": text}).encode(),
                  {"Authorization": f"Basic {auth}", "Content-Type": "application/x-www-form-urlencoded"})

    # --------------------------------------------------------------- monitor's own health
    def heartbeat(self, ok: bool, note: str = "") -> None:
        # the check-in and the status sensor run in dry-run mode too: they aren't alerts
        url = (self.o.get("healthchecks_url") or "").rstrip("/")
        if not url:
            return
        try:
            _post(url if ok else url + "/fail", note.encode()[:10000], {"Content-Type": "text/plain"}, timeout=10)
        except Exception as e:  # noqa: BLE001
            log.warning("Healthchecks ping failed: %s", type(e).__name__)

    def ha_state(self, entity: str, state, attributes: dict) -> None:
        if not self.ha_token:
            return
        try:
            _post(f"http://supervisor/core/api/states/{entity}",
                  json.dumps({"state": state, "attributes": attributes}).encode(),
                  {"Authorization": f"Bearer {self.ha_token}", "Content-Type": "application/json"})
        except Exception as e:  # noqa: BLE001
            log.warning("HA state update failed for %s: %s", entity, type(e).__name__)

    def ha_sensor(self, state: int, attributes: dict) -> None:
        if not self.ha_token:
            return
        try:
            _post(f"http://supervisor/core/api/states/{self.o.get('_sensor') or 'sensor.unifi_fleet_monitor'}",
                  json.dumps({"state": state, "attributes": attributes}).encode(),
                  {"Authorization": f"Bearer {self.ha_token}", "Content-Type": "application/json"})
        except Exception as e:  # noqa: BLE001
            log.warning("HA sensor update failed: %s", type(e).__name__)
