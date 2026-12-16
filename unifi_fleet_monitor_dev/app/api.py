"""Read-only client for the UniFi Site Manager API (api.ui.com) and its console connector.

The API key is only ever sent in the X-API-Key header. It is never logged or written anywhere.
"""
from __future__ import annotations

import json
import logging
import os
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "https://api.ui.com"
log = logging.getLogger("api")


class ApiError(Exception):
    pass


class AuthError(ApiError):
    pass


def _ssl_context() -> ssl.SSLContext:
    paths = ssl.get_default_verify_paths()
    if paths.cafile or (paths.capath and os.path.isdir(paths.capath) and os.listdir(paths.capath)):
        return ssl.create_default_context()
    try:
        import certifi  # type: ignore
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        pass
    for bundle in ("/etc/ssl/cert.pem", "/private/etc/ssl/cert.pem"):
        if os.path.exists(bundle):
            return ssl.create_default_context(cafile=bundle)
    return ssl.create_default_context()


SSL_CTX = _ssl_context()


class SiteManager:
    def __init__(self, key: str, timeout: int = 45):
        self._key = key
        self.timeout = timeout

    def _open(self, req: urllib.request.Request):
        with urllib.request.urlopen(req, timeout=self.timeout, context=SSL_CTX) as r:
            return json.loads(r.read().decode() or "null")

    def get(self, path: str, params: dict | None = None) -> dict:
        url = BASE + path + ("?" + urllib.parse.urlencode(params, doseq=True) if params else "")
        req = urllib.request.Request(url, headers={"X-API-Key": self._key, "Accept": "application/json"})
        for attempt in range(4):
            try:
                return self._open(req)
            except urllib.error.HTTPError as e:
                if e.code in (401, 403):
                    raise AuthError(f"{path}: HTTP {e.code}") from None
                if e.code == 429 or e.code >= 500:
                    wait = int(e.headers.get("Retry-After") or 0) or 2 ** (attempt + 1)
                    time.sleep(min(wait, 30))
                    continue
                raise ApiError(f"{path}: HTTP {e.code}") from None
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                if attempt == 3:
                    raise ApiError(f"{path}: {getattr(e, 'reason', e)}") from None
                time.sleep(2 ** (attempt + 1))
        raise ApiError(f"{path}: gave up after retries")

    def get_all(self, path: str, params: dict | None = None) -> list:
        params = dict(params or {})
        params.setdefault("pageSize", 200)
        items: list = []
        while True:
            resp = self.get(path, params) or {}
            data = resp.get("data") or []
            items.extend(data if isinstance(data, list) else [data])
            token = resp.get("nextToken")
            if not token:
                return items
            params["nextToken"] = token

    # Console connector: proxies a request to a console's local API. Works only for consoles
    # the key's account owns. Returns (data, error); error is None on success.
    def _connector(self, req: urllib.request.Request):
        err = None
        for wait in (0, 3, 8):
            if wait:
                time.sleep(wait)
            try:
                return self._open(req), None
            except urllib.error.HTTPError as e:
                err = f"HTTP {e.code}"
                if e.code not in (408, 429, 500, 502, 503, 504):
                    return None, err
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                err = str(getattr(e, "reason", e))
        return None, err

    def connector_post(self, host_id: str, path: str, body: dict):
        """Send a command to a console through the connector. Used only by approved actions (actions.py)."""
        url = f"{BASE}/v1/connector/consoles/{host_id}/proxy/{path}"
        req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                     headers={"X-API-Key": self._key, "Accept": "application/json",
                                              "Content-Type": "application/json"})
        try:
            return self._open(req), None
        except urllib.error.HTTPError as e:
            try:
                why = e.read().decode(errors="replace")[:200]
            except Exception:  # noqa: BLE001
                why = ""
            return None, f"HTTP {e.code} {why}".strip()
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            return None, str(getattr(e, "reason", e))

    def connector_get(self, host_id: str, path: str):
        url = f"{BASE}/v1/connector/consoles/{host_id}/proxy/{path}"
        return self._connector(urllib.request.Request(
            url, headers={"X-API-Key": self._key, "Accept": "application/json"}))
