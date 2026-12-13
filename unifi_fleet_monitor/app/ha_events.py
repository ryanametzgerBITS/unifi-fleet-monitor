"""Listen for taps on the "Approve" buttons of phone notifications (Home Assistant event
mobile_app_notification_action) and approve the matching action. Runs in a background thread and
reconnects on its own. Only works inside Home Assistant (needs SUPERVISOR_TOKEN)."""
from __future__ import annotations

import json
import logging
import os
import threading
import time

import actions

log = logging.getLogger("ha_events")
URL = "ws://supervisor/core/websocket"


def listen(monitor) -> None:
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        log.info("Not running in Home Assistant: phone approval buttons disabled (the status page still works)")
        return
    import websocket  # websocket-client, installed in the add-on image

    def run():
        while True:
            try:
                ws = websocket.create_connection(URL, timeout=30)
                json.loads(ws.recv())  # auth_required
                ws.send(json.dumps({"type": "auth", "access_token": token}))
                if json.loads(ws.recv()).get("type") != "auth_ok":
                    raise RuntimeError("Home Assistant refused the add-on token")
                ws.send(json.dumps({"id": 1, "type": "subscribe_events", "event_type": "mobile_app_notification_action"}))
                ws.settimeout(None)
                log.info("Listening for approval taps on phone notifications")
                while True:
                    msg = json.loads(ws.recv())
                    data = ((msg.get("event") or {}).get("data") or {})
                    act = str(data.get("action") or "")
                    if act.startswith("UFM_ACT_"):
                        ok, why = actions.decide(monitor.db_path, int(act[8:]), True, "phone")
                        if not ok:
                            monitor.alerter.send("info", "Approval not applied", f"Action {act[8:]}: {why}.",
                                                 channels=["push"])
            except Exception as e:  # noqa: BLE001 - keep listening whatever happens
                log.warning("Approval listener reconnecting in 30 s (%s)", type(e).__name__)
                time.sleep(30)

    threading.Thread(target=run, daemon=True, name="ha-events").start()
