"""Bounded, GET-only firewall reads shared by the OPNsense and pfSense adapters."""

import ipaddress
import json
from collections import defaultdict
from time import monotonic
from urllib.parse import urlsplit, urlunsplit

import requests

from .unifi import ControllerError, normalize_ip, normalize_mac, text

MAX_ROWS = 5000
MAX_BYTES = 5 * 1024 * 1024
# FreeBSD keeps an ARP entry for 20 minutes after it was last confirmed, so a
# cached entry alone does not show that a device is still connected.
ARP_LIFETIME_SECONDS = 1200
ARP_RECENT_SECONDS = 300


def normalize_url(value, name):
    try:
        value = value.strip()
        parsed = urlsplit(value)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                or parsed.path not in ("", "/") or parsed.port == 0
                or any(c.isspace() or not c.isprintable() or c in "\\?#" for c in value)):
            raise ValueError
    except ValueError:
        raise ControllerError(f"Enter the {name} HTTPS address without credentials, paths or query parameters.") from None
    return urlunsplit(("https", parsed.netloc.lower(), "", "", ""))


def valid_secret(value):
    return bool(value) and all(33 <= ord(c) <= 126 for c in value)


def private_ipv4(value):
    ip = normalize_ip(value)
    if not ip:
        return ""
    address = ipaddress.ip_address(ip)
    return ip if address.version == 4 and address.is_private else ""


def vlan_tag(value):
    value = str(value)
    return int(value) if value.isascii() and value.isdigit() and 1 <= int(value) <= 4094 else None


class FirewallProvider:
    """Adapters implement read_arp(), read_leases() and read_interfaces().

    ARP rows: mac, ip, interfaces (names), permanent, expires (seconds or None), hostname.
    Lease rows: mac, ip, interfaces, hostname, server.
    Interface rows: names, label, vlan, upstream.
    """

    name = ""

    def __init__(self, url, verify_ssl, secrets):
        self.origin = normalize_url(url, self.name)
        self.verify_ssl = verify_ssl
        self.secrets = secrets
        self.session = requests.Session()
        self.session.trust_env = False
        self.deadline = monotonic() + 25
        self.warnings = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.session.close()

    def label(self, value, limit=128):
        if isinstance(value, str) and any(secret in value for secret in self.secrets):
            return ""
        return text(value, limit)

    def request_options(self):
        raise NotImplementedError

    def get(self, path, *, optional=False, missing_ok=False):
        """Return the decoded response, or None when an optional source is unavailable."""
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise ControllerError(f"{self.name} inventory collection timed out.")
        options = self.request_options()
        options["headers"] = {"Accept": "application/json", **options.get("headers", {})}
        try:
            with self.session.get(
                self.origin + path, verify=self.verify_ssl, allow_redirects=False, stream=True,
                timeout=(min(3, remaining), min(15, remaining)), **options,
            ) as response:
                status = response.status_code
                if status == 403 and optional:
                    self.warnings.append(f"No permission to read {path}")
                    return None
                if status in (401, 403):
                    raise ControllerError(f"{self.name} denied access. Check the API credentials and privileges.")
                if status == 404 and optional:
                    if not missing_ok:
                        self.warnings.append(f"Unavailable: {path}")
                    return None
                if not 200 <= status < 300:
                    raise ControllerError(f"{self.name} returned an unsuccessful HTTP response. Check the API setup.")
                content = bytearray()
                for chunk in response.iter_content(chunk_size=16384):
                    if monotonic() > self.deadline:
                        raise ControllerError(f"{self.name} inventory collection timed out.")
                    if len(content) + len(chunk) > MAX_BYTES:
                        raise ControllerError(f"{self.name} response exceeded the 5 MiB limit.")
                    content.extend(chunk)
                return json.loads(content)
        except requests.exceptions.SSLError:
            raise ControllerError(f"{self.name} TLS certificate could not be verified.") from None
        except requests.Timeout:
            raise ControllerError(f"{self.name} inventory collection timed out.") from None
        except requests.RequestException:
            raise ControllerError(f"Could not reach the {self.name} HTTPS API.") from None
        except (ValueError, RecursionError):
            raise ControllerError(f"{self.name} did not return valid JSON.") from None

    def rows(self, data):
        if not isinstance(data, list) or len(data) > MAX_ROWS or any(not isinstance(row, dict) for row in data):
            raise ControllerError(f"{self.name} returned an invalid or oversized inventory. No devices were changed.")
        return data

    def list_sites(self):
        raise ControllerError(f"{self.name} connects directly to one firewall; it does not use controller sites.")

    def test_connection(self, site_id=None):
        clients, total = self.sync_devices(None)
        return {"clients_reported": total, "positive_observations": sum(row["presence"] for row in clients),
                "warnings": self.warnings}

    def sync_devices(self, site_id=None):
        # ARP is read first and is required; it also proves the credentials work.
        arp = self.read_arp()
        leases = self.read_leases()
        interfaces = {}
        for interface in self.read_interfaces():
            for name in interface["names"]:
                if name:
                    interfaces[name.lower()] = interface

        def find_interface(row):
            for name in row["interfaces"]:
                if name and name.lower() in interfaces:
                    return interfaces[name.lower()]
            return None

        def on_lan(row):
            interface = find_interface(row)
            if interface:
                return not interface["upstream"]
            return not any(str(name).lower() == "wan" for name in row["interfaces"])

        by_mac = defaultdict(lambda: ([], []))
        for kind, rows in enumerate((arp, leases)):
            for row in rows:
                mac = normalize_mac(row["mac"])
                if mac and not row.get("permanent") and on_lan(row):
                    by_mac[mac][kind].append({**row, "ip": private_ipv4(row["ip"])})

        if len(by_mac) > MAX_ROWS:
            raise ControllerError(f"{self.name} inventory exceeded the 5000 device limit. No devices were changed.")
        clients = []
        for mac, (arp_rows, lease_rows) in by_mac.items():
            recent = [
                row for row in arp_rows
                if row["ip"] and row["expires"] is not None
                and row["expires"] >= ARP_LIFETIME_SECONDS - ARP_RECENT_SECONDS
            ]
            ips = {row["ip"] for row in (recent or arp_rows + lease_rows) if row["ip"]}
            if len(ips) > 1:
                # Several addresses cannot safely identify one inventory device.
                continue
            ip = next(iter(ips), "")
            lease = next((row for row in lease_rows if row["ip"] == ip), None)
            entry = next((row for row in recent + arp_rows if row["ip"] == ip), None)
            hostname = self.label((lease or {}).get("hostname") or (entry or {}).get("hostname"), 255)
            meta = {"name": hostname, "reported_ip": ip}
            source = entry or lease
            if source:
                interface = find_interface(source)
                if interface:
                    meta["interface"] = self.label(interface["label"])
                    meta["vlan"] = interface["vlan"]
                else:
                    meta["interface"] = self.label(next(filter(None, source["interfaces"]), ""))
            if lease:
                meta.update(dhcp_server=lease["server"], lease_status="active")
            if entry:
                meta["arp_status"] = "recent" if recent else "cached"
            if recent:
                meta["presence_evidence"] = "ARP entry confirmed in the last 5 minutes"
            clients.append({
                "mac": mac, "ip": ip, "external_id": mac, "hostname": hostname, "vendor": "",
                "presence": bool(recent),
                "metadata": {key: value for key, value in meta.items() if value not in ("", None)},
            })
        return clients, len(by_mac)
