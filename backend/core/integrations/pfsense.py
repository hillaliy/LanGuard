"""pfSense adapter for the REST API package v2 (GET-only), authenticated with an API key.

pfSense has no built-in REST API; this targets https://pfrest.org.
"""

import re

from .firewall import FirewallProvider, valid_secret, vlan_tag
from .unifi import ControllerError

ARP_PATH = "/api/v2/diagnostics/arp_table"
LEASES_PATH = "/api/v2/status/dhcp_server/leases"
INTERFACES_PATH = "/api/v2/status/interfaces"
VLANS_PATH = "/api/v2/interface/vlans"


class PfSenseProvider(FirewallProvider):
    name = "pfSense"

    def __init__(self, url, api_key, verify_ssl):
        if not valid_secret(api_key):
            raise ControllerError("Enter the pfSense REST API key.")
        super().__init__(url, verify_ssl, (api_key,))
        self.api_key = api_key

    def request_options(self):
        return {"headers": {"X-API-Key": self.api_key}}

    def _data(self, path, *, optional=False):
        payload = self.get(path, optional=optional)
        if payload is None:
            return []
        return self.rows(payload.get("data") if isinstance(payload, dict) else None)

    def read_arp(self):
        return [
            {
                "mac": row.get("mac_address"),
                "ip": row.get("ip_address"),
                "interfaces": (str(row.get("interface") or ""),),
                "permanent": row.get("permanent") is True,
                "expires": _seconds(row.get("expires")),
                "hostname": row.get("dnsresolve") or row.get("hostname"),
            }
            for row in self._data(ARP_PATH)
        ]

    def read_leases(self):
        return [
            {
                "mac": row.get("mac"),
                "ip": row.get("ip"),
                "interfaces": (str(row.get("if") or ""),),
                "hostname": row.get("hostname"),
                "server": "pfSense DHCP",
            }
            for row in self._data(LEASES_PATH, optional=True)
            if row.get("active_status") in ("active", "static")
        ]

    def read_interfaces(self):
        interfaces = self._data(INTERFACES_PATH, optional=True)
        vlans = {
            str(row.get("vlanif")): vlan_tag(row.get("tag"))
            for row in self._data(VLANS_PATH, optional=True)
        }
        return [
            {
                "names": tuple(str(row.get(key) or "") for key in ("hwif", "name", "descr")),
                "label": row.get("descr") or row.get("name"),
                "vlan": vlans.get(str(row.get("hwif"))),
                "upstream": row.get("name") == "wan" or bool(row.get("gateway")),
            }
            for row in interfaces
        ]


def _seconds(value):
    """The API reports ARP expiry as text such as "Expires in 1180 seconds"."""
    match = re.search(r"\d{1,6}", value) if isinstance(value, str) else None
    return int(match[0]) if match else None
