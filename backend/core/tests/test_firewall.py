import time
from unittest.mock import patch
from urllib.parse import urlsplit

import requests
from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase
from rest_framework.test import APIClient

from ..integrations import opnsense, pfsense
from ..integrations.controllers import sync_connection
from ..integrations.opnsense import OPNsenseProvider
from ..integrations.pfsense import PfSenseProvider
from ..integrations.unifi import ControllerError
from ..models import ControllerConnection, ControllerDeviceLink, Device
from .test_asuswrt import http_response

URL = "https://firewall.example"
KEY = "opnsense-test-key"
SECRET = "opnsense-test-secret"
PF_KEY = "pfsense-test-key"
MAC = "02:00:00:00:00:40"
IP = "192.168.20.40"


def opnsense_data(**overrides):
    data = {
        opnsense.ARP_PATH: [{
            "mac": MAC, "ip": IP, "intf": "vlan01", "intf_description": "IoT",
            "expired": False, "expires": 1150, "permanent": False, "hostname": "",
        }],
        opnsense.INTERFACES_PATH: {"rows": [
            {"device": "vlan01", "identifier": "opt1", "description": "IoT", "vlan_tag": "20", "gateways": []},
            {"device": "igb0", "identifier": "wan", "description": "WAN", "vlan_tag": None,
             "gateways": ["203.0.113.1"]},
        ]},
        opnsense.LEASE_PATHS["Kea"]: {"rows": [{
            "hwaddr": MAC, "address": IP, "hostname": "thermostat", "state": 0,
            "expire": int(time.time()) + 3600, "if": "vlan01", "if_descr": "IoT",
        }]},
        opnsense.LEASE_PATHS["Dnsmasq"]: {"rows": []},
        opnsense.LEASE_PATHS["ISC DHCP"]: http_response(status=404),
    }
    data.update(overrides)
    return data


def pfsense_data(**overrides):
    data = {
        pfsense.ARP_PATH: {"data": [{
            "mac_address": MAC, "ip_address": IP, "interface": "IOT", "permanent": False,
            "expires": "Expires in 1150 seconds", "hostname": "?", "dnsresolve": "",
        }]},
        pfsense.LEASES_PATH: {"data": [{
            "mac": MAC, "ip": IP, "hostname": "thermostat", "if": "opt1", "active_status": "active",
        }]},
        pfsense.INTERFACES_PATH: {"data": [
            {"name": "opt1", "descr": "IOT", "hwif": "igb1.20", "gateway": ""},
            {"name": "wan", "descr": "WAN", "hwif": "igb0", "gateway": "203.0.113.1"},
        ]},
        pfsense.VLANS_PATH: {"data": [{"vlanif": "igb1.20", "tag": 20, "if": "igb1"}]},
    }
    data.update(overrides)
    return data


def serve(factory, data):
    def get(url, **kwargs):
        value = data[urlsplit(url).path]
        return value if hasattr(value, "status_code") else http_response(value)

    factory.return_value.get.side_effect = get


def opnsense_provider():
    return OPNsenseProvider(URL, SECRET, True, username=KEY)


def pfsense_provider():
    return PfSenseProvider(URL, PF_KEY, True)


def collect(client):
    with client:
        return client.sync_devices()


@patch("core.integrations.firewall.requests.Session")
class FirewallAdapterTests(SimpleTestCase):
    expected = {
        "name": "thermostat", "reported_ip": IP, "interface": "IoT", "vlan": 20,
        "lease_status": "active", "arp_status": "recent",
        "presence_evidence": "ARP entry confirmed in the last 5 minutes",
    }

    def test_opnsense_combines_arp_leases_and_vlan_context(self, factory):
        serve(factory, opnsense_data())
        client = opnsense_provider()
        clients, total = collect(client)

        self.assertEqual(total, 1)
        self.assertEqual((clients[0]["mac"], clients[0]["ip"], clients[0]["hostname"]), (MAC, IP, "thermostat"))
        self.assertTrue(clients[0]["presence"])
        self.assertEqual(clients[0]["metadata"], {**self.expected, "dhcp_server": "Kea"})
        # A DHCP server that is not installed is not worth a warning on every sync.
        self.assertEqual(client.warnings, [])
        session = factory.return_value
        self.assertFalse(session.trust_env)
        for call in session.get.call_args_list:
            self.assertEqual(call.kwargs["auth"], (KEY, SECRET))
            self.assertTrue(call.kwargs["verify"])
            self.assertFalse(call.kwargs["allow_redirects"])
        session.post.assert_not_called()
        session.delete.assert_not_called()
        session.close.assert_called_once()

    def test_pfsense_combines_arp_leases_and_vlan_context(self, factory):
        serve(factory, pfsense_data())
        clients, total = collect(pfsense_provider())

        self.assertEqual(total, 1)
        self.assertTrue(clients[0]["presence"])
        self.assertEqual(
            clients[0]["metadata"], {**self.expected, "interface": "IOT", "dhcp_server": "pfSense DHCP"}
        )
        session = factory.return_value
        for call in session.get.call_args_list:
            self.assertEqual(call.kwargs["headers"]["X-API-Key"], PF_KEY)
            self.assertNotIn("auth", call.kwargs)
        session.post.assert_not_called()
        session.delete.assert_not_called()

    def test_old_expired_or_unknown_arp_entries_are_not_presence(self, factory):
        for change in ({"expires": 899}, {"expired": True}, {"expires": -1}, {"expires": "1150"}):
            data = opnsense_data()
            data[opnsense.ARP_PATH][0].update(change)
            serve(factory, data)
            with self.subTest(change=change):
                clients, _ = collect(opnsense_provider())
                self.assertFalse(clients[0]["presence"])
        for expires in ("Expires in 120 seconds", "Permanent", "", None):
            data = pfsense_data()
            data[pfsense.ARP_PATH]["data"][0]["expires"] = expires
            serve(factory, data)
            with self.subTest(expires=expires):
                clients, _ = collect(pfsense_provider())
                self.assertFalse(clients[0]["presence"])

    def test_leases_alone_are_context_and_inactive_leases_are_ignored(self, factory):
        serve(factory, opnsense_data(**{opnsense.ARP_PATH: []}))
        clients, _ = collect(opnsense_provider())
        self.assertFalse(clients[0]["presence"])

        for change in ({"state": 1}, {"expire": int(time.time()) - 60}):
            data = opnsense_data(**{opnsense.ARP_PATH: []})
            data[opnsense.LEASE_PATHS["Kea"]]["rows"][0].update(change)
            serve(factory, data)
            with self.subTest(change=change):
                self.assertEqual(collect(opnsense_provider()), ([], 0))

        data = pfsense_data(**{pfsense.ARP_PATH: {"data": []}})
        data[pfsense.LEASES_PATH]["data"][0]["active_status"] = "expired"
        serve(factory, data)
        self.assertEqual(collect(pfsense_provider()), ([], 0))

    def test_upstream_public_and_firewall_addresses_are_not_devices(self, factory):
        entry = opnsense_data()[opnsense.ARP_PATH][0]
        for change in (
            {"intf": "igb0", "intf_description": "WAN"},
            {"permanent": True},
        ):
            serve(factory, opnsense_data(**{
                opnsense.ARP_PATH: [{**entry, **change}], opnsense.LEASE_PATHS["Kea"]: {"rows": []},
            }))
            with self.subTest(change=change):
                self.assertEqual(collect(opnsense_provider()), ([], 0))

        serve(factory, opnsense_data(**{
            opnsense.ARP_PATH: [{**entry, "ip": "8.8.8.8"}], opnsense.LEASE_PATHS["Kea"]: {"rows": []},
        }))
        clients, _ = collect(opnsense_provider())
        self.assertEqual(clients[0]["ip"], "")

    def test_wan_is_skipped_by_name_without_interface_access(self, factory):
        data = opnsense_data(**{
            opnsense.INTERFACES_PATH: http_response(status=403), opnsense.LEASE_PATHS["Kea"]: {"rows": []},
        })
        data[opnsense.ARP_PATH][0].update(intf="igb0", intf_description="WAN")
        serve(factory, data)
        client = opnsense_provider()

        self.assertEqual(collect(client), ([], 0))
        self.assertEqual(client.warnings, [f"No permission to read {opnsense.INTERFACES_PATH}"])

    def test_several_current_addresses_are_skipped_but_a_stale_one_is_not(self, factory):
        data = opnsense_data()
        data[opnsense.ARP_PATH].append({**data[opnsense.ARP_PATH][0], "ip": "192.168.20.41"})
        serve(factory, data)
        self.assertEqual(collect(opnsense_provider()), ([], 1))

        data[opnsense.ARP_PATH][1]["expires"] = 100
        serve(factory, data)
        clients, _ = collect(opnsense_provider())
        self.assertEqual(clients[0]["ip"], IP)

    def test_missing_privileges_for_optional_sources_warn(self, factory):
        data = opnsense_data(**{path: http_response(status=403) for path in opnsense.LEASE_PATHS.values()})
        serve(factory, data)
        client = opnsense_provider()
        clients, _ = collect(client)
        self.assertTrue(clients[0]["presence"])
        self.assertEqual(len(client.warnings), 3)

        serve(factory, opnsense_data(**{path: http_response(status=404) for path in opnsense.LEASE_PATHS.values()}))
        client = opnsense_provider()
        collect(client)
        self.assertEqual(client.warnings, ["No DHCP lease source is available"])

    def test_arp_access_is_required_and_other_failures_abort(self, factory):
        for status in (401, 403, 404, 302, 500):
            serve(factory, opnsense_data(**{opnsense.ARP_PATH: http_response(status=status)}))
            with self.subTest(status=status), self.assertRaises(ControllerError):
                collect(opnsense_provider())
        serve(factory, pfsense_data(**{pfsense.LEASES_PATH: http_response(status=500)}))
        with self.assertRaises(ControllerError):
            collect(pfsense_provider())

    def test_errors_do_not_expose_credentials(self, factory):
        for failure in (
            requests.Timeout(SECRET), requests.exceptions.SSLError(SECRET), requests.ConnectionError(SECRET),
            http_response(content=b"<html>"), http_response({"error": SECRET}), http_response([None]),
            http_response([{}] * 5001), http_response(content=b"x" * (5 * 1024 * 1024 + 1)),
        ):
            factory.return_value.get.side_effect = [failure]
            with self.assertRaises(ControllerError) as error:
                collect(opnsense_provider())
            self.assertNotIn(SECRET, str(error.exception))

    def test_reflected_credentials_are_not_stored(self, factory):
        data = opnsense_data()
        data[opnsense.LEASE_PATHS["Kea"]]["rows"][0]["hostname"] = SECRET
        serve(factory, data)
        clients, _ = collect(opnsense_provider())
        self.assertNotIn(SECRET, str(clients))

    def test_address_and_credentials_are_validated(self, factory):
        for url in ("http://firewall", URL + "/api", URL + "?x=1", "https://a:b@firewall", "https://firewall:0"):
            with self.subTest(url=url), self.assertRaises(ControllerError):
                PfSenseProvider(url, PF_KEY, True)
        for key, secret in (("", SECRET), (KEY, ""), ("a:b", SECRET), (KEY, "x\n")):
            with self.assertRaises(ControllerError):
                OPNsenseProvider(URL, secret, True, username=key)
        with self.assertRaises(ControllerError):
            PfSenseProvider(URL, "", True)


class FirewallIntegrationTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(User.objects.create_user("firewall-admin", is_staff=True))

    def settings_for(self, provider):
        if provider == "opnsense":
            return dict(url=URL, username=KEY, password=SECRET, enabled=True, verify_ssl=True, sync_interval=5)
        return dict(url=URL, api_key=PF_KEY, enabled=True, verify_ssl=True, sync_interval=5)

    def test_settings_are_saved_without_a_site_and_secrets_stay_write_only(self):
        for provider, secret in (("opnsense", SECRET), ("pfsense", PF_KEY)):
            base = f"/api/v1/integrations/controllers/{provider}/"
            with self.subTest(provider=provider):
                response = self.client.put(base, self.settings_for(provider), format="json")
                self.assertEqual(response.status_code, 200, response.data)
                self.assertTrue(response.data["data"]["configured"])
                status = self.client.get(base)
                self.assertNotIn(secret, str(status.data))
                self.assertEqual(ControllerConnection.objects.get(provider=provider).api_key, secret)

    def test_saved_secret_is_not_reused_for_another_address(self):
        for provider, field in (("opnsense", "password"), ("pfsense", "api_key")):
            base = f"/api/v1/integrations/controllers/{provider}/"
            payload = self.settings_for(provider)
            self.client.put(base, payload, format="json")
            with self.subTest(provider=provider):
                same = self.client.put(base, {**payload, field: ""}, format="json")
                self.assertEqual(same.status_code, 200, same.data)
                moved = self.client.put(base, {**payload, field: "", "url": "https://other.example"}, format="json")
                self.assertEqual(moved.status_code, 400)

    @patch("core.integrations.firewall.requests.Session")
    def test_test_connection_does_not_change_devices(self, factory):
        serve(factory, opnsense_data())

        response = self.client.post(
            "/api/v1/integrations/controllers/opnsense/test/", self.settings_for("opnsense"), format="json"
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["data"]["positive_observations"], 1)
        self.assertFalse(Device.objects.exists())

    @patch("core.integrations.firewall.requests.Session")
    def test_sync_creates_unknown_devices_and_records_observations(self, factory):
        for provider, data in (("opnsense", opnsense_data()), ("pfsense", pfsense_data())):
            Device.objects.all().delete()
            ControllerConnection.objects.all().delete()
            self.client.put(
                f"/api/v1/integrations/controllers/{provider}/", self.settings_for(provider), format="json"
            )
            serve(factory, data)
            with self.subTest(provider=provider):
                result = sync_connection(provider, manual=True)

                self.assertEqual(result["created"], 1)
                device = Device.objects.get(mac=MAC)
                self.assertFalse(device.known)
                self.assertTrue(device.online)
                self.assertEqual((device.ip, device.hostname), (IP, "thermostat"))
                self.assertEqual(device.status_source, provider)
                self.assertEqual(ControllerDeviceLink.objects.get(device=device).metadata["vlan"], 20)

    @patch("core.integrations.firewall.requests.Session")
    def test_lease_without_presence_does_not_create_a_device(self, factory):
        self.client.put(
            "/api/v1/integrations/controllers/opnsense/", self.settings_for("opnsense"), format="json"
        )
        serve(factory, opnsense_data(**{opnsense.ARP_PATH: []}))

        result = sync_connection("opnsense", manual=True)

        self.assertEqual((result["created"], result["skipped"]), (0, 1))
        self.assertFalse(Device.objects.exists())
