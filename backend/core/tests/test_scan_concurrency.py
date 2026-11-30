import threading
from types import SimpleNamespace
from unittest.mock import patch

from django.db import connection
from django.test import SimpleTestCase, TestCase, override_settings

from ..models import Device, ScanRun
from ..scanning.concurrency import concurrent_probes
from ..scanning.orchestration import scan
from ..scanning.presence import mark_missing_devices_offline


def element(ip, mac):
    return (None, SimpleNamespace(psrc=ip, hwsrc=mac))


class ConcurrentProbeTests(SimpleTestCase):
    @override_settings(SCAN_PROBE_CONCURRENCY=3)
    def test_probes_run_together_and_results_keep_their_order(self):
        # Every probe waits for the others, so this only passes if they overlap.
        barrier = threading.Barrier(3, timeout=5)

        def probe(value):
            def call():
                barrier.wait()
                return value

            return call

        with concurrent_probes([probe(value) for value in (1, 2, 3)]) as results:
            self.assertEqual(list(results), [1, 2, 3])

    @override_settings(SCAN_PROBE_CONCURRENCY=0)
    def test_concurrency_below_one_runs_probes_one_at_a_time(self):
        with concurrent_probes([lambda: 1, lambda: 2]) as results:
            self.assertEqual(list(results), [1, 2])

    @override_settings(SCAN_PROBE_CONCURRENCY=1)
    def test_a_failure_cancels_probes_that_have_not_started(self):
        started = []
        release = threading.Event()

        def slow():
            release.wait(5)

        with self.assertRaises(RuntimeError):
            with concurrent_probes([slow, *[lambda: started.append(True)] * 20]):
                release.set()
                raise RuntimeError

        self.assertLess(len(started), 20)


@override_settings(
    SCAN_PROBE_CONCURRENCY=4,
    PORT_SCAN_ENABLED=True,
    SCAN_CONFIRM_OFFLINE_WITH_PORTS=True,
    SCAN_CONFIRM_OFFLINE_WITH_ICMP=False,
    SCAN_OFFLINE_AFTER_MISSES=1,
)
class ParallelScanTests(TestCase):
    def setUp(self):
        self.threads = set()
        self.queries_on_workers = []
        self.barrier = threading.Barrier(4, timeout=5)

    def network(self, result):
        def call(*args, **kwargs):
            self.threads.add(threading.get_ident())
            # A worker thread gets its own connection; probes must never open one.
            self.queries_on_workers.append(connection.connection is not None)
            self.barrier.wait()
            return result(*args, **kwargs)

        return call

    def test_discovered_devices_are_probed_in_parallel(self):
        elements = [
            element(f"192.168.1.{number}", f"02:00:00:00:00:{number:02x}")
            for number in range(10, 14)
        ]
        orchestration = "core.scanning.orchestration."
        with (
            patch(orchestration + "get_default_gateway_ip", return_value=""),
            patch(orchestration + "local_scanner_interface", return_value=None),
            patch(orchestration + "discover_devices", return_value=elements),
            patch(orchestration + "discover_hostname_hints", return_value={}),
            patch(orchestration + "ssdp_metadata_map", return_value={}),
            patch(
                "core.scanning.reconciliation.get_hostname",
                side_effect=self.network(
                    lambda ip, **kwargs: (f"host-{ip.rsplit('.', 1)[1]}", "")
                ),
            ),
            patch("core.scanning.reconciliation.scan_open_ports", return_value=[]),
        ):
            scan_run = scan(["192.168.1.0/24"])

        self.assertEqual(scan_run.status, ScanRun.Status.SUCCESS)
        self.assertEqual(scan_run.new_devices, 4)
        self.assertEqual(len(self.threads), 4)
        self.assertEqual(self.queries_on_workers, [False] * 4)
        self.assertEqual(
            dict(Device.objects.values_list("ip", "hostname")),
            {f"192.168.1.{number}": f"host-{number}" for number in range(10, 14)},
        )

    def test_offline_confirmation_matches_each_result_to_its_device(self):
        for number in range(10, 14):
            Device.objects.create(
                name=f"Device {number}", ip=f"192.168.1.{number}",
                mac=f"02:00:00:00:00:{number:02x}", online=True,
            )

        def ports(ip, **kwargs):
            if ip.endswith((".11", ".13")):
                return [{"port": 80, "protocol": "tcp", "service": "http"}]
            return []

        with patch(
            "core.scanning.presence.scan_open_ports", side_effect=self.network(ports)
        ):
            mark_missing_devices_offline([])

        self.assertEqual(len(self.threads), 4)
        self.assertEqual(self.queries_on_workers, [False] * 4)
        self.assertEqual(
            sorted(Device.objects.filter(online=True).values_list("ip", flat=True)),
            ["192.168.1.11", "192.168.1.13"],
        )
