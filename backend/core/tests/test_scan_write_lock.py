from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from ..database_writes import (
    _PROCESS_WRITE_LOCK,
    DatabaseWriteBusy,
    serialized_database_write,
)
from ..integrations.controllers import sync_connection, sync_due_connections
from ..models import ControllerConnection, Device, NetworkEvent, ScanRun
from ..scanning.orchestration import scan
from ..scanning.presence import mark_missing_devices_offline
from ..scanning.reconciliation import sync_discovered_device

SEEN_MAC = "02:00:00:00:00:01"
MISSING_MAC = "02:00:00:00:00:02"


def element(ip, mac):
    return (None, SimpleNamespace(psrc=ip, hwsrc=mac))


@override_settings(
    PORT_SCAN_ENABLED=True,
    SCAN_CONFIRM_OFFLINE_WITH_PORTS=True,
    SCAN_CONFIRM_OFFLINE_WITH_ICMP=True,
    SCAN_OFFLINE_AFTER_MISSES=1,
)
class ScanWriteLockTests(TestCase):
    def test_network_work_runs_without_the_write_lock(self):
        Device.objects.create(name="Missing", ip="192.168.1.20", mac=MISSING_MAC, online=True)
        locked = {}

        def network(name, result):
            def call(*args, **kwargs):
                locked.setdefault(name, []).append(_PROCESS_WRITE_LOCK.locked())
                return result

            return call

        orchestration = "core.scanning.orchestration."
        with (
            patch(orchestration + "get_default_gateway_ip", return_value=""),
            patch(orchestration + "local_scanner_interface", return_value=None),
            patch(
                orchestration + "discover_devices",
                side_effect=network("arp", [element("192.168.1.10", SEEN_MAC)]),
            ),
            patch(orchestration + "discover_hostname_hints", side_effect=network("hints", {})),
            patch(orchestration + "ssdp_metadata_map", side_effect=network("ssdp", {})),
            patch(
                "core.scanning.reconciliation.get_hostname",
                side_effect=network("hostname", ("", "")),
            ),
            patch(
                "core.scanning.reconciliation.scan_open_ports",
                side_effect=network("port_scan", []),
            ),
            patch(
                "core.scanning.presence.scan_open_ports",
                side_effect=network("port_confirmation", []),
            ),
            patch(
                "core.scanning.presence.icmp_responds",
                side_effect=network("icmp", False),
            ),
        ):
            scan_run = scan(["192.168.1.0/24"])

        self.assertEqual(
            locked,
            {
                name: [False]
                for name in (
                    "arp", "hints", "ssdp", "hostname", "port_scan",
                    "port_confirmation", "icmp",
                )
            },
        )
        self.assertEqual(scan_run.status, ScanRun.Status.SUCCESS)
        self.assertFalse(Device.objects.get(mac=MISSING_MAC).online)

    def test_scan_notifications_are_sent_after_releasing_the_write_lock(self):
        Device.objects.create(name="Missing", ip="192.168.1.20", mac=MISSING_MAC, online=True)
        locked = []

        def record(event):
            locked.append(_PROCESS_WRITE_LOCK.locked())

        with (
            patch("core.scanning.events.notify_event", side_effect=record),
            patch("core.scanning.reconciliation.get_hostname", return_value=("", "")),
            patch("core.scanning.reconciliation.scan_open_ports", return_value=[]),
            patch("core.scanning.presence.scan_open_ports", return_value=[]),
            patch("core.scanning.presence.icmp_responds", return_value=False),
        ):
            sync_discovered_device(element("192.168.1.10", SEEN_MAC))
            mark_missing_devices_offline([SEEN_MAC])

        self.assertEqual(locked, [False, False])

    def test_device_observed_during_confirmation_is_not_marked_offline(self):
        started = timezone.now()
        device = Device.objects.create(
            name="Roaming", ip="192.168.1.20", mac=MISSING_MAC, online=True,
            lastseen=started - timedelta(minutes=5),
        )

        def observed_by_another_source(*args, **kwargs):
            with serialized_database_write(timeout=0):
                Device.objects.filter(pk=device.pk).update(lastseen=timezone.now())
            return False

        with (
            patch("core.scanning.presence.scan_open_ports", return_value=[]),
            patch("core.scanning.presence.icmp_responds", side_effect=observed_by_another_source),
        ):
            mark_missing_devices_offline([], observed_since=started)

        device.refresh_from_db()
        self.assertTrue(device.online)
        self.assertEqual(device.missed_scans, 0)
        self.assertFalse(NetworkEvent.objects.exists())

    def test_report_received_during_discovery_is_not_counted_as_a_miss(self):
        device = Device.objects.create(name="Roaming", ip="192.168.1.20", mac=MISSING_MAC, online=True)

        def discovery_with_controller_report(ip_range):
            now = timezone.now()
            Device.objects.filter(pk=device.pk).update(
                lastseen=now, last_status_check=now, status_source=Device.StatusSource.UNIFI)
            return []

        orchestration = "core.scanning.orchestration."
        with (
            patch(orchestration + "get_default_gateway_ip", return_value=""),
            patch(orchestration + "local_scanner_interface", return_value=None),
            patch(orchestration + "discover_devices", side_effect=discovery_with_controller_report),
            patch(orchestration + "discover_hostname_hints", return_value={}),
            patch(orchestration + "ssdp_metadata_map", return_value={}),
        ):
            scan(["192.168.1.0/24"])

        device.refresh_from_db()
        self.assertEqual(device.missed_scans, 0)
        self.assertEqual(device.status_source, Device.StatusSource.UNIFI)

    @patch("core.scanning.reconciliation.scan_open_ports", return_value=[])
    @patch("core.scanning.reconciliation.get_hostname", return_value=("", ""))
    def test_newer_observation_is_not_overwritten_by_the_scan(self, *mocks):
        started = timezone.now() - timedelta(seconds=30)
        observed = timezone.now()
        Device.objects.create(
            name="Roaming", ip="192.168.1.99", mac=SEEN_MAC, online=True, lastseen=observed,
            status=Device.Status.ONLINE, status_source=Device.StatusSource.UNIFI,
        )

        sync_discovered_device(element("192.168.1.10", SEEN_MAC), scan_started_at=started)

        device = Device.objects.get(mac=SEEN_MAC)
        self.assertEqual(device.ip, "192.168.1.99")
        self.assertEqual(device.lastseen, observed)
        self.assertEqual(device.status_source, Device.StatusSource.UNIFI)
        self.assertFalse(
            NetworkEvent.objects.filter(event_type=NetworkEvent.EventType.IP_CHANGED).exists()
        )


class BusyControllerSyncTests(TestCase):
    def setUp(self):
        for provider in ("unifi", "omada"):
            ControllerConnection.objects.create(
                provider=provider, enabled=True, url="https://controller.example",
                api_key="key", site_id="site",
            )

    @patch("core.integrations.controllers.sync_connection", side_effect=DatabaseWriteBusy)
    def test_busy_database_does_not_skip_other_controllers(self, sync):
        with self.assertLogs("core.integrations.controllers", level="WARNING"):
            sync_due_connections()

        self.assertEqual(sync.call_count, 2)

    @patch("core.integrations.controllers.provider_client")
    def test_busy_save_records_the_reason_and_releases_the_lease(self, factory):
        client = factory.return_value.__enter__.return_value
        client.sync_devices.return_value = ([], 0)
        client.warnings = []
        real_lock = serialized_database_write
        timeouts = []

        def busy_while_saving(*, timeout=None):
            timeouts.append(timeout)
            if len(timeouts) == 2:
                raise DatabaseWriteBusy
            return real_lock(timeout=timeout)

        with patch(
            "core.integrations.controllers.serialized_database_write",
            side_effect=busy_while_saving,
        ), self.assertRaises(DatabaseWriteBusy):
            sync_connection("unifi")

        connection = ControllerConnection.objects.get(provider="unifi")
        self.assertIsNone(connection.lock_until)
        self.assertIn("database was busy", connection.last_error)
        self.assertEqual(timeouts, [2, 5, 10])
