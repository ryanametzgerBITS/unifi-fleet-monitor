"""Atera PSA tickets for client-site problems (built against Atera's REST API v3, https://app.atera.com/api/v3,
header X-API-KEY). Tickets are only created by an approved action (actions.py); when the problem clears the
monitor comments on the ticket and closes it. The key is never logged.

Customers are never contacted: the ticket contact is always Ryan (atera_contact_email; no ticket without it) and
every comment is an internal note. Atera allows an email under one customer only, so to file a ticket under a client
add yourself there with a +tag of your address (you+acme@domain); otherwise it's filed under your own customer.

Site -> Atera customer: the `atera_customers` option ("Console name | Atera customer name") wins; otherwise the
customer whose name best matches the start of the site name. A connection check at start-up logs the mapping.
"""
from __future__ import annotations

import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from api import SSL_CTX

log = logging.getLogger("atera")
BASE = "https://app.atera.com/api/v3"
USER_AGENT = "UniFi-Fleet-Monitor (Home Assistant add-on)"


class AteraError(Exception):
    pass


class Atera:
    def __init__(self, key: str, opts: dict):
        self._key = key
        self.o = opts
        self._customers: list | None = None
        self._loaded = 0.0

    # --------------------------------------------------------------- HTTP
    def _req(self, method: str, path: str, body: dict | None = None, params: dict | None = None):
        url = BASE + path + ("?" + urllib.parse.urlencode(params) if params else "")
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method,
                                     headers={"X-API-KEY": self._key,
                                              # newer Atera keys are long JWTs sent as a bearer token
                                              "Authorization": f"Bearer {self._key}",
                                              "Accept": "application/json",
                                              "Content-Type": "application/json",
                                              # Atera's Cloudflare blocks Python's default agent (error 1010)
                                              "User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=30, context=SSL_CTX) as r:
                raw = r.read().decode() or "null"
                return json.loads(raw) if raw.strip()[:1] in "[{n" else raw
        except urllib.error.HTTPError as e:
            try:
                why = e.read().decode(errors="replace")[:300]
            except Exception:  # noqa: BLE001
                why = ""
            raise AteraError(f"{method} {path}: HTTP {e.code} {why}".strip()) from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            raise AteraError(f"{method} {path}: {getattr(e, 'reason', e)}") from None

    def _all(self, path: str) -> list:
        out, page = [], 1
        while page <= 50:
            r = self._req("GET", path, params={"page": page, "itemsInPage": 50}) or {}
            items = r.get("items") or [] if isinstance(r, dict) else []
            out.extend(items)
            if not items or page >= (r.get("totalPages") or 1):
                return out
            page += 1
        return out

    # --------------------------------------------------------------- customers and contacts
    def customers(self, refresh: bool = False) -> list:
        if refresh or self._customers is None or time.time() - self._loaded > 3600:
            self._customers = self._all("/customers")
            self._loaded = time.time()
        return self._customers

    def customer_for(self, site: str, consoles: list[str] | None = None) -> dict | None:
        names = [site] + list(consoles or [])
        for line in self.o.get("atera_customers") or []:
            parts = [p.strip() for p in str(line).split("|")]
            if len(parts) == 2 and any(parts[0].casefold() in n.casefold() for n in names):
                return next((c for c in self.customers() if str(c.get("CustomerName", "")).casefold() == parts[1].casefold()
                             or str(c.get("CustomerID")) == parts[1]), None)
        # automatic: the customer whose first word(s) match the start of the site name
        key = re.split(r"\s*-\s*", site.strip())[0].casefold()
        if len(key) < 3:
            return None
        hits = [c for c in self.customers() if str(c.get("CustomerName", "")).casefold().startswith(key)
                or key.startswith(str(c.get("CustomerName", "")).casefold().split(" ")[0])]
        return hits[0] if len(hits) == 1 else None

    def own_customer(self) -> dict | None:
        """Your own company's Atera customer (atera_own_customer): where tickets go when a client has no +tag
        contact of yours, or a site has no matching customer."""
        name = (self.o.get("atera_own_customer") or "").strip().casefold()
        if not name:
            return None
        return next((c for c in self.customers() if str(c.get("CustomerName", "")).strip().casefold() == name
                     or str(c.get("CustomerID")) == name), None)

    def _mine(self) -> list:
        """Ryan's contact records: his own address, or the same address with a +tag
        (you+acme@... under Acme), since Atera allows one email per customer."""
        email = (self.o.get("atera_contact_email") or "").strip().casefold()
        if not email:
            return []
        return [c for c in self._all("/contacts") if _base(c.get("Email")) == _base(email)]

    def contact_for(self, customer: dict) -> dict:
        """The ticket contact is ALWAYS Ryan (atera_contact_email or a +tag of it), never a client's contact, so
        Atera never emails the customer. Prefer your record under this client's customer (files the ticket under the
        client); otherwise his exact address under any customer (e.g. Butcher IT)."""
        email = (self.o.get("atera_contact_email") or "").strip().casefold()
        if not email:
            raise AteraError("atera_contact_email isn't set; tickets are only created with you as the contact")
        mine = self._mine()
        here = [c for c in mine if c.get("CustomerID") == customer.get("CustomerID")]
        if here:
            return here[0]
        own = self.own_customer()
        if own:
            there = [c for c in mine if c.get("CustomerID") == own.get("CustomerID")]
            if there:
                return there[0]
        exact = [c for c in mine if str(c.get("Email") or "").strip().casefold() == email]
        if not exact:
            raise AteraError(f"no contact of yours under {customer.get('CustomerName')} or your own customer; "
                             "add yourself (with a +tag of your email) in Atera")
        return exact[0]

    # --------------------------------------------------------------- tickets
    def create_ticket(self, customer: dict, title: str, description: str, site_down: bool, site: str = "",
                      general: str | None = None) -> int:
        """general: the priority (Low/Medium/High) of a general work ticket, filed as a Request instead of an
        Incident. The contact rule is the same for every ticket."""
        contact = self.contact_for(customer)
        self.filed_under = (contact.get("CustomerName")
                            or next((c.get("CustomerName") for c in self.customers() if c.get("CustomerID") == contact.get("CustomerID")),
                                    customer.get("CustomerName")))
        body = {"TicketTitle": f"[{site or customer.get('CustomerName')}] {title}"[:200], "Description": description,
                "TicketPriority": "Critical" if site_down else "High",
                "TicketImpact": "Site Down" if site_down else "Major",
                "TicketStatus": "Open", "TicketType": "Incident", "EndUserID": contact["EndUserID"]}
        if general:
            body.update({"TicketPriority": general, "TicketImpact": "Minor", "TicketType": "Request"})
        r = self._req("POST", "/tickets", body)
        tid = _ticket_id(r)
        if not tid:
            raise AteraError(f"Atera didn't return a ticket number ({str(r)[:150]})")
        return tid

    def set_fields(self, ticket_id: int) -> str:
        """Set the ticket's Product Family / Product custom fields (atera_product_family, atera_product). Atera's
        option fields take the option's ID; a setting may be "Name|ID" (the name is only for the result) or just
        an ID or a name. Never fails the ticket: returns a short note for the result instead."""
        done, failed = [], []
        # Product first: setting it fills in its Product Family too (Atera answers "ParentId is missing" when
        # the family is set on its own), so the family is only set directly when no Product is configured.
        for field, opt, default in (("Product", "atera_product", "Other"),
                                    ("Product Family", "atera_product_family", "Service Requests")):
            raw = str(self.o.get(opt, default) or "").strip()
            if not raw:
                continue
            if field == "Product Family" and any(d.startswith("Product:") for d in done):
                done.insert(0, f"Product Family: {raw.partition('|')[0].strip()}")
                continue
            name, _, oid = raw.partition("|")
            name, value = name.strip(), (oid.strip() or name.strip())
            path = f"/customvalues/ticketfield/{ticket_id}/{urllib.parse.quote(field)}"
            err = None
            for body in ({"Value": value}, value):     # documented shape first, then a bare JSON string
                try:
                    self._req("PUT", path, body)
                    err = None
                    break
                except AteraError as e:
                    err = e
                    if "parse" not in str(e).lower():
                        break
            if err is None:
                done.append(f"{field}: {name}")
            else:
                hint = "" if oid else " (use Name|ID from Atera in the setting)"
                failed.append(f"{field} ({err}){hint}")
                log.warning("Atera ticket %s: couldn't set %s: %s", ticket_id, field, err)
        out = ""
        if done:
            out += "set " + ", ".join(done)
        if failed:
            out += ("; " if out else "") + "couldn't set " + ", ".join(failed)
        return out

    def comment(self, ticket_id: int, text: str) -> None:
        body = {"CommentText": text, "CommentTimestampUTC": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "TechnicianCommentDetails": {"IsInternal": True}}   # internal note: never sent to the customer
        tech = self.o.get("atera_technician_email")
        if tech:
            body["TechnicianCommentDetails"]["TechnicianEmail"] = tech
        self._req("POST", f"/tickets/{ticket_id}/comments", body)

    def ticket(self, ticket_id: int) -> dict | None:
        """Read one ticket's current state (read-only); None if it's no longer in Atera."""
        try:
            r = self._req("GET", f"/tickets/{ticket_id}")
        except AteraError as e:
            if "HTTP 404" in str(e):
                return None
            raise
        if not isinstance(r, dict) or not r.get("TicketStatus"):
            raise AteraError(f"ticket {ticket_id}: unexpected answer")
        return {"status": str(r["TicketStatus"]), "title": r.get("TicketTitle"), "priority": r.get("TicketPriority"),
                "technician": r.get("TechnicianFullName")}

    def close(self, ticket_id: int) -> None:
        self._req("PUT", f"/tickets/{ticket_id}", {"TicketStatus": "Closed"})

    def check(self, groups: list[dict]) -> str:
        """Read-only connection check: how many customers, and the site -> customer mapping for client sites."""
        cs = self.customers(refresh=True)
        lines = [f"Atera connected: {len(cs)} customers."]
        email = (self.o.get("atera_contact_email") or "").strip()
        if not email:
            lines.append("  atera_contact_email isn't set: no tickets will be created until it is (you're always the contact).")
        else:
            names = {c.get("CustomerID"): c.get("CustomerName") for c in cs}
            mine = self._mine()
            exact = [c for c in mine if str(c.get("Email") or "").strip().casefold() == email.casefold()]
            lines.append(f"  Ticket contact {email}: " + (f"found under {', '.join(sorted({str(c.get('CustomerName') or names.get(c.get('CustomerID'), c.get('CustomerID'))) for c in exact}))}"
                                                         if exact else "NOT FOUND in Atera contacts (add yourself)"))
            by_cust = {c.get("CustomerID"): c.get("Email") for c in mine}
            own = self.own_customer()
            if self.o.get("atera_own_customer") and not own:
                lines.append(f"  atera_own_customer '{self.o.get('atera_own_customer')}' doesn't match any Atera customer name")
            elif own:
                lines.append(f"  Your own customer: {own.get('CustomerName')}" + ("" if own.get("CustomerID") in by_cust
                             else " (NO contact of yours there: add yourself with a +tag)"))
        for g in groups:
            if not g.get("client"):
                continue
            c = self.customer_for(g["site"], [x["name"] for x in g.get("consoles") or []])
            own = self.own_customer() if email else None
            if not c:
                lines.append(f"  {g['site']} -> NO MATCH: " + (f"filed under {own.get('CustomerName')}" if own
                             else "no ticket possible (add it to atera_customers or set atera_own_customer)"))
                continue
            filed = (f"filed under it (contact {by_cust[c.get('CustomerID')]})" if email and c.get("CustomerID") in by_cust
                     else f"filed under {own.get('CustomerName') if own else 'your own customer'} (no +tag contact of yours there)")
            lines.append(f"  {g['site']} -> {c.get('CustomerName')}: {filed}")
        return "\n".join(lines)


def _base(email) -> str:
    """you+acme@x.com -> you@x.com (lowercase)."""
    e = str(email or "").strip().casefold()
    if "@" not in e:
        return e
    local, dom = e.rsplit("@", 1)
    return local.split("+", 1)[0] + "@" + dom


def _ticket_id(r) -> int | None:
    """Atera returns the new ticket's number in various shapes, e.g. {"ActionID": "1331"} (a string)."""
    def num(v):
        if isinstance(v, bool):
            return None
        if isinstance(v, int):
            return v
        if isinstance(v, str) and v.strip().isdigit():
            return int(v.strip())
        return None
    if isinstance(r, dict):
        for k in ("ActionID", "TicketID", "TicketId", "ticketId", "id", "ID"):
            if num(r.get(k)) is not None:
                return num(r.get(k))
        return None
    return num(r)
