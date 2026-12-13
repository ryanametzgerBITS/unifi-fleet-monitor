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


class Alerter:
    def __init__(self, opts: dict):
        self.o = opts
        self.dry = bool(opts.get("dry_run"))
        self.ha_token = os.environ.get("SUPERVISOR_TOKEN")
        self.sent: list[tuple] = []   # for local dry runs

    # --------------------------------------------------------------- routing
    def channels_for(self, severity: str) -> list[str]:
        if severity == "critical":
            return list(self.o.get("critical_channels") or [])
        if severity == "warning":
            return list(self.o.get("warning_channels") or [])
        return [c for c in ("push", "teams", "email") if c in (self.o.get("warning_channels") or [])]

    def send(self, severity: str, title: str, body: str, channels: list[str] | None = None) -> None:
        channels = self.channels_for(severity) if channels is None else channels
        head = f"{ICON.get(severity, '')} {title}".strip()
        self.sent.append((severity, head, body, channels))
        if self.dry:
            log.info("[dry run] %s -> %s: %s | %s", severity, ",".join(channels) or "-", head, body)
            return
        for ch in channels:
            try:
                getattr(self, f"_{ch}")(severity, head, body)
            except Exception as e:  # noqa: BLE001 - one bad channel must not block the others
                log.warning("%s alert failed: %s", ch, type(e).__name__ + ": " + str(e)[:200])

    # --------------------------------------------------------------- channels
    def _push(self, severity: str, head: str, body: str) -> None:
        services = self.o.get("ha_notify_services") or []
        if not services or not self.ha_token:
            return
        data: dict = {"title": head, "message": body}
        if severity == "critical":
            data["data"] = {"push": {"sound": {"name": "default", "critical": 1, "volume": 1.0}},
                            "ttl": 0, "priority": "high", "channel": "alarm_stream"}
        elif severity in ("warning", "resolved"):
            data["data"] = {"push": {"interruption-level": "time-sensitive"}, "ttl": 0, "priority": "high"}
        for svc in services:
            svc = svc.split(".", 1)[1] if svc.startswith("notify.") else svc
            _post(f"http://supervisor/core/api/services/notify/{svc}", json.dumps(data).encode(),
                  {"Authorization": f"Bearer {self.ha_token}", "Content-Type": "application/json"})

    def _teams(self, severity: str, head: str, body: str) -> None:
        url = self.o.get("teams_webhook_url")
        if not url:
            return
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
            return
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
                s.login(self.o["smtp_username"], self.o.get("smtp_password") or "")
            s.send_message(msg)

    def _sms(self, severity: str, head: str, body: str) -> None:
        sid, token, frm = self.o.get("twilio_account_sid"), self.o.get("twilio_auth_token"), self.o.get("twilio_from")
        to = self.o.get("sms_to") or []
        if not (sid and token and frm and to):
            return
        auth = base64.b64encode(f"{sid}:{token}".encode()).decode()
        text = (head + "\n" + body)[:600]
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

    def ha_sensor(self, state: int, attributes: dict) -> None:
        if not self.ha_token:
            return
        try:
            _post("http://supervisor/core/api/states/sensor.unifi_fleet_monitor",
                  json.dumps({"state": state, "attributes": attributes}).encode(),
                  {"Authorization": f"Bearer {self.ha_token}", "Content-Type": "application/json"})
        except Exception as e:  # noqa: BLE001
            log.warning("HA sensor update failed: %s", type(e).__name__)
