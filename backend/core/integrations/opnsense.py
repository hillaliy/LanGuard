"""OPNsense core API adapter (GET-only), authenticated with an API key and secret."""

import time

from .firewall import FirewallProvider, valid_secret, vlan_tag
from .unifi import ControllerError

ARP_PATH = "/api/diagnostics/interface/get_arp"
INTERFACES_PATH = "/api/interfaces/overview/interfaces_info"
# OPNsense can run any of these DHCP servers. ISC DHCP is an optional plugin.
LEASE_PATHS = {
    "Kea": "/api/kea/leases4/search",
    "Dnsmasq": "/api/dnsmasq/leases/search",
    "ISC DHCP": "/api/dhcpv4/leases/search_lease",
}


def _active(server, row):
    if server == "ISC DHCP":
        return row.get("state") == "active"
    if server == "Kea" and str(row.get("state", 0)) != "0":
        return False
    try:
        expire = int(row.get("expire") or 0)
    except (TypeError, ValueError):
        return False
    return expire == 0 or expire > time.time()


class OPNsenseProvider(FirewallProvider):
    name = "OPNsense"

    def __init__(self, url, api_secret, verify_ssl, *, username):
        if not valid_secret(username) or ":" in username or not valid_secret(api_secret):
            raise ControllerError("Enter the OPNsense API key and secret.")
        super().__init__(url, verify_ssl, (username, api_secret))
        self.auth = (username, api_secret)

    def request_options(self):
        return {"auth": self.auth}

    def _grid(self, data):
        """Rows of an OPNsense search response."""
        return self.rows(data.get("rows") if isinstance(data, dict) else None)

    def read_arp(self):
        return [
            {
                "mac": row.get("mac"),
                "ip": row.get("ip"),
                "interfaces": (str(row.get("intf") or ""), str(row.get("intf_description") or "")),
                "permanent": row.get("permanent") is True,
                "expires": None if row.get("expired") is True else _seconds(row.get("expires")),
                "hostname": row.get("hostname"),
            }
            for row in self.rows(self.get(ARP_PATH))
        ]

    def read_leases(self):
        leases = []
        available = 0
        for server, path in LEASE_PATHS.items():
            data = self.get(path, optional=True, missing_ok=True)
            if data is None:
                continue
            available += 1
            for row in self._grid(data):
                if _active(server, row):
                    leases.append({
                        "mac": row.get("hwaddr") or row.get("mac"),
                        "ip": row.get("address"),
                        "interfaces": (str(row.get("if") or ""), str(row.get("if_descr") or "")),
                        "hostname": row.get("hostname"),
                        "server": server,
                    })
        if not available and not self.warnings:
            self.warnings.append("No DHCP lease source is available")
        return leases

    def read_interfaces(self):
        data = self.get(INTERFACES_PATH, optional=True)
        if data is None:
            return []
        return [
            {
                "names": tuple(str(row.get(key) or "") for key in ("device", "identifier", "description")),
                "label": row.get("description") or row.get("device"),
                "vlan": vlan_tag(row.get("vlan_tag")),
                "upstream": row.get("identifier") == "wan" or bool(row.get("gateways")),
            }
            for row in self._grid(data)
        ]


def _seconds(value):
    return value if type(value) is int and value >= 0 else None
